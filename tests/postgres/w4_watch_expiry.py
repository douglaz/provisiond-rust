"""LDG-57, STO-32: active watches exclude expired deposits across restart."""

import hashlib
import signal
import time

from harness import eventually
from workflow import PARAMETERS, http, trace_events


def watch_expiry(w):
    h = w.h
    journal = h.root / 'rail' / 'effects.jsonl'
    requests_log = h.root / 'rail' / 'settlement-requests.jsonl'
    hold = w.control / 'hold-funding'
    tenant = w.enrol()
    w.start_engine()

    def mint(key):
        return w.request('POST', '/v1/deposits', {'amount_sats': 100}, tenant, key)

    def expire(deposit, offset):
        h.sql(f"UPDATE provisiond.deposits SET expires_at=clock_timestamp()+interval '{offset}' "
              f"WHERE id='{deposit['id']}'")

    def expired(deposit):
        return h.sql(f"SELECT expires_at<=clock_timestamp() FROM provisiond.deposits "
                     f"WHERE id='{deposit['id']}'") == 't'

    def pay(deposit, key, amount, confirmations=2):
        observation = dict(rail='onchain', destination=deposit['onchain']['address'],
                           txid=hashlib.sha256(key.encode()).hexdigest(), vout=0,
                           confirmations=confirmations, amount_sats=amount,
                           settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        code, reply, _ = w.settlement(observation)
        assert code == 200 and reply == {'ok': True}
        event = next(e for e in reversed(trace_events(journal)) if e['stage'] == 'rail_observation'
                     and e['value'] == observation)
        return observation, event['sequence']

    def invoice_payment(deposit, amount):
        payment_hash = h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
        return dict(rail='lightning', destination=deposit['lightning']['invoice'],
                    payment_hash=payment_hash, settled=True, preimage_known=True, amount_sats=amount,
                    settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))

    def closing(request, deposit):
        """LDG-51/57 (D-138): the one read of this process's own invoice after its expiry."""
        return request['watch'] == {'lightning': [deposit['lightning']['invoice']], 'onchain': []}

    def polls(after, deposits, observations, follow=()):
        expected = dict(lightning=sorted(d['lightning']['invoice'] for d in deposits),
                        onchain=sorted(d['onchain']['address'] for d in deposits))
        def observed():
            requests = [e for e in trace_events(requests_log) if e['sequence'] > after]
            return requests if len(requests) >= 2 else None
        requests = eventually(observed)
        h.event('settlement_watch_observed', expected_watch=expected,
                expected_observations=observations, expected_follow=list(follow), requests=requests)
        assert all(e['watch'] == expected for e in requests), (
            'LDG-57/STO-32: ordinary settlement request must name only the unexpired destinations',
            expected, requests)
        assert all(e['follow_onchain'] == list(follow) for e in requests), (
            'LDG-51/STO-32: ordinary request must follow exactly the persisted outpoint', requests)
        assert all(e['observations'] == observations for e in requests), (
            'rail must return only observations for the requested destinations', requests)

    def money(expected):
        payments = h.sql('SELECT p.deposit_id,p.amount_sats,l.deposit_id,l.amount_sats '
                         'FROM provisiond.payments p JOIN provisiond.ledger_entries l '
                         'ON l.id=p.ledger_entry_id ORDER BY p.deposit_id').splitlines()
        assert payments == sorted(f'{d}|{a}|{d}|{a}' for d, a in expected), payments
        assert int(h.sql('SELECT count(*) FROM provisiond.ledger_entries')) == len(expected)

    hold.touch()
    eventually(lambda: w.events('api', 'funding_held'))
    late, live = mint('watch-expired'), mint('watch-live')
    expire(late, '-1 second')
    assert expired(late) and not expired(live)
    pay(late, 'watch-late', 107)
    first, first_seq = pay(live, 'watch-on-time', 101)
    hold.unlink()
    polls(first_seq, [live], [first_seq])
    w.processed(first, True)
    money([(live['id'], 101)])

    survivor = mint('watch-survives-restart')
    engine = w.engine
    assert w.api.poll() is None and engine.poll() is None
    w.stop_api()
    w.stop_engine()
    assert w.api.poll() == engine.poll() == -signal.SIGTERM
    assert not expired(live) and not expired(survivor)
    # An entirely unseen payment has no reference to follow on restart.
    pay(live, 'watch-entirely-unseen-during-outage', 127)
    expire(live, '2 seconds')
    eventually(lambda: expired(live))
    assert not expired(survivor)
    second, second_seq = pay(survivor, 'watch-after-restart', 103)
    w.start_engine()
    w.launch_api()
    polls(second_seq, [survivor], [second_seq])
    w.processed(second, True)
    money([(live['id'], 101), (survivor['id'], 103)])

    w.stop_api()
    expire(survivor, '-1 second')
    after = trace_events(requests_log)[-1]['sequence']
    w.launch_api()
    polls(after, [], [])
    credits = [(live['id'], 101), (survivor['id'], 103)]
    money(credits)

    # LDG-48/51, STO-32: the watcher saw a mined output before expiry.
    # Restart before depth, with a rail miss first, then return its new depth
    # by outpoint only. API-34/42 keeps the pending tenant during this window.
    pending = w.enrol()
    delayed = w.request('POST', '/v1/deposits', {'amount_sats': 100}, pending, 'watch-pending-depth')
    zero, _ = pay(delayed, 'watch-pending-depth', 113, confirmations=0)
    w.processed(zero, False)
    ref = zero['txid'] + ':0'
    tracked = f"SELECT count(*) FROM provisiond.pending_settlements WHERE payment_ref='{ref}'"
    assert h.sql(tracked) == '0', 'a free zero-confirmation broadcast must not create a follow entry'
    mined, _ = pay(delayed, 'watch-pending-depth', 113, confirmations=1)
    w.processed(mined, False)
    assert h.sql(tracked) == '1', 'LDG-51: store the mined sighting before the deposit expires'
    money(credits)

    overdue = w.enrol()
    stale = w.request('POST', '/v1/deposits', {'amount_sats': 100}, overdue, 'watch-ended-finality')
    stuck, _ = pay(stale, 'watch-ended-finality', 117, confirmations=1)
    w.processed(stuck, False)
    stale_ref = stuck['txid'] + ':0'
    stale_row = f"SELECT count(*) FROM provisiond.pending_settlements WHERE payment_ref='{stale_ref}'"
    assert h.sql(stale_row) == '1'
    w.stop_api()
    expire(delayed, '-1 second')
    expire(stale, f'-{w.h.config["workflow"]["parameters"]["finality_seconds"] + 1} seconds')
    h.sql(f"UPDATE provisiond.enrolments SET expires_at=clock_timestamp()-interval '1 second' "
          f"WHERE tenant_id IN ('{pending['tenant_id']}','{overdue['tenant_id']}')")
    assert http(h.ports[6], 'POST', '/control', {'clear': True})[0] == 200
    after = trace_events(requests_log)[-1]['sequence']
    w.launch_api()
    polls(after, [], [], follow=[ref])
    assert h.sql(tracked) == '1', 'a lookup miss must not retire the pending outpoint'
    eventually(lambda: h.sql(stale_row) == '0', seconds=6)
    eventually(lambda: h.sql(f"SELECT count(*) FROM provisiond.tenants WHERE id='{overdue['tenant_id']}'") == '0',
               seconds=6)
    assert h.sql(f"SELECT status FROM provisiond.tenants WHERE id='{pending['tenant_id']}'") == 'pending'
    money(credits)
    confirmed, confirmation_seq = pay(delayed, 'watch-pending-depth', 113)
    try:
        w.processed(confirmed, True)
    except AssertionError as error:
        raise AssertionError('LDG-51: the restarted watcher must credit depth reached after expiry') from error
    requests = [r for r in trace_events(requests_log) if r['sequence'] > after]
    assert all(r['watch'] == {'lightning': [], 'onchain': []} and
               r['follow_onchain'] in ([ref], []) for r in requests)
    assert any(r['follow_onchain'] == [ref] and r['observations'] == [confirmation_seq] for r in requests)
    eventually(lambda: h.sql(tracked) == '0')
    credits.append((delayed['id'], 113))
    money(credits)

    # LDG-51 / STO-31: the payment was returned while the address was live.
    # Break the actual transaction before commit and let the address expire
    # while it is outstanding. Only the already observed value can retry.
    retry = mint('watch-credit-retry')
    before_errors = len(w.events('api', 'rail_credit_retry_pending'))
    gate = h.proxy.arm('INSERT INTO provisiond.payments', 'send')
    try:
        observation, _ = pay(retry, 'watch-retry', 109)
        connection = gate.wait()
        expire(retry, '-1 second')
        assert expired(retry)
        ref = observation['txid'] + ':0'
        assert h.sql(f"SELECT count(*) FROM provisiond.pending_settlements WHERE payment_ref='{ref}'") == '1', (
            'LDG-51: capture a final receipt durably before trying to credit')
        hold.touch()
        h.proxy.close_connection(connection, 'watch-credit-before-commit')
    finally:
        gate.release()
    eventually(lambda: len(w.events('api', 'rail_credit_retry_pending')) > before_errors)
    w.stop_api()
    hold.unlink()
    w.launch_api()
    try:
        w.processed(observation, True)
    except AssertionError as error:
        raise AssertionError('LDG-51: a final observation must retry after its destination expires') from error
    polls(trace_events(requests_log)[-1]['sequence'], [], [])
    credits.append((retry['id'], 109))
    money(credits)

    # LDG-51: refuse the first attempted write while the address/invoice is
    # selected, let it expire, then recover with the very same API process.
    for rail, amount in [('onchain', 131), ('lightning', 137)]:
        deposit = mint(f'watch-first-write-{rail}')
        before_errors = len(w.events('api', 'rail_credit_retry_pending'))
        api = w.api
        gate = h.proxy.arm('INSERT INTO provisiond.pending_settlements', 'send')
        try:
            if rail == 'onchain':
                observation, _ = pay(deposit, 'watch-first-write-chain', amount)
                reference = observation['txid'] + ':0'
            else:
                observation = invoice_payment(deposit, amount)
                assert w.settlement(observation)[0] == 200
                reference = observation['payment_hash']
            connection = gate.wait()
            expire(deposit, '-1 second')
            assert expired(deposit)
            assert h.sql(f"SELECT count(*) FROM provisiond.pending_settlements "
                         f"WHERE payment_ref='{reference}'") == '0'
            after = trace_events(requests_log)[-1]['sequence']
            h.proxy.close_connection(connection, 'watch-first-write-before-commit')
        finally:
            gate.release()
        eventually(lambda: len(w.events('api', 'rail_credit_retry_pending')) > before_errors)
        try:
            # The retry of a Lightning sighting works from the stored fields, so its digest is not the rail's.
            eventually(lambda: h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{deposit['id']}'") == '1')
        except AssertionError as error:
            raise AssertionError('LDG-51: retry the first refused sighting after expiry') from error
        assert api is w.api and api.poll() is None
        requests = [r for r in trace_events(requests_log) if r['sequence'] > after]
        assert requests and sum(closing(r, deposit) for r in requests) <= 1
        assert all(r['watch'] == {'lightning': [], 'onchain': []} for r in requests if not closing(r, deposit))
        if rail == 'onchain':
            assert any(r['follow_onchain'] == [reference] for r in requests)
        credits.append((deposit['id'], amount))
        money(credits)

    # LDG-51/57, STO-55: the active watch retains a write checkout beside a
    # stalled retry and a housekeeping COMMIT awaiting acknowledgement.
    first = mint('watch-stalled-retry')
    second = mint('watch-while-retrying')
    overdue = w.enrol()
    before_errors = len(w.events('api', 'rail_credit_retry_pending'))
    gate = h.proxy.arm('INSERT INTO provisiond.pending_settlements', 'send')
    try:
        old_receipt, _ = pay(first, 'watch-stalled-retry', 149)
        connection = gate.wait()
        hold.touch()
        expire(first, '-1 second')
        h.proxy.close_connection(connection, 'watch-stalled-retry-first-write')
    finally:
        gate.release()
    eventually(lambda: len(w.events('api', 'rail_credit_retry_pending')) > before_errors)
    house_write = h.proxy.arm("DELETE FROM provisiond.tenants WHERE id=$1 AND status='pending'", 'send')
    try:
        h.sql("UPDATE provisiond.enrolments SET expires_at=clock_timestamp()-interval '1 second' "
              f"WHERE tenant_id='{overdue['tenant_id']}'")
        house_connection = house_write.wait()
        house_commit = h.proxy.arm('store COMMIT', 'commit_reply', session=house_connection['pid'])
    finally:
        house_write.release()
    blocked = h.proxy.arm('INSERT INTO provisiond.pending_settlements', 'send')
    try:
        house_commit.wait()
        hold.unlink()
        retry_connection = blocked.wait()
        current_receipt, seen = pay(second, 'watch-while-retrying', 151)
        try:
            eventually(lambda: any(second['onchain']['address'] in r['watch']['onchain']
                                   and seen in r['observations']
                                   for r in trace_events(requests_log)), seconds=1.25)
        except AssertionError as error:
            raise AssertionError('LDG-51/57: run the active watch while a retry write is stalled') from error
        try:
            eventually(lambda: h.sql('SELECT count(*) FROM provisiond.payments '
                                     f"WHERE deposit_id='{second['id']}'") == '1', seconds=1.25)
        except AssertionError as error:
            raise AssertionError('STO-55: credit while both other periodic write checkouts are held') from error
        assert not house_commit.released.is_set()
        # The proxy can still be awaiting release after PostgreSQL has
        # closed an idle transaction. Require the same backend to be live.
        assert h.sql(f"SELECT count(*) FROM pg_stat_activity WHERE pid={retry_connection['pid']} "
                     "AND state='idle in transaction'") == '1', (
            'STO-55: credit while both other periodic write checkouts are held')
        expire(second, '-1 second')
    finally:
        blocked.release()
        house_commit.release()
        hold.unlink(missing_ok=True)
    w.processed(old_receipt, True)
    w.processed(current_receipt, True)
    credits.extend([(first['id'], 149), (second['id'], 151)])
    money(credits)

    # LDG-48: the rail loses depth after a refused credit while the address
    # is still open and its outpoint is also followed. The next poll must not
    # act on the superseded depth from the address's history.
    reorg = mint('watch-depth-lost')
    observation, _ = pay(reorg, 'watch-depth-lost', 139, confirmations=1)
    w.processed(observation, False)
    reference = observation['txid'] + ':0'
    credit_count = f"SELECT count(*) FROM provisiond.payments WHERE payment_ref='{reference}'"
    gate = h.proxy.arm('INSERT INTO provisiond.payments', 'send')
    try:
        pay(reorg, 'watch-depth-lost', 139)
        connection = gate.wait()
        rolled_back, sequence = pay(reorg, 'watch-depth-lost', 139, confirmations=0)
        h.proxy.close_connection(connection, 'watch-credit-before-reorg')
    finally:
        gate.release()
    w.processed(rolled_back, False)
    assert h.sql(credit_count) == '0', 'LDG-48: do not credit a superseded confirmation'
    polls(sequence, [reorg], [sequence], follow=[reference])
    confirmed, _ = pay(reorg, 'watch-depth-lost', 139)
    w.processed(confirmed, True)
    expire(reorg, '-1 second')
    credits.append((reorg['id'], 139))
    money(credits)

    # LDG-20: let a settlement win once the cancellation query selected the
    # invoice, then expire the deposit before the cancellation call goes out.
    racing = mint('watch-cancel-race')
    eventually(lambda: any(racing['lightning']['invoice'] in r['watch']['lightning'] for r in trace_events(requests_log)))
    settled = invoice_payment(racing, 100)
    held_before = len(w.events('api', 'funding_held'))
    hold.touch()
    eventually(lambda: len(w.events('api', 'funding_held')) > held_before)
    predicate = "SELECT COALESCE(jsonb_agg(jsonb_build_object('id',d.id,'invoice',d.invoice"
    gate = h.proxy.arm(predicate, 'execute_reply')
    try:
        h.sql('UPDATE provisiond.funding_health SET solvency_halt=true')
        hold.unlink()
        gate.wait()
        assert not expired(racing)
        assert w.settlement(settled)[0] == 200
        expire(racing, '-1 second')
        assert expired(racing)
    finally:
        gate.release()
        hold.unlink(missing_ok=True)
    try:
        w.processed(settled, True)
    except AssertionError as error:
        raise AssertionError('LDG-20: a Lightning settlement that won cancellation must be credited') from error
    eventually(lambda: any(closing(r, racing) for r in trace_events(requests_log)))
    polls(trace_events(requests_log)[-1]['sequence'], [], [])
    credits.append((racing['id'], 100))
    money(credits)
    assert h.sql(f"SELECT lightning_cancelled FROM provisiond.deposits WHERE id='{racing['id']}'") == 'f'

    # CNF-130, LDG-57: an invoice is paid in its last moment, after the last ordinary read of it.
    h.sql('UPDATE provisiond.funding_health SET solvency_halt=false')
    last = mint('watch-last-moment')
    asked = lambda: [r for r in trace_events(requests_log) if last['lightning']['invoice'] in r['watch']['lightning']]
    eventually(asked)
    held_before = len(w.events('api', 'funding_held'))
    hold.touch()
    eventually(lambda: len(w.events('api', 'funding_held')) > held_before)
    settled = invoice_payment(last, 100)
    assert w.settlement(settled)[0] == 200 and not expired(last)
    before_expiry = len(asked())
    expire(last, '-1 second')
    hold.unlink()
    w.processed(settled, True)
    credits.append((last['id'], 100))
    for _ in range(3):
        polls(trace_events(requests_log)[-1]['sequence'], [], [])
    after_expiry = asked()[before_expiry:]
    assert len(after_expiry) == 1 and closing(after_expiry[0], last), ('LDG-57: one read closes the watch', after_expiry)
    money(credits)

    # CNF-130: a tenant mints as fast as it may, for several times the life of a deposit.
    limit, life = 4, 2
    w.restart_api(dict(PARAMETERS, deposit_seconds=life, finality_seconds=3, tenant_seconds=60, write_limit=limit))
    after, minted, begun = trace_events(requests_log)[-1]['sequence'], [], time.monotonic()
    while len(minted) < 60:
        code, reply, _ = http(h.ports[4], 'POST', '/v1/deposits', {'amount_sats': 100}, tenant['spending_token'], f'watch-many-{len(minted)}')
        if code == 200:
            minted.append(reply['lightning']['invoice'])
        else:
            assert reply['error']['retryable'], reply
            time.sleep(.05)
    lasted = time.monotonic() - begun
    # Whole intervals within one life, the one that it began in, and one round of the watcher in between.
    bound = limit * (life + 2)
    sizes = [len(r['watch'][rail]) for r in trace_events(requests_log) if r['sequence'] > after for rail in ('lightning', 'onchain')]
    assert lasted > 5 * life and 0 < max(sizes) <= bound < len(minted) / 3, ('LDG-57', lasted, max(sizes), bound)
    eventually(lambda: h.sql('SELECT count(*) FROM provisiond.deposits WHERE expires_at>clock_timestamp()') == '0')
    # The last of them are asked for once more, and then nothing is left.
    eventually(lambda: trace_events(requests_log)[-1]['watch'] == {'lightning': [], 'onchain': []})
    polls(trace_events(requests_log)[-1]['sequence'], [], [])
    h.event('watch_set_bounded', minted=len(minted), seconds=lasted, largest=max(sizes), bound=bound)
    h.results.append(dict(test='LDG-57/STO-32-active-set-through-restart', result='pass'))
