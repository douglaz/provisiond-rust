"""CNF-284, CNF-388 (PRV-41, OPS-15, OPS-49, OPS-50, STO-47, API-63; ADR-0057): the authentication
stop's record and the startup summary against lost replies, operator records and supersession."""
from contextlib import contextmanager
import json
import signal
import subprocess
import time

from harness import eventually
from w5 import events, external, snapshot
from workflow import trace_events

A, B, GOOD = 'sim-stop-a', 'sim-stop-b', 'sim-b'
SHARED = (A, B)


def record_status(w, account, status, key, expect=200):
    from w6 import operator
    observed = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    return operator(w, f'/v1/provider-accounts/{account}/actions/record-status',
                    dict(status=status, observed_at=observed, operator_ref='ref-' + key), key, expect)


def statuses(w, accounts=SHARED):
    return json.loads(w.h.sql(f"""SELECT jsonb_object_agg(provider_account,jsonb_build_array(status,source))
        FROM provisiond.provider_account_status WHERE provider_account IN {accounts}"""))


STOPPED = {account: ['credentials_rejected', 'driver_observation'] for account in SHARED}


def requests(w, since, accounts=SHARED):
    return [e for e in w.external()['events'][since:] if e['stage'] == 'request_received' and e['account'] in accounts]


def healthy(w, key):
    for account in SHARED:
        record_status(w, account, 'healthy', f'{key}-{account}')


def stop_recorded(p):
    return eventually(lambda: events(p, 'provider_credentials_stop_recorded'))


@contextmanager
def suspended(process):
    """Nothing in the engine runs, so its whole-transaction repeat cannot begin."""
    process.send_signal(signal.SIGSTOP)
    try:
        yield
    finally:
        process.send_signal(signal.SIGCONT)


def stop_write(w, at):
    """Start the engine and catch the first attempt of the stop's transaction at its COMMIT ('send')
    or, with the commit landed, at its acknowledgement ('commit_reply')."""
    statement = w.h.proxy.arm("SET status='credentials_rejected'", 'send')
    dispatch = w.control/'hold-dispatch'
    dispatch.touch()
    try:
        engine = w.start_engine()
        connection = statement.wait()
        commit = w.h.proxy.arm('store COMMIT', at, session=connection['pid'])
        statement.release()
        commit.wait()
    finally:
        dispatch.unlink()
    return engine, connection, commit


def credential_stop(w):
    from w4_regressions import funded
    from w6 import deletion, eligible, operation_state
    h = w.h
    w.stop_engine()
    for account in SHARED:
        descriptor = dict(w.descriptor, account=account, simulator_credential='shared', call_seconds=10, read_seconds=10)
        h.sql(f"INSERT INTO provisiond.provider_accounts VALUES('{account}',true,'{json.dumps(descriptor)}')")
    w.provider_control(offers={account: [w.offer] for account in (*SHARED, 'sim-a', GOOD)})
    h.sql(f"UPDATE provisiond.provider_accounts SET assignable=(account='{A}')")
    h.sql(f"INSERT INTO provisiond.offer_listings SELECT account,'{json.dumps([w.offer])}',clock_timestamp() "
          f"FROM provisiond.provider_accounts WHERE account IN {SHARED}")
    w.restart_api()
    tenants = {A: funded(w, 'stop-a'), B: funded(w, 'stop-b')}
    h.sql(f"UPDATE provisiond.tenant_provider_accounts SET provider_account='{B}' "
          f"WHERE tenant_id='{tenants[B]['tenant_id']}'")
    tenants[B]['account'] = B

    def create(account, key):
        tenant = tenants[account]
        return w.request('POST', '/v1/machines', w.create_body(tenant), tenant, key, status=202)['id']
    settled = create(A, 'stop-settled')
    w.start_engine()
    w.wait_status(settled, 'succeeded')
    machine = snapshot(w, settled)['machines'][0]['id']
    # Each shared account holds an operation whose resolution read is due and a due listing.
    w.provider_control(mode='drop_reply')
    lost = {account: create(account, f'stop-lost-{account}') for account in SHARED}
    for account, op in lost.items():
        w.provider_control(evidence=dict(operation=op, search='incomplete'))
        w.wait_status(op, 'needs_reconciliation')
    w.stop_engine()
    w.provider_control(mode='normal')
    h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 hour'")

    def evidence():
        return {account: {k: v for k, v in snapshot(w, op).items() if k in ('operation', 'commitment', 'ledger')}
                for account, op in lost.items()}
    before = evidence()

    # Concurrent reads: one request is outstanding until the provider answers, then none follows.
    refusal = h.root/'provider/hold-refusal'
    refusal.touch()
    w.provider_control(refused_accounts=list(SHARED))
    mark = len(w.external()['events'])
    engine = w.start_engine()

    def deciding():
        return {e['path'] for e in requests(w, mark)} | {e['path'] for e in events(engine, 'provider_request_waiting')
                                                        if e['provider_account'] in SHARED}
    eventually(lambda: {'/search', '/enumerate', '/offers'} <= deciding())
    time.sleep(.5)
    assert len(requests(w, mark)) == 1, 'PRV-41 one request is outstanding until the credential is accepted'
    assert statuses(w) != STOPPED, 'nothing is recorded before the provider answers'
    refusal.unlink()
    stop_recorded(engine)
    good = len([e for e in events(engine, 'account_pass_complete') if e['provider_account'] == GOOD])
    # A pass takes as long as its account's provider reads, so 120 s guards liveness only.
    eventually(lambda: engine.poll() is not None or len([
        e for e in events(engine, 'account_pass_complete')
        if e['provider_account'] == GOOD and e['complete']]) >= good + 2, seconds=120)
    assert engine.poll() is None, 'the engine must keep serving the healthy account after the stop'
    assert len(requests(w, mark)) == 1, 'PRV-41 a refusal stops every component and account on the credential'
    assert statuses(w) == STOPPED
    (rejected,) = events(engine, 'provider_credentials_rejected')
    assert sorted(rejected['provider_accounts']) == sorted(SHARED)
    alarms = [json.loads(line) for line in engine.error.read_text().splitlines() if line.startswith('{')]
    named = [a['details']['provider_account'] for a in alarms if a.get('name') == 'provider_credential_refused']
    assert sorted(named) == sorted(SHARED), 'one alarm names each affected account'
    # PRV-41: a prevented read is no evidence, so the operations keep their error, evidence and reservation.
    # The one request that was sent may be the search for one of them: that one records an unanswered search.
    (sent,), after = requests(w, mark), evidence()
    for account, op in lost.items():
        if (sent['path'], sent['command']) == ('/search', op):
            changed, kept = after[account]['operation'], before[account]['operation']
            details = changed['error']['details']
            search, found = details.pop('reconciliation'), details.pop('provider_identifiers')
            assert (search['authoritative'], search['matches'], found) == (False, 0, {'reconciliation': []}), search
            for column in ('resolution_attempted_at', 'revision', 'updated_at'):
                changed[column] = kept[column]
    h.event('w6_credential_stop_sent', path=sent['path'], operation=sent['command'])
    assert after == before
    tenant = tenants[A]
    refused_delete = deletion(w, tenant, machine, 'stop-delete')
    w.wait_status(refused_delete, 'failed')
    assert snapshot_error(w, refused_delete) == ['authentication', None]
    assert not external(w, refused_delete)
    h.event('w6_credential_stop_activated', accounts=list(SHARED), requests=1, trace=events(engine))

    # Restarts: the record outlives five processes and a replaced credential.
    for attempt in range(6):
        w.stop_engine()
        if attempt == 5:
            w.provider_control(refused_accounts=[])
        engine = w.start_engine()
        eventually(lambda: events(engine, 'startup_summary'))
    w.stop_engine()
    assert len(requests(w, mark)) == 1, 'PRV-41 the recorded stop sends nothing after a restart'
    record_status(w, A, 'account_unreachable', 'stop-unreachable', 409)
    # SEC-32: the audit's outcome names the status the refusal left in place, not the requested one.
    audited = eventually(lambda: len(found := [e for e in w.events('api', 'operator_decision')
                                               if e['reason'] == 'ref-stop-unreachable']) == 1 and found)
    assert [(e['outcome'], e['status_before'], e['status_after']) for e in audited] == [
        ('refused', 'credentials_rejected', 'credentials_rejected')]
    healthy(w, 'stop-cleared')
    engine = w.start_engine()
    for account in SHARED:
        w.converged(account)
    w.stop_engine()

    # A status recorded while a request waits behind another account's prevents it at its turn.
    holds = {account: h.root/f'provider/hold-account-{account}' for account in SHARED}
    for held in holds.values():
        held.touch()
    mark = len(w.external()['events'])
    engine = w.start_engine()
    (sent,) = eventually(lambda: requests(w, mark))
    behind = B if sent['account'] == A else A
    eventually(lambda: any(e['provider_account'] == behind and e['path'] == '/enumerate'
                           for e in events(engine, 'provider_request_waiting')))
    record_status(w, behind, 'credentials_rejected', 'stop-while-waiting')
    for held in holds.values():
        held.unlink()
    w.converged(sent['account'])
    eventually(lambda: events(engine, 'startup_summary'))
    assert not requests(w, mark, (behind,)), 'the status is read again when the request may be sent'
    w.stop_engine()
    healthy(w, 'stop-while-waiting-cleared')

    # Prevented reads: a resolution pass has a delete whose reply was lost before it when another request is refused.
    sweep, reading = w.control/'hold-resolution-sweep', w.control/'hold-provider-read'
    sweep.touch()
    w.provider_control(mode='drop_reply')
    engine = w.start_engine()
    unknown = deletion(w, tenant, machine, 'stop-lost-delete')
    w.wait_status(unknown, 'needs_reconciliation')
    w.provider_control(mode='normal')
    eligible(w, unknown)
    reading.touch()
    sweep.unlink()
    eventually(lambda: any(e['hold'] == reading.name for e in events(engine, 'test_held')))
    # The machine is gone, and an account pass that began before the refusal records that. It is no part of the comparison.
    eventually(lambda: operation_state(w, unknown)['machine']['state'] == 'deleted')
    before, mark = operation_state(w, unknown), len(w.external()['events'])
    w.provider_control(refused_accounts=list(SHARED))
    stop_recorded(engine)
    reading.unlink()
    eventually(lambda: events(engine, 'resolution_sweep_complete'))
    assert not [e for e in requests(w, mark) if e['command'] == unknown], 'PRV-41 the provider receives no such read'
    assert any((e['provider_account'], e['path'], e['error']['details'].get('status')) == (A, '/get', None)
               for e in events(engine, 'provider_read_prevented')), 'the read reached the stop'
    assert operation_state(w, unknown) == before, 'PRV-41 a prevented read is no evidence'
    assert before['operation']['error']['kind'] != 'authentication' and len(stop_recorded(engine)) == 1
    w.stop_engine()
    healthy(w, 'stop-prevented')

    # A replacement the provider also refuses: one refusal, recorded again.
    w.provider_control(refused_accounts=list(SHARED))
    mark = len(w.external()['events'])
    engine = w.start_engine()
    stop_recorded(engine)
    eventually(lambda: events(engine, 'startup_summary'))
    w.stop_engine()
    assert len(requests(w, mark)) == 1 and statuses(w) == STOPPED

    # Killed between the refusal and its record, the next start asks once more.
    healthy(w, 'stop-unrecorded')
    hold = w.control/'hold-authentication-stop'
    hold.touch()
    engine = w.start_engine()
    eventually(lambda: any(e['hold'] == hold.name for e in events(engine, 'test_held')))
    engine.kill()
    engine.wait(timeout=5)
    hold.unlink()
    assert {status for status, _ in statuses(w).values()} == {'healthy'}
    mark = len(w.external()['events'])
    engine = w.start_engine()
    stop_recorded(engine)
    w.stop_engine()
    assert len(requests(w, mark)) == 1 and statuses(w) == STOPPED

    # The first attempt rolls back; an operator's later record does not stop the repeat.
    healthy(w, 'stop-rolled-back')
    engine, connection, commit = stop_write(w, 'send')
    with suspended(engine):
        h.proxy.close_connection(connection, 'stop_commit_never_sent')
        commit.release()
        eventually(lambda: h.sql(f"SELECT count(*) FROM pg_stat_activity WHERE pid={connection['pid']}") == '0')
        record_status(w, A, 'account_unreachable', 'stop-rolled-back-unreachable')
    stop_recorded(engine)
    w.stop_engine()
    assert statuses(w) == STOPPED, 'OPS-49 the repeat records the stop over an operator record'

    # The commit lands and its acknowledgement is lost; the repeat records the stop again.
    healthy(w, 'stop-landed')
    engine, connection, commit = stop_write(w, 'commit_reply')
    assert statuses(w) == STOPPED
    with suspended(engine):
        h.proxy.close_connection(connection, 'stop_commit_acknowledgement_lost')
        commit.release()
        healthy(w, 'stop-landed-over')
    stop_recorded(engine)
    w.stop_engine()
    assert statuses(w) == STOPPED

    # OPS-50: a superseded engine's repeat changes nothing and exits.
    healthy(w, 'stop-superseded')
    engine, connection, commit = stop_write(w, 'commit_reply')
    with suspended(engine):
        h.proxy.close_connection(connection, 'stop_commit_acknowledgement_lost_before_supersession')
        commit.release()
        h.sql("SET lock_timeout='1500ms'; UPDATE provisiond.startup_generation SET generation=gen_random_uuid()")
        healthy(w, 'stop-superseded-over')
    engine.wait(timeout=10)
    assert engine.returncode != 0 and events(engine, 'engine_superseded')
    assert not events(engine, 'provider_credentials_stop_recorded')
    logged = [e['event'] for e in trace_events(engine.log)]
    assert 'whole_transaction_retry' not in logged[logged.index('engine_superseded'):]
    assert {status for status, _ in statuses(w).values()} == {'healthy'}
    w.engine = None

    # An account recorded terminated while the write is held keeps that record.
    hold.touch()
    engine = w.start_engine()
    eventually(lambda: any(e['hold'] == hold.name for e in events(engine, 'test_held')))
    record_status(w, B, 'terminated', 'stop-terminated')
    hold.unlink()
    stop_recorded(engine)
    w.stop_engine()
    assert statuses(w) == {A: STOPPED[A], B: ['terminated', 'operator_record']}
    record_status(w, A, 'terminated', 'stop-ended')
    assert statuses(w)[A] == ['terminated', 'operator_record'], 'a closed account replaces the stop'
    w.provider_control(refused_accounts=[])
    h.event('w6_causal_trace', scenario=w.case, operation=lost[A], boundary='authentication stop, its record and its repeats',
            before=before, snapshot=snapshot(w, lost[A]), provider=external(w, lost[A]))


def snapshot_error(w, op):
    return json.loads(w.h.sql(f"""SELECT jsonb_build_array(error->>'kind',error->'details'->'status')
        FROM provisiond.operations WHERE id='{op}'"""))


def partial_channel_search(w, *, exact=False, alternate='prevented'):
    """PRV-41, OPS-27/33: a later channel that cannot answer leaves a positive match protected."""
    from w6 import lost
    from w6_continuation import dedicated_account, restore_accounts
    h = w.h
    searched = 'sim-' + w.case.removeprefix('w6_').replace('_', '-')
    refused = searched + '-refused'
    w.stop_engine()
    saved = dedicated_account(w, searched)
    # The refused account shares the credential, so its refusal stops both. No held read times out.
    h.sql(f"""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{"simulator_credential":"{searched}",
            "channels":["orders","alternate"],"read_seconds":60,"call_seconds":60}}' WHERE account='{searched}';
        INSERT INTO provisiond.provider_accounts SELECT '{refused}',false,descriptor||'{{"account":"{refused}"}}'
            FROM provisiond.provider_accounts WHERE account='{searched}'""")
    w.restart_api()
    _, _, op, hold = lost(w, w.case, search='normal' if exact else 'in_progress',
                          failed_channel='alternate' if alternate == 'failed' else None)
    hold.unlink()

    def waited(seconds):
        h.sql(f"""UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '{seconds} seconds'
            WHERE id='{op}'""")
    # Nothing reads the operation until the credential is accepted, and its first read is then held.
    waited(-3600)
    engine = w.start_engine()
    for account in (searched, refused):
        w.converged(account)
    held = h.root/f'provider/hold-account-{searched}'
    held.touch()
    mark = len(external(w, op))
    waited(30)
    eventually(lambda: any(e['stage'] == 'request_held' and e['path'] == '/search' for e in external(w, op)), 60)
    waited(61)
    if alternate == 'prevented':
        w.provider_control(refused_accounts=[refused])
        stop_recorded(engine)
    sweeps = len(events(engine, 'resolution_sweep_complete'))
    held.unlink()
    eventually(lambda: len(events(engine, 'resolution_sweep_complete')) > sweeps, 60)
    w.stop_engine()
    w.provider_control(refused_accounts=[])
    state = snapshot(w, op)
    reads = external(w, op)[mark:]
    sent = [e['channel'] for e in reads if e['stage'] == 'request_received']
    h.event('w6_causal_trace', scenario=w.case, operation=op, later_channel=alternate,
            snapshot=state, provider=reads)
    if alternate == 'failed':
        assert sent == ['orders', 'alternate']
        assert any(e['stage'] == 'resolution_search_failed' and e['channel'] == 'alternate' for e in reads)
    else:
        assert sent == ['orders'], 'PRV-41 the second channel is never sent'
    assert (state['commitment']['state'], state['commitment']['reserved_sats']) == ('open', 43), (
        'OPS-33 a positive match keeps its commitment past the negative window')
    kept = state['operation']['error']['details']['reconciliation']
    assert not kept['authoritative']
    if exact:
        assert (kept['matches'], kept['single_match'], kept['in_progress']) == (1, True, False)
    else:
        assert (kept['in_progress'], kept['in_progress_channels']) == (True, ['orders'])
    restore_accounts(w, saved)


def startup_summary(w):
    h = w.h

    def logged(process):
        return len(events(process, 'startup_summary'))

    # Superseded before its check: the engine logs no summary and exits.
    w.stop_engine()
    w.provider_control(enumeration_delay=dict(account='sim-b', seconds=.8))
    engine = w.start_engine()
    eventually(lambda: any(e['provider_account'] == 'sim-b' for e in events(engine, 'account_pass_begun')))
    h.sql('UPDATE provisiond.startup_generation SET generation=gen_random_uuid()')
    engine.wait(timeout=10)
    assert engine.returncode != 0 and logged(engine) == 0, 'OPS-50 a superseded engine logs no summary'
    w.engine = None
    w.provider_control(enumeration_delay=None)

    # Held inside the append: a generation advance waits on the summary transaction's lock.
    # The append is bounded at half a second, so both store sessions are open before it is held.
    hold = w.control/'hold-startup-append'
    hold.touch()
    advance, watch = (subprocess.Popen(['psql', '-XAtq', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1', '-p',
                                        str(h.ports[0]), '-U', 'administrator', '-d', 'postgres'], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=h.env)
                      for _ in range(2))
    h.extra.extend((advance, watch))

    def ask(process, sql):
        process.stdin.write(sql + ';\n')
        process.stdin.flush()
        return process.stdout.readline().strip()
    advancing = ask(advance, 'SELECT pg_backend_pid()')
    ask(watch, 'SELECT 1')
    engine = w.start_engine()
    eventually(lambda: any(e['hold'] == hold.name for e in events(engine, 'test_held')))
    advance.stdin.write("UPDATE provisiond.startup_generation SET generation=gen_random_uuid();\n")
    advance.stdin.close()
    blocked = eventually(lambda: ask(watch, f"""SELECT COALESCE((SELECT left(b.query,200) FROM pg_stat_activity b
        WHERE b.pid=ANY(pg_blocking_pids({advancing}))),'')""").strip(), 5)
    before = logged(engine)
    hold.unlink()
    assert blocked and before == 0, 'the advance waits on the summary transaction before the event is published'
    advance.wait(timeout=10)
    assert advance.returncode == 0, advance.stderr.read()
    watch.stdin.close()
    watch.wait(timeout=10)
    assert logged(engine) == 1, 'the event is in the local log before the advance commits'
    h.event('w6_startup_append_activated', blocked_by=blocked)
    engine.wait(timeout=10)
    w.engine = None

    # A log that takes no write within the bound ends the process before the lock can lapse.
    hold.touch()
    engine = w.start_engine()
    eventually(lambda: any(e['hold'] == hold.name for e in events(engine, 'test_held')))
    engine.wait(timeout=1)
    hold.unlink()
    assert engine.returncode != 0 and logged(engine) == 0, 'OPS-15 the append is bounded'
    w.engine = None

    # The acknowledgement is lost after the append: the repeat logs nothing more.
    statement = h.proxy.arm("'closures',(SELECT", 'send')
    engine = w.start_engine()
    connection = statement.wait()
    commit = h.proxy.arm('store COMMIT', 'commit_reply', session=connection['pid'])
    statement.release()
    commit.wait()
    h.proxy.close_connection(connection, 'summary_acknowledgement_lost')
    commit.release()
    passes = len(events(engine, 'account_pass_begun'))
    eventually(lambda: len(events(engine, 'account_pass_begun')) >= passes + 4)
    assert logged(engine) == 1 and engine.poll() is None, 'OPS-49 a repeat does not append the summary again'
    w.stop_engine()
    h.event('w6_causal_trace', scenario=w.case, operation=None, boundary='startup summary supersession and lost acknowledgement',
            snapshot=None, provider=None)


STARTUP = dict(w6_credential_stop=credential_stop, w6_prevented_search=partial_channel_search,
               w6_exact_search_failed=lambda w: partial_channel_search(w, exact=True, alternate='failed'),
               w6_exact_search_prevented=lambda w: partial_channel_search(w, exact=True),
               w6_startup_summary=startup_summary)
