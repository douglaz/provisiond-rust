"""LDG-47, WIR-34, STO-7/55: HTTP regressions at the real adapter/owner boundaries."""
import concurrent.futures
from datetime import datetime, timezone
import hashlib
from http.client import HTTPException
import json
import socket
import subprocess
import time

from core import environment
from harness import eventually
from workflow import http


def actual_credit(w, over=False):
    # CNF-116/117: intent stays 120, while the trusted final value differs. A Lightning node settles
    # no invoice for less than its amount, so the underpayment arrives on the chain.
    t=w.enrol();key='observed-over' if over else 'observed-under'
    d=w.request('POST','/v1/deposits',{'amount_sats':120},t,key)
    amount=121 if over else 41
    chain_amount=3 if over else 66
    payment_hash=w.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{d['id']}'")
    ln=dict(rail='lightning',destination=d['lightning']['invoice'],payment_hash=payment_hash,
            amount_sats=amount,settled=True,preimage_known=True,
            settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
    if not over:
        assert w.settlement(ln)[1]=={'refused':'simulator invoice is not payable'}
        ln=dict(rail='onchain',destination=d['onchain']['address'],txid=hashlib.sha256(b'first').hexdigest(),
                vout=1,confirmations=2,amount_sats=amount,settled_at=ln['settled_at'])
    before=len(w.events('api','rail_credit_retry_pending'))
    w.settlement(ln)
    eventually(lambda:w.h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{d['id']}'")=='1'
               or len(w.events('api','rail_credit_retry_pending'))>before)
    detail=w.request('GET','/v1/deposits/'+d['id'],tenant=t)
    w.h.event('actual_received_value_observed',rail=ln['rail'],requested_sats=120,settled_sats=amount,
              credited_sats=detail['credited_sats'],deposit=d['id'])
    assert detail['credited_sats']==amount,'LDG-47 must credit the received '+('overpayment' if over else 'underpayment')
    w.processed(ln,True)
    assert detail['requested_sats']==120
    assert w.request('GET','/v1/enrol/'+t['handle'])=={'status':'active' if over else 'pending'}
    if not over:
        assert w.h.sql(f"SELECT count(*) FROM provisiond.tenant_provider_accounts WHERE tenant_id='{t['tenant_id']}'")=='0'
    chain=dict(rail='onchain',destination=d['onchain']['address'],txid=hashlib.sha256(key.encode()).hexdigest(),
               vout=0,confirmations=2,amount_sats=chain_amount,settled_at=ln['settled_at'])
    w.settlement(chain);w.processed(chain,True)
    assert w.request('GET','/v1/enrol/'+t['handle'])=={'status':'active'}
    providers=w.request('GET','/v1/providers',tenant=t)['providers']
    assert len(providers)==1
    assert w.h.sql(f"SELECT s.status FROM provisiond.tenant_provider_accounts a JOIN provisiond.provider_account_status s USING(provider_account) WHERE a.tenant_id='{t['tenant_id']}'")=='healthy'
    # Concurrent adapter deliveries, not a customer balance-setting endpoint.
    replays=[dict(v,event_id=key+'-'+str(i)) for i,v in enumerate([ln,chain,ln,chain])]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(w.settlement,replays))
    for v in replays:w.processed(v,True)
    total=amount+chain_amount
    assert w.request('GET','/v1/deposits/'+d['id'],tenant=t)['credited_sats']==total
    assert w.request('POST','/v1/deposits',{'amount_sats':120},t,key)==d
    # STO-30/46: the two payment rows reference exactly their matching credits.
    state=w.h.sql(f"SELECT count(*)||':'||sum(p.amount_sats)||':'||bool_and(p.amount_sats=l.amount_sats AND l.deposit_id=p.deposit_id AND l.tenant_id=p.credited_tenant_id) FROM provisiond.payments p JOIN provisiond.ledger_entries l ON l.id=p.ledger_entry_id WHERE p.deposit_id='{d['id']}'")
    assert state==f'2:{total}:true'
    assert w.h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE deposit_id='{d['id']}'")=='2'
    w.h.event('actual_payment_atomic_replay_observed',case=key,deposit=d['id'],requested_sats=120,
              first_sats=amount,first_rail=ln['rail'],second_sats=chain_amount,payments=2,credits=2,
              credited_sats=total,healthy_assignments=1,concurrent_replays=4)
    http(w.h.ports[6],'POST','/control',{'clear':True})
    w.h.results.append(dict(test='W4-'+key+'-credit',result='pass'))


def underpayment(w):actual_credit(w)
def overpayment(w):actual_credit(w,True)


def operator_hiding(w):
    from w4_regressions import funded
    active=funded(w,'operator-hiding');pending=w.enrol()
    routes=[('GET','/v1/provider-accounts'),('GET','/v1/tenants/id'),
        ('GET','/v1/episodes'),('GET','/v1/episodes/id'),
        ('POST','/v1/episodes/id/actions/retry'),('POST','/v1/episodes/id/actions/keep'),
        ('GET','/v1/address-resolution'),('GET','/v1/machines/id/attachments'),
        ('POST','/v1/machines/id/attachments/attachment/actions/release'),
        ('POST','/v1/abuse-cases'),('POST','/v1/abuse-cases/id/actions/close'),
        ('POST','/v1/abuse-cases/id/actions/record-transmission'),
        ('POST','/v1/abuse-cases/id/actions/revise-deadline'),
        ('POST','/v1/machines/id/actions/record-network-restriction'),
        ('POST','/v1/operations/id/actions/resolve'),('POST','/v1/deposits/id/actions/attribute'),
        ('POST','/v1/tenants/id/actions/suspend'),('POST','/v1/tenants/id/actions/resume'),
        ('POST','/v1/tenants/id/actions/assign-provider-account'),
        ('POST','/v1/provider-accounts/sim-a/actions/record-status'),
        ('POST','/v1/provider-accounts/sim-a/actions/record-billing'),
        ('GET','/v1/provider-accounts/sim-a/billing')]
    counts="SELECT (SELECT count(*) FROM provisiond.operations)||':'||(SELECT count(*) FROM provisiond.idempotency_records)||':'||(SELECT count(*) FROM provisiond.ledger_entries)"
    before=w.h.sql(counts);begins=len(w.events('api','http_business_begin'));effects=len(w.external()['events'])
    for t in [active,pending]:
        for method,path in routes:
            for query in ['', '?state=stalled&address=127.0.0.1']:
                code,value,_=http(w.h.ports[4],method,path+query,token=t['spending_token'],raw=b'{invalid')
                w.h.event('operator_route_hidden_observed',method=method,path=path,query_qualified=bool(query),principal_status=t['status'],status=code)
                assert code==404 and value['error']['kind']=='not_found','WIR-34 operator routes must return exact 404 to active and pending customers'
    assert w.h.sql(counts)==before and len(w.events('api','http_business_begin'))==begins
    assert len(w.external()['events'])==effects
    # CNF-74: the shared catalogue serves only its customer projection here.
    catalogue=w.request('GET','/v1/providers',tenant=active)
    assert [(p['account'],'status' in p) for p in catalogue['providers']]==[(active['account'],False)], (
        'CNF-74: the customer catalogue must hide unassigned accounts and operator status')
    for path in ['/v1/providers/'+active['account']+'/offers','/v1/balance','/v1/machines','/v1/operations']:
        w.request('GET',path,tenant=active)
    # Shared customer verbs remain unsupported, rather than hidden as operator verbs.
    w.request('GET','/v1/abuse-cases',tenant=active,status=501)
    w.request('POST','/v1/machines/id/actions/power',{},active,'unsupported-power',status=501)
    w.request('GET','/v1/abuse-cases',tenant=pending,status=403)
    for method,path in routes:
        code,_,headers=http(w.h.ports[4],'OPTIONS',path)
        assert code==404 and not any(k.startswith('Access-Control-') for k in headers)
    w.h.results.append(dict(test='W4-complete-operator-hiding',result='pass',customer_requests=len(routes)*4))


def api_events(p):
    return [json.loads(line) for line in p.log.read_text().splitlines() if line.startswith('{')]


def startup(w):
    # Default binary, no retry for negative startup. Schema-only needs no service values.
    customer=w.enrol()
    w.stop_api()
    target=w.h.root/'default-startup-target'
    assert not target.exists(),'startup target must belong to this invocation'
    w.h.owned_extra_paths=getattr(w.h,'owned_extra_paths',[])+[target]
    w.h.run(['cargo','build','--bin','api','--locked','--target-dir',str(target)],timeout=120)
    executable=target/'debug/api'
    identity=w.build_identity(executable,[])
    w.h.config['workflow']['builds']['default_startup_api']=identity
    base=dict(w.h.env,**environment(w.h),PROVISIOND_LOCAL_PARAMETERS=str(w.parameters),
              PROVISIOND_API_LISTEN=f'127.0.0.1:{w.h.ports[4]}',
              PROVISIOND_RAIL_SIMULATOR=f'127.0.0.1:{w.h.ports[6]}')
    def run(name,env,args=()):
        w.h.release_port(w.h.ports[4])
        if w.operator_env:w.h.release_port(w.h.ports[7])
        log=w.h.root/(name+'.stdout');err=w.h.root/(name+'.stderr')
        with log.open('w') as out,err.open('w') as errors:
            p=subprocess.Popen([str(executable),*args],env=env,stdout=out,stderr=errors,text=True)
        p.name='api';p.log=log;p.error=err;w.children.append(p);w.h.extra.append(p)
        w.h.event('workflow_binary_started',component='api',case=name,**identity)
        eventually(lambda:p.poll() is not None or any(e['event']=='api_listening' for e in api_events(p)))
        if p.poll() is not None:
            if p.returncode!=0:
                # Every start here that exits so is one the case refuses on purpose and then asserts.
                from workflow import exit_evidence
                w.h.event('api_refused_start_observed',case=name,**exit_evidence(p))
            w.reserve_api_ports()
        return p
    for var in ['PROVISIOND_RAIL_SIMULATOR','PROVISIOND_API_LISTEN']:
        for label,value in [('missing',None),('malformed','not-an-address'),('nonloopback','192.0.2.1:1234'),('zero-port','127.0.0.1:0')]:
            env=dict(base)
            if value is None:env.pop(var,None)
            else:env[var]=value
            p=run('startup-'+var+'-'+label,env)
            ready=any(e['event']=='api_listening' for e in api_events(p))
            w.h.event('required_configuration_startup_observed',parameter=var,case=label,exit_status=p.poll(),api_listening=ready)
            assert not ready and p.poll() not in (None,0),'required local configuration must refuse startup before api_listening'
            p.wait(timeout=5)
            assert p.returncode==1 and var in p.error.read_text()
            assert not any(e['event'] in ['external_entry','http_business_begin','rail_credit_acknowledged'] for e in api_events(p))
            with socket.socket() as s:assert s.connect_ex(('127.0.0.1',w.h.ports[4]))!=0
    # SEC-3, pvr-r7ov: a token setting that is not valid UTF-8 is named and its value appears in
    # no diagnostic, also when token_env names a setting the API reads first. The word is
    # invented; it is no credential.
    authority=w.h.root/'startup-operator-authority.json'
    word=b'inventedstartupword'
    for label,setting,value in [('before','TEST_STARTUP_OPERATOR',b'\xff\xfe'+word),
            ('after','TEST_STARTUP_OPERATOR',word+b'\xff\xfe'),('both','TEST_STARTUP_OPERATOR',b'\xff'+word+b'\xfe'),
            ('shared-name','PROVISIOND_RAIL_SIMULATOR',b'\xff'+word+b'\xfe')]:
        authority.write_text(json.dumps([dict(principal='operator-a',token_env=setting,admin=True)]))
        env=dict(base,PROVISIOND_OPERATOR_LISTEN=f'127.0.0.1:{w.h.ports[7]}',
                 PROVISIOND_OPERATOR_AUTHORITY=str(authority),**{setting:value})
        p=run('startup-operator-token-'+label,env);p.wait(timeout=5)
        streams=p.log.read_bytes()+p.error.read_bytes()
        exposed=word in streams
        w.h.event('operator_token_setting_startup_observed',case=label,setting=setting,exit_status=p.returncode,value_exposed=exposed)
        assert p.returncode==1 and not exposed,'SEC-3 operator token setting value must not appear in a startup diagnostic'
        assert any(line.startswith(b'provisiond api: ') and line.endswith(setting.encode()+b' is not valid UTF-8 text')
                   for line in p.error.read_bytes().splitlines())
    # SEC-3, API-4, pvr-vu57: a token credential file whose bytes are not valid text, or whose name
    # is also set in the environment, is refused by name, and none of its bytes, nor the valid
    # credential read first in the same start, appears in the captured output. Invented words.
    credentials=w.h.root/'startup-operator-credentials'
    credentials.mkdir()
    valid=b'inventedvalidcredential-0123456789'
    (credentials/'operator-tokens_TEST_STARTUP_VALID').write_bytes(valid+b'\n')
    authority.write_text(json.dumps([dict(principal='operator-a',token_env='TEST_STARTUP_VALID',admin=True),
                                     dict(principal='operator-b',token_env='TEST_STARTUP_OPERATOR',admin=False)]))
    credential='operator-tokens_TEST_STARTUP_OPERATOR'
    for label,value,extra,expected in [
            ('credential-not-text',b'\xff\xfe'+word+b'-0123456789\xfe',{},
             f'credential {credential} (TEST_STARTUP_OPERATOR) is not valid UTF-8 text'),
            ('credential-and-environment',word+b'-file-0123456789',{'TEST_STARTUP_OPERATOR':word+b'-environment-0123'},
             f'TEST_STARTUP_OPERATOR is set in the environment and as credential {credential}; remove it from the environment file')]:
        (credentials/credential).write_bytes(value)
        env=dict(base,PROVISIOND_OPERATOR_LISTEN=f'127.0.0.1:{w.h.ports[7]}',
                 PROVISIOND_OPERATOR_AUTHORITY=str(authority),CREDENTIALS_DIRECTORY=str(credentials),**extra)
        p=run('startup-operator-'+label,env);p.wait(timeout=5)
        streams=p.log.read_bytes()+p.error.read_bytes()
        exposed=[piece for piece in [word,valid,b'\xff',b'\xfe',b'\xef\xbf\xbd',b'\\xff',b'\\u00ff',b'\\ufffd'] if piece in streams]
        w.h.event('operator_token_credential_startup_observed',case=label,exit_status=p.returncode,
                  captured_bytes=len(streams),value_exposed=bool(exposed))
        assert p.returncode==1 and not exposed,'SEC-3 operator token credential must not appear in a startup diagnostic'
        assert any(line.startswith(b'provisiond api: ') and line.endswith(expected.encode())
                   for line in p.error.read_bytes().splitlines()),label
    # CNF-81, API-4: an issued customer credential cannot become an operator's, from either source.
    listen=dict(base,PROVISIOND_OPERATOR_LISTEN=f'127.0.0.1:{w.h.ports[7]}',PROVISIOND_OPERATOR_AUTHORITY=str(authority))
    authority.write_text(json.dumps([dict(principal='operator-a',token_env='TEST_STARTUP_OPERATOR',admin=True)]))
    for source,held in [('environment','spending_token'),('file','recovery_credential')]:
        (credentials/credential).write_text(customer[held]);(credentials/'operator-tokens_TEST_STARTUP_VALID').unlink(missing_ok=True)
        extra={'TEST_STARTUP_OPERATOR':customer[held]} if source=='environment' else dict(CREDENTIALS_DIRECTORY=str(credentials))
        p=run('startup-operator-customer-'+source,dict(listen,**extra));p.wait(timeout=5)
        assert p.returncode==1 and 'operator authority must not contain a customer credential' in p.error.read_text()
        assert customer[held].encode() not in p.log.read_bytes()+p.error.read_bytes()
    # A token below the floor, and one token for two identities, from each source and across the two.
    short,name=word[:20],lambda n:f'TEST_STARTUP_{n}'
    for label,env_tokens,file_tokens,refusal in [
            ('short-environment',dict(A=short),{},f'operator token {name("A")} is shorter than 24 bytes'),
            ('short-file',{},dict(A=short),f'operator token {name("A")} is shorter than 24 bytes'),
            ('twice-environment',dict(A=valid,B=valid),{},f'operator tokens {name("A")} and {name("B")} are the same token'),
            ('twice-file',{},dict(A=valid,B=valid),f'operator tokens {name("A")} and {name("B")} are the same token'),
            ('twice-across',dict(A=valid),dict(B=valid),f'operator tokens {name("A")} and {name("B")} are the same token')]:
        for old in credentials.iterdir():old.unlink()
        for key,value in file_tokens.items():(credentials/('operator-tokens_'+name(key))).write_bytes(value)
        authority.write_text(json.dumps([dict(principal='operator-'+key.lower(),token_env=name(key),admin=True) for key in sorted({**env_tokens,**file_tokens})]))
        p=run('startup-operator-'+label,dict(listen,CREDENTIALS_DIRECTORY=str(credentials),**{name(key):value for key,value in env_tokens.items()}))
        assert p.poll()==1 and refusal in p.error.read_text(),(label,p.error.read_text())
        assert not [v for v in (short,valid) if v in p.log.read_bytes()+p.error.read_bytes()],label
    # One start with a token from each source: each authenticates, and a customer's does not.
    authority.write_text(json.dumps([dict(principal='operator-a',token_env='TEST_STARTUP_OPERATOR',admin=True),
                                     dict(principal='operator-b',token_env='TEST_STARTUP_VALID',admin=False)]))
    for old in credentials.iterdir():old.unlink()
    (credentials/credential).write_bytes(valid)
    p=run('startup-operator-two-sources',dict(listen,CREDENTIALS_DIRECTORY=str(credentials),TEST_STARTUP_VALID=word+b'-0123456789'))
    codes=[http(w.h.ports[7],'GET','/v1/operations',token=token)[0] for token in (valid.decode(),word.decode()+'-0123456789',customer['spending_token'])]
    w.h.event('operator_token_sources_observed',exit_status=p.poll(),statuses=codes)
    assert codes==[200,200,404],codes
    p.terminate();p.wait(timeout=5);w.reserve_api_ports()
    # OVR-10c, CNF-173: a provider account's credential delivered to the API, either way, stops its start.
    named='TEST_PROVIDER_CREDENTIAL'
    w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{\"credential_name\":\"{named}\"}}' WHERE account='sim-a'")
    (credentials/named).write_bytes(word)
    dangling=w.h.root/'dangling-credential';dangling.mkdir();(dangling/named).symlink_to(dangling/'gone')
    for label,extra in [('environment',{named:word}),('file',dict(CREDENTIALS_DIRECTORY=str(credentials))),('dangling-link',dict(CREDENTIALS_DIRECTORY=str(dangling)))]:
        p=run('startup-provider-credential-'+label,dict(base,**extra))
        assert p.poll()==1 and f'the credential {named} of provider account sim-a was delivered to the API' in p.error.read_text()
        assert word not in p.log.read_bytes()+p.error.read_bytes()
    env=dict(base)
    for var in ['PROVISIOND_LOCAL_PARAMETERS','PROVISIOND_API_LISTEN','PROVISIOND_RAIL_SIMULATOR']:env.pop(var,None)
    p=run('schema-only-without-service',env,['--check-schema']);assert p.wait(timeout=5)==0
    assert w.build_identity(w.h.target/'debug/api',w.builds['api']['features'])==w.builds['api']
    # CNF-173: the serving module reads its own environment. The planted start shows that it can find the word.
    (w.control/'enumerate-environment').write_bytes(word)
    for planted in [{'TEST_UNRELATED':b'x'+word+b'x'},{}]:
        w.api=w.start('api',dict(w.api_env(),**planted))
        eventually(lambda:any(e['event']=='api_listening' for e in api_events(w.api)))
        w.request('OPTIONS','/v1/machines')
        seen=w.events('api','test_environment')[-1]
        names = sorted(name for name in seen['names'] if name.startswith('PROVISIOND_') or name == 'TEST_UNRELATED')
        w.h.event('api_environment_enumerated',planted=bool(planted),names=names,word=seen['word'])
        assert 'PROVISIOND_API_LISTEN' in seen['names'] and named not in seen['names'],seen
        assert seen['word']==bool(planted)==('TEST_UNRELATED' in seen['names']),'the customer-facing module holds no provider credential'
        if planted:w.stop_api()
    (w.control/'enumerate-environment').unlink()
    w.h.results.append(dict(test='W4-required-startup-configuration',result='pass',default_binary=True,negative_cases=8,operator_token_cases=4,operator_credential_cases=10,provider_credential_cases=3))


def clean_failure(w,p,assertion):
    # No extra customer connection is made to wake the accept loop.
    eventually(lambda:p.poll() is not None or any(e['event']=='api_stopping' for e in api_events(p)),seconds=4)
    if p.poll() is None:eventually(lambda:p.poll() is not None,seconds=4)
    from workflow import exit_evidence
    w.h.event('api_lifecycle_exit_observed',**exit_evidence(p),
              tasks_finished=any(e['event']=='api_tasks_finished' for e in api_events(p)),
              panic='panicked' in p.error.read_text())
    w.reserve_api_ports()
    assert p.returncode==1 and 'panicked' not in p.error.read_text(),assertion
    assert any(e['event']=='api_tasks_finished' for e in api_events(p))
    with socket.socket() as s:assert s.connect_ex(('127.0.0.1',w.h.ports[4]))!=0


def idle_failure(w):
    # A malformed trusted adapter response ends the actual watcher, with no HTTP caller.
    p=w.api
    http(w.h.ports[6],'POST','/control',{'mode':'invalid_settlements'})
    try:
        # Original serve never observes completion until accept. Keep this a named
        # assertion, not an eventual-condition timeout masquerading as the regression.
        time.sleep(.6)
        stopped=p.poll() is not None or any(e['event']=='api_stopping' for e in api_events(p))
        w.h.event('idle_background_failure_observed',customer_connections=0,observed_stop=stopped,exit_status=p.poll())
        assert stopped,'background completion must stop readiness without customer traffic'
        clean_failure(w,p,'background failure must exit nonzero without panic or SIGABRT')
        assert 'funding watcher failed' in p.error.read_text() and 'rail observation array' in p.error.read_text()
    finally:http(w.h.ports[6],'POST','/control',{'mode':'normal'})
    w.launch_api()
    w.h.results.append(dict(test='W4-idle-background-task-failure',result='pass'))


def checkout_failure(w):
    from w4_regressions import funded
    from w4_probe import completed_probe
    from test_w4_probe import probe_completion_regressions
    w.h.event('housekeeping_probe_checker_regressions',tests=probe_completion_regressions(),result='pass')
    t=funded(w,'housekeeping-deadline');p=w.api
    # STO-55, STO-7, OVR-18/19; D-70: a pre-transaction checkout failure
    # skips one tick. It does not change sent-COMMIT or fatal-task ownership.
    probe='SELECT to_json(EXISTS(SELECT 1 FROM provisiond.enrolments'
    response=http(w.h.ports[4],'GET','/v1/balance',None,t['spending_token'])
    assert response[0]==200,'balance read before the fault'
    tick=w.h.proxy.arm(probe,'reply')
    try:tick.wait()
    finally:tick.release()
    # D-93 (pvr-x13z): housekeeping's read checkout is reserved, so a held customer read no
    # longer reaches it (w4_pools_api_read shows that). The fault reaches its own checkout:
    # the proxy refuses every new transport, then closes every pooled transport of the API, so
    # housekeeping's next tick must make a new connection and is refused.
    before=len(api_events(p));marker=len(w.h.events)
    pooled=[c for c in w.h.proxy.connections if not c['closed']]
    def refused_checkout(e):
        contexts=e.get('error_contexts',[])
        return (e.get('event')=='housekeeping_tick_skipped' and e.get('stage')=='freeze_read'
                and (contexts[:2]==['pool checkout/create/check','connect authentication']
                     or any('whole pool checkout deadline' in c or
                            'pool checkout/create/check: Timeout occurred while waiting for a slot' in c
                            for c in contexts)))
    w.h.proxy.refuse_after=len(w.h.proxy.connections)
    try:
        for c in pooled:w.h.proxy.close_connection(c,'housekeeping_checkout_fault')
        start=time.monotonic()
        try:
            skip=eventually(lambda:next((e for e in api_events(p)[before:] if refused_checkout(e)),None),seconds=2.5)
        except AssertionError as error:
            raise AssertionError('a refused new connection must cause an actual housekeeping freeze_read checkout failure and skipped tick') from error
        elapsed=time.monotonic()-start
        refused=[e for e in w.h.events[marker:] if e.get('event')=='fault_activated' and e.get('fault')=='connection_refused']
        assert pooled and refused,'the case must have closed the pooled transports and the proxy refused a new one'
        assert p.poll() is None and w.api is p,'checkout failure must preserve the same API process'
        w.h.event('housekeeping_checkout_failure_observed',closed_transports=[c['pid'] for c in pooled],
                  refused_connections=len(refused),seconds_to_skip=elapsed,checkout_ms=250,
                  api_pid=p.pid,process_alive=True,skip=skip)
    finally:w.h.proxy.refuse_after=None
    # STO-55: observe two actual later housekeeping reads on the restored
    # checkout, including their completed protocol replies, without restarting.
    resumed=[];cursor=len(w.h.events)
    for _ in range(2):
        # Own a new send before releasing it; a reply gate can catch preparation
        # or a trailing Z from the previous execution. Never reuse its cursor.
        marker=max(cursor,len(w.h.events))
        tick=w.h.proxy.arm(probe,'send')
        try:
            connection=tick.wait()
            session=connection['pid'];query=connection['query']
        finally:tick.release()
        completion=eventually(lambda:completed_probe(w.h.events,marker,session,query),seconds=2)
        cursor=completion['next_cursor']
        resumed.append(completion)
    healthy=http(w.h.ports[4],'GET','/v1/balance',None,t['spending_token'])
    assert healthy[0]==200 and healthy[1]==response[1]
    assert p.poll() is None and w.api is p,'housekeeping and customer reads must resume in the same API process'
    assert not any(e.get('event') in ('api_stopping','api_tasks_finished','api_background_task_failed','api_request_task_failed')
                   for e in api_events(p)[before:]),'skipped tick must not enter the fatal lifecycle'
    errors=p.error.read_text()
    assert not any(word in errors for word in ('panicked','housekeeping failed','fatal'))
    assert not any(e.get('event')=='alarm' and e.get('threshold_ms')==0
                   for e in (json.loads(line) for line in errors.splitlines() if line.startswith('{')))
    w.h.event('housekeeping_checkout_recovery_observed',api_pid=p.pid,process_alive=True,
              held_response_status=response[0],healthy_response_status=healthy[0],
              resumed_probe_sessions=[e['session'] for e in resumed],resumed_probe_executions=resumed,
              api_restarted=False,fatal_lifecycle=False)
    w.h.results.append(dict(test='W4-housekeeping-checkout-lifecycle',result='pass'))


def enrolment_retry(w):
    # STO-55/DOM-17, API-33/40, WIR-12: only a pre-BEGIN refusal leaves
    # this still-valid code usable. Successful enrolment has no replay receipt.
    w.stop_engine();w.restart_api();p=w.api
    h=w.h
    counts="SELECT (SELECT count(*) FROM provisiond.tenant_identities)||':'||(SELECT count(*) FROM provisiond.tenants)||':'||(SELECT count(*) FROM provisiond.enrolments)||':'||(SELECT count(*) FROM provisiond.idempotency_records)"
    before=[int(n) for n in h.sql(counts).split(':')]
    provider_before=w.external()['events']
    token=w.request('POST','/v1/enrol/token',{})
    htoken=token['admission_token'];w.private.append(htoken)
    expiry=datetime.fromisoformat(token['expires_at'].replace('Z','+00:00')).timestamp()
    # Deliberate whitespace and an ignored header survive the resend unchanged.
    payload=(' { "admission_token" : '+json.dumps(htoken)+' }\n').encode()
    key='ignored-enrolment-retry-header'
    invalid=w.request('POST','/v1/enrol',{'admission_token':'invalid','unexpected':1},status=400)
    assert invalid['error']['kind']=='invalid_request' and invalid['error']['details']=={}
    def begins():
        return sum(e['event']=='bytes_transmitted' and e.get('query','').startswith('BEGIN') for e in h.events)
    begin_before=begins();marker=len(h.events)
    # The restarted API has a warm read pool and a cold write pool. Withhold
    # its real admission-check reply, outside any transaction, past checkout.
    gate=h.proxy.arm('/* store admission target */','reply')
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pending=pool.submit(http,h.ports[4],'POST','/v1/enrol',None,None,key,payload)
        try:
            connection=gate.wait();session=connection['pid']
            code,value,headers=pending.result(timeout=5)
            h.event('enrolment_busy_reply_observed',status=code,error=value.get('error'),
                    session=session,api_pid=p.pid,body_sha256=hashlib.sha256(payload).hexdigest(),
                    begin_before=begin_before,begin_after=begins(),gate_activated=True)
            assert code==503,'STO-55 regression requires an actual pre-BEGIN enrolment busy 503'
            assert value['error']['kind']=='overloaded' and value['error']['retryable'] is True
            assert value['error']['details']=={'retry_after_ms':250}
            assert set(value)=={'error','correlation_id'} and set(value['error'])=={'kind','message','retryable','details'}
            assert headers['X-Correlation-Id']==value['correlation_id']
            assert headers['Retry-After']=='1'
            assert not gate.released.is_set() and begins()==begin_before,'busy enrolment must transmit no BEGIN'
            assert any(e['event']=='bytes_transmitted' and e.get('session')==session
                       and '/* store admission target */' in e.get('query','') for e in h.events[marker:])
            assert not any(e.get('event')=='session_admitted' and e.get('session')==session for e in api_events(p))
            assert [int(n) for n in h.sql(counts).split(':')]==before,'busy enrolment must create no account or receipt'
            assert w.external()['events']==provider_before,'busy enrolment must initiate no provider mutation'
            assert p.poll() is None and w.api is p
            refused_at=time.monotonic()
        finally:gate.release()
    delay=max(value['error']['details']['retry_after_ms'],int(headers['Retry-After'])*1000)/1000
    assert datetime.now(timezone.utc).timestamp()+delay<expiry,'regression requires a still-valid admission token'
    time.sleep(delay)
    elapsed=time.monotonic()-refused_at
    code,tenant,_=http(h.ports[4],'POST','/v1/enrol',key=key,raw=payload)
    h.event('enrolment_same_body_resend_observed',status=code,error=tenant.get('error'),
            wait_seconds=elapsed,minimum_wait_seconds=delay,token_unexpired=datetime.now(timezone.utc).timestamp()<expiry,
            body_sha256=hashlib.sha256(payload).hexdigest(),api_pid=p.pid)
    assert code==200,'STO-55/DOM-17: paced identical-body enrolment resend after pre-BEGIN busy must return 200'
    w.private.extend([tenant['spending_token'],tenant['recovery_credential']])
    assert elapsed>=delay and datetime.now(timezone.utc).timestamp()<expiry
    assert tenant['status']=='pending' and tenant['handle'] and tenant['tenant_id']
    assert tenant['spending_token'].startswith('pvd_s_') and tenant['recovery_credential'].startswith('pvd_r_')
    after=[before[0]+1,before[1]+1,before[2]+1,before[3]]
    assert [int(n) for n in h.sql(counts).split(':')]==after,'resend must create exactly one account without an idempotency receipt'
    assert h.sql(f"SELECT count(*) FROM provisiond.enrolments WHERE tenant_id='{tenant['tenant_id']}' AND handle='{tenant['handle']}'")=='1'
    for raw in [payload,json.dumps({'admission_token':htoken,'unexpected':1}).encode()]:
        code,reused,_=http(h.ports[4],'POST','/v1/enrol',key=key,raw=raw)
        assert code==400 and reused['error']==invalid['error'],'API-33/40, WIR-12: spent token must remain a generic 400 before field validation'
    assert [int(n) for n in h.sql(counts).split(':')]==after,'spent-code reuse must create no second account'
    assert w.external()['events']==provider_before and p.poll() is None and w.api is p
    h.event('enrolment_busy_recovery_observed',api_pid=p.pid,api_restarted=False,
            accounts_created=1,receipt_created=False,successful_code_reuse_status=400,
            invalid_token_precedes_unknown_field=True,counts_before=before,counts_after=after)
    h.results.append(dict(test='W4-enrolment-pre-BEGIN-busy-retry',result='pass'))


def sent_commit_failure(w):
    t=w.enrol();p=w.api;events_before=len(api_events(p))
    gate=w.h.proxy.arm('COMMIT /* store COMMIT */','commit_reply')
    # A partial HTTP reader is another owned request task that cannot finish by itself.
    partial=socket.create_connection(('127.0.0.1',w.h.ports[4]));partial.sendall(b'GET /v1/')
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pending=pool.submit(http,w.h.ports[4],'POST','/v1/deposits',{'amount_sats':120},t['spending_token'],'lifecycle-held-commit')
        gate.wait();session=gate.connection['pid']
        http(w.h.ports[6],'POST','/control',{'mode':'invalid_settlements'})
        try:
            time.sleep(.6)
            assert p.poll() is None,'sent-COMMIT owner must remain alive until drain/exit boundary'
            assert not any(e.get('event')=='commit_owner_completed' and e.get('session')==session for e in api_events(p)[events_before:])
            assert not any(e.get('event')=='transport_closed' and e.get('session')==session for e in w.h.events)
            w.h.event('api_sent_commit_retained_observed',session=session,process_alive=True,
                      request_pending=not pending.done(),partial_request=True,commit_reply_withheld=True)
            if not any(e['event']=='api_stopping' for e in api_events(p)):
                try:http(w.h.ports[4],'OPTIONS','/v1/machines')
                except (OSError, HTTPException):pass
            eventually(lambda:p.poll() is not None or any(e['event']=='api_tasks_finished' for e in api_events(p)),seconds=4)
            if p.poll() is None:
                assert any(e['event']=='api_tasks_finished' and e['requests_drained'] is False for e in api_events(p))
                assert not any(e.get('event')=='commit_owner_completed' and e.get('session')==session for e in api_events(p)[events_before:])
                assert not any(e.get('event')=='transport_closed' and e.get('session')==session for e in w.h.events)
                w.h.event('api_sent_commit_retained_after_cancel',session=session,process_alive=True,
                          handlers_finished=True,commit_reply_withheld=True,checkout_retained=True)
            clean_failure(w,p,'sent-COMMIT lifecycle failure must exit nonzero without panic or SIGABRT')
            assert 'unresolved store work at process stop bound' in p.error.read_text()
            assert not any(e.get('event')=='commit_owner_completed' and e.get('session')==session for e in api_events(p)[events_before:])
        finally:
            gate.release();partial.close()
            http(w.h.ports[6],'POST','/control',{'mode':'normal'})
        try:pending.result(timeout=5)
        except (OSError, HTTPException):pass
    # The commit was durable with a withheld reply. Recovery is same-key HTTP replay.
    assert w.h.sql(f"SELECT count(*) FROM provisiond.deposits WHERE tenant_id='{t['tenant_id']}'")=='1'
    w.launch_api()
    d=w.request('POST','/v1/deposits',{'amount_sats':120},t,'lifecycle-held-commit')
    assert d['requested_sats']==120
    assert w.h.sql(f"SELECT count(*) FROM provisiond.deposits WHERE tenant_id='{t['tenant_id']}'")=='1'
    w.h.results.append(dict(test='W4-sent-COMMIT-and-pending-request-lifecycle',result='pass'))


CASES=dict(w4_underpayment=underpayment,w4_overpayment=overpayment,w4_operator_hiding=operator_hiding,
           w4_api_startup=startup,w4_api_idle=idle_failure,w4_api_checkout=checkout_failure,
           w4_enrolment_retry=enrolment_retry,w4_api_commit=sent_commit_failure)
