"""CNF-388 (OPS-15, OPS-27, OPS-32, OPS-43, PRV-41, PRV-51; ADR-0057): after a kill the engine lists
each provider account in full before it buys on it, and logs what needs a person.

The pay-first account runs against the loopback LNVPS fixture and the second account against the
provider simulator, with real PostgreSQL and no real provider, wallet or spend:

    python3 -m unittest discover -s tests/postgres -p test_restart_journey.py

The run writes each path's outcome and its local timings to PROVISIOND_RESTART_REPORT, or else to
restart-journey-report.json under the harness root.
"""
from contextlib import contextmanager
from functools import cache
import json
import os
from pathlib import Path
import subprocess
import time
import unittest

import harness
from core import binary
from harness import eventually
from journey import LnvpsJourney, LnvpsWorkflow
from test_billing_journey import billing
from test_canary_drill import (invoice_requests, kill_before_invoice, kill_engine, money, registration_witness,
                               resolve_absent)
from test_cleanup_journey import cleanup_workflow, deletes, past_window, registrations
from test_lnvps_journey import (SimulatedPayer, iteration_only, lnvps_database, retire,
                                submit_order)
from w4_regressions import funded
from w5 import events, external, snapshot
from w6 import deletion, operator
from workflow import Workflow, http

SECOND = 'sim-b'
PATHS = ('uninterrupted', 'after_order', 'after_invoice', 'after_payment', 'mid_delete', 'mid_sweep')
CASES = ('late_attach_pay_first', 'startup_wait', 'direct_read', 'widened_window', 'widened_resolution',
         'no_account', 'independent_passes', 'late_attach', 'upgrade', 'startup_summary')
SUMMARY_FIELDS = {'needs_reconciliation', 'unowned_resources', 'open_rate_outages', 'invoices_for_payer_review',
                  'closed_ordering_channels', 'accounts_waiting', 'meter_quarantines', 'solvency_halt'}
REPORT = dict(paths={}, cases={}, timings=dict(startup_to_complete_pass=[], restart_to_resolved_operation=[],
                                               restart_to_orphan_key_deleted=[]))


class RestartWorkflow(LnvpsWorkflow):
    """The pay-first account `lab`, and a simulator account whose fixture is a separate process."""

    def simulator(self, kind, offset):
        return Workflow.simulator(self, kind, 8 if kind == 'provider' else offset)

    def provider_control(self, **value):
        return http(self.h.ports[8], 'POST', '/control', value)[1]

    def external(self):
        return http(self.h.ports[8], 'GET', '/inspect')[1]

    def launch_api(self):
        second = dict(self.descriptor, account=SECOND)
        self.h.sql(f"""DELETE FROM provisiond.offer_listings;
            DELETE FROM provisiond.provider_account_status;
            DELETE FROM provisiond.provider_accounts;
            INSERT INTO provisiond.provider_accounts(account,assignable,descriptor)
              VALUES('lab',true,'{json.dumps(self.account)}'),('{SECOND}',false,'{json.dumps(second)}')""")
        return Workflow.launch_api(self)

    def start_engine(self, extra=None):
        return Workflow.start_engine(self, dict(PROVISIOND_PROVIDER_SIMULATOR=f'127.0.0.1:{self.h.ports[8]}',
                                                CREDENTIALS_DIRECTORY=str(self.credentials)))


class RestartJourney(LnvpsJourney):
    def boot_workflow(self, _hooked):
        return RestartWorkflow(self.h, self.args)


def operation(w, op):
    """What a caller and the store hold of a create: its status, claim number and reservation."""
    return json.loads(w.h.sql(f"""SELECT jsonb_build_array(o.status,o.claim_number,c.state,c.reserved_sats>0)
        FROM provisiond.operations o LEFT JOIN provisiond.commitments c ON c.id=o.commitment_id
        WHERE o.id='{op}'"""))


WAITING = ['queued', 0, 'open', True]


def carried(w, op):
    """SEC-46, LDG-66: what the operator carries for an order's commitment while its account is lost."""
    return json.loads(w.h.sql(f"""SELECT COALESCE(jsonb_agg(jsonb_build_array(provider_account,subject_kind,subject_id,
        native_minor,currency,rate_num,rate_den)),'[]') FROM provisiond.operator_deficiencies
        WHERE operation_id='{op}' AND cause='account_loss' AND absorbed_seconds=0"""))


def claimed_after_wait(w, op, account):
    """The claim and the end of the wait in the engine's own trace order."""
    trace = events(w.engine)
    ended = next(i for i, e in enumerate(trace)
                 if e.get('event') == 'startup_wait_ended' and e['provider_account'] == account)
    claim = next(i for i, e in enumerate(trace) if e.get('event') == 'claim_registered' and e.get('operation') == op)
    return ended < claim


def restart(w, account='lab'):
    """Start the engine and time its first complete pass on an account, from process launch."""
    started = time.monotonic()
    w.start_engine()
    w.converged(account)
    REPORT['timings']['startup_to_complete_pass'].append(round(time.monotonic() - started, 3))
    return started


def allow_orders(w, value):
    """OVR-20: the stop lever is read at start, so each process restarts with it."""
    w.stop_api()
    w.h.sql(f"""UPDATE provisiond.provider_accounts
        SET descriptor=jsonb_set(descriptor,'{{allow_orders}}','{json.dumps(value)}') WHERE account='lab'""")
    Workflow.launch_api(w)


def second_machine(w, tenant, key):
    """A settled machine on the second account, owned by the journey's tenant."""
    op = w.request('POST', '/v1/machines', dict(w.create_body(tenant), provider_account=SECOND), tenant, key,
                   status=202)['id']
    w.wait_status(op, 'succeeded')
    return snapshot(w, op)['machines'][0]['id']


# What the account's passes and resolution reads also send, so a count of it would not tell whose it is.
SHARED_REQUESTS = {('GET', '/api/v1/vm'), ('GET', '/api/v1/ssh-key'), ('GET', '/api/v1/vm/1'),
                   ('GET', '/api/v1/subscriptions/1/payments'), ('DELETE', '/api/v1/ssh-key/1')}


def create_requests(upstream):
    """Every request of a kind that only a create sends here: the offer read, the key, the order, the
    renewal and payment settings, and the invoice."""
    return {key: count for key, count in upstream.requests.items() if key[:2] not in SHARED_REQUESTS}


def probe(test, journey, upstream, machine, name):
    """CNF-388's probe: with the first account's listing short, the engine works past the oldest
    available create. A complete pass then lets it be claimed, and OPS-43's step 3 refuses it."""
    w, tenant = journey.workflow, journey.tenant
    create = submit_order(journey, f'probe-{name}')
    other = deletion(w, tenant, machine, f'probe-{name}-behind')
    allow_orders(w, False)
    upstream.enumeration_blocked = True
    before = create_requests(upstream)
    started = time.monotonic()
    w.start_engine()
    w.wait_status(other, 'succeeded')
    eventually(lambda: any(not e['complete'] for e in events(w.engine, 'account_pass_complete')
                           if e['provider_account'] == 'lab'))
    test.assertEqual(operation(w, create), WAITING, 'the probe must still wait')
    upstream.enumeration_blocked = False
    w.wait_status(create, 'failed')
    test.assertTrue(claimed_after_wait(w, create, 'lab'))
    state = snapshot(w, create)
    test.assertEqual((state['operation']['error']['kind'], state['operation']['claim_number']), ('unsupported', 1))
    test.assertEqual((state['commitment']['state'], state['commitment']['reserved_sats']), ('closed', 0))
    test.assertEqual(create_requests(upstream), before, 'the probe sends no request that only a create sends')
    return started


def unsettled_after_paid_read(test, journey, upstream, op, refused):
    """Kill points 2 and 3: a pass sees the retained invoice paid and finds no delivery yet. With
    `refused`, the credential is refused after a further restart, before the operator resolves."""
    w = journey.workflow
    eventually(lambda: (read := journey.steps_for(op).get('resolution_read'))
               and read['paid_seen'] and read['recorded_invoice_paid'], seconds=60)
    w.converged('lab')
    test.assertEqual(w.status(op), 'needs_reconciliation')
    test.assertEqual(money(journey.h, op), ([], []), 'no debit posts without evidence of delivery')
    if refused:
        # PRV-51: a paid VM that claims to be running but has no address cannot settle.
        upstream.machine_overrides = {'ip_assignments': []}
        upstream.stage = 'delivered'
        direct_read = ('GET', '/api/v1/vm/1', 200)
        reads = upstream.requests[direct_read]
        eventually(lambda: upstream.requests[direct_read] >= reads + 2, seconds=60)
        reply = operator(w, f'/v1/operations/{op}/actions/resolve',
                         dict(resolution='observed', external_id='1', operator_ref='missing-address'),
                         'restart-missing-address', status=409)
        test.assertEqual(reply['error']['kind'], 'conflict')
        test.assertEqual(snapshot(w, op)['commitment']['state'], 'open')
        test.assertEqual(money(journey.h, op), ([], []))
        test.assertEqual(upstream.deleted_keys, [])
        upstream.machine_overrides = {}
    upstream.stage = 'delivered'
    eventually(lambda: (journey.steps_for(op).get('delivery_read') or journey.steps_for(op)['resolution_read'])
               .get('machine'), seconds=60)
    if refused:
        kill_engine(w)
        upstream.credential_refused, before = True, sum(upstream.requests.values())
        w.start_engine()
        eventually(lambda: events(w.engine, 'startup_summary'))
        test.assertEqual(sum(upstream.requests.values()) - before, 1, 'PRV-41 one refusal stops the credential')
        test.assertEqual(w.h.sql("SELECT status FROM provisiond.provider_account_status WHERE provider_account='lab'"),
                         'credentials_rejected')
        test.assertEqual(w.status(op), 'needs_reconciliation', 'the recorded delivery survives the refusal')
        reserved = snapshot(w, op)['commitment']['reserved_sats']
        test.assertEqual(carried(w, op), [['lab', 'operation', op, reserved * 1000, 'BTC', 1, 1000]])
    # PRV-33: this channel declares no correlator, so attaching the machine is an operator action.
    operator(w, f'/v1/operations/{op}/actions/resolve',
             dict(resolution='observed', external_id='1', operator_ref='restart-observed'), 'restart-observed')
    test.assertEqual(w.status(op), 'succeeded')
    if refused:
        kill_engine(w)
        upstream.credential_refused = False
        record_status(w, 'lab', 'healthy', 'restart-credential-replaced')
        w.start_engine()


def run_path(test, path):
    """One drill order on `lab`, killed at `path`'s point, to an empty account and its billing read."""
    REPORT['paths'][path] = dict(outcome='fail')
    with lnvps_database(journey_type=RestartJourney) as (journey, upstream):
        w, tenant, h = journey.workflow, journey.tenant, journey.h
        h.sql(f"""INSERT INTO provisiond.tenant_provider_accounts(tenant_id,provider_account,policy_version)
            VALUES('{tenant['tenant_id']}','{SECOND}','fixture')""")
        w.converged('lab')
        machine = second_machine(w, tenant, 'second-machine')
        costs = []

        def kill_here():
            if w.engine:  # a fixture's own hook may have killed it at the exact request
                kill_engine(w)
            return probe(test, journey, upstream, machine, path)

        if path == 'after_order':
            w.stop_engine()
            op = submit_order(journey, 'restart-drill')
            registration = kill_before_invoice(journey, upstream, op)
            started = kill_here()
            test.assertEqual(w.status(op), 'needs_reconciliation')
            (summary,) = eventually(lambda: events(w.engine, 'startup_summary'))
            test.assertIn(dict(operation=op, kind='create_machine'), summary['needs_reconciliation'])
            test.assertEqual((invoice_requests(upstream), upstream.deleted_keys), (0, []))
            test.assertEqual(list(upstream.keys), [registration], 'an unresolved create keeps its key')
            proof = resolve_absent(journey, op, 'restart-absent')
            test.assertEqual(proof['payment_hashes'], [], "the provider's record lists no invoice")
            upstream.stage = 'absent'
        else:
            op = submit_order(journey, 'restart-drill')
            eventually(lambda: journey.payable_invoice(op))
            registration = registration_witness(journey, op)
            if path == 'after_invoice':
                started = kill_here()
                # OVR-20: an unpaid payable invoice outside the pilot is the payer's to review.
                (summary,) = eventually(lambda: events(w.engine, 'startup_summary'))
                test.assertEqual(summary['invoices_for_payer_review'], [dict(operation=op)])
            invoice = upstream.invoice
            test.assertEqual(SimulatedPayer(10_001, journey.payable_invoice).pay(op, (op, invoice[0]), invoice), 'paid')
            costs.append(invoice[2])
            upstream.stage, upstream.paid = ('incomplete' if path in ('after_invoice', 'after_payment')
                                             else 'delivered'), True
            if path == 'after_payment':
                eventually(lambda: journey.steps_for(op).get('payment'))
                test.assertEqual(w.status(op), 'running')
                started = kill_here()
            if path in ('after_invoice', 'after_payment'):
                unsettled_after_paid_read(test, journey, upstream, op, path == 'after_payment')
                REPORT['timings']['restart_to_resolved_operation'].append(round(time.monotonic() - started, 3))
            else:
                w.wait_status(op, 'succeeded')
            (bought,) = snapshot(w, op)['machines']
            if path == 'mid_delete':
                upstream.after_vm_delete = lambda: kill_engine(w)
            if path == 'mid_sweep':
                upstream.enumeration_blocked = True
            deleted = deletion(w, tenant, bought['id'], 'restart-delete')
            if path == 'mid_delete':
                eventually(lambda: w.engine is None)
                upstream.after_vm_delete = lambda: None
                started = kill_here()
                test.assertEqual(w.status(deleted), 'needs_reconciliation')
                upstream.stage = 'gone'
            else:
                eventually(lambda: upstream.vm_delete_started)
                upstream.stage = 'gone'
            w.wait_status(deleted, 'succeeded')
            if path == 'mid_delete':
                REPORT['timings']['restart_to_resolved_operation'].append(round(time.monotonic() - started, 3))
                test.assertEqual(snapshot_resolution(w, deleted), ['applied', 'engine'])
            test.assertEqual(sum(c for (m, p, _), c in upstream.requests.items()
                                 if (m, p) == ('DELETE', '/api/v1/vm/1')), 1, 'one delete request')
            if path == 'mid_sweep':
                # The engine dies with its key listing unanswered, before its pass can license a deletion.
                upstream.before_key_list_reply = lambda: kill_engine(w)
                upstream.enumeration_blocked = False
                eventually(lambda: w.engine is None)
                upstream.before_key_list_reply = lambda: None
                test.assertEqual((list(upstream.keys), upstream.deleted_keys), ([registration], []),
                                 'the key is still listed at the restart')
                started = kill_here()
            (row,) = snapshot(w, op)['machines']
            test.assertEqual(row['state'], 'deleted')
            test.assertIsNotNone(row['meter_stopped_at'])
            debits, deficiencies = money(h, op)
            test.assertEqual((debits, deficiencies), (['first_unit_debit'], []))
            test.assertEqual(invoice_requests(upstream), 1, 'no second invoice is requested')
        eventually(lambda: upstream.deleted_keys == [registration], seconds=60)
        if path == 'mid_sweep':
            REPORT['timings']['restart_to_orphan_key_deleted'].append(round(time.monotonic() - started, 3))
        test.assertEqual((upstream.stage in ('absent', 'gone'), upstream.keys), (True, {}), 'the account ends empty')
        if path == 'after_order':
            test.assertEqual(money(h, op), ([], []))
            test.assertEqual((snapshot(w, op)['commitment']['state'], invoice_requests(upstream)), ('closed', 0))
        # An unblocked restart of the settled account, for the report's timing sample.
        kill_engine(w)
        restart(w)
        btc = next((c for c in billing(w)['currencies'] if c['currency'] == 'BTC'),
                   dict(balance_minor=0, accrual_minor=0))
        REPORT['paths'][path].update(operation_status=w.status(op), invoice_requests=invoice_requests(upstream),
                                     costs_msat=costs, balance_minor=btc['balance_minor'],
                                     accrual_minor=btc['accrual_minor'])
        return btc['balance_minor'], btc['accrual_minor']


@iteration_only
class TerminatedOrderTests(unittest.TestCase):
    def test_a_paid_order_attached_after_the_termination_ends_stalled(self):
        with case('late_attach_pay_first'), lnvps_database(journey_type=RestartJourney) as (journey, upstream):
            w = journey.workflow
            w.converged('lab')
            op = submit_order(journey, 'terminated-order')
            eventually(lambda: journey.payable_invoice(op))
            invoice = upstream.invoice
            self.assertEqual(SimulatedPayer(10_001, journey.payable_invoice).pay(op, (op, invoice[0]), invoice), 'paid')
            upstream.stage, upstream.paid = 'incomplete', True
            eventually(lambda: journey.steps_for(op).get('payment'))
            kill_engine(w)
            w.start_engine()
            upstream.stage = 'delivered'
            eventually(lambda: (journey.steps_for(op).get('delivery_read') or journey.steps_for(op)
                                .get('resolution_read', {})).get('machine'), seconds=60)
            record_status(w, 'lab', 'terminated', 'order-terminated')
            self.assertEqual((w.status(op), snapshot(w, op)['commitment']['state']), ('needs_reconciliation', 'open'))
            sent = sum(upstream.requests.values())
            operator(w, f'/v1/operations/{op}/actions/resolve',
                     dict(resolution='observed', external_id='1', operator_ref='order-observed'), 'order-observed')
            assert_stalled_cleanup(self, w, op)
            self.assertEqual(sum(upstream.requests.values()), sent, 'a terminated account is sent nothing')


def snapshot_resolution(w, op):
    return json.loads(w.h.sql(f"SELECT jsonb_build_array(resolution,resolved_by) FROM provisiond.operations WHERE id='{op}'"))


@cache
def uninterrupted():
    read = run_path(unittest.TestCase(), 'uninterrupted')
    REPORT['paths']['uninterrupted']['outcome'] = 'pass'
    return read


@contextmanager
def case(name):
    REPORT['cases'][name] = 'fail'
    yield
    REPORT['cases'][name] = 'pass'


@iteration_only
class KillPointTests(unittest.TestCase):
    def check(self, path, expected=None, message='the billing read equals the uninterrupted run'):
        read = run_path(self, path)
        self.assertEqual(read, expected or uninterrupted(), message)
        REPORT['paths'][path]['outcome'] = 'pass'

    def test_uninterrupted(self):
        uninterrupted()

    def test_kill_after_the_order(self):
        self.check('after_order', (0, 0), 'an unpaid order costs nothing')

    def test_kill_after_the_invoice(self):
        self.check('after_invoice')

    def test_kill_after_the_payment_evidence(self):
        self.check('after_payment')

    def test_kill_mid_delete(self):
        self.check('mid_delete')

    def test_kill_mid_sweep(self):
        self.check('mid_sweep')


def tenant_of(w, account, suffix):
    """A funded tenant assigned one account."""
    tenant = funded(w, suffix)
    w.h.sql(f"""UPDATE provisiond.tenant_provider_accounts SET provider_account='{account}'
        WHERE tenant_id='{tenant['tenant_id']}'""")
    return dict(tenant, account=account)


def queue_create(w, tenant, key, **changes):
    return w.request('POST', '/v1/machines', dict(w.create_body(tenant), **changes), tenant, key, status=202)['id']


def incomplete_passes(w, account, count=2):
    eventually(lambda: len([e for e in events(w.engine, 'account_pass_complete')
                            if e['provider_account'] == account and not e['complete']]) >= count, seconds=30)


def record_status(w, account, status, key):
    observed = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    return operator(w, f'/v1/provider-accounts/{account}/actions/record-status',
                    dict(status=status, observed_at=observed, operator_ref=f'ref-{key}'), key)


def restarted_summary(w):
    """Kill and restart the engine: the one summary it logs, without the event name."""
    kill_engine(w)
    w.start_engine()
    eventually(lambda: events(w.engine, 'startup_summary'), seconds=40)
    seen = len(events(w.engine, 'account_pass_begun'))
    eventually(lambda: len(events(w.engine, 'account_pass_begun')) > seen + 1, seconds=30)
    (summary,) = events(w.engine, 'startup_summary')  # later sweeps log no other
    return {k: v for k, v in summary.items() if k != 'event'}


def assert_stalled_cleanup(test, w, create):
    """API-63, OPS-48: the machine's cleanup fails without a provider request and its episode waits for
    an operator in OPS-26's listing, with the engine still running."""
    (machine,) = snapshot(w, create)['machines']
    (episode,) = eventually(lambda: [e for e in operator(w, '/v1/episodes', method='GET')['episodes']
                                     if e['machine_id'] == machine['id'] and e['state'] == 'stalled'])
    test.assertEqual(episode['reasons'], ['late_attach_cleanup'])
    attempt = episode['current_operation_id']
    error = json.loads(w.h.sql(f"SELECT error::text FROM provisiond.operations WHERE id='{attempt}'"))
    test.assertEqual((w.status(attempt), error['kind'], error['details']['reason']),
                     ('failed', 'conflict', 'account_terminated'))
    test.assertIsNone(w.engine.poll())


@iteration_only
class StartupTests(unittest.TestCase):
    def run(self, result=None):
        # A failed subtest raises nothing in its case, so the report takes the whole test's verdict.
        result = result or self.defaultTestResult()
        known, failures = set(REPORT['cases']), len(result.failures) + len(result.errors)
        super().run(result)
        if len(result.failures) + len(result.errors) > failures:
            REPORT['cases'].update(dict.fromkeys(set(REPORT['cases']) - known, 'fail'))
        return result

    def assert_waits(self, w, create, tenant):
        self.assertEqual(operation(w, create), WAITING)
        self.assertEqual(w.request('GET', f'/v1/operations/{create}', tenant=tenant)['status'], 'queued')
        self.assertEqual(external(w, create), [], 'a waiting create sends nothing')

    def test_only_the_accounts_own_creates_wait(self):
        with case('startup_wait'), cleanup_workflow() as w:
            owner, waiting, other = (tenant_of(w, *t) for t in (
                ('sim-a', 'wait-owner'), ('sim-a', 'wait-a'), ('sim-b', 'wait-b')))
            keeper = tenant_of(w, 'sim-a', 'wait-keeper')
            # Keep a settled create whose history can retire while its commitment stays open.
            w.provider_control(mode='unowned_key_reply')
            kept = queue_create(w, keeper, 'wait-kept')
            w.wait_status(kept, 'succeeded')
            w.provider_control(mode='normal')
            self.assertFalse(snapshot(w, kept)['operation']['request_summary'].get('temporary_key_ids'))
            faults = dict(throttled=dict(key_list_fault=dict(account='sim-a', fault='rate_limited')),
                          unreachable=dict(unreachable_account='sim-a'))
            for name, fault in faults.items():
                with self.subTest(fault=name):
                    bought = queue_create(w, owner, f'wait-owned-{name}')
                    w.wait_status(bought, 'succeeded')
                    (key,) = registrations(w, bought)
                    kill_engine(w)
                    create = queue_create(w, waiting, f'wait-create-{name}')
                    elsewhere = queue_create(w, other, f'wait-other-{name}')
                    delete = deletion(w, owner, snapshot(w, bought)['machines'][0]['id'], f'wait-delete-{name}')
                    w.provider_control(evidence=dict(operation=None), **fault)
                    w.start_engine()
                    w.wait_status(elsewhere, 'succeeded')
                    eventually(lambda: w.status(delete) not in ('queued', 'running'))
                    self.assertGreater(int(w.h.sql(
                        f"SELECT claim_number FROM provisiond.operations WHERE id='{delete}'")), 0)
                    incomplete_passes(w, 'sim-a')
                    self.assert_waits(w, create, waiting)
                    self.assertEqual(deletes(w, key), [], 'an incomplete pass licenses no deletion')
                    w.provider_control(key_list_fault=None, unreachable_account=None)
                    w.wait_status(create, 'succeeded')
                    self.assertTrue(claimed_after_wait(w, create, 'sim-a'))
                    if name == 'throttled':
                        eventually(lambda: deletes(w, key))

            # A predecessor's complete pass ends nothing for its successor.
            kill_engine(w)
            waiting = tenant_of(w, 'sim-a', 'wait-successor')
            create = queue_create(w, waiting, 'wait-successor')
            late = tenant_of(w, 'sim-a', 'wait-late')
            refused = queue_create(w, late, 'wait-refused')
            w.h.sql(f"UPDATE provisiond.operations SET available_at=now()+interval '1 hour' WHERE id IN ('{create}','{refused}')")
            restart(w, 'sim-a')

            # CNF-188: the pass has completed, and the account is lost before the claim. That create fails and releases
            # its own. Each commitment has one record of what the operator carries, and no tenant's money moves.
            books = "SELECT md5(string_agg(l::text,'' ORDER BY id)) FROM provisiond.ledger_entries l"
            entries, held = w.h.sql(books), {op: snapshot(w, op) for op in (kept, refused)}
            record_status(w, 'sim-a', 'account_unreachable', 'wait-lost')
            w.h.sql(f"UPDATE provisiond.operations SET available_at=now() WHERE id='{refused}'")
            w.wait_status(refused, 'failed')
            self.assertEqual(operation(w, refused), ['failed', 1, 'closed', False])
            self.assertEqual(external(w, refused), [])
            self.assertEqual(snapshot(w, kept)['commitment']['state'], 'open')
            num, den = json.loads(w.h.sql("""SELECT jsonb_build_array(value->'rate_num',value->'rate_den')
                FROM provisiond.current_rates WHERE currency='USD' AND available"""))
            records = {op: [['sim-a', kind, subject, -(-held[op]['commitment']['reserved_sats'] * den // num), 'USD', num, den]]
                       for op, kind, subject in ((kept, 'machine', held[kept]['machines'][0]['id']),
                                                 (refused, 'operation', refused))}
            self.assertEqual({op: carried(w, op) for op in records}, records)
            self.assertEqual(w.h.sql(books), entries)
            record_status(w, 'sim-a', 'healthy', 'wait-found')
            kill_engine(w)
            w.h.sql(f"UPDATE provisiond.operations SET available_at=now() WHERE id='{create}'")
            w.provider_control(key_list_fault=dict(account='sim-a', fault='rate_limited'))
            w.start_engine()
            incomplete_passes(w, 'sim-a')
            self.assert_waits(w, create, waiting)
            # CNF-188: a refusing status claims nothing for the create either, and keeps its reservation.
            record_status(w, 'sim-a', 'account_unreachable', 'wait-unreachable')
            behind = deletion(w, keeper, snapshot(w, kept)['machines'][0]['id'], 'wait-behind')
            eventually(lambda: w.status(behind) not in ('queued', 'running'))
            self.assertGreater(operation(w, behind)[1], 0)
            self.assert_waits(w, create, waiting)
            # API-63: termination settles a waiting create and releases it, still with no request. It
            # counts every commitment it closes, also one whose operation retention has pruned.
            retire(w, kept)
            opened = "SELECT count(*) FROM provisiond.commitments WHERE state='open'"
            before = int(w.h.sql(opened))
            self.assertEqual({op: carried(w, op) for op in records}, records, 'one record for each commitment')
            released = record_status(w, 'sim-a', 'terminated', 'wait-terminated')['commitments_released']
            self.assertGreater(released, 1)
            self.assertEqual(released, before - int(w.h.sql(opened)))
            state = snapshot(w, create)
            self.assertEqual((state['operation']['status'], state['operation']['claim_number'],
                              state['commitment']['state'], state['commitment']['reserved_sats']),
                             ('failed', 0, 'closed', 0))
            self.assertEqual(external(w, create), [])

    def test_a_direct_read_without_an_answer_completes_no_pass(self):
        with case('direct_read'), cleanup_workflow() as w:
            owner, waiting = tenant_of(w, 'sim-a', 'direct-owner'), tenant_of(w, 'sim-a', 'direct-wait')
            bought = queue_create(w, owner, 'direct-owned')
            w.wait_status(bought, 'succeeded')
            (machine,) = snapshot(w, bought)['machines']
            kill_engine(w)
            create = queue_create(w, waiting, 'direct-create')
            past_window(w, bought)
            w.provider_control(remove_resource=machine['external_id'])
            for direct, kind in (('failed', 'network'), ('unclear', 'provider')):
                with self.subTest(direct=direct):
                    w.provider_control(evidence=dict(operation=None, direct=direct))
                    w.start_engine()
                    (summary,) = eventually(lambda: events(w.engine, 'startup_summary'))
                    self.assertEqual(summary['accounts_waiting'], [dict(provider_account='sim-a', error_kind=kind)])
                    incomplete_passes(w, 'sim-a')
                    self.assert_waits(w, create, waiting)
                    self.assertIsNone(snapshot(w, bought)['machines'][0]['meter_stopped_at'])
                    kill_engine(w)
            w.provider_control(evidence=dict(operation=None))
            w.start_engine()
            w.wait_status(create, 'succeeded')
            self.assertIsNotNone(snapshot(w, bought)['machines'][0]['meter_stopped_at'])

            # STO-54: nor is it the second pass a recovery waits for, which reads directly. A pass with
            # no key listing is neither its first nor its second.
            past_window(w, create)
            w.provider_control(remove_resource=snapshot(w, create)['machines'][0]['external_id'])
            for name, fault, passed in (
                    ('direct', dict(evidence=dict(operation=None, direct='failed')), {'sim-a': False, 'sim-b': True}),
                    ('keys', dict(evidence=dict(operation=None),
                                  key_list_fault=dict(account='sim-a', fault='provider')), {'sim-b': True})):
                with self.subTest(recovery=name):
                    w.provider_control(**fault)
                    w.h.sql("""UPDATE provisiond.recovery_incidents SET closed_at=clock_timestamp();
                        INSERT INTO provisiond.recovery_incidents(id,legacy) VALUES(gen_random_uuid(),true)""")
                    recorded = """SELECT COALESCE(jsonb_object_agg(provider_account,second_completed_at IS NOT NULL),'{}')
                        FROM provisiond.recovery_account_passes JOIN provisiond.recovery_incidents i ON i.id=incident_id
                        WHERE i.closed_at IS NULL"""
                    eventually(lambda: json.loads(w.h.sql(recorded)).get('sim-b'), seconds=30)

                    def ended():
                        return len([e for e in events(w.engine, 'account_pass_complete')
                                    if e['provider_account'] == 'sim-a'])
                    seen = ended()
                    eventually(lambda: ended() >= seen + 3)
                    self.assertEqual(json.loads(w.h.sql(recorded)), passed)

    def test_a_window_widened_during_a_pass_records_no_absence(self):
        # STO-53/54: a sample committed while the pass waits on its listing widens the window it may use.
        with case('widened_window'), cleanup_workflow() as w:
            bought = queue_create(w, tenant_of(w, 'sim-a', 'widened'), 'widened-window')
            w.wait_status(bought, 'succeeded')
            kill_engine(w)
            (machine,) = snapshot(w, bought)['machines']
            w.provider_control(remove_resource=machine['external_id'], evidence=dict(operation=None))
            w.h.sql(f"""UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '3 hours'
                WHERE id='{bought}'""")
            # The first sample, committed while the listing waits, leaves the recovery's second pass too
            # early. The next, committed while the machine's direct read waits, leaves only that read so.
            for first, sample, second, held, path in (
                    ('30 minutes', '1 hour', False, 'hold-enumerate', '/enumerate'),
                    ('5 hours', '4 hours', True, 'hold-reconciliation', '/get')):
                with self.subTest(first=first, sample=sample):
                    hold = w.h.root/'provider'/held
                    w.h.sql(f"""UPDATE provisiond.recovery_incidents SET closed_at=clock_timestamp();
                        INSERT INTO provisiond.recovery_incidents(id,restore_instant,history_evidence_ref,history_evidence,
                            rederivation_seconds,derivation_gap,steps_completed,grace_ends_at)
                        VALUES(gen_random_uuid(),clock_timestamp(),'fixture','{{}}',3600,1,3,clock_timestamp()+interval '1 hour');
                        INSERT INTO provisiond.recovery_account_passes(incident_id,provider_account,first_completed_at)
                        SELECT id,'sim-a',clock_timestamp()-interval '{first}' FROM provisiond.recovery_incidents
                        WHERE closed_at IS NULL""")
                    mark = len(w.external()['events'])
                    hold.touch()
                    w.start_engine()
                    eventually(lambda: any(e['stage'] in ('request_held', 'resolution_read_held') and e['account'] == 'sim-a'
                                           and e['path'] == path for e in w.external()['events'][mark:]))
                    w.h.sql(f"""INSERT INTO provisiond.provider_observations
                        VALUES('sim-a',gen_random_uuid(),clock_timestamp()-interval '{sample}',clock_timestamp())""")
                    hold.unlink()
                    eventually(lambda: any(e['provider_account'] == 'sim-a' and e['complete']
                                           for e in events(w.engine, 'account_pass_complete')))
                    kill_engine(w)
                    stamped = w.h.sql("""SELECT second_completed_at IS NOT NULL FROM provisiond.recovery_account_passes
                        JOIN provisiond.recovery_incidents i ON i.id=incident_id
                        WHERE i.closed_at IS NULL AND provider_account='sim-a'""")
                    stopped = snapshot(w, bought)['machines'][0]['meter_stopped_at']
                    self.assertEqual((stopped, stamped), (None, 't' if second else 'f'))

    def test_a_window_widened_during_a_sweep_settles_nothing(self):
        # PRV-36: as above, for the direct reads of a lost create and of an accepted delete. A deferred
        # create keeps the match and charges its searches found, through a deferred empty search too, and
        # a charge books a deficiency only on a direct read of its resource.
        with case('widened_resolution'), cleanup_workflow() as w:
            owner = tenant_of(w, 'sim-a', 'widened-owner')
            bought = queue_create(w, owner, 'widened-bought')
            w.wait_status(bought, 'succeeded')
            kill_engine(w)
            delete = deletion(w, owner, snapshot(w, bought)['machines'][0]['id'], 'widened-delete')
            create = queue_create(w, tenant_of(w, 'sim-a', 'widened-other'), 'widened-create')
            present = queue_create(w, tenant_of(w, 'sim-a', 'widened-present'), 'widened-present')
            hold = w.h.root/'provider/hold-reconciliation'
            hold.touch()
            w.provider_control(evidence=dict(operation=None))
            w.provider_control(mode='drop_reply', evidence=dict(operation=delete, delete='acceptance_not_applied'))
            w.start_engine()
            for op in (delete, create, present):
                w.wait_status(op, 'needs_reconciliation')
            kill_engine(w)
            made, made_present = [[dict(e['value'], setup_fee_charged=True, first_unit_charged=True)
                                   for e in external(w, op) if e['stage'] == 'resource_created'][0]
                                  for op in (create, present)]
            w.provider_control(mode='normal')
            for op, charged in ((create, made), (present, made_present)):
                w.provider_control(evidence=dict(operation=op, search='normal', direct='absent', resources=[charged]))
            w.h.sql("UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '3 hours'")
            mark = len(w.external()['events'])
            w.start_engine()
            eventually(lambda: any(e['stage'] == 'resolution_read_held' for e in w.external()['events'][mark:]))
            w.h.sql("""INSERT INTO provisiond.provider_observations
                VALUES('sim-a',gen_random_uuid(),clock_timestamp()-interval '4 hours',clock_timestamp())""")
            hold.unlink()
            eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) > 1)
            self.assertEqual([w.status(op) for op in (delete, create, present)], ['needs_reconciliation'] * 3)
            self.assertEqual(w.h.sql(f"""SELECT resolution_attempted_at IS NOT NULL FROM provisiond.operations
                WHERE id='{delete}'"""), 't')
            def kept_evidence(matches):
                self.assertEqual(snapshot(w, create)['commitment']['state'], 'open')
                kept = json.loads(w.h.sql(f"""SELECT error->'details'->>'reconciliation' FROM provisiond.operations
                    WHERE id='{create}'"""))
                self.assertEqual({k: kept[k] for k in ('matches', 'single_match', 'setup_fee_charged', 'first_unit_charged')},
                                 dict(matches=matches, single_match=True, setup_fee_charged=True, first_unit_charged=True))
                self.assertIn(made['external_id'], kept['provider_identifiers'])
            kept_evidence(1)
            # OPS-33: deferred again on a search that no longer finds the machine, the create keeps that
            # match, and the negative window releases nothing.
            kill_engine(w)
            w.provider_control(remove_resource=made['external_id'], evidence=dict(operation=create, search='empty'))
            w.h.sql(f"""UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '5 hours'
                WHERE id='{create}'""")
            hold.touch()
            mark = len(w.external()['events'])
            w.start_engine()
            eventually(lambda: any(e['stage'] == 'resolution_read_held' for e in w.external()['events'][mark:]))
            w.h.sql("""INSERT INTO provisiond.provider_observations
                VALUES('sim-a',gen_random_uuid(),clock_timestamp()-interval '6 hours',clock_timestamp())""")
            hold.unlink()
            eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) > 1)
            searched = [e['evidence']['matches'] for e in events(w.engine, 'resolution_search') if e['operation'] == create]
            recorded = [e['deferred'] for e in events(w.engine, 'resolution_recorded') if e['operation'] == create]
            self.assertEqual((searched, recorded), ([0], [True]))
            self.assertEqual(w.status(create), 'needs_reconciliation')
            kept_evidence(0)
            # LDG-39/67: settled on an empty search, the create books no deficiency; the other create's
            # machine, read present, is observed and books none either.
            kill_engine(w)
            w.provider_control(evidence=dict(operation=present, search='normal', resources=[made_present]))
            w.h.sql(f"""UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '7 hours'
                WHERE id IN ('{create}','{present}')""")
            w.start_engine()
            w.wait_status(create, 'failed')
            w.wait_status(present, 'succeeded')
            self.assertEqual(w.h.sql(f"""SELECT count(*) FROM provisiond.operator_deficiencies
                WHERE operation_id IN ('{create}','{present}')"""), '0')

    def test_no_account_still_logs_one_summary(self):
        with case('no_account'), cleanup_workflow() as w:
            kill_engine(w)
            w.stop_api()
            w.h.sql('''DELETE FROM provisiond.offer_listings; DELETE FROM provisiond.provider_account_status;
                DELETE FROM provisiond.provider_accounts''')
            w.start_engine()
            eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) > 2)
            (summary,) = events(w.engine, 'startup_summary')
            self.assertEqual({v for k, v in summary.items() if k != 'event'}, {'none'})

    def test_a_slow_account_delays_no_other(self):
        with case('independent_passes'), cleanup_workflow() as w:
            lost_owner, other = tenant_of(w, 'sim-a', 'slow-owner'), tenant_of(w, 'sim-b', 'slow-other')
            w.provider_control(mode='drop_reply')
            lost = queue_create(w, lost_owner, 'slow-lost')
            w.provider_control(evidence=dict(operation=lost, search='incomplete'))
            w.wait_status(lost, 'needs_reconciliation')
            kill_engine(w)
            w.provider_control(mode='normal', evidence=dict(operation=None))
            past_window(w, lost)
            # No call on the held account times out during the case.
            w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{"read_seconds":60,"call_seconds":60}'
                WHERE account='sim-a'""")
            w.restart_api()
            create = queue_create(w, other, 'slow-create')
            hold = w.h.root/'provider/hold-account-sim-a'
            hold.touch()
            mark = len(w.external()['events'])
            w.start_engine()
            w.wait_status(create, 'succeeded')
            self.assertTrue(claimed_after_wait(w, create, 'sim-b'))
            since = [e for e in w.external()['events'][mark:] if e['account'] == 'sim-a'] if hold.exists() else []
            held = {e['path'] for e in since if e['stage'] == 'request_held'}
            waiting = {e['path'] for e in events(w.engine, 'provider_request_waiting') if e['provider_account'] == 'sim-a'}
            self.assertEqual(len(held), 1, 'PRV-41 one request is outstanding on the held account')
            self.assertLessEqual({'/enumerate', '/search'}, held | waiting)
            self.assertFalse([e for e in since if e['stage'] == 'request_released'], 'the account is still held')
            self.assertEqual(events(w.engine, 'startup_summary'), [], 'the summary waits for every first pass')
            hold.unlink()
            w.converged('sim-a')
            eventually(lambda: events(w.engine, 'startup_summary'))

    def test_a_create_attached_after_the_termination_ends_stalled(self):
        with case('late_attach'), cleanup_workflow() as w:
            tenant = tenant_of(w, 'sim-a', 'late-attach')
            w.provider_control(mode='drop_reply')
            create = queue_create(w, tenant, 'late-attach')
            w.provider_control(evidence=dict(operation=create, search='incomplete'))
            w.wait_status(create, 'needs_reconciliation')
            remote = next(e['resource'] for e in external(w, create) if e['stage'] == 'resource_created')
            record_status(w, 'sim-a', 'terminated', 'late-terminated')
            self.assertEqual(snapshot(w, create)['commitment']['state'], 'open',
                             'a potentially dispatched create keeps its commitment')
            operator(w, f'/v1/operations/{create}/actions/resolve',
                     dict(resolution='observed', external_id=remote, operator_ref='late-observed'), 'late-observed')
            assert_stalled_cleanup(self, w, create)

    def test_an_upgrade_stops_every_account_that_may_share_a_refused_credential(self):
        with case('upgrade'), cleanup_workflow() as w:
            h = w.h
            kill_engine(w)
            w.stop_api()

            def upgraded(digest):
                """Migrate a schema-13 store whose first LNVPS account met the refusal, if any."""
                releases = h.sql("""SELECT jsonb_agg(to_jsonb(m)) FROM provisiond.schema_migrations m
                    WHERE version<=13""")
                h.sql('DROP SCHEMA provisiond CASCADE; CREATE SCHEMA provisiond AUTHORIZATION migrator')
                h.sql("""CREATE TABLE provisiond.schema_migrations(version bigint PRIMARY KEY,
                    semantics bigint NOT NULL, completed_at timestamptz NOT NULL DEFAULT transaction_timestamp());
                    """ + '\n'.join(path.read_text() for path in sorted(Path('migrations').glob('*.sql'))[:13]),
                      role='migrator')
                h.sql(f"""INSERT INTO provisiond.schema_migrations SELECT *
                      FROM jsonb_populate_recordset(NULL::provisiond.schema_migrations,'{releases}');
                    INSERT INTO provisiond.provider_accounts(account,assignable,descriptor)
                      SELECT a,false,jsonb_build_object('kind',k) FROM (VALUES('label-a','lnvps'),('label-b','lnvps'),
                        ('lost','lnvps'),('other','simulator')) v(a,k);
                    UPDATE provisiond.provider_account_status SET source='provider',
                      status=CASE provider_account WHEN 'lost' THEN 'terminated' ELSE 'healthy' END,
                      rejected_lnvps_credentials=CASE provider_account WHEN 'label-a' THEN '{digest}' ELSE '{{}}' END::text[]""")
                binary(h, 'migrate', role='migrator')
                return json.loads(h.sql("""SELECT jsonb_object_agg(provider_account,status||' '||source)
                    FROM provisiond.provider_account_status"""))
            stopped, kept = 'credentials_rejected driver_observation', 'healthy operator_record'
            rest = dict(lost='terminated operator_record', other=kept)
            self.assertEqual(upgraded('{refused}'), dict(rest, **{'label-a': stopped, 'label-b': stopped}))
            self.assertEqual(upgraded('{}'), dict(rest, **{'label-a': kept, 'label-b': kept}))

    def test_summary_names_what_needs_a_person(self):
        with case('startup_summary'), cleanup_workflow() as w:
            h = w.h
            tenant = tenant_of(w, 'sim-a', 'summary')
            w.provider_control(mode='drop_reply')
            create = queue_create(w, tenant, 'summary-create', hostname='summary-distinct-host',
                                  labels=dict(note='summary-distinct-label'))
            w.wait_status(create, 'needs_reconciliation')
            remote = next(e['resource'] for e in external(w, create) if e['stage'] == 'resource_created')
            w.provider_control(mode='normal', remove_resource=remote,
                               evidence=dict(operation=create, search='in_progress'))
            w.provider_control(evidence=dict(operation=None))
            none = {field: 'none' for field in SUMMARY_FIELDS}
            unresolved = [dict(operation=create, kind='create_machine')]
            distinct = dict(id='summary-distinct-id', name='summary-distinct-name', operation='summary-distinct-tag',
                            fingerprint='SHA256:summary-distinct', account='sim-a')
            planted = [('identifier', distinct, dict(identifier=distinct['id'])),
                       ('name', dict(distinct, id=distinct['name']), dict(count=1)),
                       ('fingerprint', dict(distinct, id=distinct['fingerprint']), dict(count=1))]
            for kind, key, shown in planted:
                with self.subTest(key=kind):
                    w.provider_control(stale_keys=[key])
                    summary = restarted_summary(w)
                    self.assertEqual(summary, dict(none, needs_reconciliation=unresolved, unowned_resources=[
                        dict(provider_account='sim-a', resource_kind='key', **shown)]))
            w.provider_control(stale_keys=[])
            expected = dict(none, needs_reconciliation=unresolved)
            # The resolution sweep stamps an unresolved operation each time it reads it.
            store = ("SELECT md5(string_agg(t::text,'|' ORDER BY t::text)) FROM "
                     "(SELECT to_jsonb(d) t FROM provisiond.operator_deficiencies d UNION ALL "
                     "SELECT to_jsonb(c) FROM provisiond.channel_closures c UNION ALL "
                     "SELECT to_jsonb(l) FROM provisiond.ledger_entries l UNION ALL "
                     "SELECT to_jsonb(o)-'resolution_attempted_at' FROM provisiond.operations o) rows")

            def second(**fault):
                w.provider_control(**fault)
                return restarted_summary(w)['accounts_waiting']
            self.assertEqual(second(unreachable_account='sim-b'),
                             [dict(provider_account='sim-b', error_kind='network')])
            record_status(w, 'sim-b', 'credentials_rejected', 'summary-stopped')
            self.assertEqual(second(unreachable_account=None),
                             [dict(provider_account='sim-b', error_kind='authentication')])
            self.assertEqual({e['provider_account'] for e in events(w.engine, 'account_pass_begun')}, {'sim-a'})

            # OPS-15's third and fifth entries, listed while open and gone once ended.
            record_status(w, 'sim-b', 'healthy', 'summary-healthy')
            outage = h.sql(f"""INSERT INTO provisiond.operator_deficiencies(provider_account,subject_kind,subject_id,
                    operation_id,cause,absorbed_seconds,native_minor,currency,idempotency_key,absorbed_from)
                VALUES('sim-a','operation','{create}','{create}','rate_outage',0,1,'USD','summary-outage',clock_timestamp())
                RETURNING id""").splitlines()[0]
            h.sql("""INSERT INTO provisiond.channel_closures(provider_account,channel,closed_until)
                VALUES('sim-b','orders',clock_timestamp()+interval '1 hour')
                ON CONFLICT(provider_account,channel) DO UPDATE SET closed_until=excluded.closed_until""")
            before = h.sql(store)
            summary = restarted_summary(w)
            self.assertEqual(h.sql(store), before, 'the summary writes nothing')
            (closure,) = summary.pop('closed_ordering_channels')
            self.assertEqual((closure['provider_account'], closure['channel'], set(closure)),
                             ('sim-b', 'orders', {'provider_account', 'channel', 'closed_until'}))
            self.assertEqual(summary.pop('open_rate_outages'),
                             [dict(id=outage, subject_kind='operation', subject_id=create)])
            self.assertEqual(summary, {k: v for k, v in expected.items() if k in summary})
            h.sql("UPDATE provisiond.channel_closures SET closed_until=clock_timestamp()")
            h.sql(f"UPDATE provisiond.operator_deficiencies SET absorbed_until=absorbed_from WHERE id='{outage}'")
            self.assertEqual(restarted_summary(w), expected)

            # An account recorded terminated during its first pass, then before the restart.
            kill_engine(w)
            w.provider_control(enumeration_delay=dict(account='sim-b', seconds=.8))
            w.start_engine()
            eventually(lambda: any(e['provider_account'] == 'sim-b' for e in events(w.engine, 'account_pass_begun')))
            record_status(w, 'sim-b', 'terminated', 'summary-terminated')
            (summary,) = eventually(lambda: events(w.engine, 'startup_summary'))
            self.assertEqual(summary['accounts_waiting'], 'none')
            self.assertFalse(any(e['provider_account'] == 'sim-b' for e in events(w.engine, 'startup_wait_ended')),
                             'the account was terminated before its pass completed')
            w.provider_control(enumeration_delay=None)
            self.assertEqual(restarted_summary(w), expected)


def write_report():
    root = Path(os.environ.get('PROVISIOND_HARNESS_ROOT', '.'))
    target = Path(os.environ.get('PROVISIOND_RESTART_REPORT') or root/'restart-journey-report.json')
    git = lambda *args: subprocess.run(['git', *args], capture_output=True, text=True).stdout.strip()
    paths = {path: REPORT['paths'].get(path, dict(outcome='not run')) for path in PATHS}
    cases = dict.fromkeys(CASES, 'not run') | REPORT['cases']
    passed = (all(path['outcome'] == 'pass' for path in paths.values())
              and all(outcome == 'pass' for outcome in cases.values()))
    target.write_text(json.dumps(dict(
        item='CNF-388 (subset)', specification_commit=harness.SPEC, implementation_commit=git('rev-parse', 'HEAD'),
        clean_tree=git('status', '--porcelain') == '', live=False, result='pass' if passed else 'fail',
        fixture='loopback LNVPS fixture, provider simulator, external payer fixture and private PostgreSQL',
        paths=paths, cases=cases,
        timings=dict(note='seconds on one local loopback machine, from engine launch, polled every 50 ms',
                     **REPORT['timings'])), indent=2) + '\n')


def load_tests(_loader, tests, _pattern):
    if tests.countTestCases() == 0:
        write_report()
    return tests


def tearDownModule():
    write_report()


if __name__ == '__main__':
    unittest.main()
