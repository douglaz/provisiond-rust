"""Reached OPS-41/48 and LDG-38/72 edges, using real lifecycle prefixes."""
import concurrent.futures
import json
import math
import time
from datetime import datetime,timezone,timedelta


def created(w,suffix):
    """w6.create, keeping a create that never reaches succeeded in the failure record (pvr-rjtp):
    its final status and error, and any provider read the engine traced as failed for it."""
    from w5 import admit
    w.stop_engine();_,_,op=admit(w,suffix)
    w.provider_control(mode='normal');w.start_engine()
    try:w.wait_status(op,'succeeded')
    except AssertionError as error:
        final=json.loads(w.h.sql(f"SELECT jsonb_build_object('status',status,'error',error) FROM provisiond.operations WHERE id='{op}'"))
        reads=[e for e in w.events('engine','provider_read_failed') if e.get('operation')==op]
        w.h.event('w6_create_not_succeeded',operation=op,status=final['status'],error=final['error'],read_failures=reads)
        raise AssertionError(f"create {op} did not reach succeeded: status={final['status']} error={final['error']} failed reads={reads}") from error
    w.stop_engine()
    return op


def measurement(w):
    from w5 import external
    samples=[]
    for i in range(20):
        op=created(w,'allocation-sample-'+str(i))
        facts=external(w,op)
        accepted=next(e for e in facts if e['stage']=='accepted')
        allocated=next(e for e in facts if e['stage']=='resource_created')
        samples.append(dict(operation=op,account=accepted['account'],accepted_ns=accepted['monotonic_ns'],allocated_ns=allocated['monotonic_ns'],seconds=(allocated['monotonic_ns']-accepted['monotonic_ns'])/1e9))
    maximum=max(s['seconds'] for s in samples)
    negative=math.ceil(maximum)+59
    assert negative==60,'measured allocation plus disclosed conservative margin must fit the declared negative window'
    observed=json.loads(w.h.sql("SELECT jsonb_agg(to_jsonb(p)) FROM provisiond.provider_observations p"))
    assert len(observed)>=20
    w.h.event('w6_allocation_measurement',samples=samples,sample_size=20,worst_seconds=maximum,negative_seconds=negative,
        derivation='ceiling of worst ordinary local allocation plus 59 seconds conservative margin',
        visibility=dict(declared_seconds=1,status='unmeasured conservative bound; no re-declaration',ordinary_samples=observed),
        boundary='durably recorded independent acceptance to resource creation; request-to-observation retained separately')


def window_wait(w,op,status,allowance=20,cap=180,port=None):
    """pvr-8y4k, PRV-36/STO-53: wait for a status that only op's resolution read can set. The engine
    takes that read once the account's effective visibility window, max(declared, longest recorded
    dispatch-to-observation), has passed since op's wait end (reconcile_delete, reconciliation.rs),
    and a recorded sample can widen the window at any time. Each poll re-reads the window; the wait
    allows `allowance` seconds after the later of its own start and the current eligible instant,
    never less than the earlier fixed wait of `allowance` seconds. `cap` seconds from the start is
    the one absolute limit, however far the window widens. pvr-ytnq: no poll runs past it (each
    poll's psql timeout is the time left), and a success counts only from a poll that ended inside
    it. `port` is test setup only: it sends the polls through the harness proxy."""
    import subprocess
    started=time.monotonic();since='clock_timestamp()';state=None;poll=None
    def left():
        # The one absolute limit: the time left to it, or the wait fails with its limit message,
        # whatever the last poll returned.
        elapsed=time.monotonic()-started
        if elapsed<cap:return cap-elapsed
        w.h.event('w6_window_wait_limit',operation=op,status=status,cap_seconds=cap,elapsed_seconds=elapsed,last_poll=poll)
        raise AssertionError((f"{op} not {status} within the {cap} s limit",state))
    while True:
        timeout=min(12,left());poll=dict(began_seconds=time.monotonic()-started,timeout_seconds=timeout)
        try:state=json.loads(w.h.sql(f"""SELECT jsonb_build_object('status',o.status,'now',clock_timestamp(),'since',{since},
            'wait_end',COALESCE(o.mutation_wait_ended_at,o.updated_at),'effective_seconds',v.seconds,
            'eligible_at',COALESCE(o.mutation_wait_ended_at,o.updated_at)+v.seconds*interval '1 second',
            'over',clock_timestamp()>=greatest({since},COALESCE(o.mutation_wait_ended_at,o.updated_at)+v.seconds*interval '1 second')+{allowance}*interval '1 second')
            FROM provisiond.operations o JOIN provisiond.provider_accounts a ON a.account=o.provider_account
            CROSS JOIN LATERAL (SELECT greatest(COALESCE((a.descriptor->>'visibility_seconds')::numeric,1),
              COALESCE((SELECT max(extract(epoch FROM p.observed_at-p.dispatched_at)) FROM provisiond.provider_observations p
                WHERE p.provider_account=o.provider_account),0)) AS seconds) v WHERE o.id='{op}'""",timeout=timeout,port=port))
        except (subprocess.SubprocessError,OSError):
            # As harness.eventually does, a failed poll is retried, within the absolute limit.
            poll.update(ended_seconds=time.monotonic()-started,failed=True)
            time.sleep(.05);continue
        poll.update(ended_seconds=time.monotonic()-started,status=state['status'])
        left()
        since=f"'{state['since']}'::timestamptz"
        if state['status']==status:
            w.h.event('w6_window_wait',operation=op,status=status,allowance_seconds=allowance,cap_seconds=cap,
                elapsed_seconds=time.monotonic()-started,**{k:state[k] for k in ('since','now','wait_end','effective_seconds','eligible_at')})
            return state
        assert not state['over'],(f"{op} not {status} within {allowance} s of its current eligible instant",state)
        time.sleep(.05)


def wide_window(w,op,seconds=30):
    """pvr-8y4k forcing, test setup only: record one dispatch-to-observation sample of `seconds` on
    op's account, as a slow create would, so its effective window exceeds the earlier fixed 20 s
    wait. Samples are append-only (STO-53), so the case runs on its own account."""
    import uuid
    w.h.sql(f"INSERT INTO provisiond.provider_observations SELECT provider_account,'{uuid.uuid4()}',clock_timestamp()-{seconds}*interval '1 second',clock_timestamp() FROM provisiond.operations WHERE id='{op}'")
    w.h.event('w6_forced_window',operation=op,sample_seconds=seconds,basis='one recorded sample widens the account window; declaration and ordinary bounds unchanged')


def episode_order(w,widen=False,suffix=''):
    from w6 import create,operator,operation_state,proof
    from core import core_probe
    from harness import eventually
    from w5 import external,events
    # A concurrent join invokes the production helper through two fenced store units.
    w.h.run(['cargo','build','--example','core-probe','--features','store-test-hooks','--locked'],timeout=120)
    t,_,machine=create(w,'episode-order')
    p=core_probe(w.h);p.command('engine_start')
    joined=p.command('join_cleanup '+machine)['value']['episodes'];p.finish()
    assert joined[0]==joined[1]
    episode=joined[0]
    before=json.loads(w.h.sql(f"SELECT to_jsonb(e) FROM provisiond.episodes e WHERE id='{episode}'"))
    assert set(before['reasons'])=={'late_attach_cleanup','tenant_suspended'}
    cleanup=before['current_operation_id']
    # A historical suspension reason is not current suspension. Step 3 finds the
    # real prepaid unit/funding and aborts, even though reason contains suspended.
    w.start_engine();w.wait_status(cleanup,'succeeded');w.stop_engine()
    funded=operation_state(w,cleanup)
    assert funded['episodes'][0]['close_reason']=='funded' and funded['machine']['destroy_committed'] is None
    assert funded['operation']['write_started_at'] is None and not external(w,cleanup)
    # A queued, never-fenced operator retry must re-derive funding, not use origin
    # alone as the step-2 exemption. API-64's fresh attempt remains same episode.
    p=core_probe(w.h);p.command('engine_start');episode=p.command('join_cleanup '+machine)['value']['episodes'][0];p.finish()
    op=w.h.sql(f"SELECT current_operation_id FROM provisiond.episodes WHERE id='{episode}'")
    fail=w.control/'fail-step-101';fail.touch();w.start_engine();w.wait_status(op,'failed');w.stop_engine();fail.unlink()
    assert operation_state(w,op)['machine']['destroy_committed'] is None
    retried=operator(w,f'/v1/episodes/{episode}/actions/retry',{'reason':'never-fenced test'},'never-fenced-retry'+suffix)
    fresh=retried['current_operation_id'];w.start_engine();w.wait_status(fresh,'succeeded');w.stop_engine()
    assert operation_state(w,fresh)['episodes'][-1]['state']=='closed'
    assert not external(w,fresh),'never-fenced operator origin alone must not force destruction'
    # A currently suspended attempt reaches step 2, becomes uncertain, resolves
    # not_applied into stalled, then has a keep/retry race serialized by tenant.
    w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{t['tenant_id']}'")
    p=core_probe(w.h);p.command('engine_start');episode=p.command('join_cleanup '+machine)['value']['episodes'][0];p.finish()
    op=w.h.sql(f"SELECT current_operation_id FROM provisiond.episodes WHERE id='{episode}'")
    barrier=w.h.root/'provider/hold-reconciliation';barrier.touch()
    proof(w,op,delete='acceptance_not_applied');w.start_engine();w.wait_status(op,'needs_reconciliation')
    assert next(e for e in operation_state(w,op)['episodes'] if e['id']==episode)['state']=='uncertain'
    if widen:wide_window(w,op)
    w.stop_engine();w.start_engine();barrier.unlink();window_wait(w,op,'failed');w.stop_engine()
    stalled=operation_state(w,op)
    assert next(e for e in stalled['episodes'] if e['id']==episode)['state']=='stalled'
    # No timer retry may issue another deletion while stalled.
    calls=len([e for e in external(w,op) if e['stage']=='delete_accepted'])
    w.start_engine();time.sleep(1.2);w.stop_engine()
    assert calls==len([e for e in external(w,op) if e['stage']=='delete_accepted'])==1
    from workflow import http
    def action(verb):
        body={'operator_ref':'race-keep'} if verb=='keep' else {'reason':'race retry'}
        return http(w.h.ports[7],'POST',f'/v1/episodes/{episode}/actions/{verb}',body,w.operator_tokens[0],'race-'+verb+suffix)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(action,['keep','retry']))
    assert sorted(r[0] for r in results)==[200,409]
    state=operation_state(w,op)
    current=next(e for e in state['episodes'] if e['id']==episode)
    if current['state']!='closed':
        fresh=current['current_operation_id'];proof(w,fresh,delete='reject')
        w.start_engine();w.wait_status(fresh,'failed');w.stop_engine()
        operator(w,f'/v1/episodes/{episode}/actions/keep',{'operator_ref':'race-finish'},'race-finish-key'+suffix)
    w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary='concurrent reason join; ordered funded abort; never-fenced retry; uncertain-not_applied-stalled; no timer retry; keep/retry race',snapshot=operation_state(w,op),race_statuses=[r[0] for r in results],provider=external(w,op))
    for verb in ('abandoned','applied'):
        p=core_probe(w.h);p.command('engine_start');episode=p.command('join_cleanup '+machine)['value']['episodes'][0];p.finish()
        op=w.h.sql(f"SELECT current_operation_id FROM provisiond.episodes WHERE id='{episode}'")
        barrier.touch();proof(w,op,delete='acceptance_applied' if verb=='applied' else 'unknown')
        w.start_engine();w.wait_status(op,'needs_reconciliation');w.stop_engine()
        operator(w,f'/v1/operations/{op}/actions/resolve',{'resolution':verb,'operator_ref':'episode-'+verb},'episode-resolve-'+verb+suffix)
        final=operation_state(w,op)
        closed=next(e for e in final['episodes'] if e['id']==episode)
        assert closed['state']=='closed' and closed['close_reason']==('resource_gone' if verb=='applied' else 'abandoned')
        assert final['machine']['destroy_committed'] is None
        for action,body in [('retry',{'reason':'late retry'}),('keep',{'operator_ref':'late-keep'})]:
            operator(w,f'/v1/episodes/{episode}/actions/{action}',body,'closed-'+verb+'-'+action+suffix,status=409)
        w.start_engine();barrier.unlink();time.sleep(1.2);w.stop_engine()
        assert next(e for e in operation_state(w,op)['episodes'] if e['id']==episode)==closed,'a permanent episode close must survive later attempts and account observations'
        w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary='uncertain episode '+verb+' closes permanently; late keep/retry refused',snapshot=operation_state(w,op),provider=external(w,op))



def cleanup_pricing(w):
    """OPS-41: an unfunded cleanup at a rate above the recurring quote limit reaches dispatch."""
    from w5 import external
    from w6 import create, operation_state
    from w7 import seed_cleanup

    tenant, _, machine = create(w, 'cleanup-pricing')
    w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark=clock_timestamp() WHERE subject_id='{machine}'")
    old_rate = w.h.sql("SELECT value::text FROM provisiond.rates WHERE currency='USD'")
    w.h.sql("UPDATE provisiond.rates SET value=value||'{\"rate_num\":10000000000000000}' WHERE currency='USD'")
    op, episode = seed_cleanup(w, tenant, machine, 'cleanup-pricing')
    w.start_engine()
    w.wait_status(op, 'succeeded')
    w.stop_engine()
    w.h.sql(f"UPDATE provisiond.rates SET value='{old_rate}' WHERE currency='USD'")
    state = operation_state(w, op)
    assert state['machine']['state'] == 'deleted'
    assert any(e['stage'] == 'delete_accepted' for e in external(w, op))
    assert next(e for e in state['episodes'] if e['id'] == episode)['close_reason'] == 'resource_gone'


def meter_edges(w):
    from w6 import create,deletion,operation_state
    clamp_native_beyond_bigint(w)
    # A no-rate span crosses a UTC month and a duplicate unavailable verdict.
    # It must be one native-only deficiency, with each period's no-entry mark.
    t,_,machine=create(w,'meter-outage-month')
    start=datetime.now(timezone.utc).replace(day=1,hour=0,minute=0,second=0,microsecond=0)-timedelta(seconds=30)
    until=start+timedelta(seconds=60)
    rate=json.loads(w.h.sql("SELECT value FROM provisiond.rates WHERE currency='USD'"))
    w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark='{start.isoformat()}',billing_period='{start:%Y-%m}' WHERE subject_id='{machine}'")
    w.h.sql("UPDATE provisiond.fixture_rate_history SET accepted_at='%s' WHERE currency='USD'"%((start-timedelta(hours=1)).isoformat()))
    for instant,available in [(start-timedelta(seconds=1),False),(start+timedelta(seconds=10),False),(until,True)]:
        w.h.sql("INSERT INTO provisiond.fixture_rate_history(currency,accepted_at,value,available) VALUES('USD','%s','%s',%s)"%(instant.isoformat(),json.dumps(rate),str(available).lower()))
    op=deletion(w,t,machine,'meter-month-key');w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    state=operation_state(w,op)
    outages=[d for d in state['deficiencies'] if d['cause']=='rate_outage']
    assert len(outages)==1 and outages[0]['absorbed_seconds']==60
    from w6_blocking import deficiency_fields
    deficiency_fields(w,op,state)
    assert outages[0]['rate_num'] is None and outages[0]['rate_den'] is None and outages[0]['native_minor']>0
    assert len(state['meter'])==2
    assert all(0<=int(m['credit_num'])<int(m['credit_den']) for m in state['meter'])
    assert all(e['billing_period'] and e['increment_end'] for e in state['ledger'] if e['kind']=='usage_debit')
    w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary='exit split at UTC month and durable rate acceptance; one maximal native-only outage',snapshot=state,clock=dict(start=start.isoformat(),returned=until.isoformat()))
    # One-sided audit uses the entry key's end; it must detect a mark behind an
    # actual usage debit without reconstructing the credit from ledger totals.
    w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark=(SELECT max(increment_end)-interval '1 second' FROM provisiond.ledger_entries WHERE machine_id='{machine}') WHERE subject_id='{machine}' AND billing_period=(SELECT max(billing_period) FROM provisiond.ledger_entries WHERE machine_id='{machine}' AND kind='usage_debit')")
    assert int(w.h.sql('SELECT provisiond.audit_machine_meters()'))>=1
    assert w.h.sql(f"SELECT meter_quarantined FROM provisiond.machines WHERE id='{machine}'")=='t'
    w.h.event('w6_meter_high_water_audit',machine=machine,usage_keys=[e['idempotency_key'] for e in state['ledger'] if e['kind']=='usage_debit'],alert=True)
    # Explicit post-migration/import audit runs outside posting, detects corrupt
    # credit, quarantines only this subject and still allows the real delete.
    t,_,machine=create(w,'meter-quarantine')
    w.h.sql(f"UPDATE provisiond.meter_totals SET credit_num=2,credit_den=1,high_water_mark=clock_timestamp()-interval '1 minute' WHERE subject_id='{machine}'")
    assert int(w.h.sql('SELECT provisiond.audit_machine_meters()'))>=1
    # Existing open outage evidence may close at exit, while quarantine keeps
    # every meter row and ledger entry untouched and opens no new deficiency.
    w.h.sql(f"INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,subject_kind,subject_id,operation_id,cause,native_minor,currency,clamped_sats,idempotency_key,absorbed_from) SELECT provider_account,id,'machine',id,gen_random_uuid(),'rate_outage',0,'USD',NULL,'quarantined-open-outage',clock_timestamp()-interval '30 seconds' FROM provisiond.machines WHERE id='{machine}'")
    op=deletion(w,t,machine,'quarantine-delete-key');before=operation_state(w,op)
    w.start_engine();w.wait_status(op,'succeeded');w.stop_engine();after=operation_state(w,op)
    assert before['meter']==after['meter'] and before['ledger']==after['ledger']
    assert after['machine']['meter_quarantined'] and after['machine']['state']=='deleted'
    assert len(before['deficiencies'])==len(after['deficiencies'])==1
    outage=after['deficiencies'][0]
    assert outage['absorbed_until']==after['machine']['meter_stopped_at'] and outage['absorbed_seconds']>=30
    assert outage['native_minor']>0 and outage['rate_num'] is None and outage['rate_den'] is None
    deficiency_fields(w,op,after)
    assert w.h.sql(f"SELECT count(*) FROM provisiond.meter_alerts WHERE machine_id='{machine}'")=='1'
    w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary='explicit range audit quarantines; deletion records stop with unchanged meter evidence',before=before,snapshot=after)
    whole_valued_credit(w)
    clamp_beyond_wire_range(w)
    runway_over_timestamptz_range(w)


def clamp_native_beyond_bigint(w):
    """LDG-31/38, STO-37: apportion a native cost above bigint at the exact exit boundary."""
    from w6 import create, deletion, operation_state

    tenant, _, machine = create(w, 'clamp-native-range')
    h = w.h
    account = f"SELECT provider_account FROM provisiond.machines WHERE id='{machine}'"
    descriptor = h.sql(f"SELECT descriptor::text FROM provisiond.provider_accounts WHERE account=({account})")
    month = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = month - timedelta(hours=1)
    start = end - timedelta(hours=4)
    rate = dict(w.rate, currency='EUR', rate_num=1, rate_den=10**9, margin_bps=0, haircut_bps=0,
                observed_at=start.isoformat())
    h.sql(f"""UPDATE provisiond.machines SET state='cancellation_scheduled', effective_cancellation_date='{end.isoformat()}',
          native_terms=native_terms||jsonb_build_object('rate','{json.dumps(rate)}'::jsonb,
            'offer',native_terms->'offer'||'{{"currency":"EUR","recurring_price":"30000000000000000.00"}}')
          WHERE id='{machine}';
        UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{"margin_bps":0}}'
          WHERE account=({account});
        UPDATE provisiond.meter_totals SET high_water_mark='{start.isoformat()}', billing_period='{start:%Y-%m}'
          WHERE subject_id='{machine}';
        INSERT INTO provisiond.ledger_entries(tenant_id,seq,kind,amount_sats,balance_after,idempotency_key)
          SELECT tenant_id,seq+1,'correction',1000000000,balance_after+1000000000,'native-range-topup'
          FROM provisiond.ledger_entries WHERE tenant_id='{tenant['tenant_id']}' ORDER BY seq DESC LIMIT 1;
        UPDATE provisiond.commitments SET reserved_sats=1000000000 WHERE machine_id='{machine}' AND state='open';
        INSERT INTO provisiond.fixture_rate_history(currency,accepted_at,value,available,staleness_bound_seconds)
          VALUES('EUR','{start.isoformat()}','{json.dumps(rate)}',true,18000)""")
    op = deletion(w, tenant, machine, 'clamp-native-range-delete')
    w.start_engine()
    w.wait_status(op, 'succeeded')
    w.stop_engine()
    h.sql(f"UPDATE provisiond.provider_accounts SET descriptor='{descriptor}' WHERE account=({account})")
    state = operation_state(w, op)
    debits = [e for e in state['ledger'] if e['kind'] == 'usage_debit']
    assert [(d['amount_sats'], d['native_minor']) for d in debits] == [(-10**9, 10**18)]
    clamps = [d for d in state['deficiencies'] if d['cause'] == 'clamp_overflow']
    assert [(d['clamped_sats'], d['native_minor']) for d in clamps] == [(11 * 10**9, 11 * 10**18)]
    assert h.sql(f"SELECT native_minor::text FROM provisiond.provider_cost_records WHERE record_id='{clamps[0]['id']}'") == str(11 * 10**18)
    assert [m['high_water_mark'] for m in state['meter']] == [end.isoformat()]
    assert state['machine']['meter_stopped_at'] == end.isoformat()


def whole_valued_credit(w):
    """LDG-38/72: numeric keeps a stored scale, so the reduced credit 1/2 may read back as
    1.00/2.00. The range audit accepts it, and the exit spends it exactly."""
    from w6 import create,deletion,operation_state
    current=json.loads(w.h.sql("SELECT value FROM provisiond.rates WHERE currency='USD'"))
    month=datetime.now(timezone.utc).replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    # Half an hour inside the previous UTC month at 11 satoshis an hour, then no rate. The one-hour
    # freshness bounds of these observations end before the clamp cases' windows open.
    start=month-timedelta(hours=9);end=start+timedelta(minutes=30)
    t,_,machine=create(w,'whole-valued-credit')
    w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark='{start.isoformat()}',billing_period='{start:%Y-%m}',credit_num=1.00,credit_den=2.00 WHERE subject_id='{machine}'")
    stored=f"SELECT credit_num::text||'/'||credit_den::text FROM provisiond.meter_totals WHERE subject_id='{machine}' AND billing_period='{start:%Y-%m}'"
    assert w.h.sql(stored)=='1.00/2.00'
    w.h.sql('SELECT provisiond.audit_machine_meters()')
    assert w.h.sql(f"SELECT meter_quarantined FROM provisiond.machines WHERE id='{machine}'")=='f','LDG-72 the credit is in range'
    w.h.sql(f"UPDATE provisiond.fixture_rate_history SET accepted_at='{(start-timedelta(hours=2)).isoformat()}' WHERE currency='USD'")
    for instant,available in [(start-timedelta(minutes=10),'true'),(end,'false')]:
        w.h.sql(f"INSERT INTO provisiond.fixture_rate_history(currency,accepted_at,value,available) VALUES('USD','{instant.isoformat()}','{json.dumps(current)}',{available})")
    op=deletion(w,t,machine,'whole-valued-credit-key');w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    state=operation_state(w,op)
    # 11/2 satoshis of usage less the 1/2 credit post exactly 5; ignoring the credit would post 6.
    assert [e['amount_sats'] for e in state['ledger'] if e['kind']=='usage_debit']==[-5],('LDG-38 exact debit',state['ledger'])
    assert w.h.sql(stored)=='0/1' and state['machine']['state']=='deleted'
    # Accept the rate again, so the cases that follow can create machines.
    w.h.sql("UPDATE provisiond.rates SET value=value WHERE currency='USD'")
    w.h.event('w6_whole_valued_credit',operation=op,stored='1.00/2.00',customer_debit=5,snapshot=state)


def clamp_beyond_wire_range(w):
    """LDG-31/38, STO-37: a computed debit past the wire's safe integers, then past bigint, then at a
    bigint rate whose reduced customer rate per second is itself past bigint, still debits the 12
    reserved satoshis, records the exact excess and advances the meter."""
    from w6 import create,deletion,operation_state
    current=json.loads(w.h.sql("SELECT value FROM provisiond.rates WHERE currency='USD'"))
    month=datetime.now(timezone.utc).replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    # One cent an hour plus the 10% margin: 10^12, then 2.75*10^15, satoshis per second. The
    # third rate reduces to 98_999_999_999_999_999_989/36_000 and leaves a 3/10 credit.
    for arm,(name,num,den,computed) in enumerate([('safe-integer',36*10**15,11,108*10**14),('bigint',9*10**18,1,297*10**17),
                                                  ('rate-numerator',9*10**18-1,1,297*10**17-3)]):
        # Three hours inside the previous UTC month, so no period boundary splits them on any date.
        # Each arm starts a minute after the last: retained observations are unique, and the earlier
        # arms' one-hour freshness bounds then fall outside this window.
        start=month-timedelta(hours=5)+arm*timedelta(minutes=1);end=start+timedelta(hours=3)
        t,_,machine=create(w,'clamp-past-'+name)
        w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark='{start.isoformat()}',billing_period='{start:%Y-%m}' WHERE subject_id='{machine}'")
        w.h.sql(f"UPDATE provisiond.fixture_rate_history SET accepted_at='{(start-timedelta(hours=2)).isoformat()}' WHERE currency='USD'")
        for instant,rate in [(start-timedelta(hours=1),dict(current,rate_num=num,rate_den=den)),(end,current)]:
            w.h.sql(f"INSERT INTO provisiond.fixture_rate_history(currency,accepted_at,value,available) VALUES('USD','{instant.isoformat()}','{json.dumps(rate)}',true)")
        op=deletion(w,t,machine,'clamp-past-key-'+name);before=operation_state(w,op)
        assert [c['reserved_sats'] for c in before['commitments'] if c['state']=='open']==[12]
        w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
        state=operation_state(w,op)
        key=f"usage:machine:{machine}:{start:%Y-%m}:{end:%Y-%m-%dT%H:%M:%S}.000000Z"
        usage=[e for e in state['ledger'] if e['kind']=='usage_debit']
        assert [(e['amount_sats'],e['idempotency_key']) for e in usage]==[(-12,key)],('LDG-31 reserved satoshis debited once',usage)
        excess=[d for d in state['deficiencies'] if d['idempotency_key']==key]
        assert [(d['cause'],d['clamped_sats'],d['native_minor']) for d in excess]==[('clamp_overflow',computed-12,3)],('LDG-31 exact excess',excess)
        assert w.h.sql(f"SELECT clamped_sats::text FROM provisiond.operator_deficiencies WHERE idempotency_key='{key}'")==str(computed-12)
        assert all(c['state']=='closed' and c['reserved_sats']==0 for c in state['commitments'])
        latest=max(state['meter'],key=lambda m:m['billing_period'])
        assert state['machine']['state']=='deleted' and latest['high_water_mark']==state['machine']['meter_stopped_at']
        w.h.event('w6_clamp_beyond_range',operation=op,arm=name,elapsed_seconds=10800,computed_sats=computed,customer_debit=12,clamped_sats=computed-12,snapshot=state)


def runway_over_timestamptz_range(w):
    """LDG-33: the derivation takes any finite timestamptz mark: BC, before 1970, and past the year
    262142 a common date library stops at. A date PostgreSQL cannot store is refused."""
    from core import core_probe
    from w6 import create
    w.h.run(['cargo','build','--example','core-probe','--features','store-test-hooks','--locked'],timeout=120)
    tenant,_,machine=create(w,'runway-range')
    seed=w.h.sql(f"SELECT high_water_mark::text FROM provisiond.meter_totals WHERE subject_id='{machine}'")
    p=core_probe(w.h);p.command('engine_start');observed=[]
    # CNF-168 / LDG-33 / LDG-15: reprice the same reserved sats below and
    # above their original rate, and observe each new date on the next GET.
    path=f'/v1/machines/{machine}'
    initial=w.request('GET',path,tenant=tenant)['runway_until']
    rate=w.h.sql("SELECT value::text FROM provisiond.rates WHERE currency='USD'")
    commitment=f"SELECT to_jsonb(c) FROM provisiond.commitments c WHERE machine_id='{machine}' AND state='open'"
    reserved=w.h.sql(commitment)
    dates=[]
    for numerator in (5,20):
        w.h.sql(f"UPDATE provisiond.rates SET value=jsonb_set(value,'{{rate_num}}','{numerator}') WHERE currency='USD'")
        p.command('derive_runway '+machine)
        actual=w.request('GET',path,tenant=tenant)['runway_until']
        stored=w.h.sql(f"SELECT provisiond.wire_time(runway_until) FROM provisiond.machines WHERE id='{machine}'")
        assert actual==stored and w.h.sql(commitment)==reserved, 'CNF-168: the next view must show the stored re-derivation without resizing'
        dates.append(datetime.fromisoformat(actual))
    assert dates[0]>datetime.fromisoformat(initial)>dates[1], 'CNF-168: lowering and raising the rate must move the runway in opposite directions'
    w.h.sql(f"UPDATE provisiond.rates SET value='{rate}' WHERE currency='USD'")
    w.h.event('runway_rederived_both_directions',machine=machine,dates=[d.isoformat() for d in dates],initial=initial)
    def derive(mark,check):
        w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark='{mark}' WHERE subject_id='{machine}'")
        before=w.h.sql('SELECT clock_timestamp()::text')
        result=p.command('derive_runway '+machine)['value']
        after=w.h.sql('SELECT clock_timestamp()::text')
        # The runway itself, from the stored inputs by SQL's exact numeric arithmetic.
        seconds,until,holds=json.loads(w.h.sql(f"""SELECT jsonb_build_array(r.seconds,m.runway_until::text,{check})
            FROM provisiond.machines m JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open'
            CROSS JOIN LATERAL (SELECT floor(greatest(0,c.reserved_sats-m.protected_sats)::numeric*m.customer_rate_den/m.customer_rate_num)::bigint AS seconds) r
            CROSS JOIN (SELECT '{before}'::timestamptz AS before,'{after}'::timestamptz AS after,'{mark}'::timestamptz AS mark) i
            WHERE m.id='{machine}'"""))
        assert result['funded'] is True and seconds>0 and holds,('LDG-33 runway',mark,result,seconds,until)
        observed.append(dict(mark=mark,seconds=seconds,runway_until=until))
        return seconds
    for mark in ('1969-12-31 23:59:59.999999+00','4713-01-01 00:00:00+00 BC','4714-11-24 00:00:00+00 BC'):
        derive(mark,"m.runway_until-r.seconds*interval '1 second' BETWEEN i.before AND i.after")
    ahead="m.runway_until=i.mark+r.seconds*interval '1 second'"
    for mark in ('2500-01-01 00:00:00.000001+00','262143-01-02 03:04:05.000007+00','294276-01-01 00:00:00+00'):
        seconds=derive(mark,ahead)
    last="timestamptz '294276-12-31 23:59:59.999999+00'"
    derive(w.h.sql(f"SELECT ({last}-{seconds}*interval '1 second')::text"),ahead+f' AND m.runway_until={last}')
    derive(seed,ahead)
    # One microsecond more has no timestamptz. The refusal ends the engine and keeps the stored date.
    w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark={last}-{seconds}*interval '1 second'+interval '1 microsecond' WHERE subject_id='{machine}'")
    stored=w.h.sql(f"SELECT runway_until::text FROM provisiond.machines WHERE id='{machine}'")
    refused=p.command('derive_runway '+machine,ok=False)
    assert 'outside timestamptz range' in refused['error'],refused
    p.expected_status=71;p.finish()
    assert w.h.sql(f"SELECT runway_until::text FROM provisiond.machines WHERE id='{machine}'")==stored
    w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark='{seed}' WHERE subject_id='{machine}'")
    w.h.event('w6_runway_range',machine=machine,observed=observed,refused=refused['error'])


def default_resolution_witness(initial,current,seen,provider_events,op,now,deadline,budget):
    """PRV-36/STO-53/OPS-27: accept only a bounded, eligible wrong-correlator read."""
    assert now<deadline,('ordinary non-exact resolution search missing within effective-window budget',budget,current)
    # STO-53 is append-only: equal effective windows at the opening and closing
    # snapshots certify a stable cutoff for the captured requests. Widening
    # cannot prove request-time eligibility; fail closed without renewing time.
    assert (current['effective_seconds'],current['eligible_at'])==(initial['effective_seconds'],initial['eligible_at']), \
        'PRV-36 visibility window changed during witness; request-time eligibility unverified'
    reads=[e for e in provider_events if e.get('command')==op
        and e['stage']=='request_received' and e['path']=='/search' and e.get('resolution')]
    earliest=datetime.fromisoformat(initial['eligible_at']).timestamp()
    assert all(e['timestamp']>=earliest for e in reads),'PRV-36 resolution read before effective visibility'
    if seen:
        assert current['remaining_seconds']==0 and reads
        assert seen[-1]['evidence']['matches']==0 and not seen[-1]['evidence']['authoritative']
        assert any(e.get('command')==op and e['stage']=='resolution_evidence_returned'
            and e.get('search')=='wrong' and e['resources'] for e in provider_events)
        return seen[-1],reads
    return None


def default_hooks(w):
    """Ordinary executables exercise every new defect environment without arming it."""
    from w6 import create,lost,pending,proof,one_purchase
    from w5 import events,orders,admit
    from harness import eventually
    h=w.h;w.stop_engine();w.stop_api()
    original=(h.target,h.env,w.builds,w.defect)
    target=h.root/'w6-default-target'
    h.owned_extra_paths=getattr(h,'owned_extra_paths',[])+[target]
    hold=h.root/'provider/hold-reconciliation';paths=[];observed=[]
    try:
        h.target=target;h.env=dict(h.env,CARGO_TARGET_DIR=str(target))
        h.run(['cargo','build','--bins','--locked'],timeout=120)
        w.builds={name:w.build_identity(target/'debug'/name,[]) for name in ('api','engine','migrate')}
        h.config['workflow']['w6_default_builds']=dict(w.builds)
        w.launch_api()
        record_hold=w.control/'hold-reconciliation-record';record_hold.touch();paths.append(record_hold)
        # Real reply loss reaches both retry and premature-release control sites.
        for defect in ('w6_blind_repeat','w6_release_timeout'):
            w.defect=defect
            t,_,op,barrier=lost(w,'ordinary-'+defect,search='incomplete')
            state=pending(w,op);one_purchase(w,op)
            assert state['commitment']['reserved_sats']==43
            barrier.unlink();observed.append(dict(defect=defect,operation=op,orders=1,reserve=43))
        # Wrong exact correlator reaches resolution, but ordinary code never attaches.
        w.defect='w6_non_exact'
        _,_,op,barrier=lost(w,'ordinary-non-exact',search='wrong')
        w.start_engine();barrier.unlink()
        # PRV-36/STO-53: earlier cases retain dispatch-to-observation samples.
        # The first read waits that account's current max from this wait end;
        # the declared one second alone does not bound this witness.
        def window():
            value=json.loads(h.sql(f"""WITH sampled AS MATERIALIZED (SELECT clock_timestamp() AS now),
              current_window AS (SELECT o.id,o.provider_account,o.status,o.resolution,
                COALESCE(o.mutation_wait_ended_at,o.updated_at) AS wait_end,
                (a.descriptor->>'visibility_seconds')::numeric AS declared_seconds,
                s.status AS account_status,p.operation_id AS sample_operation,p.dispatched_at,p.observed_at,
                greatest(COALESCE((a.descriptor->>'visibility_seconds')::numeric,1),
                  COALESCE(extract(epoch FROM p.observed_at-p.dispatched_at),0)) AS effective_seconds
                FROM provisiond.operations o JOIN provisiond.provider_accounts a ON a.account=o.provider_account
                JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account
                LEFT JOIN LATERAL (SELECT * FROM provisiond.provider_observations
                  WHERE provider_account=o.provider_account ORDER BY observed_at-dispatched_at DESC LIMIT 1) p ON true
                WHERE o.id='{op}')
              SELECT to_jsonb(c)||jsonb_build_object('sampled_at',now,
                'age_seconds',extract(epoch FROM now-wait_end),
                'eligible_at',wait_end+effective_seconds*interval '1 second',
                'eligible',now>=wait_end+effective_seconds*interval '1 second',
                'remaining_seconds',greatest(0,effective_seconds-extract(epoch FROM now-wait_end)))
              FROM current_window c CROSS JOIN sampled"""))
            h.event('w6_default_resolution_window',**value)
            assert value['status']=='needs_reconciliation' and value['resolution'] is None
            assert value['account_status']=='healthy'
            return value
        started=time.monotonic();initial=window()
        # Absolute fixture budget: measured remaining wait plus 20 s for a full
        # shared-history pass, capped at 180 s. Widening never renews the budget.
        budget=min(180,math.ceil(initial['remaining_seconds'])+20)
        deadline=started+budget
        h.event('w6_default_resolution_budget',operation=op,budget_seconds=budget,
            completion_allowance_seconds=20,overall_cap_seconds=180,features=w.builds['engine']['features'],
            ignored_control_files=[str(p) for p in paths if p.exists()],initial=initial)
        while True:
            assert w.engine.poll() is None,'ordinary engine exited before resolution search'
            seen=[e for e in events(w.engine,'resolution_search') if e['operation']==op]
            provider_events=w.external()['events']
            # Close the window snapshot after capturing the request evidence so
            # a widening before any captured request cannot escape validation.
            current=window()
            witness=default_resolution_witness(initial,current,seen,provider_events,op,
                time.monotonic(),deadline,budget)
            if witness:
                search,reads=witness
                h.event('w6_default_resolution_observed',operation=op,elapsed_seconds=time.monotonic()-started,
                    initial=initial,current=current,search=search,provider_reads=reads)
                break
            time.sleep(min(.5,max(0,deadline-time.monotonic())))
        assert not pending(w,op)['machines'];w.stop_engine();one_purchase(w,op)
        observed.append(dict(defect=w.defect,operation=op,attached=False))
        # A real interrupted running row plus closed incident marker reaches the
        # ordinary startup pass; no test-hook hold can stage it in these binaries.
        import uuid
        w.defect='w6_skip_startup';hold.touch()
        _,_,op=admit(w,'ordinary-startup')
        effect=h.root/'provider/hold-before-effect';effect.touch();paths.append(effect)
        w.provider_control(mode='normal');p=w.start_engine()
        eventually(lambda:any(e['stage']=='effect_held' for e in w.external()['events'] if e.get('command')==op))
        w.stop_engine();h.sql(f"INSERT INTO provisiond.recovery_incidents(legacy,id,closed_at) VALUES(true,'{uuid.uuid4()}',clock_timestamp())")
        p=w.start_engine()
        assert events(p,'restart_pass_complete')[-1]['running_found']==1
        assert w.status(op)=='needs_reconciliation'
        w.stop_engine();effect.unlink();hold.unlink()
        # Completion barrier distinguishes acceptance and its later allocation.
        eventually(lambda:any(e['stage']=='resource_created' for e in w.external()['events'] if e.get('command')==op))
        observed.append(dict(defect=w.defect,operation=op,running_found=1))
        # The normal binary must also ignore the new delete hold/failure files.
        w.defect=None
        for name in ('hold-step-101','fail-step-102'):
            path=w.control/name;path.touch();paths.append(path)
        t,_,machine=create(w,'ordinary-delete')
        from w6 import deletion
        op=deletion(w,t,machine,'ordinary-delete-key');w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
        assert all(path.exists() for path in paths if path.name!='hold-before-effect')
        h.event('w6_default_observed',features=[],defect_environments=observed,delete_operation=op,control_files_ignored=True)
    finally:
        w.stop_engine()
        w.stop_api()
        for path in paths:
            if path.exists():path.unlink()
        hold.unlink(missing_ok=True)
        h.target,h.env,w.builds,w.defect=original
        w.provider_control(mode='normal');w.launch_api()
