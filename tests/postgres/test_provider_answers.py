"""CNF-278/228/233/250: retained account status and mapped network observations."""
import unittest

from harness import eventually
from test_lnvps_journey import iteration_only, journey_database
from test_restart_journey import queue_create, record_status, tenant_of
from w6 import deletion, operation_state
from w6_extension import priced, usage
from workflow import Workflow


@iteration_only
class ProviderAnswerTests(unittest.TestCase):
    def test_account_status_retains_meters_and_reports_distinct_tenants(self):
        with journey_database() as h:
            w = Workflow(h, default_build=True, operator=True)
            try:
                with priced(w, unit=0, price='0.90'):
                    w.stop_api()
                    h.sql("""INSERT INTO provisiond.provider_accounts
                        SELECT 'sim-c',false,descriptor||'{"account":"sim-c"}'
                        FROM provisiond.provider_accounts WHERE account='sim-a'""")
                    w.provider_control(offers={a: [w.offer] for a in ('sim-a', 'sim-b', 'sim-c')})
                    w.launch_api()
                    w.start_engine()
                    statuses = [('sim-a', 'account_unreachable'), ('sim-b', 'credentials_rejected'),
                                ('sim-c', 'terminated')]
                    moved = []
                    for account, status in statuses:
                        with self.subTest(status=status):
                            tenant = tenant_of(w, account, status)
                            op = queue_create(w, tenant, status, runway_seconds=180, max_commitment_sats=2000)
                            w.wait_status(op, 'succeeded')
                            if status == 'terminated':
                                assigned = tenant_of(w, account, 'assigned-without-machine')
                                h.sql(f"""UPDATE provisiond.tenant_provider_accounts SET provider_account='sim-a'
                                    WHERE tenant_id='{tenant['tenant_id']}'""")
                                answer = record_status(w, account, status, 'record-' + status)
                                self.assertEqual(answer['affected_tenants'], [tenant['tenant_id']])
                                self.assertEqual(answer['assigned_tenants'], [assigned['tenant_id']])
                                self.assertEqual(answer['commitments_released'], 1)
                                state = operation_state(w, op)
                                self.assertEqual(state['machine']['state'], 'deleted')
                                self.assertEqual(state['commitments'][0]['state'], 'closed')
                                continue

                            answer = record_status(w, account, status, 'record-' + status)
                            self.assertEqual((answer['affected_tenants'], answer['assigned_tenants'],
                                              answer['commitments_released']), ([], sorted([*moved, tenant['tenant_id']]), 0))
                            held = operation_state(w, op)
                            after = eventually(lambda: self.posted_after(w, op, held))
                            self.assertEqual(after['commitments'][0]['state'], 'open')
                            self.assertLess(after['commitments'][0]['reserved_sats'],
                                            held['commitments'][0]['reserved_sats'])
                            if status == 'account_unreachable':
                                # API-57: a tenant without a healthy account gets the next one.
                                eventually(lambda: h.sql(f"""SELECT provider_account FROM provisiond.tenant_provider_accounts
                                    WHERE tenant_id='{tenant['tenant_id']}' AND provider_account<>'sim-a'""") == 'sim-b')
                                moved = [tenant['tenant_id']]
                                recovery = record_status(w, account, 'healthy', 'recover-unreachable')
                                self.assertEqual((recovery['affected_tenants'], recovery['commitments_released']),
                                                 ([], 0))
                                self.assertLessEqual(operation_state(w, op)['commitments'][0]['reserved_sats'],
                                                     after['commitments'][0]['reserved_sats'])
            finally:
                try:
                    w.close()
                finally:
                    assert h.cleanup()

    @staticmethod
    def posted_after(w, op, previous):
        state = operation_state(w, op)
        return state if len(usage(state)) > len(usage(previous)) else None

    def test_network_evidence_does_not_pause_billing_or_invent_clearance(self):
        with journey_database() as h:
            w = Workflow(h, default_build=True)
            try:
                with priced(w, unit=0, price='0.90'):
                    w.start_engine()
                    tenant = tenant_of(w, 'sim-a', 'network-views')
                    op = queue_create(w, tenant, 'network-views', runway_seconds=180, max_commitment_sats=2000)
                    w.wait_status(op, 'succeeded')
                    machine = operation_state(w, op)['machine']
                    path = '/v1/machines/' + machine['id']
                    view = lambda: w.request('GET', path, tenant=tenant)
                    unknown = dict(status='unknown', source=None, observed_at=None)
                    self.assertEqual(view()['network_restriction'], unknown)
                    resource = w.external()['resources'][machine['external_id']]
                    w.provider_control(fixture_resource=dict(resource, locked=True))
                    self.assertEqual(view()['network_restriction'], unknown)

                    w.provider_control(fixture_resource=dict(resource, provider_restricted=True))
                    restricted = eventually(lambda: self.restriction(view(), 'restricted'))
                    self.assertEqual(restricted['source'], 'provider_api')
                    self.assertIsNotNone(restricted['observed_at'])
                    before = operation_state(w, op)
                    self.assertIsNotNone(view()['runway_until'])
                    after = eventually(lambda: self.posted_after(w, op, before))
                    self.assertLess(after['commitments'][0]['reserved_sats'],
                                    before['commitments'][0]['reserved_sats'])

                    w.provider_control(fixture_resource=dict(resource, provider_restricted=False))
                    self.assertEqual(eventually(lambda: self.restriction(view(), 'unknown')), unknown)
                    self.assertEqual(h.sql(f"""SELECT provider_restricted=false AND provider_observed_at IS NOT NULL
                        FROM provisiond.machines WHERE id='{machine['id']}'"""), 't')
                    w.provider_control(fixture_resource=dict(resource, provider_restricted=True))
                    eventually(lambda: self.restriction(view(), 'restricted'))
                    delete = deletion(w, tenant, machine['id'], 'restricted-delete')
                    w.wait_status(delete, 'succeeded')
            finally:
                try:
                    w.close()
                finally:
                    assert h.cleanup()

    @staticmethod
    def restriction(view, expected):
        restriction = view['network_restriction']
        return restriction if restriction['status'] == expected else None
