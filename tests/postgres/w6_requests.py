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
        change = json.dumps(dict(changes, capabilities=[*capabilities, *COMMON]))
        self.w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{change}' WHERE account='{self.account}'")
        self.w.restart_api()

    def list(self, *offers, age=0):
        self.w.h.sql(f"""DELETE FROM provisiond.offer_listings WHERE provider_account='{self.account}';
            INSERT INTO provisiond.offer_listings VALUES('{self.account}','{json.dumps(offers)}',clock_timestamp()-interval '{age} seconds')""")

    def health(self, status):
        self.w.h.sql(f"UPDATE provisiond.provider_account_status SET status='{status}' WHERE provider_account='{self.account}'")

    def create(self, offer, status=202, **changes):
        self.number += 1
        body = dict(self.w.create_body(self.tenant), offer=offer, max_commitment_sats=1000, **changes)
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


def offer_kinds(w):
    """CNF-19. The simulator's own ordering flag is permissive throughout."""
    sale = Sale(w, 'offer-kinds')
    assert w.h.sql("SELECT bool_and((descriptor->>'allow_orders')::boolean) FROM provisiond.provider_accounts") == 't'
    virtual, metal = w.offer, dict(w.offer, id='test-metal', kind='bare_metal')
    missing = lambda kind: dict(provider_account=sale.account, capability='provision_' + kind)
    w.provider_control(offers={sale.account: [virtual, metal]})
    admitted = {}
    for own, other in ((virtual, metal), (metal, virtual)):
        sale.declare('provision_' + own['kind'])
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


REQUESTS = dict(w6_busy_tenant=busy_tenant, w6_offer_kinds=offer_kinds, w6_sale_terms=sale_terms, w6_running_create=running_create)
