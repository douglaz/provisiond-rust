"""CNF-383/384 fixtures for the multi-provider journey."""
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import socket
import time
from threading import Event, Thread

from harness import eventually
from w5 import snapshot
from w6 import deletion, operator, pending, proof, purchase_counts
from workflow import Workflow, http

A, B, LNVPS = 'sim-a', 'sim-b', 'lnvps-fixture'
MACHINES = '/v1/machines'
PROVIDERS = '/v1/providers'


class MultiProviderWorkflow(Workflow):
    def __init__(self, h):
        super().__init__(h, default_build=True, operator=True, drain_provider=True)
        self.lnvps_requests = []
        self.lnvps = None
        self.lnvps_thread = None
        self._lnvps_stop = Event()
        self.credentials = None
        self._closed = False
        try:
            credentials = h.root / 'lnvps-fixture-key'
            credentials.mkdir(mode=0o700)
            self.credentials = credentials
            with os.fdopen(os.open(credentials / 'fixture', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           'w') as key:
                key.write(secrets.token_hex(32))
            self.stop_api()
            self.start_lnvps()
            descriptor = dict(self.descriptor, kind='lnvps', account=LNVPS, currency='BTC',
                              base_url=f'http://{self.lnvps.server_address[0]}:{self.lnvps.server_port}',
                              network='regtest', credential_name='fixture', image_id=1,
                              cancellation_bound={'1': time.strftime('%Y-%m-%d', time.gmtime())},
                              delivery_seconds=10, delete_seconds=5)
            self.add_account(descriptor)
            self.offer = dict(self.offer, id='1')
            self.offers = {A: self.offer, B: dict(self.offer, recurring_price='0.02')}
            self.provider_control(offers={account: [offer] for account, offer in self.offers.items()})
            for account, offer in self.offers.items():
                self.listing(account, [offer])
            self.launch_api()
        except BaseException:
            self.close()
            raise

    def start_lnvps(self):
        requests = self.lnvps_requests
        template = dict(id=1, name='Offline monthly VM', region=dict(id=1), transfer_gb=None,
                        cost_plan=dict(currency='BTC', amount=10_000, interval_amount=1, interval_type='month'))

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                requests.append((self.command, self.path))
                values = {'/api/v1/vm/templates': dict(templates=[template]),
                          '/api/v1/vm': [], '/api/v1/ssh-key': []}
                value = values.get(self.path)
                body = json.dumps(dict(data=value)).encode()
                self.send_response(200 if value is not None else 404)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def refuse_mutation(self):
                requests.append((self.command, self.path))
                self.send_response(409)
                self.send_header('Content-Length', '0')
                self.end_headers()

            do_POST = do_PATCH = do_DELETE = refuse_mutation

        port = self.h.ports[8]
        self.h.release_port(port)
        address = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, 'big'))
        self.lnvps = server = ThreadingHTTPServer((address, port), Provider, bind_and_activate=False)
        server.server_bind()
        server.server_activate()
        server.timeout = 0.1

        def serve():
            while not self._lnvps_stop.is_set():
                server.handle_request()

        self.lnvps_thread = Thread(target=serve)
        self.lnvps_thread.start()
        return server

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            super().close()
        finally:
            try:
                if self.lnvps is not None:
                    try:
                        self._lnvps_stop.set()
                        if self.lnvps_thread is not None and self.lnvps_thread.is_alive():
                            self.lnvps_thread.join()
                    finally:
                        self.lnvps.server_close()
            finally:
                if self.credentials is not None:
                    (self.credentials / 'fixture').unlink(missing_ok=True)
                    with suppress(FileNotFoundError):
                        self.credentials.rmdir()

    def start_engine(self, extra=None):
        return super().start_engine(dict(CREDENTIALS_DIRECTORY=str(self.credentials), **(extra or {})))

    def add_account(self, descriptor):
        self.h.sql("INSERT INTO provisiond.provider_accounts(account,assignable,descriptor) "
                   f"VALUES('{descriptor['account']}',true,'{json.dumps(descriptor)}')")

    def descriptor_field(self, account, field, value):
        self.stop_api()
        self.h.sql(f"""UPDATE provisiond.provider_accounts
            SET descriptor=jsonb_set(descriptor,'{{{field}}}','{json.dumps(value)}')
            WHERE account='{account}'""")
        self.launch_api()

    def listing(self, account, offers, timestamp='clock_timestamp()'):
        self.h.sql(f"""INSERT INTO provisiond.offer_listings VALUES('{account}','{json.dumps(offers)}',{timestamp})
            ON CONFLICT(provider_account) DO UPDATE SET offers=excluded.offers, read_at=excluded.read_at""")

    def assign(self, tenant, account, assigned=True):
        owner = tenant['tenant_id']
        if assigned:
            self.h.sql(f"""INSERT INTO provisiond.tenant_provider_accounts(tenant_id,provider_account,policy_version)
                VALUES('{owner}','{account}','fixture') ON CONFLICT DO NOTHING""")
        else:
            self.h.sql(f"""DELETE FROM provisiond.tenant_provider_accounts WHERE tenant_id='{owner}'
                AND provider_account='{account}'""")

    def health(self, account, status):
        self.h.sql(f"UPDATE provisiond.provider_account_status SET status='{status}' WHERE provider_account='{account}'")


@contextmanager
def age_at_admission(w, seconds):
    # OVR-19: pin A's read_at relative to the API transaction's clock, so the
    # exact inclusive boundary does not depend on two clients sharing a clock tick.
    w.h.sql(f"""BEGIN;
        ALTER TABLE provisiond.offer_listings RENAME TO fixture_listings;
        CREATE VIEW provisiond.offer_listings AS SELECT provider_account, offers,
          CASE WHEN provider_account='{A}' THEN transaction_timestamp()-interval '{seconds} seconds'
            ELSE read_at END AS read_at
          FROM provisiond.fixture_listings;
        GRANT SELECT ON provisiond.offer_listings TO app;
        COMMIT;""")
    try:
        yield
    finally:
        w.h.sql("""BEGIN;
            DROP VIEW provisiond.offer_listings;
            ALTER TABLE provisiond.fixture_listings RENAME TO offer_listings;
            COMMIT;""")


class SelectionCases:
    def __init__(self, journey):
        self.journey = journey
        self.w = journey.workflow
        self.tenant = journey.tenant
        self.body = dict(self.w.create_body(self.tenant), offer='1')
        del self.body['provider_account']

    def submit(self, key, body=None, status=202):
        return self.w.request('POST', MACHINES, self.body if body is None else body,
                              self.tenant, 'selection-' + key, status=status)

    def snapshot(self):
        w = self.w
        return (w.request('GET', '/v1/balance', tenant=self.tenant),
                w.h.sql("""SELECT jsonb_build_array(
                    (SELECT jsonb_agg(to_jsonb(o) ORDER BY id) FROM provisiond.operations o),
                    (SELECT jsonb_agg(to_jsonb(c) ORDER BY id) FROM provisiond.commitments c),
                    (SELECT jsonb_agg(to_jsonb(r) ORDER BY scope_kind,scope_id,key) FROM provisiond.idempotency_records r),
                    (SELECT jsonb_agg(to_jsonb(c) ORDER BY principal,ceiling,interval_start) FROM provisiond.ceiling_counters c)
                )::text"""),
                w.external()['events'], list(w.lnvps_requests))

    def admit(self, key, account, *, body=None, reserve=None):
        w = self.w
        before = w.request('GET', '/v1/balance', tenant=self.tenant)
        queued = self.submit(key, body)
        assert queued['status'] == 'queued' and queued['provider_account'] == account, (key, queued)
        state = snapshot(w, queued['id'])
        commitment = state['commitment']
        assert commitment['state'] == 'open'
        after = w.request('GET', '/v1/balance', tenant=self.tenant)
        assert after['committed_sats'] - before['committed_sats'] == commitment['reserved_sats']
        if reserve is not None:
            assert commitment['reserved_sats'] == reserve, (key, commitment)
        assert w.h.sql(f"""SELECT provider_account=request_summary->>'provider_account'
               AND provider_account=request->>'provider_account'
               FROM provisiond.operations WHERE id='{queued['id']}'""") == 't'
        self.journey.check(key, True, '', account=account, reserved_sats=commitment['reserved_sats'])
        return queued['id']

    def refusal(self, key, code, kind, details, retryable, body=None):
        before = self.snapshot()
        error = self.submit(key, body, code)['error']
        assert error['kind'] == kind and error['retryable'] is retryable, (key, error)
        assert error['details'] == details, (key, error)
        assert self.snapshot() == before, (key, 'refusal changed state or called a provider')
        self.journey.check(key, True, '', details=details, unchanged=True)
        return error

    def catalogue(self):
        w, t = self.w, self.tenant
        result = w.request('GET', PROVIDERS, tenant=t)
        accounts = {p['account']: p['kind'] for p in result['providers']}
        assert accounts == {A: 'local_simulator', B: 'local_simulator', LNVPS: 'lnvps'}
        expected = []
        for provider in result['providers']:
            account = provider['account']
            (quote,) = w.request('GET', f'{PROVIDERS}/{account}/offers', tenant=t)['offers']
            assert quote['provider_account'] == account and quote['id'] == self.body['offer']
            expected.append(quote)
        assert result['offers'] == expected
        operator_result = operator(w, PROVIDERS, method='GET')
        assert 'offers' not in operator_result
        assert {row['account']: row['status'] for row in operator_result['providers']} == dict.fromkeys(accounts, 'healthy')
        self.journey.check('merged_catalogue', True, '', accounts=accounts,
                           offers=len(expected), lnvps_reads=w.lnvps_requests.count(('GET','/api/v1/vm/templates')))

    def collisions_and_replay(self):
        w, t, body = self.w, self.tenant, self.body
        w.assign(t, B, False)
        self.refusal('collision', 409, 'conflict', dict(reason='ambiguous_offer_identifier'), False)
        self.admit('named-simulator', A, body=dict(body, provider_account=A), reserve=43)
        self.admit('named-lnvps', LNVPS, body=dict(body, provider_account=LNVPS))
        w.assign(t, B)
        w.health(LNVPS, 'account_unreachable')
        (unhealthy,) = [row for row in operator(w, PROVIDERS, method='GET')['providers']
                        if row['account'] == LNVPS]
        assert unhealthy['status'] == 'account_unreachable'
        op = self.admit('other-kind-ineligible', A, reserve=43)
        w.health(LNVPS, 'healthy')
        w.assign(t, LNVPS, False)
        assert w.request('GET', f'{PROVIDERS}/{LNVPS}/offers', tenant=t, status=404)['error']['kind'] == 'not_found'
        w.health(A, 'account_unreachable')
        w.listing(B, [dict(w.offer, setup_fee='0')])
        before = self.snapshot()
        assert self.submit('other-kind-ineligible')['id'] == op
        assert self.snapshot() == before
        self.refusal('other-kind-ineligible', 409, 'conflict', dict(reason='idempotency_mismatch'), False,
                     dict(body, provider_account=A))
        named_error = self.submit('named-unhealthy', dict(body, provider_account=A), 409)['error']
        assert named_error['kind'] == 'conflict' and named_error['details']['reason'] == 'state'
        assert self.snapshot() == before
        w.health(A, 'healthy')
        w.listing(B, [w.offers[B]])
        self.admit('named-bypasses-ranking', B, body=dict(body, provider_account=B), reserve=65)
        for value, key in [(None, 'null-account'), ('', 'empty-account')]:
            self.refusal(key, 400, 'invalid_request', dict(field='/provider_account'), False,
                         dict(body, provider_account=value))

    def lookup_boundaries(self):
        w, t = self.w, self.tenant
        next_account = 'sim-next'
        w.add_account(dict(w.descriptor, account=next_account, assignable=False))
        w.assign(t, next_account)
        # WIR-17, API-7: matching uses the string identifier in the stored offer.
        w.listing(A, [dict(w.offer, id=1)])
        before = self.snapshot()
        # WIR-29/30: a pending configuration row is absent from the running catalogue.
        catalogue, _, _ = http(w.h.ports[4], 'GET', PROVIDERS, token=t['spending_token'])
        named, _, _ = http(w.h.ports[4], 'GET', f'{PROVIDERS}/{next_account}/offers', token=t['spending_token'])
        inventory, _, _ = http(w.h.ports[7], 'GET', PROVIDERS, token=w.operator_tokens[0])
        outcomes = []
        for key, body, expected in [
            ('unknown-account', dict(self.body, provider_account='missing'), (404, 'not_found')),
            ('unassigned-account', dict(self.body, provider_account=LNVPS), (404, 'not_found')),
            ('unloaded-account', dict(self.body, provider_account=next_account), (404, 'not_found')),
            ('numeric-offer', dict(self.body, provider_account=A), (400, 'invalid_request')),
            ('absent-text-offer', dict(self.body, provider_account=A, offer='not-listed'), (400, 'invalid_request')),
        ]:
            code, value, _ = http(w.h.ports[4], 'POST', MACHINES, body, t['spending_token'], 'selection-' + key)
            error = value.get('error') or {}
            outcomes.append((key, (code, error.get('kind')), expected))
            if code == 400:
                assert error['details']['reason'] == 'offer_not_sellable'
        self.journey.check('lookup-boundaries', (catalogue, named, inventory) == (200, 404, 200)
                           and all(actual == expected for _, actual, expected in outcomes),
                           f'catalogue: {catalogue}, named offers: {named}, inventory: {inventory}, create: {outcomes}')
        assert self.snapshot() == before
        w.listing(A, [w.offer])
        w.assign(t, next_account, False)
        w.h.sql(f"DELETE FROM provisiond.provider_account_status WHERE provider_account='{next_account}'")
        w.h.sql(f"DELETE FROM provisiond.provider_accounts WHERE account='{next_account}'")

    def eligibility(self):
        w, t = self.w, self.tenant
        # Two extra simulators isolate the same-kind and unassigned comparisons.
        tied, unassigned = 'sim-é', 'sim-unassigned'
        w.stop_api()
        for account, offer in [(tied, w.offers[B]), (unassigned, dict(w.offer, setup_fee='0'))]:
            w.add_account(dict(w.descriptor, account=account, assignable=False))
            w.listing(account, [offer])
        w.assign(t, tied)
        w.launch_api()
        self.admit('unassigned-cheaper', A, reserve=43)
        for health in ('account_unreachable', 'credentials_rejected', 'terminated'):
            w.health(A, health)
            self.admit(health, B, reserve=65)
        w.health(A, 'healthy')
        for field, disabled in [('allow_orders', False), ('capabilities', ['provision_virtual','delete_machine'])]:
            w.descriptor_field(A, field, disabled)
            self.admit('disabled-' + field, B, reserve=65)
            if field == 'capabilities':
                result = w.request('GET', PROVIDERS, tenant=t)
                assert A in [row['account'] for row in result['providers']]
                assert A not in [row['provider_account'] for row in result['offers']]
                assert w.request('GET', f'{PROVIDERS}/{A}/offers', tenant=t, status=501)['error']['kind'] == 'unsupported'
            w.descriptor_field(A, field, w.descriptor[field])
        with age_at_admission(w, 3601):
            self.admit('past-listing-age', B, reserve=65)
        with age_at_admission(w, 3600):
            self.admit('at-listing-age', A, reserve=43)
        w.h.sql(f"DELETE FROM provisiond.offer_listings WHERE provider_account='{A}'")
        self.admit('absent-listing', B, reserve=65)
        assert w.request('GET', f'{PROVIDERS}/{A}/offers', tenant=t)['offers'] == []
        for key, offers in [('absent-offer', []), ('unsellable-offer', [dict(w.offer, sellable=False)])]:
            w.listing(A, offers)
            self.admit(key, B, reserve=65)
        w.listing(A, [w.offer])
        w.assign(t, A, False)
        self.admit('unassigned-a', B, reserve=65)
        w.assign(t, tied, False)
        w.assign(t, B, False)
        self.refusal('none-eligible', 409, 'conflict', dict(reason='no_eligible_provider_account'), True)
        w.assign(t, A)
        self.admit('none-eligible', A, reserve=43)
        w.assign(t, B)
        w.stop_api()
        for table in ('offer_listings', 'provider_account_status', 'provider_accounts'):
            col = 'account' if table == 'provider_accounts' else 'provider_account'
            w.h.sql(f"DELETE FROM provisiond.{table} WHERE {col} IN ('{tied}','{unassigned}')")
        w.launch_api()

    def tail(self):
        w, t = self.w, self.tenant
        # A and B share a driver kind but their stored rates may be independent.
        w.descriptor_field(A, 'currency', 'EUR')
        w.listing(A, [dict(w.offer, currency='EUR')])
        euro = dict(w.rate, currency='EUR')
        w.h.sql(f"INSERT INTO provisiond.rates VALUES('EUR','{json.dumps(euro)}',true)")
        self.admit('both-priced', A, reserve=43)
        w.h.sql("UPDATE provisiond.rates SET available=false WHERE currency='EUR'")
        self.admit('one-priceable', B, reserve=65)
        assert {o['provider_account'] for o in w.request('GET', PROVIDERS, tenant=t)['offers']} == {B}
        w.request('GET', f'{PROVIDERS}/{A}/offers', tenant=t, status=503)
        w.h.sql("UPDATE provisiond.rates SET available=false WHERE currency='USD'")
        # A's rate refusal is distinguishable from the equally unpriceable B's channel refusal.
        w.h.sql(f"""INSERT INTO provisiond.channel_closures VALUES('{B}','orders',
            clock_timestamp()+interval '1 minute')""")
        for cap in (True, False):
            body = dict(self.body)
            checks = ['commitment_cap','balance'] if cap else ['balance']
            if not cap:
                del body['max_commitment_sats']
            before = self.snapshot()
            unnamed = self.submit(f'all-unpriceable-{cap}', body, 503)['error']
            named = self.submit(f'named-unpriceable-{cap}', dict(body, provider_account=A), 503)['error']
            assert unnamed == named and unnamed['kind'] == 'halted'
            assert unnamed['details']['gate'] == 'rate_unavailable'
            assert unnamed['details']['not_checked'] == [dict(check=c,because='rate_unavailable') for c in checks]
            assert self.snapshot() == before
        self.journey.check('rate_ranking', True, '', with_cap=True, without_cap=True)
        w.h.sql(f"DELETE FROM provisiond.channel_closures WHERE provider_account='{B}'")
        w.h.sql("UPDATE provisiond.rates SET available=true WHERE currency='USD'")
        w.descriptor_field(A, 'currency', 'USD')
        w.listing(A, [w.offer])

        # Earlier tail failures never move the create to a second eligible account.
        w.h.sql(f"""INSERT INTO provisiond.channel_closures VALUES('{A}','orders',
            clock_timestamp()+interval '1 minute')""")
        before = self.snapshot()
        error = self.submit('closed-channel', status=429)['error']
        assert error['kind'] == 'rate_limited' and self.snapshot() == before
        w.h.sql(f"DELETE FROM provisiond.channel_closures WHERE provider_account='{A}'")
        self.admit('closed-channel', A, reserve=43)
        w.h.sql(f"""INSERT INTO provisiond.provider_observations VALUES
            ('{A}',gen_random_uuid(),transaction_timestamp()-interval '1.5 seconds',transaction_timestamp())""")
        error = self.refusal('effective-runway-floor', 400, 'invalid_request',
                             dict(field='/runway_seconds', min_runway_seconds=8), False,
                             dict(self.body, runway_seconds=7))
        # WIR-29/30, PRV-36: both catalogue routes use the same account-local
        # observed visibility as WIR-17 admission.
        quotes = {quote['provider_account']: quote for quote in w.request('GET', PROVIDERS, tenant=t)['offers']}
        (quote,) = w.request('GET', f'{PROVIDERS}/{A}/offers', tenant=t)['offers']
        assert quotes[A] == quote
        floor = quote['min_runway_seconds']
        assert floor == error['details']['min_runway_seconds'], (quote, error)
        assert quotes[B]['min_runway_seconds'] == 7
        assert (quote['setup_fee_sats'], quote['first_unit_sats'], quote['recurring_price']['amount_sats']) == (20, 11, 11)
        # The runway plus wind-down rounds to one additional satoshi at this rate.
        self.admit('catalogue-effective-runway', A, body=dict(self.body, provider_account=A, runway_seconds=floor),
                   reserve=quote['setup_fee_sats'] + quote['first_unit_sats'] + 1)

    def bound(self, operation, requests, acceptances, status):
        w = self.w
        remote = w.external()
        events = [e for e in remote['events'] if e.get('command') == operation]
        detail = w.request('GET', f'/v1/operations/{operation}', tenant=self.tenant)
        assert detail['provider_account'] == A and detail['status'] == status
        assert purchase_counts(events) == (requests, acceptances)
        assert all(e.get('account') == A for e in events)
        for collection in ('resources', 'keys'):
            assert not any(row['account'] == B and (row.get('correlator') == operation
                           or row.get('owner') == operation) for row in remote[collection].values())
        self.journey.check('bound_' + status, True, '', account=A, operation=operation,
                           order_requests=requests, acceptances=acceptances, other_account_effects=0)
        return detail

    def lost(self, health):
        w = self.w
        key = 'lost-' + health
        op = self.admit(key, A, reserve=43)
        hold = w.h.root / 'provider' / 'hold-reconciliation'
        hold.touch()
        w.provider_control(mode='drop_reply')
        first = w.start_engine()
        w.wait_status(op, 'needs_reconciliation')
        assert any(e['stage'] == 'reply_dropped' and e.get('command') == op for e in w.external()['events'])
        w.stop_engine()
        reserve = pending(w, op)['commitment']
        assert reserve['state'] == 'open' and reserve['reserved_sats'] == 43
        w.health(A, health)
        proof(w, op, search='incomplete')
        w.provider_control(mode='normal')
        second = w.start_engine()
        hold.unlink()
        assert first.poll() is not None and second.poll() is None
        # The second of these sweeps began after the provider's reads were released.
        checkpoint = len(w.events('engine', 'resolution_sweep_complete'))
        eventually(lambda: len(w.events('engine', 'resolution_sweep_complete')) >= checkpoint + 2)
        assert pending(w, op)['commitment'] == reserve
        assert self.submit(key)['id'] == op
        self.bound(op, 1, 1, 'needs_reconciliation')
        remote = w.external()['events']
        external = next(e['resource'] for e in remote
                        if e['stage'] == 'resource_created' and e['command'] == op)
        operator(w, f'/v1/operations/{op}/actions/resolve',
                 dict(resolution='observed', external_id=external, operator_ref='fixture-observed'),
                 'resolve-' + key)
        resolved = self.bound(op, 1, 1, 'succeeded')
        (machine,) = snapshot(w, op)['machines']
        assert resolved['id'] == op and machine['provider_account'] == A
        assert w.request('GET', MACHINES + '/' + machine['id'], tenant=self.tenant)['provider_account'] == A
        w.health(A, 'healthy')
        delete = deletion(w, self.tenant, machine['id'], 'delete-' + key)
        w.wait_status(delete, 'succeeded')
        w.stop_engine()

    def reject_and_retry(self, target):
        w = self.w
        key = 'reject-then-' + target
        before = w.request('GET', '/v1/balance', tenant=self.tenant)['available_sats']
        initial = self.admit(key, A, reserve=43)
        w.provider_control(mode='reject_order')
        w.start_engine()
        w.wait_status(initial, 'failed')
        w.stop_engine()
        self.bound(initial, 1, 0, 'failed')
        commit = snapshot(w, initial)['commitment']
        assert commit['state'] == 'closed' and commit['reserved_sats'] == 0
        assert w.request('GET', '/v1/balance', tenant=self.tenant)['available_sats'] == before
        if target == B:
            w.health(A, 'credentials_rejected')
        fresh = self.admit('fresh-' + target, target, reserve=65 if target == B else 43)
        w.provider_control(mode='normal')
        w.start_engine()
        w.wait_status(fresh, 'succeeded')
        (machine,) = snapshot(w, fresh)['machines']
        assert machine['provider_account'] == target
        delete = deletion(w, self.tenant, machine['id'], 'delete-fresh-' + target)
        w.wait_status(delete, 'succeeded')
        w.stop_engine()
        w.health(A, 'healthy')

    def terminate(self):
        w = self.w
        op = self.admit('queued-termination', A, reserve=43)
        # API-63: recording the account settles a create still waiting for its first pass (OPS-15).
        operator(w, f'/v1/provider-accounts/{A}/actions/record-status',
                 dict(status='terminated', observed_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                      operator_ref='selection-terminated'), 'selection-terminated')
        w.start_engine()
        w.wait_status(op, 'failed')
        detail = self.bound(op, 0, 0, 'failed')
        assert detail['error']['kind'] == 'conflict'
        assert detail['error']['details']['reason'] == 'account_terminated'
        commit = snapshot(w, op)['commitment']
        assert commit['state'] == 'closed' and commit['reserved_sats'] == 0
        w.stop_engine()
