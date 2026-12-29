"""STO-55 (pvr-x13z): each pool sets aside a checkout for every periodic component.

The engine's write pool holds its workers' checkouts plus one for the reconciliation loop; each
API replica's read and write pools hold the stated request concurrency plus one each for
housekeeping and the funding watcher. These cases hold checkouts with the harness's transport
gates and the core probe's existing commands, then observe the real components through the
statements the proxy saw, the rows they changed and the lines the processes printed.
"""
import concurrent.futures
import json
import time
import uuid
from harness import eventually
from workflow import BALANCE_READ, http, trace_events
from core import core_probe
from w4_regressions import funded
from w4_round2 import api_events

DEPOSIT_WRITE = 'INSERT INTO provisiond.deposits('
CREDIT_WRITE = 'INSERT INTO provisiond.payments('
HOUSEKEEPING_WRITE = "DELETE FROM provisiond.tenants WHERE id=$1 AND status='pending'"
HOUSEKEEPING_FREEZE_READ = "SELECT jsonb_build_object('legacy'"
HOUSEKEEPING_PROBE_READ = 'SELECT to_json(EXISTS(SELECT 1 FROM provisiond.enrolments'
FUNDING_READ = 'h.solvency_halt'
RECONCILIATION_FIRST = "mutation_wait_ended_at IS NULL ORDER BY tenant_id,id"


def within(check, seconds):
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value or time.monotonic() >= end:
            return value
        time.sleep(.02)


def transmitted(w, marker, pattern, exclude=None):
    """Statements matching pattern the proxy forwarded to the server after marker."""
    return [e for e in w.h.events[marker:] if e.get('event') == 'bytes_transmitted'
            and pattern in e.get('query', '') and e.get('session') != exclude]


def business_begins(w, correlation):
    """The business transactions the API began for one request, under its own correlation."""
    return [e for e in w.events('api', 'http_business_begin') if e['correlation_id'] == correlation]


def hold_commit(w, first, seconds=4):
    """first gates a statement before it is sent; once it is caught, withhold that session's
    COMMIT reply instead, so the transaction commits and its owner keeps the checkout until
    released (a sent COMMIT has no client deadline). Returns the COMMIT gate, or None if the
    statement was never reached."""
    deadline = time.monotonic() + seconds
    connection = first.wait(interrupted=lambda: time.monotonic() > deadline)
    if connection is None or not first.activated.is_set():
        first.release()
        return None
    commit = w.h.proxy.arm('store COMMIT', 'commit_reply', session=connection['pid'])
    first.release()
    commit.wait()
    return commit


def expire(w, tenant):
    """Give housekeeping one pass of work: an expired pending signup (API-34)."""
    w.h.sql(f"UPDATE provisiond.enrolments SET expires_at=clock_timestamp()-interval '1 second' WHERE tenant_id='{tenant['tenant_id']}'")


def pending_exists(w, tenant):
    return w.h.sql(f"SELECT count(*) FROM provisiond.tenants WHERE id='{tenant['tenant_id']}'") == '1'


def overloaded(w, refusal):
    error = refusal['error']
    return (error['kind'] == 'overloaded' and error['retryable'] is True
            and error['details'] == {'retry_after_ms': 250})


def settle(w, deposit):
    payment_hash = w.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
    w.settlement(dict(rail='lightning', destination=deposit['lightning']['invoice'], payment_hash=payment_hash,
                      amount_sats=deposit['requested_sats'], settled=True, preimage_known=True,
                      settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())))


def credited(w, deposit):
    return any(e.get('deposit') == deposit['id'] for e in w.events('api', 'rail_credit_acknowledged'))


def engine_probe(w, case):
    """The core probe, built as w4_preflight builds it, with the engine stopped."""
    w.stop_engine()
    # In the whole workflow phase these cases share the database with every earlier case, and the
    # real reconciliation pass reads all of it. The product writes a machine's meter seed in the same
    # transaction as the machine (src/engine/queue.rs); a machine row copied by test SQL has none
    # (w4_balance_snapshot's copies), and a pass that finds such a copy gone stops at "billable machine
    # must have a seed". Give any such row the seed the product would have written, so the pass meets
    # only states the product can make.
    seeded = w.h.sql("WITH s AS (INSERT INTO provisiond.meter_totals(subject_kind,subject_id,billing_period,high_water_mark) "
                     "SELECT 'machine',m.id,to_char(m.meter_seed_at AT TIME ZONE 'UTC','YYYY-MM'),m.meter_seed_at "
                     "FROM provisiond.machines m WHERE m.meter_seed_at IS NOT NULL AND m.meter_stopped_at IS NULL "
                     "AND NOT EXISTS(SELECT 1 FROM provisiond.meter_totals t WHERE t.subject_kind='machine' AND t.subject_id=m.id) "
                     "ON CONFLICT DO NOTHING RETURNING subject_id) SELECT count(*) FROM s")
    w.h.event('pool_seedless_machine_rows_seeded', case=case, rows=int(seeded))
    w.h.run(['cargo', 'build', '--example', 'core-probe', '--features', 'store-test-hooks', '--locked'], timeout=120)
    executable = w.h.target / 'debug/examples/core-probe'
    w.h.event('workflow_binary_started', component='core-probe', case=case,
              **w.build_identity(executable, ['store-test-hooks']))
    return core_probe(w.h)


def finish_probe(p, passed):
    """A passing case ends its probe normally; a failed one stops it, so the probe's own exit
    status never replaces the case's assertion."""
    if passed:
        p.finish()
    elif p.p.poll() is None:
        p.p.kill()
        p.p.wait(timeout=5)
        p.finished = True


def engine_periodic(w):
    # STO-55: with every worker's checkout held, the reconciliation pass obtains the checkout
    # set aside for it and completes; the workers' share still refuses one more at the bound.
    p = engine_probe(w, 'w4_pools_engine_periodic')
    passed = False
    try:
        p.command('engine_start')
        p.command('dispatcher')
        p.command('pool_fill')  # the worker count's ordinary engine write checkouts, held
        started = time.monotonic()
        extra = p.command('begin', ok=None)
        refused_after = time.monotonic() - started
        w.h.event('pool_worker_share_refusal', ok=extra['ok'], error=extra.get('error'),
                  elapsed_seconds=refused_after)
        assert not extra['ok'] and 'pool checkout' in extra['error'] and refused_after >= .25, \
            'a checkout beyond the stated worker count must be refused at the checkout bound'
        marker = len(p.events)
        started = time.monotonic()
        result = p.command('reconcile', ok=None)
        elapsed = time.monotonic() - started
        retries = [e for e in p.events[marker:] if e.get('event') == 'whole_transaction_retry']
        w.h.event('pool_reconciliation_with_workers_held', ok=result['ok'], error=result.get('error'),
                  elapsed_seconds=elapsed, retries=len(retries))
        assert result['ok'] and not retries, \
            'reconciliation pass must obtain its checkout and complete while every worker holds one'
        p.command('pool_release', ok=None)
        passed = True
    finally:
        finish_probe(p, passed)
    w.h.results.append(dict(test='STO-55-engine-reconciliation-reserved', result='pass'))


def engine_workers(w):
    # STO-55: with the reconciliation pass holding its checkout, every worker obtains one.
    p = engine_probe(w, 'w4_pools_engine_workers')
    commit = None
    passed = False
    try:
        p.command('engine_start')
        p.command('dispatcher')
        first = w.h.proxy.arm(RECONCILIATION_FIRST, 'send')
        p.command('reconcile_start')
        commit = hold_commit(w, first)
        assert commit, 'reconciliation pass never reached its first statement'
        filled = p.command('pool_fill', ok=None)
        w.h.event('pool_workers_with_reconciliation_held', ok=filled['ok'], error=filled.get('error'))
        assert filled['ok'], 'every worker must obtain its checkout while the reconciliation pass holds its own'
        p.command('pool_release', ok=None)
        commit.release()
        p.command('reconcile_join')
        passed = True
    finally:
        if commit:
            commit.release()
        finish_probe(p, passed)
    w.h.results.append(dict(test='STO-55-engine-workers-beside-reconciliation', result='pass'))


def checked(w, failed, ok, message):
    """Records one check; every check of a case is tried before the case asserts (each failure named)."""
    if not ok:
        failed.append(message)
    return ok


def api_write(w):
    # STO-55: with the stated write request held, one more is refused overloaded as before,
    # and housekeeping and the funding watcher each obtain a write checkout and commit.
    w.stop_engine()
    t = funded(w, 'pools-write')
    pending = w.enrol()
    target = w.request('POST', '/v1/deposits', {'amount_sats': 50}, t, 'pools-credit-target')
    first = w.h.proxy.arm(DEPOSIT_WRITE, 'send')
    failed = []
    ids = {name: str(uuid.uuid4()) for name in ('held', 'refused')}
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(http, w.h.ports[4], 'POST', '/v1/deposits', {'amount_sats': 60}, t['spending_token'], 'pools-held-write',
                           headers={'X-Correlation-Id': ids['held']})
        commit = hold_commit(w, first)
        try:
            assert commit, 'the write request never reached its deposit insert'
            assert len(business_begins(w, ids['held'])) == 1, 'the held request began one transaction'
            refusal = w.request('POST', '/v1/deposits', {'amount_sats': 62}, t, 'pools-over-write', status=503,
                                headers={'X-Correlation-Id': ids['refused']})
            begins = business_begins(w, ids['refused'])
            w.h.event('pool_write_limit', refusal=refusal['error'], new_begins=len(begins))
            assert overloaded(w, refusal) and not begins, \
                'the write request after the stated number must be refused overloaded before any BEGIN'
            expire(w, pending)
            settle(w, target)
            # One window for both, so the held request stays under the client's 8 s timeout.
            within(lambda: credited(w, target) and not pending_exists(w, pending), 3)
            funding, housekeeping = credited(w, target), not pending_exists(w, pending)
            still_held = not held.done()
            w.h.event('pool_periodic_writes_with_request_held', funding_credited=bool(funding),
                      housekeeping_deleted=bool(housekeeping), request_still_held=still_held)
            assert still_held, 'the stated write request must still hold its checkout'
            checked(w, failed, funding, 'the funding watcher must obtain its write checkout while the stated write requests are held')
            checked(w, failed, housekeeping, 'housekeeping must obtain its write checkout while the stated write requests are held')
        finally:
            if commit:
                commit.release()
        assert held.result(timeout=8)[0] == 200
    assert not failed, '; '.join(failed)
    http(w.h.ports[6], 'POST', '/control', {'clear': True})
    w.h.results.append(dict(test='STO-55-api-periodic-writes-reserved', result='pass'))


def api_read(w):
    # STO-55: with the stated read request held, one more is refused overloaded as before, and
    # housekeeping and the funding watcher still obtain read checkouts.
    w.stop_engine()
    t = funded(w, 'pools-read')
    p = w.api
    gate = w.h.proxy.arm(BALANCE_READ, 'reply')
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(http, w.h.ports[4], 'GET', '/v1/balance', None, t['spending_token'])
        try:
            session = gate.wait()['pid']
            # A read reply can be withheld for less than the 2000 ms call bound.
            started = time.monotonic()
            marker = len(w.h.events)
            api_marker = len(api_events(p))
            refusal = w.request('GET', '/v1/balance', tenant=t, status=503)
            w.h.event('pool_read_limit', refusal=refusal['error'])
            assert overloaded(w, refusal), 'the read request after the stated number must be refused overloaded'
            # One window for both reads, under the call bound.
            within(lambda: transmitted(w, marker, HOUSEKEEPING_FREEZE_READ, session)
                   and transmitted(w, marker, FUNDING_READ, session), max(.05, 1.6 - (time.monotonic() - started)))
            freeze = transmitted(w, marker, HOUSEKEEPING_FREEZE_READ, session)
            funding = transmitted(w, marker, FUNDING_READ, session)
            skipped = [e for e in api_events(p)[api_marker:] if e.get('event') == 'housekeeping_tick_skipped']
            still_held = not held.done() and not gate.released.is_set()
            w.h.event('pool_periodic_reads_with_request_held', housekeeping_reads=len(freeze), funding_reads=len(funding),
                      skipped_ticks=skipped, request_still_held=still_held, held_seconds=time.monotonic() - started)
            assert still_held, 'the stated read request must still hold its checkout'
            checked(w, failed, freeze and not skipped, 'housekeeping must obtain its read checkout while the stated read requests are held')
            checked(w, failed, funding, 'the funding watcher must obtain its read checkout while the stated read requests are held')
        finally:
            gate.release()
        assert held.result(timeout=8)[0] == 200
    assert not failed, '; '.join(failed)
    w.h.results.append(dict(test='STO-55-api-periodic-reads-reserved', result='pass'))


def api_served_write(w):
    # STO-55: with housekeeping, then also the funding watcher, holding a write checkout, a
    # customer's write request is served.
    w.stop_engine()
    t = funded(w, 'pools-served-write')
    pending = w.enrol()
    target = w.request('POST', '/v1/deposits', {'amount_sats': 50}, t, 'pools-served-target')
    holds, failed = [], []
    try:
        first = w.h.proxy.arm(HOUSEKEEPING_WRITE, 'send')
        expire(w, pending)
        holds.append(hold_commit(w, first))
        assert holds[-1], 'housekeeping never reached its delete'
        served = http(w.h.ports[4], 'POST', '/v1/deposits', {'amount_sats': 61}, t['spending_token'], 'pools-served-one')
        w.h.event('pool_request_with_housekeeping_held', status=served[0], body=served[1])
        checked(w, failed, served[0] == 200, 'a write request must be served while housekeeping holds its write checkout')
        first = w.h.proxy.arm(CREDIT_WRITE, 'send')
        settle(w, target)
        holds.append(hold_commit(w, first))
        w.h.event('pool_funding_with_housekeeping_held', reached=bool(holds[-1]))
        checked(w, failed, holds[-1], 'the funding watcher must obtain its write checkout while housekeeping holds its own')
        served = http(w.h.ports[4], 'POST', '/v1/deposits', {'amount_sats': 63}, t['spending_token'], 'pools-served-two')
        w.h.event('pool_request_with_periodic_held', status=served[0], body=served[1])
        checked(w, failed, served[0] == 200, 'a write request must be served while every periodic component holds a write checkout')
    finally:
        for commit in holds:
            if commit:
                commit.release()
    assert not failed, '; '.join(failed)
    assert within(lambda: credited(w, target) and not pending_exists(w, pending), 5), \
        'released periodic passes must complete'
    http(w.h.ports[6], 'POST', '/control', {'clear': True})
    w.h.results.append(dict(test='STO-55-api-request-beside-periodic-writes', result='pass'))


def api_served_read(w):
    # STO-55: with housekeeping, then also the funding watcher, holding a read checkout, a
    # customer's read request is served.
    w.stop_engine()
    t = funded(w, 'pools-served-read')
    gates, failed = [], []
    try:
        gates.append(w.h.proxy.arm(HOUSEKEEPING_PROBE_READ, 'reply'))
        gates[-1].wait()
        started = time.monotonic()
        served = http(w.h.ports[4], 'GET', '/v1/balance', None, t['spending_token'])
        w.h.event('pool_read_with_housekeeping_held', status=served[0], body=served[1])
        checked(w, failed, served[0] == 200, 'a read request must be served while housekeeping holds its read checkout')
        gates.append(w.h.proxy.arm(FUNDING_READ, 'reply'))
        reached = gates[-1].wait(interrupted=lambda: time.monotonic() - started > 1)
        w.h.event('pool_funding_read_with_housekeeping_held', reached=bool(reached))
        checked(w, failed, reached, 'the funding watcher must obtain its read checkout while housekeeping holds its own')
        served = http(w.h.ports[4], 'GET', '/v1/balance', None, t['spending_token'])
        w.h.event('pool_read_with_periodic_held', status=served[0], held_seconds=time.monotonic() - started)
        checked(w, failed, served[0] == 200, 'a read request must be served while every periodic component holds a read checkout')
    finally:
        for gate in gates:
            gate.release()
    assert not failed, '; '.join(failed)
    w.h.results.append(dict(test='STO-55-api-request-beside-periodic-reads', result='pass'))


def housekeeping_lock(w):
    # STO-55 (D-93): with its reserved checkout, housekeeping's transaction can run beside a
    # signup's, and both take one advisory lock. A lock wait there skips housekeeping's tick and,
    # on the signup's side, which has its connection, is answered as a failure after the checkout
    # (500 `internal`, retryable) with the admission token usable again, as it was when the shared
    # checkout refused it; neither stops the API. The harness's
    # own database session holds that lock for 2.5 s, as either side's COMMIT does while it waits
    # for the standby.
    w.stop_engine()
    p = w.api
    pending = w.enrol()
    token = w.request('POST', '/v1/enrol/token', {})['admission_token']
    w.private.append(token)
    signup = {'admission_token': token}
    before = len(api_events(p))
    lock = "SELECT pg_advisory_lock(1347572816,0), pg_sleep(2.5), pg_advisory_unlock(1347572816,0)"
    held_query = "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted AND classid=1347572816 AND objid=0 AND objsubid=2"
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(w.h.sql, lock)
        assert within(lambda: w.h.sql(held_query) == '1', 2), 'the harness session must hold the advisory lock'
        expire(w, pending)
        refused = http(w.h.ports[4], 'POST', '/v1/enrol', signup)
        refused_while_held = w.h.sql(held_query) == '1'
        skip = within(lambda: next((e for e in api_events(p)[before:] if e.get('event') == 'housekeeping_tick_skipped'
                                    and e.get('stage') == 'transaction_lock'
                                    # The skip trace names the statement, not its SQLSTATE; the lock the
                                    # harness session holds is what makes this a lock wait.
                                    and e.get('error_contexts') == ['transaction statement', 'db error']), None), 2.2)
        lock_held = w.h.sql(held_query) == '1'
        alive = p.poll() is None and w.api is p
        holder.result(timeout=10)
    accepted = http(w.h.ports[4], 'POST', '/v1/enrol', signup)
    if accepted[0] == 200:
        w.private.extend([accepted[1]['spending_token'], accepted[1]['recovery_credential']])
    deleted = within(lambda: not pending_exists(w, pending), 5)
    stopped = [e for e in api_events(p)[before:] if e.get('event') in
               ('api_stopping', 'api_tasks_finished', 'api_background_task_failed', 'api_request_task_failed')]
    errors = p.error.read_text()
    error = refused[1].get('error') if isinstance(refused[1], dict) else None
    w.h.event('pool_housekeeping_lock_wait', skip=skip, lock_held_at_skip=lock_held, process_alive=alive,
              deleted_after_release=bool(deleted), stopped=stopped, housekeeping_failed='housekeeping failed' in errors,
              signup_while_held=dict(status=refused[0], error=error, lock_held=refused_while_held),
              same_token_after=accepted[0])
    checked(w, failed, skip and lock_held and alive and not stopped,
            "a lock wait in housekeeping's transaction must skip the tick, not stop the API")
    checked(w, failed, refused[0] == 500 and refused_while_held and error == {'kind': 'internal', 'message': 'local request could not complete',
                                                                              'retryable': True, 'details': {}},
            "a signup waiting on housekeeping's lock must be answered 500 internal, retryable, as any failure after its checkout")
    checked(w, failed, accepted[0] == 200, 'the refused signup\'s admission token must be accepted once the lock is free')
    checked(w, failed, deleted and p.poll() is None and 'housekeeping failed' not in errors,
            'housekeeping must complete its pass in the same API process once the lock is free')
    assert not failed, '; '.join(failed)
    w.h.results.append(dict(test='STO-55-housekeeping-lock-wait-skips', result='pass'))


# CNF-298 (OVR-17): a statement that only this component of the engine sends.
LEDGER = dict(meter='FROM provisiond.meter_schedule', rates='INSERT INTO provisiond.rate_observations',
              solvency='UPDATE provisiond.funding_health SET solvency_halt=')
SENT = dict(LEDGER, runways='ORDER BY m.runway_derived_at', exhaustion='FROM provisiond.exhausted_machines', outage_bound='FROM provisiond.outage_bound_machines',
            listing='INSERT INTO provisiond.offer_listings')
TRACED = dict(accounts='account_pass_complete', resolution='resolution_sweep_complete')


def fleet(w):
    """CNF-298: every periodic component beside a full worker set, over more machines than one batch of 32."""
    from w6_rates import SOURCES, configure, machines, quote
    size, workers = 36, 3
    tenant = funded(w, 'pools-fleet', 2_000_000)
    if w.engine is None:
        w.start_engine()
    ids = machines(w, tenant, size)
    w.stop_engine()
    price = w.h.sql("SELECT (value->>'rate_num')||'/'||(value->>'rate_den') FROM provisiond.current_rates WHERE currency='USD'")
    configure(w, dict(sources=SOURCES, cadence_seconds=1, currencies={'USD': dict(window_seconds=86400, quorum=3, minor_scale=2, haircut_bps=0)}),
              channel_balance_treatment='face_value', listing_refresh_seconds=2, rederivation_seconds=2)
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"call_seconds\":60}'")
    w.restart_api(json.loads(w.parameters.read_text()))
    quote(w, USD=price)
    w.rail_holdings(10_000_000)
    # OPS-15: one interrupted refresh for each machine, which the startup pass ends in more than one batch.
    w.h.sql(f"""INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,provider_account,request_summary,correlation_id)
        SELECT tenant_id,'fleet-'||id,'refresh','running',id,provider_account,'{{"kind":"refresh"}}','fleet' FROM provisiond.machines WHERE id IN ({','.join(f"'{i}'" for i in ids)})""")
    hold = w.h.root / 'provider/hold-after-create'
    hold.touch()
    marker = len(w.h.events)
    try:
        creates = [w.request('POST', '/v1/machines', w.create_body(tenant), tenant, f'pools-fleet-{n}', status=202)['id'] for n in range(workers)]
        w.start_engine(dict(PROVISIOND_WORKERS=str(workers)))
        eventually(lambda: {e.get('command') for e in w.external()['events'] if e['stage'] == 'resource_created'} >= set(creates))
        held, traced = len(w.h.events), len(trace_events(w.engine.log))
        w.h.sql(f"""UPDATE provisiond.meter_totals SET high_water_mark=high_water_mark-interval '2 hours'
            WHERE subject_id IN ({','.join(f"'{i}'" for i in ids)})""")
        sessions = lambda name: {e['session'] for e in w.events(name, 'session_admitted')}
        sent = lambda since, names: {name: {e['session'] for e in transmitted(w, since, SENT[name])} for name in names}
        charged = lambda: sum(e['machines'] for e in trace_events(w.engine.log) if e.get('event') == 'meter_pass_complete')

        def missing():
            passed = {e.get('event') for e in trace_events(w.engine.log)[traced:]}
            return [*(name for name, users in sent(held, SENT).items() if not users), *(set(TRACED.values()) - passed), *['charges'] * (charged() < size)]
        # One pass of the runways takes a transaction for each machine, all in turn, before the cancellations.
        within(lambda: not missing(), 90)
        assert not missing(), (missing(), charged())
        assert all(w.status(op) == 'running' for op in creates), 'every worker is still busy'
        seen, api = sent(marker, SENT), sessions('api')
        assert all(users <= sessions('engine') for users in seen.values()) and not any(seen[name] & api for name in LEDGER), (
            'the API runs no component of the ledger', seen, api)
        whole = trace_events(w.engine.log)
        assert not [e for e in whole if e.get('event') == 'pool_checkout_waiting'], 'a component waited for a connection'
        assert w.h.sql("SELECT count(*) FROM provisiond.operations WHERE correlation_id='fleet' AND status='failed'") == str(size)
        assert w.engine.poll() is None and 'already owns transaction' not in w.engine.error.read_text()
        w.h.event('pool_fleet_observed', machines=size, workers=workers, components=sorted([*SENT, *TRACED]), api_sessions=len(api))
    finally:
        hold.unlink()
    for op in creates:
        w.wait_status(op, 'succeeded')
    w.h.results.append(dict(test='CNF-298-fleet-and-full-worker-set', result='pass'))


CASES = dict(w4_pools_fleet=fleet, w4_pools_engine_periodic=engine_periodic, w4_pools_engine_workers=engine_workers,
             w4_pools_api_write=api_write, w4_pools_api_read=api_read,
             w4_pools_api_served_write=api_served_write, w4_pools_api_served_read=api_served_read,
             w4_pools_housekeeping_lock=housekeeping_lock)
