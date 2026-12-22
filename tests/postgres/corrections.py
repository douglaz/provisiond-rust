"""STO-7/STO-55 regressions through actual Store methods, real PostgreSQL."""
import time
from scenarios import prepare, Probe
from harness import eventually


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


def partial_record(h):
    """STO-7/STO-55: admission completes when the flush position ends inside a record."""
    h.sql("ALTER SYSTEM SET wal_writer_delay = '1s'")
    h.sql('SELECT pg_reload_conf()')
    try:
        for _ in range(3):
            before = place_partial_record(h)
            if before:
                break
        else:
            raise AssertionError('fixture could not place a partial record at a page boundary')
        p = Probe(h)
        start = time.monotonic()
        result = p.command('tx_begin', ok=None)
        elapsed = time.monotonic()-start
        h.event('partial_record', before=before, checkout_seconds=elapsed, result=result)
        # The fault occurred: admission sampled the boundary and first saw the
        # standby at the end of the last whole record.
        target = next(e['target'] for e in p.events if e.get('event') == 'check_target')
        first = next(e['observed'][6] for e in p.events if e.get('event') == 'check_observation')
        assert (target, first) == (before['target'], before['flush']), (before, target, first)
        assert result['ok'], (before, elapsed, result)
        p.command('rollback')
        p.finish()
        h.results.append(dict(test='partial-record', result='pass', before=before, elapsed=elapsed))
    finally:
        h.sql('ALTER SYSTEM RESET wal_writer_delay')
        h.sql('SELECT pg_reload_conf()')


def lsn(value):
    high, low = value.split('/')
    return int(high, 16) << 32 | int(low, 16)


def message_ack(h):
    """STO-7 (D-119): an acknowledgement that arrives while the check's WAL message is
    still being written admits the connection within the unchanged checkout bound."""
    from scenarios import pause_standby, resume_standby
    pause_standby(h)
    try:
        lag = h.sql("SELECT pg_logical_emit_message(false,'x','lag',true)")
        # The test build holds the message 500 ms before writing it, beyond the bound.
        p = Probe(h, defect='slow_check_message')
        start = time.monotonic()
        p.send('tx_begin')
        while not any(e.get('event') == 'check_observation' for e in p.events):
            assert p.queue.get(timeout=12) is not None, 'probe output closed before an observation'
        resume_standby(h, verify=False)
        result = p.result('tx_begin', ok=None)
        elapsed = time.monotonic()-start
    finally:
        if h.paused:
            resume_standby(h, verify=False)
    h.event('message_ack', lag=lag, checkout_seconds=elapsed, result=result)
    target = next(e['target'] for e in p.events if e.get('event') == 'check_target')
    first = next(e['observed'][6] for e in p.events if e.get('event') == 'check_observation')
    # The fault occurred: the standby was short of the target and the message started.
    assert lsn(first) < lsn(target) and any(e.get('event') == 'check_message_started' for e in p.events), p.events
    assert result['ok'], (target, first, elapsed, result)
    p.command('rollback')
    p.finish()
    h.identity()
    h.results.append(dict(test='message-ack', result='pass', target=target, first=first, elapsed=elapsed))


def corrections(h, case=None, defect=None):
    prepare(h)
    if case in (None, 'partial_record'):
        partial_record(h)
    if case in (None, 'message_ack'):
        message_ack(h)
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
