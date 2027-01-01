"""API-7 step 5d, DOM-10, OPS-23/30/43, PRV-13/31: the creates that are refused before any provider mutation,
and a create at work that no sweep takes over."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Event
from time import sleep

from harness import eventually
from w4_regressions import funded
from w5 import events, external, snapshot
from w6_subjects import settings
from workflow import http

COMMON = ['list_offers', 'delete_machine']
UNPRICED = ('commitment_cap', 'balance')
WRITES = ('operations', 'commitments', 'idempotency_records', 'resource_exclusions', 'ledger_entries')


class Sale:
    """One tenant's creates, and what its account declares and lists. The engine runs only in `claimed`."""

    def __init__(self, w, name):
        self.w, self.tenant = w, funded(w, name, 2000)
        self.account, self.number = self.tenant['account'], 0

    def declare(self, *capabilities, **changes):
        change = json.dumps(dict(dict(capabilities=[*capabilities, *COMMON]), **changes))
        self.w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{change}' WHERE account='{self.account}'")
        self.w.restart_api()

    def list(self, *offers, age=0):
        self.w.h.sql(f"""DELETE FROM provisiond.offer_listings WHERE provider_account='{self.account}';
            INSERT INTO provisiond.offer_listings VALUES('{self.account}','{json.dumps(offers)}',clock_timestamp()-interval '{age} seconds')""")

    def health(self, status):
        self.w.h.sql(f"UPDATE provisiond.provider_account_status SET status='{status}' WHERE provider_account='{self.account}'")

    def create(self, offer, status=202, **changes):
        self.number += 1
        body = {**self.w.create_body(self.tenant), 'offer': offer, 'max_commitment_sats': 1000, **changes}
        if offer == 'test-metal':
            deadline = datetime.now(timezone.utc) + timedelta(hours=2)
            body['ready_by'] = deadline.strftime('%Y-%m-%dT%H:%M:%SZ')
        return self.w.request('POST', '/v1/machines', body, self.tenant, f'sale-{self.account}-{self.number}', status=status)

    def refused(self, offer, status, kind, *refusals, **details):
        """The refusal, which wrote nothing and asked the provider for nothing."""
        written = lambda: [self.w.h.sql(f'SELECT count(*) FROM provisiond.{table}') for table in WRITES] + [len(self.w.external()['events'])]
        before = written()
        error = self.create(offer, status)['error']
        assert written() == before, ('no write and no provider call', offer, error)
        assert error['kind'] == kind, error
        if refusals:
            shown = [e['details'].get('reason') for e in error['details']['refusals']]
            assert shown == list(refusals), error
            because = [r for r, name in (('provider_account_not_healthy', 'state'), ('offer_not_sellable', 'offer_not_sellable')) if name in refusals]
            assert error['details']['not_checked'] == [dict(check=c, because=b) for c in UNPRICED for b in because], error
        else:
            assert error['details'] == details, error
        return error

    def claimed(self, op, status, kind=None, beside=(), **details):
        """The queued create reaches this end, and those beside it succeed. Returns the paths that the provider was
        asked for it."""
        w = self.w
        w.start_engine()
        w.wait_status(op, status)
        for other in beside:
            w.wait_status(other, 'succeeded')
        w.stop_engine()
        state = snapshot(w, op)
        if kind:
            error = state['operation']['error']
            assert error['kind'] == kind and {k: error['details'].get(k) for k in details} == details, error
            # LDG-39: a refusal before any mutation gives everything back.
            assert (state['commitment']['state'], state['commitment']['reserved_sats']) == ('closed', 0), state
            assert not state['exclusions'] and not state['ledger'] and not state['machines'], state
        return [e['path'] for e in external(w, op) if 'path' in e]


def replica(w):
    """Another instance of the service, on a port of its own."""
    from workflow import LOOPBACK
    w.h.release_port(w.h.ports[8])
    return w.start('api', dict(PROVISIOND_API_LISTEN=f'{LOOPBACK}:{w.h.ports[8]}', PROVISIOND_RAIL_SIMULATOR=f'{LOOPBACK}:{w.h.ports[6]}',
                               PROVISIOND_LOCAL_PARAMETERS=str(w.parameters), PROVISIOND_TEST_CONTROL=str(w.control)))


def offer_kinds(w):
    """CNF-19. The simulator's own ordering flag is permissive throughout."""
    sale = Sale(w, 'offer-kinds')
    assert w.h.sql("SELECT bool_and((descriptor->>'allow_orders')::boolean) FROM provisiond.provider_accounts") == 't'
    virtual, metal = w.offer, dict(w.offer, id='test-metal', kind='bare_metal', min_ready_seconds=3600)
    missing = lambda kind: dict(provider_account=sale.account, capability='provision_' + kind)
    w.provider_control(offers={sale.account: [virtual, metal]})
    admitted = {}
    for own, other in ((virtual, metal), (metal, virtual)):
        sale.declare('provision_' + own['kind'])
        sale.list(virtual, metal)
        # D-223: a caller that pays first sees only what the account can order, on both routes.
        # CNF-393: each answer states the database's time, also without an offer. The database runs an hour ahead here.
        wire_time = w.h.sql("SELECT pg_get_functiondef('provisiond.wire_time(timestamptz)'::regprocedure)")
        assert wire_time.count('to_char(t ') == 1, wire_time
        w.h.sql(wire_time.replace('to_char(t ', "to_char((t+interval '1 hour') "))
        clock = lambda: w.h.sql('SELECT provisiond.wire_time(clock_timestamp())')
        for route in ('/v1/providers', f'/v1/providers/{sale.account}/offers'):
            for query, ids in (('', [own['id']] if own is virtual else []), ('?include_kinds=bare_metal', [own['id']])):
                before, answer, after = clock(), w.request('GET', route + query, tenant=sale.tenant), clock()
                assert [o['id'] for o in answer['offers'] if o['provider_account'] == sale.account] == ids, (route, answer)
                assert before <= answer['now'] <= after, (before, answer['now'], after)
        w.h.sql(wire_time)
        # Before the tail, whatever the listing's age and the account's state.
        for age, health in ((0, 'healthy'), (7200, 'healthy'), (0, 'account_unreachable')):
            sale.list(virtual, metal, age=age)
            sale.health(health)
            sale.refused(other['id'], 501, 'unsupported', **missing(other['kind']))
        sale.health('healthy')
        sale.list(virtual, metal, age=7200)
        assert sale.refused(own['id'], 502, 'provider')['retryable'] is True, 'the stale listing is the only refusal left'
        sale.list(virtual, metal)
        admitted[own['kind']] = sale.create(own['id'])['id']
        kept = w.h.sql(f"SELECT request_summary#>>'{{offer,machine_kind}}' FROM provisiond.operations WHERE id='{admitted[own['kind']]}'")
        assert kept == own['kind']
    # The present declaration has bare_metal alone. The other create meets it at its claim, by the kind it kept.
    assert sale.claimed(admitted['virtual'], 'failed', 'unsupported', beside=[admitted['bare_metal']], **missing('virtual')) == []
    assert [e['stage'] for e in external(w, admitted['bare_metal'])].count('accepted') == 1
    # CNF-20, PRV-2: a deletion that the account does not declare is no operation either. The machine is still read.
    machine = snapshot(w, admitted['bare_metal'])['machines'][0]['id']
    sale.declare(capabilities=['list_offers'])
    error = w.request('POST', f'/v1/machines/{machine}/actions/delete', dict(acknowledge_destruction=True), sale.tenant, 'offer-kinds-delete', status=501)['error']
    assert error['kind'] == 'unsupported' and w.request('GET', f'/v1/machines/{machine}', tenant=sale.tenant)['id'] == machine, error

    # An offer that no listing has: no capability is guessed, not even with neither declared.
    for declared in ((), ('provision_virtual', 'provision_bare_metal')):
        sale.declare(*declared)
        for listing in ('without it', 'none'):
            sale.list(virtual, metal)
            if listing == 'none':
                w.h.sql(f"DELETE FROM provisiond.offer_listings WHERE provider_account='{sale.account}'")
            sale.refused('test-absent', 400, 'invalid_request', 'offer_not_sellable')
            sale.health('account_unreachable')
            sale.refused('test-absent', 409, 'conflict', 'state', 'offer_not_sellable')
            sale.health('healthy')

    # What the claim reads: its own record first, and then the provider's present listing.
    sale.declare('provision_virtual', 'provision_bare_metal', offer_is_resource=True)
    sale.list(virtual, metal)
    # OPS-53: a virtual offer refuses a dedicated readiness deadline at admission.
    before = w.h.sql('SELECT count(*) FROM provisiond.commitments'), len(w.external()['events'])
    deadline = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
    error = sale.create(virtual['id'], 400, ready_by=deadline)['error']
    assert (error['kind'], error['details'].get('field')) == ('invalid_request', '/ready_by'), error
    assert (w.h.sql('SELECT count(*) FROM provisiond.commitments'), len(w.external()['events'])) == before
    kind = "request_summary=jsonb_set(request_summary,'{offer,machine_kind}','%s')"
    for change in ("request_summary=request_summary#-'{offer,machine_kind}'", kind % '"cluster"', kind % 'null'):
        op = sale.create('test-small')['id']
        w.h.sql(f"UPDATE provisiond.operations SET {change} WHERE id='{op}'")
        assert sale.claimed(op, 'failed', 'conflict', reason='incomplete_record') == [], change
    for live in ([dict(virtual, kind='bare_metal', recurring_price='900.00'), metal], [metal]):
        op = sale.create('test-small')['id']
        assert snapshot(w, op)['exclusions'], 'the offer is one resource'
        w.provider_control(offers={sale.account: live})
        asked = sale.claimed(op, 'failed', 'invalid_request', reason='offer_not_sellable')
        assert set(asked) == {'/offers'}, asked
    w.h.event('offer_kinds_observed', creates=sale.number)


def ordering_off(w):
    """CNF-55, DOM-16, API-7 step 5d, OPS-43 step 3: neither the account's opt-in nor the caller's word buys alone. First
    with an offer that is one machine, then with an hourly product of a catalogue. The provider would sell both."""
    sale = Sale(w, 'ordering-off')
    hourly = dict(w.offer, setup_fee='0.00')
    off = dict(provider_account=sale.account, capability='provision_virtual')
    bought = lambda: (sum(e['stage'] == 'request_received' and e['path'] == '/order' for e in w.external()['events']), len(w.external()['resources']))
    listed = lambda: next(p for p in w.request('GET', '/v1/providers', tenant=sale.tenant)['providers'] if p['account'] == sale.account)['capabilities']
    kept = lambda op: w.h.sql(f"SELECT request_summary#>>'{{offer,machine_kind}}' FROM provisiond.operations WHERE id='{op}'")

    def allow(orders):
        """A restart in which only this flag has another value."""
        w.h.sql(f"""UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(descriptor,'{{allow_orders}}','{json.dumps(orders)}')
            WHERE account='{sale.account}'""")
        w.restart_api()
        assert ('provision_virtual' in listed()) == orders, listed()

    for resource, offer in ((True, w.offer), (False, hourly)):
        sale.declare('provision_virtual', offer_is_resource=resource)
        sale.list(offer)
        w.provider_control(offers={sale.account: [offer]})
        before = bought()
        for given in ({}, dict(acknowledge_purchase=False)):
            body = {k: v for k, v in w.create_body(sale.tenant).items() if k != 'acknowledge_purchase'} | given
            counted = [w.h.sql(f'SELECT count(*) FROM provisiond.{table}') for table in WRITES], w.external()['events']
            error = w.request('POST', '/v1/machines', body, sale.tenant, f'unacknowledged-{resource}-{len(given)}', status=400)['error']
            assert (error['kind'], error['details'], error['retryable']) == ('invalid_request', dict(field='/acknowledge_purchase'), False), error
            assert counted == ([w.h.sql(f'SELECT count(*) FROM provisiond.{table}') for table in WRITES], w.external()['events'])
        op = sale.create(offer['id'])['id']
        assert '/order' in sale.claimed(op, 'succeeded') and kept(op) == 'virtual'
        after = bought()
        assert [now - then for now, then in zip(after, before)] == [1, 1], 'one order, and one machine that costs money'

        # Admitted while both allowed it, and claimed when one does not.
        body, key = dict(w.create_body(sale.tenant), max_commitment_sats=1000), f'admitted-{resource}'
        admitted = w.request('POST', '/v1/machines', body, sale.tenant, key, status=202)
        assert len(snapshot(w, admitted['id'])['exclusions']) == resource
        allow(False)
        for age, price in ((0, None), (7200, None), (0, '900.00')):  # The last one costs more than the tenant has.
            sale.list(dict(offer, recurring_price=price or offer['recurring_price']), age=age)
            assert sale.refused(offer['id'], 501, 'unsupported', **off)['retryable'] is False
        sale.list(offer)
        assert w.request('POST', '/v1/machines', body, sale.tenant, key, status=202)['id'] == admitted['id'], 'the stored result'
        assert sale.claimed(admitted['id'], 'failed', 'unsupported', **off) == []
        w.operation_reads(sale.tenant, admitted['id'], 'unsupported', details=off)
        allow(True)
        op = sale.create(offer['id'])['id']
        w.h.sql(f"UPDATE provisiond.operations SET request=request-'acknowledge_purchase' WHERE id='{op}'")
        assert sale.claimed(op, 'failed', 'invalid_request', field='/acknowledge_purchase') == []
        w.operation_reads(sale.tenant, op, 'invalid_request', details=dict(field='/acknowledge_purchase'))
        assert bought() == after, 'no order and no machine more'
    w.h.event('ordering_off_observed', creates=sale.number, orders=bought()[0])


def sale_terms(w):
    """CNF-166, PRV-13/31, LDG-33: the cancellation bound that an offer must have before it is sold."""
    from w6 import operation_state
    sale = Sale(w, 'sale-terms')
    day = lambda n: (datetime.now(timezone.utc) + timedelta(days=n)).strftime('%Y-%m-%d')
    listed = lambda: [o['id'] for o in w.request('GET', f'/v1/providers/{sale.account}/offers', tenant=sale.tenant)['offers']]
    withheld = ((None, None), (day(3), None), (day(0), day(3)), (None, day(3)))
    for declared, reported in withheld:
        sale.declare('provision_virtual', cancellation_bound=declared)
        sale.list(dict(w.offer, cancellation_bound=reported))
        w.provider_control(offers={sale.account: [dict(w.offer, cancellation_bound=reported)]})
        assert listed() == [], (declared, reported)
        sale.refused('test-small', 400, 'invalid_request', 'offer_not_sellable')
    sale.refused('never-listed', 400, 'invalid_request', 'offer_not_sellable')
    # Without a cap in the request, only the balance is left unchecked.
    body = {k: v for k, v in dict(w.create_body(sale.tenant), offer='never-listed').items() if k != 'max_commitment_sats'}
    error = w.request('POST', '/v1/machines', body, sale.tenant, 'sale-without-a-cap', status=400)['error']
    assert error['details']['not_checked'] == [dict(check='balance', because='offer_not_sellable')], error

    # Bounds of today and before are sold alike: nothing is reserved for a date that has come.
    reserves = {}
    for declared in (day(0), day(-3)):
        sale.declare('provision_virtual', cancellation_bound=declared)
        sale.list(w.offer)
        w.provider_control(offers={sale.account: [w.offer]})
        assert listed() == ['test-small']
        op = sale.create('test-small')['id']
        reserves[op] = snapshot(w, op)['commitment']['reserved_sats']
    assert len(set(reserves.values())) == 1, reserves
    # LDG-33: the machine's own date is read after its order, and here a shorter one later. What is protected
    # is the same before and after, for each bound, and the commitment stays as it is.
    settings(w, rederivation=1)
    (w.control / 'hold-meter').touch()
    engine = w.start_engine()
    for op in reserves:
        w.wait_status(op, 'succeeded')
    eventually(lambda: events(engine, 'test_held'))
    ids = {op: operation_state(w, op)['machine']['id'] for op in reserves}
    derived = lambda op: w.h.sql(f"SELECT runway_derived_at FROM provisiond.machines WHERE id='{ids[op]}'")
    facts = lambda op: (lambda s: (s['machine']['protected_sats'], s['machine']['runway_until'],
                                   [(c['id'], c['reserved_sats'], c['version']) for c in s['commitments']]))(operation_state(w, op))
    before = {op: facts(op) for op in reserves}
    for op in reserves:
        assert operation_state(w, op)['machine']['earliest_cancellation_date'][:10] == day(0)
        then = derived(op)
        w.h.sql(f"UPDATE provisiond.machines SET earliest_cancellation_date='{day(-30)}' WHERE id='{ids[op]}'")
        for _ in range(2):  # The second derivation began after the change.
            eventually(lambda: derived(op) != then)
            then = derived(op)
        assert facts(op) == before[op], (facts(op), before[op])
    assert len({protected for protected, _, _ in before.values()}) == 1 and None not in {f[0] for f in before.values()}, before
    w.stop_engine()
    w.h.event('sale_terms_observed', withheld=len(withheld), reserves=list(reserves.values()))


def throttled(w):
    """CNF-377, PRV-44, WIR-30: a limit that slows the traffic and costs nothing more is declared, and told before a purchase."""
    sale = Sale(w, 'throttled')
    limit = lambda gb: dict(throttled_no_overage_gb=gb)
    dated = dict(offer=w.offer['id'], billed_overage=False, post_pay_traffic=False, reference='fixture-notes',
                 observed_on=datetime.now(timezone.utc).strftime('%Y-%m-%d'), **limit(500))
    offers = lambda: w.request('GET', f'/v1/providers/{sale.account}/offers', tenant=sale.tenant)['offers']
    told = 'Traffic above 500 GB is throttled. Exceeding it adds no traffic overage charge.'
    cases = [('the account', limit(500), None, limit(500), told), ('the offer', None, limit(500), limit(500), told),
             ('unlimited', None, 'unlimited', 'unlimited', None),
             *((f'{gb} of the offer', None, limit(gb), None, None) for gb in (0, -1, 1.5))]
    for name, declared, reported, bound, text in cases:
        sale.declare('provision_virtual', traffic_bound={w.offer['id']: declared}, traffic_evidence=[dated])
        sale.list(dict(w.offer, traffic_bound=reported))
        shown = [(o['traffic_bound'], o['traffic_disclosure']) for o in offers()]
        assert shown == ([(bound, text)] if bound else []), (name, shown)
        if bound is None:
            sale.refused(w.offer['id'], 400, 'invalid_request', 'offer_not_sellable')
    # The service does not start on an account that declares no such limit.
    for gb in (0, -1, 1.5):
        change = json.dumps(dict(traffic_bound={w.offer['id']: limit(gb)}))
        w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{change}' WHERE account='{sale.account}'")
        other = replica(w)
        eventually(lambda: other.poll() is not None or 'api_listening' in other.log.read_text())
        assert other.poll() == 1 and 'invalid traffic bound declaration' in other.error.read_text(), ('PRV-44: a limit was accepted', gb)
    sale.declare('provision_virtual', traffic_bound={w.offer['id']: limit(500)}, traffic_evidence=[dated])
    sale.list(dict(w.offer, traffic_bound=None))
    assert snapshot(w, sale.create(w.offer['id'])['id'])['operation']['status'] == 'queued'
    w.h.event('throttle_observed', limits=[case[0] for case in cases])


def one_in_flight(w):
    """CNF-343, PRV-42, STO-27: two tenants and two replicas want one machine, and one of them gets the order."""
    from w6 import proof
    from w6_startup import record_status
    h, guard = w.h, 'SELECT status FROM provisiond.provider_account_status WHERE provider_account=$1 FOR UPDATE'
    w.stop_engine()
    h.sql("UPDATE provisiond.provider_account_status SET status='account_unreachable' WHERE provider_account='sim-b'")
    sales = Sale(w, 'one-machine-a'), Sale(w, 'one-machine-b')
    assert [s.account for s in sales] == ['sim-a', 'sim-a']
    w.provider_control(offers={'sim-a': [w.offer]})
    ports, second = (h.ports[4], h.ports[8]), None

    def serve(**changes):
        """Both replicas read the account's declaration as they start."""
        nonlocal second
        if second:
            second.terminate()
            second.wait(timeout=5)
        sales[0].declare('provision_virtual', **changes)
        second = replica(w)
        eventually(lambda: 'api_listening' in second.log.read_text())

    held = lambda: [h.sql(f"""SELECT count(*) FROM provisiond.{table} WHERE {'scope_id' if table == 'idempotency_records' else 'tenant_id'}
        IN ('{sales[0].tenant['tenant_id']}','{sales[1].tenant['tenant_id']}')""") for table in ('operations', 'commitments', 'idempotency_records', 'ledger_entries')]
    claims = lambda: h.sql("SELECT operation_id FROM provisiond.resource_exclusions").splitlines()
    number = 0

    def create(sale, port):
        nonlocal number
        number += 1
        request = dict(w.create_body(sale.tenant), max_commitment_sats=1000), sale.tenant['spending_token'], f'one-machine-{number}'
        # A busy store decides nothing (`overloaded`, or a lock not had in time), and the same request is sent again.
        return eventually(lambda: (lambda r: None if r[0] >= 500 and r[1]['error']['retryable'] else r)(http(port, 'POST', '/v1/machines', *request)))

    def together(*askers, meanwhile=lambda: None):
        """One create of each tenant, on a replica each. All have read the open offer before any asks for the account."""
        sales[0].list(w.offer)
        gates = [h.proxy.arm(guard, 'send') for _ in askers]
        with ThreadPoolExecutor(2) as pool:
            asked = [pool.submit(create, *pair) for pair in askers]
            try:
                assert len({gate.wait()['pid'] for gate in gates}) == len(askers) and not any(f.done() for f in asked)
                meanwhile()
            finally:
                for gate in gates:
                    gate.release()
            return [f.result(timeout=8) for f in asked]

    def lost(reply):
        code, body, headers = reply
        assert (code, body['error']['kind'], body['error']['retryable'], body['error']['details']) == (409, 'conflict', False, {'reason': 'state'}), reply
        assert 'Retry-After' not in headers, headers

    def still_closed(winner):
        for sale in sales:
            for port in ports:
                before = held()
                sale.list(w.offer)
                lost(create(sale, port))
                assert held() == before and claims() == [winner]

    serve(offer_is_resource=True)
    before = held()
    replies = together(*zip(sales, ports))
    assert sorted(r[0] for r in replies) == [202, 409], replies
    lost(next(r for r in replies if r[0] == 409))
    winner = next(r for r in replies if r[0] == 202)[1]['id']
    assert claims() == [winner] and [int(now) - int(then) for now, then in zip(held(), before)] == [1, 1, 1, 0], (before, held())
    # The engine dies after the commit of step 8 and before the order. Its successor cannot tell the outcome.
    proof(w, winner, search='incomplete')
    hold = w.control / 'hold-step-9'
    hold.touch()
    engine = w.start_engine()
    eventually(lambda: [e for e in events(engine, 'dispatch_step_held') if e['operation'] == winner])
    assert h.sql(f"SELECT about_to_order_at IS NOT NULL FROM provisiond.operations WHERE id='{winner}'") == 't'
    still_closed(winner)
    engine.kill()
    engine.wait(timeout=5)
    w.stop_engine()
    hold.unlink()
    still_closed(winner)
    engine = w.start_engine()
    w.wait_status(winner, 'needs_reconciliation')
    eventually(lambda: [e for e in events(engine, 'resolution_search') if e['operation'] == winner])
    still_closed(winner)
    # OPS-33: a complete search that finds no order settles it, once the declared minute is over.
    proof(w, winner, search='empty')
    h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '61 seconds' WHERE id='{winner}'")
    w.wait_status(winner, 'failed')
    w.stop_engine()
    assert snapshot(w, winner)['operation']['resolution'] == 'absent' and not claims()
    sales[1].list(w.offer)
    code, after, _ = create(sales[1], ports[1])
    assert code == 202 and claims() == [after['id']], after
    w.start_engine()
    w.wait_status(after['id'], 'succeeded')
    w.stop_engine()
    assert not claims()
    # A product of a catalogue is sold to both at once, and nothing is claimed for it.
    serve(offer_is_resource=False)
    replies = together(*zip(sales, ports))
    assert [r[0] for r in replies] == [202, 202] and not claims(), ('PRV-42: a catalogue has no claim', replies, claims())
    # API-63: the account ends, on one replica, after a newcomer's create on the other has read it healthy.
    newcomer = Sale(w, 'one-machine-c')
    owned = lambda: h.sql(f"SELECT count(*) FROM provisiond.operations WHERE tenant_id='{newcomer.tenant['tenant_id']}'")
    (reply,) = together((newcomer, ports[1]), meanwhile=lambda: record_status(w, 'sim-a', 'terminated', 'one-machine-account'))
    assert reply[0] == 409, ('API-63', reply)
    ((refusal,), error) = reply[1]['error']['details']['refusals'], reply[1]['error']
    assert (refusal['kind'], refusal['details'], refusal['retryable'], error['retryable']) == ('conflict', {'reason': 'state'}, False, False), error
    assert owned() == '0' and h.sql("SELECT status FROM provisiond.provider_account_status WHERE provider_account='sim-a'") == 'terminated'
    second.terminate()
    second.wait(timeout=5)
    w.h.event('one_create_in_flight_observed', winner=winner, after=after['id'], requests=number)


def running_create(w):
    """CNF-86, OPS-30: the resource of a create at work exists, and complete passes and sweeps leave it alone."""
    tenant = funded(w, 'running-create')
    hold = w.h.root / 'provider/hold-after-create'
    hold.touch()
    # The order's own call may take long, so that several passes end within it.
    w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{"call_seconds":8}'""")
    w.restart_api()
    op = w.request('POST', '/v1/machines', dict(w.create_body(tenant), runway_seconds=7200), tenant, 'running-create', status=202)['id']
    engine = w.start_engine()
    try:
        resource = eventually(lambda: [e for e in external(w, op) if e['stage'] == 'resource_created'])[0]['value']
        ended = lambda: (len([e for e in events(engine, 'account_pass_complete') if e['provider_account'] == tenant['account'] and e['complete']]),
                         len(events(engine, 'resolution_sweep_complete')))
        begun = ended()
        eventually(lambda: all(now >= then + 3 for now, then in zip(ended(), begun)))
        seen = [e for e in events(engine, 'unrecorded_provider_resource') if e['external_id'] == resource['external_id']]
        state = snapshot(w, op)
        assert state['operation']['status'] == 'running' and state['operation']['yielded_at'] is None, state['operation']
        assert resource['correlator'] == op and not state['machines'] and not state['ledger'], state
        assert all(e['auto_attached'] is False for e in seen), seen
        assert not [e for e in events(engine, 'resolution_search') if e['operation'] == op]
    finally:
        hold.unlink()
    # Its own execution attaches it.
    w.wait_status(op, 'succeeded')
    w.stop_engine()
    assert [m['external_id'] for m in snapshot(w, op)['machines']] == [resource['external_id']]


def busy_tenant(w):
    """CNF-97, LDG-10/35/62: creates, extensions, deletes, payments and the meter work on one tenant's money at once,
    and each asks for more than there is. No committed state shows a negative balance or a negative rest."""
    from w6_extension import priced
    # A machine costs eleven satoshis a second, so what is reserved is spent while the others still ask.
    with priced(w, price='36.00'):
        tenant = funded(w, 'busy-tenant', 3000)
        token, port, stop = tenant['spending_token'], w.h.ports[4], Event()
        seen, samples, own = Counter(), [], f"tenant_id='{tenant['tenant_id']}'"
        machines = lambda: w.h.sql(f"SELECT id FROM provisiond.machines WHERE {own} AND state='running' ORDER BY created_at").splitlines()
        # Both figures of one snapshot, as the store has them and not as the API derives them.
        rest = f"""SELECT COALESCE((SELECT balance_after FROM provisiond.ledger_entries WHERE {own} ORDER BY seq DESC LIMIT 1),0),
            (SELECT COALESCE(sum(reserved_sats),0) FROM provisiond.commitments WHERE {own} AND state='open')"""

        def ask(name, number, path, body):
            # The pools are as busy as the money: an `overloaded` request is sent again until it is decided.
            def decided():
                code, reply, _ = http(port, 'POST', path, body, token, f'busy-{name}-{number}')
                return code if code < 400 else (lambda kind: None if kind == 'overloaded' else kind)(reply['error']['kind'])
            seen[name, eventually(decided, 30)] += 1

        def creates(worker):
            for number in range(12):
                ask('create', f'{worker}-{number}', '/v1/machines', dict(w.create_body(tenant), runway_seconds=20, max_commitment_sats=100_000))

        def extends(worker):
            for number in range(40):
                for machine in machines()[worker::2]:
                    ask('extend', f'{number}-{machine}', f'/v1/machines/{machine}/actions/extend-runway', dict(additional_seconds=15))
                sleep(0.1)

        def deletes():
            for number in range(5):
                for machine in machines()[:1]:
                    ask('delete', f'{number}-{machine}', f'/v1/machines/{machine}/actions/delete', dict(acknowledge_destruction=True))
                sleep(1)

        def served(method, path, body=None, key=None):
            return eventually(lambda: (lambda reply: reply[1] if reply[0] < 400 else None)(http(port, method, path, body, token, key)))

        def pays():
            for number in range(4):
                deposit = served('POST', '/v1/deposits', dict(amount_sats=300), f'busy-deposit-{number}')
                settled = w.h.sql('SELECT provisiond.wire_time(clock_timestamp())')
                w.settlement(dict(rail='onchain', destination=deposit['onchain']['address'], txid=f'{number + 1:064x}', vout=0,
                                  confirmations=2, amount_sats=300, settled_at=settled))
                eventually(lambda: served('GET', '/v1/deposits/' + deposit['id'])['credited_sats'] == 300)

        def watches():
            while not stop.is_set():
                balance, reserved = map(int, w.h.sql(rest).split('|'))
                shown = served('GET', '/v1/balance')
                samples.append((balance, reserved, shown['balance_sats'], shown['available_sats']))

        w.start_engine()
        with ThreadPoolExecutor(8) as pool:
            watching = pool.submit(watches)
            work = [pool.submit(f, *a) for f, *a in ((creates, 0), (creates, 1), (extends, 0), (extends, 1), (deletes,), (pays,))]
            try:
                [job.result(timeout=90) for job in work]
            finally:
                stop.set()
            watching.result(timeout=30)
        w.stop_engine()
        kinds = Counter(w.h.sql(f"SELECT kind FROM provisiond.ledger_entries WHERE {own}").splitlines())
        low = min(balance - reserved for balance, reserved, _, _ in samples)
        assert len(samples) >= 20 and low >= 0 and min(s[0] for s in samples) >= 0, ('LDG-10', low, samples)
        assert all(seen[key] for key in (('create', 202), ('create', 'insufficient_balance'), ('extend', 200), ('extend', 'insufficient_balance'), ('delete', 202))), seen
        assert not [key for key in seen if key[1] == 'internal'], seen
        assert kinds['topup'] == 5 and kinds['usage_debit'] >= 20 and kinds['first_unit_debit'] >= 5, kinds
        assert all(shown >= 0 and available >= 0 for _, _, shown, available in samples), samples
        # Every step of the ledger, and not only what a sample met.
        steps = json.loads(w.h.sql(f"SELECT jsonb_agg(jsonb_build_array(amount_sats,balance_after) ORDER BY seq) FROM provisiond.ledger_entries WHERE {own}"))
        balance = 0
        for amount, after in steps:
            balance += amount
            assert balance == after >= 0, (steps, amount, after)
        w.h.event('busy_tenant_observed', requests={f'{name} {kind}': n for (name, kind), n in seen.items()}, entries=dict(kinds),
                  samples=len(samples), least_rest=low)


REQUESTS = dict(w6_throttled=throttled, w6_one_in_flight=one_in_flight, w6_busy_tenant=busy_tenant, w6_offer_kinds=offer_kinds, w6_ordering_off=ordering_off, w6_sale_terms=sale_terms, w6_running_create=running_create)
