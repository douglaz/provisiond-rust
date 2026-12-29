"""OPS-27/29/30/33: reconciliation through real executables and independent effects."""
import hashlib
import json
from pathlib import Path
import re
import time
from w5 import admit, snapshot, unchanged, external, orders, events, restore_resource

CASES=['w6_measurement','w6_positive','w6_empty','w6_delayed','w6_conflicting','w6_multiple',
       'w6_startup','w6_operator','w6_delete','w6_delete_evidence','w6_episodes','w6_late_attach','w6_gone_reply','w6_exact',
       'w6_account','w6_delete_classification','w6_resolution_reply','w6_exit','w6_channels','w6_episode_order','w6_meter_edges','w6_default_hooks']

def inventory_complete(manifest,required=CASES):
    inventories=[e for e in manifest.get('events',[]) if e.get('event')=='w6_inventory_complete']
    return (manifest.get('result')=='pass' and len(inventories)==1
        and inventories[0]['required']==required and inventories[0]['observed']==required
        and [r['test'] for r in manifest.get('scenarios',[]) if r['test'] in CASES]==required
        and all(r['result']=='pass' for r in manifest.get('scenarios',[]) if r['test'] in CASES)
        and any(e.get('event')=='cleanup_complete' and e.get('result')=='pass' for e in manifest.get('events',[])))

def proof(w,op,**value):
    w.provider_control(evidence=dict(operation=op,**value))

def wait_search(w,op):
    return eventually(lambda:[e for e in w.events('engine','resolution_search') if e['operation']==op])[-1]

def checkpoint(w,op,boundary,**facts):
    remote=external(w,op)
    w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary=boundary,
        snapshot=snapshot(w,op),provider=remote,**facts)

def pending(w,op):
    state=snapshot(w,op)
    assert state['operation']['status']=='needs_reconciliation'
    assert state['operation']['resolution'] is None
    assert not state['machines'] and not state['ledger']
    return state

def lost(w,suffix,resource=False,tenant=None,*,check_order=None,**evidence):
    from harness import eventually

    w.stop_engine()
    if tenant is not None:
        assert not resource, 'existing-tenant fixture uses an ordinary catalogue offer'
    t,body,op=admit(w,suffix,resource=resource,tenant=tenant)
    proof(w,op,**evidence)
    hold=w.h.root/'provider'/'hold-reconciliation';hold.touch(exist_ok=True)
    w.provider_control(mode='drop_reply')
    p=w.start_engine()
    eventually(lambda:w.status(op)=='needs_reconciliation')
    remote=eventually(lambda:[e for e in external(w,op) if e['stage']=='reply_dropped'])
    state=pending(w,op)
    w.h.event('w6_lost_reply_activated',operation=op,purchase=remote[-1]['resource'],snapshot=state,
              accepted_count=sum(e['stage']=='accepted' for e in external(w,op)),reply_delivered=False)
    assert state['commitment']['state']=='open' and state['commitment']['reserved_sats']==43, 'original-reservation-preserved before negative window'
    if check_order is None:
        assert len(orders(w,op))==1, 'one purchase/no repeated order'
    else:
        check_order(w,op)
    w.stop_engine()
    w.provider_control(mode='normal')
    return t,body,op,hold

def purchase_counts(journal):
    orders = [e for e in journal if e.get('path')=='/order']
    return (sum(e['stage']=='request_received' for e in orders),
            sum(e['stage']=='accepted' for e in orders))

def one_purchase(w,op):
    assert purchase_counts(external(w,op))==(1,1), 'one purchase/no repeated order'

def positive(w):
    t,body,op,hold=lost(w,'reconcile-positive',search='normal')
    lacking=json.dumps(snapshot(w,op))
    w.start_engine();hold.unlink()
    eventually(lambda:w.status(op)=='succeeded')
    w.stop_engine()
    result=snapshot(w,op)
    assert result['operation']['resolution']=='observed'
    assert len(result['machines'])==1 and len(result['ledger'])==2
    resource=next(e['value'] for e in external(w,op) if e['stage']=='resource_created')
    assert (resource['correlator'],result['machines'][0]['external_id'])==(
        result['operation']['correlator_value'],resource['external_id']), 'CNF-84 / OPS-29: exact match must attach the corresponding resource'
    # CNF-90, PRV-27/32: nothing that the provider named was known before. The search went by the correlator alone.
    assert resource['external_id'] not in lacking and 'provider_identifiers' not in lacking, lacking
    # CNF-197, OPS-3: the sweep resolves without a claim. The number is that of the worker that is gone.
    assert json.loads(lacking)['operation']['claim_number']==result['operation']['claim_number']==1
    # CNF-85, OPS-28: from the lost reply to the settlement, the engine asked the provider for readings only.
    journal=external(w,op);resolving=journal[next(i for i,e in enumerate(journal) if e['stage']=='reply_dropped')+1:]
    assert resolving and {e['path'] for e in resolving if 'path' in e}<={'/search','/get','/constraints','/enumerate','/keys/list','/offers'},resolving
    assert result['commitment']['reserved_sats']==12
    assert result['machines'][0]['first_unit_debit_id'] is not None
    checkpoint(w,op,'independent exact search and direct present after real successor',resolution=result['operation']['resolution'])
    one_purchase(w,op)
    w.start_engine();w.stop_engine()
    assert unchanged(w,op,result),'resolution settlement is immutable across successor'
    assert w.request('POST','/v1/machines',body,t,'reconcile-positive',status=202)['id']==op

def empty(w):
    # CNF-282: the simulator returns the provider's transaction-listing 404 verbatim in the envelope.
    t,_,op,hold=lost(w,'reconcile-empty',resource=True,search='empty_404')
    resource=next(e['resource'] for e in external(w,op) if e['stage']=='resource_created')
    w.provider_control(remove_resource=resource)
    w.start_engine();hold.unlink()
    evidence=wait_search(w,op)['evidence']
    assert evidence['authoritative'] and evidence['matches']==0, 'CNF-282: the empty 404 is an authoritative search'
    before=pending(w,op)
    assert before['commitment']['state']=='open' and before['commitment']['reserved_sats']==43,'original-reservation-preserved before negative window'
    assert len(before['exclusions'])==1
    w.stop_engine()
    w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '61 seconds' WHERE id='{op}'")
    w.h.event('w6_fixture_clock',operation=op,negative_seconds=60,elapsed_seconds=61,basis='fixture advances wait-end age without changing ordinary bounds')
    w.start_engine();eventually(lambda:w.status(op)=='failed');w.stop_engine()
    final=snapshot(w,op)
    assert final['operation']['resolution']=='absent' and final['commitment']['state']=='closed'
    assert not final['exclusions'] and not final['ledger'] and not final['machines']
    assert any(e['stage']=='resolution_empty_status' and e['status']==404 for e in external(w,op))
    assert not any(e['operation']==op for e in w.events('engine', 'resolution_read_refused'))
    checkpoint(w,op,'authoritative empty before and after declared negative window',before=before)
    one_purchase(w,op);restore_resource(w,t)
    # A matched-but-gone history can independently evidence either charge. Each
    # native deficiency is operation-subjected; neither is an available debit.
    for fee,unit in ((True,False),(False,True),(True,True)):
        _,_,op,hold=lost(w,'charged-gone-'+str(fee)+'-'+str(unit),search='normal',direct='absent')
        resource=next(e['value'] for e in external(w,op) if e['stage']=='resource_created')
        w.provider_control(remove_resource=resource['external_id'])
        reply=dict(resource,setup_fee_charged=fee,first_unit_charged=unit)
        if unit:
            # LDG-39/67: retain charges through a failed direct read. Charge
            # evidence for another resource cannot authorize a deficiency here.
            prior=resource if fee else dict(resource,external_id=resource['external_id']+'-other')
            proof(w,op,search='normal',direct='failed',
                  resources=[dict(prior,setup_fee_charged=True,first_unit_charged=fee)])
            eligible(w,op);w.start_engine();hold.unlink()
            eventually(lambda:any(e['stage']=='resolution_direct_activated' and e['direct']=='failed'
                                  for e in external(w,op)))
            eventually(lambda:snapshot(w,op)['operation']['error']['details']
                       .get('reconciliation',{}).get('setup_fee_charged'))
            w.stop_engine()
            if fee:
                reply=resource
        proof(w,op,search='normal',direct='absent',resources=[reply])
        eligible(w,op);w.start_engine();hold.unlink(missing_ok=True);eventually(lambda:w.status(op)!='needs_reconciliation');w.stop_engine()
        final=operation_state(w,op)
        assert final['operation']['resolution']=='absent' and not final['ledger'] and final['machine'] is None,('PRV-43',final['operation']['resolution'],final['machine'])
        # CNF-286, PRV-43: the order reads as delivered and the resource is gone, so nothing is attached or metered.
        assert [(c['state'],c['machine_id']) for c in final['commitments']]==[('closed',None)] and not final['meter']
        assert w.h.sql(f"SELECT count(*) FROM provisiond.machines WHERE external_id='{resource['external_id']}'")=='0'
        causes={d['cause'] for d in final['deficiencies']}
        assert causes==({'unrecoverable_setup_fee'} if fee else set())|({'unrecoverable_first_unit'} if unit else set()), (
            'LDG-39/67 only charges on the directly confirmed resource become deficiencies', causes)
        assert all(d['subject_kind']=='operation' and d['absorbed_seconds']==0 for d in final['deficiencies'])
        deficiency_fields(w,op,final)
        checkpoint(w,op,'matched direct absence with independently evidenced charged obligations',setup_fee_charged=fee,first_unit_charged=unit,deficiencies=final['deficiencies'])
        one_purchase(w,op)

def delayed(w):
    _,_,op,hold=lost(w,'reconcile-delayed',search='normal',direct='absent')
    # The first ordinary successor is inside the window: no read can prove absence.
    w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()+interval '3 seconds' WHERE id='{op}'")
    w.start_engine();hold.unlink()
    time.sleep(1.2)
    assert not [e for e in w.events('engine','resolution_search') if e['operation']==op]
    before=pending(w,op)
    proof(w,op,search='normal')
    eventually(lambda:w.status(op)=='succeeded');w.stop_engine()
    checkpoint(w,op,'visibility wait then exact direct presence',before=before)
    one_purchase(w,op)
    w.stop_engine();_,_,other=admit(w,'reconcile-in-progress')
    proof(w,other,search='in_progress')
    effect=w.h.root/'provider/hold-before-effect';effect.touch()
    w.provider_control(mode='drop_reply');w.start_engine()
    eventually(lambda:any(e['stage']=='effect_held' for e in external(w,other)))
    w.wait_status(other,'needs_reconciliation');w.stop_engine()
    assert not [e for e in external(w,other) if e['stage']=='resource_created']
    w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '61 seconds' WHERE id='{other}'")
    w.start_engine();wait_search(w,other)
    assert pending(w,other)['commitment']['state']=='open','matched in-progress keeps original commitment beyond negative window'
    checkpoint(w,other,'matched in-progress past negative window; actual remote allocation still held',negative_seconds=60)
    proof(w,other,search='incomplete')
    eventually(lambda:snapshot(w,other)['operation']['error']['details'].get('reconciliation',{}).get('authoritative') is False)
    reread=snapshot(w,other)
    w.h.event('w6_in_progress_reread_activated',operation=other,negative_seconds=60,fixture_age_seconds=61,allocation_still_held=True,snapshot=reread,provider=external(w,other))
    assert reread['commitment']['state']=='open','OPS-33 failed reread must preserve known in-progress reservation'
    effect.unlink()
    eventually(lambda:any(e['stage']=='resource_created' for e in external(w,other)))
    proof(w,other,search='normal');w.wait_status(other,'succeeded')
    w.stop_engine();one_purchase(w,other);w.provider_control(mode='normal')

def conflicting(w):
    for name,config in [('wrong',dict(search='wrong')),('failed',dict(search='normal',direct='failed')),
                        ('account',dict(search='normal',direct='wrong_account')),('missing',dict(search='incomplete'))]:
        _,body,op,hold=lost(w,'reconcile-conflict-'+name,**config)
        if name=='missing':
            resource=next(e['value'] for e in external(w,op) if e['stage']=='resource_created')
            # Same creation, name and offer as the order, but no correlator at all.
            candidate=dict(resource,offer=body['offer'],created_at=snapshot(w,op)['operation']['about_to_order_at'])
            del candidate['correlator']
            assert candidate['name']==body['hostname'] and candidate['created_at'], 'CNF-84 / OPS-29: negative must match the order on heuristic fields'
            w.provider_control(fixture_resource=candidate)
            proof(w,op,resources=[candidate])
        previous=snapshot(w,op)['operation']['resolution_attempted_at']
        w.start_engine();hold.unlink();wait_search(w,op)
        # Test observation ordering: the search event precedes final reads and commit.
        def completed_pass():
            state=snapshot(w,op)
            operation=state['operation']
            if operation['resolution'] is not None or (operation['resolution_attempted_at'] is not None
                    and operation['resolution_attempted_at']!=previous):
                return state
        result=eventually(completed_pass)
        w.h.event('w6_resolution_pass_observed',operation=op,search=name,
            previous_attempted_at=previous,attempted_at=result['operation']['resolution_attempted_at'],
            resolution=result['operation']['resolution'])
        w.h.event('w6_exact_observed',operation=op,search=name,attached=bool(result['machines']),provider=external(w,op),status=result['operation']['status'])
        if name=='missing':
            assert any(e.get('resources')==[candidate] for e in external(w,op) if e['stage']=='resolution_evidence_returned'), 'CNF-84: the search must actually return the correlator-free candidate'
        assert not result['machines'],'exact-correlator/no-attachment'
        result=pending(w,op)
        assert result['commitment']['state']=='open'
        checkpoint(w,op,'conflicting '+name+' evidence remains unresolved')
        w.stop_engine();one_purchase(w,op)
        if name=='missing':
            # Keep the negative evidence on this operation, but restore the
            # shared provider inventory used by later verification reads.
            w.provider_control(fixture_resource=resource)

def multiple(w):
    from workflow import http
    t,_,op,hold=lost(w,'reconcile-many',search='many')
    w.start_engine();hold.unlink();seen=wait_search(w,op)
    assert seen['evidence']['matches']==2 and len(seen['evidence']['provider_identifiers'])==2
    target=f'/v1/operations/{op}'
    shown=eventually(lambda:operator(w,target,method='GET')['error']['details'].get('provider_identifiers',{}).get('reconciliation'))
    w.stop_engine()
    result=pending(w,op)
    # CNF-165 / OPS-38 / OPS-31: the operator sees both IDs and keeps the
    # independently readable resource. WIR-35 links the external rationale.
    kept=next(e['resource'] for e in external(w,op) if e['stage']=='resource_created')
    duplicate=kept+'-duplicate'
    assert set(shown)=={kept,duplicate}, 'CNF-165: operator view must show every candidate'
    assert result['commitment']['state']=='open'
    checkpoint(w,op,'one accepted purchase, two visible candidates, neither attached',candidates=seen['evidence'])
    reads=[http(w.h.ports[5],'POST','/get',dict(account=t['account'],external_id=value)) for value in (kept,duplicate)]
    assert reads[0][0]==reads[1][0]==200 and reads[0][1]['external_id']==kept and reads[1][1] is None, 'CNF-165: direct reads must establish which candidate is spurious'
    decision=dict(kept=kept,discarded=duplicate,reason='direct read found the first candidate and confirmed the second absent')
    ref='duplicate-decision-'+op
    (w.h.root/ref).write_text(json.dumps(decision))
    body=dict(resolution='observed',external_id=kept,kept_duplicate=kept,operator_ref=ref)
    # CNF-197, OPS-22: no engine runs, so no worker takes part in the operator's resolution.
    assert w.engine is None
    operator(w,target+'/actions/resolve',body,'operator-keeps-duplicate')
    final=operation_state(w,op)
    assert (final['operation']['status'],final['operation']['resolution'],final['operation']['claim_number'])==('succeeded','observed',result['operation']['claim_number'])
    assert final['machine']['external_id']==kept and final['operation']['resolution_evidence']==body, 'CNF-165: recorded choice must name the kept candidate and reference the rationale'
    w.h.event('duplicate_resolution_decision',operation=op,operator_ref=ref,decision=decision)
    one_purchase(w,op)

def operator(w,path,body=None,key=None,status=200,token=None,method='POST',headers=None):
    from workflow import http
    code,value,hs=http(w.h.ports[7],method,path,body,token or w.operator_tokens[0],key,headers=headers)
    assert not any(k.startswith('Access-Control-') for k in hs),'operator response must not expose customer CORS'
    assert code==status,(code,value)
    return value

def operation_state(w,op):
    return json.loads(w.h.sql(f"""SELECT jsonb_build_object('operation',to_jsonb(o)-'request',
      'machine',(SELECT to_jsonb(m) FROM provisiond.machines m WHERE m.id=o.machine_id),
      'commitments',COALESCE((SELECT jsonb_agg(to_jsonb(c) ORDER BY c.id) FROM provisiond.commitments c WHERE c.machine_id=o.machine_id OR c.operation_id=o.id),'[]'),
      'ledger',COALESCE((SELECT jsonb_agg(to_jsonb(l) ORDER BY seq) FROM provisiond.ledger_entries l WHERE l.machine_id=o.machine_id OR l.operation_id=o.id),'[]'),
      'episodes',COALESCE((SELECT jsonb_agg(to_jsonb(e)) FROM provisiond.episodes e WHERE e.machine_id=o.machine_id),'[]'),
      'deficiencies',COALESCE((SELECT jsonb_agg(to_jsonb(d) ORDER BY id) FROM provisiond.operator_deficiencies d WHERE d.machine_id=o.machine_id OR d.operation_id=o.id),'[]'),
      'meter',COALESCE((SELECT jsonb_agg(to_jsonb(m)) FROM provisiond.meter_totals m WHERE m.subject_id=o.machine_id),'[]')) FROM provisiond.operations o WHERE id='{op}'"""))

def unobserved(state):
    """OPS-32: an account pass may read a running machine again at any time, which moves only this date."""
    return dict(state,machine={k:v for k,v in state['machine'].items() if k!='state_observed_at'})

def create(w,suffix,*,tenant=None):
    if tenant is None:w.stop_engine()
    t,_,op=admit(w,suffix,tenant=tenant)
    if tenant is None:
        w.provider_control(mode='normal');w.start_engine()
    w.wait_status(op,'succeeded')
    if tenant is None:w.stop_engine()
    return t,op,w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")

def deletion(w,t,machine,suffix):
    return w.request('POST',f'/v1/machines/{machine}/actions/delete',{'acknowledge_destruction':True},t,suffix,status=202)['id']

def startup(w):
    import uuid
    for marked in (False,True):
        w.stop_engine();t,_,op=admit(w,'startup-'+str(marked),resource=True)
        hold=w.control/('hold-step-9' if marked else 'hold-step-1');hold.touch()
        first=w.start_engine();eventually(lambda:any(e['event']=='dispatch_step_held' and e['operation']==op for e in events(first)))
        w.h.event('w6_interrupted_worker',operation=op,marked=marked,claim=1)
        w.stop_engine();hold.unlink()
        # CNF-30 (OPS-16): restart classification must retain an existing error in either branch.
        error=dict(kind='internal',message='prior interruption',retryable=False,details={})
        w.h.sql(f"UPDATE provisiond.operations SET error='{json.dumps(error)}'::jsonb WHERE id='{op}'")
        w.h.sql(f"INSERT INTO provisiond.recovery_incidents(legacy,id,closed_at) VALUES(true,'{uuid.uuid4()}',clock_timestamp())")
        barrier=w.h.root/'provider/hold-reconciliation';barrier.touch(exist_ok=True)
        second=w.start_engine()
        found=events(second,'restart_pass_complete')[-1]['running_found']
        w.h.event('w6_startup_observed',operation=op,found=found,status=w.status(op),closed_marker=True,trace=events(second))
        assert found==1 and w.status(op)==('needs_reconciliation' if marked else 'failed'),'interrupted-running-row classification/count'
        state=snapshot(w,op)
        assert state['operation']['error']==error, 'CNF-30: startup must preserve the existing error'
        assert state['commitment']['state']==('open' if marked else 'closed')
        assert bool(state['exclusions'])==marked
        assert not orders(w,op),'startup exception must make zero purchases'
        checkpoint(w,op,'ordinary running pass with retained closed marker',marked=marked,running_found=found)
        w.stop_engine();barrier.unlink()
        if marked:operator(w,f'/v1/operations/{op}/actions/resolve',dict(resolution='absent',operator_ref='opref-startup-zero-call'),'startup-absent-key')
        restore_resource(w,t)

def human(w):
    # CNF-35 (OPS-26/API-23/WIR-26/36): real unresolved history exercises both pages.
    _,_,listing_seed,barrier=lost(w,'operator-list-seed',search='incomplete')
    w.start_engine();barrier.unlink();wait_search(w,listing_seed);w.stop_engine();one_purchase(w,listing_seed)
    for verb in ['absent','abandoned','observed']:
        t,_,op,hold=lost(w,'human-'+verb,search='incomplete')
        w.start_engine();hold.unlink();wait_search(w,op);w.stop_engine()
        listing='/v1/operations?status=needs_reconciliation&requested_by=caller&limit=1'
        page=operator(w,listing,method='GET')
        assert page['operations'][0]['id']==op
        selected=operator(w,listing+'&terminal=false',method='GET',headers={'X-Provisiond-Tenant':t['tenant_id']})
        assert selected['operations'][0]['id']==op
        assert page['next_cursor'],'operator pagination fixture must have another unresolved row'
        cursor_path=listing+'&cursor='+page['next_cursor']
        operator(w,cursor_path,method='GET',token=w.operator_tokens[1],status=400)
        operator(w,cursor_path,method='GET',headers={'X-Provisiond-Tenant':t['tenant_id']},status=400)
        second=operator(w,cursor_path,method='GET')
        assert [(row['id'],row['status']) for row in page['operations']+second['operations']]==[
            (op,'needs_reconciliation'),(listing_seed,'needs_reconciliation')
        ], 'CNF-35: return both filtered rows on distinct pages'
        operator(w,'/v1/operations?status=invalid',method='GET',status=400)
        intersection=operator(w,'/v1/operations?status=needs_reconciliation&requested_by=caller&system_reason=tenant_suspended',method='GET')
        assert intersection['operations']==[]
        operator(w,listing,method='GET',token=t['spending_token'],status=404)
        w.h.event('w6_operator_listing',operation=op,page=page,selected_tenant=selected,intersection_empty=True,principal_and_override_cursor_scope=True)
        body=dict(resolution=verb,operator_ref='opref-resolution')
        if verb=='observed':
            body.update(external_id=next(e['resource'] for e in external(w,op) if e['stage']=='resource_created'))
            # CNF-257, DOM-30: the offer has a strategy by now. The machine keeps the list that its create recorded.
            changed=dict(w.offer,install_strategies=['provider_catalogue'])
            w.provider_control(offers={'sim-a':[changed],'sim-b':[changed]})
            w.h.sql("UPDATE provisiond.offer_listings SET offers='%s'"%json.dumps([changed]))
        path=f'/v1/operations/{op}/actions/resolve'
        for bad in [dict(resolution='applied',operator_ref='opref-bad'),dict(resolution='not_applied',operator_ref='opref-bad'),dict(body,unexpected=True),dict(body,operator_ref='name@example.invalid')]:
            operator(w,path,bad,'invalid-resolution',status=400)
        before=len(orders(w,op))
        first=operator(w,path,body,'operator-resolution-'+verb)
        assert operator(w,path,body,'operator-resolution-'+verb)==first,'same operator key must replay exact decision'
        # CNF-89 (STO-19): the API and storage independently protect a resolved row.
        resolved_row=f"SELECT to_jsonb(o) FROM provisiond.operations o WHERE id='{op}'"
        recorded=w.h.sql(resolved_row)
        replacement=dict(resolution='abandoned' if verb=='absent' else 'absent',operator_ref='opref-replacement')
        operator(w,path,replacement,'operator-new-key',status=409)
        assert w.h.sql(resolved_row)==recorded, 'CNF-89: second resolution must leave the operation unchanged'
        if verb=='absent':
            for column,value in (
                ('resolution', "'abandoned'"),
                ('resolved_at', "resolved_at + interval '1 second'"),
                ('resolved_by', "'operator-b'"),
                ('resolution_evidence', """'{"operator_ref":"opref-replacement"}'::jsonb"""),
            ):
                try:
                    w.h.sql(f"UPDATE provisiond.operations SET {column}={value} WHERE id='{op}'",role='migrator')
                except AssertionError as error:
                    assert str(error).startswith('psql exited 3:') and 'resolution evidence is write-once' in str(error), (
                        f'CNF-89: unexpected refusal of {column}'
                    )
                else:
                    raise AssertionError(f'CNF-89: direct update of {column} must be refused')
                assert w.h.sql(resolved_row)==recorded, f'CNF-89: {column} update must leave the row unchanged'
        code,_,headers=http(w.h.ports[4],'POST',path+'?ignored=1',body,t['spending_token'],'customer-resolve')
        assert code==404 and not any(k.startswith('Access-Control-') for k in headers)
        operator(w,path,body,'customer-operator',token=t['spending_token'],status=404)
        state=snapshot(w,op)
        assert state['operation']['resolved_by']=='operator-a' and state['operation']['resolution_evidence']==body
        assert len(orders(w,op))==before
        if verb=='observed':
            (machine,)=state['machines']
            assert machine['earliest_cancellation_date'] is None
            view=w.request('GET','/v1/machines/'+machine['id'],tenant=t)
            assert view['install_strategies']==[]==state['operation']['request_summary']['offer']['install_strategies'],view
            w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]})
            w.h.sql("UPDATE provisiond.offer_listings SET offers='%s'"%json.dumps([w.offer]))
        if verb=='abandoned':assert w.h.sql(f"SELECT count(*) FROM provisiond.operator_deficiencies WHERE operation_id='{op}'")=='2'
        if verb=='abandoned':deficiency_fields(w,op,operation_state(w,op))
        if verb=='absent':assert (state['commitment']['state'],state['commitment']['reserved_sats'])==('closed',0),'CNF-179: absent releases the commitment'
        # CNF-179, WIR-34: the operator's retry is no customer route either.
        episode=f"/v1/episodes/{'00000000-0000-4000-8000-000000000000'}/actions/retry"
        assert http(w.h.ports[4],'POST',episode,dict(reason='none'),t['spending_token'],'customer-retry-'+verb)[1]['error']['kind']=='not_found'
        checkpoint(w,op,'authenticated synchronous '+verb,operator_reply=first)
        if verb=='absent':
            # Real terminal prefix, explicit fixture retention age, then actual
            # housekeeping. A global operator page must exclude receipt-only rows.
            w.h.sql(f"UPDATE provisiond.operations SET updated_at=clock_timestamp()-interval '365 days' WHERE id='{op}'; UPDATE provisiond.idempotency_records SET expires_at=clock_timestamp()-interval '1 second' WHERE resource_id='{op}'")
            eventually(lambda:w.h.sql(f"SELECT count(*) FROM provisiond.operations WHERE id='{op}'")=='0')
            after_retention=operator(w,'/v1/operations?limit=200',method='GET')
            assert all(isinstance(row,dict) and row['id']!=op for row in after_retention['operations'])
            w.h.event('w6_operator_retention_listing',operation=op,physically_retired=True,receipt_retained=True,page=after_retention)
    # CNF-179, WIR-35: the other two forms of a delete. Each kind refuses the forms of the other.
    for form,status,state in (('not_applied','failed','running'),('abandoned','failed','running'),('applied','succeeded','deleted')):
        t,_,machine=create(w,'operator-delete-'+form)
        op=deletion(w,t,machine,'operator-delete-key-'+form)
        proof(w,op,delete='unknown')
        hold=w.h.root/'provider/hold-reconciliation';hold.touch()
        w.start_engine();w.wait_status(op,'needs_reconciliation');w.stop_engine();hold.unlink()
        target=f'/v1/operations/{op}/actions/resolve'
        before=operation_state(w,op)
        for foreign in (dict(resolution='absent'),dict(resolution='observed',external_id=before['machine']['external_id'])):
            refused=operator(w,target,dict(foreign,operator_ref='opref-foreign'),'delete-'+foreign['resolution']+'-'+form,status=400)['error']
            assert refused['kind']=='invalid_request' and operation_state(w,op)==before,refused
        body=dict(resolution=form,operator_ref='opref-'+form)
        assert http(w.h.ports[4],'POST',target,body,t['spending_token'],'customer-delete-'+form)[1]['error']['kind']=='not_found'
        assert operator(w,target,body,'delete-form-'+form)['status']==status
        after=operation_state(w,op)
        assert (after['operation']['resolution'],after['operation']['status'],after['machine']['state'])==(form,status,state),after['operation']
        # CNF-279, OPS-45: the marker outlives the payload.
        assert after['operation']['write_started_at']==before['operation']['write_started_at']!=None and w.h.sql(f"SELECT request IS NULL FROM provisiond.operations WHERE id='{op}'")=='t'
        if form=='applied':assert all(c['state']=='closed' for c in after['commitments']),after['commitments']
        else:assert after['commitments']==before['commitments'],'a delete that did not happen releases nothing'
    # CNF-259 / API-38: delete resolution uses the same receipt store but
    # validates a different body from create resolution.
    t,_,machine=create(w,'operator-delete-receipt')
    op=deletion(w,t,machine,'operator-delete-lost-reply')
    proof(w,op,delete='drop_reply')
    hold=w.h.root/'provider/hold-reconciliation';hold.touch()
    try:
        w.start_engine();w.wait_status(op,'needs_reconciliation');w.stop_engine()
    finally:
        hold.unlink()
    target=f'/v1/operations/{op}/actions/resolve'
    key='operator-settled-delete-receipt'
    body=dict(resolution='applied',operator_ref='direct-gone-read')
    expected=operator(w,target,body,key)
    assert w.h.sql(f"SELECT status='succeeded' AND request IS NULL FROM provisiond.operations WHERE id='{op}'")=='t', 'CNF-259: resolved delete must be settled with no live payload'
    operation_ids=f"SELECT id FROM provisiond.operations WHERE tenant_id='{t['tenant_id']}' ORDER BY id"
    before=w.h.sql(operation_ids),operation_state(w,op)
    assert operator(w,target,body,key)==expected, 'CNF-259: replay must return the stored delete resolution'
    conflict=operator(w,target,dict(body,operator_ref='other-gone-read'),key,status=409)['error']
    assert conflict['details'].get('reason')=='idempotency_mismatch' and (w.h.sql(operation_ids),operation_state(w,op))==before, 'CNF-259: changed delete resolution must leave the rows intact'


def caller_delete(w):
    from workflow import audited
    t,create_op,machine=create(w,'caller-delete')
    tenant=t['tenant_id']
    def records(**match):
        return [e for e in w.events('api','customer_audit') if e.get('tenant')==tenant and all(e.get(k)==v for k,v in match.items())]
    # pvr-jehj, SEC-32 (D-83): the accepted create names its operation; no machine exists yet.
    created=records(verb='create')
    assert len(created)==1,created
    audited(w,created[0]['correlation_id'],principal=tenant,credential='spending',outcome='accepted',status=202,
        operation_id=create_op,operation_kind='create',machine_id=None,error_kind=None)
    path=f'/v1/machines/{machine}/actions/delete'
    refused=w.request('POST',path,{},t,'missing-destruction',status=400)
    audited(w,refused['correlation_id'],verb='delete',outcome='refused',error_kind='invalid_request',machine_id=machine,
        operation_id=None,operation_kind='delete')
    code,value,_=http(w.h.ports[4],'POST','/v1/machines/unknown/actions/delete',token=t['spending_token'],key='unknown-delete-key',raw=b'{invalid')
    assert code==404,'delete ownership authorization must precede body parsing'
    audited(w,value['correlation_id'],verb='delete',outcome='refused',error_kind='not_found',machine_id=None,operation_id=None)

    # CNF-21: while the engine is stopped, a delete replay has the same response and one row.
    delete_body={'acknowledge_destruction':True}
    admitted=w.request('POST',path,delete_body,t,'caller-delete-key',status=202)
    op=admitted['id']
    replay=w.request('POST',path,delete_body,t,'caller-delete-key',status=202)
    rows=w.h.sql(f"SELECT id FROM provisiond.operations WHERE machine_id='{machine}' AND kind='delete'")
    assert replay==admitted and rows==op, 'CNF-21: delete replay must return its unchanged response and one operation'
    w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    final=operation_state(w,op)
    assert final['machine']['state']=='deleted' and final['machine']['meter_stopped_at'] is not None
    assert all(c['state']=='closed' for c in final['commitments'])
    assert final['operation']['write_started_at'] is not None
    def views():
        """The customer's detail and listing row, the replay under the same key, the operator's detail."""
        return dict(replay=w.request('POST',path,{'acknowledge_destruction':True},t,'caller-delete-key',status=202),
            customer=w.request('GET','/v1/operations/'+op,tenant=t),
            listing=next(row for row in w.request('GET','/v1/operations?limit=100',tenant=t)['operations'] if row['id']==op),
            operator=operator(w,'/v1/operations/'+op,method='GET'))
    # pvr-t5jj, WIR-10b (D-84): the ordinary gone success stores {} and every view of it shows {}.
    succeeded=views()
    assert all(v['id']==op and v['status']=='succeeded' and v['result']=={} for v in succeeded.values()),succeeded
    assert final['operation']['result']=={},final['operation']['result']
    w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary='gone reply at observation instant',snapshot=final,provider=external(w,op))
    assert len([e for e in external(w,op) if e['stage']=='delete_accepted'])==1
    # Already-gone has no mutation and no marker.
    other=deletion(w,t,machine,'already-gone-key');w.start_engine();w.wait_status(other,'succeeded');w.stop_engine()
    already=operation_state(w,other)['operation']
    assert already['write_started_at'] is None
    # OPS-41 step 1: its result records that no mutation was required, unchanged by pvr-t5jj.
    assert already['result']=={'no_mutation_required':True},already['result']
    assert not [e for e in external(w,other) if e['stage']=='delete_accepted']
    # The delete's record and its replay's under the same key: accepted, then replayed, never succeeded.
    deletes=[(e['outcome'],e['status'],e['operation_id']) for e in records(verb='delete',machine_id=machine) if e['operation_id']]
    assert deletes==[('accepted',202,op),('replayed',202,op),('replayed',202,op),('accepted',202,other)],deletes
    for e in records(verb='delete',machine_id=machine):
        audited(w,e['correlation_id'],principal=tenant,credential='spending',operation_kind='delete')
    # pvr-t5jj (D-84): a succeeded delete stored before that change holds {"gone": true}. Such a row
    # is not rewritten; its detail, listing row, replay and operator detail answer with what it holds.
    assert w.h.sql(f"""UPDATE provisiond.operations SET result='{{"gone":true}}' WHERE id='{op}' AND status='succeeded' AND result='{{}}'::jsonb RETURNING id""").splitlines()[0]==op
    stored=views()
    assert all(v['id']==op and v['status']=='succeeded' and v['result']=={'gone':True} for v in stored.values()),stored
    # CNF-259 / API-38: the delete body has just one valid meaning, so use
    # a different raw target for the changed valid request at this receipt.
    assert w.h.sql(f"SELECT request IS NULL FROM provisiond.operations WHERE id='{op}'")=='t', 'CNF-259: delete result must replay after payload purge'
    rows_sql=f"SELECT id FROM provisiond.operations WHERE machine_id='{machine}' AND kind='delete' ORDER BY id"
    before=w.h.sql(rows_sql)
    refusal=w.request('POST',path+'?changed=1',delete_body,t,'caller-delete-key',status=409)['error']
    assert refusal['details'].get('reason')=='idempotency_mismatch' and w.h.sql(rows_sql)==before, 'CNF-259: changed delete request must leave its operations unchanged'
    # A matching replay refused as gone still names its operation and machine: the delete's receipt
    # horizon moved into the past in this run's database.
    w.h.sql(f"UPDATE provisiond.idempotency_records SET expires_at=clock_timestamp()-interval '1 second' WHERE scope_id='{tenant}' AND key='caller-delete-key'")
    gone=w.request('POST',path,{'acknowledge_destruction':True},t,'caller-delete-key',status=410)
    audited(w,gone['correlation_id'],principal=tenant,verb='delete',outcome='replayed',error_kind='gone',operation_id=op,
        operation_kind='delete',machine_id=machine)

def delete_evidence(w):
    for arm,expected in [('acceptance_applied','applied'),('acceptance_not_applied','not_applied'),('drop_reply','applied')]:
        t,_,machine=create(w,'delete-'+arm)
        before_delete=mutation_request_count(w,'/delete')
        op=deletion(w,t,machine,'delete-'+arm+'-key')
        proof(w,op,delete=arm)
        hold=w.h.root/'provider/hold-reconciliation';hold.touch()
        w.start_engine();w.wait_status(op,'needs_reconciliation')
        if arm=='drop_reply':
            assert any(e['stage']=='delete_reply_dropped' and e['accepted'] is True for e in external(w,op))
        before=operation_state(w,op)
        assert before['machine']['meter_stopped_at'] is None and any(c['state']=='open' for c in before['commitments'])
        w.stop_engine();w.start_engine();hold.unlink()
        w.wait_status(op,'succeeded' if expected=='applied' else 'failed');w.stop_engine()
        final=operation_state(w,op)
        assert final['operation']['resolution']==expected
        # CNF-32 (OPS-12/SEC-27): count even refused requests or requests under a new operation.
        requests=mutation_request_count(w,'/delete')-before_delete
        assert requests==1, f'CNF-32: expected one delete request, got {requests}'
        assert len([e for e in external(w,op) if e['stage']=='delete_accepted'])==1,'delete reconciliation must not repeat mutation'
        assert (final['machine']['meter_stopped_at'] is not None)==(expected=='applied')
        w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary=arm,before=before,snapshot=final,provider=external(w,op))

def episodes(w,suffix=''):
    w.stop_engine();t,_,op=admit(w,'suspended-cleanup')
    hold=w.h.root/'provider/hold-after-create';hold.touch();cut=w.control/'hold-step-101';cut.touch()
    w.provider_control(mode='normal');w.start_engine()
    eventually(lambda:any(e['stage']=='resource_created' for e in external(w,op)))
    w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{t['tenant_id']}'")
    hold.unlink();w.wait_status(op,'succeeded')
    cleanup=eventually(lambda:w.h.sql(f"SELECT id FROM provisiond.operations WHERE kind='delete' AND tenant_id='{t['tenant_id']}'"))
    episode=w.h.sql(f"SELECT episode_id FROM provisiond.operations WHERE id='{cleanup}'")
    proof(w,cleanup,delete='reject');cut.unlink();w.wait_status(cleanup,'failed');w.stop_engine()
    stalled=operation_state(w,cleanup);assert stalled['episodes'][0]['state']=='stalled' and stalled['machine']['destroy_committed']==episode
    # CNF-110: include every stored column, including the original failure.
    old_sql=f"SELECT row_to_json(o)::text FROM provisiond.operations o WHERE id='{cleanup}'"
    old_row=w.h.sql(old_sql)
    assert json.loads(old_row)['error'], 'CNF-110: the failed attempt must have a stored error'
    path=f'/v1/episodes/{episode}/actions/'
    retry_body={'reason':'opaque fixture decision'}
    # CNF-9: a tenant bearer also gets 404 at the operator listener for all three routes.
    hidden=[('POST',path+'retry'),('GET',f'/v1/episodes/{episode}'),('GET','/v1/episodes')]
    for method,target in hidden:
        refusal=operator(w,target,retry_body if method=='POST' else None,'tenant-episode-probe',
                         status=404,token=t['spending_token'],method=method)
        assert refusal['error']['kind']=='not_found', f'CNF-9: operator listener must hide {method} {target}'
    # The store cannot hold U+0000 in the live request: refuse it as input, before any write.
    refusal=operator(w,path+'retry',{'reason':'unstorable\0reason'},'episode-nul-key'+suffix,status=400)['error']
    assert (refusal['kind'],refusal['details'])==('invalid_request',{}), refusal
    assert operation_state(w,cleanup)==stalled, 'a refused reason must leave the stalled episode as it was'
    retry_key='episode-retry-key'+suffix
    retry=operator(w,path+'retry',retry_body,retry_key)
    fresh=retry['current_operation_id']
    # CNF-279/288, OPS-4/45: an attempt of its own, whose marker starts unset. The one that failed keeps its marker, and no
    # statement of the service takes an operation back to `queued` except from `running`.
    attempt=json.loads(w.h.sql(f"SELECT to_jsonb(o) FROM provisiond.operations o WHERE id='{fresh}'"))
    assert (attempt['status'],attempt['write_started_at'],attempt['episode_id'])==('queued',None,episode) and json.loads(old_row)['write_started_at'],attempt
    source=''.join(p.read_text() for p in (Path(__file__).parents[2]/'src').rglob('*.rs'))
    returned=re.findall(r"SET status='queued'[^\"]*",source)
    assert len(returned)==2 and all("AND status='running' AND" in s for s in returned),returned
    assert fresh!=cleanup, 'CNF-110: retry must create a separate operation'
    fresh_sql=f"SELECT row_to_json(o)::text FROM provisiond.operations o WHERE id='{fresh}'"
    pending=json.loads(w.h.sql(fresh_sql))
    assert pending['requested_by']=='operator' and pending['status']=='queued', 'CNF-110: the fresh operator attempt must be pending'
    assert pending['request']==retry_body, 'CNF-110: the fresh pending attempt must carry the stated reason'
    assert w.h.sql(old_sql)==old_row, 'CNF-110: enqueue must leave the entire failed row byte-identical'
    # CNF-25 (API-64/WIR-24): a live receipt replays its episode view and enqueues once.
    assert operator(w,path+'retry',retry_body,retry_key)==retry, 'CNF-25: retry must replay the same episode view'
    attempts=f"SELECT row_to_json(o)::text FROM provisiond.operations o WHERE episode_id='{episode}' ORDER BY id"
    rows=w.h.sql(attempts)
    assert {json.loads(row)['id'] for row in rows.splitlines()}=={cleanup,fresh}, 'CNF-25: retry must enqueue a single attempt'
    before_retry=operation_state(w,fresh)
    conflict=operator(w,path+'retry',{'reason':'a different decision'},retry_key,status=409)['error']
    assert conflict['details'].get('reason')=='idempotency_mismatch', 'CNF-22: changed retry reason must conflict at the receipt'
    assert w.h.sql(attempts)==rows and operation_state(w,fresh)==before_retry, 'CNF-22: changed retry must leave the attempts and episode unchanged'
    # Current suspension is now false. The inherited fence still licenses this retry.
    w.h.sql(f"UPDATE provisiond.tenants SET status='active' WHERE id='{t['tenant_id']}'")
    proof(w,fresh,delete='reject');w.start_engine();w.wait_status(fresh,'failed');w.stop_engine()
    settled=json.loads(w.h.sql(fresh_sql))
    assert settled['request'] is None, 'ADR-0005: settlement must purge the reason with the request'
    assert w.h.sql(old_sql)==old_row, 'CNF-110: execution must leave the entire failed row byte-identical'
    # CNF-259 / API-38: the key belongs to the episode receipt, and the
    # operation holding its original live input no longer has that payload.
    settled_attempts=w.h.sql(attempts)
    assert operator(w,path+'retry',retry_body,retry_key)==retry, 'CNF-259: settled retry must replay its original episode result'
    conflict=operator(w,path+'retry',{'reason':'different after purge'},retry_key,status=409)['error']
    assert conflict['details'].get('reason')=='idempotency_mismatch' and w.h.sql(attempts)==settled_attempts, 'CNF-259: changed reason after purge must not enqueue another attempt'
    for retained in (pending['request_summary'], settled['request_summary'], retry,
                     operator(w,f'/v1/operations/{fresh}',method='GET'), w.events('api'), w.events('engine')):
        assert retry_body['reason'] not in json.dumps(retained), 'STO-50/ADR-0005: retry prose must stay in the live request'
    before=operation_state(w,fresh)
    keep_key='episode-keep-key'+suffix
    kept=operator(w,path+'keep',{'operator_ref':'opref-keep'},keep_key)
    assert kept['state']=='closed' and kept['close_reason']=='kept' and kept['kept_by']=='operator-a'
    assert operator(w,path+'keep',{'operator_ref':'opref-keep'},keep_key)==kept
    kept_state,kept_attempts=operation_state(w,fresh),w.h.sql(attempts)
    conflict=operator(w,path+'keep',{'operator_ref':'different-keep-reference'},keep_key,status=409)['error']
    assert conflict['details'].get('reason')=='idempotency_mismatch', 'CNF-22: changed keep reference must conflict at the receipt'
    assert operation_state(w,fresh)==kept_state and w.h.sql(attempts)==kept_attempts, 'CNF-22: changed keep must leave the episode, fence and attempts unchanged'
    operator(w,path+'retry',{'reason':'new attempt'},'closed-retry-key'+suffix,status=409)
    # pvr-a7dp, WIR-9a/DOM-21: past each receipt's horizon (a different minute each) a replay of
    # either verb is gone and names its own horizon, in the customer receipt path's wire form.
    replays={}
    for offset,(verb,body,key) in enumerate((('retry',retry_body,retry_key),('keep',{'operator_ref':'opref-keep'},keep_key)),1):
        until=w.h.sql(f"UPDATE provisiond.idempotency_records SET expires_at=date_trunc('second',clock_timestamp())-interval '{offset*60} seconds' WHERE scope_kind='operator' AND key='{key}' RETURNING provisiond.wire_time(expires_at)").splitlines()[0]
        replays[verb]=(until,operator(w,path+verb,body,key,status=410)['error'])
    assert all(gone['kind']=='gone' and gone['details']=={'retained_until':until} for until,gone in replays.values()),replays
    after=operation_state(w,fresh)
    assert before['commitments']==after['commitments'] and before['ledger']==after['ledger']
    assert after['machine']['destroy_committed'] is None
    views=operator(w,'/v1/episodes?state=closed&limit=1',method='GET')
    assert any(e['id']==episode for e in views['episodes'])
    w.h.event('w6_causal_trace',scenario=w.case,operation=fresh,boundary='suspension cleanup, fenced operator retry, keep',snapshot=after,prior=stalled,provider=external(w,fresh))

def late(w):
    # A cadence of a minute keeps the unpaid seed's mark in place while each arm inspects it.
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"meter_seconds\":60}'")
    for arm in ['covered','insufficient','kept','no_rate','unsearchable','wide_quote']:
        t,_,op,hold=lost(w,'late-'+arm,resource=True,search='incomplete')
        def available():
            return w.request('GET','/v1/balance',tenant=t)['available_sats']
        if arm=='covered':
            # CNF-87 / OPS-33: a completed incomplete search inside the
            # negative window leaves the full hold; expiry releases money only.
            w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp() WHERE id='{op}'")
            w.start_engine();hold.unlink()
            wait_search(w,op)
            eventually(lambda:snapshot(w,op)['operation']['resolution_attempted_at'])
            w.stop_engine()
            assert pending(w,op)['commitment']['reserved_sats']==43 and available()==72, 'CNF-87: in-window incomplete search must leave all 43 sats held'
        w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '61 seconds' WHERE id='{op}'")
        if arm=='unsearchable':
            w.h.sql(f"UPDATE provisiond.provider_account_status SET status='credentials_rejected' WHERE provider_account='{t['account']}'")
            reads=len([e for e in external(w,op) if e['path']=='/search'])
            assert w.h.sql(f"SELECT status FROM provisiond.provider_account_status WHERE provider_account='{t['account']}'")=='credentials_rejected'
            w.h.event('w6_unsearchable_expiry_activated',operation=op,account_state='credentials_rejected',negative_seconds=60,fixture_age_seconds=61,before=snapshot(w,op))
        w.start_engine();hold.unlink(missing_ok=True)
        if arm!='unsearchable':wait_search(w,op)
        try:eventually(lambda:snapshot(w,op)['commitment']['state']=='closed')
        except AssertionError:
            if arm=='unsearchable':raise AssertionError('OPS-33 unavailable account must release expired original reservation') from None
            raise
        w.stop_engine()
        if arm=='unsearchable':
            assert len([e for e in external(w,op) if e['path']=='/search'])==reads,'unsearchable-account expiry is bookkeeping without provider reads'
            w.h.event('w6_unsearchable_expiry',operation=op,reservation_closed=True,provider_reads=0,snapshot=snapshot(w,op))
            w.h.sql(f"UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account='{t['account']}'")
        released=pending(w,op);assert released['exclusions'],'negative-window release must retain outcome exclusion'
        if arm=='covered':
            assert released['commitment']['reserved_sats']==0 and available()==115, 'CNF-87: expired unresolved create must return all 43 sats'
            counts=w.h.sql(f"SELECT count(*) FROM provisiond.operations WHERE tenant_id='{t['tenant_id']}'")
            refusal=w.request('POST','/v1/machines',w.create_body(t),t,'late-competing-key',status=409)
            assert refusal['error']['details']['reason']=='state'
            assert w.h.sql(f"SELECT count(*) FROM provisiond.operations WHERE tenant_id='{t['tenant_id']}'")==counts
            w.h.event('w6_competing_admission_refused',operation=op,money_released=True,exclusion= released['exclusions'],status=409,no_new_operation=True)

        if arm in ('insufficient','kept'):
            # CNF-199: 22 available against over two and a half hours of
            # wind-down at 11 sats/hour. One native minor unit covers the
            # shortfall, but the full native cost rounds up to three.
            w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(descriptor,'{{hold_seconds}}','9000') WHERE account='{t['account']}'")
            w.h.sql(f"INSERT INTO provisiond.ledger_entries(tenant_id,seq,kind,amount_sats,balance_after,idempotency_key) SELECT '{t['tenant_id']}',max(seq)+1,'correction',-93,22,'fixture-consumed-available' FROM provisiond.ledger_entries WHERE tenant_id='{t['tenant_id']}'")
            assert available()==22, 'CNF-199: insufficient fixture must have a positive balance below the entire wind-down'
        if arm=='no_rate':w.h.sql("UPDATE provisiond.rates SET available=false WHERE currency='USD'")
        if arm=='wide_quote':
            # OPS-36: the wind-down floor fits even when a whole hour cannot be quoted.
            old_rate=w.h.sql("SELECT value::text FROM provisiond.rates WHERE currency='USD'")
            w.h.sql("UPDATE provisiond.rates SET value=value||'{\"rate_num\":10000000000000000}' WHERE currency='USD'")
        seen=sum(e['stage']=='request_received' and e['path']=='/search' for e in external(w,op))
        cut=w.control/'hold-step-101';cut.touch();proof(w,op,search='normal')
        w.start_engine();w.wait_status(op,'succeeded')
        cleanup=eventually(lambda:w.h.sql(f"SELECT id FROM provisiond.operations WHERE kind='delete' AND tenant_id='{t['tenant_id']}'"))
        state=operation_state(w,op)
        if arm=='covered':
            assert sum(e['stage']=='request_received' and e['path']=='/search' for e in external(w,op))>seen, 'CNF-87: the sweep must search again after money is released'
        # CNF-164 / OPS-36: the customer can see its attached machine and
        # the ordinary system cancellation record while the resource is present.
        machine=state['machine']
        current=operation_state(w,cleanup)['operation']
        customer=w.request('GET','/v1/operations/'+cleanup,tenant=t)
        assert machine['tenant_id']==t['tenant_id'] and machine['external_id'] in w.external()['resources'], 'CNF-164: attach to the tenant before provider deletion'
        assert current['machine_id']==machine['id'] and (
            customer['id'],customer['requested_by'],customer['system_reason'])==(
                cleanup,'system','late_attach_cleanup'), 'CNF-164: customer must see the routed system cancellation before destruction'
        assert current['episode_id']==state['episodes'][0]['id'], 'CNF-164: cancellation must belong to the machine episode'
        assert not any(e['stage']=='request_received' and e['path']=='/delete' for e in external(w,cleanup)), 'CNF-164: the cleanup record must precede the provider delete'
        assert state['machine']['first_unit_debit_id'] is None and not state['ledger']
        assert state['meter'][0]['high_water_mark']==state['machine']['created_at'],'unpaid first seed has no prepaid offset'
        assert len([d for d in state['deficiencies'] if d['cause'].startswith('unrecoverable_')])==2
        assert sum(c['state']=='open' for c in state['commitments'])==(arm in ('covered','unsearchable'))
        if arm=='kept':
            # OPS-36, LDG-62: the tenant pays in and extends before the fence, so the machine stays.
            # The commitment this opens covers the 9065 s wind-down and the hour asked for.
            w.h.sql(f"INSERT INTO provisiond.ledger_entries(tenant_id,seq,kind,amount_sats,balance_after,idempotency_key) SELECT '{t['tenant_id']}',max(seq)+1,'correction',78,100,'fixture-paid-in' FROM provisiond.ledger_entries WHERE tenant_id='{t['tenant_id']}'")
            extended=w.request('POST',f"/v1/machines/{machine['id']}/actions/extend-runway",dict(additional_seconds=3600),t,'late-kept-extension')
            opened=[c for c in operation_state(w,op)['commitments'] if c['state']=='open']
            assert [c['reserved_sats'] for c in opened]==[11+28] and available()==100-39,(opened,extended)
        assert sum(d['cause']=='late_attach_cleanup' for d in state['deficiencies'])==(arm not in ('covered','unsearchable'))
        if arm=='insufficient':
            loss=next(d for d in state['deficiencies'] if d['cause']=='late_attach_cleanup')
            assert len(state['commitments'])==1 and state['commitments'][0]['id']==released['commitment']['id'] and available()==22, 'CNF-199: only the previously released commitment may exist'
            assert (loss['native_minor'],loss['currency'],loss['absorbed_seconds'])==(3,'USD',0), 'CNF-199: deficiency must record the full native wind-down cost'
        if arm=='no_rate':assert all(d['rate_num'] is None for d in state['deficiencies'])
        deficiency_fields(w,op,state)
        cut.unlink()
        if arm=='no_rate':
            # OPS-41 step 4, LDG-65: the attempt waits for the rate, without a fence or a provider
            # call, and the engine keeps running.
            eventually(lambda:sum(e.get('decision')=='no_rate' for e in events(w.engine,'delete_decision'))>=2)
            assert not [e for e in external(w,cleanup) if e['path']=='/delete']
            waiting=operation_state(w,cleanup)
            assert waiting['machine']['destroy_committed'] is None and waiting['operation']['status'] in ('queued','running'), waiting['operation']
            w.h.results.append(dict(test='OPS-41-no-rate-step-4',result='pass'))
            w.h.sql("UPDATE provisiond.rates SET available=true WHERE currency='USD'")
        w.wait_status(cleanup,'succeeded')
        if arm=='kept':
            kept=operation_state(w,cleanup)
            assert (kept['episodes'][0]['close_reason'],kept['machine']['destroy_committed'])==('funded',None),kept['episodes']
            assert machine['external_id'] in w.external()['resources'] and not [e for e in external(w,cleanup) if e['path']=='/delete'], 'OPS-36: the extended machine stays'
            w.wait_status(deletion(w,t,machine['id'],'late-kept-delete'),'succeeded')
        assert machine['external_id'] not in w.external()['resources'], 'CNF-164: the recorded cancellation must remove the attached resource'
        if arm=='insufficient':
            final=operation_state(w,op)
            assert final['commitments']==state['commitments'] and not final['ledger'] and available()==22, 'CNF-199: cancel must leave no new commitment, customer debit or negative available'
        w.stop_engine();checkpoint(w,op,'late attach '+arm,late_state=state,cleanup=operation_state(w,cleanup),original_release=released)
        if arm=='wide_quote':w.h.sql(f"UPDATE provisiond.rates SET value='{old_rate}' WHERE currency='USD'")
        one_purchase(w,op);restore_resource(w,t)
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"meter_seconds\":1}'")
    # The replay that ends this case can refuse: one stored value changed in a copy of its history.
    import oracle
    w.h.event('books_refusals',verdicts=oracle.refusals(oracle.read(w.h)))
    ill_formed(w.h)

# STO-12: for each constraint of migration 0026 one write that breaks it, made from the rows of `late`.
LEDGER="INSERT INTO provisiond.ledger_entries(tenant_id,seq,kind,amount_sats,balance_after,idempotency_key,commitment_id,deposit_id) SELECT %s FROM provisiond.ledger_entries l WHERE l.kind='%s' LIMIT 1"
OUTAGE="INSERT INTO provisiond.operator_deficiencies(provider_account,subject_kind,subject_id,operation_id,cause,native_minor,currency,idempotency_key,absorbed_from,absorbed_until,absorbed_seconds) SELECT 'sim-a','machine',min(id::text)::uuid,gen_random_uuid(),'rate_outage',0,'USD','refused-'||n,now(),%s FROM provisiond.machines,generate_series(1,%d) n GROUP BY n"
OTHERS="(SELECT %s FROM provisiond.%s o WHERE o.tenant_id<>%s.tenant_id LIMIT 1)"
REFUSED=dict(
    commitment_closed_holds_nothing="UPDATE provisiond.commitments SET reserved_sats=1 WHERE state='closed'",
    commitment_machine_same_tenant="INSERT INTO provisiond.commitments(tenant_id,machine_id,reserved_sats,state) SELECT m.tenant_id,"+OTHERS%('o.id','machines','m')+",0,'open' FROM provisiond.machines m LIMIT 1",
    machine_customer_rate="UPDATE provisiond.machines SET customer_rate_num=-1",
    ledger_commitment_same_tenant=LEDGER%("tenant_id,100,kind,amount_sats,balance_after,'refused',"+OTHERS%('o.id','commitments','l')+",NULL",'usage_debit'),
    ledger_debit_has_commitment=LEDGER%("tenant_id,100,kind,amount_sats,balance_after,'refused',NULL,NULL",'usage_debit'),
    ledger_sign=LEDGER%("tenant_id,100,kind,-amount_sats,balance_after,'refused',commitment_id,NULL",'usage_debit'),
    payment_credited_exactly="UPDATE provisiond.payments SET amount_sats=amount_sats+1",
    deficiency_clamp_positive="UPDATE provisiond.operator_deficiencies SET cause='clamp_overflow',clamped_sats=0",
    deficiency_outage_seconds=OUTAGE%("now()+interval '1500 milliseconds',1",1),
    rate_outage_one_open=OUTAGE%('NULL,0',2),
    machine_fence_own_episode="UPDATE provisiond.machines m SET meter_stopped_at=NULL,destroy_committed=(SELECT e.id FROM provisiond.episodes e WHERE e.machine_id<>m.id LIMIT 1)",
    machine_gone_unfenced="UPDATE provisiond.machines m SET destroy_committed=e.id FROM provisiond.episodes e WHERE e.machine_id=m.id AND m.meter_stopped_at IS NOT NULL")

def ill_formed(h):
    for name,write in REFUSED.items():
        try:h.sql(write)
        except AssertionError as refusal:assert f'constraint "{name}"' in str(refusal),(name,str(refusal))
        else:raise AssertionError(f'{name} must refuse: {write}')
    h.event('ill_formed_refused',constraints=list(REFUSED))

def gone_reply(w):
    from w6_gone_reply import probe
    w.stop_engine();probe(w)

def worker_exact(w):
    from w6_exact import probe
    probe(w)

def account(w):
    w.stop_engine();t,_,op=admit(w,'account-sweep')
    original=json.loads(w.h.sql(f"SELECT descriptor FROM provisiond.provider_accounts WHERE account='{t['account']}'"))
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(dict(original,temporary_keys=True)),t['account']))
    w.provider_control(mode='normal',key_fault='delete_rate_limited')
    w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    machine=w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")
    registered=next(e['key'] for e in external(w,op) if e['stage']=='key_registered')
    w.provider_control(fixture_key=dict(registered,in_use=True),key_fault='normal')
    w.h.sql(f"""UPDATE provisiond.machines SET created_at=created_at-interval '2 days' WHERE id='{machine}';
        UPDATE provisiond.operations SET updated_at=updated_at-interval '2 days' WHERE id='{op}';
        UPDATE provisiond.idempotency_records SET created_at=created_at-interval '2 days',
            expires_at=expires_at-interval '2 days' WHERE resource_id='{op}'""")
    seen=len([e for e in w.h.events if e.get('event')=='protocol_response' and e.get('tag')=='C'
              and 'SELECT to_json(EXISTS(SELECT 1 FROM provisiond.enrolments' in e.get('query','')])
    eventually(lambda:len([e for e in w.h.events if e.get('event')=='protocol_response' and e.get('tag')=='C'
                           and 'SELECT to_json(EXISTS(SELECT 1 FROM provisiond.enrolments' in e.get('query','')])>=seen+2)
    assert w.h.sql(f"SELECT count(*) FROM provisiond.operations WHERE id='{op}'")=='1', 'live machine lost temporary key ownership'
    actual=next(e['value'] for e in external(w,op) if e['stage']=='resource_created')
    w.provider_control(fixture_resource=dict(actual,state='stopped'))
    # Extra independent unrecorded resources force multiple local pages.
    for i in range(3):w.provider_control(fixture_resource=dict(actual,external_id='UNRECORDED-'+str(i),correlator=None))
    w.start_engine()
    eventually(lambda:operation_state(w,op)['machine']['state']=='stopped')
    eventually(lambda:any(e['external_id']=='UNRECORDED-0' for e in w.events('engine','unrecorded_provider_resource')))
    assert not any(e['stage']=='key_deleted' for e in external(w,op))
    assert w.h.sql("SELECT count(*) FROM provisiond.machines WHERE external_id LIKE 'UNRECORDED-%'")=='0'
    # CNF-245, STO-17: the pass reads the machines of one account, and the index of that constraint leads with the account.
    index=w.h.sql("SELECT pg_get_indexdef('provisiond.machines_provider_account_external_id_key'::regclass)")
    assert index.endswith('(provider_account, external_id)'),index
    w.stop_engine();w.provider_control(remove_resource=actual['external_id']);proof(w,None,enumeration='incomplete')
    w.start_engine();eventually(lambda:any(e['complete'] is False for e in events(w.engine,'account_pass_complete')))
    assert operation_state(w,op)['machine']['meter_stopped_at'] is None
    w.stop_engine();proof(w,None,enumeration='rate_limited')
    w.start_engine();eventually(lambda:any(e['stage']=='enumeration_refused' for e in w.external()['events']))
    assert operation_state(w,op)['machine']['meter_stopped_at'] is None
    w.h.event('w6_enumeration_throttle_activated',operation=op,not_gone=True,provider=[e for e in w.external()['events'] if e['stage']=='enumeration_refused'])
    w.stop_engine();proof(w,None,direct='failed')
    w.start_engine();eventually(lambda:any(e['stage']=='resolution_direct_activated' for e in w.external()['events'] if e.get('command') is None))
    assert operation_state(w,op)['machine']['meter_stopped_at'] is None
    w.stop_engine();proof(w,None);w.start_engine()
    eventually(lambda:operation_state(w,op)['machine']['state']=='deleted')
    w.provider_control(fixture_key=dict(registered,in_use=False))
    eventually(lambda:any(e['stage']=='key_deleted' for e in external(w,op)))
    w.stop_engine()
    w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary='paginated complete account pass and direct confirmation',snapshot=operation_state(w,op),provider=w.external())
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(original),t['account']))

def delete_classification(w):
    t,_,machine=create(w,'delete-classification')
    barrier=w.h.root/'provider/hold-reconciliation';barrier.touch()
    for arm,step,crash in [('before',102,False),('after',103,False),('restart-null',102,True),('restart-set',103,True)]:
        op=deletion(w,t,machine,'delete-classification-'+arm)
        control=w.control/(('hold-step-' if crash else 'fail-step-')+str(step));control.touch()
        p=w.start_engine()
        if crash:
            eventually(lambda:any(e['event']=='dispatch_step_held' and e['operation']==op for e in events(p)))
            w.stop_engine();control.unlink();w.start_engine();assert w.status(op)=='needs_reconciliation'
        else:
            w.wait_status(op,'failed' if arm=='before' else 'needs_reconciliation');control.unlink()
        state=operation_state(w,op)
        assert (state['operation']['write_started_at'] is not None)==(step==103)
        assert state['machine']['meter_stopped_at'] is None and any(c['state']=='open' for c in state['commitments'])
        assert not [e for e in external(w,op) if e['path']=='/delete'],'classification boundary must precede provider mutation'
        w.h.event('w6_causal_trace',scenario=w.case,operation=op,boundary=arm,snapshot=state,provider=external(w,op))
        w.stop_engine()
        if state['operation']['status']=='needs_reconciliation':
            body=dict(resolution='abandoned' if arm=='after' else 'not_applied',operator_ref='opref-delete')
            operator(w,f'/v1/operations/{op}/actions/resolve',body,'classify-resolution-'+arm)
            assert operation_state(w,op)['commitments']==state['commitments'],'delete abandonment must preserve running funding'
    barrier.unlink()

def eligible(w,op):
    # This test targets a later transaction boundary, not a visibility timeout.
    # Advance only its fixture wait-end age beyond the retained effective max;
    # neither the declaration nor any ordinary application bound is changed.
    seconds=int(w.h.sql(f"SELECT ceil(greatest((a.descriptor->>'visibility_seconds')::numeric,COALESCE((SELECT max(extract(epoch FROM observed_at-dispatched_at)) FROM provisiond.provider_observations WHERE provider_account=o.provider_account),0)))::bigint+1 FROM provisiond.operations o JOIN provisiond.provider_accounts a ON a.account=o.provider_account WHERE o.id='{op}'"))
    w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-{seconds}*interval '1 second' WHERE id='{op}'")
    w.h.event('w6_fixture_clock',operation=op,elapsed_seconds=seconds,basis='eligible beyond stored effective visibility before transaction fault; ordinary bounds unchanged')

def resolving(w):
    # OPS-27/29: one reconciliation task traces each pending operation's
    # decision on its own line just before that operation's resolution
    # transaction, so the newest decision names a held resolution statement.
    decisions=[e for e in events(w.engine) if e['event'] in ('resolution_search','delete_resolution_read')]
    assert decisions,'held resolution statement has no traced operation'
    return decisions[-1]['operation']

def held_resolution(w,op,statement):
    """Hold the reply to op's resolution COMMIT, given an armed gate on resolution statements."""
    connection=statement.wait();passed=[]
    # An earlier scenario's pending operation can be eligible in this pass (its
    # wall-clock window); let it land and hold only this operation's COMMIT reply.
    while (other:=resolving(w))!=op:
        assert other not in passed,'foreign resolution statement repeated'
        passed.append(other);later=w.h.proxy.arm('resolution=$4','send')
        statement.release();statement=later;connection=statement.wait()
    w.h.event('w6_resolution_reply_target',operation=op,let_by=passed,session=connection['pid'])
    gate=w.h.proxy.arm('store COMMIT','commit_reply',session=connection['pid'])
    statement.release()
    return connection,gate

def resolution_reply(w):
    _,_,op,hold=lost(w,'resolution-reply',search='normal')
    eligible(w,op)
    enumeration=w.h.root/'provider/hold-enumerate';enumeration.touch()
    statement=w.h.proxy.arm('resolution=$4','send')
    w.start_engine();hold.unlink()
    connection,gate=held_resolution(w,op,statement)
    try:
        gate.wait();w.wait_status(op,'succeeded');before=snapshot(w,op)
        w.h.proxy.close_connection(connection,'resolution_reply_lost');gate.release()
        eventually(lambda:any(e['event']=='resolution_recorded' and e['operation']==op for e in events(w.engine)))
        w.stop_engine();after=snapshot(w,op)
        assert before==after,'resolution whole-store repeat must preserve every landed effect'
        one_purchase(w,op)
        checkpoint(w,op,'landed resolution COMMIT reply lost and whole transaction repeated',before=before,after=after)
    finally:gate.release();enumeration.unlink(missing_ok=True)

def exit_accounting(w):
    t,op,machine=create(w,'exit-elapsed')
    # A controlled billing clock sets a real lifecycle's unclosed tail two hours
    # behind the reply. No production duration or retry bound is shortened.
    w.h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark=clock_timestamp()-interval '2 hours' WHERE subject_id='{machine}'")
    w.h.sql("UPDATE provisiond.fixture_rate_history SET accepted_at=clock_timestamp()-interval '1 day' WHERE currency='USD'")
    delete=deletion(w,t,machine,'exit-elapsed-key')
    before=operation_state(w,delete)
    w.start_engine();w.wait_status(delete,'succeeded');w.stop_engine()
    final=operation_state(w,delete)
    usage=[e for e in final['ledger'] if e['kind']=='usage_debit']
    assert usage and sum(-e['amount_sats'] for e in usage)==12,'elapsed exit must debit remaining authority before release'
    # LDG-31/STO-37: independent exact fixture arithmetic, not a reversed ceil.
    from datetime import datetime
    from fractions import Fraction
    import math
    elapsed=datetime.fromisoformat(final['machine']['meter_stopped_at'])-datetime.fromisoformat(before['meter'][0]['high_water_mark'])
    micros=(elapsed.days*86400+elapsed.seconds)*1000000+elapsed.microseconds
    computed=math.ceil(Fraction(11*micros,3600*1000000))
    clamps=[d for d in final['deficiencies'] if d['cause']=='clamp_overflow']
    assert len(clamps)==1 and clamps[0]['clamped_sats']==computed-12>0
    assert (clamps[0]['rate_num'],clamps[0]['rate_den'])==(10,1),'LDG-66 unchanged current opening rate remains recorded'
    assert sum(e['native_minor'] for e in usage)+clamps[0]['native_minor']==math.ceil(Fraction(micros,3600*1000000))
    w.h.event('w6_exact_clamp',operation=delete,computed_sats=computed,customer_debit=12,
        clamped_sats=clamps[0]['clamped_sats'],elapsed_microseconds=micros,native_remainder=clamps[0]['native_minor'])
    assert all(c['state']=='closed' and c['reserved_sats']==0 for c in final['commitments'])
    assert final['meter'][0]['high_water_mark']==final['machine']['meter_stopped_at']
    w.h.event('w6_causal_trace',scenario=w.case,operation=delete,boundary='elapsed two-hour exit, clamp, empty authority and atomic close',before=before,snapshot=final,provider=external(w,delete),clock='explicit fixture high-water/rate acceptance timestamps; real reply observation')

def complete_search(w,p,op,account):
    """OPS-27/29: the first complete (authoritative) search of op traced by engine p.
    A refused channel read leaves a search incomplete; it resolves nothing and the
    operation stays pending (reconciliation.rs: each resolution sweep runs the pending
    loop, then OPS-33's release, then traces resolution_sweep_complete, which ends a
    pass here). pvr-lr4r: PRV-36 skips op silently in any pass inside its effective window,
    which is recomputed every pass and widens when another operation's observation is
    recorded, while that pass still completes. So a pass counts only
    when it traced a search of op: the third counted pass means op's first search and
    two later searches were all incomplete; the trace is read in order, so a search
    after that cutoff is not accepted. 120 s is a liveness guard only."""
    end=time.monotonic()+120
    while True:
        exited=p.poll() is not None;searches=[];passes=0;skipped=0;searched=False
        for e in events(p):
            if e.get('event')=='resolution_search' and e.get('operation')==op:
                if e['evidence']['authoritative'] is True:
                    w.h.event('w6_complete_search',operation=op,counted_passes=passes,pass_bound=3,skipped_passes=skipped,
                        incomplete_searches=len(searches),liveness_guard_seconds=120,elapsed_seconds=120-(end-time.monotonic()))
                    return e,searches
                searches.append(e);searched=True
            elif searches and e.get('event')=='resolution_sweep_complete':
                if not searched:
                    skipped+=1;continue
                passes+=1;searched=False
                if passes==3:break
        stop=('two later passes searched it again without a complete search' if passes==3
            else 'engine exited' if exited else '120 s liveness guard' if time.monotonic()>=end else None)
        assert stop is None,(f"no complete two-channel search: {stop}; incomplete searches={[e['evidence'] for e in searches]}"
            f"; later passes that did not search it={skipped}")
        time.sleep(.05)


def skipped_passes(w,p,op,account,**complete):
    """pvr-lr4r forcing, test setup only: once op's first search (made incomplete by the
    caller's proof) is traced, record one sample on op's account 25 s longer than op's age
    since its wait end, as another operation's slow observation would. The effective window
    then exceeds op's age, so PRV-36 skips op in the next passes (two fit even at about 11 s
    a pass) while the sweep still completes; the complete two-channel proof is
    restored for the search after."""
    import uuid
    from harness import eventually
    first=eventually(lambda:[e for e in events(p,'resolution_search') if e['operation']==op])[0]['evidence']
    assert (first['matches'],first['authoritative'],first['single_match'])==(2,False,False), (
        'OPS-27/33 two identities in a partial search do not establish a single match',first)
    w.h.sql(f"INSERT INTO provisiond.provider_observations SELECT provider_account,'{uuid.uuid4()}',clock_timestamp()-(clock_timestamp()-COALESCE(mutation_wait_ended_at,updated_at)+interval '25 seconds'),clock_timestamp() FROM provisiond.operations WHERE id='{op}' AND provider_account='{account}'")
    w.h.event('w6_forced_window',operation=op,sample_seconds='age since wait end plus 25',basis='one recorded sample widens the account window after the first search; declaration and ordinary bounds unchanged')
    proof(w,op,**complete)


def skips_observed(w,p,op,account):
    """pvr-lr4r forcing check: the forced condition really occurred before the complete search,
    read from the engine trace apart from complete_search: an incomplete first search, then at
    least two sweeps that did not search op (enough for the earlier count)."""
    incomplete=skipped=0;searched=False
    for e in events(p):
        if e.get('event')=='resolution_search' and e.get('operation')==op:
            if e['evidence']['authoritative'] is True:break
            incomplete+=1;searched=True
        elif incomplete and e.get('event')=='resolution_sweep_complete':
            skipped+=not searched;searched=False
    w.h.event('w6_forced_skips',operation=op,incomplete_searches=incomplete,skipped_passes=skipped)
    assert incomplete>=1 and skipped>=2,('forced skipped passes did not occur before the complete search',incomplete,skipped)


def pass_finished(w,p,op,account):
    """pvr-jp4o forcing: let the sweep that traced op's complete search finish, so that its
    OPS-33 step, which follows the searches (reconciliation.rs), has run before the engine
    stops."""
    from harness import eventually
    def finished():
        found=False
        for e in events(p):
            if e.get('event')=='resolution_search' and e.get('operation')==op and e['evidence']['authoritative'] is True:found=True
            elif found and e.get('event')=='resolution_sweep_complete':return True
    eventually(finished)


UNSEARCHED='the commitment closed with no search of the incomplete-channel proof by the engine started for this step'


def incomplete_search(w,p,op,account):
    """pvr-4fyf, OPS-27/29/33: the search of op traced by engine p that read the incomplete-channel
    proof, or None, with the evidence of every search of op p traced before it stopped reading. p
    started after that proof was posted, and op's age is past OPS-33's 60 s for all of p's life, so
    p's first resolution sweep closes the commitment after its pending loop, and only then traces
    resolution_sweep_complete (reconciliation.rs). So p's trace is read in order up to the first of
    those: a later search could follow the close. A search counts
    when its evidence is not authoritative and has no matches: the proof answers the orders channel
    completely and empty, so only the alternate channel's incomplete reply or a refused read takes
    authority away, provided p traced no refused read of op's orders channel since its previous
    search of op. The search's evidence names no channel, and a search that never read a channel
    (reconcile_create's correlator guard, reconciliation.rs:514-535) has the same shape, so the
    alternate read must also show: p traced a refused read of op's alternate channel since its
    previous search of op, or the simulator journal holds a non-authoritative reply to a resolution
    search of op after the incomplete proof was posted and before the commitment closed (its wall
    clock stamp against the commitment's closed_at, set by OPS-33's release; later passes search op
    again). Only p runs after that proof, and under this proof only the alternate channel's reply is
    non-authoritative (simulator.py /search). Read just after the close is seen, everything p traced
    before the close is there."""
    journal=w.external()['events']
    closed=float(w.h.sql(f"SELECT extract(epoch FROM c.closed_at) FROM provisiond.commitments c JOIN provisiond.operations o ON o.commitment_id=c.id WHERE o.id='{op}'"))
    proofs=[e for e in journal if e['stage']=='evidence_control_activated' and e['value'].get('operation')==op]
    posted=proofs[-1]['sequence'] if proofs and proofs[-1]['value'].get('incomplete_channel')=='alternate' else None
    replied=posted is not None and any(e['stage']=='resolution_evidence_returned' and e.get('command')==op
        and e['channel']=='alternate' and e['sequence']>posted and e['authoritative'] is False
        and e['timestamp']<closed for e in journal)
    refused=set();searches=[]
    for e in events(p):
        if e.get('event')=='resolution_read_refused' and e.get('operation')==op:refused.add(e.get('channel'))
        elif e.get('event')=='resolution_search' and e.get('operation')==op:
            searches.append(e['evidence'])
            if (e['evidence']['authoritative'] is False and e['evidence']['matches']==0 and 'orders' not in refused
                    and (replied or 'alternate' in refused)):
                return e['evidence'],searches,dict(incomplete_reply=replied,refused=sorted(refused))
            refused=set()
        elif e.get('event')=='resolution_sweep_complete':break
    return None,searches,dict(incomplete_reply=replied,refused=sorted(refused))


def wider_window(w,op,account):
    """pvr-4fyf forcing, test setup only: once the incomplete-channel step has aged op's wait end,
    record one sample on op's account 60 s longer than op's age since its wait end, as another
    operation's slow observation would. The effective window then exceeds op's age for the step's
    engine, past OPS-33's 60 s, so that engine closes the commitment while PRV-36 skips the read."""
    import uuid
    w.h.sql(f"INSERT INTO provisiond.provider_observations SELECT provider_account,'{uuid.uuid4()}',clock_timestamp()-(clock_timestamp()-mutation_wait_ended_at+interval '60 seconds'),clock_timestamp() FROM provisiond.operations WHERE id='{op}' AND provider_account='{account}'")
    w.h.event('w6_forced_window',operation=op,account=account,sample_seconds='age since wait end plus 60',basis='one recorded sample widens the account window after the step read it; declaration and ordinary bounds unchanged')


def mutation_request_count(w,path):
    return sum(e['path']==path for e in w.external()['events'] if e['stage']=='request_received')


def order_request_count(w):
    return mutation_request_count(w,'/order')


def age_past_search_windows(w,op):
    aged=int(w.h.sql(f"SELECT greatest(61,ceil(greatest(COALESCE((a.descriptor->>'visibility_seconds')::numeric,1),COALESCE((SELECT max(extract(epoch FROM p.observed_at-p.dispatched_at)) FROM provisiond.provider_observations p WHERE p.provider_account=o.provider_account),0)))::bigint+1) FROM provisiond.operations o JOIN provisiond.provider_accounts a ON a.account=o.provider_account WHERE o.id='{op}'"))
    w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-{aged}*interval '1 second' WHERE id='{op}'")
    return aged


def channels(w,force=None):
    key='all-channels'
    # CNF-32 (OPS-12/SEC-27): count every request, including provider refusals.
    before_create=order_request_count(w)
    t,body,op,hold=lost(w,key,search='normal')
    assert order_request_count(w)==before_create+1,'CNF-32: expected one order request after the dropped reply'
    if force=='aged':
        # pvr-jp4o forcing: the setup since lost() set wait end took past OPS-33's 60 s negative window.
        w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '61 seconds' WHERE id='{op}'")
        w.h.event('w6_fixture_clock',operation=op,negative_seconds=60,elapsed_seconds=61,basis='forced: setup since lost() outlasts the negative window')
    original=json.loads(w.h.sql(f"SELECT descriptor FROM provisiond.provider_accounts WHERE account='{t['account']}'"))
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(dict(original,channels=['orders','alternate'])),t['account']))
    resource=next(e['value'] for e in external(w,op) if e['stage']=='resource_created')
    other=dict(resource,channel='alternate',external_id=resource['external_id']+'-independent-candidate')
    proof(w,op,channels={'orders':[resource],'alternate':[other]})
    if force=='skipped':proof(w,op,channels={'orders':[resource],'alternate':[other]},incomplete_channel='alternate')
    before_union=external(w,op)[-1]['sequence']
    # pvr-jp4o, OPS-33/PRV-36: the commitment closes 60 s after wait end, and the first search
    # waits the effective window from it. Set it just before this engine starts, as before the
    # incomplete-channel step below, so setup time since lost() counts against neither.
    w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp() WHERE id='{op}'")
    w.h.event('w6_fixture_clock',operation=op,negative_seconds=60,elapsed_seconds=0,basis='wait end set just before the two-channel engine start; ordinary bounds unchanged')
    p=w.start_engine();hold.unlink()
    if force=='skipped':skipped_passes(w,p,op,t['account'],channels={'orders':[resource],'alternate':[other]})
    seen,incomplete=complete_search(w,p,op,t['account'])
    if force=='skipped':skips_observed(w,p,op,t['account'])
    if force=='aged':pass_finished(w,p,op,t['account'])
    w.stop_engine()
    # Report what the complete search and the stopped engine left, so a failure is diagnosable.
    # OPS-33 closes the commitment 60 s after wait end; it must still be open here so the
    # incomplete-channel step below is the one that closes it.
    state=snapshot(w,op);machines=state['machines'];commitment=state['commitment']['state'];earlier=[e['evidence'] for e in incomplete]
    searched=sorted({e['channel'] for e in external(w,op) if e['sequence']>before_union
        and e['stage']=='request_received' and e['path']=='/search' and e['resolution'] is True})
    w.h.event('w6_channel_union_search',operation=op,searched_channels=searched,machines=machines,
        commitment=commitment,evidence=seen['evidence'],incomplete_searches=earlier)
    assert seen['evidence']['matches']==2 and not machines and commitment=='open' and not pending(w,op)['machines'],(
        'resolution searches every declared channel')
    checkpoint(w,op,'union across both channels before cardinality; one purchase, independently seeded second candidate',evidence=seen['evidence'],incomplete_searches=earlier)
    proof(w,op,channels={'orders':[],'alternate':[]},incomplete_channel='alternate')
    # pvr-4fyf, OPS-33/PRV-36: OPS-33 closes the commitment 60 s after wait end with no read, while
    # PRV-36 forbids the read inside the account's effective window, which no bound keeps below 61 s
    # (samples only widen it, STO-53). Age the wait end past both, the window read now with no engine
    # running, so the first pass of the engine below is due to search op before it closes the commitment.
    aged=age_past_search_windows(w,op)
    w.h.event('w6_fixture_clock',operation=op,negative_seconds=60,elapsed_seconds=aged,basis='past the negative window and the effective window read before the incomplete-channel engine start; ordinary bounds unchanged')
    if force=='unsearched':wider_window(w,op,t['account'])
    p=w.start_engine();eventually(lambda:snapshot(w,op)['commitment']['state']=='closed')
    search,searches,alternate=incomplete_search(w,p,op,t['account'])
    w.stop_engine()
    resolution=snapshot(w,op)['operation']['resolution']
    absent_recorded=any(e['operation']==op and e['resolution']=='absent' and e['affected'] is True
        for e in events(p,'resolution_recorded'))
    w.h.event('w6_incomplete_channel_search',operation=op,aged_seconds=aged,search=search,searches=searches,
        alternate=alternate,resolution=resolution,absent_recorded=absent_recorded)
    assert resolution is None,'incomplete channel cannot establish absence'
    assert search,(f"{UNSEARCHED}: OPS-33 closed it while PRV-36 skipped the read; searches of op that engine traced "
        f"before its first pass of op's account ended={searches}; alternate channel evidence={alternate}")
    pending(w,op)
    if force=='unsearched':return
    # OPS-28/33 and API-11: a released commitment leaves the create open, with one order and the same replay.
    one_purchase(w,op)
    before_replay=order_request_count(w)
    replay=w.request('POST','/v1/machines',body,t,key,status=202)
    after_replay=order_request_count(w)
    w.h.event('w6_pending_create_replay',operation=op,replayed_operation=replay.get('id'),
        order_requests_before_create=before_create,order_requests_before_replay=before_replay,
        order_requests_after_replay=after_replay)
    assert before_replay==before_create+1,'one order request through incomplete-channel recovery'
    assert replay.get('id')==op,'replaying the pending create returns the same operation'
    assert after_replay==before_create+1,'replaying the pending create sends no order request'
    proof(w,op,channels={'orders':[resource],'alternate':[dict(resource,channel='alternate')]})
    hold_step=w.control/'hold-step-101';hold_step.touch();w.start_engine();w.wait_status(op,'succeeded');w.stop_engine();hold_step.unlink()
    assert len(snapshot(w,op)['machines'])==1,'same external identity across channels deduplicates before cardinality'
    one_purchase(w,op)
    assert order_request_count(w)==before_create+1,'CNF-32: expected one order request through reconciliation'
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(original),t['account']))


def cnf281_duplicate_after_positive(w,op,account,descriptor,purchase,arm,before_create):
    before=external(w,op)[-1]['sequence']
    incomplete=arm=='legacy-single-match-incomplete'
    unsearched_progress=arm.endswith('reconfigured-in-progress')
    alternate_only=unsearched_progress or arm=='alternate-progress'
    matching_channel='alternate' if alternate_only else 'orders'
    channels=['orders','alternate'] if incomplete else [matching_channel]
    if incomplete or alternate_only:
        descriptor=dict(descriptor,channel=matching_channel,channels=channels)
        w.h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(descriptor),account))
    if alternate_only:
        other=dict(purchase,channel='alternate')
        duplicate=dict(other,external_id=other['external_id']+'-duplicate')
        proof(w,op,channels={'alternate':[other,duplicate]})
    else:
        proof(w,op,search='many',incomplete_channel='alternate' if incomplete else None)
    p=w.start_engine()
    eventually(lambda:events(p,'resolution_sweep_complete'))
    w.stop_engine()
    state=pending(w,op)
    replies=[e for e in external(w,op) if e['stage']=='resolution_evidence_returned'
        and e['sequence']>before]
    evidence=state['operation']['error']['details']['reconciliation']
    order_requests=order_request_count(w)-before_create
    w.h.event('w6_cnf281_duplicate_after_match',operation=op,arm=arm,search_replies=replies,
        reconciliation=evidence,status=state['operation']['status'],
        resolution=state['operation']['resolution'],order_requests=order_requests,
        commitment=state['commitment']['state'],
        reserved_sats=state['commitment']['reserved_sats'])
    assert {e['channel'] for e in replies}==set(channels),'probe must exercise the declared channels'
    assert all(e['authoritative'] is True and len({r['external_id'] for r in e['resources']})==2
        for e in replies if e['channel']==matching_channel),(
        'probe requires two distinct matches on the declared channel')
    if incomplete:
        assert all(e['authoritative'] is False and e['resources']==[]
            for e in replies if e['channel']=='alternate'),'probe requires an incomplete alternate reply'
    if arm=='alternate-progress':
        assert all(e['search']=='normal' for e in replies),'duplicate reply reports no current progress'
        assert order_requests==1,'one order request through duplicate recovery'
    if unsearched_progress:
        assert evidence['matches']==2 and not evidence['single_match'],'two exact matches supersede single-match evidence'
        assert evidence['in_progress'] is True and state['commitment']['state']=='open' and state['commitment']['reserved_sats']==43,(
            'OPS-33 retains known progress on an unsearched channel')
        assert evidence.get('in_progress_channels')==['orders'],'progress retains its source channel'
    else:
        assert evidence['matches']==2 and not evidence['single_match'] and not evidence['in_progress'] and state['commitment']['state']=='closed' and state['commitment']['reserved_sats']==0,(
            'OPS-33 releases the commitment when the search confirms duplicate matches')
    one_purchase(w,op)


def cnf281_uncovered(w,account,arm,search):
    legacy=arm.startswith('legacy-')
    before_create=order_request_count(w)
    _,_,op,hold=lost(w,'cnf281-'+arm,search=search)
    purchase=next(e['value'] for e in external(w,op) if e['stage']=='resource_created')
    assert purchase['account']==account and purchase['channel']=='orders'
    summary=snapshot(w,op)['operation']['request_summary']
    licensed=summary['correlator'].get('channel')
    original=json.loads(w.h.sql(f"SELECT descriptor FROM provisiond.provider_accounts WHERE account='{account}'"))
    channel='alternate' if arm in ('reconfigured','alternate-progress') else 'orders'
    descriptor=dict(original,channel=channel,channels=[channel])
    try:
        if legacy:
            # An older licence has only the correlator kind and value.
            w.h.sql(f"UPDATE provisiond.operations SET request_summary=request_summary #- '{{correlator,channel}}' WHERE id='{op}'")
        w.h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(descriptor),account))
        aged=age_past_search_windows(w,op)
        p=w.start_engine();hold.unlink()
        eventually(lambda:events(p,'resolution_sweep_complete'))
        # A sweep can attach an earlier arm's machine late and queue its cleanup. A stop inside that delete
        # leaves the machine recorded but gone, and the next arm's held reads then keep its pass incomplete.
        eventually(lambda:w.h.sql(f"SELECT count(*) FROM provisiond.operations WHERE provider_account='{account}' AND kind='delete' AND status IN ('queued','running')")=='0')
        w.stop_engine()
        final=snapshot(w,op)
        journal=w.external()
        replies=[e for e in journal['events'] if e.get('command')==op
            and e['stage']=='resolution_evidence_returned']
        present=journal['resources'][purchase['external_id']]['present']
        recorded=[e for e in events(p,'resolution_recorded') if e['operation']==op]
        operation=final['operation']
        stored=operation['request_summary']['correlator'].get('channel')
        evidence=(operation['error']['details'].get('reconciliation',{})
            if operation['resolution'] is None else {})
        w.h.event('w6_cnf281_reconfigured',operation=op,arm=arm,ordered_channel=purchase['channel'],
            licensed_channel=licensed,stored_channel=stored,declared_channels=[channel],
            aged_seconds=aged,search_replies=replies,provider_resource_present=present,recorded=recorded,
            status=operation['status'],resolution=operation['resolution'],reconciliation=evidence,
            commitment=final['commitment']['state'],reserved_sats=final['commitment']['reserved_sats'],
            machines=len(final['machines']))
        assert replies and {e['channel'] for e in replies}=={channel} and all(
            e['authoritative'] is True and e['search']==search for e in replies),(
            'probe requires a complete search of only the declared channel')
        if arm.startswith('legacy-single-match'):
            assert all([r['external_id'] for r in e['resources']]==[purchase['external_id']]
                for e in replies),'probe requires one exact provider match'
        else:
            assert all(e['resources']==[] for e in replies),'probe requires an empty resource listing'
        assert present is True,'probe lost the original orders-channel resource'
        one_purchase(w,op)
        assert operation['resolution'] is None,(
            'CNF-281 unrecorded order channel cannot establish absence' if legacy else
            'CNF-281 other-channel search cannot establish absence')
        assert licensed=='orders' and stored==(None if legacy else 'orders'),(
            'order licence records the dispatch channel and reconciliation preserves it')
        assert operation['status']=='needs_reconciliation' and not final['machines']
        if search=='in_progress' or legacy and search=='normal':
            marker='in_progress' if search=='in_progress' else 'single_match'
            assert evidence.get(marker) is True and final['commitment']['state']=='open' and final['commitment']['reserved_sats']==43,(
                'OPS-33 retains the commitment while positive evidence awaits resolution')
            if search=='in_progress':
                assert evidence.get('in_progress_channels')==[channel],'progress records the searched channel'
            cnf281_duplicate_after_positive(w,op,account,descriptor,purchase,arm,before_create)
        else:
            assert final['commitment']['state']=='closed' and final['commitment']['reserved_sats']==0,(
                'OPS-33 releases the commitment while the create remains open')
    finally:
        w.stop_engine()
        if hold.exists():hold.unlink()
        w.h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(original),account))


def cnf281_reconfigured(w):
    """CNF-281: empty listings cannot settle a lost reply with unproven channel coverage."""
    from w6_continuation import dedicated_account
    from w6_forced_waits import retire
    account='sim-cnf281'
    saved=dedicated_account(w,account)
    try:
        cnf281_uncovered(w,account,'reconfigured','normal')
        cnf281_uncovered(w,account,'legacy-empty','empty')
        cnf281_uncovered(w,account,'legacy-single-match','normal')
        cnf281_uncovered(w,account,'legacy-in-progress','in_progress')
        cnf281_uncovered(w,account,'legacy-single-match-incomplete','normal')
        cnf281_uncovered(w,account,'reconfigured-in-progress','in_progress')
        cnf281_uncovered(w,account,'legacy-reconfigured-in-progress','in_progress')
        cnf281_uncovered(w,account,'alternate-progress','in_progress')
    finally:
        retire(w,account,saved)

from w6_edges import measurement,episode_order,meter_edges,default_hooks,cleanup_pricing

SCENARIOS=dict(zip(CASES,[measurement,positive,empty,delayed,conflicting,multiple,startup,human,caller_delete,delete_evidence,episodes,late,gone_reply,worker_exact,account,delete_classification,resolution_reply,exit_accounting,channels,episode_order,meter_edges,default_hooks],strict=True))
CASES.insert(CASES.index('w6_meter_edges'), 'w6_cleanup_pricing')
SCENARIOS['w6_cleanup_pricing'] = cleanup_pricing
from w6_extension import EXTENSION
CASES[CASES.index('w6_cleanup_pricing'):CASES.index('w6_cleanup_pricing')]=list(EXTENSION)
SCENARIOS.update(EXTENSION)
from w6_meter import METER
from w6_settlement import SETTLEMENT
from w6_endings import ENDINGS
from w6_payables import PAYABLES
from w6_rates import RATE_CASES
from w6_callers import CALLERS
from w6_requests import REQUESTS
from w6_visibility import VISIBILITY
from w6_before_order import BEFORE_ORDER
for added in (METER,SETTLEMENT,ENDINGS,PAYABLES,RATE_CASES,CALLERS,REQUESTS,VISIBILITY,BEFORE_ORDER):
    CASES[CASES.index('w6_cleanup_pricing'):CASES.index('w6_cleanup_pricing')]=list(added)
    SCENARIOS.update(added)
from w6_repairs import REPAIRS
CASES.insert(0,'w6_r1')
CASES.extend(name for name in REPAIRS if name!='w6_r1')
SCENARIOS.update(REPAIRS)
from w6_continuation import CONTINUATION
# The schema-2 fixtures replace their own database's schema while stopped.
CASES.remove('w6_r7')
CASES.extend(name for name in CONTINUATION if not name.startswith('w6_c2_'))
CASES.append('w6_r7')
CASES.extend(name for name in CONTINUATION if name.startswith('w6_c2_'))
SCENARIOS.update(CONTINUATION)
from w6_blocking import BLOCKING,deficiency_fields
CASES[CASES.index('w6_r7'):CASES.index('w6_r7')]=list(BLOCKING)
SCENARIOS.update(BLOCKING)
from w6_final_repairs import FINAL_REPAIRS
CASES[CASES.index(next(iter(BLOCKING))):CASES.index(next(iter(BLOCKING)))]=list(FINAL_REPAIRS)
SCENARIOS.update(FINAL_REPAIRS)
from w6_retired_targets import RETAINED_TARGETS
CASES[CASES.index(next(iter(BLOCKING))):CASES.index(next(iter(BLOCKING)))]=list(RETAINED_TARGETS)
SCENARIOS.update(RETAINED_TARGETS)
from w6_read_stamps import READ_STAMPS
CASES[CASES.index('w6_channels')+1:CASES.index('w6_channels')+1]=list(READ_STAMPS)
SCENARIOS.update(READ_STAMPS)
from w6_forced_waits import CHANNELS_FORCED,EPISODE_FORCED
CASES[CASES.index('w6_read_stamps')+1:CASES.index('w6_read_stamps')+1]=list(CHANNELS_FORCED)
CASES[CASES.index('w6_episode_order')+1:CASES.index('w6_episode_order')+1]=list(EPISODE_FORCED)
SCENARIOS.update(CHANNELS_FORCED);SCENARIOS.update(EPISODE_FORCED)
CASES.insert(CASES.index('w6_channels')+1,'w6_channels_reconfigured')
SCENARIOS['w6_channels_reconfigured']=cnf281_reconfigured

from w6_subjects import SUBJECTS
from w6_startup import STARTUP
CASES[CASES.index('w6_r7'):CASES.index('w6_r7')]=list(STARTUP)
SCENARIOS.update(STARTUP)
CASES[CASES.index('w6_r7'):CASES.index('w6_r7')]=list(SUBJECTS)
SCENARIOS.update(SUBJECTS)

ORDERS={'listed':1,'reversed':-1}

def run_cases(h,order):
    """Every case in a cluster of its own, started in `order`. No case can leave another anything."""
    from runner import children
    # The parent starts nothing itself: give its ports and worker slot to the cases.
    for port in list(h.port_reservations):h.release_port(port)
    h.release_slot();h.release_slot=lambda:None
    # default_hooks waits until it holds every worker slot. Last, it keeps no worker idle meanwhile.
    jobs=[];selected=sorted(CASES[::ORDERS[order]],key=lambda name:name=='w6_default_hooks')
    for name in selected:
        path=h.evidence.with_name(f'{h.evidence.stem}-{name}.json') if h.evidence else h.root/f'{name}.json'
        path.unlink(missing_ok=True)
        jobs.append((['python3','tests/postgres/harness.py','--phase','w6','--case',name,'--seed',str(h.seed),'--evidence',str(path)],path,h.env))
    results=dict(zip(selected,children(jobs),strict=True));failed=[]
    for name in CASES:
        result=results[name]
        path=Path(result['path']);data=path.read_bytes() if path.exists() else b'{}';manifest=json.loads(data)
        complete=result['exit_status']==0 and inventory_complete(manifest,[name])
        h.event('w6_case_result',case=name,complete=complete,sha256=hashlib.sha256(data).hexdigest(),**result)
        h.results.append(dict(test=name,result='pass' if complete else 'fail',**({} if complete else dict(
            exit_status=result['exit_status'],reasons=[r for r in manifest.get('scenarios',[]) if r['result']!='pass']))))
        if not complete:failed.append(name)
    assert not failed,f'W6 cases failed, or left their inventory or cleanup incomplete: {failed}'
    h.event('w6_inventory_complete',required=CASES,observed=[r['test'] for r in h.results if r['test'] in CASES])

def w6(h,case=None,defect=None,order='listed'):
    global eventually,http
    from harness import eventually
    from workflow import Workflow,http
    h.config['w6']=dict(required_scenarios=CASES,selected_case=case,defect=defect,order=order,
        negative_seconds=60,clock='real UTC; explicit per-operation fixture age controls recorded',
        recovery_incidents='not run (W7)')
    if not case:return run_cases(h,order)
    w=Workflow(h,defect=defect,operator=True)
    try:
        w.case=case
        SCENARIOS[case](w)
        h.results.append(dict(test=case,result='pass'))
        h.event('w6_inventory_complete',required=[case],observed=[case])
    finally:w.close()
