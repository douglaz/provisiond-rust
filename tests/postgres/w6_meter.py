"""LDG-8/31/35/38/68/72/74, STO-28/45: exact increments, their repeats, and stops between two writes.

The offer costs 0.72 an hour without a margin: a fifth of a satoshi a second. A scheduled end in the
past fixes the length of an increment, so each expected amount is exact."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import json
from math import ceil
import re

from harness import eventually
from w5 import events
from w6_extension import at, buy, check_books, mark, priced, seconds, usage
from w6_settlement import DECREMENT, kill_at
from workflow import ledger_identifies_nobody

FIFTH = Fraction(1, 5)
RESERVED = 1_000_000
TOTAL = 'INSERT INTO provisiond.meter_totals'


def steady_rate(w):
    """The current rate has held, without a gap, for the last 70 days."""
    w.h.sql("""UPDATE provisiond.fixture_rate_history SET accepted_at=accepted_at-interval '1 year',
            observed_at=observed_at-interval '1 year' WHERE currency='USD';
        INSERT INTO provisiond.fixture_rate_history(currency,value,available,accepted_at,staleness_bound_seconds)
            SELECT currency,value,true,clock_timestamp()-interval '70 days',8640000 FROM provisiond.rates WHERE currency='USD'""")


def meter(w, op, start, end=None, credit='0/1', reserved=RESERVED):
    """Put the mark at `start`. With `end`, the machine's cancellation took effect then. The engine is
    stopped. Returns the state it leaves."""
    from w6 import operation_state
    machine = operation_state(w, op)['machine']
    resource = w.external()['resources'][machine['external_id']]
    w.provider_control(fixture_resource=dict(resource, state='cancellation_scheduled' if end else 'stopped'))
    num, den = credit.split('/')
    w.h.sql(f"""UPDATE provisiond.meter_totals SET billing_period='{start:%Y-%m}',high_water_mark='{start.isoformat()}',
            credit_num={num},credit_den={den} WHERE subject_id='{machine['id']}';
        UPDATE provisiond.commitments SET reserved_sats={reserved} WHERE machine_id='{machine['id']}' AND state='open'""")
    if end:
        ends(w, machine['id'], end)
    return operation_state(w, op)


def ends(w, machine, end):
    w.h.sql(f"UPDATE provisiond.machines SET state='cancellation_scheduled',effective_cancellation_date='{end.isoformat()}' WHERE id='{machine}'")


def books(state):
    """What an increment may change: the entries, the credit and mark, and the operator's losses."""
    return {k: state[k] for k in ('ledger', 'meter', 'deficiencies')}


def charged(before, after, *expected):
    """Each expected increment is one debit under its own key, and the commitment lost exactly their sum."""
    entries = usage(after)[len(usage(before)):]
    assert [(-e['amount_sats'], at(e['increment_end'])) for e in entries] == list(expected), entries
    for entry in entries:
        key = f"usage:machine:{entry['machine_id']}:{entry['billing_period']}:"
        assert entry['idempotency_key'].startswith(key), entry
        # The engine's clock reads nanoseconds. The key drops them and PostgreSQL rounds them.
        ends = at(entry['idempotency_key'].removeprefix(key))
        assert abs(ends - at(entry['increment_end'])) <= timedelta(microseconds=1), entry
    (old,), (new,) = before['commitments'], after['commitments']
    if new['state'] == 'open':
        assert (new['reserved_sats'], new['version']) == (
            old['reserved_sats'] - sum(sats for sats, _ in expected), old['version'] + len(expected)), (old, new)


def credits(state):
    return {m['billing_period']: Fraction(int(m['credit_num']), int(m['credit_den'])) for m in state['meter']}


def increments(w):
    """CNF-160, CNF-161, CNF-216, CNF-235, CNF-262, CNF-304."""
    from w6 import deletion, operation_state, proof, unobserved
    h = w.h
    usual = "UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"margin_bps\":%d,\"meter_seconds\":%d}'"
    hold = w.control / 'hold-meter'
    h.sql(usual % (0, 3600))
    ten = datetime.now(timezone.utc).replace(hour=10, minute=0, second=0, microsecond=0) - timedelta(days=2)
    month = ten.replace(day=1, hour=0)
    previous = (month - timedelta(days=1)).replace(day=1)
    with priced(w, price='0.72'):
        steady_rate(w)
        w.start_engine()
        names = ('gone', 'ahead', 'ticked', 'posted', 'rounded', 'resumed', 'straddles', 'neighbour', 'stopped', 'period',
                 'decrement', 'total', 'clamped', 'raced')
        bought = {name: buy(w, 'meter-' + name, sats=2 * RESERVED) for name in names}
        w.stop_engine()
        now = {name: (lambda op: lambda: unobserved(operation_state(w, op)))(op) for name, (_, op, _) in bought.items()}

        def reached(name, end):
            eventually(lambda: mark(now[name]()) == end)
            return now[name]()

        def delete(name):
            tenant, _, machine = bought[name]
            w.wait_status(deletion(w, tenant, machine, 'meter-delete-' + name), 'succeeded')
            state = now[name]()
            assert (state['machine']['state'], state['commitments'][0]['state']) == ('deleted', 'closed'), state
            return state

        # CNF-161: a cancellation took effect at 10:04. Without a tick, the gone write charges up to then.
        four = timedelta(minutes=4)
        before = meter(w, bought['gone'][1], ten, ten + four)
        hold.touch()
        w.start_engine()
        state = delete('gone')
        charged(before, state, (48, ten + four))
        assert (mark(state), credits(state)) == (ten + four, {f'{ten:%Y-%m}': 0})
        w.stop_engine()
        hold.unlink()

        # CNF-161: accepting a cancellation that takes effect in half an hour charges nothing ahead of time.
        half, started = timedelta(minutes=30), datetime.now(timezone.utc).replace(microsecond=0)
        begun = max(started - half, started.replace(day=1, hour=0, minute=0, second=0))
        tenant, op, machine = bought['ahead']
        before = meter(w, op, begun, started + half)
        accepted = deletion(w, tenant, machine, 'meter-delete-ahead')
        proof(w, accepted, delete='acceptance_not_applied')
        w.start_engine()
        w.wait_status(accepted, 'needs_reconciliation')
        assert books(now['ahead']()) == books(before)
        w.provider_control(remove_resource=before['machine']['external_id'])
        state = eventually(lambda: (lambda s: s if s['machine']['state'] == 'deleted' else None)(now['ahead']()))
        used = seconds(begun, mark(state))
        assert started <= mark(state) == at(state['machine']['meter_stopped_at']) < started + half
        charged(before, state, (ceil(used * FIFTH), mark(state)))
        w.stop_engine()

        # With one, the gone write changes nothing. CNF-160: so does a repeat of an increment that posted
        # nothing, and of one that posted an entry and would now round to nothing.
        for name, length, credit, debit, left in (('ticked', 240, '0/1', 48, 0), ('posted', 2, '0/1', 1, Fraction(3, 5)),
                                                  ('rounded', 4, '4/5', 0, 0)):
            end = ten + timedelta(seconds=length)
            before = meter(w, bought[name][1], ten, end, credit)
            total = h.proxy.arm(TOTAL, 'send')
            w.start_engine()
            connection = total.wait()
            reply = h.proxy.arm('store COMMIT', 'commit_reply', session=connection['pid'])
            total.release()
            try:
                reply.wait()
                state = reached(name, end)
                h.proxy.close_connection(connection, 'increment_commit_reply_lost')
            finally:
                reply.release()
            eventually(lambda: events(w.engine, 'whole_transaction_retry'))
            charged(before, state, *([(debit, end)] if debit else []))
            assert credits(state) == {f'{ten:%Y-%m}': left} and not state['deficiencies'], state
            w.stop_engine()
            w.start_engine()
            w.stop_engine()
            assert now[name]() == state, 'CNF-160: a repeat moves neither the credit nor the mark'
            w.start_engine()
            assert books(delete(name)) == books(state), 'CNF-161: the gone write after the tick'
            w.stop_engine()

        # CNF-304: the meter of 10:00 resumes at 10:30 and charges the half hour alone.
        machine = bought['resumed'][2]
        before = meter(w, bought['resumed'][1], ten - timedelta(hours=1), ten)
        w.start_engine()
        state = reached('resumed', ten)
        charged(before, state, (720, ten))
        w.stop_engine()
        ends(w, machine, ten + timedelta(minutes=30))
        w.start_engine()
        charged(state, reached('resumed', ten + timedelta(minutes=30)), (360, ten + timedelta(minutes=30)))
        w.stop_engine()

        # CNF-216: 31 seconds on each side of a month's first instant. 6.2 satoshis round up to 7 in each
        # month: the credit of the first is not spent in the second.
        side = timedelta(seconds=31)
        before = {name: meter(w, bought[name][1], month - side, month + side) for name in ('straddles', 'neighbour')}
        # CNF-161: a machine powered off for the whole month before that, and until now.
        before['stopped'] = meter(w, bought['stopped'][1], previous)
        hold.touch()
        w.start_engine()
        eventually(lambda: now['stopped']()['machine']['state'] == 'stopped')
        assert books(now['stopped']()) == books(before['stopped'])
        hold.unlink()
        for name in ('straddles', 'neighbour'):
            state = reached(name, month + side)
            charged(before[name], state, (7, month), (7, month + side))
            assert [e['billing_period'] for e in usage(state)] == [f'{previous:%Y-%m}', f'{month:%Y-%m}']
            assert credits(state) == {f'{previous:%Y-%m}': Fraction(4, 5), f'{month:%Y-%m}': Fraction(4, 5)}
        state = eventually(lambda: (lambda s: s if mark(s) > month else None)(now['stopped']()))
        whole = sum(-e['amount_sats'] for e in usage(state) if e['billing_period'] == f'{previous:%Y-%m}')
        assert whole == (month - previous).days * 86400 * FIFTH, whole
        w.stop_engine()

        # CNF-160, CNF-235: the entry, its decrement and the total are one transaction, and so are the total
        # and the loss of an increment whose whole debit clamps.
        for name, statement, reserved in (('decrement', DECREMENT, RESERVED), ('total', TOTAL, RESERVED), ('clamped', TOTAL, 0)):
            before = meter(w, bought[name][1], ten, ten + four, reserved=reserved)
            kill_at(w, statement, now[name])
            w.start_engine()
            state = reached(name, ten + four)
            charged(before, state, *([(48, ten + four)] if reserved else []))
            losses = [(d['cause'], d['clamped_sats'], d['native_minor']) for d in state['deficiencies']]
            assert losses == ([] if reserved else [('clamp_overflow', 48, 5)]), losses
            w.stop_engine()

        # CNF-262: another adjustment of the same commitment commits first and leaves five satoshis. The
        # tick decided on a debit of 48 from the older version. Its write applies to nothing, and the
        # whole tick is made again: it debits what is left and the operator carries the rest.
        before = meter(w, bought['raced'][1], ten, ten + four)
        (row,) = before['commitments']
        gate = h.proxy.arm(DECREMENT, 'send')
        w.start_engine()
        try:
            gate.wait()
            adjusted = f"UPDATE provisiond.commitments SET reserved_sats=5,version=version+1 WHERE id='{row['id']}' AND version={row['version']} RETURNING version"
            assert h.sql(adjusted).splitlines()[0] == str(row['version'] + 1)
            assert h.sql(adjusted) == 'UPDATE 0', 'the same write from the same version applies once'
        finally:
            gate.release()
        state = reached('raced', ten + four)
        assert events(w.engine, 'whole_transaction_retry')
        assert not events(w.engine, 'subject_skipped'), 'D-137: a lost race is not bad data'
        kept = dict(row, reserved_sats=5, version=row['version'] + 1)
        charged(dict(before, commitments=[kept]), state, (5, ten + four))
        (loss,) = state['deficiencies']
        assert (loss['cause'], loss['clamped_sats']) == ('clamp_overflow', 43), loss
        assert loss['native_minor'] + usage(state)[-1]['native_minor'] == 5, 'CNF-304'
        w.stop_engine()

        constant_reads(w, bought['period'], previous, month)
        ledger_identifies_nobody(w, 'topup', 'first_unit_debit', 'usage_debit')
    h.sql(usual % (1000, 1))
    h.sql("UPDATE provisiond.rates SET value=value WHERE currency='USD'")


def constant_reads(w, sale, start, end):
    """CNF-235: the rows PostgreSQL reads for each posting, over a month in twelve increments with two
    thousand earlier postings."""
    from w6 import operation_state
    h, (tenant, op, machine), steps, earlier = w.h, sale, 12, 2000
    before = meter(w, op, start, start)
    log = h.root / 'primary.log'
    settings = dict(log_min_duration="'0'", log_analyze='on', log_nested_statements='on', log_format="'json'")
    reached = f"SELECT max(high_water_mark)='%s' FROM provisiond.meter_totals WHERE subject_id='{machine}'"

    def post(first, last):
        w.start_engine()
        for step in range(first, last + 1):
            boundary = start + (end - start) / steps * step
            ends(w, machine, boundary)
            eventually(lambda: h.sql(reached % boundary.isoformat()) == 't')
        w.stop_engine()

    post(1, 1)
    # Copies of that posting, and statistics as a running database has them. No automatic ANALYZE may come
    # between two postings: it can change a plan, and with it the rows read from a table of a few rows.
    h.sql('ALTER SYSTEM SET autovacuum=off')
    h.sql(f"""INSERT INTO provisiond.ledger_entries SELECT (jsonb_populate_record(NULL::provisiond.ledger_entries,to_jsonb(l)
            ||jsonb_build_object('id',gen_random_uuid(),'seq',l.seq+n,'amount_sats',-1,'balance_after',l.balance_after-n,'idempotency_key','earlier:'||n))).*
        FROM (SELECT * FROM provisiond.ledger_entries WHERE tenant_id='{tenant['tenant_id']}' ORDER BY seq DESC LIMIT 1) l, generate_series(1,{earlier}) n;
        SELECT pg_reload_conf(); ANALYZE;""")
    h.sql("ALTER DATABASE postgres SET session_preload_libraries='auto_explain';" + ''.join(
        f'ALTER DATABASE postgres SET auto_explain.{name}={value};' for name, value in settings.items()))
    offset = log.stat().st_size
    try:
        post(2, steps)
    finally:
        h.sql('ALTER DATABASE postgres RESET session_preload_libraries;' + ''.join(
            f'ALTER DATABASE postgres RESET auto_explain.{name};' for name in settings))
    state = operation_state(w, op)
    entries = [e for e in usage(state) if not e['idempotency_key'].startswith('earlier:')]
    assert len(entries) == steps and -sum(e['amount_sats'] for e in entries) == (end - start).days * 86400 * FIFTH
    assert state['commitments'][0]['reserved_sats'] == before['commitments'][0]['reserved_sats'] + sum(e['amount_sats'] for e in entries)
    reads = posting_reads(log, offset)
    h.event('w6_posting_reads', machine=machine, earlier=earlier, reads=reads)
    assert len(reads) == steps - 1 and all(read == reads[0] for read in reads) and sum(reads[0].values()) < earlier / 10, reads


def posting_reads(log, offset):
    """The rows scanned by each statement of each posting of the meter, from the plans PostgreSQL logged."""
    with log.open() as stream:
        stream.seek(offset)
        plans = re.findall(r'\[(\d+)\] LOG:  duration: [\d.]+ ms  plan:\n((?:\t.*\n)+)', stream.read())

    def scanned(node):
        rows = sum(node.get(name, 0) for name in ('Actual Rows', 'Rows Removed by Filter', 'Rows Removed by Index Recheck'))
        # A bitmap index scan counts entries, those of dead row versions too. Its heap scan counts the rows.
        scan = 'Scan' in node['Node Type'] and node['Node Type'] != 'Bitmap Index Scan'
        return (rows * node['Actual Loops'] if scan else 0) + sum(map(scanned, node.get('Plans', [])))

    postings, sessions = [], {}
    for session, text in plans:
        plan = json.loads(text)
        query = plan['Query Text']
        if query.startswith('SELECT state,effective_cancellation_date'):
            sessions[session] = {}
        # A foreign key's own look-up is for one commitment, and its plan changes after the first five.
        if session in sessions and not query.startswith('SELECT 1 FROM ONLY'):
            statement = ' '.join(query.split())[:90]
            sessions[session][statement] = sessions[session].get(statement, 0) + scanned(plan['Plan'])
            if query.startswith(TOTAL):
                postings.append(sessions.pop(session))
    return postings


def gone_observation(w):
    """LDG-38, LDG-74, API-63: nothing is charged past the instant at which a machine was read as gone,
    however long the write of that reading waits and however many ticks run meanwhile."""
    from w6 import deletion, operation_state
    from w6_startup import record_status
    h, hold = w.h, w.control / 'hold-gone-write'
    clock = lambda: at(h.sql('SELECT clock_timestamp()'))

    def ticks():
        """Several cadences pass, so a tick begins after whatever is held now."""
        begun = clock()
        eventually(lambda: clock() > begun + timedelta(seconds=4))

    def ended(op):
        state = eventually(lambda: (lambda s: s if s['machine']['state'] == 'deleted' else None)(operation_state(w, op)), 40)
        stop, ends = at(state['machine']['meter_stopped_at']), [at(e['increment_end']) for e in usage(state)]
        assert ends and max(ends) <= stop == mark(state), ('LDG-74: charged past the observation', stop, ends)
        assert stop == at(state['machine']['state_observed_at'])
        assert [(c['state'], c['reserved_sats']) for c in state['commitments']] == [('closed', 0)], state['commitments']
        check_books(at(state['machine']['meter_seed_at']), state)
        return stop

    with priced(w):
        w.start_engine()
        names = ('delete', 'crash', 'sweep', 'terminated')
        sales = {name: buy(w, 'gone-' + name) for name in names}
        # The sale paid for the first unit. A machine that is gone within it owes nothing more.
        eventually(lambda: all(usage(operation_state(w, op)) for _, op, _ in sales.values()))
        for name in names[:3]:
            tenant, op, machine = sales[name]
            hold.touch()
            # The account's sweep reads the machine too. Its reading is held as well, and either may be
            # written first.
            readings = {machine}
            if name == 'sweep':
                w.provider_control(remove_resource=operation_state(w, op)['machine']['external_id'])
            else:
                readings.add(deletion(w, tenant, machine, 'gone-delete-' + name))
            eventually(lambda: readings <= {e['subject'] for e in events(w.engine, 'test_held')}, 40)
            read = clock()
            ticks()
            if name == 'crash':
                # The reading dies with its process. The next one is the observation (LDG-74).
                w.engine.kill()
                w.engine.wait(timeout=5)
                hold.unlink()
                w.start_engine()
                assert ended(op) > read
            else:
                hold.unlink()
                assert ended(op) < read, 'the instant of the reading, not of its write'
        # API-63: a tick begins after the recording's transaction and takes the tenant's lock first. The
        # store ends a transaction that is idle for a second, so the held meter has its increment due.
        tenant, op, _ = sales['terminated']
        meter_hold = w.control / 'hold-meter'
        meter_hold.touch()
        eventually(lambda: events(w.engine, 'test_held')[-1]['hold'] == meter_hold.name)
        ticks()
        passes = lambda: len(events(w.engine, 'meter_pass_complete'))
        before = passes()
        gate = h.proxy.arm('UNION SELECT tenant_id FROM provisiond.operations', 'send')
        with ThreadPoolExecutor() as pool:
            recorded = pool.submit(record_status, w, tenant['account'], 'terminated', 'gone-terminated')
            try:
                gate.wait()
                meter_hold.unlink()
                eventually(lambda: passes() > before)
            finally:
                gate.release()
            recorded.result()
        ended(op)
        w.stop_engine()


METER = dict(w6_increments=increments, w6_gone_observation=gone_observation)
