"""CNF-386: the offline canary drill for a `pay_first` channel (PRV-51, STO-61, OVR-20, OPS-15, LDG-39,
LDG-7, WIR-54, PRV-9, OPS-32).

One command runs the clean path and each fault on its own, against the loopback LNVPS fixture and an
external payer fixture, with no real provider account, signing key, wallet or spend:

    python3 -m unittest discover -s tests/postgres -p test_canary_drill.py

The run writes a report naming, for each path, its outcome, its listings, its billing read and its
invoice count, to PROVISIOND_DRILL_REPORT or else canary-drill-report.json under the harness root, and
beside it admission-record-draft.json, a draft with the fields the pilot rule lists (OVR-20, ADR-0049).
"""
import json
import os
from pathlib import Path
import subprocess
import unittest
from urllib.request import urlopen

import harness
from harness import eventually
from test_billing_journey import billing
from test_lnvps_journey import (SimulatedPayer, account_passes, disable_orders, iteration_only, lnvps_database,
                                submit_order)
from w5 import snapshot
from w6 import deletion, operator

PATHS = ('clean', 'kill_after_order', 'kill_after_invoice_marker', 'orders_disabled_while_queued',
         'duplicate_payer')
REPORT = {}
CONFIGURATION = {}


class DrillRail:
    """The payer fixture's rail, outside the deployment. It records every submission it receives."""

    def __init__(self):
        self.submissions = []

    def submitted(self, payment_hash):
        return any(s['payment_hash'] == payment_hash for s in self.submissions)


class DrillPayer(SimulatedPayer):
    """One payer invocation. PRV-51 step 4: "A pending or successful payment prevents another
    submission", which this payer reads from the rail, not from its own memory."""

    def __init__(self, cap_sats, read_payable, rail):
        super().__init__(cap_sats, read_payable)
        self.rail = rail

    def pay(self, operation, approval, invoice):
        if self.rail.submitted(invoice[0]):
            return 'duplicate'
        outcome = super().pay(operation, approval, invoice)
        if outcome == 'paid':
            self.rail.submissions.append(dict(payment_hash=invoice[0], amount_msat=invoice[2],
                                              outgoing_sats=self.payments[invoice[0]]))
        return outcome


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


def registration_witness(w, upstream, op):
    """PRV-9: the fixture lists the create's key and the committed row records its identifier."""
    return dict(listed=sorted(upstream.keys), tagged=[upstream.keys[k] == op for k in sorted(upstream.keys)],
                recorded=recorded_keys(w, op))


def money(h, op):
    rows = h.sql(f"""SELECT COALESCE(jsonb_agg(kind ORDER BY seq),'[]')::text FROM provisiond.ledger_entries
        WHERE operation_id='{op}' AND kind IN ('first_unit_debit','setup_fee_debit')""")
    deficiencies = h.sql(f"""SELECT COALESCE(jsonb_agg(cause ORDER BY id),'[]')::text
        FROM provisiond.operator_deficiencies WHERE operation_id='{op}'
          AND cause IN ('unrecoverable_first_unit','unrecoverable_setup_fee')""")
    return json.loads(rows), json.loads(deficiencies)


def abandon(w, op, ref):
    operator(w, f'/v1/operations/{op}/actions/resolve', dict(resolution='abandoned', operator_ref=ref),
             f'{ref}-resolution')


@iteration_only
class CanaryDrillTests(unittest.TestCase):
    def finish(self, path, journey, upstream, op, *, record, registered, paid):
        """Each path's final assertions (CNF-386) and its report entry."""
        h, w = journey.h, journey.workflow
        machines, keys = fixture_get(journey, '/api/v1/vm'), fixture_get(journey, '/api/v1/ssh-key')
        self.assertEqual((machines, keys), ([], []), 'the fixture account ends empty')
        if registered:
            self.assertEqual(upstream.deleted_keys, [1], 'the sweep deleted the registration it recorded')
            self.assertEqual(sum(c for (m, p, s), c in upstream.requests.items()
                                 if (m, p) == ('DELETE', '/api/v1/ssh-key/1') and s == 200), 1)
        invoices = sum(c for (m, p, _), c in upstream.requests.items() if (m, p) == ('GET', '/api/v1/vm/1/renew'))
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
            outcome='pass', operation_status=status['status'], resolution=status.get('resolution'),
            registration=record.get('registration'), sweep_deleted_keys=list(upstream.deleted_keys),
            listings=dict(machines=machines, keys=keys),
            billing=dict(currencies=read['currencies'], coverage_complete=read['coverage']['complete'],
                         order=None if order is None else dict(decoded_invoice_msat=invoice_msat,
                                                               payment_msat=paid_msat)),
            drill_record=dict(costs_minor=record['costs'], payments_minor=record['payments']),
            invoice_requests=invoices, provider_orders=sum(
                c for (m, p, _), c in upstream.requests.items() if (m, p) == ('POST', '/api/v1/vm')),
            rail_submissions=record.get('rail_submissions', 0), debits=debits, deficiencies=deficiencies)

    def paid_path(self, path, *, invocations):
        with lnvps_database() as (journey, upstream):
            h, w, tenant = journey.h, journey.workflow, journey.tenant
            w.stop_engine()
            op = submit_order(journey, f'drill-{path}')
            w.start_engine()
            eventually(lambda: journey.payable_invoice(op))
            payment_hash, _, amount_msat = upstream.invoice
            rail = DrillRail()
            outcomes = [DrillPayer(10_001, journey.payable_invoice, rail).pay(op, (op, payment_hash), upstream.invoice)
                        for _ in range(invocations)]
            self.assertEqual(outcomes, ['paid'] + ['duplicate'] * (invocations - 1))
            self.assertEqual(len(rail.submissions), 1, 'exactly one rail submission')
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'succeeded')
            # Before the sweep can run on it (the delivered VM still uses the key).
            witness = registration_witness(w, upstream, op)
            self.assertEqual(witness, dict(listed=[1], tagged=[True], recorded=['1']))
            (machine,) = snapshot(w, op)['machines']
            # The login check, offline: the delivered machine has an address and the registration
            # the create made carries the caller's public key. No SSH connection is opened.
            view = w.request('GET', f"/v1/machines/{machine['id']}", tenant=tenant)
            caller_key = w.create_body(tenant)['ssh_public_keys'][0]
            self.assertTrue(view['public_ips'] and upstream.key_data[1] == caller_key)
            deleted = deletion(w, tenant, machine['id'], f'drill-{path}-delete')
            eventually(lambda: upstream.vm_delete_started)
            upstream.stage = 'gone'
            w.wait_status(deleted, 'succeeded')
            eventually(lambda: upstream.deleted_keys == [1], seconds=60)
            account_passes(w)
            self.finish(path, journey, upstream, op, registered=True, paid=True,
                        record=dict(costs=[amount_msat], payments=[amount_msat], registration='1',
                                    rail_submissions=len(rail.submissions)))

    def test_clean_path(self):
        self.paid_path('clean', invocations=1)

    def test_duplicate_payer_invocation_submits_once(self):
        self.paid_path('duplicate_payer', invocations=2)

    def test_kill_after_order_acceptance(self):
        with lnvps_database() as (journey, upstream):
            w = journey.workflow
            w.stop_engine()
            op = submit_order(journey, 'drill-kill-order')
            seen = {}

            def after_order():
                seen['witness'] = registration_witness(w, upstream, op)
                kill_engine(w)
            upstream.after_order = after_order
            w.start_engine()
            eventually(lambda: 'witness' in seen and w.engine is None)
            upstream.after_order = lambda: None
            self.assertEqual(seen['witness'], dict(listed=[1], tagged=[True], recorded=['1']))
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            account_passes(w)
            self.assertEqual(upstream.deleted_keys, [], 'an unresolved create keeps its key')
            # OPS-15: the order reply was lost, so the operator resolves it; the provider then
            # drops the unpaid order at its own expiry.
            abandon(w, op, 'drill-kill-order')
            upstream.stage = 'absent'
            eventually(lambda: upstream.deleted_keys == [1], seconds=60)
            account_passes(w)
            self.finish('kill_after_order', journey, upstream, op, registered=True, paid=False,
                        record=dict(costs=[], payments=[], registration='1'))

    def test_kill_after_invoice_marker(self):
        with lnvps_database() as (journey, upstream):
            w = journey.workflow
            w.stop_engine()
            op = submit_order(journey, 'drill-kill-invoice')
            seen = {}

            def before_invoice_read():
                # STO-61: the marker committed before the request; kill before the reply arrives.
                seen['marker'] = 'invoice_requested' in journey.steps_for(op)
                seen['witness'] = registration_witness(w, upstream, op)
                kill_engine(w)
            upstream.before_invoice_read = before_invoice_read
            w.start_engine()
            eventually(lambda: 'witness' in seen and w.engine is None)
            upstream.before_invoice_read = lambda: None
            self.assertTrue(seen['marker'])
            self.assertEqual(seen['witness'], dict(listed=[1], tagged=[True], recorded=['1']))
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            eventually(lambda: 'resolution_read' in journey.steps_for(op), seconds=60)
            self.assertIsNone(journey.payable_invoice(op), 'no invoice reply was recorded')
            abandon(w, op, 'drill-kill-invoice')
            upstream.stage = 'absent'
            eventually(lambda: upstream.deleted_keys == [1], seconds=60)
            account_passes(w)
            self.finish('kill_after_invoice_marker', journey, upstream, op, registered=True, paid=False,
                        record=dict(costs=[], payments=[], registration='1'))

    def test_orders_disabled_while_queued(self):
        with lnvps_database() as (journey, upstream):
            w = journey.workflow
            w.stop_engine()
            op = submit_order(journey, 'drill-stop')
            # OVR-20: restart with the account's allow_orders false; the queued create is refused
            # at its claim and sends no order.
            disable_orders(w, 'lab')
            w.wait_status(op, 'failed')
            account_passes(w)
            self.assertEqual(upstream.keys, {}, 'the refused create registered no key')
            self.assertFalse(any(p == '/api/v1/vm' and m == 'POST' for (m, p, _) in upstream.requests))
            self.finish('orders_disabled_while_queued', journey, upstream, op, registered=False, paid=False,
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
        waiting_items=[dict(item='CNF-386 live run', reason='needs a real provider account and the owner\'s '
                            'decision; every offline path is demonstrated in this report')],
        waiting_items_note='operator to complete from docs/conformance-map.md; nothing that bounds spend, '
                           'cleanup, the credential or recovery may wait (ADR-0049)',
        cap_and_evidence=dict(cap='operator states it before the first paid create (OVR-20 3, ADR-0052)',
                              drill_payer_cap_sats=10_001, drill_rail_submissions={
                                  p: v.get('rail_submissions', 0) for p, v in paths.items()}),
        first_order_worst_case=dict(
            fixture_invoice_msat=invoice, fixture_routing_fee_sats=1,
            basis='one month all-in price at the 31-day upper bound plus the routing fee (ADR-0052); '
                  'recompute from the hosted offer at admission'),
        records_to_read=['before each approval', 'after each paid create once the listing can show it',
                         'once each cancellation is effective', 'at least once every provider billing period '
                         'while the account holds anything (OVR-20 5)'],
        stop_procedure=dict(procedure='approve nothing further and restart with allow_orders false (OVR-20)',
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
