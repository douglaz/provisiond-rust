"""Ordered end-to-end scenarios on the isolated PostgreSQL workflow."""
from collections import defaultdict
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
import traceback

from harness import Harness, ROOT, source_digest
from runner import BLOCKING_CLEANUP_SECONDS, invocation, invocation_leftovers, worker_slot
from w5 import snapshot
from w6 import create, deletion, lost, purchase_counts
from workflow import Workflow, trace_events

TOOL_DEFECTS = {
    'journey_skip_step': 'step_inventory',
    'journey_leave_resource': 'cleanup',
    'journey_wrong_digest': 'source_digest',
}
FINDINGS = {**TOOL_DEFECTS, 'w6_blind_repeat': 'one_order'}
INVENTORY = 'journey step inventory incomplete'
CLEANUP = 'cleanup left resources'
SOURCE = 'manifest source digest does not match the tested checkout'
ONE_ORDER = 'journey requires exactly one provider order'
RUN_SECONDS = 20 * 60
CLEANUP_SECONDS = 90


class DeadlineExpired(BaseException):
    """Interrupt retry loops without using their own timeouts as a verdict."""


def expired(_signal, _frame):
    raise DeadlineExpired('journey deadline expired')


def arm(until):
    signal.setitimer(signal.ITIMER_REAL, max(.001, until - time.monotonic()))


@contextmanager
def deadline(blocking_end=None):
    end = time.monotonic() + RUN_SECONDS
    cleanup_seconds = CLEANUP_SECONDS
    if blocking_end is not None:
        end = min(end, blocking_end)
        cleanup_seconds = BLOCKING_CLEANUP_SECONDS
    previous = signal.signal(signal.SIGALRM, expired)
    arm(end - cleanup_seconds)
    try:
        yield end
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def listeners(first, last):
    rows = subprocess.check_output(
        ['ss', '-H', '-ltn', f'( sport >= :{first} and sport <= :{last} )'], text=True, timeout=5
    )
    return sorted({int(row.split()[3].rsplit(':', 1)[1]) for row in rows.splitlines()})


def host_preflight():
    while True:
        if shutil.disk_usage('/').free < 60 * 1024**3:
            raise RuntimeError('journey requires at least 60 GiB free on /')
        if os.getloadavg()[0] <= 24 and not listeners(25500, 25999):
            return
        time.sleep(2)


def money_snapshot(h):
    """LDG-5/6/30, STO-30. Read one consistent ledger, reservation and payment view."""
    return json.loads(h.sql("""
        SELECT jsonb_build_object(
            'ledger', COALESCE((SELECT jsonb_agg(to_jsonb(l) ORDER BY tenant_id, seq)
                FROM provisiond.ledger_entries l), '[]'),
            'commitments', COALESCE((SELECT jsonb_agg(to_jsonb(c) ORDER BY id)
                FROM provisiond.commitments c), '[]'),
            'payments', COALESCE((SELECT jsonb_agg(to_jsonb(p) ORDER BY payment_ref)
                FROM provisiond.payments p), '[]'))
    """))


def appended_ledger(before, after):
    """LDG-5/6, STO-22. Compare whole rows by tenant and return the new entries."""
    previous, current = defaultdict(list), defaultdict(list)
    for row in before['ledger']:
        previous[row['tenant_id']].append(row)
    for row in after['ledger']:
        current[row['tenant_id']].append(row)
    for tenant, rows in previous.items():
        if current[tenant][:len(rows)] != rows:
            return None
    added = []
    for tenant, rows in current.items():
        count = len(previous[tenant])
        balance = rows[count - 1]['balance_after'] if count else 0
        seq = rows[count - 1]['seq'] if count else 0
        for row in rows[count:]:
            balance += row['amount_sats']
            if row['seq'] <= seq or row['balance_after'] != balance:
                return None
            seq = row['seq']
            added.append(row)
    return added


def present(path):
    return path.exists() or path.is_symlink()


class CheckFailure(AssertionError):
    pass


class Journey:
    def __init__(self, h, case, defect, *, expected_findings):
        self.h = h
        self.case = case
        self.defect = defect
        self.steps = CASES[case]
        self.expected_findings = frozenset(expected_findings)
        self.checks, self.failures = [], []
        self.findings = set()
        self.workflow = None
        self.build = None
        self.money = dict(ledger=[], payments=[], commitments=[])

    @property
    def declared(self):
        return [step.__name__ for step in self.steps] + ['cleanup']

    @property
    def observed(self):
        return [[e['step'], e['boundary']] for e in self.h.events if e['event'] == 'journey_step']

    def check(self, name, passed, message, **evidence):
        self.checks.append(dict(check=name, result='pass' if passed else 'fail', **evidence))
        if not passed:
            self.findings.add(name)
            raise CheckFailure(message)
        return True

    def failure(self, error):
        position = traceback.extract_tb(error.__traceback__)[-1]
        # Arbitrary exception text can include request values. Named checks use fixed assertions.
        named = isinstance(error, CheckFailure)
        record = dict(type='AssertionError' if named else type(error).__name__,
                      file=Path(position.filename).name, line=position.lineno)
        if named:
            record['message'] = str(error)
        self.failures.append(record)
        self.h.event('failure', **record)

    def step(self, action):
        name = action.__name__
        self.h.event('journey_step', step=name, boundary='start')
        # A declared action acknowledges completion after its own assertions.
        if action(self) is not True:
            return
        if self.case == 'journey_full' and name != 'cleanup':
            self.check_money(name)
        self.h.event('journey_step', step=name, boundary='end')

    def inventory(self):
        expected = [[name, edge] for name in self.declared for edge in ('start', 'end')]
        self.check('step_inventory', self.observed == expected, INVENTORY,
                   declared=self.declared, observed=self.observed)

    def boot(self):
        hooked = self.defect == 'w6_blind_repeat'
        variant = 'hooks' if hooked else 'default'
        records = Path(os.environ['PROVISIOND_HARNESS_INVOCATION'])/'builds.json'
        (record,) = [record for record in json.loads(records.read_text()) if record['variant'] == variant]
        self.check('build_source', record['exit_status'] == 0
                   and record['implementation_commit'] == self.h.source
                   and record['tested_source_sha256'] == self.h.tree,
                   'journey build does not match the tested checkout')
        self.workflow = Workflow(self.h, default_build=not hooked, defect=self.defect if hooked else None,
                                 drain_provider=True)
        self.workflow.case = self.case
        self.build = dict(record, executables=self.workflow.builds)
        frozen = {name: artifact['sha256'] for name, artifact in record['artifacts'].items()}
        deployed = {name: binary['sha256'] for name, binary in self.workflow.builds.items()}
        self.check('build_artifacts', frozen == deployed, 'journey deployed executables differ from the build')
        self.workflow.start_engine()
        return True

    def enrol(self):
        self.tenant = self.workflow.enrol()
        return True

    def fund(self):
        self.deposit, _, _ = self.workflow.fund(self.tenant, 'journey-fund')
        return True

    def one_order(self, w, operation, *, journal=None):
        # OPS-12. Count both requests and acceptances, including any order under
        # a different operation ID in this isolated, single-order fixture.
        after_shutdown = journal is not None
        if journal is None:
            journal = w.external()['events']
        orders, accepted = purchase_counts(journal)
        matching = [e for e in journal if e.get('command') == operation]
        evidence = dict(operation=operation, orders=orders, accepted=accepted,
                        replies_dropped=sum(e['stage'] == 'reply_dropped' and e['path'] == '/order' for e in matching))
        if self.defect == 'w6_blind_repeat':
            self.h.event('journey_blind_repeat_observed', **evidence, repeated_by_engine=any(
                e['operation'] == operation for e in w.events('engine', 'defect_provider_retry')))
        return self.check('one_order', (orders, accepted) == purchase_counts(matching) == (1, 1),
                          ONE_ORDER, after_shutdown=after_shutdown, **evidence)

    def settled_order(self, *, resolution):
        # OPS-5/6 and OPS-27. Require a real claim and an attached provider resource.
        state = snapshot(self.workflow, self.order)
        (machine,) = state['machines']
        self.machine = machine['id']
        self.external_id = machine['external_id']
        operation = state['operation']
        self.check('order_settled', operation['claim_number'] > 0 and operation['status'] == 'succeeded'
                   and operation['resolution'] == resolution
                   and self.external_id in self.workflow.external()['resources'],
                   'journey order did not settle with its claimed provider resource',
                   operation=self.order, machine=self.machine, claim=operation['claim_number'],
                   resolution=operation['resolution'], resource=self.external_id)
        return self.one_order(self.workflow, self.order)

    def order_claim_settlement(self):
        _, self.order, _ = create(self.workflow, 'journey-order', tenant=self.tenant)
        return self.settled_order(resolution=None)

    def lost_order_reply(self):
        _, _, self.order, self.hold = lost(
            self.workflow, 'journey-order', tenant=self.tenant, check_order=self.one_order, search='normal'
        )
        self.interrupted_engine = next(p for p in reversed(self.workflow.children)
                                       if getattr(p, 'name', None) == 'engine')
        return True

    def engine_restart_reconciliation(self):
        # OPS-27/29. Only the successor may settle the correlator match.
        w = self.workflow
        successor = w.start_engine()
        self.hold.unlink()
        w.wait_status(self.order, 'succeeded')
        search = [e for e in trace_events(successor.log) if e['event'] == 'resolution_search'
                  and e['operation'] == self.order and e['evidence']['single_match']]
        self.check('engine_restart', self.interrupted_engine.poll() is not None
                   and successor.poll() is None and successor is not self.interrupted_engine and bool(search),
                   'journey successor did not reconcile the lost order reply',
                   predecessor=self.interrupted_engine.pid, successor=successor.pid, matched_searches=len(search))
        return self.settled_order(resolution='observed')

    def api_restart(self):
        w = self.workflow
        previous = w.api
        w.restart_api()
        detail = w.request('GET', '/v1/operations/' + self.order, tenant=self.tenant)
        self.check('api_restart', previous.poll() is not None and w.api.poll() is None
                   and previous is not w.api and detail['id'] == self.order and detail['status'] == 'succeeded',
                   'journey restarted API did not serve the settled order',
                   predecessor=previous.pid, successor=w.api.pid)
        return self.one_order(w, self.order)

    def delete(self):
        # PRV-13 and LDG-74. This offer has immediate destruction with no attachments.
        if self.defect == 'journey_skip_step':
            self.h.event('journey_step_skipped', step='delete')
            return
        w = self.workflow
        operation = deletion(w, self.tenant, self.machine, 'journey-delete')
        w.wait_status(operation, 'succeeded')
        remote = w.external()
        deleted = [e for e in remote['events'] if e['stage'] == 'resource_deleted'
                   and e.get('command') == operation and e.get('resource') == self.external_id]
        meter_stopped = self.h.sql(f"""SELECT state = 'deleted' AND meter_stopped_at IS NOT NULL
            FROM provisiond.machines WHERE id='{self.machine}'""") == 't'
        self.check('deleted', meter_stopped and len(deleted) == 1 and self.external_id not in remote['resources'],
                   'journey delete did not establish provider absence and stop metering',
                   operation=operation, provider_deletions=len(deleted), meter_stopped=meter_stopped)
        return self.one_order(w, self.order)

    def check_money(self, step):
        # LDG-32/39/47. Exact charges for this fixture and release only after
        # the meter stops. Other transitions should preserve the entire snapshot.
        before, after = self.money, money_snapshot(self.h)
        added = appended_ledger(before, after)
        self.check('ledger_append_only', added is not None, 'journey ledger is not append-only', step=step)
        charges = sorted((row['kind'], row['amount_sats']) for row in added)
        commitments = after['commitments']
        payments_unchanged = before['payments'] == after['payments']
        if step == 'fund':
            expected = {'lightning': 60, 'onchain': 55}
            payments = after['payments']
            entries = {row['id']: row for row in added}
            ok = (charges == [('topup', 55), ('topup', 60)] and not commitments
                  and len(payments) == 2 and {p['rail']: p['amount_sats'] for p in payments} == expected
                  and {p['ledger_entry_id'] for p in payments} == entries.keys()
                  and all(p['amount_sats'] == entries[p['ledger_entry_id']]['amount_sats']
                          and p['deposit_id'] == self.deposit['id']
                          and p['credited_tenant_id'] == self.tenant['tenant_id'] for p in payments)
                  and all(row['tenant_id'] == self.tenant['tenant_id'] and row['deposit_id'] == self.deposit['id']
                          for row in added))
        elif step == 'lost_order_reply':
            ok = (payments_unchanged and not added and len(commitments) == 1 and
                  all(c['operation_id'] == self.order and c['state'] == 'open' and c['reserved_sats'] == 43
                      and c['machine_id'] is None and c['closed_at'] is None for c in commitments))
        elif step == 'engine_restart_reconciliation':
            (original,) = before['commitments']
            ok = (payments_unchanged and charges == [('first_unit_debit', -11), ('setup_fee_debit', -20)]
                  and len(commitments) == 1 and all(
                      c['id'] == original['id'] and c['state'] == 'open' and c['reserved_sats'] == 12
                      and c['machine_id'] == self.machine and c['closed_at'] is None for c in commitments)
                  and all(row['operation_id'] == self.order and row['machine_id'] == self.machine
                          and row['commitment_id'] == original['id'] for row in added))
        elif step == 'delete':
            # LDG-38/39. The fixture prepays one hour and deletes within the
            # run's 20-minute window. The exit increment leaves the ledger as is.
            (original,) = before['commitments']
            ok = (payments_unchanged and not added and len(commitments) == 1 and all(
                c['id'] == original['id'] and c['state'] == 'closed' and c['reserved_sats'] == 0
                and c['machine_id'] == self.machine and c['closed_at'] is not None for c in commitments))
        else:
            ok = before == after
        self.check('money_transition', ok, 'journey money transition differs from the expected charges and reserve',
                   step=step, charges=charges, commitments=commitments, payment_count=len(after['payments']))
        self.money = after

    def cleanup(self):
        h = self.h
        files = {h.root/name for name in ('local-parameters.json', 'engine-parameters.json',
                                         'provider/hold-reconciliation')}
        control_dir = h.root/'worker-control'
        auth = {h.pgpass, h.root/'init-password'}
        leftover = h.root/'cleanup-control-leftover'
        files.add(leftover)
        owned = h.cleanup_paths() | files | {control_dir}
        try:
            if self.workflow is not None:
                self.workflow.close()
                (journal,) = [e['records'] for e in h.events if e['event'] == 'independent_simulator_evidence'
                              and e['simulator_kind'] == 'provider']
                self.check('provider_drain', bool(journal and journal[-1]['stage'] == 'provider_drained'),
                           'journey provider did not drain before final order check')
                if not self.failures and hasattr(self, 'order'):
                    self.one_order(self.workflow, self.order, journal=journal)
        except Exception as error:
            self.failure(error)
        inject_leftover = self.defect == 'journey_leave_resource'
        if inject_leftover:
            leftover.touch(exist_ok=False)

        try:
            try:
                stopped = h.cleanup()
                if stopped:
                    for path in files - ({leftover} if inject_leftover else set()):
                        path.unlink(missing_ok=True)
                    if control_dir.exists():
                        shutil.rmtree(control_dir)
            except Exception as error:
                self.failure(error)
                stopped = False
            children = list(getattr(h, 'extra', ()))
            children.extend(n['process'] for n in h.nodes.values() if 'process' in n)
            children.extend(probe.p for probe in getattr(h, 'probes', ()))
            remaining = sorted(str(path.relative_to(h.root)) for path in owned if present(path))
            auth_removed = not any(present(path) for path in auth)
            live = sorted({p.pid for p in children if p.poll() is None})
            reserved = sorted(h.port_reservations)
            listening = listeners(h.ports[0], h.ports[-1])
            facts = dict(remaining=remaining, live_children=live, reserved_ports=reserved,
                         authentication_material_removed=auth_removed, listeners=listening)
            if inject_leftover:
                h.event('journey_leftover_observed', **facts)
            return self.check('cleanup', stopped and auth_removed and not (remaining or live or reserved or listening),
                              CLEANUP, **facts)
        finally:
            if inject_leftover:
                leftover.unlink(missing_ok=True)
                h.event('journey_leftover_reaped', removed=not present(leftover))

    def report(self):
        return dict(case=self.case, mode='failing' if self.expected_findings else 'passing',
                    expected_findings=sorted(self.expected_findings), findings=sorted(self.findings),
                    declared_steps=self.declared, observed_steps=self.observed, checks=self.checks,
                    deployed_build=self.build, failures=self.failures,
                    wall_seconds=time.monotonic() - self.h.started)

    def publish(self, evidence):
        h = self.h
        # Negative children still exit 1. Only the control parent can attest to
        # the intended failure and observed activation.
        status = 'pass' if not self.failures and not self.expected_findings and not self.findings else 'fail'
        scenario = dict(test=self.case, result=status)
        h.results.append(scenario)
        manifest = h.manifest(status, journey=self.report())
        if self.defect == 'journey_wrong_digest':
            manifest['tested_source_sha256'] = '0' * 64
            h.event('journey_wrong_digest_observed', proposed=manifest['tested_source_sha256'], tested=h.tree)
        fresh, _ = source_digest()
        try:
            self.check('source_digest', manifest['tested_source_sha256'] == h.tree == fresh, SOURCE,
                       proposed=manifest['tested_source_sha256'], fresh=fresh)
        except CheckFailure as error:
            self.failure(error)
            status = 'fail'
            scenario['result'] = status
            # Refuse the proposed manifest. A control can still publish the
            # failure against the actual source. Real drift cannot publish one.
            if self.defect != 'journey_wrong_digest' or h.tree != fresh:
                print(SOURCE, flush=True)
                return 1
            manifest = h.manifest(status, journey=self.report())
        else:
            manifest['journey']['checks'].append(self.checks[-1])
        assert manifest['tested_source_sha256'] == fresh, SOURCE
        data = json.dumps(manifest, indent=2) + '\n'
        (h.root/'manifest.json').write_text(data)
        if evidence:
            with evidence.open('x') as stream:
                stream.write(data)
        print(json.dumps(dict(result=status, raw_evidence=str(h.root), failures=self.failures)), flush=True)
        return 0 if status == 'pass' else 1


COMMON = (Journey.boot, Journey.enrol, Journey.fund)
CASES = {
    'journey_smoke': (*COMMON, Journey.order_claim_settlement, Journey.delete),
    'journey_full': (*COMMON, Journey.lost_order_reply, Journey.engine_restart_reconciliation,
                     Journey.api_restart, Journey.delete),
}


def run_case(args, end):
    with worker_slot():
        h = Harness.__new__(Harness)
        journey = Journey(h, args.case, args.defect, expected_findings={FINDINGS[args.defect]} if args.defect else ())
        try:
            h.__init__('journey', args.seed)
            for step in journey.steps:
                journey.step(step)
        except (Exception, DeadlineExpired) as error:
            if not hasattr(h, 'config'):
                raise
            journey.failure(error)
        finally:
            if hasattr(h, 'config'):
                arm(end)
                try:
                    journey.step(Journey.cleanup)
                    if not journey.failures:
                        journey.inventory()
                except (Exception, DeadlineExpired) as error:
                    journey.failure(error)
        return journey


def run(args):
    if not __debug__:
        raise RuntimeError('journey requires assertions enabled')
    if args.phase == 'controls':
        # Each serial control child owns its preflight, deadline and build
        # teardown. Its final evidence includes that teardown in the verdict.
        from controls import controls
        ROOT.mkdir(parents=True, exist_ok=True)
        return controls(args.seed, args.evidence, case=args.case)
    variant = 'hooks' if args.defect == 'w6_blind_repeat' else 'default'
    blocking_end = os.environ.get('PROVISIOND_BLOCKING_SMOKE_END')
    if blocking_end is not None:
        assert args.case == 'journey_smoke' and args.defect is None
    with deadline(float(blocking_end) if blocking_end is not None else None) as end:
        host_preflight()
        with invocation(ROOT, args.jobs, journey_variant=variant, prepared=blocking_end is not None) as owned:
            journey = run_case(args, end)
        if not hasattr(journey.h, 'tree'):
            print(json.dumps(dict(result='fail', failures=journey.failures)), flush=True)
            return 1
        remaining = invocation_leftovers(owned)
        try:
            journey.check('invocation_cleanup', not remaining, CLEANUP, remaining=remaining)
        except CheckFailure as error:
            journey.failure(error)
        return journey.publish(args.evidence)
