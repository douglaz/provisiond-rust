"""CNF-386: the offline canary drill for a `pay_first` channel (PRV-51, STO-61, OVR-20, OPS-15, LDG-39,
LDG-7, WIR-54, PRV-9, OPS-32).

One command runs the clean path and each fault on its own, against the loopback LNVPS fixture and an
external payer fixture, with no real provider account, signing key, wallet or spend:

    python3 -m unittest discover -s tests/postgres -p test_canary_drill.py

The run writes a report naming, for each path, its outcome, its listings, its billing read and its
invoice count, to PROVISIOND_DRILL_REPORT or else canary-drill-report.json under the harness root, and
beside it admission-record-draft.json, a draft with the fields the pilot rule lists (OVR-20, ADR-0049).
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from fcntl import LOCK_EX, flock
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from threading import Event
import unittest
from urllib.request import urlopen

import harness
from harness import eventually
from test_billing_journey import billing
from test_lnvps_journey import (SimulatedPayer, account_passes, disable_orders, iteration_only, lnvps_database,
                                simulated_invoice, submit_order)
from w5 import snapshot
from w6 import deletion, operator

PATHS = ('clean', 'kill_after_order', 'kill_after_invoice_marker', 'orders_disabled_while_queued',
         'duplicate_payer')
REPORT = {}
CONFIGURATION = {}
# The kill-after-marker path's invoice outlives one pass after the restart, then expires.
INVOICE_SECONDS = 25


class DrillPayer(SimulatedPayer):
    """PRV-51 step 4: a fixture payer with its own durable pending-payment record."""

    def __init__(self, root, read_payable, submit):
        super().__init__(10_001, read_payable)
        self.journal = root / 'drill-payments.sqlite'
        self.lock = root / 'drill-payer.lock'
        self.submit = submit

    def pay(self, operation, approval, invoice, *, started=None):
        payment_hash = invoice[0]
        with self.lock.open('a') as lock:
            if started is not None:
                started.set()
            flock(lock, LOCK_EX)
            with closing(sqlite3.connect(self.journal)) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS payment (
                    hash TEXT PRIMARY KEY, status TEXT NOT NULL)""")
                if db.execute("SELECT status FROM payment WHERE hash=?", (payment_hash,)).fetchone():
                    return 'duplicate'
                outcome = super().pay(operation, approval, invoice)
                if outcome != 'paid':
                    return outcome
                db.execute("INSERT INTO payment VALUES (?, 'pending')", (payment_hash,))
                db.commit()
                if not self.submit(payment_hash):
                    return 'pending'
                db.execute("UPDATE payment SET status='paid' WHERE hash=?", (payment_hash,))
                db.commit()
                return 'paid'


def drill_payment(test, journey, operation, invoice, duplicate):
    """On the fault path, overlap a second payer with a submitted payment whose reply is lost."""
    submissions = []
    submitted, second_started = Event(), Event()

    def submit(payment_hash):
        # Opening a second connection shows the reservation committed before rail submission.
        with closing(sqlite3.connect(first.journal)) as db:
            test.assertEqual(db.execute("SELECT status FROM payment WHERE hash=?",
                                        (payment_hash,)).fetchone(), ('pending',))
        submissions.append(payment_hash)
        submitted.set()
        if duplicate:
            test.assertTrue(second_started.wait(10), 'the second payer did not start')
        return not duplicate

    first = DrillPayer(journey.h.root, journey.payable_invoice, submit)
    approval = (operation, invoice[0])
    if duplicate:
        def invoke_second():
            second = DrillPayer(journey.h.root, journey.payable_invoice, submit)
            return second.pay(operation, approval, invoice, started=second_started)

        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(first.pay, operation, approval, invoice)
            test.assertTrue(submitted.wait(10), 'the first payer did not submit')
            two = pool.submit(invoke_second)
            test.assertEqual((one.result(timeout=10), two.result(timeout=10)), ('pending', 'duplicate'))
    else:
        test.assertEqual(first.pay(operation, approval, invoice), 'paid')
    test.assertEqual(submissions, [invoice[0]], 'exactly one rail submission')
    return len(submissions)


def fixture_get(journey, path):
    with urlopen(journey.args.base_url + path, timeout=5) as reply:
        return json.loads(reply.read())['data']


def kill_engine(w):
    """Kill the engine process outright: no shutdown path runs."""
    process = w.engine
    process.kill()
    process.wait(timeout=10)
    w.engine = None


def recorded_keys(w, op):
    return snapshot(w, op)['operation']['request_summary'].get('temporary_key_ids', [])


def registration_witness(journey, op):
    """PRV-9: compare the provider listing with the committed operation row."""
    (key,) = fixture_get(journey, '/api/v1/ssh-key')
    assert key['name'] == op
    assert recorded_keys(journey.workflow, op) == [str(key['id'])]
    return key['id']


def invoice_requests(upstream):
    return sum(c for (m, p, _), c in upstream.requests.items() if (m, p) == ('GET', '/api/v1/vm/1/renew'))


def kill_before_invoice(journey, upstream, op):
    """CNF-388's first kill point: the provider accepted the unpaid order, its row holds the order and
    the key's registration, and no invoice has been requested. Returns the registration."""
    w, seen = journey.workflow, {}
    upstream.invoice_issued = False

    def before_renewal_off():
        seen['witness'] = registration_witness(journey, op)
        seen['steps'] = set(journey.steps_for(op))
        kill_engine(w)
    upstream.before_renewal_off = before_renewal_off
    w.start_engine()
    eventually(lambda: 'steps' in seen and w.engine is None)
    upstream.before_renewal_off = lambda: None
    assert 'order' in seen['steps'] and 'invoice_requested' not in seen['steps'], seen
    return seen['witness']


def money(h, op):
    rows = h.sql(f"""SELECT COALESCE(jsonb_agg(kind ORDER BY seq),'[]')::text FROM provisiond.ledger_entries
        WHERE operation_id='{op}' AND kind IN ('first_unit_debit','setup_fee_debit')""")
    deficiencies = h.sql(f"""SELECT COALESCE(jsonb_agg(cause ORDER BY id),'[]')::text
        FROM provisiond.operator_deficiencies WHERE operation_id='{op}'
          AND cause IN ('unrecoverable_first_unit','unrecoverable_setup_fee')""")
    return json.loads(rows), json.loads(deficiencies)


def resolve_absent(journey, op, ref):
    """PRV-51 step 6: once a provider read shows no invoice of the order able to settle, the operator,
    whose payer's record shows no payment, resolves the create absent and it is released in full."""
    w = journey.workflow
    proof = eventually(lambda: (read := journey.steps_for(op).get('resolution_read'))
                       and read['all_unpaid_expired'] and read, seconds=60)
    operator(w, f'/v1/operations/{op}/actions/resolve', dict(resolution='absent', operator_ref=ref),
             f'{ref}-resolution')
    state = snapshot(w, op)
    assert state['operation']['status'] == 'failed' and state['operation']['resolution'] == 'absent'
    assert (state['commitment']['state'], state['commitment']['reserved_sats']) == ('closed', 0)
    return proof


@iteration_only
class CanaryDrillTests(unittest.TestCase):
    @contextmanager
    def drill(self, path):
        REPORT[path] = dict(outcome='fail')
        with lnvps_database() as fixture:
            yield fixture
        REPORT[path]['outcome'] = 'pass'

    def finish(self, path, journey, upstream, op, *, record, paid):
        """Each path's final assertions (CNF-386) and its report entry."""
        h, w = journey.h, journey.workflow
        machines, keys = fixture_get(journey, '/api/v1/vm'), fixture_get(journey, '/api/v1/ssh-key')
        self.assertEqual((machines, keys), ([], []), 'the fixture account ends empty')
        registration = record.get('registration')
        if registration is not None:
            self.assertEqual(upstream.deleted_keys, [registration], 'the sweep deleted the recorded registration')
        invoices = invoice_requests(upstream)
        self.assertLessEqual(invoices, 1, 'at most one invoice request')
        # WIR-54: the account's derived amounts equal the drill's own record of costs and payments.
        read = billing(w)
        currencies = {c['currency']: c for c in read['currencies']}
        btc = currencies.get('BTC', dict(balance_minor=0, accrual_minor=0))
        cost = sum(record['costs'])
        unpaid = cost - sum(record['payments'])
        self.assertEqual((btc['balance_minor'], btc['accrual_minor']), (unpaid, unpaid), read['currencies'])
        # The read's retained attribution for this order names the drill's own invoice and payment.
        order = next((o for o in read['pay_first_orders'] if o['operation_id'] == op), None)
        invoice_msat = order and order['decoded_invoice_msat']
        paid_msat = order and order['payment'] and order['payment']['amount_msat']
        self.assertEqual(paid_msat, str(record['payments'][0]) if record['payments'] else None)
        if paid:
            self.assertEqual(invoice_msat, str(record['costs'][0]))
        # LDG-39/LDG-7: one debit or one deficiency for each nonzero component of a paid invoice,
        # never both; neither for a zero component or a path with no paid invoice. LNVPS's setup
        # fee is zero.
        debits, deficiencies = money(h, op)
        if paid:
            self.assertEqual((debits, deficiencies), (['first_unit_debit'], []))
        else:
            self.assertEqual((debits, deficiencies), ([], []))
        status = snapshot(w, op)['operation']
        CONFIGURATION.setdefault('account', {k: v for k, v in w.account.items()
                                             if k not in ('base_url', 'credential_name')})
        CONFIGURATION.setdefault('offer', {k: journey.offer.get(k) for k in (
            'id', 'currency', 'recurring_price', 'recurring_period', 'setup_fee', 'period_seconds')})
        REPORT[path] = dict(
            outcome='fail', operation_status=status['status'], resolution=status.get('resolution'),
            registration=None if registration is None else str(registration), sweep_deleted_keys=list(upstream.deleted_keys),
            listings=dict(machines=machines, keys=keys),
            billing=dict(currencies=read['currencies'], coverage_complete=read['coverage']['complete'],
                         order=None if order is None else dict(decoded_invoice_msat=invoice_msat,
                                                               payment_msat=paid_msat)),
            drill_record=dict(costs_minor=record['costs'], payments_minor=record['payments']),
            invoice_requests=invoices, provider_orders=sum(
                c for (m, p, _), c in upstream.requests.items() if (m, p) == ('POST', '/api/v1/vm')),
            rail_submissions=record.get('rail_submissions', 0), debits=debits, deficiencies=deficiencies)

    def paid_path(self, path, *, duplicate=False):
        with self.drill(path) as (journey, upstream):
            w, tenant = journey.workflow, journey.tenant
            # CNF-386: hold account enumeration until the operation's registration is witnessed.
            # OPS-15: the engine's first complete pass comes before the create.
            w.converged('lab')
            upstream.enumeration_blocked = True
            op = submit_order(journey, f'drill-{path}')
            eventually(lambda: journey.payable_invoice(op))
            registration = registration_witness(journey, op)
            upstream.enumeration_blocked = False
            _, _, amount_msat = upstream.invoice
            submissions = drill_payment(self, journey, op, upstream.invoice, duplicate)
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'succeeded')
            (machine,) = snapshot(w, op)['machines']
            view = w.request('GET', f"/v1/machines/{machine['id']}", tenant=tenant)
            caller_key = w.create_body(tenant)['ssh_public_keys'][0]
            self.assertTrue(any(upstream.accepts_login(ip, caller_key) for ip in view['public_ips']),
                            'the delivered VM must accept the caller key')
            deleted = deletion(w, tenant, machine['id'], f'drill-{path}-delete')
            eventually(lambda: upstream.vm_delete_started)
            upstream.stage = 'gone'
            w.wait_status(deleted, 'succeeded')
            eventually(lambda: upstream.deleted_keys == [registration], seconds=60)
            self.finish(path, journey, upstream, op, paid=True,
                        record=dict(costs=[amount_msat], payments=[amount_msat], registration=registration,
                                    rail_submissions=submissions))

    def test_clean_path(self):
        self.paid_path('clean')

    def test_duplicate_payer_invocation_submits_once(self):
        self.paid_path('duplicate_payer', duplicate=True)

    def test_kill_after_order_acceptance(self):
        with self.drill('kill_after_order') as (journey, upstream):
            w = journey.workflow
            w.stop_engine()
            op = submit_order(journey, 'drill-kill-order')
            registration = kill_before_invoice(journey, upstream, op)
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            account_passes(w)
            self.assertEqual(upstream.deleted_keys, [], 'an unresolved create keeps its key')
            # CNF-386: the provider lists no invoice for the order, so the operator resolves it absent;
            # the provider then drops the unpaid order at its own expiry.
            proof = resolve_absent(journey, op, 'drill-kill-order')
            self.assertEqual((proof['payment_hashes'], proof['invoice_requested']), ([], False))
            upstream.stage = 'absent'
            eventually(lambda: upstream.deleted_keys == [registration], seconds=60)
            self.finish('kill_after_order', journey, upstream, op, paid=False,
                        record=dict(costs=[], payments=[], registration=registration))

    def test_kill_after_invoice_marker(self):
        with self.drill('kill_after_invoice_marker') as (journey, upstream):
            w = journey.workflow
            w.stop_engine()
            op = submit_order(journey, 'drill-kill-invoice')
            seen = {}

            def before_invoice_read():
                # The invoice issued now stays payable long enough for a pass after the restart.
                issued = datetime.now(timezone.utc)
                upstream.invoice = simulated_invoice(issued, expiry=INVOICE_SECONDS)
                upstream.payment_expires = (issued + timedelta(seconds=INVOICE_SECONDS)).isoformat()
                # STO-61: the marker committed before the request; kill before the reply arrives.
                seen['marker'] = 'invoice_requested' in journey.steps_for(op)
                seen['witness'] = registration_witness(journey, op)
                kill_engine(w)
            upstream.before_invoice_read = before_invoice_read
            w.start_engine()
            eventually(lambda: 'witness' in seen and w.engine is None)
            upstream.before_invoice_read = lambda: None
            self.assertTrue(seen['marker'])
            registration = seen['witness']
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            read = eventually(lambda: journey.steps_for(op).get('resolution_read'), seconds=60)
            self.assertEqual((read['payment_hashes'], read['all_unpaid_expired']), ([upstream.invoice[0]], False),
                             'the first pass reads the issued invoice while it can still settle')
            self.assertIsNone(journey.payable_invoice(op), 'no invoice reply was recorded')
            self.assertEqual(invoice_requests(upstream), 1, 'the restart requests no second invoice')
            proof = resolve_absent(journey, op, 'drill-kill-invoice')
            self.assertGreater(datetime.fromisoformat(proof['read_at']),
                               datetime.fromisoformat(upstream.payment_expires), 'the proof was read after the expiry')
            upstream.stage = 'absent'
            eventually(lambda: upstream.deleted_keys == [registration], seconds=60)
            self.finish('kill_after_invoice_marker', journey, upstream, op, paid=False,
                        record=dict(costs=[], payments=[], registration=registration))

    def test_orders_disabled_while_queued(self):
        with self.drill('orders_disabled_while_queued') as (journey, upstream):
            w = journey.workflow
            w.stop_engine()
            op = submit_order(journey, 'drill-stop')
            # OVR-20: restart with the account's allow_orders false; the queued create is refused
            # at its claim and sends no order.
            disable_orders(w, 'lab')
            w.wait_status(op, 'failed')
            account_passes(w)
            mutations = {p for m, p, _ in upstream.requests if m == 'POST'}
            self.assertFalse(mutations & {'/api/v1/ssh-key', '/api/v1/vm'},
                             'the refused create sends neither a key registration nor an order')
            self.finish('orders_disabled_while_queued', journey, upstream, op, paid=False,
                        record=dict(costs=[], payments=[]))


def admission_record(paths, provenance):
    """OVR-20/ADR-0049: a draft admission record with the fields the pilot rule lists, filled from
    this run. It is a draft for the operator to complete and someone else to review; it is not an
    admission, a go-ahead or a claim of live readiness."""
    stop = paths['orders_disabled_while_queued']
    claimed = {p: paths[p].get('operation_status') for p in ('kill_after_order', 'kill_after_invoice_marker')}
    invoice = next((p['drill_record']['costs_minor'][0] for p in paths.values()
                    if p.get('drill_record', {}).get('costs_minor')), None)
    return dict(
        status='draft: produced by the offline drill; not an admission and not a go-ahead', **provenance,
        configuration=CONFIGURATION or 'not observed (no path finished)',
        account=dict(kind=CONFIGURATION.get('account', {}).get('kind'), dedicated='operator to confirm (OVR-20 1)',
                     linked_accounts='operator to record any SEC-44 link (OVR-20 1)'),
        waiting_items=[dict(item='hosted canary authorization', reason='requires separate owner approval '
                            'and hosted provider evidence under OVR-20')],
        waiting_items_note='operator to complete from docs/conformance-map.md; nothing that bounds spend, '
                           'cleanup, the credential or recovery may wait (ADR-0049)',
        cap_and_evidence=dict(cap='operator states it before the first paid create (OVR-20 3, ADR-0052)',
                              drill_payer_cap_sats=10_001, drill_rail_submissions={
                                  p: v.get('rail_submissions', 0) for p, v in paths.items()}),
        first_order_worst_case=dict(
            fixture_invoice_msat=invoice, fixture_routing_fee_sats=1,
            basis='one month all-in price at the 31-day upper bound plus the routing fee (ADR-0052); '
                  'recompute from the hosted offer at admission'),
        records_to_read=dict(records=['provider account order and machine listings', 'billable attachments',
                                      'provider invoices and credit', 'independent payer journal'],
                             when=['before each approval', 'after each paid create once the listing can show it',
                                   'once each cancellation is effective', 'at least once every provider billing period '
                                   'while the account holds anything (OVR-20 5)']),
        stop_procedure=dict(procedure='approve nothing further, suspend unsubmitted payer authorizations, '
                                      'restart with allow_orders false and reconcile outstanding payments (OVR-20)',
                            rehearsal=dict(path='orders_disabled_while_queued', outcome=stop.get('outcome'),
                                           queued_create=stop.get('operation_status'),
                                           provider_orders=stop.get('provider_orders')),
                            claimed_creates_resolved=claimed),
        reviewer='unassigned: someone other than the record\'s author (ADR-0049)')


def tearDownModule():
    root = Path(os.environ.get('PROVISIOND_HARNESS_ROOT', '.'))
    target = Path(os.environ.get('PROVISIOND_DRILL_REPORT') or root/'canary-drill-report.json')
    paths = {path: REPORT.get(path, dict(outcome='fail or not run')) for path in PATHS}
    git = lambda *args: subprocess.run(['git', *args], capture_output=True, text=True).stdout.strip()
    provenance = dict(specification_commit=harness.SPEC, implementation_commit=git('rev-parse', 'HEAD'),
                      clean_tree=git('status', '--porcelain') == '')
    target.write_text(json.dumps(dict(
        item='CNF-386', **provenance, fixture='loopback LNVPS fixture and external payer fixture',
        live=False, result='pass' if all(p['outcome'] == 'pass' for p in paths.values()) else 'fail',
        paths=paths), indent=2, default=str) + '\n')
    target.with_name('admission-record-draft.json').write_text(
        json.dumps(admission_record(paths, provenance), indent=2, default=str) + '\n')


if __name__ == '__main__':
    unittest.main()
