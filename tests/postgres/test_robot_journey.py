"""RB-A, PRV-9/13/26/32/40/41/42/43 and OPS-33 on the real store."""
from contextlib import contextmanager
import json
from pathlib import Path
from secrets import token_hex
import sys
from threading import Thread
import unittest

from harness import LOOPBACK, eventually
from journey import LnvpsWorkflow
from test_cleanup_journey import alarms
from test_lnvps_journey import cleanup_reports, iteration_only, journey_database
from w4_regressions import funded
from w5 import snapshot
from w6 import deletion
from workflow import PARAMETERS, Workflow, http, trace_events

sys.path.insert(0, str(Path(__file__).parents[2] / 'tools/regtest'))
import robot


class RobotWorkflow(LnvpsWorkflow):
    def __init__(self, h, **settings):
        password = token_hex(24)
        self.robot = robot.Robot('auction-journey', password)
        h.release_port(h.ports[5])
        self.server = robot.Server(h.ports[5], self.robot)
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.account = robot.descriptor(f'http://{LOOPBACK}:{h.ports[5]}', 'auction', **settings)
        self.credentials = h.root / 'credentials'
        self.credentials.mkdir(mode=0o700)
        (self.credentials / 'auction').write_text(f'auction-journey\n{password}\n')
        Workflow.__init__(self, h, operator=True,
                          parameters=dict(PARAMETERS, listing_refresh_seconds=2, rederivation_seconds=1))

    def launch_api(self):
        if self.children[-1:] == [self.rail]:
            result = super().launch_api()
            self.h.sql(f"INSERT INTO provisiond.rates VALUES('EUR','{json.dumps(dict(self.rate, currency='EUR'))}',true)")
            return result
        return Workflow.launch_api(self)

    def ask(self, tenant, key, offer=1):
        body = dict(self.create_body(tenant), offer=str(offer), region='fsn1',
                    max_commitment_sats=100_000, user_data='first boot data')
        return http(self.h.ports[4], 'POST', '/v1/machines', body, tenant['spending_token'], f'auction-{key}')[:2]

    def order(self, tenant, key, offer=1):
        status, body = self.ask(tenant, key, offer)
        assert status == 202, (status, body)
        return body['id']

    def machine(self, op):
        self.wait_status(op, 'succeeded', 35)
        row = snapshot(self, op)
        assert row['operation']['correlator_kind'] == 'ssh_key_fingerprint'
        (machine,) = row['machines']
        assert machine['correlator_value'] == row['operation']['correlator_value']
        return machine

    def restart_at(self, event=None, operation=None):
        if event:
            eventually(lambda: any(e.get('subject') == operation and e.get('hold') == event
                                    for e in self.events('engine', 'test_held')))
        self.engine.kill()
        self.engine.wait(timeout=5)
        self.engine = None
        if event:
            (self.control / event).unlink()
        self.start_engine()
        self.converged('lab')

    def cancel(self, tenant, machine, suffix):
        operation = deletion(self, tenant, machine['id'], f'auction-{suffix}')
        self.wait_status(operation, 'succeeded', 35)
        return operation

    def clean(self):
        eventually(lambda: cleanup_reports(self.h, 'key') == set(self.robot.keys) - {'marker'})
        self.robot.remove_keys()
        eventually(lambda: not cleanup_reports(self.h, 'key'))
        assert not self.robot.servers and not self.robot.addresses
        assert not self.robot.violations, self.robot.violations
        assert self.h.sql("SELECT count(*) FROM provisiond.machines WHERE meter_stopped_at IS NULL") == '0'


@contextmanager
def robot_workflow(**settings):
    with journey_database('hooks') as h:
        w = RobotWorkflow(h, **settings)
        try:
            w.start_engine()
            w.converged('lab')
            eventually(lambda: h.sql("SELECT count(*) FROM provisiond.offer_listings") == '1')
            yield w
        finally:
            try:
                w.close()
            finally:
                w.server.shutdown()
                w.server.server_close()
                assert not w.robot.violations, w.robot.violations
                assert h.cleanup()


@iteration_only
class RobotJourneys(unittest.TestCase):
    def test_one_offer_two_customers_delivery_caps_and_cleanup(self):
        with robot_workflow(delivery_alarm_seconds=3, visibility_seconds=3) as w:
            a, b = (funded(w, key, 5000) for key in ('auction-a', 'auction-b'))
            w.robot.delivery, w.robot.hide_list, w.robot.hide_read = 90, 11, 2
            w.stop_engine()
            op = w.order(a, 'first')
            status, refused = w.ask(b, 'same-offer')
            self.assertEqual((status, refused['error']['details']['reason']), (409, 'state'))
            w.start_engine()
            eventually(lambda: len(w.robot.sent('POST', robot.ORDERS)) == 1)
            for limit, value in [('max_servers', 1), ('max_month_cents', 6339)]:
                w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(descriptor,'{{{limit}}}','{value}')")
                status, refused = w.ask(b, f'cap-{limit}', 2)
                self.assertEqual((status, refused['error']['details'].get('sold_out')), (400, True))
                w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(descriptor,'{{{limit}}}', '{w.account[limit]}')")
            eventually(lambda: alarms(w, 'provider_delivery_overdue'), 15)
            pending = snapshot(w, op)
            self.assertTrue(pending['operation']['error']['details']['reconciliation']['in_progress'])
            self.assertEqual(pending['commitment']['state'], 'open')
            self.assertEqual(len(pending['exclusions']), 1)
            w.restart_at()
            with w.robot.lock:
                (order,) = w.robot.orders.values()
                order['due'] = 0
            machine = w.machine(op)
            self.assertEqual(machine['external_id'], '101')
            self.assertEqual(machine['state'], 'running')
            self.assertEqual(machine['region'], 'fsn1')
            self.assertEqual(len(machine['public_ips']), 2)
            accepted = snapshot(w, op)['operation']['request_summary']['offer']['accepted_terms']['offer']
            self.assertEqual((accepted['recurring_price'], accepted['month_limit']), ('0.0507', '31.7'))
            self.assertEqual(accepted['size'], dict(cpus=6, cpus_shared=False, memory_gb=32, disk_gb=1024))
            self.assertEqual(len(w.robot.sent('POST', robot.ORDERS)), 1)
            w.robot.cancel_delay = 2
            w.robot.keep_address = True
            w.cancel(a, machine, 'scheduled')
            eventually(lambda: w.h.sql("SELECT state FROM provisiond.machines") == 'deleted', 30)
            self.assertEqual(len(w.robot.sent('POST', '/server/101/cancellation')), 1)
            eventually(lambda: any(report.startswith('ip-v4-') for report in cleanup_reports(w.h, 'machine')))
            with w.robot.lock:
                w.robot.addresses.clear()
            eventually(lambda: not cleanup_reports(w.h, 'machine'))
            w.clean()

    def test_crashes_loss_and_cancelled_order(self):
        with robot_workflow() as w:
            tenant = funded(w, 'crash', 5000)
            for index, event in enumerate(('hold-robot-key', 'hold-robot-order'), 1):
                (w.control / event).touch()
                operation = w.order(tenant, event, index)
                w.restart_at(event, operation)
                if index == 1:
                    w.wait_status(operation, 'failed')
                    self.assertFalse(w.robot.sent('POST', robot.ORDERS))
                    self.assertEqual(snapshot(w, operation)['commitment']['state'], 'closed')
                else:
                    machine = w.machine(operation)
                    self.assertEqual(len(w.robot.sent('POST', robot.ORDERS)), 1)
                    path = f"/server/{machine['external_id']}/cancellation"
                    w.robot.fault('POST', path, 'lost')
                    w.cancel(tenant, machine, 'lost-delete')
                    self.assertEqual(len(w.robot.sent('POST', path)), 1)
            w.robot.fault('POST', robot.ORDERS, 'lost')
            operation = w.order(tenant, 'lost-order', 3)
            machine = w.machine(operation)
            w.cancel(tenant, machine, 'after-lost-order')
            w.robot.cancel_order = True
            operation = w.order(tenant, 'cancelled-order', 4)
            w.wait_status(operation, 'failed')
            row = snapshot(w, operation)
            self.assertEqual(row['commitment']['state'], 'closed')
            self.assertTrue(row['operation']['resolution_evidence']['order_cancelled'])
            self.assertEqual(len(w.robot.sent('POST', robot.ORDERS)), 3)
            w.clean()

    def test_foreign_servers_offer_changes_and_credential_stop(self):
        with robot_workflow(untouchable=[71]) as w:
            tenant = funded(w, 'guarded', 5000)
            w.robot.add_foreign(71)
            w.robot.add_foreign(72)
            eventually(lambda: cleanup_reports(w.h, 'machine') == {'72'})
            status, refusal = w.ask(tenant, 'foreign')
            self.assertEqual((status, refusal['error']['details'].get('sold_out')), (400, True))
            with w.robot.lock:
                w.robot.remove_server(72)
            eventually(lambda: not cleanup_reports(w.h, 'machine'))
            for offer, fault in enumerate(('sold', 'dearer', 'smaller'), 1):
                w.robot.fault('GET', f'{robot.MARKET}/{offer}', fault)
                operation = w.order(tenant, fault, offer)
                w.wait_status(operation, 'failed')
                error = snapshot(w, operation)['operation']['error']
                self.assertTrue(error['details'].get('sold_out') or error['details']['reason'] == 'price_moved')
            self.assertFalse(w.robot.sent('POST', robot.ORDERS))
            operation = w.order(tenant, 'owned', 4)
            machine = w.machine(operation)
            # A manually attached row is not proof this store bought the number.
            for number in (71, 72):
                w.robot.add_foreign(number)
                w.h.sql(f"""UPDATE provisiond.machines SET external_id='{number}',correlator_kind=NULL
                    WHERE id='{machine['id']}'""")
                refused = deletion(w, tenant, machine['id'], f'foreign-{number}')
                w.wait_status(refused, 'failed')
                self.assertFalse(w.robot.sent('POST', f'/server/{number}/cancellation'))
                if number == 72:
                    with w.robot.lock:
                        w.robot.remove_server(number)
            w.h.sql(f"""UPDATE provisiond.machines SET external_id='{machine['external_id']}',
                correlator_kind='ssh_key_fingerprint' WHERE id='{machine['id']}'""")
            w.robot.ordering = False
            eventually(lambda: any(e['request']['status'] == 401 and e['request']['path'].startswith('/order/')
                                   for e in w.events('engine', 'robot_request')))
            w.cancel(tenant, machine, 'ordering-disabled')
            with w.robot.lock:
                w.robot.remove_server(71)
            w.clean()
            with w.robot.lock:
                before = len(w.robot.requests)
                w.robot.login = False
            eventually(lambda: w.h.sql("SELECT status FROM provisiond.provider_account_status") == 'credentials_rejected')
            attempted = w.robot.requests[before:]
            self.assertLessEqual(len(attempted), 2)
            self.assertEqual([p for _, p in attempted if not p.startswith('/order/')], ['/key'])
            sent = len(w.robot.requests)
            w.stop_engine()
            w.start_engine()
            eventually(lambda: any(e['event'] == 'startup_summary' for e in trace_events(w.engine.log)))
            self.assertEqual(len(w.robot.requests), sent)

    def test_throttles_and_future_cancellation(self):
        with robot_workflow() as w:
            tenant = funded(w, 'throttle', 5000)
            w.robot.fault('POST', robot.ORDERS, 'throttle')
            refused = w.order(tenant, 'order-throttle', 1)
            w.wait_status(refused, 'failed')
            self.assertEqual(snapshot(w, refused)['operation']['error']['details']['status'], 403)
            status, reply = w.ask(tenant, 'stopped-by-order-limit', 2)
            self.assertEqual((status, reply['error']['kind']), (429, 'rate_limited'))
            self.assertEqual(len(w.robot.sent('POST', robot.ORDERS)), 1)
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.channel_closures WHERE closed_until>now()") == '0')
            machine = w.machine(w.order(tenant, 'future-cancellation', 2))
            w.robot.future_days, w.robot.refuse_now = 1, True
            path = f"/server/{machine['external_id']}"
            w.robot.fault('GET', path, 'throttle')
            w.cancel(tenant, machine, 'future')
            self.assertEqual(len(w.robot.sent('POST', path+'/cancellation')), 2)
            self.assertEqual(w.h.sql(f"SELECT state FROM provisiond.machines WHERE id='{machine['id']}'"), 'cancellation_scheduled')
            self.assertEqual({entry['details']['path'] for entry in alarms(w, 'provider_rate_limited')}, {robot.ORDERS, path})
            self.assertTrue(alarms(w, 'provider_cancellation_delayed'))
            with w.robot.lock:
                w.robot.remove_server(int(machine['external_id']))
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.machines WHERE meter_stopped_at IS NULL") == '0')
            w.clean()


if __name__ == '__main__':
    unittest.main()
