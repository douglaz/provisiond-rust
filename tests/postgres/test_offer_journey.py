"""CNF-313/340: feed and descriptor terms at listing, admission and dispatch."""
import json
import time
import unittest

from test_lnvps_journey import check_declarations, iteration_only, journey_database
from w4_regressions import funded
from w5 import snapshot
from w6 import deletion
from workflow import Workflow


@iteration_only
class OfferTests(unittest.TestCase):
    def test_declared_offer_terms(self):
        with journey_database() as h:
            w = Workflow(h, default_build=True)
            try:
                w.stop_api()
                date = time.strftime('%Y-%m-%d', time.gmtime())
                account = 'sim-a'
                good = dict(w.offer, id='declared', billing_unit=None, traffic_bound=None)
                changes = dict(channels=['orders', 'alternate'], cancellation_bound={name: date for name in
                               ('declared', 'allowance', 'no-traffic', 'no-unit')},
                               traffic_bound={'declared': 'unlimited', 'no-traffic': None},
                               billing_unit={'declared': dict(seconds=60, native_floor='0.02')})
                offers = [good,
                          dict(w.offer, id='allowance', traffic_bound=dict(allowance_bytes=100, headroom_bytes=10)),
                          dict(w.offer, id='no-traffic', traffic_bound=None),
                          dict(w.offer, id='no-unit', billing_unit=None),
                          dict(w.offer, id='no-cancel')]
                h.sql(f"UPDATE provisiond.provider_accounts SET assignable=(account='{account}')")
                h.sql(f"""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{json.dumps(changes)}'
                          WHERE account='{account}'""")
                h.sql(f"UPDATE provisiond.offer_listings SET offers='{json.dumps(offers)}'")
                w.provider_control(offers={account: offers})
                w.launch_api()
                tenant = funded(w, 'declared-offer', 1000)
                direct = f'/v1/providers/{account}/offers'
                for path in ('/v1/providers', direct):
                    (quote,) = w.request('GET', path, tenant=tenant)['offers']
                    self.assertEqual((quote['id'], quote['billing_unit_seconds'], quote['first_unit_sats'],
                                      quote['traffic_bound'], quote['install_strategies']),
                                     ('declared', 60, 22, 'unlimited', []))

                counts = "SELECT (SELECT count(*) FROM provisiond.operations), " \
                         "(SELECT count(*) FROM provisiond.commitments), " \
                         "(SELECT count(*) FROM provisiond.idempotency_records)"
                before, provider = h.sql(counts), w.external()
                for withheld in offers[1:]:
                    refusal = w.request('POST', '/v1/machines', dict(w.create_body(tenant), offer=withheld['id']),
                                        tenant, 'withheld-' + withheld['id'], status=400)['error']
                    self.assertEqual((refusal['kind'], refusal['details'].get('reason')),
                                     ('invalid_request', 'offer_not_sellable'), refusal)
                self.assertEqual((h.sql(counts), w.external()), (before, provider))

                op = w.request('POST', '/v1/machines', dict(w.create_body(tenant), offer='declared'),
                               tenant, 'declared-offer', status=202)['id']
                w.start_engine()
                w.wait_status(op, 'succeeded')
                seconds = h.sql(f"""SELECT native_terms #>> '{{offer,billing_unit,seconds}}'
                    FROM provisiond.machines WHERE id=(SELECT machine_id
                    FROM provisiond.operations WHERE id='{op}')""")
                self.assertEqual(seconds, '60')
                state = snapshot(w, op)
                w.wait_status(deletion(w, tenant, state['machines'][0]['id'], 'declared-delete'), 'succeeded')
                asked = {(e['path'], e.get('channel')) for e in map(json.loads, (h.root/'provider/timing.jsonl').read_text().splitlines())
                         if e.get('account') == account}
                paths = {path for path, _ in asked}
                check_declarations(
                    self, state, dict(list_offers='/offers' in paths, provision_virtual='/order' in paths, delete_machine='/delete' in paths),
                    dict(account=account, kind='local_simulator', ordering_channels=[dict(
                        name=name, provider_payment='invoiced_later', correlator='operation_id', offer_is_resource=False,
                        order_budget=dict(limit=20, per=86400)) for name in ('orders', 'alternate')],
                        evidence_sources=dict(delete=['write_goal_state', 'resource_read']),
                        visibility_window=dict(declared_seconds=1, sample_size=0, unmeasured=True),
                        rescue_address_family=None, surviving_attachments=[],
                        **{k: changes[k] for k in ('cancellation_bound', 'traffic_bound', 'billing_unit')}),
                    dict(ordering_channels={('/enumerate', 'orders'), ('/enumerate', 'alternate')} <= asked,
                         evidence_sources='/get' in paths, traffic_bound=quote['traffic_bound'] == 'unlimited', billing_unit=seconds == '60'))
            finally:
                try:
                    w.close()
                finally:
                    assert h.cleanup()
