"""CNF-236, CNF-306, CNF-388. Restart the services against the same PostgreSQL store."""
import unittest

from harness import eventually
from test_cleanup_journey import alarms, cleanup_workflow
from test_lnvps_journey import iteration_only
from w4_regressions import funded
from w5 import events, external
from w6 import deletion, operation_state, operator
from w7 import seed_cleanup
from workflow import PARAMETERS


def summary(w):
    (event,) = eventually(lambda: events(w.engine, 'startup_summary'))
    return event


def declare(w):
    """OVR-19/LDG-76: a complete check needs every configured account declared."""
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"bitcoin_direct\":true}'")


@iteration_only
class StoredVerdicts(unittest.TestCase):
    def test_retired_invoice_preserves_halt(self):
        # LDG-20/39/40: the invoice can still settle after the operation was retired.
        with cleanup_workflow() as w:
            h, tenant = w.h, w.enrol()
            w.stop_engine()
            declare(w)
            order = h.sql(f"""WITH retired AS (
                INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
                VALUES(gen_random_uuid(),'{tenant['tenant_id']}','sim-b','USD') RETURNING operation_id)
                INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                SELECT operation_id,'invoice_requested','{{}}' FROM retired RETURNING operation_id""").splitlines()[0]
            self.assertEqual(h.sql(f"SELECT operation_id FROM provisiond.pay_first_open_exposures WHERE operation_id='{order}'"), order)
            h.sql("UPDATE provisiond.provider_account_status SET status='terminated' WHERE provider_account='sim-b'")
            halt = 'SELECT solvency_halt FROM provisiond.funding_health WHERE singleton'
            h.sql('UPDATE provisiond.funding_health SET solvency_halt=true')
            w.rail_holdings(0)
            w.restart_api(dict(PARAMETERS, channel_balance_treatment='exclude_encumbered'))
            coverage = operator(w, '/v1/provider-accounts/sim-a/billing', method='GET')['coverage']
            self.assertEqual((coverage['required_sats'], coverage['omitted_currencies']), (0, []))
            self.assertFalse(coverage['complete'])
            w.start_engine()
            eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= 2)
            self.assertEqual(h.sql(halt), 't')
            h.sql(f"""INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                VALUES('{order}','exposure_closed','{{"reason":"unpaid_expired"}}')""")
            eventually(lambda: h.sql(halt) == 'f')

    def test_quarantined_exhaustion_and_caller_delete(self):
        # LDG-72, OPS-41. Exercise a real funding decision already queued at restart.
        with cleanup_workflow() as w:
            h, tenant = w.h, funded(w, 'quarantine')
            create = w.request('POST', '/v1/machines', w.create_body(tenant), tenant, 'restart-buy', status=202)['id']
            w.wait_status(create, 'succeeded')
            w.stop_engine()
            machine = operation_state(w, create)['machine']['id']
            cleanup, _ = seed_cleanup(w, tenant, machine, 'pending')
            h.sql(f"""UPDATE provisiond.meter_totals SET credit_num=credit_den,
                high_water_mark=clock_timestamp()-interval '1 hour' WHERE subject_id='{machine}'""")
            self.assertEqual(h.sql('SELECT provisiond.audit_machine_meters()'), '1')
            # Leave a valid, billable increment. Only the stored verdict can block it.
            h.sql(f"UPDATE provisiond.meter_totals SET credit_num=0 WHERE subject_id='{machine}'")
            before = operation_state(w, cleanup)
            self.assertTrue(before['machine']['meter_quarantined'])
            w.start_engine()
            decision = eventually(lambda: [e for e in events(w.engine, 'delete_decision')
                                           if e['operation'] == cleanup])[0]
            with self.subTest('exhaustion'):
                self.assertEqual(decision['decision'], 'deferred')
                self.assertFalse(external(w, cleanup))
                state = operation_state(w, cleanup)
                self.assertEqual(state['commitments'], before['commitments'])
                self.assertEqual(state['machine'], before['machine'])
                delay = eventually(lambda: h.sql(f"""SELECT extract(epoch FROM available_at-updated_at)
                    FROM provisiond.operations WHERE id='{cleanup}' AND status='queued'"""))
                self.assertGreaterEqual(float(delay), 1)
            with self.subTest('summary'):
                self.assertEqual(summary(w)['meter_quarantines'],
                                 [dict(subject_kind='machine', subject_id=machine)])
            h.sql(f"UPDATE provisiond.machines SET meter_quarantined=false WHERE id='{machine}'")
            w.wait_status(cleanup, 'succeeded')
            self.assertEqual(operation_state(w, cleanup)['episodes'][0]['close_reason'], 'funded')
            self.assertFalse(external(w, cleanup))

            w.stop_engine()
            h.sql(f"UPDATE provisiond.machines SET meter_quarantined=true WHERE id='{machine}'")
            pending, _ = seed_cleanup(w, tenant, machine, 'caller-during-quarantine')
            # LDG-38: without the quarantine the meter charged the hour above. The new one stops it.
            before = operation_state(w, pending)
            w.start_engine()
            eventually(lambda: any(e['operation'] == pending and e['decision'] == 'deferred'
                                   for e in events(w.engine, 'delete_decision')))
            delete = deletion(w, tenant, machine, 'restart-delete')
            w.wait_status(delete, 'succeeded')
            after = operation_state(w, delete)
            self.assertTrue(after['machine']['meter_quarantined'])
            self.assertEqual(after['machine']['state'], 'deleted')
            self.assertEqual(after['meter'], before['meter'])
            self.assertEqual(after['ledger'], before['ledger'])
            self.assertEqual(after['commitments'][0]['version'], before['commitments'][0]['version'] + 1,
                             'only release on closure, no usage decrement')
            w.stop_engine()
            h.sql(f"UPDATE provisiond.machines SET meter_quarantined=false WHERE id='{machine}'")
            w.start_engine()
            self.assertEqual(summary(w)['meter_quarantines'], 'none')

    def test_short_then_unrated_then_covered(self):
        # LDG-20/40/75/76, WIR-15. No balances. One recorded USD payable of 20 sats, stressed by 4.
        with cleanup_workflow() as w:
            h, tenant = w.h, w.enrol()
            w.stop_engine()
            declare(w)
            deposit = w.request('POST', '/v1/deposits', dict(amount_sats=60), tenant, 'restart-initial')
            path = '/v1/deposits/' + deposit['id']

            def coverage():
                return operator(w, '/v1/provider-accounts/sim-a/billing', method='GET')['coverage']

            def view():
                return w.request('GET', path, tenant=tenant)

            halt = 'SELECT solvency_halt FROM provisiond.funding_health WHERE singleton'
            self.assertEqual(h.sql(halt), 'f')
            self.assertFalse(view()['lightning']['cancelled'])
            operator(w, '/v1/provider-accounts/sim-a/actions/record-billing',
                     dict(kind='invoice', currency='USD', amount_minor=2, provider_ref='bill',
                          billing_period='2026-10', occurred_at='2026-10-31T01:00:00Z',
                          voids_row_id=None, operator_ref='bill'), 'restart-invoice')
            w.rail_holdings(10)
            w.restart_api(dict(PARAMETERS, channel_balance_treatment='exclude_encumbered'))
            w.start_engine()
            eventually(lambda: alarms(w, 'payables_headroom_shortfall'))
            self.assertEqual(h.sql(halt), 't')
            self.assertTrue(coverage()['complete'])
            eventually(lambda: view()['lightning']['cancelled'])
            w.stop_engine()
            h.sql("UPDATE provisiond.rates SET available=false WHERE currency='USD'")
            w.rail_holdings(24)
            w.restart_api(dict(PARAMETERS, channel_balance_treatment='exclude_encumbered'))

            def refused(key):
                error = w.request('POST', '/v1/deposits', dict(amount_sats=60), tenant, key, status=503)['error']
                self.assertEqual((error['kind'], error['details']['gate']), ('halted', 'solvency'))

            refused('before-check')
            w.start_engine()
            self.assertEqual(summary(w)['solvency_halt'], 'solvency')
            # The same transaction retires the shortfall episode when valued terms pass.
            eventually(lambda: h.sql("SELECT count(*) FROM provisiond.alarm_episodes "
                                     "WHERE name='payables_headroom_shortfall'") == '0')
            self.assertEqual(h.sql(halt), 't')
            self.assertEqual(coverage()['omitted_currencies'], ['USD'])
            self.assertFalse(coverage()['complete'])
            refused('incomplete')
            self.assertEqual((view()['gate'], view()['lightning']['cancelled']), ('solvency', True))
            h.sql("UPDATE provisiond.rates SET available=true WHERE currency='USD'")
            eventually(lambda: h.sql(halt) == 'f')
            w.stop_engine()
            w.start_engine()
            self.assertEqual(summary(w)['solvency_halt'], 'none')
            self.assertTrue(coverage()['complete'])
            self.assertEqual((view()['gate'], view()['lightning']['cancelled']), (None, True))
            self.assertNotEqual(w.request('POST', '/v1/deposits', dict(amount_sats=60), tenant, 'restart-after')['id'],
                                deposit['id'])
