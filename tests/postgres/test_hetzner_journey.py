"""D-151 to D-154, PRV-9/13b/26/41, OPS-21/33, OVR-21: whole lives of Hetzner Cloud machines, on real PostgreSQL.

The provider is the stand-in of tools/regtest/hetzner.py, in this process, so that a test can look into the
project and spoil a request at an exact point. The components are the build with the test hooks: an ordinary
one asks the real provider and the real exchanges, whatever its settings say."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
from threading import Thread
import time
import unittest

sys.path.insert(0, str(Path(__file__).parents[2]/'tools/regtest'))
import hetzner
from harness import eventually
from journey import LnvpsWorkflow
from test_cleanup_journey import alarms
from test_lnvps_journey import cleanup_reports, iteration_only, journey_database
from test_metering_journey import rewind, set_cadence
from w4_regressions import funded
from w5 import snapshot
from w6 import deletion, operation_state, operator
from w6_extension import at, mark, usage
from exchange import VENUES
from w6_rates import configure, venue_stand_in
from w7 import reissue
from workflow import PARAMETERS, Workflow

TOKEN = 'standintoken' * 5
# What a machine of this offer can cost in a whole month: 19.49 dollars and 744 hours of the address, in cents.
WHOLE_MONTH = 2024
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
        Workflow.__init__(self, h, operator=True,
                          parameters=dict(PARAMETERS, listing_refresh_seconds=1, rederivation_seconds=1))

    def launch_api(self):
        if self.children[-1:] == [self.rail]:
            result = super().launch_api()
            self.h.sql(f"INSERT INTO provisiond.rates VALUES('USD','{json.dumps(self.rate)}',true)")
            return result
        return Workflow.launch_api(self)

    def body(self, tenant, **changes):
        return dict(dict(self.create_body(tenant), offer='small', region='hel1', max_commitment_sats=100_000), **changes)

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

    def sold_out(self, tenant, key):
        """The next account pass found something, or found it gone: whether that stops an order."""
        passes = len(self.events('engine', 'account_pass_complete'))
        eventually(lambda: len(self.events('engine', 'account_pass_complete')) >= passes+2)
        status, reply = hetzner_request(self, self.body(tenant), tenant, key)
        assert status == 202 or reply['error']['details']['sold_out'], reply
        return None if status == 400 else reply['id']

    def empty(self):
        """The project holds nothing that costs money, and nothing was reported as left over."""
        eventually(lambda: not self.cloud.keys)
        assert not self.cloud.servers and not self.cloud.addresses

    def sent(self, method, path):
        return [r for r in self.cloud.requests if r['method'] == method and r['path'].startswith(path)]

    def fault(self, method, path, kind, **more):
        self.cloud.control(dict(faults=[dict(method=method, path=path, kind=kind, **more)]))

    def grace(self, machine):
        """The open runway grace of a machine."""
        return json.loads(self.h.sql(f"SELECT to_jsonb(g) FROM provisiond.runway_graces g WHERE machine_id='{machine}' AND closed_at IS NULL"))

    def powered(self):
        """The changes that the provider was asked for."""
        return [r['path'].rsplit('/', 1)[1] for r in self.sent('POST', '/v1/servers/')]

    def reprice(self, times):
        self.h.sql(f"UPDATE provisiond.rates SET value=jsonb_set(value,'{{rate_num}}','{times*self.rate['rate_num']}') WHERE currency='USD'")

    def run_out(self, tenant, op, machine, wait=True, again=False):
        """The paid runway of a machine that is two hours old ends now. A second time a much higher price ends it,
        because its meter's mark must not go back over time that is already settled."""
        if again:
            self.reprice(300)
        else:
            self.h.sql(f"UPDATE provisiond.machines SET created_at=now()-interval '2 hours' WHERE id='{machine}'")
            rewind(self, op, 36_000)
        eventually(lambda: self.view(tenant, machine)['grace'], 40)
        if again:
            self.reprice(1)
        if wait:
            eventually(lambda: self.view(tenant, machine)['state'] == 'stopped' and self.grace(machine)['settled_at'], 40)
        return self.view(tenant, machine)

    def age(self, machine, seconds):
        """The open grace ends `seconds` earlier, and the engine last looked after it a minute ago."""
        moved = ','.join(f"{c}={c}-interval '{seconds} seconds'" for c in ('paid_until', 'ends_at', 'delete_at'))
        self.h.sql(f"UPDATE provisiond.runway_graces SET {moved},watched_at=now()-interval '61 seconds' WHERE machine_id='{machine}' AND closed_at IS NULL")

    def extend(self, tenant, machine, key, status=200, cap=100_000):
        return self.request('POST', f'/v1/machines/{machine}/actions/extend-runway',
                            dict(additional_seconds=7200, max_commitment_sats=cap), tenant, 'extend-'+key, status=status)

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


def check_provider(w, **changes):
    """D-205: what an operator runs before the account is in any database."""
    return subprocess.run([w.h.target/'debug'/'engine', '--check-provider', 'lab'], input=json.dumps(dict(w.account, **changes)),
                          env=dict(w.h.env, CREDENTIALS_DIRECTORY=str(w.credentials)), capture_output=True, text=True, timeout=60)


@contextmanager
def hetzner_workflow(**changes):
    with journey_database('hooks') as h:
        w = HetznerWorkflow(h, **changes)
        try:
            # The rate has held for a day, so a test may move a meter's mark back.
            h.sql("UPDATE provisiond.fixture_rate_history SET accepted_at=accepted_at-interval '1 day'")
            now = datetime.now(timezone.utc)
            soon = now+timedelta(hours=2)
            if soon.day == 1 and soon.hour < 9:
                # In the first six hours of a month no counter cancels anything, and a case that starts just before
                # them can reach them. So the month of these cases began seven hours ago, at one instant.
                h.sql(f"""CREATE OR REPLACE FUNCTION provisiond.traffic_month() RETURNS timestamptz LANGUAGE sql STABLE
                    AS $$ SELECT timestamptz '{(now-timedelta(hours=7)).isoformat()}' $$""")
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
            stranger = lambda: w.cloud.create_server(dict(name='foreign', server_type='cpx02', image='ubuntu-26.04'))[1]['server']['id']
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
            self.assertEqual((offer['image'], offer['architecture']), ('ubuntu-26.04', 'x86_64'))
            self.assertEqual(offer['size'], dict(cpus=2, cpus_shared=True, memory_gb=4, disk_gb=80))
            w.fault('POST', '/v1/servers', 'hold')
            # Nothing is bought beside a server that no record owns, and its removal lifts that.
            foreign = stranger()
            self.assertIsNone(w.sold_out(tenant, 'beside'))
            self.assertEqual(cleanup_reports(w.h, 'machine'), {str(foreign)})
            w.cloud.servers.clear()
            w.cloud.addresses.clear()
            eventually(lambda: not cleanup_reports(w.h, 'machine'))
            op = w.order(tenant, 'life', user_data=SCRIPT)
            eventually(lambda: len(w.sent('POST', '/v1/servers')) == 2)
            # Until the create settles, the stored request alone has the script, and no answer shows it.
            self.assertEqual(found(w, MARKER), ['provisiond.operations'])
            self.assertNotIn(MARKER, answers(w, tenant, op))
            w.cloud.control(dict(release=True))
            w.wait_status(op, 'succeeded')
            machine = w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")
            (server,) = w.cloud.inspect()['servers']
            foreign = stranger()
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
            rewind(w, op, 600)
            eventually(lambda: usage(operation_state(w, op)))
            # The label of another order is not this machine's, so nothing is deleted.
            w.cloud.servers[server['id']]['labels'] = dict(provisiond_operation=refused)
            w.wait_status(deletion(w, tenant, machine, 'delete-relabelled'), 'failed')
            self.assertEqual(w.sent('DELETE', '/v1/servers'), [])
            w.cloud.servers[server['id']]['labels'] = dict(provisiond_operation=op)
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
            tenant, lost, first = w.buy('lost')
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

            (kept,) = [dict(s) for s in w.cloud.servers.values() if s['labels'].get('provisiond_operation') == lost]
            w.wait_status(w.kill_during('DELETE', '/v1/servers', lambda: deletion(w, tenant, first, 'delete-killed')), 'succeeded', 40)
            w.ended(tenant, first, 'customer')
            # A server that was recorded gone and is there again has no owner any more, and stops sales.
            stopped = operation_state(w, lost)['machine']['meter_stopped_at']
            time.sleep(1)
            w.cloud.servers[kept['id']] = kept
            self.assertIsNone(w.sold_out(tenant, 'beside-a-ghost'))
            self.assertEqual(cleanup_reports(w.h, 'machine'), {str(kept['id'])})
            self.assertEqual(operation_state(w, lost)['machine']['meter_stopped_at'], stopped)
            del w.cloud.servers[kept['id']]
            # An address that outlives its server costs money. It may be the operator's, so it is reported and kept.
            w.cloud.control(dict(keep_addresses=True))
            asked = datetime.now(timezone.utc)
            w.wait_status(deletion(w, tenant, second, 'delete-kept'), 'succeeded', 40)
            # The customer pays until the server is gone, so the deletion does not wait for its address (10 seconds).
            self.assertLess((datetime.now(timezone.utc)-asked).total_seconds(), 7)
            w.ended(tenant, second, 'customer')
            self.assertIsNone(w.sold_out(tenant, 'beside-an-address'))
            self.assertEqual((len(w.cloud.addresses), w.sent('DELETE', '/v1/primary_ips')), (2, []))
            w.cloud.addresses.clear()
            w.empty()

    def test_an_acknowledged_server_is_the_only_one_that_settles_its_order(self):
        with hetzner_workflow(negative_seconds=8) as w:
            tenant = funded(w, 'named', 5000)
            def unlisted(key):
                """An order that is acknowledged with an identifier, whose server is then in no list and cannot be read."""
                w.fault('GET', '/v1/servers/', 'status', status=503, times=1000)
                known = set(w.cloud.servers)
                op = w.order(tenant, key)
                w.wait_status(op, 'needs_reconciliation')
                (server,) = set(w.cloud.servers)-known
                w.cloud.control(dict(hidden={str(server): True}))
                return op, server
            # The direct read alone finds the server, and the customer gets it.
            op, ours = unlisted('named')
            w.cloud.faults.clear()
            w.wait_status(op, 'succeeded')
            state = operation_state(w, op)
            self.assertEqual((state['machine']['external_id'], state['deficiencies']), (str(ours), []))
            self.assertTrue(w.cloud.servers[ours]['hidden'])
            w.cloud.control(dict(hidden={str(ours): False}))
            eventually(lambda: not w.cloud.keys)

            # Another server with the order's label is reported, and is not the order's.
            op, ours = unlisted('unread')
            other = w.cloud.create_server(dict(name='copy', server_type='cpx02', image='ubuntu-26.04', labels=dict(provisiond_operation=op)))[1]['server']['id']
            eventually(lambda: w.events('engine', 'resolution_found_another_resource'))
            self.assertIsNone(w.sold_out(tenant, 'beside-a-copy'))
            w.cloud.remove(other)
            # An empty list alone does not free the place, however long it lasts. A direct 404 does.
            time.sleep(8)
            before = len(w.events('engine', 'resolution_search'))
            eventually(lambda: len(w.events('engine', 'resolution_search')) >= before+2)
            self.assertEqual(w.status(op), 'needs_reconciliation')
            w.cloud.remove(ours)
            w.cloud.faults.clear()
            w.wait_status(op, 'failed')
            eventually(lambda: not w.cloud.keys)

            # Two servers with the label of one order whose reply was lost: one of them has no owner.
            w.fault('POST', '/v1/servers', 'lose')
            w.fault('GET', '/v1/servers', 'status', status=503, times=1000)
            op = w.order(tenant, 'two')
            w.wait_status(op, 'needs_reconciliation')
            other = w.cloud.create_server(dict(name='second', server_type='cpx02', image='ubuntu-26.04', labels=dict(provisiond_operation=op)))[1]['server']['id']
            w.cloud.faults.clear()
            self.assertIsNone(w.sold_out(tenant, 'beside-two'))
            self.assertEqual(w.status(op), 'needs_reconciliation')
            w.cloud.remove(other)
            w.wait_status(op, 'succeeded')
            eventually(lambda: not w.cloud.keys)
            self.assertIsNotNone(w.sold_out(tenant, 'alone-again'))

    def test_the_caps_hold_for_the_last_place(self):
        for caps in (dict(max_servers=1), dict(max_month_cents=WHOLE_MONTH)):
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
                self.assertEqual((status, refused['error']['message'], refused['error']['details'].get('sold_out')), (400, 'sold out', True))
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
                if name == 'max_month_cents':
                    # In the next month a machine counts whole, however little is left of this one.
                    cap(WHOLE_MONTH-1)
                    self.assertEqual(ask(loser, 'next-month')[1][0], 400)
                    # A deleted machine still counts for what it cost, here since the month began.
                    cap(WHOLE_MONTH)
                    w.h.sql("""SET session_replication_role=replica;
                        UPDATE provisiond.machines SET created_at=date_trunc('month',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'""")
                    self.assertEqual(ask(loser, 'this-month')[1][0], 400)
                else:
                    cap(1)
                    status, again = ask(loser, 'again')[1]
                    self.assertEqual(status, 202, 'a deleted machine kept its place')
                    # The one that waits in the queue meets the lowered cap before anything is sent for it.
                    cap(0)
                    w.start_engine()
                    w.wait_status(again['id'], 'failed')
                    state = snapshot(w, again['id'])
                    self.assertEqual((state['commitment']['state'], state['operation']['error']['message']), ('closed', 'sold out'))
                    # The caps count the accepted price, so nothing is bought after the provider raised it.
                    w.stop_engine()
                    cap(1)
                    status, again = ask(loser, 'dearer')[1]
                    w.cloud.control(dict(prices=dict(cpx22=['0.0312', '19.50'])))
                    w.start_engine()
                    w.wait_status(again['id'], 'failed')
                    self.assertEqual(snapshot(w, again['id'])['operation']['error']['details']['reason'], 'price_moved')
                    self.assertEqual(len(w.sent('POST', '/v1/ssh_keys')), 1)

    def test_out_of_stock_and_a_refused_token(self):
        with hetzner_workflow() as w:
            tenant, _, machine = w.buy('stock')
            eventually(lambda: not w.cloud.keys)
            changes = [r for r in w.cloud.requests if r['method'] != 'GET']
            checked = check_provider(w, max_month_cents=3000)
            small, intel, project = [json.loads(line) for line in checked.stdout.splitlines()]
            self.assertEqual((checked.returncode, project), (0, dict(currency='USD', project_marked=True, servers=1, ssh_keys=1, addresses=2)))
            self.assertEqual([(o['offer'], o['in_stock'], o['an_hour_with_address'], o['caps_hold']) for o in (small, intel)],
                             [('small', True, '0.0322', 1), ('small-cx', False, '0.0114', 4)])
            self.assertEqual([(o['image_exists'], o['architecture']) for o in (small, intel)], [(True, 'x86_64')]*2)
            other = check_provider(w, offers=[dict(w.account['offers'][0], image='debian-1')])
            self.assertIs(json.loads(other.stdout.splitlines()[0])['image_exists'], False)
            self.assertEqual(check_provider(w, project_marker='another').returncode, 1)
            # D-206: an account in another currency than the stated one sells nothing.
            self.assertIn('billed in USD, and its descriptor states EUR', check_provider(w, currency='EUR').stderr)
            w.cloud.control(dict(currency='EUR'))
            w.wait_status(w.order(tenant, 'in-euros'), 'failed')
            self.assertEqual(json.loads(check_provider(w, currency='EUR').stdout.splitlines()[0])['currency'], 'EUR')
            w.cloud.control(dict(currency='USD'))
            self.assertEqual([r for r in w.cloud.requests if r['method'] != 'GET'], changes)
            # The listing says yes, and the order says no.
            w.fault('POST', '/v1/servers', 'status', status=412, code='resource_unavailable')
            op = w.order(tenant, 'late')
            w.wait_status(op, 'failed')
            error = w.request('GET', '/v1/operations/'+op, tenant=tenant)['error']
            self.assertEqual((error['message'], error['details']['sold_out'], error['retryable']), ('sold out', True, True))
            self.assertEqual(snapshot(w, op)['commitment']['state'], 'closed')
            # The other offer has been sold out from the start.
            self.assertIs(w.order(tenant, 'other', status=400, offer='small-cx')['details']['sold_out'], True)
            w.cloud.control(dict(stock=dict(cpx22=False, cx23=True)))
            offers = lambda: [o['id'] for o in w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers']]
            eventually(lambda: offers() == ['small-cx'])
            self.assertIs(w.order(tenant, 'none', status=400)['details']['sold_out'], True)

            # The token of another project: our machine is a 404 there, and is not recorded as gone.
            eventually(lambda: w.view(tenant, machine)['state'] == 'running')
            w.cloud.control(dict(elsewhere=True))
            eventually(lambda: alarms(w, 'provider_project_unproven'))
            passes = len(w.events('engine', 'account_pass_complete'))
            eventually(lambda: len(w.events('engine', 'account_pass_complete')) >= passes+4)
            w.wait_status(deletion(w, tenant, machine, 'elsewhere'), 'failed')
            self.assertEqual((w.view(tenant, machine)['state'], w.sent('DELETE', '/v1/servers')), ('running', []))
            w.cloud.control(dict(elsewhere=False))
            eventually(lambda: w.events('engine', 'account_pass_complete')[-1]['complete'])

            w.cloud.control(dict(refuse_token=True))
            eventually(lambda: alarms(w, 'provider_credential_refused'))
            calls = len(w.cloud.requests)
            self.assertEqual(w.order(tenant, 'refused', status=409, offer='small-cx')['message'], 'provider account unavailable')
            skipped = lambda: len(w.events('engine', 'offer_listing_read_skipped'))
            before = skipped()
            eventually(lambda: skipped() >= before+2)
            self.assertEqual(len(w.cloud.requests), calls, 'a request was sent after the refusal')
            self.assertEqual(w.view(tenant, machine)['end_reason'], None)
            self.assertEqual(found(w, TOKEN), [str(w.credentials/'hetzner-lab')])
            w.stop_engine()
            w.h.sql("INSERT INTO provisiond.provider_accounts(account,assignable,descriptor) SELECT 'twin',false,descriptor FROM provisiond.provider_accounts")
            # The engine reads its accounts after the pass that start_engine() waits for.
            engine = w.start('engine', dict(PROVISIOND_TEST_CONTROL=str(w.control), PROVISIOND_PROVIDER_SIMULATOR='',
                                            CREDENTIALS_DIRECTORY=str(w.credentials)))
            eventually(lambda: engine.poll() is not None)
            self.assertNotEqual(engine.returncode, 0)
            self.assertIn('the same project', engine.error.read_text())
            self.assertEqual(len(w.cloud.requests), calls, 'a refused configuration sent a request')

    def test_the_traffic_bound_and_the_runway_end_a_machine(self):
        with hetzner_workflow(traffic_unread_seconds=3) as w:
            tenant, _, machine = w.buy('traffic')
            (server,) = w.cloud.servers
            eventually(lambda: w.view(tenant, machine)['traffic']['observed_at'])
            w.cloud.control(dict(traffic={str(server): None}, included_traffic={str(server): 10*hetzner.TB}))
            eventually(lambda: alarms(w, 'traffic_counter_unread'), 30)
            eventually(lambda: alarms(w, 'traffic_allowance_smaller'))
            w.cloud.control(dict(traffic={str(server): 0}))
            self.assertEqual(w.view(tenant, machine)['end_reason'], None)

            # The last reading of a month says nothing about the next one.
            w.stop_engine()
            for read_at, bound in (("-interval '1 minute'", 0), ("+interval '5 hours'", 0), ("+interval '6 hours'", 1)):
                w.h.sql(f"UPDATE provisiond.machines SET traffic_bytes={10*hetzner.TB},traffic_observed_at=provisiond.traffic_month(){read_at}")
                self.assertEqual(w.h.sql('SELECT count(*) FROM provisiond.traffic_bound_machines'), str(bound), read_at)
                self.assertEqual(w.view(tenant, machine)['traffic']['used_bytes'] is None, read_at[0] == '-')
            w.h.sql('UPDATE provisiond.machines SET traffic_bytes=0')
            w.start_engine()

            # The counter is read again before the disk is destroyed. Twice it cannot be, and the machine lives on.
            w.cloud.control(dict(traffic={str(server): 10*hetzner.TB}, faults=[
                dict(method='GET', path=f'/v1/servers/{server}', kind='status', status=503, times=2)]))
            view = w.ended(tenant, machine, 'traffic_limit')
            self.assertEqual(view['traffic']['used_bytes'], 10*hetzner.TB)
            self.assertEqual(w.h.sql("SELECT count(*) FROM provisiond.episodes WHERE close_reason='funded'"), '2')
            w.empty()

            # A cancellation for both reasons, with a counter below the bound, says the one that ended the machine.
            w.h.sql("""CREATE FUNCTION provisiond.both_reasons() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                    NEW.reasons:='["exhausted","traffic_allowance"]'; RETURN NEW; END $$;
                CREATE TRIGGER both_reasons BEFORE INSERT ON provisiond.episodes
                FOR EACH ROW EXECUTE FUNCTION provisiond.both_reasons()""")
            tenant, op, machine = w.buy('runway')
            rewind(w, op, 3600)
            w.ended(tenant, machine, 'runway_over')
            w.empty()

    def test_a_runway_grace_switches_off_and_an_extension_revives(self):
        """D-181 to D-183."""
        with hetzner_workflow(grace_seconds=259_200, max_servers=1) as w:
            tenant, op, machine = w.buy('grace', runway_seconds=36_000)
            (server,) = w.cloud.servers
            view = w.run_out(tenant, op, machine)
            # Three days, or as long as was paid in all.
            paid = at(view['runway_until'])-at(view['created_at'])
            self.assertAlmostEqual((at(view['grace']['ends_at'])-at(view['runway_until'])-paid).total_seconds(), 0, delta=1)
            self.assertEqual((view['committed_sats'], view['end_reason'], view['rate_outage_deadline']), (0, None, None))
            self.assertIsNone(w.request('GET', '/v1/balance', tenant=tenant)['earliest_runway_until'])
            self.assertEqual((w.powered(), w.sent('DELETE', '/v1/servers')), (['shutdown'], []))
            stopped = operation_state(w, op)
            self.assertLessEqual(at(w.grace(machine)['charge_until']), at(w.grace(machine)['off_at']))
            self.assertEqual(mark(stopped), at(w.grace(machine)['charge_until']))
            # It keeps its place under the caps, and its cost is the operator's and not the customer's.
            self.assertIsNone(w.sold_out(tenant, 'beside'))
            w.age(machine, 0)
            (cost,) = eventually(lambda: [d for d in operation_state(w, op)['deficiencies'] if d['cause'] == 'runway_grace'])
            self.assertEqual((cost['absorbed_from'], cost['clamped_sats']), (w.grace(machine)['charge_until'], None))
            self.assertEqual(w.h.sql("SELECT count(*) FROM provisiond.provider_cost_records WHERE cause='runway_grace' AND native_terms IS NOT NULL"), '1')
            # Somebody switches it on in the provider's console.
            w.cloud.control(dict(status={str(server): 'running'}))
            eventually(lambda: alarms(w, 'runway_grace_switched_on'))
            eventually(lambda: w.cloud.servers[server]['status'] == 'off')
            eventually(lambda: w.view(tenant, machine)['state'] == 'stopped')
            self.assertEqual(w.powered(), ['shutdown', 'shutdown'])
            self.assertEqual(usage(operation_state(w, op)), usage(stopped), 'the customer paid while it was off')

            self.assertEqual(w.extend(tenant, machine, 'capped', 400, cap=1)['error']['kind'], 'invalid_request')
            w.fault('POST', f'/v1/servers/{server}/actions/poweron', 'lose')
            first = w.extend(tenant, machine, 'revive')
            self.assertEqual((first['grace'], first['id']), (None, machine))
            self.assertEqual(w.extend(tenant, machine, 'revive'), first)
            eventually(lambda: w.view(tenant, machine)['state'] == 'running')
            self.assertEqual(w.extend(tenant, machine, 'revive'), first)
            self.assertEqual(list(w.cloud.servers), [server])
            view, closed = w.view(tenant, machine), operation_state(w, op)
            row = json.loads(w.h.sql(f"SELECT to_jsonb(g) FROM provisiond.runway_graces g WHERE machine_id='{machine}'"))
            (cost,) = [d for d in closed['deficiencies'] if d['cause'] == 'runway_grace']
            # The bought time counts from the reading that showed the server running, and so does the charge.
            bought = (at(view['runway_until'])-at(cost['absorbed_until'])).total_seconds()
            # A satoshi buys some six minutes here, and the price is rounded up.
            self.assertTrue(-1 < bought-7200 < 700, bought)
            self.assertGreater(at(cost['absorbed_until']), at(row['revive_at']))
            self.assertEqual(sum(e['amount_sats'] for e in usage(closed) if at(e['increment_end']) <= at(cost['absorbed_until'])),
                             sum(e['amount_sats'] for e in usage(stopped)))

            # A second grace, from which the customer deletes the machine at once.
            w.run_out(tenant, op, machine, again=True)
            self.assertEqual(deletion(w, tenant, machine, 'delete-in-grace'), deletion(w, tenant, machine, 'delete-in-grace'))
            w.ended(tenant, machine, 'customer')
            self.assertEqual(len(w.sent('DELETE', '/v1/servers')), 1)
            w.empty()

    def test_a_runway_grace_ends_once_whatever_breaks(self):
        with hetzner_workflow(grace_seconds=259_200) as w:
            # The engine dies with each request on its way, and with the deletion's.
            tenant, op, machine = w.buy('ends', runway_seconds=36_000)
            w.kill_during('POST', '/v1/servers/', lambda: w.run_out(tenant, op, machine, wait=False))
            eventually(lambda: w.view(tenant, machine)['state'] == 'stopped', 40)
            ends = w.grace(machine)['ends_at']
            # Past the end that the customer sees nothing happens yet, and an extension still revives.
            w.age(machine, 9000)
            self.assertEqual(w.h.sql('SELECT ends_at<now() AND now()<delete_at FROM provisiond.runway_graces'), 't')
            w.kill_during('POST', '/v1/servers/', lambda: w.extend(tenant, machine, 'late'))
            eventually(lambda: w.view(tenant, machine)['state'] == 'running', 40)
            self.assertIsNone(w.view(tenant, machine)['grace'])
            w.run_out(tenant, op, machine, again=True)
            self.assertGreater(w.grace(machine)['ends_at'], ends)
            # Two hours were paid, and the deletion is due two hours after that.
            w.age(machine, 15_000)
            w.stop_engine()
            # An hour must pass after the last moment at which the service itself would have refused to extend.
            over = 'SELECT count(*) FROM provisiond.runway_grace_over_machines'
            for refused, due in ((None, 1), ('59 minutes', 0), ('61 minutes', 1)):
                w.h.sql(f"UPDATE provisiond.runway_graces SET refused_at={f"now()-interval '{refused}'" if refused else 'NULL'} WHERE closed_at IS NULL")
                self.assertEqual(w.h.sql(over), str(due), refused)
            w.h.sql("UPDATE provisiond.runway_graces SET refused_at=now(),delete_at=now()-interval '25 hours',ends_at=LEAST(ends_at,now()-interval '27 hours'),paid_until=LEAST(paid_until,now()-interval '27 hours') WHERE closed_at IS NULL")
            self.assertEqual(w.h.sql(over), '1', 'the longest wait is a day')
            # The engine was down, and a deletion that waited for that is due an hour after it is back.
            w.h.sql("UPDATE provisiond.runway_graces SET refused_at=NULL,delete_at=now()-interval '1 minute',watched_at=now()-interval '4 minutes' WHERE closed_at IS NULL")
            self.assertEqual(w.h.sql(over), '0', 'nobody could extend while the engine was down')
            # So is one that was queued before the engine stopped.
            w.h.sql(f"""INSERT INTO provisiond.episodes(machine_id,key,reasons,state) VALUES('{machine}','delete','["exhausted"]','attempting');
                INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,provider_account,request,request_summary,correlation_id,requested_by,system_reason,episode_id)
                SELECT m.tenant_id,'cleanup:'||e.id,'delete','queued',m.id,m.provider_account,'{{}}',jsonb_build_object('kind','delete','machine_id',m.id,
                    'provider_account',m.provider_account,'external_id',m.external_id),e.id::text,'system','exhausted',e.id
                FROM provisiond.machines m JOIN provisiond.episodes e ON e.machine_id=m.id AND e.state='attempting' WHERE m.id='{machine}';
                UPDATE provisiond.episodes e SET current_operation_id=o.id FROM provisiond.operations o WHERE o.episode_id=e.id AND e.state='attempting'""")
            w.start_engine()
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.operations WHERE kind='delete' AND status IN ('queued','running')") == '0', 40)
            self.assertEqual(w.sent('DELETE', '/v1/servers'), [], 'a deletion that was queued before the stop')
            eventually(lambda: w.grace(machine)['refused_at'])
            self.assertEqual((w.h.sql(over), w.sent('DELETE', '/v1/servers')), ('0', []))
            w.fault('DELETE', '/v1/servers', 'hold')
            w.h.sql("UPDATE provisiond.runway_graces SET refused_at=NULL WHERE closed_at IS NULL")
            eventually(lambda: w.sent('DELETE', '/v1/servers'))
            self.assertEqual(w.extend(tenant, machine, 'too-late', 409)['error']['details']['reason'], 'cancellation_committed')
            self.assertIsNone(w.view(tenant, machine)['grace'])
            w.engine.kill()
            w.engine.wait(timeout=5)
            w.engine = None
            w.cloud.control(dict(release=True))
            w.start_engine()
            view = w.ended(tenant, machine, 'runway_over')
            self.assertEqual(len(w.sent('DELETE', '/v1/servers')), 1)
            w.empty()
            self.assertIsNone(view['grace'])

            # One that vanishes at the provider ends too, without a charge for the time that it was off.
            tenant, op, machine = w.buy('vanishes', runway_seconds=36_000)
            w.run_out(tenant, op, machine)
            before = usage(operation_state(w, op))
            w.cloud.remove(*w.cloud.servers)
            w.ended(tenant, machine, 'runway_over')
            self.assertEqual(usage(operation_state(w, op)), before)

            # LDG-38: a server that is read as gone before its charge ends, and that reading is written later. Neither
            # the customer nor the operator bears anything past it.
            tenant, op, machine = w.buy('late-reading', runway_seconds=36_000)
            (server,) = w.cloud.servers
            w.fault('POST', f'/v1/servers/{server}/actions/', 'status', status=503, times=1000)
            hold = w.control/'hold-gone-write'
            hold.touch()
            w.run_out(tenant, op, machine, wait=False)
            deletion(w, tenant, machine, 'read-early')
            # The deletion reads it and the account pass too, at the same time, and either may write first.
            eventually(lambda: len({held['subject'] for held in w.events('engine', 'test_held')}) == 2)
            read = w.h.sql('SELECT clock_timestamp()')
            self.assertGreater(at(w.grace(machine)['charge_until']), at(read))
            eventually(lambda: w.h.sql('SELECT charge_until<now() FROM provisiond.runway_graces WHERE closed_at IS NULL') == 't', 40)
            for _ in range(2):
                w.age(machine, 0)
                aged = w.grace(machine)['watched_at']
                eventually(lambda: w.grace(machine)['watched_at'] != aged)
            hold.unlink()
            w.ended(tenant, machine, 'customer')
            state = operation_state(w, op)
            self.assertEqual([d for d in state['deficiencies'] if d['cause'] == 'runway_grace'], [])
            self.assertLessEqual(mark(state), at(read))
            self.assertEqual(mark(state), at(state['machine']['meter_stopped_at']))
            w.cloud.faults.clear()
            w.empty()

            # A suspended tenant gets no grace.
            tenant, op, machine = w.buy('suspended', runway_seconds=36_000)
            w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant['tenant_id']}'")
            rewind(w, op, 36_000)
            w.ended(tenant, machine, 'runway_over')
            self.assertEqual(w.h.sql(f"SELECT count(*) FROM provisiond.runway_graces WHERE machine_id='{machine}'"), '0')
            w.empty()

            # Nor does a machine that is past its traffic bound as well.
            tenant, op, machine = w.buy('both', runway_seconds=36_000)
            w.stop_engine()
            w.cloud.control(dict(traffic={str(server): 10*hetzner.TB for server in w.cloud.servers}))
            w.h.sql(f"UPDATE provisiond.machines SET traffic_bytes={10*hetzner.TB},traffic_observed_at=now(),runway_until=now() WHERE id='{machine}'")
            rewind(w, op, 36_000)
            w.start_engine()
            graces = f"SELECT count(*) FROM provisiond.runway_graces WHERE machine_id='{machine}'"
            eventually(lambda: w.h.sql(graces) != '0' or w.view(tenant, machine)['state'] == 'deleted', 40)
            self.assertEqual(w.h.sql(graces), '0')
            w.empty()

    def test_a_suspension_deletes_every_machine(self):
        """API-58, WIR-39, SEC-45, D-201 to D-203: also with no rate, no sales, a halt and no Lightning node."""
        with hetzner_workflow(grace_seconds=259_200) as w:
            tenant, op, running = w.buy('running', runway_seconds=36_000)
            owner = tenant['tenant_id']
            deposit = w.request('POST', '/v1/deposits', {'amount_sats': 60}, tenant, 'open-invoice')

            def another(key):
                # The provider takes a public key once, and the engine removes it when the server runs.
                eventually(lambda: not w.cloud.keys, 40)
                order = w.order(tenant, key, runway_seconds=36_000)
                w.wait_status(order, 'succeeded')
                return order, w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{order}'")

            server = lambda machine: w.h.sql(f"SELECT external_id FROM provisiond.machines WHERE id='{machine}'")
            # One in a runway grace, one whose extension is on its way, one being ordered, one that nobody began.
            off_op, off = another('off')
            w.run_out(tenant, off_op, off)
            back_op, back = another('back')
            w.run_out(tenant, back_op, back)
            w.fault('POST', f'/v1/servers/{server(back)}/actions/poweron', 'status', status=503, times=1000)
            w.extend(tenant, back, 'back')
            eventually(lambda: 'poweron' in w.powered())
            # The first hour is paid whatever happens, so the meter of the running one is past it.
            rewind(w, op, 60)
            eventually(lambda: not w.cloud.keys, 40)
            w.fault('POST', '/v1/servers', 'hold')
            begun = w.order(tenant, 'begun')
            eventually(lambda: len(w.cloud.servers) == 4)
            w.engine.kill()
            w.engine.wait(timeout=5)
            w.engine = None
            w.cloud.faults.clear()
            w.cloud.control(dict(release=True))
            sent = w.sent('POST', '/v1/servers')
            untouched = w.order(tenant, 'untouched')
            w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{"max_servers":0}';
                UPDATE provisiond.funding_health SET solvency_halt=true; UPDATE provisiond.rates SET available=false""")
            status = lambda: w.h.sql(f"SELECT status FROM provisiond.tenants WHERE id='{owner}'")
            suspend = lambda key, code=202, **changes: operator(w, f'/v1/tenants/{owner}/actions/suspend',
                dict(dict(acknowledge_destruction=True, reason='abuse-notice-1'), **changes), key, code)
            resume = lambda key, code: operator(w, f'/v1/tenants/{owner}/actions/resume', {}, key, code)
            suspend('unconfirmed', 400, acknowledge_destruction=False)
            self.assertEqual(status(), 'active')
            w.rail.send_signal(signal.SIGSTOP)
            try:
                first = suspend('suspend-1')
            finally:
                w.rail.send_signal(signal.SIGCONT)
            self.assertEqual({m['machine_id']: m['gone'] for m in first['machines']}, {running: None, off: None, back: None})
            self.assertEqual(sorted(first['unsettled_creates']), sorted([begun, untouched]))
            self.assertEqual(suspend('suspend-1'), first)
            self.assertEqual(resume('too-early', 409)['error']['details']['reason'], 'suspension_in_flight')
            # API-58, CNF-209 (D-203): a stolen token can still be revoked, and the new one can spend no more than it.
            stolen = tenant['spending_token']
            reissue(w, tenant, 'suspended-token')
            w.request('GET', '/v1/balance', tenant=stolen, status=401)
            w.request('GET', '/v1/balance', tenant=tenant)
            refusals = [w.order(tenant, 'refused', 403), w.extend(tenant, running, 'refused', 403)['error'],
                        w.request('POST', '/v1/deposits', {'amount_sats': 60}, tenant, 'refused-deposit', status=403)['error']]
            self.assertEqual({error['kind'] for error in refusals}, {'suspended'})

            # The provider refuses one deletion, and the engine dies in the middle of another.
            w.fault('DELETE', f'/v1/servers/{server(running)}', 'status', status=422, code='invalid_input', times=1000)
            w.fault('DELETE', f'/v1/servers/{server(off)}', 'hold')
            # The request for a third is lost on its way: the server stays, until the suspension asks again.
            w.fault('DELETE', f'/v1/servers/{server(back)}', 'drop')
            w.cloud.released.clear()
            w.start_engine()
            # Both have arrived: an engine that dies before it sends the third leaves one more to prove and send again.
            eventually(lambda: all(w.sent('DELETE', f'/v1/servers/{server(m)}') for m in (off, back)), 40)
            w.engine.kill()
            w.engine.wait(timeout=5)
            w.engine = None
            w.cloud.control(dict(release=True))
            w.start_engine()
            report = lambda parent: operator(w, '/v1/operations/'+parent['id'], method='GET')
            left = lambda parent: [m['machine_id'] for m in report(parent)['machines'] if not m['gone']]
            # The order with an unknown outcome can settle later than the suspension, and its machine is deleted then.
            eventually(lambda: report(first)['status'] == 'succeeded' and not report(first)['unsettled_creates'] and left(first) == [running], 60)
            seen = report(first)
            self.assertEqual(len(seen['machines']), 4)
            # The one that was lost is sent again once a reading proves it, and the one that the provider refused is not.
            lost = f"SELECT count(*) FROM provisiond.operations WHERE machine_id='{back}' AND kind='delete' AND resolution='not_applied' AND resolved_by='engine'"
            self.assertEqual((w.h.sql(lost), len(w.sent('DELETE', f'/v1/servers/{server(back)}'))), ('1', 2),
                w.h.sql(f"SELECT json_agg(o ORDER BY created_at) FROM provisiond.operations o WHERE machine_id='{back}' AND kind='delete'"))
            refused = f"SELECT count(*) FROM provisiond.episodes e JOIN provisiond.operations o ON o.id=e.current_operation_id WHERE e.machine_id='{running}' AND e.state='stalled' AND o.status='failed' AND o.resolution IS NULL"
            eventually(lambda: w.h.sql(refused) == '1', 40)
            asked = len(w.sent('DELETE', f'/v1/servers/{server(running)}'))
            passes = len(w.events('engine', 'account_pass_complete'))
            eventually(lambda: len(w.events('engine', 'account_pass_complete')) >= passes+3)
            self.assertEqual(len(w.sent('DELETE', f'/v1/servers/{server(running)}')), asked)
            self.assertIn(running, [a['details']['machine'] for a in eventually(lambda: alarms(w, 'cancellation_unfinished'))])
            self.assertEqual(list(w.cloud.servers), [int(server(running))])
            self.assertEqual(w.request('GET', '/v1/operations/'+untouched, tenant=tenant)['error']['details']['reason'], 'tenant_suspended')

            # The same request with a new key tries that one again.
            w.cloud.faults.clear()
            second = suspend('suspend-2')
            eventually(lambda: report(second)['status'] == 'succeeded' and not left(second), 60)
            w.empty()
            # No server was switched on or ordered after the suspension.
            self.assertEqual(w.sent('POST', '/v1/servers'), sent)
            self.assertEqual(w.h.sql("SELECT count(*) FROM provisiond.runway_graces WHERE closed_at IS NULL"), '0')

            # The query of docs/abuse.md finds the customer from an address and a time, also now.
            query = re.search(r"<<'SQL'\n(.*?)SQL\n", Path('docs/abuse.md').read_text(), re.S)[1]
            (gone,) = [m for m in seen['machines'] if m['machine_id'] == off]
            for address, when, count in ((gone['public_ips'][0], gone['gone'], 1), (gone['public_ips'][1][:-1]+'beef', gone['gone'], 1),
                                         (gone['public_ips'][0], '2026-01-01T00:00:00Z', 0), ('203.0.113.9', gone['gone'], 0)):
                rows = w.h.sql(query.replace(":'ip'", f"'{address}'").replace(":'at'", f"'{when}'").rstrip().rstrip(';'))
                self.assertEqual([row.split('|')[:2] for row in rows.splitlines()], [[off, owner]]*count, address)

            # The books: charged to the end that was read, nothing reserved, and the rest stays the tenant's.
            state = operation_state(w, op)
            self.assertEqual(mark(state), at(state['machine']['meter_stopped_at']))
            balance = w.request('GET', '/v1/balance', tenant=tenant)
            self.assertEqual((status(), balance['committed_sats']), ('suspended', 0))
            self.assertGreater(balance['balance_sats'], 3000)
            w.settlement(dict(rail='onchain', destination=deposit['onchain']['address'], txid='ab'*32, vout=0, confirmations=2,
                              amount_sats=60, settled_at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')))
            eventually(lambda: w.request('GET', '/v1/balance', tenant=tenant)['balance_sats'] == balance['balance_sats']+60, 40)
            self.assertEqual(status(), 'suspended')

            w.h.sql("UPDATE provisiond.funding_health SET solvency_halt=false; UPDATE provisiond.rates SET available=true")
            self.assertEqual(resume('resume-mistake', 200), dict(tenant_id=owner, status='active'))
            w.request('POST', '/v1/deposits', {'amount_sats': 60}, tenant, 'after-resume')
            # API-34: a resume does not activate a signup that nobody paid for.
            unpaid = w.enrol()['tenant_id']
            refused = operator(w, f'/v1/tenants/{unpaid}/actions/resume', {}, 'resume-unpaid', 409)
            self.assertEqual(refused['error']['details']['reason'], 'state')
            self.assertEqual(w.h.sql(f"SELECT status FROM provisiond.tenants WHERE id='{unpaid}'"), 'pending')

    def test_a_server_that_does_not_switch(self):
        with hetzner_workflow(grace_seconds=259_200, call_seconds=3, read_seconds=3) as w:
            tenant, op, machine = w.buy('deaf', runway_seconds=36_000)
            (server,) = w.cloud.servers
            w.cloud.control(dict(ignores_shutdown={str(server): True}))
            w.run_out(tenant, op, machine)
            self.assertEqual((w.powered()[0], set(w.powered()[1:])), ('shutdown', {'poweroff'}))
            # It cannot be switched on: the money comes back once the server is read as off, and the grace is as before.
            ends = w.view(tenant, machine)['grace']
            w.fault('POST', f'/v1/servers/{server}/actions/', 'status', status=503, times=1000)
            # LDG-62, WIR-24: a cap of 0 asks what the time costs, also when nobody can buy that server now. It spends nothing.
            w.cloud.control(dict(stock={name: False for name, _ in w.cloud.stock}))
            eventually(lambda: not w.request('GET', '/v1/providers', tenant=tenant)['offers'])
            asked = w.extend(tenant, machine, 'fails', 400, cap=0)['error']['details']['refusals']
            (price,) = [e['details']['required_sats'] for e in asked if e['details'].get('field') == '/max_commitment_sats']
            self.assertEqual((w.view(tenant, machine)['committed_sats'], w.grace(machine)['revive_at']), (0, None))
            self.assertEqual(w.extend(tenant, machine, 'fails', 400, cap=price-1)['error']['details']['required_sats'], price)
            self.assertEqual(w.extend(tenant, machine, 'fails', cap=price)['committed_sats'], price)
            eventually(lambda: alarms(w, 'runway_revival_failed'), 40)
            eventually(lambda: w.view(tenant, machine)['committed_sats'] == 0, 20)
            self.assertEqual(w.view(tenant, machine)['grace'], ends)
            self.assertIsNotNone(w.grace(machine)['refused_at'])
            w.cloud.faults.clear()
            w.extend(tenant, machine, 'works')
            eventually(lambda: w.view(tenant, machine)['state'] == 'running')

            # Extended while the old time is still charged, and that time costs more than was reserved for it.
            w.fault('POST', f'/v1/servers/{server}/actions/', 'status', status=503, times=1000)
            w.run_out(tenant, op, machine, wait=False, again=True)
            eventually(lambda: w.grace(machine)['shutdown_at'])
            w.extend(tenant, machine, 'early')
            w.reprice(3000)
            left = eventually(lambda: w.h.sql(f"SELECT c.reserved_sats-g.revive_sats FROM provisiond.runway_graces g JOIN provisiond.commitments c USING(machine_id) WHERE g.machine_id='{machine}' AND g.closed_at IS NULL AND g.settled_at IS NOT NULL AND c.state='open'"), 40)
            w.reprice(1)
            self.assertEqual(left, '0', 'the old time spent what the extension reserved')
            w.cloud.faults.clear()
            w.h.sql('UPDATE provisiond.runway_graces SET step_at=now() WHERE closed_at IS NULL')
            eventually(lambda: w.h.sql('SELECT count(*) FROM provisiond.runway_graces WHERE closed_at IS NULL') == '0', 80)

            # It cannot be switched off: the charge ends all the same, and it is deleted when the grace is over.
            w.fault('POST', f'/v1/servers/{server}/actions/', 'status', status=503, times=1000)
            w.run_out(tenant, op, machine, wait=False, again=True)
            eventually(lambda: alarms(w, 'runway_grace_not_off') and w.grace(machine)['settled_at'], 40)
            row, state = w.grace(machine), operation_state(w, op)
            self.assertEqual((w.view(tenant, machine)['state'], w.view(tenant, machine)['committed_sats']), ('running', 0))
            self.assertEqual((at(row['charge_until'])-at(row['paid_until'])).total_seconds(), row['patience_seconds'])
            self.assertLessEqual(max(at(e['increment_end']) for e in usage(state)), at(row['charge_until']))
            w.age(machine, 266_500)
            w.ended(tenant, machine, 'runway_over')
            w.empty()

    def test_venues_price_a_sale_and_a_meter_far_behind_still_stops(self):
        with hetzner_workflow() as w, venue_stand_in(w) as (trades, last):
            w.stop_engine()
            w.stop_api()
            w.h.sql("SET session_replication_role=replica; DELETE FROM provisiond.rate_observations WHERE currency='USD'")
            configure(w, dict(sources=VENUES, staleness_seconds=60, deviation_band_bps=200, cadence_seconds=1, usd_per_eur=dict(
                reference='1.06', band_bps=500, staleness_seconds=60), currencies=dict(
                USD=dict(window_seconds=3600, quorum=3, minor_scale=2, haircut_bps=100))), listing_refresh_seconds=1, rederivation_seconds=1)
            w.launch_api()
            w.start_engine()
            eventually(lambda: any(e['window_rate'] for e in w.events('engine', 'rate_pass')))
            tenant, op, machine = w.buy('venues', runway_seconds=36_000)
            (first,) = [e for e in operation_state(w, op)['ledger'] if e['kind'] == 'first_unit_debit']
            # D-206: 45000 euros at 1.06264 dollars, exactly.
            self.assertEqual((first['rate_num'], first['rate_den'], first['haircut_bps']), (10**7, 478188, 100))
            for price, dated, why in (('1.2', {}, 'outside_band'), ('1.06264', dict(dollar=time.time_ns()//10**6-61_000), 'stale')):
                trades['dollar'] = price
                last.update(dated)
                seen = eventually(lambda: (lambda e: e if e['usd_per_eur']['refused'] == why else None)(w.events('engine', 'rate_pass')[-1]))
                self.assertFalse(seen['accepted'])
                self.assertEqual({q['left_out'] for q in seen['quotes']}, {'usd_per_eur_'+why})

            # No tick is due for an hour, so the stop meets a change of the rate in each of the last 300 seconds.
            w.stop_engine()
            set_cadence(w, 3600)
            start = mark(rewind(w, op, 300))
            w.h.sql("""UPDATE provisiond.fixture_rate_history SET accepted_at=accepted_at-interval '1 day' WHERE currency='USD';
                INSERT INTO provisiond.fixture_rate_history(currency,value,available,accepted_at)
                SELECT 'USD',r.value||jsonb_build_object('rate_num',20+g%7),true,transaction_timestamp()-(310-g)*interval '1 second'
                FROM provisiond.rates r,generate_series(1,310) g WHERE r.currency='USD' ORDER BY g""")
            (server,) = w.cloud.servers
            w.cloud.control(dict(traffic={str(server): 10*hetzner.TB}))
            w.start_engine()
            w.ended(tenant, machine, 'traffic_limit')
            w.empty()
            self.assertIsNone(w.engine.poll())
            state = operation_state(w, op)
            self.assertTrue([e for e in usage(state) if at(e['increment_end']) > start and e['rate_den'] == 1])
            # The deletion and the account pass each read the machine gone, and the earlier reading may be written last.
            self.assertEqual(mark(state), at(state['machine']['meter_stopped_at']))
            self.assertEqual({d['cause'] for d in state['deficiencies']}-{'rate_outage'}, set())
            self.assertTrue(w.events('engine', 'meter_catch_up'), 'the close met no long gap')


def hetzner_request(w, body, tenant, key):
    from workflow import http
    return http(w.h.ports[4], 'POST', '/v1/machines', body, tenant['spending_token'], 'order-'+key)[:2]


if __name__ == '__main__':
    unittest.main()
