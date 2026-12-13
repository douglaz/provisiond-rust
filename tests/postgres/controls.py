"""Required small defect controls; exact assertions and observed activation only."""
import json
from pathlib import Path
from harness import ROOT, cap_check
import tempfile

CONTROLS=[
    ('w7_retry_reset','w7','w7_continuation','STO-56 same-ID establishment must preserve committed steps=2','w7_progress_retry_observed'),
    ('w7_lossless_restart','w7','w7_lossless','STO-54 lossless promotion must establish incident before component startup','w7_lossless_incident_observed'),
    ('w7_no_ack','w7','w7_lossless','STO-54 no component may start before synchronous incident acknowledgment','w7_no_ack_observed'),
    ('w7_supersession_inherits','w7','w7_supersession','STO-56 supersession must start fresh progress and null grace','w7_supersession_observed'),
    ('w7_finite_guess','w7','w7_reporting','STO-54 bare timestamp or LSN must not establish finite loss duration','w7_reporting_observed'),
    ('w6_blind_repeat','w6','w6_positive','one purchase/no repeated order','w6_lost_reply_activated'),
    ('w6_non_exact','w6','w6_conflicting','exact-correlator/no-attachment','w6_exact_observed'),
    ('w6_release_timeout','w6','w6_empty','original-reservation-preserved before negative window','w6_lost_reply_activated'),
    ('w6_skip_startup','w6','w6_startup','interrupted-running-row classification/count','w6_startup_observed'),
    ('w6_one_channel','w6','w6_channels','resolution searches every declared channel','w6_channel_union_search'),
    ('w6_incomplete_complete','w6','w6_channels','incomplete channel cannot establish absence','w6_incomplete_channel_search'),
    ('w5_observer_run','w5','w5_accounting_failure_run','OPS-49 observer failure must close an established SyncRep sample run','w5_observer_run_closure_observed'),
    ('w5_stop_reset','w5','w5_stop_record','OPS-21 later stop arbitration must preserve original absolute deadline','w5_later_stop_arbitration_observed'),
    ('w5_generation','w5','w5_generation_record','OPS-50 stale generation record must refuse without retry','w5_generation_observed'),
    ('w5_checkout','w5','w5_retained_checkouts','STO-7 HTTP cancellation must retain original sent-COMMIT checkout','w5_checkout_retention_observed'),
    ('w5_blind_retry','w5','w5_accepted_lost','OPS-12 lost reply must not dispatch a second purchase','w5_blind_retry_observed'),
    ('w4_atomic','workflow','w4_atomic','rail payment and credit must be atomic','w4_payment_atomicity_observed'),
    ('w4_ack','workflow','w4_ack','step 8 must be acknowledged before provider mutation','defect_ack_boundary_observed'),
    ('w4_overload','workflow','w4_overload','overload must precede request business BEGIN','defect_overload_entry_observed'),
    ('execute_cancel','corrections','execute_cancel','cancelled execute must close retained transaction transport','execute_cancellation_observed'),
    ('checkout','corrections','checkout','whole checkout exceeded 250ms plus 150ms scheduling tolerance','whole_checkout_observed'),
    ('caller_sql','corrections','caller_sql','caller SQL must not change protected settings','caller_sql_policy_observed'),
    ('commit_setting','corrections','commit_setting','lowered synchronous_commit must be rejected before COMMIT','precommit_corruption_observed'),
    ('notices','corrections','notices','notice retention must remain capped at 16','notice_retention_observed'),
    ('notice_sticky','corrections','notice_sticky','COMMIT warning after notice cap must remain unresolved','commit_warning_after_flood_observed'),
    ('verify_cancel','corrections','verify_cancel','cancelled verification must close before reply release','verification_cancellation_observed'),
    ('generation','core','generation','stale engine generation must refuse transaction','stale_generation_observed'),
    ('claim_guard','core','claims','stale claim must affect zero rows','stale_claim_guard_observed'),
    ('payment_atomic','core','money','payment and credit must be atomic','payment_split_intermediate_observed'),
    ('claim_cancel','core','claim_cancel','cancelled claim must retain a registered worker owner','claim_cancellation_observed'),
    ('defer_cancel','core','defer_cancel','acknowledged cancelled defer must retire original worker capacity','defer_cancellation_observed'),
    ('licensing_stop','core','licensing_stop','stopped licensing must not enter provider execution','licensing_stop_observed'),
    ('outcome_stop','core','outcome_stop','returned outcome must win over stale cancellation snapshot','outcome_stop_observed'),
    ('deadline','core','deadline','record deadline must exit without a polled waiter','record_deadline_observed'),
    ('lock_observers','core','lock_observers','one lock loss must land records before exit','concurrent_lock_observers_observed'),
    ('surface','core','surface','unfenced transaction must refuse engine-only business methods','unfenced_engine_method_observed'),
    ('predispatch','core','predispatch','live pre-dispatch create must fail despite licensing marker','live_create_position_observed'),
    ('startup_order','core','startup','STO-13 unsupported real startup must precede protected entry','real_startup_schema_observed'),
    ('terminal_zero','core','terminal_zero','zero-row stop must report refusal and end stale execution','terminal_zero_observed'),
    ('terminal_capacity','core','terminal_capacity','completed stop must retire worker capacity','terminal_capacity_observed'),
    ('loss_stop','core','loss_stop','user stop after detected loss must take later-stop exit','user_stop_after_loss_observed'),
    ('queued_claim','core','queued_claim','queued claim must not dispatch BEGIN after detected lock loss','queued_claim_observed'),
    ('queued_claim_pool','core','queued_claim_pool','queued claim must not dispatch BEGIN after detected lock loss','queued_claim_observed'),
    ('replacement_outcome','core','replacement_outcome','replacement claim must refuse settlement without its own outcome','replacement_outcome_publication_observed'),
    ('displaced_record','core','displaced_record','displaced pending record expiry must name its operation','displaced_record_expiry_observed'),
    ('lock_record_reset','core','lock_observers','lock-loss fanout must retain original record identity and absolute deadline','concurrent_lock_observers_observed'),
]


def controls(seed,evidence,case=None):
    cap_check()
    required=CONTROLS
    if case is not None:
        prefix=case.removesuffix('_controls')+'_'
        required=[c for c in CONTROLS if c[0].startswith(prefix)]
        if not required:
            raise ValueError(f'unknown or empty control group: {case}')
    root=Path(tempfile.mkdtemp(prefix='controls-',dir=ROOT))
    results=[]
    # OPS-49: exercise the actual release helper with a retained checkout record,
    # without claiming a runtime leak. Keep these separate from runtime controls.
    from w5_release_control import sensitivity
    release_probe=sensitivity(root)
    if release_probe['result']!='pass':return 1
    from runner import children
    jobs=[]
    for defect,phase,child_case,assertion,observation in required:
        raw=root/(defect+'.json')
        command=['python3','tests/postgres/harness.py','--phase',phase,'--case',child_case,
                 '--defect',defect,'--seed',str(seed),'--evidence',str(raw)]
        jobs.append((command,raw,None))
    for (defect,phase,child_case,assertion,observation),child in zip(required,children(jobs),strict=True):
        raw=root/(defect+'.json')
        command=['python3','tests/postgres/harness.py','--phase',phase,'--case',child_case,
                 '--defect',defect,'--seed',str(seed),'--evidence',str(raw)]
        manifest=json.loads(raw.read_text()) if raw.exists() else {}
        events=manifest.get('events',[])
        failures=[e for e in events if e['event']=='failure']
        cleanup=[e for e in events if e['event']=='cleanup_complete']
        observed=[e for e in events if e['event']==observation]
        valid=(child['exit_status']==1 and len(failures)==1 and failures[0].get('type')=='AssertionError'
            and failures[0].get('message')==assertion and cleanup and cleanup[-1]['result']=='pass' and observed)
        if defect=='w7_retry_reset':valid=valid and observed[-1]['before']['steps_completed']==2 and observed[-1]['after']['steps_completed']==0
        if defect=='w7_lossless_restart':valid=valid and observed[-1]['record'] is None and observed[-1]['three_rows_survived'] is True
        if defect=='w7_no_ack':valid=valid and observed[-1]['component_launch_blocked'] is False and observed[-1]['launched_pid'] is not None and observed[-1]['incident_acknowledged'] is False and observed[-1]['replacement_standby_absent'] is True and observed[-1]['startup_work'] is True and observed[-1]['generation_commit_waited_in_syncrep'] is True and observed[-1]['establishment_exit']!=0
        if defect=='w7_supersession_inherits':valid=valid and observed[-1]['before']['steps_completed']==3 and observed[-1]['after']['steps_completed']==3
        if defect=='w7_finite_guess':valid=valid and observed[-1]['finite_duration'] is True
        if defect=='w6_blind_repeat':valid=valid and observed[-1].get('accepted_count')==2 and observed[-1].get('reply_delivered') is False
        if defect=='w6_non_exact':valid=valid and observed[-1].get('search')=='wrong' and observed[-1].get('attached') is True
        if defect=='w6_release_timeout':valid=valid and observed[-1]['snapshot']['commitment']['state']=='closed' and observed[-1]['snapshot']['commitment']['reserved_sats']==0
        if defect=='w6_skip_startup':valid=valid and observed[-1].get('found')==0 and observed[-1].get('status')=='running' and observed[-1].get('closed_marker') is True
        if defect=='w6_one_channel':valid=valid and observed[-1].get('searched_channels')==['orders']
        if defect=='w6_incomplete_complete':
            valid=valid and observed[-1]['alternate']['incomplete_reply'] is True and observed[-1]['absent_recorded'] is True and observed[-1]['resolution']=='absent'
        if defect=='w5_observer_run':
            activated=observed[-1] if observed else {}
            valid=valid and activated.get('real_syncrep') is True and activated.get('established_run') is True and activated.get('run_still_open') is True and activated['closure']['before']==activated['closure']['after']
        if defect=='w5_stop_reset':
            valid=valid and observed[-1]['after']['record']['deadline']!=observed[-1]['original']['deadline'] and observed[-1]['after']['fatal'] is False and observed[-1]['after']['error'] is None
        if defect=='w5_generation':
            valid=valid and observed[-1].get('refused') is False and observed[-1].get('unsafe_record') is True and observed[-1].get('unequal_checks')
        if defect=='w5_checkout':
            valid=valid and observed[-1].get('retained') is False and observed[-1].get('ownership',{}).get('pooled_checkout_held') is False and observed[-1].get('ownership',{}).get('transport_dead') is False and observed[-1].get('syncrep') is True and observed[-1].get('cancelled') is True and observed[-1].get('api_alive') is True
        if defect=='w5_blind_retry':
            valid=valid and observed[-1].get('orders')==2 and observed[-1].get('resources')==2 and observed[-1].get('accepted')==2 and observed[-1].get('retry_activated') is True and observed[-1].get('reply_dropped') is True
        if defect=='caller_sql':valid=valid and observed[-1].get('observed_synchronous_commit')=='off'
        if defect in ('payment_atomic','w4_atomic'):valid=valid and observed[-1].get('counts')=='0:1'
        if defect=='claim_guard':valid=valid and observed[-1].get('affected') is True
        if defect=='defer_cancel':
            activation=observed[-1] if observed else {}
            valid=valid and activation.get('cancelled') is True and activation.get('process_survived') is True and activation.get('commit_completion_observed') is True and activation.get('durable_state')=='queued:1' and activation.get('held_owners')==dict(workers=1,available_slots=2) and activation.get('after_cancel')==activation.get('held_owners') and activation.get('completed_owners')==activation.get('held_owners') and activation.get('no_stop_or_simulator_effect') is True
            valid=valid and any(e['event']=='fault_activated' and e.get('direction')=='commit_reply' and e.get('session')==activation.get('session') for e in events)
        if defect=='generation':valid=valid and observed[-1].get('refused') is False
        if defect=='queued_claim_pool':valid=valid and observed[-1].get('window')=='pool' and observed[-1].get('forbidden_entry') is True
        if defect=='replacement_outcome':valid=valid and observed[-1].get('simulator_calls_before_release')==1 and observed[-1].get('replacement_settlement_reply',{}).get('ok') is True and observed[-1].get('unchanged_after_attempt') is False
        result='expected negative demonstration' if valid else 'fail'
        results.append(dict(defect=defect,result=result,exit_status=child['exit_status'],wall_seconds=child['wall_seconds'],intended_assertion=assertion))
        if valid:
            manifest.update(result=result,negative_command_exit_status=1,intended_assertion=assertion)
            for scenario in manifest.get('scenarios',[]):
                if scenario['result']=='fail':scenario['result']='expected negative demonstration'
            # The raw child retains its actual fail. The final red manifest records
            # why the parent recognizes that precise failure as the expected control.
            if evidence:
                path=evidence.parent/(('w6-red-' if defect.startswith('w6_') else 'w5-red-' if defect.startswith('w5_') else 'w4-red-' if defect.startswith('w4_') else 'w3-red-')+defect+'.json')
                manifest['command']=['nix','develop','--command',*command[:-1],'<run-dir>/control-manifest.json']
                path.write_text(json.dumps(manifest,indent=2)+'\n')
                results[-1]['evidence']=str(path)
    from candidate_reds import controls as candidate_controls
    candidates=candidate_controls(root,seed) if case is None else []
    status=0 if (len(results)==len(required) and all(r['result']=='expected negative demonstration' for r in results)
                 and all(r['result']=='expected negative demonstration' for r in candidates)) else 1
    if evidence:
        evidence.write_text(json.dumps(dict(result='pass' if status==0 else 'fail',controls=results,candidate_regressions=candidates,release_assertion_sensitivity=release_probe),indent=2)+'\n')
    print(json.dumps(dict(result='pass' if status==0 else 'fail',controls=results)),flush=True)
    return status
