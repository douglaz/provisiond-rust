"""D-151 to D-154, PRV-9/13b/26/41, OPS-21/33, OVR-21: whole lives of Hetzner Cloud machines, on real PostgreSQL.

The provider is the stand-in of tools/regtest/hetzner.py, in this process, so that a test can look into the
project and spoil a request at an exact point."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import json
from math import ceil
from pathlib import Path
import sys
from threading import Thread
import unittest

sys.path.insert(0, str(Path(__file__).parents[2]/'tools/regtest'))
import hetzner
from harness import eventually
from journey import LnvpsWorkflow
from test_cleanup_journey import alarms
from test_lnvps_journey import cleanup_reports, iteration_only, journey_database
from w4_regressions import funded
from w5 import snapshot
from w6 import deletion, operation_state, operator
from workflow import PARAMETERS, Workflow

TOKEN = 'standintoken' * 5
MARKER = 'first-boot-host-key-marker'
# A first-boot script with everything that a careless copy changes: line ends, quotes, escapes, two forms of one letter.
SCRIPT = f'''#!/bin/sh\r\nprintf '%s\\n' "it's {MARKER}" `id` $HOME \\\\ \\u0041\t\n{{"é": "e\u0301 鍵 🔑 \u2028"}}  \n\n'''


class HetznerWorkflow(LnvpsWorkflow):
    """`LnvpsWorkflow` replaces the simulator's accounts by one named `lab`, whatever its kind."""
    def __init__(self, h, **changes):
        self.cloud = hetzner.Cloud(TOKEN, boot_seconds=0.5)
        h.release_port(h.ports[5])
        self.server = hetzner.Server(h.ports[5], self.cloud)
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.account = hetzner.account(f'http://127.0.0.1:{h.ports[5]}', 'hetzner-lab', **dict(
            dict(meter_seconds=1, visibility_seconds=1, resolution_seconds=1, negative_seconds=3, margin_seconds=1), **changes))
        self.credentials = h.root/'credentials'
        self.credentials.mkdir(mode=0o700)
        (self.credentials/'hetzner-lab').write_text(TOKEN)
        # The listing and the runway's date are worked out again each second, so a test can change what they come from.
        Workflow.__init__(self, h, default_build=True, operator=True,
                          parameters=dict(PARAMETERS, listing_refresh_seconds=1, rederivation_seconds=1))

    def launch_api(self):
        if self.children[-1:] == [self.rail]:
            rate = dict(self.rate, currency='EUR')
            self.h.sql(f"INSERT INTO provisiond.rates VALUES('EUR','{json.dumps(rate)}',true)")
            return super().launch_api()
        return Workflow.launch_api(self)

    def body(self, tenant, **changes):
        return dict(dict(self.create_body(tenant), offer='small', region='fsn1', max_commitment_sats=100_000), **changes)

    def order(self, tenant, key, status=202, **changes):
        reply = self.request('POST', '/v1/machines', self.body(tenant, **changes), tenant, 'order-'+key, status=status)
        return reply['id'] if status == 202 else reply['error']

    def buy(self, key, **changes):
        tenant = funded(self, key, 5000)
        op = self.order(tenant, key, **changes)
        self.wait_status(op, 'succeeded')
        return tenant, op, self.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")

    def view(self, tenant, machine):
        return self.request('GET', f'/v1/machines/{machine}', tenant=tenant)

    def ended(self, tenant, machine, reason):
        eventually(lambda: self.view(tenant, machine)['state'] == 'deleted', 40)
        view = self.view(tenant, machine)
        assert view['end_reason'] == reason and view['committed_sats'] == 0, view
        return view

    def empty(self):
        """The project holds nothing that costs money, and nothing was reported as left over."""
        eventually(lambda: not self.cloud.keys)
        assert not self.cloud.servers and not self.cloud.addresses

    def sent(self, method, path):
        return [r for r in self.cloud.requests if r['method'] == method and r['path'].startswith(path)]

    def fault(self, method, path, kind, **more):
        self.cloud.control(dict(faults=[dict(method=method, path=path, kind=kind, **more)]))

    def kill_during(self, method, path, act):
        """Kill the engine after the provider has done the request, and before it can answer."""
        self.fault(method, path, 'hold')
        done = len(self.sent(method, path))
        result = act()
        eventually(lambda: len(self.sent(method, path)) > done)
        self.engine.kill()
        self.engine.wait(timeout=5)
        self.engine = None
        self.cloud.control(dict(release=True))
        self.start_engine()
        return result


@contextmanager
def hetzner_workflow(**changes):
    with journey_database() as h:
        w = HetznerWorkflow(h, **changes)
        try:
            # The rate has held for a day, so a test may move a meter's mark back.
            h.sql("UPDATE provisiond.fixture_rate_history SET accepted_at=accepted_at-interval '1 day'")
            w.start_engine()
            eventually(lambda: h.sql('SELECT count(*) FROM provisiond.offer_listings') == '1')
            yield w
        finally:
            try:
                w.close()
            finally:
                w.server.shutdown()
                w.server.server_close()
                assert h.cleanup()


def found(w, marker):
    """Every table and every file outside the database's own that holds the marker."""
    tables = w.h.sql("SELECT format('%I.%I',schemaname,tablename) FROM pg_tables WHERE schemaname='provisiond'").splitlines()
    held = [t for t in tables if w.h.sql(f"SELECT count(*) FROM {t} t WHERE t::text LIKE '%{marker}%'") != '0']
    data = {Path(node['data']) for node in w.h.nodes.values()}
    files = [p for p in w.h.root.rglob('*') if p.is_file() and not data & set(p.parents) and w.h.target not in p.parents]
    return held + [str(p) for p in files if marker.encode() in p.read_bytes()]


def answers(w, tenant, op):
    """Every customer and operator answer that is about this create, as one text."""
    replies = [w.request('GET', path, tenant=tenant) for path in
               ('/v1/machines', '/v1/operations', f'/v1/operations/{op}', '/v1/balance', '/v1/providers/lab/offers')]
    machine = w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")
    if machine:
        replies.append(w.view(tenant, machine))
    replies += [operator(w, path, method='GET', status=200) for path in
                ('/v1/providers', '/v1/operations', f'/v1/operations/{op}', '/v1/episodes')]
    return json.dumps(replies, ensure_ascii=False)


@iteration_only
class HetznerJourneyTests(unittest.TestCase):
    def test_a_whole_life_and_a_foreign_server(self):
        with hetzner_workflow() as w:
            foreign = w.cloud.create_server(dict(name='foreign', server_type='cax11', image='debian-13'))[1]['server']['id']
            w.fault('POST', '/v1/servers', 'status', status=422, code='invalid_input')
            tenant = funded(w, 'life', 5000)
            refused = w.order(tenant, 'refused', user_data=SCRIPT)
            w.wait_status(refused, 'failed')
            state = snapshot(w, refused)
            self.assertEqual((state['commitment']['state'], state['ledger']), ('closed', []))
            self.assertEqual(found(w, MARKER), [], 'a failed create left the first-boot script behind')
            self.assertNotIn(MARKER, answers(w, tenant, refused))
            large = w.order(tenant, 'large', 400, user_data=SCRIPT+'x'*32_768)
            self.assertEqual(large['details'], dict(field='/user_data', max_bytes=32_768))

            (offer,) = [o for o in w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers'] if o['id'] == 'small']
            self.assertEqual(offer['traffic_bound'], dict(limit_bytes=10*hetzner.TB))
            self.assertIn('deleted', offer['traffic_disclosure'])
            w.fault('POST', '/v1/servers', 'hold')
            op = w.order(tenant, 'life', user_data=SCRIPT)
            eventually(lambda: len(w.sent('POST', '/v1/servers')) == 2)
            # Until the create settles, the stored request alone has the script, and no answer shows it.
            self.assertEqual(found(w, MARKER), ['provisiond.operations'])
            self.assertNotIn(MARKER, answers(w, tenant, op))
            w.cloud.control(dict(release=True))
            w.wait_status(op, 'succeeded')
            machine = w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")
            (server,) = [s for s in w.cloud.inspect()['servers'] if s['id'] != foreign]
            self.assertEqual((server['user_data'].encode(), server['labels']), (SCRIPT.encode(), dict(provisiond_operation=op)))
            self.assertEqual(found(w, MARKER), [], 'a create left the first-boot script behind')
            self.assertNotIn(MARKER, answers(w, tenant, op))
            self.assertEqual(w.order(tenant, 'life', user_data=SCRIPT), op, 'the fingerprint still knows the request')
            self.assertNotIn(MARKER, json.dumps(w.order(tenant, 'life', 409, user_data=SCRIPT+'\n')))

            eventually(lambda: w.view(tenant, machine)['state'] == 'running')
            w.cloud.control(dict(traffic={str(server['id']): 10*hetzner.TB-1}))
            eventually(lambda: (w.view(tenant, machine)['traffic']['used_bytes'] or 0) > 0)
            view = w.view(tenant, machine)
            self.assertEqual(view['public_ips'], [server['public_net']['ipv4']['ip'],
                                                  server['public_net']['ipv6']['ip'].removesuffix('/64')+'1'])
            self.assertEqual((view['traffic']['limit_bytes'], view['traffic']['used_bytes'], view['end_reason']),
                             (10*hetzner.TB, 10*hetzner.TB-1, None))
            w.request('POST', f'/v1/machines/{machine}/actions/extend-runway',
                      dict(additional_seconds=3600, max_commitment_sats=100_000), tenant, 'longer-runway')
            w.h.sql(f"""UPDATE provisiond.meter_totals SET billing_period=to_char(now() AT TIME ZONE 'UTC','YYYY-MM'),
                high_water_mark=clock_timestamp()-interval '600 seconds' WHERE subject_id='{machine}'""")
            eventually(lambda: [e for e in operation_state(w, op)['ledger'] if e['kind'] == 'usage_debit'])
            # A locked server is asked for again, and a second request for the same deletion is the same one.
            w.cloud.control(dict(locked={str(server['id']): 2}))
            gone = deletion(w, tenant, machine, 'delete-once')
            w.wait_status(gone, 'succeeded')
            self.assertEqual(deletion(w, tenant, machine, 'delete-once'), gone)
            w.ended(tenant, machine, 'customer')
            eventually(lambda: not w.cloud.keys)
            self.assertEqual(set(w.cloud.servers), {foreign}, 'the foreign server was touched')
            eventually(lambda: cleanup_reports(w.h, 'machine') == {str(foreign)})
            self.assertFalse([p for p in w.sent('DELETE', '/v1/servers') if p['path'].endswith(str(foreign))])

    def test_a_lost_reply_and_a_killed_engine_never_buy_twice(self):
        with hetzner_workflow() as w:
            w.fault('POST', '/v1/servers', 'lose')
            tenant, _, first = w.buy('lost')
            self.assertEqual(len(w.sent('POST', '/v1/servers')), 1)
            eventually(lambda: not w.cloud.keys)

            # Before the order: the key was registered, and no server was asked for.
            op = w.kill_during('POST', '/v1/ssh_keys', lambda: w.order(tenant, 'before'))
            w.wait_status(op, 'failed', 40)
            self.assertEqual((snapshot(w, op)['commitment']['state'], len(w.cloud.servers)), ('closed', 1))
            # No reply named that key's registration, so an operator removes it (docs/hetzner.md).
            eventually(lambda: w.cloud.keys and cleanup_reports(w.h) == {str(key) for key in w.cloud.keys})
            w.cloud.keys.clear()

            op = w.kill_during('POST', '/v1/servers', lambda: w.order(tenant, 'after'))
            w.wait_status(op, 'succeeded', 40)
            second = w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")
            self.assertEqual((len(w.cloud.servers), len(w.sent('POST', '/v1/servers'))), (2, 2))

            w.wait_status(w.kill_during('DELETE', '/v1/servers', lambda: deletion(w, tenant, first, 'delete-killed')), 'succeeded', 40)
            w.ended(tenant, first, 'customer')
            # An address that the provider kept costs money: it is deleted with its server.
            w.cloud.control(dict(keep_addresses=True))
            w.wait_status(deletion(w, tenant, second, 'delete-kept'), 'succeeded')
            w.ended(tenant, second, 'customer')
            w.empty()

    def test_the_caps_hold_for_the_last_place(self):
        for caps in (dict(max_servers=1), dict(max_month_cents=one_machine_cents())):
            with self.subTest(**caps), hetzner_workflow(**caps) as w:
                tenants = [funded(w, name, 5000) for name in ('one', 'two')]
                keys = [w.create_body(t)['ssh_public_keys'][0][:-1]+c for t, c in zip(tenants, 'AE')]

                def ask(n, key):
                    body = w.body(tenants[n])
                    return n, hetzner_request(w, dict(body, ssh_public_keys=[keys[n]]), tenants[n], key)
                with ThreadPoolExecutor(2) as pool:
                    replies = list(pool.map(ask, range(2), ('race-one', 'race-two')))
                (winner, (_, taken)), = [r for r in replies if r[1][0] == 202]
                (loser, (status, refused)), = [r for r in replies if r[1][0] != 202]
                self.assertEqual((status, refused['error']['message'], refused['error']['details']['sold_out']), (400, 'sold out', True))
                self.assertEqual(w.h.sql('SELECT count(*) FROM provisiond.commitments'), '1')
                w.wait_status(taken['id'], 'succeeded')
                self.assertEqual(len(w.cloud.servers), 1)
                machine = w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{taken['id']}'")
                w.stop_engine()
                w.start_engine()
                self.assertEqual(ask(loser, 'still-full')[1][0], 400, 'the cap did not survive a restart')
                # Lowering a cap stops new creates at once, and touches no machine.
                w.wait_status(deletion(w, tenants[winner], machine, 'make-room'), 'succeeded')
                w.empty()
                name = min(caps)
                w.stop_engine()

                def cap(value):
                    w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{\"{name}\":{value}}}'")
                cap(0)
                self.assertEqual(ask(loser, 'stopped')[1][0], 400)
                cap(caps[name])
                # The begun hour of the deleted machine still counts for the month, and not for the places.
                status, again = ask(loser, 'again')[1]
                self.assertEqual(status, 202 if name == 'max_servers' else 400)
                if status == 202:
                    # The one that waits in the queue meets the lowered cap before anything is sent for it.
                    cap(0)
                    w.start_engine()
                    w.wait_status(again['id'], 'failed')
                    state = snapshot(w, again['id'])
                    self.assertEqual((state['commitment']['state'], state['operation']['error']['message']), ('closed', 'sold out'))
                    self.assertEqual(len(w.sent('POST', '/v1/ssh_keys')), 1)

    def test_out_of_stock_and_a_refused_token(self):
        with hetzner_workflow() as w:
            tenant, _, machine = w.buy('stock')
            eventually(lambda: not w.cloud.keys)
            # The listing says yes, and the order says no.
            w.fault('POST', '/v1/servers', 'status', status=412, code='resource_unavailable')
            op = w.order(tenant, 'late')
            w.wait_status(op, 'failed')
            error = w.request('GET', '/v1/operations/'+op, tenant=tenant)['error']
            self.assertEqual((error['message'], error['details']['sold_out'], error['retryable']), ('sold out', True, True))
            self.assertEqual(snapshot(w, op)['commitment']['state'], 'closed')
            w.cloud.control(dict(stock=dict(cpx22=False)))
            offers = lambda: [o['id'] for o in w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers']]
            eventually(lambda: offers() == ['small-arm'])
            self.assertIs(w.order(tenant, 'none', status=400)['details']['sold_out'], True)

            w.cloud.control(dict(refuse_token=True))
            eventually(lambda: alarms(w, 'provider_credential_refused'))
            calls = len(w.cloud.requests)
            self.assertEqual(w.order(tenant, 'refused', status=409, offer='small-arm', region='hel1')['message'], 'provider account unavailable')
            passes = len(w.events('engine', 'reconciliation_pass_complete'))
            eventually(lambda: len(w.events('engine', 'reconciliation_pass_complete')) >= passes)
            self.assertEqual(len(w.cloud.requests), calls, 'a request was sent after the refusal')
            self.assertEqual(w.view(tenant, machine)['end_reason'], None)
            self.assertEqual(found(w, TOKEN), [str(w.credentials/'hetzner-lab')])

    def test_the_traffic_bound_and_the_runway_end_a_machine(self):
        with hetzner_workflow(traffic_unread_seconds=3) as w:
            tenant, _, machine = w.buy('traffic')
            (server,) = w.cloud.servers
            eventually(lambda: w.view(tenant, machine)['traffic']['observed_at'])
            w.cloud.control(dict(traffic={str(server): None}))
            eventually(lambda: alarms(w, 'traffic_counter_unread'), 30)
            self.assertEqual(w.view(tenant, machine)['end_reason'], None)
            w.cloud.control(dict(traffic={str(server): 10*hetzner.TB}))
            view = w.ended(tenant, machine, 'traffic_limit')
            self.assertEqual(view['traffic']['used_bytes'], 10*hetzner.TB)
            w.empty()

            tenant, _, machine = w.buy('runway')
            w.h.sql(f"""UPDATE provisiond.meter_totals SET billing_period=to_char(now() AT TIME ZONE 'UTC','YYYY-MM'),
                high_water_mark=clock_timestamp()-interval '3600 seconds' WHERE subject_id='{machine}'""")
            w.ended(tenant, machine, 'runway_over')
            w.empty()


def one_machine_cents():
    """What the provider can bill to the end of this UTC month for one machine ordered now: 1.08 cents for each begun
    hour, and at most 6.23 euros and 744 hours of the address."""
    now = datetime.now(timezone.utc)
    ends = (now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)+timedelta(days=32)).replace(day=1)
    return min(683, ceil((ends.timestamp()//3600-now.timestamp()//3600)*Fraction(108, 100)))


def hetzner_request(w, body, tenant, key):
    from workflow import http
    return http(w.h.ports[4], 'POST', '/v1/machines', body, tenant['spending_token'], 'order-'+key)[:2]


if __name__ == '__main__':
    unittest.main()
