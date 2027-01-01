"""RB-A, PRV-9/13/26/32/40/41/42/43 and OPS-33 on the real store."""
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
from secrets import token_hex
import sys
from threading import Thread
import unittest
from zoneinfo import ZoneInfo

from harness import LOOPBACK, eventually
from journey import LnvpsWorkflow
from test_cleanup_journey import alarms
from test_lnvps_journey import cleanup_reports, iteration_only, journey_database
from w4_regressions import funded
from w5 import snapshot
from w6 import deletion
from w7 import establish, operator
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
        try:
            self.account = robot.descriptor(f'http://{LOOPBACK}:{h.ports[5]}', 'auction', **settings)
            self.credentials = h.root / 'credentials'
            self.credentials.mkdir(mode=0o700)
            (self.credentials / 'auction').write_text(f'auction-journey\n{password}\n')
            Workflow.__init__(self, h, operator=True,
                              parameters=dict(PARAMETERS, listing_refresh_seconds=2, rederivation_seconds=1))
        except BaseException:
            self.server.shutdown()
            self.server.server_close()
            raise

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

    def restart_at(self, event=None, operation=None, restored=False):
        if event:
            eventually(lambda: any(e.get('subject') == operation and e.get('hold') == event
                                    for e in self.events('engine', 'test_held')))
        self.engine.kill()
        self.engine.wait(timeout=5)
        self.engine = None
        if event:
            (self.control / event).unlink()
        if restored:
            self.h.sql(f"""UPDATE provisiond.operations SET correlator_kind=NULL,correlator_value=NULL,
                request_summary=request_summary-'correlator',restore_markers_untrusted=true WHERE id='{operation}'""")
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
        with robot_workflow(max_servers=1) as w:
            a, b = (funded(w, key, 5000) for key in ('keyless-a', 'keyless-b'))
            w.robot.delivery, w.robot.keyless = 90, True
            w.robot.fault('POST', robot.ORDERS, 'lost')
            op = w.order(a, 'keyless')
            eventually(lambda: snapshot(w, op)['commitment']['state'] == 'closed', 16)
            pending = snapshot(w, op)
            self.assertEqual((pending['operation']['status'], len(pending['exclusions'])),
                             ('needs_reconciliation', 1), 'keyless history released money but also decided the order')
            status, reply = w.ask(b, 'keyless-cap', 2)
            self.assertEqual((status, reply['error']['details'].get('sold_out')), (400, True))
            with w.robot.lock:
                (order,) = w.robot.orders.values()
                order['due'] = 0
                w.robot.keyless = False
            self.assertEqual(w.machine(op)['external_id'], '101')
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.machines WHERE state='deleted'") == '1', 30)
            w.clean()

        with robot_workflow(delivery_alarm_seconds=3, visibility_seconds=3) as w:
            a, b = (funded(w, key, 5000) for key in ('auction-a', 'auction-b'))
            w.robot.delivery, w.robot.hide_list, w.robot.hide_read = 90, 11, 30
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
                w.robot.advance()
                transaction = order['transaction']
                address = transaction.pop('server_ip')
            attempted = snapshot(w, op)['operation']['resolution_attempted_at']
            eventually(lambda: snapshot(w, op)['operation']['resolution_attempted_at'] != attempted)
            self.assertFalse(alarms(w, 'provider_delivery_identity_mismatch'))
            self.assertFalse(w.robot.sent('GET', '/server/101'))
            with w.robot.lock:
                transaction['server_ip'] = address
            eventually(lambda: snapshot(w, op)['operation']['error']['details']['reconciliation'].get('ready_seen_at'))
            with w.robot.lock:
                w.robot.orders['duplicate'] = dict(order, transaction=dict(transaction, id='duplicate'))
                w.robot.servers[101]['readable'] = 0
            eventually(lambda: alarms(w, 'provider_delivery_identity_mismatch'))
            self.assertEqual(w.status(op), 'needs_reconciliation')
            def two_attempts():
                for _ in range(2):
                    attempted = snapshot(w, op)['operation']['resolution_attempted_at']
                    eventually(lambda: snapshot(w, op)['operation']['resolution_attempted_at'] != attempted)
            with w.robot.lock:
                del w.robot.orders['duplicate']
                transaction['server_number'] = 199
            two_attempts()
            self.assertEqual(w.status(op), 'needs_reconciliation', 'a changed server number still granted ownership')
            with w.robot.lock:
                transaction['server_number'] = 101
                w.robot.servers[101]['readable'] = float('inf')
                w.robot.hide_orders = True
            # Past the provider's history the matched order keeps its reserve, and only the server itself can settle it.
            ordered = w.h.sql(f"SELECT about_to_order_at FROM provisiond.operations WHERE id='{op}'")
            w.h.sql(f"UPDATE provisiond.operations SET about_to_order_at=about_to_order_at-interval '29 days' WHERE id='{op}'")
            two_attempts()
            kept = snapshot(w, op)
            self.assertEqual((kept['operation']['status'], kept['commitment']['state']), ('needs_reconciliation', 'open'))
            self.assertTrue(kept['operation']['error']['details']['reconciliation']['single_match'])
            # The real time again: the delivery counts as a sample of the account's visibility.
            w.h.sql(f"UPDATE provisiond.operations SET about_to_order_at='{ordered}' WHERE id='{op}'")
            w.robot.servers[101]['readable'] = 0
            machine = w.machine(op)
            self.assertEqual(len(alarms(w, 'provider_delivery_identity_mismatch')), 1)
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
        with robot_workflow(negative_seconds=15) as w:
            tenant = funded(w, 'crash', 5000)
            for index, event in enumerate(('hold-robot-key', 'hold-robot-order'), 1):
                (w.control / event).touch()
                operation = w.order(tenant, event, index)
                if index == 2:
                    eventually(lambda: len(w.robot.orders) == 1)
                    with w.robot.lock:
                        (order,) = w.robot.orders.values()
                        order['due'] = 0
                        w.robot.advance()
                        transaction = order['transaction']
                        product = transaction['product']
                        transaction['product'] = dict(product, id=9)
                w.restart_at(event, operation, restored=index == 2)
                if index == 1:
                    w.wait_status(operation, 'failed')
                    self.assertFalse(w.robot.sent('POST', robot.ORDERS))
                    self.assertEqual(snapshot(w, operation)['commitment']['state'], 'closed')
                else:
                    eventually(lambda: snapshot(w, operation)['operation']['resolution_attempted_at'])
                    rejected = snapshot(w, operation)
                    self.assertIsNone(rejected['operation']['correlator_value'])
                    self.assertEqual(rejected['operation']['status'], 'needs_reconciliation')
                    self.assertEqual(rejected['machines'], [])
                    with w.robot.lock:
                        transaction['product'] = product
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
            w.stop_engine()
            w.stop_api()
            establish(w)
            operator(w, 'prepare', extra={'CREDENTIALS_DIRECTORY': str(w.credentials)})
            self.assertEqual(w.h.sql("SELECT status FROM provisiond.provider_account_status WHERE provider_account='lab'"), 'healthy')

    def test_foreign_servers_offer_changes_and_credential_stop(self):
        with robot_workflow(untouchable=[71]) as w:
            tenant = funded(w, 'mismatched', 5000)
            w.robot.delivery = 90
            orders = [w.order(tenant, f'mismatched-{offer}', offer) for offer in (1, 2)]
            eventually(lambda: len(w.robot.orders) == 2)
            w.robot.add_foreign(73)
            w.robot.add_foreign(71)
            with w.robot.lock:
                for order in w.robot.orders.values():
                    order['due'] = 0
                w.robot.advance()
                for order in w.robot.orders.values():
                    transaction = order['transaction']
                    if transaction['product']['id'] == 1:
                        transaction['server_number'] = 73
                    else:
                        transaction.update(server_number=71, server_ip=w.robot.servers[71]['view']['server_ip'])
            for op in orders:
                eventually(lambda: (snapshot(w, op)['operation']['error'] or {}).get('details', {})
                           .get('reconciliation', {}).get('identity_alarm')
                           or w.status(op) == 'succeeded', 16)
                row = snapshot(w, op)
                self.assertEqual((row['operation']['status'], row['commitment']['state'], row['machines']),
                                 ('needs_reconciliation', 'open', []), 'mismatched transaction granted server ownership')
            eventually(lambda: len(alarms(w, 'provider_delivery_identity_mismatch')) == 2)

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
                correlator = "'ssh_key_fingerprint'" if number == 71 else "NULL"
                w.h.sql(f"""UPDATE provisiond.machines SET external_id='{number}',correlator_kind={correlator}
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
            berlin = ZoneInfo('Europe/Berlin')
            day = datetime.now(berlin).date() - timedelta(days=1)
            end = datetime.combine(day, time(0, 15), berlin)
            utc = end.astimezone(timezone.utc)
            w.robot.effective_override = end.isoformat()
            meter_hold = w.control / 'hold-meter'
            meter_hold.touch()
            machine = w.machine(w.order(tenant, 'gone-with-date', 5))
            seed = utc - timedelta(hours=1)
            exact = utc.isoformat()
            w.h.sql(f"""UPDATE provisiond.rate_observations SET accepted_at='{seed.isoformat()}',
                observed_at='{seed.isoformat()}',staleness_bound_seconds=604800 WHERE currency='EUR';
                UPDATE provisiond.machines SET created_at='{seed.isoformat()}'::timestamptz-interval '1 second',
                    meter_seed_at='{seed.isoformat()}' WHERE id='{machine['id']}';
                UPDATE provisiond.meter_totals SET high_water_mark='{seed.isoformat()}',billing_period='{seed:%Y-%m}'
                    WHERE subject_id='{machine['id']}'""")
            # The account passes see the server gone while its deletion has not stored the accepted date.
            hold = w.control / 'hold-scheduled-delete'
            hold.touch()
            operation = deletion(w, tenant, machine['id'], 'auction-already-gone-with-date')
            eventually(lambda: any(e['subject'] == operation for e in w.events('engine', 'test_held')))
            path = f"/server/{machine['external_id']}"
            reads = len(w.robot.sent('GET', path))
            charging = lambda: w.h.sql(f"SELECT meter_stopped_at IS NULL FROM provisiond.machines WHERE id='{machine['id']}'") == 't'
            eventually(lambda: not charging() or len(w.robot.sent('GET', path)) >= reads + 3)
            self.assertTrue(charging(), 'an account pass ended the charge before the deletion brought its date')
            hold.unlink()
            w.wait_status(operation, 'succeeded', 35)
            self.assertEqual(w.h.sql(f"""SELECT effective_cancellation_date='{exact}'::timestamptz
                AND meter_stopped_at=effective_cancellation_date FROM provisiond.machines WHERE id='{machine['id']}'"""),
                             't', 'gone write charged beyond the accepted effective instant')
            self.assertEqual(w.h.sql(f"""SELECT sum(-amount_sats) FROM provisiond.ledger_entries
                WHERE machine_id='{machine['id']}' AND kind='usage_debit'"""), '56')
            self.assertFalse(any(a['details']['provider_account'] == 'lab'
                                 and a['details']['external_id'] == machine['external_id']
                                 for a in alarms(w, 'provider_cancellation_delayed')))
            meter_hold.unlink()

            machine = w.machine(w.order(tenant, 'listed-after-date', 6))
            w.robot.cancel_delay = 60
            w.cancel(tenant, machine, 'past-date-listed')
            self.assertIn(int(machine['external_id']), w.robot.servers)
            self.assertEqual(w.h.sql(f"""SELECT effective_cancellation_date='{exact}'::timestamptz
                AND state='cancellation_scheduled' FROM provisiond.machines WHERE id='{machine['id']}'"""), 't')
            # The meter's already posted seed precedes any further read. Place the test
            # mark one second before the accepted date and let the periodic meter reach it.
            seed = (utc - timedelta(seconds=1)).isoformat()
            w.h.sql(f"""UPDATE provisiond.meter_totals SET high_water_mark='{seed}',billing_period='{utc:%Y-%m}'
                WHERE subject_id='{machine['id']}'""")
            eventually(lambda: w.h.sql(f"""SELECT max(high_water_mark)='{exact}'::timestamptz
                FROM provisiond.meter_totals WHERE subject_id='{machine['id']}'""") == 't', 15)
            with w.robot.lock:
                w.robot.remove_server(int(machine['external_id']))
            w.robot.effective_override = None
            w.robot.fault('POST', robot.ORDERS, 'throttle')
            refused = w.order(tenant, 'order-throttle', 1)
            w.wait_status(refused, 'failed')
            self.assertEqual(snapshot(w, refused)['operation']['error']['details']['status'], 403)
            status, reply = w.ask(tenant, 'stopped-by-order-limit', 2)
            self.assertEqual((status, reply['error']['kind']), (429, 'rate_limited'))
            self.assertEqual(len(w.robot.sent('POST', robot.ORDERS)), 3)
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
            def coverage(machine):
                return json.loads(w.h.sql(f"""SELECT jsonb_build_object('reserved',c.reserved_sats,
                    'date',m.effective_cancellation_date,'deficiencies',
                    (SELECT COALESCE(jsonb_object_agg(id,native_minor),'{{}}') FROM provisiond.operator_deficiencies
                     WHERE machine_id=m.id AND cause='exception_branch')) FROM provisiond.machines m
                    JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open'
                    WHERE m.id='{machine['id']}'"""))
            covered = coverage(machine)
            self.assertGreater(covered['reserved'], 500)
            self.assertEqual(covered['deficiencies'], {})
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.channel_closures WHERE closed_until>now()") == '0')
            low = funded(w, 'cancellation-shortfall', 300)
            another = w.machine(w.order(low, 'shortfall', 3))
            w.cancel(low, another, 'insufficient-funds')
            short = coverage(another)
            (deficiency,) = short['deficiencies']
            opening_rate = f"SELECT rate_num FROM provisiond.operator_deficiencies WHERE id='{deficiency}'"
            rate = w.h.sql(opening_rate)
            self.assertGreater(short['deficiencies'][deficiency], 0)
            self.assertEqual(w.request('GET', '/v1/balance', tenant=low)['available_sats'], 0)
            # This valid rate no longer fits in the machine's i64 runway fraction.
            w.h.sql("UPDATE provisiond.rates SET value=jsonb_set(value,'{rate_num}','9007199254740881') WHERE currency='EUR'")
            eventually(lambda: coverage(another)['deficiencies'].get(deficiency, 0) > short['deficiencies'][deficiency])
            self.assertEqual(w.h.sql(opening_rate), rate)
            self.assertEqual(coverage(another)['date'], short['date'])
            with w.robot.lock:
                w.robot.remove_server(int(machine['external_id']))
                w.robot.remove_server(int(another['external_id']))
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.machines WHERE meter_stopped_at IS NULL") == '0')
            self.assertEqual(w.h.sql(f"SELECT native_minor FROM provisiond.operator_deficiencies WHERE id='{deficiency}'"), '0')
            w.clean()


if __name__ == '__main__':
    unittest.main()
