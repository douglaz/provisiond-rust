"""API-66/67, WIR-53/54, LDG-75, STO-61, CNF-385: operator billing and reconciliation alarms."""
from datetime import datetime, timedelta, timezone
import json
import time
import unittest
from uuid import UUID, uuid4

from harness import eventually
from journey import appended_ledger
from test_lnvps_journey import (SimulatedPayer, account_passes, iteration_only, listed_offers, lnvps_database,
                                payable_order, simulated_invoice, unpaid_order)
from w6 import operator
from workflow import http

ALARMS = ('provider_payment_unrecorded', 'provider_credit_or_saved_method', 'paid_undelivered_past_expiry',
          'payables_headroom_shortfall', 'ledger_audit_mismatch', 'spend_window_ceiling')


def billing(w, query='', status=200):
    return operator(w, f'/v1/provider-accounts/lab/billing{query}', method='GET', status=status)


def record(w, key, status=200, **fields):
    body = dict(kind='invoice', currency='BTC', amount_minor=None, provider_ref=None, billing_period=None,
                occurred_at='2027-01-01T00:00:00Z', voids_row_id=None, operator_ref='fixture-operator')
    return operator(w, '/v1/provider-accounts/lab/actions/record-billing', dict(body, **fields), key, status)


def reconciliation_alarms(w):
    """The engine's named alarm lines, across every engine process of this journey."""
    lines = []
    for p in w.children:
        if getattr(p, 'name', None) == 'engine':
            lines += [json.loads(line) for line in p.error.read_text().splitlines() if line.startswith('{')]
    return [e for e in lines if e.get('event') == 'alarm' and e.get('name') in ALARMS]


def alarms_named(w, name, subject=None):
    return [e for e in reconciliation_alarms(w)
            if e['name'] == name and subject in (None, e['details'].get('operation_id'))]


def wire_instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def paid_order(journey, upstream, key):
    """A payable pay-first create whose invoice the simulated payer pays."""
    op = payable_order(journey, key)
    payer = SimulatedPayer(10_002, journey.payable_invoice)
    assert payer.pay(op, (op, upstream.invoice[0]), upstream.invoice) == 'paid'
    return op


def plant_order(h, tenant, steps, currency='BTC'):
    """STO-61 fixture: a retained pay-first order the provider record disagrees about."""
    op = str(uuid4())
    h.sql(f"""BEGIN;
        INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
          VALUES('{op}','{tenant}','lab','{currency}');
        INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
          SELECT '{op}', key, value FROM jsonb_each('{json.dumps(steps)}'::jsonb);
        COMMIT;""")
    return op


@iteration_only
class BillingJourneyTests(unittest.TestCase):
    def test_cnf385_billing_record_and_read_in_a_clean_journey(self):
        # CNF-385 / CNF-309 / CNF-310 / API-66 / API-67: one paid order, one unpaid order.
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001, held_sats=1_000_000) as (
                journey, upstream):
            h, w = journey.h, journey.workflow
            before = journey.money_rows()
            op = payable_order(journey, 'billing-order')
            payer = SimulatedPayer(10_002, journey.payable_invoice)
            self.assertEqual(payer.pay(op, (op, upstream.invoice[0]), upstream.invoice), 'paid')
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'succeeded')
            (debit,) = appended_ledger(before, journey.money_rows())
            other, month = unpaid_order(h, op, 10_000_001)
            confirmed = journey.steps_for(op)['payment']

            read = billing(w)
            self.assertEqual(read['provider_account'], 'lab')
            self.assertEqual(read['rows'], [])
            self.assertIsNone(read['next_cursor'])
            # LDG-75: the paid order's cost is discharged; only the unpaid order's month accrues.
            self.assertEqual(read['currencies'], [dict(
                currency='BTC', balance_minor=10000001, accrual_minor=10000001,
                accrued_months=[dict(billing_period=month, amount_minor=10000001)])])
            # The float plus 10,000,001 msat payable rounded up to 10,001 sats. A BTC price has no
            # stress (LDG-76); the account is not declared `bitcoin_direct`, so the check is incomplete.
            float_sats = int(h.sql("""SELECT COALESCE(sum(balance_after),0) FROM (SELECT DISTINCT ON (tenant_id)
                balance_after FROM provisiond.ledger_entries ORDER BY tenant_id, seq DESC) b"""))
            required = float_sats + 10_001
            self.assertEqual(read['coverage'], dict(
                held_sats=1_000_000, required_sats=required, headroom_sats=1_000_000 - required,
                complete=False, omitted_currencies=[], halt_in_force=False, scope='deployment'))
            # WIR-54: each retained order, decimal strings, sorted by operation id.
            orders = {o['operation_id']: o for o in read['pay_first_orders']}
            self.assertEqual([o['operation_id'] for o in read['pay_first_orders']], sorted([op, other]))
            self.assertEqual(orders[op], dict(
                operation_id=op, provider_order='1', payment_hash=upstream.invoice[0],
                decoded_invoice_msat='10000001', native_currency='BTC', native_amount_minor='10000001',
                conversion=None,
                payment=dict(amount_msat='10000001', confirmed_at=confirmed['read_at'][:19] + 'Z'),
                first_unit=dict(kind='ledger_entry', id=orders[op]['first_unit']['id']),
                setup_fee=None))
            self.assertEqual(orders[op]['payment']['amount_msat'], str(confirmed['amount_msat']))
            self.assertEqual(h.sql(f"""SELECT count(*) FROM provisiond.ledger_entries
                WHERE id::text='{orders[op]['first_unit']['id']}' AND kind='first_unit_debit'"""), '1', debit)
            self.assertEqual((orders[other]['payment'], orders[other]['first_unit']['kind']),
                             (None, 'deficiency'))
            self.assertNotIn('lnbc', json.dumps(read), 'WIR-54 returns no encoded invoice')

            # LDG-75: an invoice covers its month; the true-up is the invoice less covered cost.
            invoice = record(w, 'bill-jan', amount_minor=10000001, provider_ref='inv-1', billing_period=month)
            self.assertEqual(invoice['true_up_minor'], 0)
            self.assertEqual(record(w, 'bill-jan', amount_minor=10000001, provider_ref='inv-1',
                                    billing_period=month), invoice, 'replay returns the stored response')
            record(w, 'bill-jan', status=409, amount_minor=10000002, provider_ref='inv-1', billing_period=month)
            record(w, 'bill-dup', status=409, amount_minor=10000001, provider_ref='inv-1', billing_period=month)
            covered = billing(w)
            self.assertEqual(covered['currencies'], [dict(currency='BTC', balance_minor=10000001,
                                                          accrual_minor=0, accrued_months=[])])
            payment = record(w, 'billing-payment-1', kind='payment', amount_minor=4000000, provider_ref='pay-1')
            self.assertEqual(billing(w)['currencies'][0]['balance_minor'], 6000001)
            void = record(w, 'void-pay-1', kind='void', voids_row_id=payment['row']['id'])
            self.assertEqual(billing(w)['currencies'][0]['balance_minor'], 10000001)
            record(w, 'void-pay-1-again', status=409, kind='void', voids_row_id=payment['row']['id'])
            refused = record(w, 'void-of-void', status=400, kind='void', voids_row_id=void['row']['id'])
            self.assertIn('/voids_row_id', json.dumps(refused))
            record(w, 'billing-void-invoice', kind='void', voids_row_id=invoice['row']['id'])
            self.assertEqual(billing(w)['currencies'][0]['accrued_months'],
                             [dict(billing_period=month, amount_minor=10000001)], 'a void withdraws coverage')

            # WIR-32: rows page newest first; every page carries the whole order list.
            first = billing(w, '?limit=3')
            second = billing(w, f"?limit=3&cursor={first['next_cursor']}")
            self.assertEqual([len(first['rows']), len(second['rows']), second['next_cursor']], [3, 1, None])
            stored = [invoice['row'], payment['row'], void['row']]
            self.assertEqual([r['id'] for r in second['rows']], [invoice['row']['id']])
            self.assertEqual(first['rows'][1:], stored[:0:-1], 'newest first')
            self.assertEqual(first['pay_first_orders'], second['pay_first_orders'])
            billing(w, '?cursor=forged', status=400)
            operator(w, '/v1/provider-accounts/absent/billing', method='GET', status=400)

            count = lambda table, where='true': h.sql(f'SELECT count(*) FROM provisiond.{table} WHERE {where}')
            with self.subTest('STO-57: the database itself refuses a payment without an amount'):
                stored = count('provider_billing')
                h.sql("""INSERT INTO provisiond.provider_billing(provider_account,currency,kind,amount_minor,
                    provider_ref,occurred_at,operator_ref) VALUES('lab','BTC','payment',NULL,'null-amount',
                    clock_timestamp(),'fixture-operator')""", ok=False)
                self.assertEqual(count('provider_billing'), stored)
            with self.subTest('WIR-1a: a row that would carry the balance past the wire range is refused'):
                stored, before_refusal = count('provider_billing'), billing(w)
                refused = record(w, 'bill-huge', status=400, amount_minor=9007199254740991,
                                 provider_ref='inv-huge', billing_period='2026-01')
                self.assertEqual(refused['error']['details'], dict(field='/amount_minor'))
                self.assertEqual((count('provider_billing'), billing(w)), (stored, before_refusal))
            with self.subTest('only POST records: other methods store no row and no receipt'):
                stored, receipts = count('provider_billing'), count('idempotency_records', "scope_kind='operator'")
                for method in ('PUT', 'PATCH', 'DELETE'):
                    body = dict(kind='payment', currency='BTC', amount_minor=1, provider_ref=f'pay-{method}',
                                billing_period=None, occurred_at='2027-01-01T00:00:00Z', voids_row_id=None,
                                operator_ref='fixture-operator')
                    code, value, _ = http(h.ports[7], method, '/v1/provider-accounts/lab/actions/record-billing',
                                          body, w.operator_tokens[0], f'billing-{method.lower()}')
                    self.assertEqual((code, value.get('error', {}).get('kind')), (501, 'unsupported'), method)
                self.assertEqual((count('provider_billing'), count('idempotency_records', "scope_kind='operator'")),
                                 (stored, receipts))

            # WIR-34: the customer service has neither route, nor a CORS preflight for them.
            for method, path in (('GET', '/v1/provider-accounts/lab/billing'),
                                 ('POST', '/v1/provider-accounts/lab/actions/record-billing')):
                code, _, _ = http(h.ports[4], method, path, {} if method == 'POST' else None,
                                  journey.tenant['spending_token'], 'customer-billing')
                self.assertEqual(code, 404)
                code, _, headers = http(h.ports[4], 'OPTIONS', path)
                self.assertEqual(code, 404)
                self.assertFalse([k for k in headers if k.startswith('Access-Control-')])

            # A clean journey raises none of the reconciliation alarms.
            account_passes(w)
            self.assertEqual(reconciliation_alarms(w), [])

    def test_ldg75_wir54_only_the_invoice_payment_discharges(self):
        # LDG-75 / WIR-54 / STO-61: a subscription's paid total is not payment of the recorded
        # invoice; the first confirmation that matches the invoice's hash is.
        with lnvps_database() as (journey, upstream):
            h, w = journey.h, journey.workflow
            tenant = journey.tenant['tenant_id']

            def order(payment_hash, *reads):
                op = plant_order(h, tenant, dict(
                    order=dict(vm_id='5', subscription_id='5'), payable=dict(status='payable'),
                    invoice=dict(provider_payment_id=payment_hash,
                                 decoded=dict(payment_hash=payment_hash, amount_msat=10_000_001))))
                for at, read in reads:
                    requested = (wire_instant(at) - timedelta(seconds=5)).isoformat()
                    h.sql(f"""INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                        VALUES('{op}','resolution_read','{json.dumps(dict(read, read_at=requested, observed_at=at))}')""")
                h.sql(f"""INSERT INTO provisiond.operator_deficiencies(provider_account,subject_kind,subject_id,
                    operation_id,cause,absorbed_seconds,native_minor,currency,rate_num,rate_den,idempotency_key)
                    VALUES('lab','operation','{op}','{op}','unrecoverable_first_unit',0,10000001,'BTC',1,1000,
                    'unrecoverable_first_unit:lab:{payment_hash}')""")
                return op

            # Other payments on the subscription total more than the invoice; it is unpaid.
            unlinked = order('55' * 32, ('2027-01-01T00:00:00Z', dict(
                paid_seen=True, paid_msat=20_000_002, recorded_invoice_paid=False, recorded_payment_seen=False)))
            # The provider lists the invoice itself as paid, beside another payment.
            first, later = '2027-01-02T00:00:00Z', '2027-01-03T00:00:00Z'
            matched = order('66' * 32,
                            (first, dict(paid_seen=True, paid_msat=30_000_003, recorded_invoice_paid=True,
                                         recorded_payment_seen=True)),
                            (later, dict(paid_seen=True, paid_msat=40_000_004, recorded_invoice_paid=True,
                                         recorded_payment_seen=True)))
            read = billing(w)
            orders = {o['operation_id']: o for o in read['pay_first_orders']}
            self.assertIsNone(orders[unlinked]['payment'])
            self.assertEqual(orders[matched]['payment'], dict(amount_msat='10000001', confirmed_at=first))
            # The unlinked payment stays visible for reconciliation.
            account_passes(w, 2)
            self.assertEqual(len(alarms_named(w, 'provider_payment_unrecorded', unlinked)), 1)
            month = h.sql(f"""SELECT to_char(opened_at AT TIME ZONE 'UTC','YYYY-MM')
                FROM provisiond.operator_deficiencies WHERE operation_id='{unlinked}'""")
            self.assertEqual(read['currencies'], [dict(
                currency='BTC', balance_minor=10000001, accrual_minor=10000001,
                accrued_months=[dict(billing_period=month, amount_minor=10000001)])])

    def test_refused_invoice_paid_externally_is_its_payment(self):
        # STO-61 / WIR-54 / LDG-75: the provider's record of the refused invoice's own hash paid is
        # that invoice's confirmed payment, confirmed when the provider's reply arrived; the
        # refusal still keeps it out of customer settlement.
        with lnvps_database(custom=True, pilot_cap=10_642, invoice_msat=10_643_000) as (journey, upstream):
            h, w = journey.h, journey.workflow
            (offer,) = listed_offers(h)
            body = dict(w.create_body(journey.tenant), offer=offer['id'], region=offer['regions'][0],
                        max_commitment_sats=15_000)
            op = str(UUID(w.request('POST', '/v1/machines', body, journey.tenant, 'refused-paid', status=202)['id']))
            self.assertEqual(eventually(lambda: journey.steps_for(op).get('invoice'))['reason'], 'amount')
            w.wait_status(op, 'needs_reconciliation')
            before = journey.money_rows()
            replied = []

            def delayed_paid_page():
                # The provider answers two seconds after the request; the first paid page leaves
                # right after this instant.
                time.sleep(2)
                if not replied:
                    replied.append(datetime.now(timezone.utc))
                    upstream.paid = True

            upstream.before_payment_read = delayed_paid_page
            order = lambda: next(o for o in billing(w)['pay_first_orders'] if o['operation_id'] == op)
            payment = eventually(lambda: order()['payment'], 60)
            self.assertEqual(payment['amount_msat'], '10643000')
            self.assertGreaterEqual(wire_instant(payment['confirmed_at']), replied[0].replace(microsecond=0))
            self.assertFalse(journey.steps_for(op)['resolution_read']['recorded_invoice_paid'])
            self.assertNotIn('payable', journey.steps_for(op))
            self.assertEqual(journey.money_rows()['ledger'], before['ledger'])
            # PRV-51, the second trigger: paid evidence with no payable verdict alarms, and later
            # complete pages that list no other paid hash do not clear it.
            eventually(lambda: alarms_named(w, 'provider_payment_unrecorded', op), 30)
            account_passes(w, 3)
            self.assertEqual(len(alarms_named(w, 'provider_payment_unrecorded', op)), 1)
            self.assertEqual(h.sql(f"""SELECT count(*) FROM provisiond.alarm_episodes
                WHERE name='provider_payment_unrecorded' AND subject='{op}'"""), '1')

    def test_refused_amountless_invoice_keeps_its_first_confirmation(self):
        # STO-61 / WIR-54 / LDG-75: a refused invoice with a known hash and no decoded amount still
        # has its confirmed payment; a later read that supplies the amount fills it in and keeps the
        # first confirmation instant; without a known invoice amount nothing is discharged.
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=None) as (journey, upstream):
            h, w = journey.h, journey.workflow
            (offer,) = listed_offers(h)
            body = dict(w.create_body(journey.tenant), offer=offer['id'], region=offer['regions'][0],
                        max_commitment_sats=15_000)
            op = str(UUID(w.request('POST', '/v1/machines', body, journey.tenant, 'amountless-paid',
                                    status=202)['id']))
            self.assertEqual(eventually(lambda: journey.steps_for(op).get('invoice'))['reason'], 'amount')
            w.wait_status(op, 'needs_reconciliation')
            upstream.paid = True
            order = lambda: next(o for o in billing(w)['pay_first_orders'] if o['operation_id'] == op)
            first = eventually(lambda: order()['payment'], 60)
            self.assertEqual((order()['decoded_invoice_msat'], first['amount_msat']), (None, None))
            upstream.payment_lightning = simulated_invoice(datetime.now(timezone.utc), 10_643_000)[1]
            eventually(lambda: order()['payment']['amount_msat'], 60)
            self.assertEqual(order()['payment'], dict(amount_msat='10643000', confirmed_at=first['confirmed_at']))
            self.assertEqual(h.sql(f"""SELECT discharged FROM provisiond.pay_first_attribution
                WHERE operation_id='{op}'"""), 'f')

    def test_refused_paid_invoice_delivered_in_time_raises_no_expiry_alarm(self):
        # PRV-51 step 7: a delivery observed before the paid expiry qualifies for the alarm whatever
        # the payable verdict; the refusal still keeps the machine out of customer settlement.
        with lnvps_database(custom=True, pilot_cap=10_642, invoice_msat=10_643_000) as (journey, upstream):
            h, w = journey.h, journey.workflow
            (offer,) = listed_offers(h)
            body = dict(w.create_body(journey.tenant), offer=offer['id'], region=offer['regions'][0],
                        max_commitment_sats=15_000)
            op = str(UUID(w.request('POST', '/v1/machines', body, journey.tenant, 'refused-delivered',
                                    status=202)['id']))
            self.assertEqual(eventually(lambda: journey.steps_for(op).get('invoice'))['reason'], 'amount')
            w.wait_status(op, 'needs_reconciliation')
            expires = (datetime.now(timezone.utc) + timedelta(seconds=30)).replace(microsecond=0)
            upstream.machine_expires = expires.isoformat()
            upstream.stage, upstream.paid = 'delivered', True
            eventually(lambda: h.sql(f"""SELECT count(*) FROM provisiond.pay_first_steps
                WHERE operation_id='{op}' AND step='resolution_read' AND outcome ? 'paid_expiry'
                  AND (outcome->>'observed_at')::timestamptz<'{expires.isoformat()}'""") != '0', 25)
            eventually(lambda: datetime.now(timezone.utc) > expires + timedelta(seconds=2), 40)
            account_passes(w, 3)
            self.assertTrue(next(o for o in billing(w)['pay_first_orders'] if o['operation_id'] == op)['payment'])
            self.assertEqual(alarms_named(w, 'paid_undelivered_past_expiry', op), [])
            self.assertNotIn('machine', journey.steps_for(op)['resolution_read'])

    def test_provider_payment_alarm_follows_current_evidence(self):
        # PRV-51: a paid hash other than the invoice's is positive evidence and raises the alarm;
        # a complete page without one clears it; the payment recurring on an incomplete page alarms
        # again, and an incomplete page without it proves nothing either way.
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001, late_delivery=True) as (
                journey, upstream):
            h, w = journey.h, journey.workflow
            op = paid_order(journey, upstream, 'unlinked-payment')
            upstream.paid = True
            w.wait_status(op, 'needs_reconciliation')
            other, encoded, _ = simulated_invoice(datetime.now(timezone.utc), 10_000_001, payment_hash='77' * 32)
            unlinked = dict(id=other, subscription_id=1, expires=upstream.expires, is_paid=True,
                            data=dict(lightning=encoded))

            def episode():
                return h.sql(f"""SELECT count(*) FROM provisiond.alarm_episodes
                    WHERE name='provider_payment_unrecorded' AND subject='{op}'""")

            account_passes(w, 2)
            self.assertEqual(episode(), '0', "the invoice's own payment is accounted for")
            upstream.historical_payments = [unlinked]
            eventually(lambda: episode() == '1', 60)
            self.assertEqual(len(alarms_named(w, 'provider_payment_unrecorded', op)), 1)
            upstream.historical_payments = []
            eventually(lambda: episode() == '0', 60)
            upstream.payment_page_complete = False
            upstream.historical_payments = [unlinked]
            eventually(lambda: len(alarms_named(w, 'provider_payment_unrecorded', op)) == 2, 60)
            upstream.historical_payments = []
            account_passes(w, 3)
            self.assertEqual(episode(), '1')

    def test_unlinked_payment_seen_by_the_worker_alarms(self):
        # PRV-51: a paid hash other than the invoice's on the worker's own poll is positive
        # evidence of an unlinked payment even when the order then succeeds without any
        # reconciliation read.
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001) as (journey, upstream):
            w = journey.workflow
            other, encoded, _ = simulated_invoice(datetime.now(timezone.utc), 10_000_001, payment_hash='77' * 32)
            upstream.historical_payments = [dict(id=other, subscription_id=1, expires=upstream.expires,
                                                 is_paid=True, data=dict(lightning=encoded))]
            op = paid_order(journey, upstream, 'worker-unlinked')
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'succeeded')
            self.assertNotIn('resolution_read', journey.steps_for(op))
            eventually(lambda: alarms_named(w, 'provider_payment_unrecorded', op), 30)

    def test_worker_clears_the_unlinked_payment_after_an_incomplete_page(self):
        # PRV-51: an incomplete worker page decides nothing about unlinked payments, so the next
        # complete page without one clears the alarm even when it adds no new invoice expiry.
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001) as (journey, upstream):
            h = journey.h
            now = datetime.now(timezone.utc)
            other, encoded, _ = simulated_invoice(now, 10_000_001, payment_hash='77' * 32)
            newer, newer_encoded, _ = simulated_invoice(now, 10_000_001, payment_hash='88' * 32)
            op = payable_order(journey, 'worker-incomplete-page')

            def episode():
                return h.sql(f"""SELECT count(*) FROM provisiond.alarm_episodes
                    WHERE name='provider_payment_unrecorded' AND subject='{op}'""")

            upstream.historical_payments = [dict(id=other, subscription_id=1, expires=upstream.expires,
                                                 is_paid=True, data=dict(lightning=encoded))]
            eventually(lambda: episode() == '1', 60)
            # The page turns incomplete, omits the paid hash and lists a new unpaid invoice.
            upstream.payment_page_complete = False
            upstream.historical_payments = [dict(id=newer, subscription_id=1, expires=upstream.expires,
                                                 is_paid=False, data=dict(lightning=newer_encoded))]
            eventually(lambda: newer in journey.steps_for(op)['payment_listing']['invoice_expiries'], 30)
            self.assertIs(journey.steps_for(op)['payment_listing']['provider_complete'], False)
            account_passes(w=journey.workflow, count=2)
            self.assertEqual(episode(), '1', 'an incomplete page decides nothing')
            upstream.payment_page_complete = True
            eventually(lambda: episode() == '0', 60)
            self.assertNotIn('payment', journey.steps_for(op), "the order's own invoice is still unpaid")

    def test_paid_undelivered_alarm_ignores_an_expiry_that_is_not_rfc3339(self):
        # PRV-51 step 7: an expiry the delivery check cannot parse does not take part in ordering,
        # so it cannot replace a passed expiry and clear the alarm.
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001, late_delivery=True) as (
                journey, upstream):
            h, w = journey.h, journey.workflow
            op = paid_order(journey, upstream, 'infinite-expiry')
            upstream.machine_expires = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
                microsecond=0).isoformat()
            upstream.machine_overrides = dict(ip_assignments=[])
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'needs_reconciliation')
            eventually(lambda: alarms_named(w, 'paid_undelivered_past_expiry', op), 60)
            upstream.machine_expires = 'infinity'
            machine_read = ('GET', '/api/v1/vm/1', 200)
            seen = upstream.requests[machine_read]
            eventually(lambda: upstream.requests[machine_read] >= seen + 3, 30)
            account_passes(w, 3)
            self.assertEqual(h.sql(f"""SELECT count(*) FROM provisiond.alarm_episodes
                WHERE name='paid_undelivered_past_expiry' AND subject='{op}'"""), '1')
            self.assertEqual(len(alarms_named(w, 'paid_undelivered_past_expiry', op)), 1)

    def test_paid_expiry_observed_before_an_interruption_alarms(self):
        # PRV-51 step 7: the worker retains the paid expiry when it observes it, so a stop before
        # the final outcome loses nothing even once the provider no longer shows the machine.
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001) as (journey, upstream):
            w = journey.workflow
            op = paid_order(journey, upstream, 'interrupted-delivery')
            past = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
            upstream.machine_expires = past
            upstream.stage, upstream.paid = 'delivered', True
            eventually(lambda: journey.steps_for(op).get('payment'), 30)
            machine_read = ('GET', '/api/v1/vm/1', 200)
            seen = upstream.requests[machine_read]
            eventually(lambda: upstream.requests[machine_read] >= seen + 2, 30)
            w.stop_engine()
            self.assertNotIn('delivery', journey.steps_for(op))
            upstream.stage = 'absent'
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            eventually(lambda: alarms_named(w, 'paid_undelivered_past_expiry', op), 60)
            (alarm,) = alarms_named(w, 'paid_undelivered_past_expiry', op)
            self.assertEqual(alarm['details']['paid_expiry'], past[:19] + 'Z')

    def test_paid_undelivered_alarm_follows_the_latest_expiry(self):
        # PRV-51 step 7: the latest paid expiry the provider records decides, even when it is
        # shorter than one observed earlier.
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001, late_delivery=True) as (
                journey, upstream):
            h, w = journey.h, journey.workflow
            op = paid_order(journey, upstream, 'shortened-expiry')
            now = datetime.now(timezone.utc).replace(microsecond=0)
            # Running without an address: the paid machine is not delivered.
            upstream.machine_expires = (now + timedelta(days=30)).isoformat()
            upstream.machine_overrides = dict(ip_assignments=[])
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'needs_reconciliation')
            account_passes(w, 2)
            self.assertEqual(alarms_named(w, 'paid_undelivered_past_expiry', op), [])
            past = (now - timedelta(days=1)).isoformat()
            upstream.machine_expires = past
            eventually(lambda: alarms_named(w, 'paid_undelivered_past_expiry', op), 60)
            (alarm,) = alarms_named(w, 'paid_undelivered_past_expiry', op)
            self.assertEqual(alarm['details']['paid_expiry'], past[:19] + 'Z')
            self.assertEqual(h.sql(f"""SELECT count(*) FROM provisiond.ledger_entries
                WHERE idempotency_key='first_unit_debit:{op}'"""), '0')

    def test_wir1a_wir32_billing_refuses_malformed_limits_and_new_overflows(self):
        # WIR-32 / WIR-1a / API-66: a malformed limit is refused; record-billing refuses a row
        # that newly leaves the wire range or worsens an overflow while a correcting row proceeds.
        with lnvps_database() as (journey, upstream):
            h, w = journey.h, journey.workflow
            count = lambda table, where='true': h.sql(f'SELECT count(*) FROM provisiond.{table} WHERE {where}')
            receipts = lambda: count('idempotency_records', "scope_kind='operator'")
            safe = 9007199254740991
            with self.subTest('WIR-32: a limit that does not decode is invalid, not the default'):
                code, value, _ = http(h.ports[7], 'GET', '/v1/provider-accounts/lab/billing?limit=%ZZ', None,
                                      w.operator_tokens[0])
                self.assertEqual((code, value.get('error', {}).get('details')), (400, dict(field='/limit')))
            with self.subTest('WIR-32: a cursor or filter that does not decode is invalid, not absent'):
                for port, path, token, field in (
                        (7, '/v1/provider-accounts/lab/billing?cursor=%ZZ', w.operator_tokens[0], '/cursor'),
                        (7, '/v1/episodes?limit=%ZZ', w.operator_tokens[0], '/limit'),
                        (7, '/v1/episodes?cursor=%ZZ', w.operator_tokens[0], '/cursor'),
                        (4, '/v1/machines?cursor=%ZZ', journey.tenant['spending_token'], '/cursor'),
                        (4, '/v1/machines?state=%ZZ', journey.tenant['spending_token'], '/state')):
                    code, value, _ = http(h.ports[port], 'GET', path, None, token)
                    self.assertEqual((code, value.get('error', {}).get('details')), (400, dict(field=field)), path)
            with self.subTest('WIR-1a: a void is checked against the row it names, in any letter case'):
                record(w, 'chf-at-bound', currency='CHF', amount_minor=safe, provider_ref='chf-1',
                       billing_period='2026-01')
                paid = record(w, 'chf-payment', kind='payment', currency='CHF', amount_minor=1,
                              provider_ref='chf-pay-1')
                record(w, 'chf-back-at-bound', currency='CHF', amount_minor=1, provider_ref='chf-2',
                       billing_period='2026-02')
                stored, kept = count('provider_billing'), receipts()
                for key, target in (('chf-void-upper', paid['row']['id'].upper()),
                                    ('chf-void-lower', paid['row']['id'])):
                    refused = record(w, key, status=400, kind='void', currency='CHF', voids_row_id=target)
                    self.assertEqual(refused['error']['details'], dict(field='/voids_row_id'), key)
                self.assertEqual((count('provider_billing'), receipts()), (stored, kept))
                self.assertEqual(next(c for c in billing(w)['currencies'] if c['currency'] == 'CHF')['balance_minor'],
                                 safe)
            with self.subTest('WIR-1a: an unrelated overflow admits no new or worse one'):
                # A recorded cost beyond the wire range already fails the account's read.
                h.sql(f"""INSERT INTO provisiond.operator_deficiencies(provider_account,subject_kind,subject_id,
                    operation_id,cause,absorbed_seconds,native_minor,currency,rate_num,rate_den,idempotency_key)
                    SELECT 'lab','operation',u,u,'unrecoverable_setup_fee',0,{safe + 1},'USD',NULL,NULL,
                      'unrecoverable_setup_fee:lab:overflow' FROM gen_random_uuid() u""")
                # A value another writer pushed out of range fails the read; it never reports a number.
                failed = billing(w, status=500)
                self.assertEqual(failed['error']['kind'], 'internal')
                self.assertFalse({'currencies', 'coverage', 'rows'} & set(failed), failed)
                record(w, 'gbp-at-bound', currency='GBP', amount_minor=safe, provider_ref='gbp-1',
                       billing_period='2026-01')
                stored, kept = count('provider_billing'), receipts()
                refused = record(w, 'gbp-past-bound', status=400, currency='GBP', amount_minor=1,
                                 provider_ref='gbp-2', billing_period='2026-02')
                self.assertEqual(refused['error']['details'], dict(field='/amount_minor'))
                self.assertEqual((count('provider_billing'), receipts()), (stored, kept))
                # A credit that brings the USD balance back in range proceeds.
                record(w, 'usd-credit', currency='USD', amount_minor=-2, provider_ref='usd-credit-1',
                       billing_period='2026-03')

    def test_reconciliation_alarms_fire_once_for_each_planted_condition(self):
        # OVR-21 / PRV-51 / LDG-70 / LDG-75: each condition alarms once per episode, from current
        # evidence, and an episode committed before its line was written still alarms once.
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000,
                            saved_methods=[dict(id=1)], held_sats=1_000_000) as (journey, upstream):
            h, w = journey.h, journey.workflow
            tenant = journey.tenant['tenant_id']
            # The provider shows a saved payment method: the worker refuses the invoice.
            (offer,) = listed_offers(h)
            body = dict(w.create_body(journey.tenant), offer=offer['id'], region=offer['regions'][0],
                        max_commitment_sats=15_000)
            op = str(UUID(w.request('POST', '/v1/machines', body, journey.tenant, 'saved-method', status=202)['id']))
            eventually(lambda: journey.steps_for(op).get('saved_payment_methods', {}).get('empty') is False)
            # LDG-20/75: induce a shortfall after admission, before testing recurrence.
            record(w, 'shortfall', amount_minor=1_000_000_000, provider_ref='bill',
                   billing_period='2026-01')
            invoice = dict(payment_hash='33' * 32, amount_msat=10_643_000)
            plant_order(h, tenant, dict(
                order=dict(vm_id='7'), invoice=dict(decoded=invoice),
                resolution_read=dict(paid_seen=True, recorded_payment_seen=False, recorded_invoice_paid=False)))
            refused = plant_order(h, tenant, dict(order=dict(vm_id='9')))
            # An episode committed by a pass that stopped before writing its line. The lock waits for a pass
            # that has read the conditions already: it would see the episode without its condition.
            h.sql(f"""BEGIN;
                LOCK TABLE provisiond.pay_first_decisions;
                INSERT INTO provisiond.pay_first_decisions(operation_id,provider_account,decided_at,status,
                  reason,pilot) VALUES('{refused}','lab',clock_timestamp(),'refused','daily_ceiling',true);
                INSERT INTO provisiond.alarm_episodes(name,subject) VALUES('spend_window_ceiling','{refused}');
                COMMIT;""")
            # LDG-70: the latch the audit path writes on a mismatch (core.py's audit_fault drives
            # that writer); the alarm reads the latch and never repeats the audit.
            h.sql('UPDATE provisiond.spending_health SET ledger_valid=false WHERE singleton', role='migrator')
            account_passes(w, 3)
            raised = reconciliation_alarms(w)
            expected = sorted(set(ALARMS) - {'paid_undelivered_past_expiry'})
            self.assertEqual(sorted(e['name'] for e in raised), sorted(expected), raised)
            self.assertEqual(len(alarms_named(w, 'spend_window_ceiling', refused)), 1)
            for alarm in raised:
                self.assertEqual((alarm['component'], alarm['threshold_ms'], alarm['operator_action_required']),
                                 ('engine', 0, True))
                self.assertTrue(alarm['episode_id'])
            # LDG-70 blocks new admission only: the line must not claim spending has stopped.
            (audit,) = [a for a in raised if a['name'] == 'ledger_audit_mismatch']
            self.assertIn('stop the engine', audit['message'])
            self.assertNotIn('spending is stopped', audit['message'])
            # Episodes are retained: a restart and further passes alarm nothing new.
            count = len(reconciliation_alarms(w))
            w.stop_engine()
            # An episode a stopped pass committed, whose condition cleared before its line was written.
            cleared, pending = plant_order(h, tenant, dict(order=dict(vm_id='11'))), str(uuid4())
            h.sql(f"""INSERT INTO provisiond.alarm_episodes(id,name,subject,details) VALUES('{pending}',
                'spend_window_ceiling','{cleared}','{json.dumps(dict(operation_id=cleared))}')""")
            w.start_engine()
            eventually(lambda: alarms_named(w, 'spend_window_ceiling', cleared), 30)
            # The condition recurs right after the drained line, before the next one-second pass:
            # that is a new episode, alarmed under a new id.
            h.sql(f"""INSERT INTO provisiond.pay_first_decisions(operation_id,provider_account,decided_at,status,
                reason,pilot) VALUES('{cleared}','lab',clock_timestamp(),'refused','daily_ceiling',true)""")
            account_passes(w, 3)
            ids = [e['episode_id'] for e in alarms_named(w, 'spend_window_ceiling', cleared)]
            self.assertEqual((len(ids), ids[0]), (2, pending), ids)
            self.assertNotEqual(ids[1], pending)
            self.assertEqual(len(reconciliation_alarms(w)), count + 2)
            self.assertEqual(h.sql("SELECT string_agg(name,',' ORDER BY name COLLATE \"C\") FROM provisiond.alarm_episodes"),
                             ','.join(sorted([*expected, 'spend_window_ceiling'])))

if __name__ == '__main__':
    unittest.main()
