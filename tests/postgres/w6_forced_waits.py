"""pvr-8y4k, pvr-lr4r, pvr-jp4o: each scenario again, with the condition its wait used to miss
forced by test setup alone; the engine and the simulators are unchanged. Each fails at its
site on the earlier fixed wait or pass count and passes once the wait follows the engine."""
from w6_continuation import dedicated_account,restore_accounts


def retire(w,account,saved):
    """Leave the dedicated account unreachable for every later case. Its widened sample is
    append-only (STO-53), and a later case may set every account's `assignable` flag or
    status (for example w6_r5). Tenant assignment, pending reads, OPS-33 and account passes
    all join the account's provider_account_status row (src/api/funding.rs:90,
    src/engine/reconciliation.rs:265,288,298), and only its own INSERT trigger creates one
    (migrations/0002-local-service.sql:11-13), so removing that row ends its use for the phase."""
    restore_accounts(w,saved)
    w.h.sql(f"DELETE FROM provisiond.provider_account_status WHERE provider_account='{account}'")
    w.h.event('w6_forced_account_retired',account=account,basis='status row removed; no later flag or status update reaches it')


def skipped_passes(w):
    """pvr-lr4r: after op's first, incomplete search, a recorded sample widens its account's
    window, so PRV-36 skips op in passes whose account pass still completes. The sample is
    append-only (STO-53), so the case runs on its own account, retired afterwards."""
    from w6 import channels
    saved=dedicated_account(w,'sim-skipped-passes')
    try:channels(w,force='skipped')
    finally:retire(w,'sim-skipped-passes',saved)


def aged_wait_end(w):
    """pvr-jp4o: the setup since lost() set op's wait end outlasts OPS-33's negative window.
    The forcing changes only op's own wait end, but op's resolution records an ordinary
    dispatch-to-observation sample spanning this longer run (16.1 s on a shared account in a
    full W6 run), so the case also runs on its own account, retired afterwards."""
    from w6 import channels
    saved=dedicated_account(w,'sim-aged-wait-end')
    try:channels(w,force='aged')
    finally:retire(w,'sim-aged-wait-end',saved)


def unsearched_close(w):
    """pvr-4fyf: the account's effective window exceeds the incomplete-channel step's aged wait end,
    so the step's engine closes the commitment through OPS-33 with no search of the incomplete proof;
    the step must refuse that run with its message. The forcing ends the scenario after that step.
    On its own account, retired afterwards, as the forced sample stays. The account gets back its
    one-channel descriptor; op stays unresolved with its commitment closed, which no later pass reads,
    as every pending read, OPS-33 step and account pass needs the account's removed status row."""
    import json
    from w5 import events,snapshot
    from w6 import UNSEARCHED,channels
    account='sim-unsearched-close'
    saved=dedicated_account(w,account);refused=None
    try:
        try:channels(w,force='unsearched')
        except AssertionError as error:refused=error
        forced=[e for e in w.h.events if e['event']=='w6_forced_window' and e.get('account')==account]
        assert forced,('forcing: the step never widened the window',str(refused))
        op=forced[-1]['operation']
        # The step's engine is the last one the scenario started: the forcing ends it after the step.
        p=[c for c in w.children if getattr(c,'name',None)=='engine'][-1]
        searches=[e['evidence'] for e in events(p,'resolution_search') if e['operation']==op]
        commitment=snapshot(w,op)['commitment']['state']
        w.h.event('w6_forced_unsearched_close',operation=op,searches=searches,commitment=commitment,
            refused=str(refused) if refused else None)
        assert not searches and commitment=='closed',('forcing: the step\'s engine searched op, or the commitment is open',searches,commitment)
        assert refused is not None,'the incomplete-channel step passed with no search of the incomplete proof by its engine'
        assert UNSEARCHED in str(refused),('the step failed, but not with its no-search message',str(refused))
    finally:
        w.stop_engine()
        w.h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(dict(w.descriptor,account=account)),account))
        retire(w,account,saved)


def wide_window(w):
    """pvr-8y4k: the account's effective window exceeds the earlier fixed 20 s wait for the
    suspended tenant's delete to become failed; on its own account, retired afterwards, as
    the sample stays."""
    from w6_edges import episode_order
    saved=dedicated_account(w,'sim-wide-window')
    try:episode_order(w,widen=True,suffix='-wide-window')
    finally:retire(w,'sim-wide-window',saved)


# pvr-ytnq: a forced wait's absolute limit, passed through the wait's own `cap`; when the proxy
# releases a held reply (after that limit, and before the harness's 12 s psql timeout would end the
# poll on its own); and when a poll whose reply came in time returns.
LATE_POLL_LIMIT=5
LATE_POLL_RELEASE=LATE_POLL_LIMIT+3
LATE_POLL_RETURN=LATE_POLL_LIMIT+1


def late_poll(w,wait,pattern,message):
    """pvr-ytnq forcing, test setup only. `wait(cap,port)` runs a wait with its absolute limit set to
    `cap`, its polls sent to `port` (None: the node itself). In each arm a statement containing
    `pattern` begins inside the limit and reads the awaited success, already recorded, but returns
    it after the limit; each time the wait must fail with its limit message
    `message`, and a wait that returns accepted a success its poll returned after the limit.
    1. Held reply: through the harness proxy, which holds the reply until LATE_POLL_RELEASE s. The
       limit must end that poll: the wait fails well before the reply would have come.
    2. Late return (pvr-ream): the first poll fails after one second, so the successful retry
       begins with less than the full budget. The reply comes at once, but the retry returns
       LATE_POLL_RETURN s after the wait began. The wait must refuse what that poll returned, and
       must have given it no more than the time left to the limit as its psql timeout.
    The gate, the held connection, its server session and the late return are gone before the case
    goes on."""
    import subprocess
    import threading
    import time
    from harness import eventually
    h=w.h;gate=h.proxy.arm(pattern,'reply');refused=held=None
    timer=threading.Timer(LATE_POLL_RELEASE,gate.release);started=time.monotonic();timer.start()
    try:
        try:wait(LATE_POLL_LIMIT,h.ports[3])
        except AssertionError as error:refused=error
    finally:
        ended=time.monotonic();timer.cancel();timer.join();gate.release()
        h.proxy.gates.remove(gate)
        held=gate.connection
        if held is not None:
            eventually(lambda:held['closed'])
            if held['pid'] is not None:
                eventually(lambda:h.sql(f"SELECT count(*) FROM pg_stat_activity WHERE pid={held['pid']}")=='0')
    h.event('late_poll_forced',forcing='held_reply',pattern=pattern,cap_seconds=LATE_POLL_LIMIT,release_seconds=LATE_POLL_RELEASE,
        held=gate.activated.is_set(),session=held and held['pid'],wait_seconds=ended-started,
        refused=str(refused) if refused else None)
    assert gate.activated.is_set(),'forcing: the proxy never held a poll of the wait'
    assert refused is not None,f'the wait accepted a success its poll returned after the {LATE_POLL_LIMIT} s limit'
    assert message in str(refused),('the wait failed, but not with its limit message',str(refused))
    assert ended-started<LATE_POLL_RELEASE-1,f'the limit did not end the held poll: the wait took {ended-started:.3f} s'
    real=h.sql;returned=[];budgets=[];refused=None;first=True

    def late(sql,*args,**kwargs):
        nonlocal first
        if pattern not in sql:return real(sql,*args,**kwargs)
        # The psql timeout this poll was given against the time left to the limit when it began.
        began=time.monotonic()-started
        budgets.append(dict(began_seconds=began,timeout=kwargs.get('timeout',12),left=LATE_POLL_LIMIT-began))
        if first:
            first=False
            time.sleep(1)
            raise subprocess.CalledProcessError(1,'forced first poll')
        out=real(sql,*args,**kwargs)
        time.sleep(max(0,started+LATE_POLL_RETURN-time.monotonic()));returned.append(time.monotonic()-started)
        return out
    h.sql=late;started=time.monotonic()
    try:
        try:wait(LATE_POLL_LIMIT,None)
        except AssertionError as error:refused=error
    finally:
        ended=time.monotonic();del h.sql
    h.event('late_poll_forced',forcing='late_return',pattern=pattern,cap_seconds=LATE_POLL_LIMIT,return_seconds=LATE_POLL_RETURN,
        returned_seconds=returned,budgets=budgets,wait_seconds=ended-started,refused=str(refused) if refused else None)
    assert returned and returned[0]>=LATE_POLL_LIMIT,('forcing: no poll of the wait returned after the limit',returned)
    assert refused is not None,f'the wait accepted a success its poll returned after the {LATE_POLL_LIMIT} s limit'
    assert message in str(refused),('the wait failed, but not with its limit message',str(refused))
    assert len(budgets)>1 and 1<=budgets[1]['began_seconds']<LATE_POLL_LIMIT,('forcing: no retry started inside the reduced budget',budgets)
    # The wait starts its own clock just after `started`, so its time left may exceed ours by that much.
    assert all(b['timeout']<=b['left']+.05 for b in budgets),('a poll was given more than the time left to the limit',budgets)


def late_window_poll(w):
    """pvr-ytnq: window_wait's first poll begins inside its limit and returns the awaited status
    after it. The status awaited is a delete's success, recorded before the wait starts, so no
    machine stays live; on its own account, retired afterwards, as its samples stay."""
    from w6 import create,deletion
    from w6_edges import window_wait
    saved=dedicated_account(w,'sim-late-window-poll')
    try:
        t,_,machine=create(w,'late-window-poll')
        op=deletion(w,t,machine,'late-window-poll-delete')
        w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
        late_poll(w,lambda cap,port:window_wait(w,op,'succeeded',cap=cap,port=port),
            "'eligible_at',COALESCE(o.mutation_wait_ended_at",f"{op} not succeeded within the {LATE_POLL_LIMIT} s limit")
    finally:
        retire(w,'sim-late-window-poll',saved)
        # Listing refresh selects catalogue entries by capability, even with no status row.
        w.h.sql("""UPDATE provisiond.provider_accounts
            SET descriptor=jsonb_set(descriptor,'{capabilities}','[]')
            WHERE account='sim-late-window-poll';
            DELETE FROM provisiond.offer_listings WHERE provider_account='sim-late-window-poll'""")
        # Workflow and the preceding wide-window case both supply the standard offer for every
        # existing account. Remove the new account's entry from that simulator setting as well.
        restored=w.provider_control(offers={account:[w.offer] for account in saved})
        assert restored.get('ok') is True,'forcing: the simulator did not restore its offers'


CHANNELS_FORCED={'w6_channels_skipped_passes':skipped_passes,'w6_channels_aged_wait_end':aged_wait_end,
                 'w6_channels_unsearched_close':unsearched_close}
EPISODE_FORCED={'w6_episode_order_wide_window':wide_window,'w6_window_wait_late_poll':late_window_poll}
