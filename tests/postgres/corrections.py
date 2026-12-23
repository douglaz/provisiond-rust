"""STO-7/STO-55 regressions through actual Store methods, real PostgreSQL."""
import time
from scenarios import prepare, Probe
from harness import LOOPBACK, eventually


def place_partial_record(h):
    """Leave the primary's flush position on a page boundary inside a record.

    PostgreSQL 18, 8 KiB pages: a message with prefix 'x' has 56 bytes of
    aligned overhead. The long message ends 24 bytes before a page boundary and
    the next one, inserted without a flush, crosses it. The WAL writer then
    flushes the whole first page only. Returns the positions, or None when
    other WAL flushed past the boundary first.
    """
    offset = int(h.sql("SELECT mod(pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0'),8192)"))
    space = 8192 - offset
    if space < 512:
        space += 8192 - 24  # continuation page header
    end = h.sql(f"SELECT pg_logical_emit_message(false,'x',repeat('x',{space-24-56}),true)")
    h.sql("SELECT pg_logical_emit_message(false,'x','cross',false)")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        insert, target, sent, flush, replay = h.sql("""SELECT pg_current_wal_insert_lsn(),
            pg_current_wal_flush_lsn(),sent_lsn,flush_lsn,replay_lsn FROM pg_stat_replication
            WHERE application_name='provisiond_sync'""").split('|')
        if target == insert:
            return None
        if int(target.split('/')[1], 16) % 8192 == 0 and sent == target and flush == replay == end:
            return dict(insert=insert, target=target, sent=sent, flush=flush, replay=replay)
        time.sleep(.05)
    return None


MESSAGE = "SELECT pg_catalog.pg_logical_emit_message(false, 'provisiond', ''::text, true)"
HELPER = 'provisiond-check-message'
CHECKOUT_MS = 250  # the fixture's pool checkout bound (STO-55), unchanged
# STO-55: the probe's `tx_begin` error when the whole checkout reaches its bound.
CHECKOUT_DEADLINE = ('pool checkout refused before BEGIN: whole pool checkout deadline '
                     '(waiting/create/admission): deadline has elapsed')


def timing(p):
    """pvr-erey: the check's statement and message timings, which tell a slow session
    statement, a slow primary flush (the message's reply) and a slow standby apart."""
    keys = ('event', 'kind', 'elapsed_ms', 'statement_ms', 'dispatched_ms', 'reply_ms', 'error')
    return [{k: e[k] for k in keys if k in e} for e in p.events if e.get('event', '').startswith('check_')]


def message_events(p, kind, name):
    return [e for e in p.events if e.get('event') == name and e.get('kind') == kind]


def ordered(*events):
    """D-119: whether the events happened in this order, by the process-wide time each was
    stamped with where it happened (`at_ns`), never by the order the probe printed them."""
    times = [e['at_ns'] for e in events]
    return all(a < b for a, b in zip(times, times[1:]))


def by_time(events, *names):
    """The events named `names`, in the order they happened (`at_ns`)."""
    return sorted((e for e in events if e.get('event') in names), key=lambda e: e['at_ns'])


def passed_later(observations, target):
    """STO-7: the check passed on a later designated synchronous walsender observation at or
    beyond the original target, never on the first, short one."""
    passing = [n for n, e in enumerate(observations) if lsn(e['observed'][6]) >= lsn(target)]
    assert passing and passing[0] > 0 and passing[0] == len(observations) - 1, (target, observations)
    assert observations[-1]['observed'][1:6] == ['replicator', 'provisiond_sync', LOOPBACK, 'streaming', 'sync'], observations[-1]


def helper_statements(h, mark):
    """The statements each message connection since `mark` sent, by proxy session. A message
    connection is known by the application name in its startup packet, not by its SQL."""
    events = h.events[mark:]
    helpers = [e['session'] for e in events if e.get('event') == 'session_identified' and e['application_name'] == HELPER]
    return {s: [e['query'] for e in events if e.get('event') == 'send_requested' and e['session'] == s] for s in helpers}


def only_message(h, mark):
    """Every message connection since `mark` sent the message and nothing else."""
    helpers = helper_statements(h, mark)
    assert helpers and all(q == [MESSAGE] for q in helpers.values()), helpers
    return helpers


def sent_after(h, session, mark, after):
    """The proxy passed `session`'s statements to the server only at event index `after` or
    later, and passed at least one."""
    sent = [n for n, e in enumerate(h.events[mark:], mark)
            if e.get('event') == 'bytes_transmitted' and e['session'] == session]
    assert sent and sent[0] >= after, (session, after, sent)


def message_written(h, p, kind, mark, start):
    """STO-7 (D-119): the check's message was sent and closed, took no transaction ID, wrote
    no COMMIT, and its connection sent no statement but the message and left no backend."""
    eventually(lambda: message_events(p, kind, 'check_message_finished'), seconds=5)
    assert len(only_message(h, mark)) == 1
    end = h.sql('SELECT pg_current_wal_flush_lsn()')
    records = [r.split('|') for r in h.sql(f"""SELECT resource_manager, xid, description
        FROM pg_get_wal_records_info('{start}', '{end}')""").splitlines()]
    messages = [r for r in records if r[0] == 'LogicalMessage' and 'prefix "provisiond";' in r[2]]
    assert [r[1] for r in messages] == ['0'], records
    assert not [r for r in records if r[0] == 'Transaction'], records
    finished = message_events(p, kind, 'check_message_finished')
    assert [(e['dispatched'], e['error']) for e in finished] == [(True, None)], finished
    assert all(isinstance(e[k], int) for e in finished for k in ('dispatched_ms', 'reply_ms')), finished
    # D-119: every check and message event carries the time it happened at.
    checks = [e for e in p.events if e.get('event', '').startswith('check_') and e.get('kind') == kind]
    assert all(isinstance(e.get('at_ns'), int) for e in checks), checks
    eventually(lambda: h.sql("SELECT count(*) FROM pg_stat_activity WHERE application_name='provisiond-check-message'") == '0', seconds=2)
    return dict(wal=records, statements=[MESSAGE], timing=timing(p))


def cut_record(h):
    for _ in range(3):
        before = place_partial_record(h)
        if before:
            return before
    raise AssertionError('fixture could not place a partial record at a page boundary')


def partial_record(h):
    """STO-7/STO-55: admission completes when the flush position ends inside a record."""
    h.sql("ALTER SYSTEM SET wal_writer_delay = '1s'")
    h.sql('SELECT pg_reload_conf()')
    try:
        before = cut_record(h)
        mark = len(h.events)
        p = Probe(h)
        start = time.monotonic()
        result = p.command('tx_begin', ok=None)
        elapsed = time.monotonic()-start
        if not result['ok'] and any(e.get('event') == 'check_message_started' for e in p.events):
            # A refused checkout's message finishes on its own; keep its timing for the record.
            try:
                eventually(lambda: message_events(p, 'admission', 'check_message_finished'), seconds=5)
            except AssertionError:
                pass
        h.event('partial_record', before=before, checkout_seconds=elapsed, result=result, timing=timing(p))
        # The fault occurred: admission sampled the boundary and first saw the
        # standby at the end of the last whole record.
        target = next(e['target'] for e in p.events if e.get('event') == 'check_target')
        observations = [e for e in p.events if e.get('event') == 'check_observation']
        first = observations[0]['observed'][6]
        assert (target, first) == (before['target'], before['flush']), (before, target, first)
        assert result['ok'], (before, elapsed, result, timing(p))
        passed_later(observations, target)
        written = message_written(h, p, 'admission', mark, before['flush'])
        p.command('rollback')
        p.finish()
        h.results.append(dict(test='partial-record', result='pass', before=before, elapsed=elapsed, **written))
    finally:
        h.sql('ALTER SYSTEM RESET wal_writer_delay')
        h.sql('SELECT pg_reload_conf()')


def deposit_cut(h):
    """STO-7: the deposit-read check completes a record its target cuts. The read reuses a
    session already admitted, so the read's own check is the one that meets the cut."""
    h.sql("INSERT INTO fixture.destinations VALUES (1902,'deposit-cut')", role='app')
    p = Probe(h)
    assert p.command('read 1902')['value']['value'] == 'deposit-cut'
    h.sql("ALTER SYSTEM SET wal_writer_delay = '1s'")
    h.sql('SELECT pg_reload_conf()')
    try:
        before = cut_record(h)
        mark, seen = len(h.events), len(p.events)
        result = p.command('read 1902', ok=None)
        h.event('deposit_cut', before=before, result=result, timing=timing(p))
        read = p.events[seen:]
        assert not [e for e in read if e.get('event') == 'check_target' and e['kind'] == 'admission'], read
        target = next(e['target'] for e in read if e.get('event') == 'check_target' and e['kind'] == 'post_read')
        observations = [e for e in read if e.get('event') == 'check_observation' and e['kind'] == 'post_read']
        first = observations[0]['observed'][6]
        assert (target, first) == (before['target'], before['flush']), (before, target, first)
        assert result['ok'] and result['value']['value'] == 'deposit-cut', (result, timing(p))
        passed_later(observations, target)
        written = message_written(h, p, 'post_read', mark, before['flush'])
        p.finish()
        h.results.append(dict(test='deposit-cut', result='pass', before=before, **written))
    finally:
        h.sql('ALTER SYSTEM RESET wal_writer_delay')
        h.sql('SELECT pg_reload_conf()')


def message_paused(h):
    """STO-7 (D-119): with the receiver paused, the deposit-read check writes its message and
    still fails closed at its bound; the message is never evidence."""
    from scenarios import pause_standby, resume_standby
    h.sql("INSERT INTO fixture.destinations VALUES (1901,'message-paused')", role='app')
    p = Probe(h)
    p.command('read 1901')
    seen = len(p.events)
    pause_standby(h)
    try:
        h.sql("SELECT pg_logical_emit_message(false,'x','lag',true)")
        mark = len(h.events)
        result = p.command('read 1901', ok=False)
    finally:
        resume_standby(h, verify=False)
    h.identity()
    h.event('message_paused', result=result)
    eventually(lambda: [e for e in p.events[seen:] if e.get('event') == 'check_message_finished'
                        and e['kind'] == 'post_read'], seconds=5)
    read = p.events[seen:]
    finished = [e for e in read if e.get('event') == 'check_message_finished' and e['kind'] == 'post_read']
    discarded = [e for e in read if e.get('event') == 'destination_discarded' and e['attempt'] == 1]
    failed = [e for e in read if e.get('event') == 'check_failed' and e['kind'] == 'post_read']
    assert [(e['dispatched'], e['error']) for e in finished] == [(True, None)], read
    # The first attempt was refused by its own check, at the 3 s check bound, after the
    # message finished; its message connection sent the message and nothing else.
    assert [e['deadline'] for e in failed] == [True] and 3000 <= failed[0]['elapsed_ms'] < 3500, failed
    assert discarded and failed[0]['session'] == discarded[0]['session'], read
    assert ordered(finished[0], failed[0], discarded[0]), read
    only_message(h, mark)
    assert not [e for e in read if e.get('event') == 'destination_exposed'], read
    p.finish()
    h.results.append(dict(test='message-paused', result='pass', error=result['error']))


def lsn(value):
    high, low = value.split('/')
    return int(high, 16) << 32 | int(low, 16)


def message_ack(h):
    """STO-7 (D-119): an acknowledgement that arrives while the check's WAL message is held
    in transport, before it reaches the server, admits the connection within the unchanged
    checkout bound, on a later qualifying observation."""
    from scenarios import pause_standby, resume_standby
    pause_standby(h)
    gate = None
    try:
        lag = h.sql("SELECT pg_logical_emit_message(false,'x','lag',true)")
        mark = len(h.events)
        # The harness proxy holds the message until after the checkout and past its bound: the
        # exact message, and only on a message connection.
        gate = h.proxy.arm(MESSAGE, 'send', application=HELPER)
        p = Probe(h)
        start = time.monotonic()
        p.send('tx_begin')
        # Resume only once the message is held, so the acknowledgement can arrive only then.
        assert gate.wait(interrupted=lambda: any(e.get('event') == 'result' for e in p.events)), \
            ('checkout ended before the message was held', p.events)
        held = time.monotonic()
        resume_standby(h, verify=False)
        result = p.result('tx_begin', ok=None)
        elapsed = time.monotonic()-start
        # The checkout has returned, so admission is over: every proxy event from here on
        # comes after it.
        admitted = len(h.events)
        time.sleep(max(0, .3-(time.monotonic()-held)))
    finally:
        if gate:
            gate.release()
        if h.paused:
            resume_standby(h, verify=False)
    h.event('message_ack', lag=lag, checkout_seconds=elapsed, result=result)
    target = next(e['target'] for e in p.events if e.get('event') == 'check_target')
    observations = [e for e in p.events if e.get('event') == 'check_observation']
    first = observations[0]['observed'][6]
    # The fault occurred: the standby was short of the target and the message started.
    assert lsn(first) < lsn(target) and any(e.get('event') == 'check_message_started' for e in p.events), p.events
    assert result['ok'], (target, first, elapsed, result)
    passed_later(observations, target)
    # The connection was admitted while the proxy held the message, which finished after.
    eventually(lambda: message_events(p, 'admission', 'check_message_finished'), seconds=5)
    order = [e['event'] for e in by_time(p.events, 'session_admitted', 'check_message_finished')]
    assert order == ['session_admitted', 'check_message_finished'], p.events
    finished = message_events(p, 'admission', 'check_message_finished')
    assert [(e['dispatched'], e['error']) for e in finished] == [(True, None)], finished
    helpers = only_message(h, mark)
    # The gate held the one message connection, which sent the message only after admission.
    assert list(helpers) == [gate.connection['pid']], (helpers, gate.connection.get('application'))
    sent_after(h, gate.connection['pid'], mark, admitted)
    p.command('rollback')
    p.finish()
    h.identity()
    h.results.append(dict(test='message-ack', result='pass', target=target, first=first, elapsed=elapsed))


def held(p, name):
    """Wait for the probe to report `name`; its checkout must not pass first. A refusal printed
    first is returned: the writer stamps its event (`at_ns`) before it hands it over, so a
    refusal at the checkout bound can be printed before a hold that happened earlier (D-119)."""
    while True:
        e = p.queue.get(timeout=12)
        assert e is not None, f'probe output closed before {name}'
        if e.get('event') == 'result':
            assert e.get('command') == 'tx_begin' and e.get('ok') is False, (f'checkout ended before {name}', e)
            return e
        if e.get('event') == name:
            return None


def hold_before_queue(p):
    """STO-7 (D-119): the writer was held after it started and before it queued the message,
    which then finished, by when each happened (`at_ns`)."""
    names = ('check_message_started', 'check_message_queue_held', 'check_message_queued', 'check_message_finished')
    events = [message_events(p, 'admission', n) for n in names]
    assert all(len(e) == 1 for e in events) and ordered(*(e[0] for e in events)), p.events


def decided_in_hold(p, result):
    """CNF-389 (D-119): the checkout returned within its bound, and passed or reached its bound
    while the writer was held after it claimed the message and before it queued it. A refusal
    counts only as the checkout deadline's own, stamped (`at_ns`) inside the hold."""
    # The bound plus the timer's granularity and the session's close or BEGIN after it.
    assert result['elapsed_ms'] <= CHECKOUT_MS + 50, result
    hold_before_queue(p)
    if not result['ok']:
        assert result['error'] == CHECKOUT_DEADLINE and result['elapsed_ms'] >= CHECKOUT_MS, result
        [held] = message_events(p, 'admission', 'check_message_queue_held')
        [queued] = message_events(p, 'admission', 'check_message_queued')
        assert ordered(held, result, queued), (result, p.events)
    else:
        events = by_time(p.events, 'check_message_queue_held', 'check_observation', 'check_message_queued',
                         'session_admitted')
        names = [e['event'] for e in events]
        passing = [n for n, e in enumerate(events) if e['event'] == 'check_observation' and lsn(e['observed'][6]) >= lsn(e['target'])]
        # The check passed after the writer had claimed the message, and the connection was
        # admitted while the writer was still held: the check's end did not wait for it.
        assert passing and names.index('check_message_queue_held') < passing[0] < names.index('session_admitted') \
            < names.index('check_message_queued'), names


def message_cancelled(h):
    """STO-7 (D-119): a check that ends while its message connection is between connecting
    and sending stops the message. The test build holds the writer there for 500 ms."""
    from scenarios import pause_standby, resume_standby
    pause_standby(h)
    try:
        start = h.sql("SELECT pg_logical_emit_message(false,'x','lag',true)")
        mark = len(h.events)
        p = Probe(h, defect='check_message_dispatch_gap')
        p.send('tx_begin')
        early = held(p, 'check_message_dispatch_held')
        resume_standby(h, verify=False)
        result = early or p.result('tx_begin', ok=None)
    finally:
        if h.paused:
            resume_standby(h, verify=False)
    h.event('message_cancelled', result=result)
    assert result['ok'], result
    eventually(lambda: message_events(p, 'admission', 'check_message_finished'), seconds=5)
    order = [e['event'] for e in by_time(p.events, 'check_message_dispatch_held', 'session_admitted',
                                         'check_message_finished')]
    assert order == ['check_message_dispatch_held', 'session_admitted', 'check_message_finished'], p.events
    finished = message_events(p, 'admission', 'check_message_finished')
    assert [(e['dispatched'], e['error']) for e in finished] == [(False, None)], finished
    # Nothing reached the server: no statement from the message connection, no message in the WAL.
    assert list(helper_statements(h, mark).values()) == [[]], helper_statements(h, mark)
    end = h.sql('SELECT pg_current_wal_flush_lsn()')
    # With nothing flushed after the lag message there is no record to read.
    records = h.sql(f"SELECT description FROM pg_get_wal_records_info('{start}', '{end}')") if lsn(end) > lsn(start) else ''
    assert 'prefix "provisiond";' not in records, records
    eventually(lambda: h.sql("SELECT count(*) FROM pg_stat_activity WHERE application_name='provisiond-check-message'") == '0', seconds=2)
    p.command('rollback')
    p.finish()
    h.identity()
    h.results.append(dict(test='message-cancelled', result='pass'))


def message_decided(h):
    """STO-7/STO-55 (D-119): the check's end never waits for the writer. The test build holds
    the writer for 500 ms after it has claimed the message and before it queues it. The check
    passes during the hold, or is refused at its bound; either way the checkout returns within
    its bound, and the claimed message counts as dispatched and is sent. A refusal can be
    printed before the hold that came first (`held`)."""
    from scenarios import pause_standby, resume_standby
    pause_standby(h)
    try:
        h.sql("SELECT pg_logical_emit_message(false,'x','lag',true)")
        mark = len(h.events)
        p = Probe(h, defect='check_message_queue_gap')
        p.send('tx_begin')
        early = held(p, 'check_message_queue_held')
        resume_standby(h, verify=False)
        result = early or p.result('tx_begin', ok=None)
    finally:
        if h.paused:
            resume_standby(h, verify=False)
    h.event('message_decided', result=result)
    eventually(lambda: message_events(p, 'admission', 'check_message_queue_held')
               and message_events(p, 'admission', 'check_message_finished'), seconds=5)
    finished = message_events(p, 'admission', 'check_message_finished')
    assert [(e['dispatched'], e['error']) for e in finished] == [(True, None)], finished
    decided_in_hold(p, result)
    assert len(only_message(h, mark)) == 1
    if result['ok']:
        p.command('rollback')
    eventually(lambda: h.sql("SELECT count(*) FROM pg_stat_activity WHERE application_name='provisiond-check-message'") == '0', seconds=2)
    p.finish()
    h.identity()
    h.results.append(dict(test='message-decided', result='pass', admitted=result['ok'], elapsed_ms=result['elapsed_ms']))


STALLED = ('check_message_started', 'check_message_connected', 'check_message_finished')


def message_stalled_trace(h):
    """CNF-389 (D-119): the output stalls 350 ms, past the checkout bound, on each diagnostic
    the message connection reports (test defect `check_message_trace_stall`). A cut record
    makes the check connect and send its message, so every message diagnostic stalls the
    output. The checkout still returns within its bound, and every diagnostic is still written."""
    h.sql("ALTER SYSTEM SET wal_writer_delay = '1s'")
    h.sql('SELECT pg_reload_conf()')
    try:
        before = cut_record(h)
        mark = len(h.events)
        p = Probe(h, defect='check_message_trace_stall')
        # The probe ends the transaction as soon as the checkout returns, before the stalled
        # output prints the result, so its session never meets the idle-in-transaction timeout.
        p.send('tx_begin')
        p.send('tx_drop')
        result = p.result('tx_begin', ok=None)
        h.event('message_stalled_trace', before=before, result=result, timing=timing(p))
        # The fault occurred: the check met the cut and needed its message.
        target = next(e['target'] for e in p.events if e.get('event') == 'check_target')
        observations = [e for e in p.events if e.get('event') == 'check_observation']
        assert observations, ('no observation before the checkout ended', result, timing(p))
        assert (target, observations[0]['observed'][6]) == (before['target'], before['flush']), (before, observations)
        # Measured when `store.begin()` returned, before the result reached the output.
        assert result['ok'] and result['elapsed_ms'] <= CHECKOUT_MS, (result, timing(p))
        written = message_written(h, p, 'admission', mark, before['flush'])
        # Every message diagnostic was written once, each right after a stall of the output.
        lines = [e for e in p.events if e.get('event') in STALLED or e.get('event') == 'sink_stalled']
        assert [(e['event'], e.get('stalled')) for e in lines] == \
            [x for name in STALLED for x in (('sink_stalled', name), (name, None))], lines
        assert all(e['kind'] == 'admission' for e in lines if e['event'] in STALLED), lines
        for name in ('check_target', 'check_observation', 'session_admitted'):
            assert any(e.get('event') == name for e in p.events), (name, p.events)
        p.result('tx_drop')
        p.finish()
        h.results.append(dict(test='message-stalled-trace', result='pass', elapsed_ms=result['elapsed_ms'], **written))
    finally:
        h.sql('ALTER SYSTEM RESET wal_writer_delay')
        h.sql('SELECT pg_reload_conf()')


def corrections(h, case=None, defect=None):
    prepare(h)
    if case in (None, 'partial_record', 'check_message', 'deposit_cut', 'message_cancelled', 'message_stalled_trace'):
        h.sql('CREATE EXTENSION IF NOT EXISTS pg_walinspect')
    if case in (None, 'partial_record', 'check_message'):
        partial_record(h)
    if case in (None, 'deposit_cut', 'check_message'):
        deposit_cut(h)
    if case in (None, 'message_ack', 'check_message'):
        message_ack(h)
    if case in (None, 'message_paused', 'check_message'):
        message_paused(h)
    if case in (None, 'message_cancelled', 'check_message'):
        message_cancelled(h)
    if case in (None, 'message_decided', 'check_message'):
        message_decided(h)
    if case in (None, 'message_stalled_trace', 'check_message'):
        message_stalled_trace(h)
    if case in (None, 'admission_latency'):
        # Controlled comparison: same cold client/session/settings/admission path;
        # only both proxy socket TCP_NODELAY values change. Retain every sample.
        for nodelay in (False, True):
            h.proxy.nodelay=nodelay
            samples=[]
            for sample in range(4):
                p=Probe(h)
                start=time.monotonic()
                result=p.command('write_admit',ok=None)
                elapsed=time.monotonic()-start
                samples.append(dict(sample=sample,elapsed_ms=elapsed*1000,admitted=result['ok']))
                p.finish()
            h.event('cold_admission_comparison',proxy_tcp_nodelay=nodelay,samples=samples)
            if nodelay:
                assert all(s['admitted'] and s['elapsed_ms']<400 for s in samples), 'ordinary cold admission must fit unchanged checkout bound'
        h.results.append(dict(test='cold-admission-controlled-comparison',result='pass'))
    if case in (None, 'verify_cancel'):
        p=Probe(h, defect=defect)
        pid=p.command('prepare 1804')['value']['session']
        gate=h.proxy.arm('precommit verify', 'reply')
        p.command('commit')
        c=gate.wait()
        assert c['pid']==pid
        def commits():
            return [e for e in h.events if e.get('event')=='send_requested' and
                    'store COMMIT' in e.get('query','') and e.get('session')==pid]
        assert not commits(), 'verification must precede COMMIT'
        p.command('drop_request')
        end=time.monotonic()+.2
        while not c['closed'] and time.monotonic()<end:
            time.sleep(.005)
        h.event('verification_cancellation_observed', session=pid,
                transport_closed=c['closed'], source=c.get('close_source'), commits=len(commits()))
        assert c['closed'] and c.get('close_source')=='client_eof', 'cancelled verification must close before reply release'
        assert not commits(), 'cancelled verification must dispatch no COMMIT'
        gate.release()
        assert p.command('write_admit')['value']['session']!=pid
        assert h.sql('SELECT count(*) FROM fixture.destinations WHERE id=1804')=='0'
        p.finish()
        h.results.append(dict(test='verification-cancellation', result='pass'))
    if case in (None, 'execute_cancel'):
        p=Probe(h, defect=defect)
        pid=p.command('tx_begin')['value']['session']
        gate=h.proxy.arm("INSERT INTO fixture.destinations VALUES (1802,", 'execute_reply')
        p.send('tx_cancel_execute')
        c=gate.wait()
        assert c['pid']==pid
        assert h.sql(f'SELECT state FROM pg_stat_activity WHERE pid={pid}')=='idle in transaction'
        p.result('tx_cancel_execute')
        # Observe before the independent 1000 ms idle timeout. Transaction retained.
        end=time.monotonic()+.2
        while not c['closed'] and time.monotonic()<end:
            time.sleep(.005)
        h.event('execute_cancellation_observed', session=pid, retained=True,
                transport_closed=c['closed'], source=c.get('close_source'))
        assert c['closed'] and c.get('close_source')=='client_eof', 'cancelled execute must close retained transaction transport'
        p.command('commit')
        assert p.command('await')['value']['outcome']=='rejected'
        assert not any(e['event']=='send_requested' and 'store COMMIT' in e.get('query','') and e.get('session')==pid for e in h.events)
        gate.release()
        assert p.command('write_admit')['value']['session']!=pid
        assert h.sql('SELECT count(*) FROM fixture.destinations WHERE id=1802')=='0'
        p.finish()
        h.results.append(dict(test='execute-cancellation', result='pass'))
    if case in (None, 'checkout'):
        for stage,pattern in [('authentication',''),('admission','store admission target'),('slot',None)]:
            p=Probe(h, defect=defect)
            if stage=='slot':
                p.command('tx_begin')
                gate=None
            else:
                gate=h.proxy.arm(pattern,'reply')
            start=time.monotonic()
            p.send('write_admit')
            c=gate.wait() if gate else None
            result=p.result('write_admit',ok=False)
            elapsed=time.monotonic()-start
            h.event('whole_checkout_observed',stage=stage,elapsed_seconds=elapsed,
                    budget_ms=250,scheduling_tolerance_ms=150,error=result['error'])
            assert elapsed <= .4, 'whole checkout exceeded 250ms plus 150ms scheduling tolerance'
            assert not any(e.get('event')=='send_requested' and e.get('query','').startswith('BEGIN') for e in h.events if c and e.get('session')==c['pid'])
            if c:
                eventually(lambda:c['closed'],seconds=.3)
                assert c.get('close_source')=='client_eof'
                gate.release()
            else:
                p.command('tx_drop')
            p.command('write_admit')
            p.finish()
        h.results.append(dict(test='whole-checkout-deadline',result='pass'))
    if case in (None, 'caller_sql'):
        p=Probe(h,defect=defect)
        statements=["SET LOCAL synchronous_commit=off", "SET synchronous_commit=off", "RESET ALL", "RESET statement_timeout", "SELECT set_config('synchronous_commit','off',false)", "SELECT set_config('search_path','public',false)", "COMMIT", "set /* indirect */ synchronous_commit to off"]
        for name,value in [('statement_timeout','0'),('lock_timeout','0'),('idle_in_transaction_session_timeout','0'),('default_transaction_isolation',"'serializable'"),('search_path',"'public'"),('tcp_keepalives_idle','9'),('tcp_keepalives_interval','9'),('tcp_keepalives_count','9'),('default_transaction_read_only','off')]:
            statements.extend([f'SET LOCAL {name}={value}',f'SET {name}={value}',f'RESET {name}'])
        for statement in statements:
            result=p.command('setting_attack '+statement)['value']
            h.event('caller_sql_policy_observed',statement=statement,refused=result['refused'],observed_synchronous_commit=result['observed_synchronous_commit'])
            assert result['refused'], 'caller SQL must not change protected settings'
        p.command('admit')
        values=p.command('settings')['value']['settings']
        assert 'synchronous_commit=on' in values and 'statement_timeout=1s' in values
        p.finish()
        h.results.append(dict(test='protected-caller-sql',result='pass'))
    if case in (None, 'commit_setting'):
        for command,row in [('corrupt_setting',1803),('corrupt_session_setting',1805)]:
            p=Probe(h,defect=defect)
            outcome=p.command(command)['value']['outcome']
            h.event('precommit_corruption_observed',scope=command,outcome=outcome,
                    durable_rows=h.sql(f'SELECT count(*) FROM fixture.destinations WHERE id={row}'))
            assert outcome=='rejected', 'lowered synchronous_commit must be rejected before COMMIT'
            assert h.sql(f'SELECT count(*) FROM fixture.destinations WHERE id={row}')=='0'
            p.command('admit')
            assert 'synchronous_commit=on' in p.command('settings')['value']['settings']
            p.finish()
        h.results.append(dict(test='precommit-setting-verification',result='pass'))
    if case in (None, 'notices'):
        p=Probe(h,defect=defect)
        for _ in range(2):
            result=p.command('notice_flood')['value']
            h.event('notice_retention_observed',**result)
            assert result['retained']<=16, 'notice retention must remain capped at 16'
            assert result['initial']==0, 'notice retention must reset at BEGIN'
            assert result['outcome']=='acknowledged'
        p.finish()
        h.results.append(dict(test='bounded-notices',result='pass'))
    if case in (None, 'notice_sticky'):
        h.sql("CREATE TABLE fixture.warn (value integer); CREATE FUNCTION fixture.warn_commit() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE WARNING 'deferred commit fixture'; RETURN NEW; END $$; CREATE CONSTRAINT TRIGGER warn_at_commit AFTER INSERT ON fixture.warn DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fixture.warn_commit(); GRANT INSERT ON fixture.warn TO app;",role='migrator')
        p=Probe(h,defect=defect)
        result=p.command('notice_warning')['value']
        assert result['retained']==16
        assert any(e.get('event')=='driver_notice' and e.get('severity')=='WARNING' for e in p.events), 'warning fault must activate'
        h.event('commit_warning_after_flood_observed',**result)
        assert result['outcome']=='unresolved', 'COMMIT warning after notice cap must remain unresolved'
        p.finish()
        h.results.append(dict(test='sticky-commit-warning',result='pass'))
    assert h.proxy.cancel_requests==0
