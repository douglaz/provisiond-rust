"""Ordered end-to-end scenarios on the isolated PostgreSQL workflow."""
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
import traceback
from urllib.parse import urlsplit

def lnvps_arguments():
    import argparse
    parser = argparse.ArgumentParser(description='Run the named regtest LNVPS journey in a capped harness unit')
    parser.add_argument('case', choices=['lnvps'])
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--key-file', type=Path, required=True, help='throwaway NIP-98 credential (0600)')
    parser.add_argument('--run-dir', type=Path, required=True)
    parser.add_argument('--read-command', type=Path, required=True,
                        help='lab witness for counts, order, payment, ssh, audit, resources and credit')
    parser.add_argument('--payer-command', type=Path, help='external payer accepting operation, invoice and hash')
    parser.add_argument('--expire-command', type=Path, help='VM-only expiry substitute accepting VM id and stop or delete')
    parser.add_argument('--smoke', action='store_true', help='only boot, check first contact and read the listing')
    args = parser.parse_args()
    if not args.smoke and (args.payer_command is None or args.expire_command is None):
        parser.error('the full journey requires --payer-command and --expire-command')
    return args


LNVPS_ARGS = lnvps_arguments() if __name__ == '__main__' else None

from harness import CommandFailure, Harness, ROOT, source_digest
from runner import BLOCKING_CLEANUP_SECONDS, invocation, invocation_leftovers, port_blocks, worker_slot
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
    bank = port_blocks(int(os.environ['PROVISIOND_HARNESS_PORT_BASE']))
    allow_busy = os.environ.get('PROVISIOND_HARNESS_ALLOW_BUSY_HOST') == '1'
    while True:
        if shutil.disk_usage('/').free < 60 * 1024**3:
            raise RuntimeError('journey requires at least 60 GiB free on /')
        if (allow_busy or os.getloadavg()[0] <= 24) and not listeners(bank.start, bank.stop-1):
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
        # Arbitrary exception text can include request values. Named failures carry evidence messages.
        named = isinstance(error, CheckFailure)
        record = dict(type='AssertionError' if named else type(error).__name__,
                      file=Path(position.filename).name, line=position.lineno)
        if named:
            record['message'] = str(error)
        # pvr-6qvp: name the fixture step and command behind a harness failure.
        caller = next((f for f in reversed(traceback.extract_tb(error.__traceback__))
                       if Path(f.filename).name != 'harness.py'), position)
        record['caller'] = f'{Path(caller.filename).name}:{caller.lineno}'
        if isinstance(error, CommandFailure):
            record['command'] = error.summary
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
        self.workflow = self.boot_workflow(hooked)
        self.workflow.case = self.case
        self.build = dict(record, executables=self.workflow.builds)
        frozen = {name: artifact['sha256'] for name, artifact in record['artifacts'].items()}
        deployed = {name: binary['sha256'] for name, binary in self.workflow.builds.items()}
        self.check('build_artifacts', frozen == deployed, 'journey deployed executables differ from the build')
        self.workflow.start_engine()
        return True

    def boot_workflow(self, hooked):
        return Workflow(self.h, default_build=not hooked, defect=self.defect if hooked else None,
                        drain_provider=True)

    def enrol(self):
        self.tenant = self.workflow.enrol()
        return True

    def fund(self):
        self.deposit, _, _ = self.workflow.fund(self.tenant, 'journey-fund')
        return True

    def top_up(self):
        from harness import eventually
        w = self.workflow
        # Supplement the shared enrolment credit through its simulated rail.
        amount = 50_000
        deposit = w.request('POST','/v1/deposits',{'amount_sats':amount}, self.tenant,'lnvps-topup')
        payment_hash = self.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
        payment = dict(rail='lightning', destination=deposit['lightning']['invoice'], payment_hash=payment_hash,
                       amount_sats=amount, settled=True, preimage_known=True,
                       settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        assert deposit['lightning']['invoice'].startswith('TEST/SIMULATOR/NONPAYABLE/')
        w.settlement(payment)
        w.processed(payment, True)
        eventually(lambda: w.request('GET','/v1/deposits/'+deposit['id'], tenant=self.tenant)['credited_sats'] == amount)
        return deposit, amount

    def boot_multi_provider(self):
        from multi_provider import MultiProviderWorkflow
        self.boot_workflow = lambda _hooked: MultiProviderWorkflow(self.h)
        return self.boot()

    def selection_admission(self):
        from harness import eventually
        from multi_provider import A, B, LNVPS, SelectionCases
        w = self.workflow
        self.top_up()
        w.assign(self.tenant, A)
        w.assign(self.tenant, B)
        w.assign(self.tenant, LNVPS)
        eventually(lambda: self.h.sql(
            f"SELECT jsonb_array_length(offers) FROM provisiond.offer_listings WHERE provider_account='{LNVPS}'"
        ) == '1')
        w.stop_engine()
        cases = SelectionCases(self)
        cases.catalogue()
        cases.collisions_and_replay()
        cases.lookup_boundaries()
        cases.eligibility()
        cases.tail()
        assert all(method == 'GET' for method, _ in w.lnvps_requests)
        return True

    def selection_binding(self):
        from multi_provider import A, B, LNVPS, SelectionCases
        w = self.workflow
        # Retain the admission witnesses while preventing their queued operations
        # from entering a provider. Run the fault histories as a fresh tenant.
        self.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{self.tenant['tenant_id']}'")
        self.enrol()
        w.fund(self.tenant, 'selection-binding-fund')
        self.top_up()
        w.assign(self.tenant, A)
        w.assign(self.tenant, B)
        w.assign(self.tenant, LNVPS, False)
        cases = SelectionCases(self)
        w.descriptor_field(A, 'temporary_keys', True)
        w.descriptor_field(B, 'temporary_keys', True)
        for health in ('healthy', 'account_unreachable'):
            cases.lost(health)
        for target in (B, A):
            cases.reject_and_retry(target)
        cases.terminate()
        assert not w.external()['resources']
        assert all(method == 'GET' for method, _ in w.lnvps_requests)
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
            if self.workflow is not None and self.workflow.drain_provider:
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
    'journey_multi_provider': (Journey.boot_multi_provider, Journey.enrol, Journey.fund,
                               Journey.selection_admission, Journey.selection_binding),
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


class LnvpsWorkflow(Workflow):
    def __init__(self, h, args):
        self.account = dict(kind='lnvps', allow_orders=True, base_url=args.base_url, network='regtest',
                            credential_name='lnvps-lab', image_id=1, delivery_seconds=120, delete_seconds=30,
                            meter_seconds=1, call_seconds=5, visibility_seconds=5, resolution_seconds=5,
                            read_seconds=5, hold_seconds=1, margin_seconds=1, margin_bps=0,
                            max_rate_outage_seconds=600, negative_seconds=900)
        self.account.update(getattr(args, 'account_overrides', {}))
        date = time.strftime('%Y-%m-%d', time.gmtime())
        offered_ids = ['1', *(f"custom:{offer['id']}" for offer in self.account.get('custom_offers', []))]
        self.account.setdefault('cancellation_bound', dict.fromkeys(offered_ids, date))
        self.credentials = h.root/'credentials'
        self.credentials.mkdir(mode=0o700)
        assert args.key_file.stat().st_mode & 0o777 == 0o600, 'expected a private NIP-98 credential'
        with (self.credentials/self.account['credential_name']).open('xb') as target:
            with args.key_file.open('rb') as source:
                shutil.copyfileobj(source, target)
        super().__init__(h, default_build=True, operator=True, parameters=getattr(args, 'parameters', None),
                         holdings_sats=getattr(args, 'holdings_sats', None))

    def simulator(self, kind, offset):
        if kind == 'rail':
            return super().simulator(kind, offset)

    def provider_control(self, **_value):
        pass

    def launch_api(self):
        self.h.sql("""
            DELETE FROM provisiond.offer_listings;
            DELETE FROM provisiond.provider_account_status;
            DELETE FROM provisiond.provider_accounts;
            DELETE FROM provisiond.rates WHERE currency='USD';
        """)
        descriptor = json.dumps(self.account).replace("'", "''")
        self.h.sql("INSERT INTO provisiond.provider_accounts(account,assignable,descriptor) "
                   f"VALUES('lab',true,'{descriptor}')")
        return super().launch_api()

    def api_env(self):
        env = super().api_env()
        if self.account.get('internal_pilot', {}).get('operator_only'):
            env['PROVISIOND_ENROLMENT'] = 'invitation'
        return env

    def enrol(self):
        if self.api_env().get('PROVISIOND_ENROLMENT') != 'invitation':
            return super().enrol()
        from workflow import http
        status, invitation, _ = http(self.h.ports[7], 'POST', '/v1/invitations', {}, self.operator_tokens[0])
        assert status == 200
        code = invitation['invitation_code']
        token = self.request('POST', '/v1/enrol/token', {})['admission_token']
        tenant = self.request('POST', '/v1/enrol', dict(admission_token=token, invitation_code=code))
        self.private.extend([code, token, tenant['spending_token'], tenant['recovery_credential']])
        return tenant

    def start_engine(self, extra=None):
        return super().start_engine(dict(PROVISIOND_PROVIDER_SIMULATOR='',
                                         CREDENTIALS_DIRECTORY=str(self.credentials)))


# PRV-51/OVR-20: the payer's one read. The view holds the recorded-invoice gate and the pilot flag.
LNVPS_INVOICE_QUERY = """
    SELECT invoice::text FROM provisiond.pay_first_payable WHERE operation_id='{operation}'::uuid
"""


class LnvpsJourney(Journey):
    def __init__(self, h, args):
        super().__init__(h, 'journey_smoke', None, expected_findings=())
        self.case, self.args = 'lnvps', args
        self.steps = (LnvpsJourney.boot,) if args.smoke else (
            LnvpsJourney.boot, LnvpsJourney.customer, LnvpsJourney.order_d,
            LnvpsJourney.delete_d, LnvpsJourney.order_c, LnvpsJourney.expire_c, LnvpsJourney.audit)

    def save(self, name, evidence):
        with (self.args.run_dir/f'{name}.json').open('x') as output:
            json.dump(evidence, output, indent=2)
            output.write('\n')
        return True

    def witness(self, action, *args):
        return json.loads(subprocess.check_output([self.args.read_command, action, *args], timeout=125))

    def boot_workflow(self, _hooked):
        return LnvpsWorkflow(self.h, self.args)

    def boot(self):
        from harness import eventually
        if not self.args.smoke:
            self.baseline_audit = self.witness('audit')
            assert self.baseline_audit['restrict_on'] is True
        before = self.witness('counts')
        super().boot()
        (offer,) = eventually(lambda: json.loads(self.h.sql(
            "SELECT offers::text FROM provisiond.offer_listings WHERE provider_account='lab'") or '[]'))
        request = self.workflow.events('engine', 'lnvps_request')[0]['request']
        (descriptor,) = self.workflow.events('engine', 'lnvps_descriptor')
        after = self.witness('counts')
        assert before.keys() == after.keys() and {'users','ssh_keys','vms','subscriptions','subscription_payments'} <= before.keys()
        assert request['method'] == 'GET' and request['url'].endswith('/api/v1/ssh-key')
        assert request['status'] == 200 and request['binding_matches'] is True
        assert after == dict(before, users=before['users'] + 1)
        assert offer['sellable'] is True and offer['currency'] == 'BTC' and offer['recurring_price'] == '0.0001'
        assert offer['recurring_period'] == 'month' and offer['billing_unit']['seconds'] == offer['period_seconds'] == 2678400
        assert descriptor['cancellation_bound'][offer['id']] == time.strftime('%Y-%m-%d', time.gmtime())
        assert offer['setup_fee'] == '0' and offer['traffic_bound'] == 'unlimited'
        assert 'delete_machine' in descriptor['capabilities'] and descriptor['stop_cost'] is True
        assert descriptor['delete_shape'] == 'immediate_destroy' and descriptor['delete_seconds'] == 30
        self.offer, self.baseline = offer, after
        return self.save('step-2', dict(build=self.build, first_request=request, before=before, after=after,
                                        offer=offer, descriptor=descriptor))

    def customer(self):
        self.enrol()
        self.fund()
        deposit, amount = self.top_up()
        w = self.workflow
        (offer,) = w.request('GET','/v1/providers/lab/offers',tenant=self.tenant)['offers']
        assert offer['id'] == self.offer['id'] and offer['first_unit_sats'] == 10_000
        self.guest_key = self.h.root/'guest-key'
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f',self.guest_key], check=True, timeout=10)
        return self.save('step-3', dict(tenant_id=self.tenant['tenant_id'], deposit=deposit['id'], credited_sats=amount))

    def steps_for(self, operation):
        return json.loads(self.h.sql(f"""
            SELECT COALESCE(jsonb_object_agg(step,outcome || jsonb_build_object('recorded_at',recorded_at)
                ORDER BY sequence),'{{}}')::text FROM provisiond.pay_first_steps WHERE operation_id='{operation}'
        """))

    def payable_invoice(self, operation):
        query = LNVPS_INVOICE_QUERY.format(operation=operation)
        begin, *rows, end = self.h.sql(f'BEGIN READ ONLY;\n{query};\nCOMMIT;').splitlines()
        assert begin == 'BEGIN' and end == 'COMMIT' and len(rows) <= 1
        return json.loads(rows[0]) if rows else None

    def payable(self, key):
        from harness import eventually
        from uuid import UUID
        w = self.workflow
        body = dict(w.create_body(self.tenant), offer=self.offer['id'], region=self.offer['regions'][0],
                    ssh_public_keys=[self.guest_key.with_suffix('.pub').read_text().strip()],
                    max_commitment_sats=15_000)
        before_purchase = self.money_rows()
        try:
            created = w.request('POST','/v1/machines',body,self.tenant,key,status=202)
        except AssertionError as error:
            # WIR-9. Keep the API's refusal kind and message without its details.
            match error.args:
                case (('POST', '/v1/machines', int(status), {
                    'error': {'kind': str(kind), 'message': str(message)}
                }),) if status >= 400:
                    raise CheckFailure(f'POST /v1/machines returned {status} {kind}. {message}') from None
                case _:
                    raise
        operation = str(UUID(created['id']))
        invoice = eventually(lambda: self.payable_invoice(operation), 30)
        history = self.steps_for(operation)
        order, decoded = history['order'], invoice['decoded']
        assert order['accepted'] is True and order['vm_id'] and order['subscription_id']
        assert history['renewal_read']['auto_renewal_enabled'] is False
        assert history['saved_payment_methods']['empty'] is True
        credit = history['credit_setting']
        assert credit['status'] == 'observed' and credit['auto_apply'] is False
        assert decoded['network'] == 'regtest' and decoded['currency'] == 'BTC' and decoded['amount_msat'] == 10_000_000
        assert invoice['provider_payment_id'] == decoded['payment_hash'] and invoice['encoded_invoice'].startswith('lnbcrt')
        times = [datetime.fromisoformat(history[step]['recorded_at']) for step in (
            'renewal_read', 'saved_payment_methods', 'credit_setting', 'invoice_requested', 'invoice', 'payable')]
        assert times == sorted(times)
        state = snapshot(w, operation)
        assert state['operation']['status'] == 'running' and state['machines'] == state['ledger'] == []
        accepted = state['operation']['request_summary']
        terms = accepted['offer']['accepted_terms']['offer']
        assert terms['recurring_price'] == '0.0001' and terms['setup_fee'] == '0'
        remote = self.witness('order', order['vm_id'], order['subscription_id'])
        assert remote['auto_renewal_enabled'] is False and remote['addresses'] == [] and remote['state'] != 'running'
        assert remote['payments'] == [dict(hash=decoded['payment_hash'], paid=False)]
        return dict(operation=operation, invoice=invoice, order=order, steps=history,
                    provider=remote, store=state, before_purchase=before_purchase)

    def approve(self, order):
        return self.save('approval-'+order['operation'],
                         dict(operation=order['operation'], payment_hash=order['invoice']['decoded']['payment_hash']))

    def payer_record(self, order):
        payment_hash = order['invoice']['decoded']['payment_hash']
        record = self.witness('payment', payment_hash)
        assert record['payments'] == [dict(hash=payment_hash, status='SUCCEEDED')]
        assert record['receiver'] == dict(hash=payment_hash, state='SETTLED')
        return record

    def pay(self, order):
        invoice = order['invoice']
        assert self.payable_invoice(order['operation']) == invoice
        subprocess.run([self.args.payer_command, order['operation'], invoice['encoded_invoice'],
                        invoice['decoded']['payment_hash']], check=True, timeout=125,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return self.payer_record(order)

    def settled(self, order):
        from harness import eventually
        w, operation = self.workflow, order['operation']
        eventually(lambda: w.status(operation) == 'succeeded', 150)
        state = snapshot(w, operation)
        history = self.steps_for(operation)
        proof = history['delivery']
        assert proof['status'] == 'delivered' and history['payment']['status'] == 'paid'
        assert history['payment']['payment_hash'] == order['invoice']['decoded']['payment_hash']
        (machine,), (debit,) = state['machines'], state['ledger']
        vm, sub = (order['order'][key] for key in ('vm_id','subscription_id'))
        remote = self.witness('order', vm, sub)
        assert remote['payments'] == [dict(hash=order['invoice']['decoded']['payment_hash'], paid=True)]
        assert remote['state'] == 'running' and remote['addresses']
        assert state['operation']['resolution'] is None and machine['external_id'] == vm
        assert machine['state'] == 'cancellation_scheduled'
        expiry = datetime.fromisoformat(remote['subscription_expires'])
        assert datetime.fromisoformat(machine['effective_cancellation_date']) == expiry
        view = w.request('GET', '/v1/machines/'+machine['id'], tenant=self.tenant)
        assert view['state'] == 'cancellation_scheduled'
        assert datetime.fromisoformat(view['effective_cancellation_date']) == expiry.replace(microsecond=0)
        assert debit['kind'] == 'first_unit_debit' and debit['amount_sats'] == -10_000 and debit['id'] == machine['first_unit_debit_id']
        assert datetime.fromisoformat(debit['created_at']) >= datetime.fromisoformat(proof['recorded_at'])
        assert state['commitment']['state'] == 'open' and state['commitment']['reserved_sats'] > 0
        money = self.money_rows()
        assert appended_ledger(order['before_purchase'], money) == [debit]
        assert money['deficiencies'] == order['before_purchase']['deficiencies']
        order['money'] = money
        return dict(store=state, provider=remote, paid_and_delivered=proof)

    def buy(self, order):
        self.approve(order)
        payer = self.pay(order)
        result = self.settled(order)
        ssh = self.witness('ssh', result['provider']['addresses'][0], str(self.guest_key))
        assert ssh == {'user':'debian','authenticated':True}
        return dict(result, payer=payer, ssh=ssh)

    def money_rows(self):
        return json.loads(self.h.sql("""
            SELECT jsonb_build_object(
              'ledger',COALESCE((SELECT jsonb_agg(to_jsonb(l) ORDER BY seq) FROM provisiond.ledger_entries l),'[]'),
              'deficiencies',COALESCE((SELECT jsonb_agg(id ORDER BY id) FROM provisiond.operator_deficiencies),'[]')
            )::text
        """))

    def unchanged_meter(self, order, previous, state):
        (machine,) = state['machines']
        assert state['ledger'] == previous['ledger'] and state['meter_totals'] == previous['meter_totals']
        assert machine['effective_cancellation_date'] == previous['machines'][0]['effective_cancellation_date']
        view = self.workflow.request('GET','/v1/machines/'+machine['id'],tenant=self.tenant)
        assert view['state'] == machine['state'] and view['committed_sats'] == state['commitment']['reserved_sats']
        assert self.money_rows() == order['money']
        return machine

    def order_d(self):
        from harness import eventually
        w = self.workflow
        self.d = order = self.payable('lnvps-order-d')
        bought = self.buy(order)
        start = bought['store']
        old = start['machines'][0]
        def passes():
            return [e for e in w.events('engine','account_pass_complete') if e['provider_account'] == 'lab' and e['complete']]
        count = len(passes())
        eventually(lambda: len(passes()) >= count + 2, 30)
        refreshed = snapshot(w, order['operation'])
        machine = self.unchanged_meter(order, start, refreshed)
        assert machine['state'] == 'cancellation_scheduled' and machine['meter_stopped_at'] is None
        assert refreshed['commitment'] == start['commitment']
        assert datetime.fromisoformat(machine['state_observed_at']) > datetime.fromisoformat(old['state_observed_at'])
        assert machine['metadata']['provider_observation']['present'] is True
        order['refreshed'] = refreshed
        return self.save('step-4', dict(order=order, **bought))

    def delete_d(self):
        from harness import eventually
        from uuid import UUID
        w, order = self.workflow, self.d
        start = order['refreshed']
        vm, machine = order['order']['vm_id'], start['machines'][0]['id']
        before = w.request('GET','/v1/balance',tenant=self.tenant)
        op = str(UUID(deletion(w, self.tenant, machine, 'lnvps-delete-d')))
        eventually(lambda: w.status(op) == 'succeeded', 150)
        steps = json.loads(self.h.sql(f"""
            SELECT jsonb_agg(to_jsonb(s) ORDER BY sequence)::text
            FROM provisiond.pay_first_steps s WHERE operation_id='{op}'
        """))
        (accepted,) = [s for s in steps if s['step'] == 'delete_request']
        (gone,) = [s for s in steps if s['step'] == 'delete_gone']
        (credit,) = [s for s in steps if s['step'] == 'provider_credit']
        absent = [s for s in steps if s['step'] == 'resolution_read' and s['outcome'].get('status') == 'absent']
        assert accepted['outcome']['accepted'] is True and absent
        assert accepted['sequence'] < absent[0]['sequence'] < gone['sequence'] < credit['sequence']
        assert absent[0]['outcome'] == gone['outcome']
        assert gone['outcome']['http_status'] == 404 and gone['outcome']['external_id'] == vm
        settled_at = self.h.sql(f"SELECT updated_at::text FROM provisiond.operations WHERE id='{op}'")
        assert datetime.fromisoformat(settled_at) >= datetime.fromisoformat(credit['recorded_at'])
        state = snapshot(w, order['operation'])
        machine = self.unchanged_meter(order, start, state)
        assert machine['state'] == 'deleted' and state['commitment']['state'] == 'closed'
        observation = machine['metadata']['provider_observation']
        stamp = observation['observed_at'] if observation['present'] is False else gone['outcome']['read_at']
        assert abs((datetime.fromisoformat(machine['meter_stopped_at']) - datetime.fromisoformat(stamp)).total_seconds()) <= 0.000001
        assert machine['state_observed_at'] == machine['meter_stopped_at']
        after = w.request('GET','/v1/balance',tenant=self.tenant)
        assert after['balance_sats'] == before['balance_sats']
        assert after['available_sats'] == before['available_sats'] + start['commitment']['reserved_sats']
        resources = self.witness('resources', vm)
        self.assert_resources_gone(resources, owner_deletes=1)
        evidence = credit['outcome']
        assert evidence['status'] == 'observed' and evidence['read_at']
        assert evidence['auto_apply'] is False and evidence['refund'] is False
        self.d_credit = self.witness('credit', vm)
        assert 9_990_000 <= self.btc_credit(evidence) <= 10_000_000
        assert self.btc_credit(self.d_credit) == self.btc_credit(evidence)
        return self.save('step-5', dict(operation=op, store=state, steps=steps, resources=resources,
                                        before=before, after=after, provider_credit=self.d_credit))

    @staticmethod
    def assert_resources_gone(resources, owner_deletes):
        assert resources['vm_deleted'] is True and resources['address_rows'] > 0 and resources['live_addresses'] == 0
        assert resources['domain_present'] is resources['disk_present'] is resources['seed_volume_present'] is False
        assert resources['owner_deletes'] == owner_deletes

    @staticmethod
    def btc_credit(record):
        assert record['auto_apply'] is False
        (balance,) = [row['balance'] for row in record['balances'] if row['currency'] == 'BTC']
        return balance

    def order_c(self):
        self.c = order = self.payable('lnvps-order-c')
        assert self.btc_credit(order['steps']['credit_setting']) == self.btc_credit(self.d_credit)
        bought = self.buy(order)
        order['settled'] = bought['store']
        credit = self.witness('credit', order['order']['vm_id'])
        assert self.btc_credit(credit) == self.btc_credit(self.d_credit)
        return self.save('step-6', dict(order=order, provider_credit=credit, **bought))

    def move_provider_expiry(self, vm, stage):
        assert vm.isascii() and vm.isdecimal() and stage in ('stop', 'delete')
        # Only the VM-side tool can edit expiry. Pass no harness settings or store access.
        env = {name: os.environ[name] for name in ('PATH', 'HOME', 'SSH_AUTH_SOCK') if name in os.environ}
        subprocess.run([self.args.expire_command.resolve(strict=True), vm, stage], check=True, timeout=125,
                       cwd=self.args.run_dir, env=env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def expire_c(self):
        from harness import eventually
        order = self.c
        w, op = self.workflow, order['operation']
        vm, sub = (order['order'][key] for key in ('vm_id','subscription_id'))
        start = order['settled']
        old = start['machines'][0]
        self.move_provider_expiry(vm, 'stop')
        def stopped():
            state = snapshot(w, op)
            machine = state['machines'][0]
            read = machine['metadata'].get('provider_observation', {})
            return state if read.get('state') == 'stopped' and read.get('present') is True else None
        try:
            during = eventually(stopped, 180)
        except AssertionError:
            during = None
        remote = self.witness('order', vm, sub)
        self.stop_observed = during is not None and remote['state'] == 'shut off'
        if during is not None:
            machine = self.unchanged_meter(order, start, during)
            read = machine['metadata']['provider_observation']
            assert machine['state'] == 'cancellation_scheduled' and machine['meter_stopped_at'] is None
            assert during['commitment'] == start['commitment']
            assert datetime.fromisoformat(machine['state_observed_at']) > datetime.fromisoformat(old['state_observed_at'])
            assert datetime.fromisoformat(read['expires']) == datetime.fromisoformat(remote['subscription_expires'])
            assert datetime.fromisoformat(read['expires']) < datetime.fromisoformat(old['effective_cancellation_date'])
        first = len(w.events('engine'))
        self.move_provider_expiry(vm, 'delete')
        def deleted():
            state = snapshot(w, op)
            return state if state['machines'][0]['state'] == 'deleted' else None
        state = eventually(deleted, 180)
        machine = self.unchanged_meter(order, start, state)
        read = machine['metadata']['provider_observation']
        assert read['present'] is False and read['source'] == 'direct_read' and read['http_status'] == 404
        assert machine['meter_stopped_at'] == machine['state_observed_at'] and state['commitment']['state'] == 'closed'
        sweep = eventually(lambda: self.confirming_sweep(w.events('engine')[first:], vm))
        # LDG-74: the meter stops at receipt of the confirming direct reply.
        reply_at = datetime.fromisoformat(sweep[1]['reply_observed_at'])
        assert datetime.fromisoformat(machine['meter_stopped_at']) == reply_at
        assert datetime.fromisoformat(read['observed_at']) == reply_at
        resources = self.witness('resources', vm)
        self.assert_resources_gone(resources, owner_deletes=0)
        return self.save('step-7', dict(substitute='provider-record expiry moved', stop_observed=self.stop_observed,
                                        during_grace=during, provider_during_grace=remote, gone=state,
                                        confirming_sweep=sweep, resources=resources))

    @staticmethod
    def request_shape(request):
        return request['method'], urlsplit(request['url']).path, request['status']

    @classmethod
    def confirming_sweep(cls, events, vm):
        listing = absent = None
        for event in events:
            if event.get('event') == 'lnvps_request' and event['account'] == 'lab':
                request = cls.request_shape(event['request'])
                if request == ('GET', '/api/v1/vm', 200):
                    listing, absent = event, None
                elif listing and request == ('GET', f'/api/v1/vm/{vm}', 404):
                    absent = event
            elif event.get('event') == 'account_pass_complete' and event['provider_account'] == 'lab':
                if absent and event['complete']:
                    return [listing, absent, event]
                listing = absent = None

    def audit(self):
        requests = [event['request'] for event in self.workflow.events('engine','lnvps_request')]
        paths = [self.request_shape(request) for request in requests]
        vm_d, vm_c = (order['order']['vm_id'] for order in (self.d, self.c))
        credit = ('GET', '/api/v1/account/credit', 200)
        delete_d = ('DELETE', f'/api/v1/vm/{vm_d}', 200)
        renew_d, renew_c = (('GET', f'/api/v1/vm/{vm}/renew', 200) for vm in (vm_d, vm_c))
        ordered = [(i, request) for i, request in enumerate(paths) if request[0] == 'DELETE'
                   or request[1].endswith('/renew') or request[1].startswith('/api/v1/account/credit')]
        assert [request for _, request in ordered] == [credit, renew_d, delete_d, credit, credit, renew_c]
        assert ('GET', f'/api/v1/vm/{vm_d}', 404) in paths[ordered[2][0]+1:ordered[3][0]]
        counts = self.witness('counts')
        assert all(counts[name] == self.baseline[name] + 2 for name in ('vms','subscriptions'))
        assert counts['subscription_payments'] == self.baseline['subscription_payments'] + 3
        payments, orders = [], []
        for order, deleted in ((self.d, True), (self.c, False)):
            payments.append(self.payer_record(order))
            vm, sub = (order['order'][key] for key in ('vm_id', 'subscription_id'))
            rows = self.witness('subscription-payments', sub)
            purchase, *other = rows
            invoice = order['invoice']['decoded']
            assert purchase == dict(hash=invoice['payment_hash'], paid=True, payment_type=0,
                                    currency='BTC', amount=invoice['amount_msat'])
            if deleted:
                # PRV-51: the provider's refund row accounts for its returned credit.
                (refund,) = other
                assert refund['payment_type'] == 3 and refund['paid'] is True and refund['currency'] == 'BTC'
                assert refund['amount'] == self.btc_credit(self.d_credit)
            else:
                assert not other
            remote = self.witness('order', vm, sub)
            orders.append(dict(remote, payment_rows=rows))
        audit = self.witness('audit')
        assert audit['restrict_on'] is True and audit['egress_counters'] == self.baseline_audit['egress_counters']
        assert counts['saved_payment_methods'] == self.baseline['saved_payment_methods'] == 0
        credentials = sorted(path.name for path in self.workflow.credentials.iterdir())
        assert credentials == [self.workflow.account['credential_name']]
        self.save('step-8', dict(counts=counts, requests=requests, payments=payments,
                                 orders=orders, baseline=self.baseline_audit, audit=audit, credentials=credentials))
        return self.check('expiry_stop_observed', self.stop_observed, 'provider stop was absent from the three-minute witness')

    def report(self):
        result = super().report()
        if not self.args.smoke:
            result['expiry_substitute'] = 'provider-record expiry moved in the lab VM with both clocks unchanged'
        return result

    def cleanup(self):
        try:
            return super().cleanup()
        finally:
            credentials = self.h.root/'credentials'
            if credentials.exists():
                shutil.rmtree(credentials)
            for name in ('guest-key','guest-key.pub'):
                (self.h.root/name).unlink(missing_ok=True)


def run_lnvps(args):
    from harness import cap_check
    import ipaddress
    address = urlsplit(args.base_url)
    assert __debug__ and address.scheme == 'http' and ipaddress.ip_address(address.hostname).is_loopback
    assert address.port and not (address.username or address.password or address.query or address.fragment)
    assert address.path in ('', '/')
    args.run_dir = args.run_dir.resolve()
    args.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    assert not (args.run_dir/'summary.json').exists()
    cap_check()
    with deadline() as end:
        host_preflight()
        with invocation(ROOT, 1, journey_variant='default') as owned, worker_slot():
            h = Harness.__new__(Harness)
            journey = LnvpsJourney(h, args)
            try:
                h.__init__('journey', 1)
                for step in journey.steps:
                    journey.step(step)
            except (Exception, DeadlineExpired) as error:
                journey.failure(error)
            finally:
                arm(end)
                try:
                    journey.step(LnvpsJourney.cleanup)
                    if not journey.failures:
                        journey.inventory()
                except (Exception, DeadlineExpired) as error:
                    journey.failure(error)
        remaining = invocation_leftovers(owned)
        if remaining:
            journey.failure(CheckFailure(f'{CLEANUP}: {remaining}'))
        signal.setitimer(signal.ITIMER_REAL, 0)
        return journey.publish(args.run_dir/'summary.json')


if __name__ == '__main__':
    raise SystemExit(run_lnvps(LNVPS_ARGS))
