"""RB-A, PRV-9/13/26/32/40/41/42/43 and OPS-33 on the real store."""
from base64 import b64encode
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
import hashlib
import json
from pathlib import Path
from secrets import token_hex
import subprocess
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
        self.case = 'robot'
        self.customer_key = h.root / 'customer-key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(self.customer_key)],
                       check=True, timeout=5)
        self.seed = f'#cloud-config\n# {token_hex(32)}\n'
        disk_root = h.root / 'guests'
        disk_root.mkdir(mode=0o700)
        h.release_port(h.ports[8])
        self.robot = robot.Robot('auction-journey', password, disk_root=disk_root, ssh_port=h.ports[8])
        h.release_port(h.ports[5])
        self.server = robot.Server(h.ports[5], self.robot)
        Thread(target=self.server.serve_forever, daemon=True).start()
        try:
            bounds = dict(rescue_seconds=9, first_start_seconds=6, installation_seconds=30, min_ready_seconds=10)
            bounds.update(settings)
            self.account = robot.descriptor(f'http://{LOOPBACK}:{h.ports[5]}', 'auction', **bounds)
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

    def ask(self, tenant, key, offer=1, **changes):
        body = dict(self.create_body(tenant), offer=str(offer), region='fsn1',
                    max_commitment_sats=100_000, user_data=self.seed,
                    ready_by=(datetime.now(timezone.utc)+timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M:%SZ'),
                    ssh_public_keys=[self.customer_key.with_suffix('.pub').read_text().strip()])
        body.update(changes)
        if body['ready_by'] is None:
            del body['ready_by']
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
                w.robot.close_guests()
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
            w.wait_status(op, 'failed', 30)
            self.assertEqual(snapshot(w, op)['machines'], [])
            self.assertEqual(len(w.robot.sent('POST', '/server/101/cancellation')), 1)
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
            w.robot.hide_orders = False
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
                    eventually(lambda: snapshot(w, operation)['operation']['installation_step'] == 'cancelling')
                    self.assertFalse(w.robot.sent('POST', '/server/102/cancellation'))
                    with w.robot.lock:
                        w.robot.remove_server(102)
                    w.wait_status(operation, 'failed', 30)
                    self.assertEqual(snapshot(w, operation)['machines'], [])
                    self.assertEqual(len(w.robot.sent('POST', robot.ORDERS)), 1)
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


def private_seed_absent(w):
    # Keep the dump in memory even if an assertion fails. The test runner logs
    # stdout for its usual command wrapper.
    dump = subprocess.run(['pg_dump', '-h', LOOPBACK, '-p', str(w.h.ports[0]), '-U', 'administrator',
                           '-d', 'postgres', '--no-owner', '--data-only'], env=w.h.env, check=True,
                          capture_output=True, timeout=20).stdout
    marker = w.seed.splitlines()[-1].removeprefix('# ').encode()
    # Drop the base64 characters that depend on bytes outside the marker.
    needles = [marker, *(b64encode(b'x' * offset + marker)[(8 * offset + 5) // 6 : 8 * (offset + len(marker)) // 6]
                         for offset in range(3))]
    assert not any(needle in dump for needle in needles), 'first-boot text remained in stored rows'
    for log in w.h.root.rglob('*'):
        if log.is_file() and log.suffix in ('.log', '.stderr', '.stdout', '.json', '.jsonl'):
            data = log.read_bytes()
            assert not any(needle in data for needle in needles), f'first-boot text reached {log.name}'


@iteration_only
class IncludedInstallation(unittest.TestCase):
    def test_robot_first_start(self):
        with robot_workflow(negative_seconds=2, rescue_seconds=30, first_start_seconds=14) as w:
            tenant = funded(w, 'installed', 5000)
            short = (datetime.now(timezone.utc)+timedelta(seconds=4)).strftime('%Y-%m-%dT%H:%M:%SZ')
            for key, changes, field in [('wrong-image', dict(image='unknown'), '/image'),
                                        ('no-deadline', dict(ready_by=None), '/ready_by'),
                                        ('short-deadline', dict(ready_by=short), '/ready_by')]:
                code, refusal = w.ask(tenant, key, **changes)
                self.assertEqual((code, refusal['error']['details']['field']), (400, field))
            for route in ('/v1/providers', '/v1/providers/lab/offers'):
                self.assertFalse(w.request('GET', route, tenant=tenant)['offers'])
                offer = w.request('GET', route+'?include_kinds=bare_metal', tenant=tenant)['offers'][0]
                self.assertEqual((offer['included_install'], offer['min_ready_seconds']), ('ubuntu-24.04', 10))
            self.assertFalse(w.robot.orders)

            (w.control / 'hold-robot-installing').touch()
            operation = w.order(tenant, 'initial')
            (w.control / 'hold-robot-restarting').touch()
            w.restart_at('hold-robot-installing', operation)
            eventually(lambda: any(e.get('hold') == 'hold-robot-restarting' and e.get('subject') == operation
                                    for e in w.events('engine', 'test_held')))
            self.assertEqual(len(w.robot.sent('POST', '/reset/101')), 1)
            (w.control / 'hold-robot-installing').touch()
            w.restart_at('hold-robot-restarting', operation)
            self.assertEqual(snapshot(w, operation)['operation']['installation_step'], 'restarting')
            eventually(lambda: snapshot(w, operation)['operation']['installation_attempt'] == 2)
            self.assertEqual(len(w.robot.sent('POST', '/reset/101')), 1)
            self.assertEqual(len(w.robot.sent('POST', robot.ORDERS)), 1)
            (w.control / 'hold-robot-after-reboot').touch()
            w.robot.keep_rescue_active = True
            (w.control / 'hold-robot-installing').unlink()
            eventually(lambda: any(e.get('hold') == 'hold-robot-after-reboot' and e.get('subject') == operation
                                    for e in w.events('engine', 'test_held')), 35)
            paused = snapshot(w, operation)
            self.assertEqual((paused['operation']['installation_step'], paused['commitment']['state'],
                              paused['machines'], paused['ledger']), ('restarting', 'open', [], []))
            self.assertIs(paused['operation']['installation_request'], True)
            # Make the other create the first item an installation worker would take.
            w.robot.rescue_faults.extend(['no-port', 'hook'])
            second = w.order(tenant, 'during-installation', 2)
            eventually(lambda: snapshot(w, second)['operation']['installation_step'] == 'installing')
            w.h.sql(f"""UPDATE provisiond.operations SET installation_step_at=(
                SELECT installation_step_at-interval '1 second' FROM provisiond.operations WHERE id='{operation}')
                WHERE id='{second}'""")
            self.assertFalse(alarms(w, 'unrecorded_provider_resource'))
            (w.control / 'hold-robot-after-reboot').unlink()
            eventually(lambda: w.robot.guests[102].boots == 1)
            self.assertEqual(w.status(operation), 'needs_reconciliation')
            guest = w.robot.guests[101]
            with w.robot.lock:
                guest.active = False
                w.robot.keep_rescue_active = False
                w.robot.servers[101]['readable'] = float('inf')
            eventually(lambda: w.h.sql(f"""SELECT installation_pins->>'started_at' IS NOT NULL
                FROM provisiond.operations WHERE id='{operation}'""") == 't')
            eventually(lambda: w.h.sql(f"""SELECT clock_timestamp()-installation_step_at>interval '15 seconds'
                FROM provisiond.operations WHERE id='{operation}'""") == 't')
            with w.robot.lock:
                w.robot.servers[101]['readable'] = 0
            w.wait_status(operation, 'succeeded', 8)
            self.assertEqual(snapshot(w, second)['operation']['installation_attempt'], 1)
            machine = w.machine(operation)
            self.assertEqual(len(w.robot.sent('POST', '/reset/101')), 3)
            self.assertFalse(w.robot.sent('POST', '/server/101/cancellation'))
            self.assertIsNone(snapshot(w, operation)['operation']['installation_request'])
            self.assertEqual((guest.folder/'events').read_text().splitlines(),
                             ['rescue-login', 'installation', 'utc-clock'] * 2)
            seed = guest.folder/'disk/var/lib/cloud/seed/nocloud'
            self.assertEqual(hashlib.sha256((seed/'user-data').read_bytes()).digest(),
                             hashlib.sha256(w.seed.encode()).digest())
            self.assertIn(f'instance-id: {operation}', (seed/'meta-data').read_text())
            self.assertEqual((seed.stat().st_mode & 0o777, (seed/'user-data').stat().st_mode & 0o777), (0o700, 0o600))
            self.assertFalse(any('Failed publickey' in p.read_text() or 'Accepted publickey' in p.read_text()
                                 for p in guest.folder.glob('guest-*.log')))
            with (w.h.root/'guest-host-key').open('w') as known:
                known.write(f'[{guest.ip}]:{guest.port} {guest.current_key.with_suffix(".pub").read_text()}')
            subprocess.run(['ssh', '-F', '/dev/null', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                            '-o', f'UserKnownHostsFile={known.name}', '-o', 'IdentitiesOnly=yes',
                            '-p', str(guest.port), '-i', str(w.customer_key), f'{guest.user}@{guest.ip}', 'true'],
                           check=True, capture_output=True, timeout=10)
            w.cancel(tenant, machine, 'installed')
            w.wait_status(second, 'failed', 45)
            self.assertEqual(len(w.robot.sent('POST', '/server/102/cancellation')), 1)
            private_seed_absent(w)
            w.clean()

    def test_robot_attempts_and_deadlines(self):
        with robot_workflow(negative_seconds=3, rescue_seconds=6, max_servers=1) as w:
            tenant = funded(w, 'robot-failures', 5000)
            w.robot.rescue_faults.extend(['wrong-fingerprint', 'password'])
            (w.control / 'hold-robot-cancelling').touch()
            operation = w.order(tenant, 'two-failures')
            eventually(lambda: snapshot(w, operation)['operation']['installation_step'] == 'cancelling', 40)
            guest = w.robot.guests[101]
            self.assertEqual((guest.folder/'events').read_text().splitlines(), ['rescue-login', 'installation'])
            self.assertFalse(any('Accepted publickey' in log.read_text() for log in guest.folder.glob('rescue-1.log')))
            w.robot.fault('POST', '/server/101/cancellation', 'lost')
            w.robot.cancel_delay = 120
            self.assertTrue(any(a['details'].get('phase') == 'sshd'
                                for a in alarms(w, 'provider_installation_attempt_failed')))
            boots = guest.boots
            w.restart_at('hold-robot-cancelling', operation)
            eventually(lambda: len(w.robot.sent('POST', '/server/101/cancellation')) == 1)
            with w.robot.lock:
                w.robot.servers[101]['view']['cancelled'] = False
            last_read = snapshot(w, operation)['operation']['resolution_attempted_at']
            eventually(lambda: snapshot(w, operation)['operation']['resolution_attempted_at'] != last_read)
            name = 'provider_installation_cancellation_unresolved'
            told = len(alarms(w, name))
            w.restart_at()
            eventually(lambda: len(alarms(w, name)) > told)
            self.assertEqual(w.status(operation), 'needs_reconciliation')
            self.assertIsNotNone(snapshot(w, operation)['operation']['installation_cancel_sent_at'])
            self.assertEqual(guest.boots, boots)
            with w.robot.lock:
                w.robot.remove_server(101)
            w.robot.cancel_delay = 0
            w.wait_status(operation, 'failed', 30)
            row = snapshot(w, operation)
            self.assertEqual((row['operation']['resolution'], row['commitment']['reserved_sats'],
                              row['machines'], row['ledger']), ('absent', 0, [], []))
            self.assertIsNone(row['operation']['installation_request'])
            self.assertEqual(len(w.robot.sent('POST', '/server/101/cancellation')), 1)
            w.h.sql("UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(descriptor,'{max_month_cents}','3170')")
            code, refusal = w.ask(tenant, 'monthly-cap-after-absence', 9)
            self.assertEqual((code, refusal['error']['details'].get('sold_out')), (400, True))
            w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(descriptor,'{{max_month_cents}}','{w.account['max_month_cents']}')")

            for offer, phase in enumerate(('unfound', 'in-progress', 'installing'), 2):
                w.robot.hide_orders = phase == 'unfound'
                w.robot.delivery = 0 if phase == 'installing' else 90
                if phase == 'installing':
                    (w.control/'hold-robot-installing').touch()
                if phase == 'unfound':
                    w.robot.fault('POST', robot.ORDERS, 'lost')
                op = w.order(tenant, phase, offer)
                eventually(lambda: len(w.robot.sent('POST', robot.ORDERS)) == offer)
                if phase == 'in-progress':
                    eventually(lambda: (snapshot(w, op)['operation']['error'] or {}).get('details', {})
                               .get('reconciliation', {}).get('in_progress'))
                elif phase == 'installing':
                    eventually(lambda: snapshot(w, op)['operation']['installation_step'] == 'installing')
                # Set the stored instant due so the database clock and release transaction arbitrate.
                w.h.sql(f"""UPDATE provisiond.operations SET request_summary=jsonb_set(request_summary,'{{ready_by}}',
                    to_jsonb(provisiond.wire_time(clock_timestamp()-interval '1 second'))) WHERE id='{op}'""")
                eventually(lambda: snapshot(w, op)['commitment']['state'] == 'closed')
                released = snapshot(w, op)
                self.assertEqual(released['operation']['status'], 'needs_reconciliation')
                self.assertIsNone(released['operation']['installation_request'])
                self.assertEqual(released['machines'], [])
                view = w.operation_reads(tenant, op, kind='provider')
                self.assertEqual(view['error']['details']['reason'], 'not_ready_in_time')
                code, reply = w.ask(tenant, 'retains-cap-'+phase, 9)
                self.assertEqual((code, reply['error']['details'].get('sold_out')), (400, True))
                if phase == 'installing':
                    (w.control/'hold-robot-installing').unlink()
                with w.robot.lock:
                    w.robot.hide_orders = False
                    w.robot.refuse_now = phase == 'in-progress'
                    for order in w.robot.orders.values():
                        order['due'] = 0
                path = f'/server/{100+offer}/cancellation'
                if phase == 'in-progress':
                    # Two HTTP requests, with the first refused before it changed the server.
                    eventually(lambda: len(w.robot.sent('POST', path)) == 1)
                    with w.robot.lock:
                        self.assertFalse(w.robot.servers[100+offer]['view']['cancelled'])
                        w.robot.refuse_now = False
                w.wait_status(op, 'failed', 30)
                self.assertEqual(w.operation_reads(tenant, op, kind='provider')['error']['details']['reason'], 'not_ready_in_time')
                self.assertEqual(len(w.robot.sent('POST', path)), 2 if phase == 'in-progress' else 1)
                self.assertFalse(any(a['episode_id'] == op for a in
                                     alarms(w, 'provider_installation_cancellation_scheduled')))
                self.assertFalse(w.robot.guests[100+offer].boots)
            w.robot.rescue_faults.extend(['seed', 'no-fingerprints'])
            w.robot.future_days = 1
            # A delivered server that no search has matched yet is not reported as somebody else's.
            w.robot.hide_orders = True
            late = w.order(tenant, 'seed-or-pins', 5)
            eventually(lambda: 105 in w.robot.servers)
            passes = len(w.events('engine', 'account_pass_complete'))
            eventually(lambda: len(w.events('engine', 'account_pass_complete')) >= passes + 2, 30)
            self.assertIsNone(snapshot(w, late)['operation']['installation_step'])
            self.assertFalse([a for a in alarms(w, 'unrecorded_provider_resource')
                              if a['details'].get('external_id') == '105'])
            w.robot.hide_orders = False
            eventually(lambda: any(a['episode_id'] == late for a in
                                    alarms(w, 'provider_installation_cancellation_scheduled')), 45)
            self.assertEqual(w.status(late), 'needs_reconciliation')
            self.assertEqual(len(w.robot.sent('POST', '/server/105/cancellation')), 1)
            guest = w.robot.guests[105]
            self.assertFalse(any('Connection from' in log.read_text() for log in guest.folder.glob('rescue-2.log')))
            with w.robot.lock:
                w.robot.remove_server(105)
            w.wait_status(late, 'failed')

            w.robot.future_days = 0
            w.robot.rescue_faults.append('clock')
            w.robot.start_faults.append('old-key')
            clock = w.order(tenant, 'clock-or-start', 6)
            eventually(lambda: w.status(clock) in ('failed', 'succeeded'), 35)
            self.assertEqual(w.status(clock), 'failed')
            self.assertEqual((w.robot.guests[106].folder/'events').read_text().splitlines(),
                             ['rescue-login', 'rescue-login', 'installation', 'utc-clock'])
            guest = w.robot.guests[106]
            self.assertEqual(guest.current_key, guest.rescue_key)
            self.assertTrue(any('Connection from' in log.read_text() for log in guest.folder.glob('guest-*.log')))
            self.assertEqual(len(w.robot.sent('POST', '/server/106/cancellation')), 1)

            # A refused reset leaves the account's allowance to the other servers.
            w.robot.manual_resets.add(108)
            refused = w.order(tenant, 'refused-reset', 8)
            w.wait_status(refused, 'failed', 35)
            self.assertEqual(len(w.robot.sent('POST', '/reset/108')), 6)
            self.assertFalse(w.robot.guests[108].boots)

            hold = w.control / 'hold-step-8'
            hold.touch()
            before = (len(w.robot.sent('POST', '/key')), len(w.robot.sent('POST', robot.ORDERS)))
            deadline = (datetime.now(timezone.utc)+timedelta(seconds=17)).strftime('%Y-%m-%dT%H:%M:%SZ')
            code, body = w.ask(tenant, 'minimum-before-licence', 7, ready_by=deadline)
            self.assertEqual(code, 202)
            queued = body['id']
            eventually(lambda: any(e['operation'] == queued and e['step'] == 8
                                    for e in w.events('engine', 'dispatch_step_held')))
            eventually(lambda: w.h.sql(f"""SELECT '{deadline}'::timestamptz-clock_timestamp()<interval '8 seconds'""") == 't')
            hold.unlink()
            w.wait_status(queued, 'failed')
            self.assertIsNone(snapshot(w, queued)['operation']['about_to_order_at'])
            self.assertEqual(w.operation_reads(tenant, queued, kind='provider')['error']['details']['reason'], 'not_ready_in_time')
            row = snapshot(w, queued)
            self.assertEqual((row['commitment']['state'], row['commitment']['reserved_sats'], row['ledger']),
                             ('closed', 0, []))
            self.assertEqual((len(w.robot.sent('POST', '/key')), len(w.robot.sent('POST', robot.ORDERS))), before)

            # The licence was acknowledged while the minimum fit. Crossing the
            # actual accepted deadline before step 9 must leave no key or order.
            hold = w.control / 'hold-step-9'
            hold.touch()
            deadline = (datetime.now(timezone.utc)+timedelta(seconds=18)).strftime('%Y-%m-%dT%H:%M:%SZ')
            code, body = w.ask(tenant, 'ready-expired-after-licence', 7, ready_by=deadline)
            self.assertEqual(code, 202)
            paused = body['id']
            eventually(lambda: any(e['operation'] == paused and e['step'] == 9
                                    for e in w.events('engine', 'dispatch_step_held')))
            before = (len(w.robot.sent('POST', '/key')), len(w.robot.sent('POST', robot.ORDERS)))
            eventually(lambda: snapshot(w, paused)['commitment']['state'] == 'closed', 25)
            hold.unlink()
            w.wait_status(paused, 'failed')
            self.assertEqual(w.operation_reads(tenant, paused, kind='provider')['error']['details']['reason'], 'not_ready_in_time')
            self.assertEqual((len(w.robot.sent('POST', '/key')), len(w.robot.sent('POST', robot.ORDERS))), before)
            private_seed_absent(w)
            w.clean()


if __name__ == '__main__':
    unittest.main()
