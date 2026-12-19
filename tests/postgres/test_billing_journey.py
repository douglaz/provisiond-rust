"""API-66/67, WIR-53/54, LDG-75, STO-61, CNF-385: operator billing and reconciliation alarms."""
from datetime import datetime, timedelta, timezone
import json
import unittest
from uuid import UUID, uuid4

from harness import eventually
from journey import appended_ledger
from test_lnvps_journey import (SimulatedPayer, account_passes, iteration_only, listed_offers, lnvps_database,
                                payable_order, unpaid_order)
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
            # The float plus 10,000,001 msat payable rounded up to 10,001 sats.
            float_sats = int(h.sql("""SELECT COALESCE(sum(balance_after),0) FROM (SELECT DISTINCT ON (tenant_id)
                balance_after FROM provisiond.ledger_entries ORDER BY tenant_id, seq DESC) b"""))
            required = float_sats + 10_001
            self.assertEqual(read['coverage'], dict(
                held_sats=1_000_000, required_sats=required, headroom_sats=1_000_000 - required,
                complete=True, omitted_currencies=[], halt_in_force=False, scope='deployment'))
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
                    h.sql(f"""INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                        VALUES('{op}','resolution_read','{json.dumps(dict(read, read_at=at))}')""")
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

    def test_provider_payment_alarm_follows_current_evidence(self):
        # PRV-51: the latest provider read decides whether a payment is unaccounted for; the
        # condition clears when a later read matches it and alarms again when it recurs.
        with lnvps_database() as (journey, upstream):
            h, w = journey.h, journey.workflow
            invoice = dict(payment_hash='44' * 32, amount_msat=10_643_000)
            unmatched = dict(paid_seen=True, paid_msat=10_643_000, recorded_payment_seen=False,
                             recorded_invoice_paid=False)
            op = plant_order(h, journey.tenant['tenant_id'], dict(
                order=dict(vm_id='8'), invoice=dict(decoded=invoice), payable=dict(status='payable'),
                resolution_read=unmatched))

            def read(outcome):
                h.sql(f"""INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                    VALUES('{op}','resolution_read','{json.dumps(outcome)}')""")
                account_passes(w, 2)

            def episode():
                return h.sql(f"""SELECT count(*) FROM provisiond.alarm_episodes
                    WHERE name='provider_payment_unrecorded' AND subject='{op}'""")

            account_passes(w, 2)
            self.assertEqual((episode(), len(alarms_named(w, 'provider_payment_unrecorded', op))), ('1', 1))
            # A later read matches the payment to the invoice: the condition clears.
            read(dict(unmatched, recorded_payment_seen=True, recorded_invoice_paid=True))
            self.assertEqual(episode(), '0')
            # A further payment no invoice accounts for: the condition recurs and alarms again.
            read(dict(unmatched, paid_msat=21_286_000, recorded_payment_seen=True, recorded_invoice_paid=True))
            self.assertEqual(episode(), '1')
            self.assertEqual(len(alarms_named(w, 'provider_payment_unrecorded', op)), 2)

    def test_paid_undelivered_past_expiry_alarms_through_the_workflow(self):
        # PRV-51 step 7: the provider's paid expiry is retained without delivery, and a paid
        # create with no delivery before that expiry alarms once.
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001, late_delivery=True) as (
                journey, upstream):
            h, w = journey.h, journey.workflow
            op = payable_order(journey, 'undelivered-order')
            payer = SimulatedPayer(10_002, journey.payable_invoice)
            self.assertEqual(payer.pay(op, (op, upstream.invoice[0]), upstream.invoice), 'paid')
            # The provider shows the machine running, but its paid period has already ended.
            past = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
            upstream.machine_expires = past
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'needs_reconciliation')
            self.assertEqual(journey.steps_for(op)['payment']['status'], 'paid')
            eventually(lambda: alarms_named(w, 'paid_undelivered_past_expiry', op), 60)
            self.assertEqual(journey.steps_for(op)['resolution_read']['paid_expiry'], past)
            account_passes(w, 2)
            (alarm,) = alarms_named(w, 'paid_undelivered_past_expiry', op)
            self.assertEqual(alarm['details']['paid_expiry'], past[:19] + 'Z')
            self.assertEqual(h.sql(f"""SELECT count(*) FROM provisiond.ledger_entries
                WHERE idempotency_key='first_unit_debit:{op}'"""), '0')

    def test_reconciliation_alarms_fire_once_for_each_planted_condition(self):
        # OVR-21 / PRV-51 / LDG-70 / LDG-75: each condition alarms once per episode, from current
        # evidence, and an episode committed before its line was written still alarms once.
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000,
                            saved_methods=[dict(id=1)], held_sats=1) as (journey, upstream):
            # LDG-75: one satoshi held is short of the float alone.
            h, w = journey.h, journey.workflow
            tenant = journey.tenant['tenant_id']
            # The provider shows a saved payment method: the worker refuses the invoice.
            (offer,) = listed_offers(h)
            body = dict(w.create_body(journey.tenant), offer=offer['id'], region=offer['regions'][0],
                        max_commitment_sats=15_000)
            op = str(UUID(w.request('POST', '/v1/machines', body, journey.tenant, 'saved-method', status=202)['id']))
            eventually(lambda: journey.steps_for(op).get('saved_payment_methods', {}).get('empty') is False)
            invoice = dict(payment_hash='33' * 32, amount_msat=10_643_000)
            plant_order(h, tenant, dict(
                order=dict(vm_id='7'), invoice=dict(decoded=invoice),
                resolution_read=dict(paid_seen=True, recorded_payment_seen=False, recorded_invoice_paid=False)))
            refused = plant_order(h, tenant, dict(order=dict(vm_id='9')))
            # An episode committed by a pass that stopped before writing its line.
            h.sql(f"""BEGIN;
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
            # Episodes are retained: a restart and further passes alarm nothing new.
            count = len(reconciliation_alarms(w))
            w.stop_engine()
            w.start_engine()
            account_passes(w, 3)
            self.assertEqual(len(reconciliation_alarms(w)), count)
            self.assertEqual(h.sql('SELECT count(*) FROM provisiond.alarm_episodes'), str(len(expected)))

if __name__ == '__main__':
    unittest.main()
