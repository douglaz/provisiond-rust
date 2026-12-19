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
                payment=dict(amount_msat='10000001', confirmed_at=orders[op]['payment']['confirmed_at']),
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

    def test_reconciliation_alarms_fire_once_for_each_planted_condition(self):
        # OVR-21 / PRV-51 / LDG-70 / LDG-75: each condition alarms once, and not again on restart.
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
            past = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()
            invoice = dict(payment_hash='33' * 32, amount_msat=10_643_000)
            plant_order(h, tenant, dict(
                order=dict(vm_id='7'), invoice=dict(decoded=invoice),
                resolution_read=dict(paid_seen=True, recorded_payment_seen=False, recorded_invoice_paid=False)))
            undelivered = plant_order(h, tenant, dict(
                order=dict(vm_id='8'), invoice=dict(decoded=dict(invoice, payment_hash='44' * 32)),
                payable=dict(status='payable'),
                payment=dict(status='paid', amount_msat=10_643_000, currency='BTC'),
                delivery=dict(machine=dict(state='stopped', expires=past))))
            h.sql(f"""INSERT INTO provisiond.pay_first_decisions(operation_id,provider_account,decided_at,
                decoded_amount_msat,status,pilot) VALUES('{undelivered}','lab',clock_timestamp(),10643000,'payable',true)""")
            refused = plant_order(h, tenant, dict(order=dict(vm_id='9')))
            h.sql(f"""INSERT INTO provisiond.pay_first_decisions(operation_id,provider_account,decided_at,status,
                reason,pilot) VALUES('{refused}','lab',clock_timestamp(),'refused','daily_ceiling',true)""")
            # LDG-70: the latch the audit path writes on a mismatch (core.py's audit_fault drives
            # that writer); the alarm reads the latch and never repeats the audit.
            h.sql('UPDATE provisiond.spending_health SET ledger_valid=false WHERE singleton', role='migrator')
            account_passes(w, 3)
            raised = reconciliation_alarms(w)
            self.assertEqual(sorted(e['name'] for e in raised), sorted(ALARMS), raised)
            for alarm in raised:
                self.assertEqual((alarm['component'], alarm['threshold_ms'], alarm['operator_action_required']),
                                 ('engine', 0, True))
            # Episodes are retained: a restart and further passes alarm nothing new.
            w.stop_engine()
            w.start_engine()
            account_passes(w, 3)
            self.assertEqual(len(reconciliation_alarms(w)), len(ALARMS))
            self.assertEqual(h.sql('SELECT count(*) FROM provisiond.alarm_episodes'), str(len(ALARMS)))


if __name__ == '__main__':
    unittest.main()
