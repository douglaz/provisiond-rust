"""WIR/API/MONEY/OPS acceptance via real HTTP, PG, and independent simulators."""
import concurrent.futures
import hashlib
from http.client import HTTPConnection
import json
import os
import re
from pathlib import Path
import socket
import subprocess
import sys
import time
from core import environment, binary
from scenarios import prepare
from harness import LOOPBACK, eventually

BALANCE_READ = "jsonb_build_object('balance_sats'"

# LDG-61: most cases state no source and set the rate through the harness's input (rate_fixture.sql).
RATES=dict(sources=[],staleness_seconds=3600,deviation_band_bps=500,cadence_seconds=300,
 currencies=dict.fromkeys(('USD','EUR'),dict(window_seconds=86400,quorum=3,minor_scale=2,haircut_bps=0)))
PARAMETERS=dict(activation_sats=100,deposit_seconds=3600,finality_seconds=600,tenant_seconds=10800,
 pending_limit=64,admission_delay_ms=50,admission_validity_seconds=60,admission_capacity=256,
 source_concurrency=2,rate_interval_ms=1000,read_limit=1000,write_limit=1000,created_limit=100,
 destroyed_limit=100,operator_resolution_limit=100,operator_retry_limit=100,operator_keep_limit=100,
 operator_account_status_limit=100,operator_billing_limit=100,
 spend_limit=1000000,ceiling_seconds=3600,retention_seconds=86400,receipt_seconds=86400,
 listing_age_seconds=3600,listing_refresh_seconds=1800,solvency_check_age_seconds=86400,account_sweep_seconds=1,rederivation_seconds=3600,rates=RATES,lightning_floor_sats=1,onchain_floor_sats=20,confirmation_depth=2)


def trace_events(path):
    """Only newline-terminated records are evidence; malformed full records fail.

    OPS-50 immediate process exit can interrupt the final diagnostic write.
    Keep its bytes in the raw file without manufacturing a completed event.
    """
    lines = path.read_bytes().split(b'\n')
    return [json.loads(line) for line in lines[:-1] if line.startswith(b'{')]


def commit_owner(h, process, pid):
    """The owner of the last COMMIT that session `pid` sent. Its line in the trace is written before the COMMIT
    is sent, but can reach the file after the COMMIT reached the proxy: wait for one line for each COMMIT."""
    sent = sum(e['event'] == 'send_requested' and e['session'] == pid and 'store COMMIT' in e['query'] for e in h.events)
    assert sent
    traced = lambda: [e['owner'] for e in trace_events(process.log)
                      if e.get('event') == 'commit_possible_dispatch' and e['session'] == pid]
    return eventually(lambda: (owners := traced())[sent-1:] and owners)[sent-1]


def exit_evidence(process):
    return dict(exit_status=process.returncode,
        stderr_excerpt=process.error.read_text()[-2000:],
        stdout_path=str(process.log),stderr_path=str(process.error),
        stdout_sha256=hashlib.sha256(process.log.read_bytes()).hexdigest(),
        stderr_sha256=hashlib.sha256(process.error.read_bytes()).hexdigest())


def deployment_exit(h,component,process,**data):
    """STO-7: retain the true failed invocation before any fixture cleanup."""
    h.event(component+'_fixture_deployment_exit',result='fail',**exit_evidence(process),**data)


def http(port,method,path,body=None,token=None,key=None,raw=None,headers=None):
    conn=HTTPConnection('127.0.0.1',port,timeout=8)
    hs={'Content-Type':'application/json'}
    if token:hs['Authorization']='Bearer '+token
    if key:hs['Idempotency-Key']=key
    hs.update(headers or {})
    data=raw if raw is not None else json.dumps(body).encode() if body is not None else b''
    conn.request(method,path,body=data,headers=hs)
    response=conn.getresponse()
    result=(response.status,json.loads(response.read()),dict(response.getheaders()))
    conn.close()
    wire_rules(method,path.split('?')[0],*result)
    return result


PINNED=json.loads((Path(__file__).parents[2]/'tools/pinned_surface.json').read_text())
LATER=[re.compile(re.sub(r'\{\w+\}','[^/]+',path)) for method,path,now,_ in PINNED['surface'] if not now]


OPERATION_VIEW=set("""id kind tenant status terminal revision retryable requested_by system_reason episode_id machine_id
    provider_account idempotency_key committed_sats result error poll_after_ms created_at updated_at correlation_id""".split())
SSH_KEY='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
# LDG-21/CNF-102: what a rail may add to a settlement and the ledger must never hold.
PAYER=dict(payer='counterparty-marker@192.0.2.7',preimage='preimage-marker',token='cashuAmarker')


def wire_rules(method,path,code,value,headers):
    """Every reply of the service that any case receives. API-48/CNF-151: a change answers 202 with an
    operation exactly on the pinned asynchronous routes. API-49/CNF-153: an unfinished operation has its
    pace in the body and the same in the header. WIR-9a/CNF-248: a conflict has a listed reason."""
    if 'X-Correlation-Id' not in headers:return  # A simulator's reply.
    if code<400 and method=='POST':
        assert code==(202 if any(p.fullmatch(path) for p in LATER) else 200),('API-48',path,code)
        assert code==200 or value['id'] and value['status'],('API-1',value)
    operations=value.get('operations',[value]) if isinstance(value,dict) else []
    for o in operations:
        # API-21/CNF-60: a view holds WIR-10's fields only, and nothing of the stored request.
        if 'terminal' in o:
            assert set(o)<=OPERATION_VIEW and SSH_KEY not in json.dumps(o),('API-21',o)
            assert o['system_reason'] is None or (
                o['requested_by']=='system' and o['system_reason'] in PINNED['enums']['system_reason']), ('WIR-10a',o)
    paces=[o.get('poll_after_ms') for o in operations if o.get('terminal') is False]
    assert all(type(p) is int and p>=1000 and p%1000==0 for p in paces),('API-49',value)
    if paces or 'operations' in value:
        assert value['poll_after_ms']==min(paces,default=1000)==1000*int(headers['Retry-After']),('API-49',value,headers)
    if code==409:assert value['error']['details']['reason'] in PINNED['conflict_reasons'],('WIR-9a',value)


def audited(w,correlation,**expected):
    """SEC-32 (D-83): exactly one customer audit record beside the one access line of a request."""
    access=[e for e in w.events('api','http_response') if e.get('correlation_id')==correlation]
    records=[e for e in w.events('api','customer_audit') if e.get('correlation_id')==correlation]
    w.h.event('customer_audit_observed',correlation_id=correlation,records=records,access_lines=len(access))
    assert len(access)==1 and len(records)==1,('one access line and one audit record per request',correlation,len(access),records)
    record=records[0]
    assert record['admin_override'] is None and record['status']==access[0]['status'],record
    for field,value in expected.items():assert record[field]==value,(field,record)
    return record


def unaudited(w,correlation):
    """SEC-32 (D-83): an unidentified caller's request keeps only the generic access line."""
    access=[e for e in w.events('api','http_response') if e.get('correlation_id')==correlation]
    records=[e for e in w.events('api','customer_audit') if e.get('correlation_id')==correlation]
    w.h.event('customer_audit_absent_observed',correlation_id=correlation,records=records,access_lines=len(access))
    assert len(access)==1 and not records,('only the access line',correlation,len(access),records)


def records_once(w):
    """SEC-32 (D-83): over the whole run, no request has two audit records, and each record has
    its request's access line."""
    ids=[e['correlation_id'] for e in w.events('api','customer_audit')]
    access={e.get('correlation_id') for e in w.events('api','http_response')}
    w.h.event('customer_audit_run_observed',records=len(ids),distinct=len(set(ids)))
    assert ids and len(ids)==len(set(ids)) and set(ids)<=access,('one audit record per request',len(ids),len(set(ids)))


def audit_trail(w):
    """SEC-32 (D-131), CNF-61: over every API process of the run, each changing request that was answered
    with success left one record, and each record of a landed change follows the same record written
    before its COMMIT."""
    named=('correlation_id','principal','tenant','admin_override','verb','operation_id','operation_kind','machine_id')
    landed=answered=0
    for p in [c for c in w.children if getattr(c,'name',None)=='api']:
        ahead,records={},{}
        for e in trace_events(p.log):
            kind,id=e.get('event'),e.get('correlation_id')
            if kind=='audit_before_commit':ahead.setdefault(id,[]).append(e)
            elif kind in ('customer_audit','operator_decision'):
                assert named[1:]==tuple(k for k in named[1:] if k in e),('a record names every field',e)
                records[id]=records.get(id,0)+1
                if e['outcome'] in ('accepted','succeeded','acknowledged'):
                    first=ahead.get(id) and ahead[id].pop(0)
                    assert first and first['record']==kind and all(first[k]==e[k] for k in named),('no record before the COMMIT',e,first)
                    landed+=1
            elif kind=='http_response' and e['method'] not in ('GET','OPTIONS') and e['status']<400 and e['path']!='/v1/enrol/token':
                assert records.get(id),('a changing request without a record',e)
                records[id]-=1;answered+=1
    w.h.event('audit_trail_observed',landed=landed,answered=answered)


def secrets_unprinted(w,secrets):
    """SEC-3/DOM-6 (D-83): no secret of the run in any line any API process printed, nor in the
    audit records; reported by position only, never by value."""
    printed=[p.log.read_bytes()+b'\n'+p.error.read_bytes() for p in w.children if getattr(p,'name',None)=='api']
    secrets=[s for s in secrets if s]
    leaked=[i for i,s in enumerate(secrets) if any(s.encode() in text for text in printed)]
    w.h.event('customer_audit_secrets_checked',processes=len(printed),secrets=len(secrets),leaked_positions=leaked)
    assert printed and secrets and not leaked,('secrets printed by the API',leaked)


class Workflow:
    def __init__(self,h,defect=None,default_build=False,parameters=None,operator=False,*,drain_provider=False,holdings_sats=None):
        self.defect=defect
        self.default_build=default_build
        self.quiesced=False
        self.drain_provider = drain_provider
        self.h=h;self.children=[];self.engine=None;self.private=[]
        # Correlation ids a case adopted from a credential's text by design (D-91): `close` archives
        # their trace events with '[withheld]' in their place. Empty unless a case adds one.
        self.withheld=set()
        prepare(h)
        h.run(['cargo','build','--bins',*(['--features','store-test-hooks'] if not default_build else []),'--locked'],timeout=120)
        binary(h,'migrate',role='migrator')
        schema,semantics=map(int,h.sql('SELECT version,semantics FROM provisiond.schema_migrations ORDER BY version DESC LIMIT 1').split('|'))
        h.config['engine'].update(schema_version=schema,semantic_version=semantics)
        self.parameters=h.root/'local-parameters.json';self.parameters.write_text(json.dumps(parameters or PARAMETERS))
        self.control=h.root/'worker-control';self.control.mkdir()
        self.descriptor=dict(account='sim-a',kind='local_simulator',capabilities=['provision_virtual','list_offers','delete_machine'],
            channel='orders',channels=['orders'],offer_is_resource=False,temporary_keys=False,
            currency='USD',stop_cost=True,allow_orders=True,correlator='operation_id',margin_bps=1000,order_budget={'limit':20,'per_seconds':86400},cancellation_bound=time.strftime('%Y-%m-%d',time.gmtime()),
            meter_seconds=1,call_seconds=1,visibility_seconds=1,resolution_seconds=1,read_seconds=1,hold_seconds=1,margin_seconds=1,
            max_correlator_bytes=128,max_rate_outage_seconds=600,negative_seconds=60,
            delete_shape='immediate_destroy',surviving_attachments=[],
            evidence_sources={'delete':['write_goal_state','resource_read']},
            visibility_measurement={'status':'unmeasured','sample_size':0})
        self.offer=dict(id='test-small',name='Nonpayable simulator virtual machine',kind='virtual',regions=['test'],
            recurring_price='0.01',setup_fee='0.02',currency='USD',period_seconds=3600,
            billing_unit=dict(seconds=3600,native_floor=None),install_strategies=[],cancellation_bound=None,
            traffic_bound='unlimited',attachments=[],sellable=True)
        self.rate=dict(currency='USD',minor_scale=2,rate_num=10,rate_den=1,margin_bps=1000,haircut_bps=0,
            source='simulator-fixed-rational',observed_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
        for account in ['sim-a','sim-b']:
            d=dict(self.descriptor,account=account)
            h.sql("INSERT INTO provisiond.provider_accounts(account,assignable,descriptor) VALUES('%s',true,'%s')"%(account,json.dumps(d)))
            h.sql("INSERT INTO provisiond.offer_listings VALUES('%s','%s',clock_timestamp())"%(account,json.dumps([self.offer])))
        h.sql("INSERT INTO provisiond.rates VALUES('USD','%s',true)"%json.dumps(self.rate))
        # LDG-40: a check has counted. Only a case that enables the check, or that needs an old one, moves it.
        # The old build of the W7 controls has no such rule and no such column.
        if os.environ.get('PROVISIOND_HARNESS_BUILD_VARIANT')!='candidate':
            h.sql("UPDATE provisiond.funding_health SET solvency_checked_at=clock_timestamp()")
        self.provider=self.simulator('provider',5)
        self.rail=self.simulator('rail',6)
        if holdings_sats is not None:
            self.rail_holdings(holdings_sats)
        self.provider_control(offers={'sim-a':[self.offer],'sim-b':[self.offer]})
        h.config['workflow']=dict(parameters=parameters or PARAMETERS,descriptor=self.descriptor,offer=self.offer,rate=self.rate,listeners=dict(api=h.ports[4],provider=h.ports[5],rail=h.ports[6]),test_build_features=[] if default_build else ['store-test-hooks'])
        self.builds={name:self.build_identity(h.target/'debug'/name,[] if default_build else ['store-test-hooks']) for name in ['api','engine','migrate','recovery']}
        h.config['workflow']['builds']=dict(self.builds)
        if default_build:h.config['engine']['runtime_build']['features']=[]
        self.operator_env={}
        if operator:
            import secrets
            self.operator_tokens=[secrets.token_hex(32),secrets.token_hex(32)]
            self.private.extend(self.operator_tokens)
            authority=h.root/'operator-authority.json'
            authority.write_text(json.dumps([dict(principal='operator-a',token_env='TEST_OPERATOR_A',admin=True),dict(principal='operator-b',token_env='TEST_OPERATOR_B',admin=False)]))
            self.operator_env=dict(PROVISIOND_OPERATOR_LISTEN=f'{socket.gethostbyname("localhost")}:{h.ports[7]}',PROVISIOND_OPERATOR_AUTHORITY=str(authority),TEST_OPERATOR_A=self.operator_tokens[0],TEST_OPERATOR_B=self.operator_tokens[1])
            h.release_port(h.ports[7])
        h.release_port(h.ports[4])
        self.launch_api()
    def rail_holdings(self, sats):
        return http(self.h.ports[6], 'POST', '/control', dict(holdings=dict(
            channels=dict(local_sats=0, encumbered_sats=0),
            outputs=[dict(amount_sats=sats, confirmations=PARAMETERS['confirmation_depth'])])))

    def simulator(self,kind,offset):
        h=self.h;h.release_port(h.ports[offset]);root=h.root/kind;root.mkdir()
        log=(h.root/(kind+'.stdout')).open('w');err=(h.root/(kind+'.stderr')).open('w')
        command=['python3',str(Path(__file__).with_name('simulator.py')),'--port',str(h.ports[offset]),'--root',str(root),'--kind',kind]
        if self.drain_provider and kind=='provider':
            command.append('--drain-on-stop')
        p=subprocess.Popen(command,env=h.env,stdout=log,stderr=err,text=True)
        log.close();err.close();h.extra.append(p);self.children.append(p)
        eventually(lambda:(h.root/(kind+'.stdout')).read_text())
        return p
    def start(self,name,extra=None,output=None):
        assert not self.quiesced or self.defect=='w7_no_ack' and not self.default_build, 'STO-54 component restart prevented by local deployment fence'
        h=self.h
        if name=='api':
            h.release_port(h.ports[4])
            if self.operator_env:h.release_port(h.ports[7])
        identity=self.build_identity(h.target/'debug'/name,self.builds[name]['features'])
        assert identity==self.builds[name],'workflow executable changed after its recorded build'
        h.event('workflow_binary_started',component=name,case=getattr(self,'case','setup'),**identity)
        if self.defect:extra=dict(extra or {},STORE_TEST_DEFECT=self.defect)
        # OVR-19/OPS-51 (D-94): the engine reads the profile's listing age and refresh interval.
        if name=='engine':extra={'PROVISIOND_LOCAL_PARAMETERS':str(self.parameters),**(extra or {})}
        count=sum(1 for c in self.children if getattr(c,'name',None)==name)
        log=h.root/f'{name}-{count}.stdout';err=h.root/f'{name}-{count}.stderr'
        if output:log.touch()
        with (output or log).open('w') as out,err.open('w') as errors:
            p=subprocess.Popen([str(h.target/'debug'/name)],env={**h.env,**environment(h),**(extra or {})},stdout=out,stderr=errors,text=True)
        p.name=name;p.log=log;p.error=err;self.children.append(p);h.extra.append(p)
        return p
    def build_identity(self,path,features):
        return dict(executable=str(path),sha256=hashlib.sha256(path.read_bytes()).hexdigest(),features=features)
    def reserve_api_ports(self):
        # STO-7/54: stopped listeners retain their allocation during SQL,
        # backup and deployment work; start releases them immediately before bind.
        try:
            self.h.reserve_port(self.h.ports[4])
            if self.operator_env:self.h.reserve_port(self.h.ports[7])
        except OSError as error:
            self.h.event('api_fixture_reservation_error',result='fail',errno=error.errno,error=str(error))
            raise
    def stop_api(self):
        if self.api.poll() is None:self.api.terminate()
        self.api.wait(timeout=5)
        self.reserve_api_ports()
    def restart_api(self,parameters=None):
        self.stop_api()
        self.parameters.write_text(json.dumps(parameters or PARAMETERS))
        self.h.event('api_parameters_applied',parameters=parameters or PARAMETERS)
        self.launch_api()
    def api_env(self):
        return dict(**self.operator_env,PROVISIOND_API_LISTEN=f'{LOOPBACK}:{self.h.ports[4]}',PROVISIOND_RAIL_SIMULATOR=f'{LOOPBACK}:{self.h.ports[6]}',PROVISIOND_LOCAL_PARAMETERS=str(self.parameters),PROVISIOND_TEST_CONTROL=str(self.control))
    def launch_api(self):
        # STO-7 (D-119): every start is a single attempt. A startup checkout
        # refusal fails the case; the failed start is recorded first.
        self.api=self.start('api',self.api_env())
        eventually(lambda:'api_listening' in self.api.log.read_text() or self.api.poll() is not None)
        if self.api.poll() is None:return
        deployment_exit(self.h,'api',self.api)
        try:self.reserve_api_ports()
        except OSError as error:
            raise AssertionError('current API startup failed before readiness: '+self.api.error.read_text()) from error
        raise AssertionError('current API startup failed before readiness: '+self.api.error.read_text())
    def start_engine(self,extra=None):
        # STO-7 (D-119): every start is a single attempt; see launch_api.
        self.engine=self.start('engine',dict(PROVISIOND_TEST_CONTROL=str(self.control),**(extra or {})))
        eventually(lambda:'restart_pass_complete' in self.engine.log.read_text() or self.engine.poll() is not None)
        if self.engine.poll() is None:return self.engine
        deployment_exit(self.h,'engine',self.engine,events=[e.get('event') for e in trace_events(self.engine.log)])
        raise AssertionError('current engine startup failed before readiness: '+self.engine.error.read_text())
    def converged(self,account):
        # OPS-15: creates naming the account are claimable once this engine's first complete pass ends.
        eventually(lambda:any(e.get('event')=='startup_wait_ended' and e['provider_account']==account
            for e in trace_events(self.engine.log)))
    def stop_engine(self):
        if self.engine and self.engine.poll() is None:self.engine.terminate();self.engine.wait(timeout=5)
        self.engine=None
    def events(self,name,event=None):
        result=[]
        for p in self.children:
            if getattr(p,'name',None)!=name:continue
            for e in trace_events(p.log):
                if event is None or e.get('event')==event:result.append(e)
        return result
    def provider_control(self,**value):return http(self.h.ports[5],'POST','/control',value)[1]
    def external(self):return http(self.h.ports[5],'GET','/inspect')[1]
    def request(self,method,path,body=None,tenant=None,key=None,raw=None,status=200,headers=None):
        token=tenant['spending_token'] if isinstance(tenant,dict) else tenant
        # DOM-17/STO-55: freeze bytes once, including enrolment's admission token.
        data=raw if raw is not None else json.dumps(body).encode() if body is not None else b''
        for attempt in range(1,4):
            code,value,hs=http(self.h.ports[4],method,path,body,token,key,data,headers)
            assert 'X-Correlation-Id' in hs
            hidden=(path.split('?')[0].startswith(('/v1/episodes','/v1/provider-accounts','/v1/tenants/')) or path.split('?')[0].endswith('/actions/resolve'))
            if not hidden:
                for k in ['Access-Control-Allow-Origin','Access-Control-Expose-Headers','Vary']:assert k in hs,(k,hs)
            else:assert not any(k.startswith('Access-Control-') for k in hs),'operator endpoint must have no customer CORS'

            if code>=400:assert set(value)=={'error','correlation_id'} and set(value['error'])=={'kind','message','retryable','details'}
            # WIR-3/9, API-33/40, STO-55: the ordinary client may resend a
            # pre-BEGIN checkout refusal, including enrolment without a key.
            # D-70/D-6: retain the existing finite attempt and pacing bounds.
            # Fault assertions and defect controls observe the first response.
            eligible_write=(path=='/v1/enrol' or path in ('/v1/deposits','/v1/machines') and token and key)
            retry=(code==503 and status in (200,202) and method=='POST' and eligible_write
                and self.defect is None and not any(not g.released.is_set() for g in self.h.proxy.gates)
                and value['error']['kind']=='overloaded' and value['error']['retryable'] is True)
            if not retry or attempt==3:break
            hint=value['error']['details']['retry_after_ms']
            assert type(hint) is int and hint>0
            assert hs['Retry-After'].isascii() and hs['Retry-After'].isdecimal() and int(hs['Retry-After'])==(hint+999)//1000
            delay=max(hint,int(hs['Retry-After'])*1000)
            if delay>1000:break  # bounded fixture client; never shorten server pacing
            self.h.event('http_client_checkout_resend',attempt=attempt,method=method,target=path,response_status=code,correlation_id=value['correlation_id'],retry_after_ms=hint,wait_ms=delay,key_sha256=hashlib.sha256(key.encode()).hexdigest() if key else None,body_sha256=hashlib.sha256(data).hexdigest(),same_request=True)
            time.sleep(delay/1000)
        assert code==status,(method,path,code,value)
        return value
    def enrol(self):
        token=self.request('POST','/v1/enrol/token',{})
        tenant=self.request('POST','/v1/enrol',{'admission_token':token['admission_token']},key='ignored-header')
        self.private.extend([token['admission_token'],tenant['spending_token'],tenant['recovery_credential']])
        return tenant
    def fund(self,tenant,suffix,assignment=True):
        deposit=self.request('POST','/v1/deposits',{'amount_sats':60},tenant,'deposit-'+suffix)
        assert deposit['lightning']['invoice'].startswith('TEST/SIMULATOR/NONPAYABLE/')
        assert deposit['onchain']['address'].startswith('TEST/SIMULATOR/NONPAYABLE/')
        payment_hash=self.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
        lightning=dict(rail='lightning',destination=deposit['lightning']['invoice'],payment_hash=payment_hash,amount_sats=60,settled=False,preimage_known=False,settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
        self.settlement(lightning)
        # Attribute a completed ingestion decision to this exact nonfinal value.
        self.processed(lightning,False)
        assert self.h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{deposit['id']}'")=='0'
        assert self.h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE deposit_id='{deposit['id']}'")=='0'
        assert self.request('GET','/v1/enrol/'+tenant['handle'])=={'status':'pending'}
        lightning.update(settled=True,preimage_known=True);self.settlement(lightning);self.processed(lightning,True)
        eventually(lambda:self.request('GET','/v1/deposits/'+deposit['id'],tenant=tenant)['credited_sats']==60)
        assert self.request('GET','/v1/enrol/'+tenant['handle'])=={'status':'pending'}
        onchain=dict(rail='onchain',destination=deposit['onchain']['address'],txid=hashlib.sha256(suffix.encode()).hexdigest(),vout=0,confirmations=1,amount_sats=55,settled_at=lightning['settled_at'])
        self.settlement(onchain)
        self.processed(onchain,False)
        assert self.h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{deposit['id']}'")=='1'
        assert self.h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE deposit_id='{deposit['id']}'")=='1'
        assert self.request('GET','/v1/enrol/'+tenant['handle'])=={'status':'pending'}
        assert self.h.sql(f"SELECT count(*) FROM provisiond.tenant_provider_accounts WHERE tenant_id='{tenant['tenant_id']}'")=='0'
        onchain['confirmations']=2;self.settlement(onchain);self.processed(onchain,True)
        eventually(lambda:self.request('GET','/v1/enrol/'+tenant['handle'])=={'status':'active'})
        assert self.request('GET','/v1/deposits/'+deposit['id'],tenant=tenant)['credited_sats']==115
        assert self.request('POST','/v1/deposits',{'amount_sats':60},tenant,'deposit-'+suffix)==deposit
        # Distinct concurrent deliveries of each same payment identity all reach
        # the common adapter, and still leave exactly one credit per identity.
        replays=[dict(value,event_id='replay-'+str(i)) for i,value in enumerate([lightning,lightning,onchain,onchain])]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.settlement,replays))
        for value in replays:self.processed(value,True)
        assert self.h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{deposit['id']}'")=='2'
        assert self.h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE deposit_id='{deposit['id']}'")=='2'
        providers=self.request('GET','/v1/providers',tenant=tenant)['providers']
        if assignment:tenant['account']=providers[0]['account']
        else:assert providers==[]
        # All exact ingestion decisions/replays above completed. Stop resending
        # this fixture's settled history during unrelated later fault windows.
        http(self.h.ports[6],'POST','/control',{'clear':True})
        return deposit,lightning,onchain
    def settlement(self,v):
        v.update(PAYER)
        return http(self.h.ports[6],'POST','/control',{'settlement':v})
    def processed(self,v,credit_path):
        digest=hashlib.sha256(json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
        eventually(lambda:any(e.get('observation_digest')==digest and e.get('credit_path')==credit_path for e in self.events('api','rail_observation_processed')))
        self.h.event('exact_rail_decision_observed',observation_digest=digest,rail=v['rail'],credit_path=credit_path)

    def create_body(self,t,**changes):
        return dict(provider_account=t['account'],offer='test-small',hostname='worker-test',region='test',image=None,
            ssh_public_keys=[SSH_KEY],
            user_data=None,labels={},provider_options={},runway_seconds=3600,max_commitment_sats=100,acknowledge_purchase=True,**changes)
    def status(self,id):return self.h.sql(f"SELECT status FROM provisiond.operations WHERE id='{id}'")
    def wait_status(self,id,value,seconds=20):eventually(lambda:self.status(id)==value,seconds)
    def operation_reads(self,t,op,kind=None,retryable=False,details=None):
        """WIR-9/9b/10/10b/26, API-51, DOM-17: equal advice on both HTTP reads."""
        detail=self.request('GET','/v1/operations/'+op,tenant=t)
        page=self.request('GET','/v1/operations?limit=100',tenant=t)
        listed=[v for v in page['operations'] if v['id']==op]
        assert len(listed)==1,'operation must occur once in its tenant HTTP list'
        views={'detail':detail,'list':listed[0]}
        # Observe both actual responses before the shape assertion, including on
        # original-runtime reds. Never complete or normalize the returned error.
        self.h.event('operation_http_error_observed',operation=op,case=self.case,views=views)
        correlation=self.h.sql(f"SELECT correlation_id::text FROM provisiond.operations WHERE id='{op}'")
        assert isinstance(correlation,str) and correlation
        for endpoint,view in views.items():
            assert view['correlation_id']==correlation and view['id']==op
            error=view['error']
            if kind is None:
                assert error is None and view['retryable'] is False
                continue
            assert isinstance(error,dict) and set(error)=={'kind','message','retryable','details'}, ('WIR-10b operation error must contain exactly kind/message/retryable/details',endpoint,error)
            assert isinstance(error['kind'],str) and error['kind']==kind
            assert isinstance(error['message'],str) and error['message'].strip()
            assert type(error['retryable']) is bool and type(view['retryable']) is bool
            assert error['retryable'] is view['retryable'], ('WIR-9b operation error retryability must equal authoritative view',endpoint,view)
            assert view['retryable'] is retryable
            if view['status']=='needs_reconciliation':assert retryable is False
            assert isinstance(error['details'],dict)
            if details is not None:assert error['details']==details
            assert view['result'] is None
        assert views['detail']==views['list'],'detail and list must project the same operation'
        return detail
    def close(self):
        for p in reversed(self.children):
            draining = getattr(self, 'drain_provider', False) and p is self.provider
            if draining:
                (self.h.root/'provider/hold-reconciliation').unlink(missing_ok=True)
            if p.poll() is None:p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if draining:
                    p.kill()
                    p.wait(timeout=5)
                raise
        assert all(p.poll() is not None for p in self.children)
        self.reserve_api_ports()
        # A case that already failed keeps its own message.
        if sys.exception() is None and not self.defect:
            audit_trail(self)
            import oracle
            oracle.replay(self.h)
        assert not self.events('api','read_asked_for_write_transaction'),'API-54/CNF-157: no GET takes a write transaction'
        selected={'api_listening','api_stopping','api_tasks_finished','api_background_task_failed','api_request_task_failed','http_business_begin','http_response','dispatch_step','dispatch_step_held','dispatch_license_acknowledged','provider_verified','execute_returned','settlement_finished','external_entry','rail_credit_acknowledged','rail_observation_processed','activation_without_healthy_assignment','whole_transaction_retry','generation_checked','worker_zero_row','destination_read','destination_exposed','token_request_held','token_issued','token_request_abandoned','funding_held','preflight_read_retry','preflight_read_exhausted'}
        selected.update({'claim_precommit_retry','test_commit_checkout','http_handler_cancelled','http_response_held','http_reply_lost','test_stop_requested','test_record_snapshot','test_later_stop_requested','test_dispatch_paused','engine_superseded','defect_provider_retry','defect_checkout_released','session_admitted','commit_classified','startup_lock_acquired','startup_lock_lost','claim_attempt_started','claim_registered','stop_record_started','stop_record_finished','commit_possible_dispatch','commit_owner_completed','engine_fatal'})
        selected.update({'recovery_startup_decision','recovery_loss_report','recovery_step_acknowledged','recovery_quarantine_prepared','recovery_watch_set_derived','restart_pass_complete','generation_advanced','delete_decision','account_pass_complete','unrecorded_provider_resource'})
        selected.add('provider_read_failed')
        for child in self.children:
            if getattr(child,'name',None) in ['api','engine']:
                trace=trace_events(child.log)
                data=child.log.read_bytes()
                if data and not data.endswith(b'\n'):
                    tail=data.rsplit(b'\n',1)[-1]
                    self.h.event('application_trace_incomplete_tail',component=child.name,
                        exit_status=child.returncode,bytes=len(tail),sha256=hashlib.sha256(tail).hexdigest(),
                        result='inconclusive',establishes='unfinished diagnostic only; no scenario assertion uses this tail')
                self.h.event('application_trace',component=child.name,path=str(child.log),sha256=hashlib.sha256(child.log.read_bytes()).hexdigest(),
                    events=[dict(e,correlation_id='[withheld]') if self.withheld and e.get('correlation_id') in self.withheld else e
                        for e in trace if e.get('event') in selected])
        for kind in ['provider','rail']:
            path=self.h.root/kind/'effects.jsonl'
            self.h.event('independent_simulator_evidence',simulator_kind=kind,sha256=hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None,records=[json.loads(s) for s in path.read_text().splitlines()] if path.exists() else [])
            # pvr-rjtp: per-request timing of every journalled request; the whole file stays raw.
            timing=self.h.root/kind/'timing.jsonl'
            rows=trace_events(timing) if timing.exists() else []
            self.h.event('simulator_request_timing',simulator_kind=kind,path=str(timing),lines=len(rows),
                sha256=hashlib.sha256(timing.read_bytes()).hexdigest() if timing.exists() else None,
                requests=[r for r in rows if r.get('journal') or r.get('late')])
        self.h.event('workflow_children_reaped',count=len(self.children))


def workflow(h,case=None,defect=None):
    if case in (None,'w4_simulator'):
        from w4_simulator import concurrent_orders, search_during_create
        concurrent_orders(h)
        search_during_create(h)
        if case=='w4_simulator':return
    from w4_retention import parameters as retention_parameters
    w=Workflow(h,parameters=retention_parameters() if case=='w4_retention' else None,defect='w4_ack' if case=='w4_default' else 'payment_atomic' if defect=='w4_atomic' else defect,default_build=case in ('w4_default','w4_expiry'))
    w.case=case or 'w4_workflow'
    try:
        if case=='w4_watch_expiry':
            from w4_watch_expiry import watch_expiry
            watch_expiry(w)
            return
        if case=='w4_enrolment_limits_expiry':
            token_limits_and_expiry(w)
            return
        from w4_regressions import CASES
        if case=='w4_retention_reads':
            from w4_retention_scale import retention_reads
            retention_reads(w)
            return
        if case=='w4_retention_scale':
            from w4_retention_scale import retention_scale
            retention_scale(w)
            return
        if case=='w4_retention':
            from w4_retention import retention
            retention(w)
            return
        if case=='w4_expiry':
            from w4_expiry import expiry
            expiry(w)
            return
        if case in ('w4_restart_error','w4_stop_error'):
            from w4_preflight import preflight
            preflight(w,only='exhaust' if case=='w4_restart_error' else 'stop')
            if case=='w4_restart_error':
                t=w.enrol();w.fund(t,'restart-error-tenant');licensing_guards_and_crash(w,t)
            return
        if case=='w4_regressions':
            for name,regression in CASES.items():
                w.case=name;regression(w)
            return
        if case in CASES:
            CASES[case](w)
            return
        if case=='w4_default':
            t=w.enrol();w.fund(t,'default-feature-tenant');licensing(w,t)
            assert not w.events('engine','defect_ack_boundary_bypassed')
            h.results.append(dict(test='W4-default-binaries-refuse-defect-environment',result='pass'))
            return
        if case=='w4_live_stop':
            live_provider_stop(w)
            return
        if case=='w4_forward':
            forwarded_validation(w)
            return
        if case=='w4_halt':
            halt_invoice(w)
            return
        if case=='w4_redaction':
            error_redaction(w)
            return
        if case=='w4_record':
            admission_field_repetition(w)
            return
        if case=='w4_query':
            query_leniency(w)
            return
        if case=='w4_lock_dispatch':
            from w4_publication import lock_dispatch
            lock_dispatch(w)
            return
        if case in ('w4_verify_stop','w4_search_stop','w4_get_stop'):
            from w4_publication import verification_stop
            verification_stop(w,only={'w4_search_stop':'search','w4_get_stop':'get'}.get(case))
            return
        if case=='w4_search_error':
            accepted_verification_error(w)
            return
        if case=='w4_atomic':
            payment_atomic(w)
            return
        if case in ['w4_ack','w4_overload']:
            t=w.enrol();w.fund(t,'control-tenant')
            (licensing if case=='w4_ack' else overload)(w,t)
            return
        if case=='w4_concurrent_admission':
            concurrency_and_resource(w)
            return
        if case=='w4_drop_reply':
            t=w.enrol();w.fund(t,'dropped-reply-tenant');w.start_engine()
            dropped_reply(w,t)
            return
        t=w.enrol();other=w.enrol()
        # CNF-196: enrol() sends the same ignored Idempotency-Key on both signups.
        assert all(t[field]!=other[field] for field in ('handle','spending_token','recovery_credential')), (
            'CNF-196: signup must return independent handles and both independent credentials')
        h.results.append(dict(test='W4-independent-signups',result='pass'))
        assert w.request('GET','/v1/balance',tenant=t,status=403)['error']['kind']=='not_activated'
        deposit,ln,chain=w.fund(t,'tenant-one');w.fund(other,'tenant-two')
        assert t['account']!=other['account']
        body=w.create_body(t)
        admitted=create_replay(w,t,body)
        if case=='w4_create_replay':
            wire_auth(w,t,other,admitted['id'],body)
            return
        op=admitted['id'];assert admitted['status']=='queued' and admitted['kind']=='create_machine'
        balance=w.request('GET','/v1/balance?commitments=true',tenant=t)
        assert balance['committed_sats']==43 and balance['available_sats']==72
        assert balance['commitments'][0]['machine_id'] is None and balance['commitments'][0]['operation_id']==op
        assert h.sql(f"SELECT count(*) FROM provisiond.idempotency_records WHERE resource_id='{op}'")=='1'
        w.start_engine();w.wait_status(op,'succeeded')
        view=w.request('GET','/v1/operations/'+op,tenant=t);machine=w.request('GET','/v1/machines/'+view['machine_id'],tenant=t)
        assert view['terminal'] and not view['retryable'] and 'request' not in view and view['result']=={'machine_id':machine['id']}
        assert machine['install_strategies']==[] and 'external_id' not in machine and 'metadata' not in machine
        assert machine['state_observed_at'] and machine['runway_until']
        assert h.sql(f"SELECT billing_unit_seconds||':'||(first_unit_debit_id IS NOT NULL) FROM provisiond.machines WHERE id='{machine['id']}'")=='3600:true'
        balance=w.request('GET','/v1/balance',tenant=t)
        assert balance['balance_sats']==84 and balance['committed_sats']==12 and balance['available_sats']==72
        canonical=json.dumps(dict(reversed(list(body.items()))),indent=3).encode()
        replay=w.request('POST','/v1/machines',tenant=t,key='workflow-create-1',raw=canonical,status=202)
        assert replay['id']==op and h.sql(f"SELECT request IS NULL FROM provisiond.operations WHERE id='{op}'")=='t'
        assert len([e for e in w.external()['events'] if e['stage']=='accepted'])==1
        assert h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{deposit['id']}'")=='2'
        for route in ['/v1/machines/'+machine['id'],'/v1/operations/'+op,'/v1/deposits/'+deposit['id']]:assert w.request('GET',route,tenant=other,status=404)['error']['kind']=='not_found'
        steps=[e['step'] for e in w.events('engine','dispatch_step') if e['operation']==op]
        assert steps==list(range(1,10)),steps
        stages=[e['stage'] for e in w.external()['events'] if e.get('command')==op and e.get('path')=='/order']
        assert stages==['request_received','accepted','resource_created','response_returned'],stages
        h.event('fresh_http_workflow_observed',tenant_count=2,payments=2,credited_sats=115,operation=op,machine=machine['id'],commitment_sats=43,setup_debit=20,unit_debit=11,remaining_commitment=12,steps=steps,external_order_stages=stages)
        h.results.append(dict(test='W4-fresh-HTTP-workflow',result='pass'))
        wire_auth(w,t,other,op,body)
        dropped_reply(w,t)
        overload(w,t)
        worker_refusals(w,other)
        page=w.request('GET','/v1/operations?limit=1',tenant=other)
        assert page['next_cursor']
        assert w.request('GET','/v1/operations?limit=1&cursor='+page['next_cursor'],tenant=t,status=400)['error']['kind']=='invalid_request'
        # Fresh funding retains the acceptance rule while providing independent test budgets.
        extra=w.enrol();w.fund(extra,'licensing-tenant');w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]});licensing(w,extra)
        settlement_loss(w,extra)
        destinations(w,t,deposit)
        payment_atomic(w)
        accepted_verification_error(w)
        from w4_publication import lock_dispatch, verification_stop
        lock_dispatch(w)
        verification_stop(w)
        query_leniency(w)
        admission_field_repetition(w)
        guards=w.enrol();w.fund(guards,'guard-tenant');licensing_guards_and_crash(w,guards)
        tail=w.enrol();w.fund(tail,'tail-tenant');admission_refusals(w,tail)
        temporary_keys(w)
        concurrency_and_resource(w)
        unavailable_activation(w)
        lost_ack_refusals(w)
        ceiling_restart(w)
        token_limits_and_expiry(w)
        from w4_expiry import expiry
        expiry(w)
        error_redaction(w)
        halt_invoice(w)
        forwarded_validation(w)
        live_provider_stop(w)
        for name,regression in CASES.items():
            w.case=name;regression(w)
        from w4_retention import retention
        w.case="w4_retention";retention(w)
    finally:w.close()


def create_replay(w,t,body):
    # CNF-21/22/24: compare the live admission receipts with no engine running.
    path,key='/v1/machines','workflow-create-1'
    raw=json.dumps(body).encode()
    first=w.request('POST',path,tenant=t,key=key,raw=raw,status=202)
    ids=f"SELECT id FROM provisiond.operations WHERE tenant_id='{t['tenant_id']}'"
    probes=[('CNF-21',raw,202),
            ('CNF-22',json.dumps(dict(body,hostname='different')).encode(),409),
            ('CNF-24',json.dumps(dict(reversed(list(body.items())))).encode(),202)]
    for item,payload,status in probes:
        reply=w.request('POST',path,tenant=t,key=key,raw=payload,status=status)
        expected=first if status==202 else 'idempotency_mismatch'
        observed=reply if status==202 else reply['error']['details']['reason']
        assert observed==expected and w.h.sql(ids)==first['id'], f'{item}: create receipt must leave exactly its original operation'
    w.h.results.append(dict(test='W4-create-admission-replay',result='pass'))
    return first


def wire_auth(w,t,other,op,body):
    # API-7: auth and pending precede even malformed JSON/key validation.
    assert w.request('POST','/v1/machines',raw=b'{',status=401)['error']['kind']=='authentication'
    assert w.request('GET','/v1/balance',tenant=t['recovery_credential'],status=401)['error']['kind']=='authentication'
    bad=w.request('POST','/v1/enrol',{'admission_token':'invalid','unexpected':1},status=400)
    assert bad['error']['details']=={}
    for raw in [b'{"x":{"n":1,"n":2}}',b'{"amount_sats":1.0}',b'{"amount_sats":1e1}',b'{"amount_sats":9007199254740992}',b'\xff']:
        w.request('POST','/v1/deposits',tenant=t,key='strict-json-test',raw=raw,status=400)
    # CNF-178: use a known field, so schema validation cannot hide a duplicate parser bug.
    for raw in (b'{"amount_sats":1,"amount_sats":1}',b'{"amount_sats":9007199254740993}'):
        code,_,_=http(w.h.ports[4],'POST','/v1/deposits',token=t['spending_token'],key='strict-json-test',raw=raw)
        assert code==400, 'CNF-178: duplicate members and integers above 2^53 must be refused'
    value=dict(body,acknowledge_purchase=False,z_unknown=True)
    assert w.request('POST','/v1/machines',value,t,'least-pointer-test',status=400)['error']['details']['field']=='/acknowledge_purchase'
    w.request('OPTIONS','/v1/machines',status=200)
    first=w.request('POST','/v1/deposits',{'amount_sats':5},t,'principal-collision-key');second=w.request('POST','/v1/deposits',{'amount_sats':6},other,'principal-collision-key')
    assert first['id']!=second['id']
    # CNF-22 / API-11: a valid amount change must leave the destination and receipt alone.
    deposits=f"SELECT to_jsonb(d) FROM provisiond.deposits d WHERE tenant_id='{t['tenant_id']}' ORDER BY id"
    receipts=f"SELECT to_jsonb(r) FROM provisiond.idempotency_records r WHERE scope_id='{t['tenant_id']}' ORDER BY key"
    before=w.h.sql(deposits),w.h.sql(receipts)
    refused=w.request('POST','/v1/deposits',{'amount_sats':7},t,'principal-collision-key',status=409)['error']
    assert refused['details'].get('reason')=='idempotency_mismatch', 'CNF-22: changed deposit amount must conflict at the receipt'
    assert (w.h.sql(deposits),w.h.sql(receipts))==before, 'CNF-22: changed deposit must leave its destinations and receipts unchanged'
    w.h.results.append(dict(test='W4-deposit-changed-amount-conflict',result='pass'))
    # Ignore customer tenant override. Assignment remains the bearer principal's.
    assert w.request('GET','/v1/providers',tenant=t,headers={'X-Provisiond-Tenant':other['tenant_id']})['providers'][0]['account']==t['account']
    w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{t['tenant_id']}'")
    assert w.request('POST','/v1/machines',body,t,'workflow-create-1',status=202)['id']==op
    assert w.request('POST','/v1/machines',body,t,'suspended-new-key',status=403)['error']['kind']=='suspended'
    assert w.request('POST','/v1/machines',value,t,'suspended-invalid',status=400)['error']['kind']=='invalid_request'
    w.h.sql(f"UPDATE provisiond.tenants SET status='active' WHERE id='{t['tenant_id']}'")
    assert w.request('POST','/v1/machines?changed=1',body,t,'workflow-create-1',status=409)['error']['details']['reason']=='idempotency_mismatch'
    value=dict(body,hostname='different')
    assert w.request('POST','/v1/machines',value,t,'workflow-create-1',status=409)['error']['details']['reason']=='idempotency_mismatch'
    hashes=w.h.sql('SELECT credential_digest||recovery_digest FROM provisiond.tenants')
    assert t['spending_token'] not in hashes and t['recovery_credential'] not in hashes
    w.h.event('wire_auth_observed',authentication_before_body=True,suspended_replay=True,strict_nested_json=True,override_ignored=True,changed_target_and_body_conflict=True,secrets_hashed_only=True)
    w.h.results.append(dict(test='W4-wire-auth',result='pass'))


def admit_before_order(w,t,body,key):
    """CNF-359 / STO-9 / OPS-43: sample the acknowledged step 8 record."""
    hold=w.control/'hold-step-9'
    hold.touch()
    try:
        op=w.request('POST','/v1/machines',body,t,key,status=202)['id']
        eventually(lambda:any(e['operation']==op and e['step']==9 for e in w.events('engine','dispatch_step_held')))
        marker=w.h.sql(f"SELECT about_to_order_at FROM provisiond.operations WHERE id='{op}' AND status='running' AND request IS NOT NULL")
        assert marker, 'CNF-359: acknowledged marker and live payload must coexist before dispatch'
        return op,marker
    finally:
        hold.unlink()


def assert_purged_order_marker(w,op,marker):
    observed=w.h.sql(f"SELECT about_to_order_at||':'||(request IS NULL) FROM provisiond.operations WHERE id='{op}'")
    assert observed==marker+':true', 'CNF-359: payload purge must retain the exact acknowledged marker'


def dropped_reply(w,t):
    w.provider_control(mode='drop_reply')
    op,marker=admit_before_order(w,t,w.create_body(t),'dropped-reply-create')
    w.wait_status(op,'needs_reconciliation')
    assert_purged_order_marker(w,op,marker)
    view=w.request('GET','/v1/operations/'+op,tenant=t)
    assert view['retryable'] is False and view['error']['retryable'] is False
    assert w.h.sql(f"SELECT reserved_sats||':'||state FROM provisiond.commitments WHERE operation_id='{op}'")=='43:open'
    assert w.h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='0'
    before=[e for e in w.external()['events'] if e.get('command')==op]
    assert [e['stage'] for e in before if e.get('path')=='/order']==['request_received','accepted','resource_created','reply_dropped']
    w.stop_engine();w.start_engine()
    replay=w.request('POST','/v1/machines',w.create_body(t),t,'dropped-reply-create',status=202)
    assert replay['id']==op and replay['status']=='needs_reconciliation'
    assert len([e for e in w.external()['events'] if e.get('command')==op and e['stage']=='accepted'])==1
    w.provider_control(mode='normal')
    w.h.event('dropped_reply_observed',operation=op,external_acceptance=True,external_resource=True,response_returned=False,effects_survived_restart=True,second_purchase=False,automatic_reconciliation='not run')
    w.h.results.append(dict(test='W4-dropped-reply',result='pass',limits='automatic reconciliation not run'))
    if w.case=='w4_drop_reply':
        body=w.create_body(t)
        settled,settled_marker=admit_before_order(w,t,body,'settled-order-marker')
        w.wait_status(settled,'succeeded')
        w.stop_engine()
        assert_purged_order_marker(w,settled,settled_marker)
        w.h.results.append(dict(test='CNF-359-order-marker-survives-purge',result='pass'))
        # CNF-259 / API-38: the live receipt can compare only the retained
        # fingerprint because this operation has already purged its request.
        target=f'/v1/operations/{settled}'
        expected=w.request('GET',target,tenant=t)
        key='settled-order-marker'
        receipt=f"SELECT fingerprint FROM provisiond.idempotency_records WHERE scope_id='{t['tenant_id']}' AND key='{key}'"
        ids=f"SELECT id FROM provisiond.operations WHERE tenant_id='{t['tenant_id']}' ORDER BY id"
        before=w.h.sql(receipt),w.h.sql(ids)
        assert before[0], 'CNF-259: the terminal create must retain its fingerprint'
        assert w.request('POST','/v1/machines',body,t,key,status=202)==expected, 'CNF-259: byte-equivalent create must return its retained result'
        canonical=json.dumps(dict(reversed(list(body.items()))),indent=2).encode()
        assert w.request('POST','/v1/machines',tenant=t,key=key,raw=canonical,status=202)==expected, 'CNF-259: canonical replay must survive payload purge'
        conflict=w.request('POST','/v1/machines',dict(body,hostname='changed-hostname'),t,key,status=409)['error']
        assert conflict['details'].get('reason')=='idempotency_mismatch' and (w.h.sql(receipt),w.h.sql(ids))==before, 'CNF-259: changed create must leave the fingerprint and rows intact'
        w.h.results.append(dict(test='CNF-259-settled-create-receipt',result='pass'))
        from w4_publication import accepted_identifiers
        accepted_identifiers(w,only_throttle=True)


def admission_process_death(w):
    """CNF-96 / LDG-11 / STO-23: kill the API after the commitment insert."""
    h=w.h
    t=w.enrol();w.fund(t,'admission-process-death')
    tenant=t['tenant_id']
    body=w.create_body(t)
    key='admission-killed-after-reserve'
    counts=f"""SELECT (SELECT count(*) FROM provisiond.commitments WHERE tenant_id='{tenant}')||':'||
        (SELECT count(*) FROM provisiond.operations WHERE tenant_id='{tenant}')||':'||
        (SELECT count(*) FROM provisiond.idempotency_records WHERE scope_id='{tenant}' AND key='{key}')"""
    gate=h.proxy.arm('INSERT INTO provisiond.commitments(tenant_id,operation_id','execute_reply')
    trace_start=len(h.events)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        request=pool.submit(http,h.ports[4],'POST','/v1/machines',body,t['spending_token'],key)
        try:
            pid=gate.wait()['pid']
            assert h.sql(counts)=='0:0:0', 'CNF-96: the insert must be uncommitted when the process is killed'
            assert not any(e['event']=='bytes_transmitted' and e.get('session')==pid and
                           e.get('query','').startswith('INSERT INTO provisiond.operations')
                           for e in h.events[trace_start:]), 'CNF-96: the operation insert must not have started'
            w.api.kill()
            assert w.api.wait(timeout=5)<0, 'CNF-96: the API must die before reaching the operation write'
        finally:
            gate.release()
        try:
            request.result(timeout=8)
        except ConnectionError:
            pass
        else:
            raise AssertionError('CNF-96: the killed API must not return a create response')
    eventually(lambda:h.sql(f"SELECT count(*) FROM pg_stat_activity WHERE pid={pid}")=='0')
    assert h.sql(counts)=='0:0:0', 'CNF-96: process death must roll back both records and the receipt'
    w.restart_api()
    answer=w.request('POST','/v1/machines',body,t,key,status=202)
    assert h.sql(counts)=='1:1:1' and answer['status']=='queued', 'CNF-96: the same create after restart must write the pair once'
    h.event('admission_process_death_observed',commitment_insert_reply_held=True,
            api_process_killed=True,session_closed=True,rows_after_death='0:0:0',rows_after_retry='1:1:1')
    h.results.append(dict(test='CNF-96-admission-atomic-after-process-death',result='pass'))


def overload(w,t):
    # CNF-299: a new key plus lost first reply -> refused old-key resend -> same operation.
    from w4_regressions import funded
    w.stop_engine();t=funded(w,'overload-isolated');body=w.create_body(t)
    http(w.h.ports[6],'POST','/control',{'clear':True})
    hold=w.control/'hold-funding';hold.touch();eventually(lambda:w.events('api','funding_held'))
    gate=w.h.proxy.arm('store COMMIT','commit_reply')
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        pending=pool.submit(http,w.h.ports[4],'POST','/v1/machines',body,t['spending_token'],'overload-old-key')
        connection=gate.wait()
        op=w.h.sql(f"SELECT resource_id FROM provisiond.idempotency_records WHERE scope_id='{t['tenant_id']}' AND key='overload-old-key'")
        assert op and w.status(op)=='queued'
        marker='overload-never-used';digest=hashlib.sha256(marker.encode()).hexdigest()
        before=len([e for e in w.events('api','http_business_begin') if e.get('key_digest')==digest])
        mutations=len([e for e in w.external()['events'] if e['stage']=='accepted'])
        transmitted_begins=lambda:sum(e['event']=='bytes_transmitted' and e.get('query','').startswith('BEGIN') for e in w.h.events)
        new_begin_before=transmitted_begins()
        refusal=w.request('POST','/v1/deposits',{'amount_sats':62},t,marker,status=503)
        assert refusal['error']['kind']=='overloaded' and refusal['error']['retryable'] and refusal['error']['details']['retry_after_ms']==250
        after=len([e for e in w.events('api','http_business_begin') if e.get('key_digest')==digest])
        new_begin_after=transmitted_begins()
        w.h.event('defect_overload_entry_observed',business_entries=after-before)
        assert before==after==0 and new_begin_before==new_begin_after,'overload must precede request business BEGIN'
        assert w.h.sql(f"SELECT count(*) FROM provisiond.idempotency_records WHERE scope_id='{t['tenant_id']}' AND key='{marker}'")=='0'
        # pvr-jehj, SEC-32 (D-83): an identified create that obtains no write checkout is refused
        # overloaded before its write starts, and recorded, as is the deposit refused the same way.
        created=w.request('POST','/v1/machines',body,t,'overload-audit-create',status=503)
        assert created['error']['kind']=='overloaded'
        audited(w,created['correlation_id'],principal=t['tenant_id'],tenant=t['tenant_id'],credential='spending',verb='create',
            outcome='refused',error_kind='overloaded',operation_id=None,operation_kind='create',machine_id=None)
        audited(w,refusal['correlation_id'],verb='deposit',outcome='refused',error_kind='overloaded')
        w.request('GET','/v1/balance',tenant=t) # separately unexhausted read budget
        w.h.proxy.close_connection(connection,'lost_http_commit_reply');gate.release()
        failed_status,failed,_=pending.result(timeout=8)
        assert failed_status==500 and failed['error']['kind']=='internal'
        w.h.event('old_key_first_reply_lost',operation=op,observed_http_status=failed_status)
        # Saturate the read checkout used by authentication/receipt discovery only
        # after the first caller has observed its lost acknowledgement.
        read_gate=w.h.proxy.arm(BALANCE_READ,'reply')
        reading=pool.submit(http,w.h.ports[4],'GET','/v1/balance',None,t['spending_token'])
        read_gate.wait()
        snapshot_sql=f"SELECT jsonb_build_object('operations',(SELECT count(*) FROM provisiond.operations WHERE tenant_id='{t['tenant_id']}'),'commitments',(SELECT count(*) FROM provisiond.commitments WHERE tenant_id='{t['tenant_id']}'),'receipts',(SELECT count(*) FROM provisiond.idempotency_records WHERE scope_id='{t['tenant_id']}'),'reserved',(SELECT sum(reserved_sats) FROM provisiond.commitments WHERE tenant_id='{t['tenant_id']}'),'money',(SELECT sum(amount_sats) FROM provisiond.ledger_entries WHERE tenant_id='{t['tenant_id']}'))::text"
        snapshot=w.h.sql(snapshot_sql);begins=len(w.events('api','http_business_begin'));old_begin_before=transmitted_begins()
        refusal=w.request('POST','/v1/machines',body,t,'overload-old-key',status=503)
        assert refusal['error']['kind']=='overloaded' and refusal['error']['details']['retry_after_ms']==250
        old_begin_after=transmitted_begins()
        assert len(w.events('api','http_business_begin'))==begins and w.h.sql(snapshot_sql)==snapshot and old_begin_after==old_begin_before
        assert len([e for e in w.external()['events'] if e['stage']=='accepted'])==mutations
        # No read checkout was left to check the token: the caller was never identified (D-83).
        unaudited(w,refusal['correlation_id'])
        read_gate.release();assert reading.result(timeout=8)[0]==200
    old=w.request('POST','/v1/machines',body,t,'overload-old-key',status=202)
    assert old['id']==op
    w.request('POST','/v1/deposits',{'amount_sats':62},t,marker)
    # pvr-jehj, SEC-32 (D-83): the old key's create whose reply was lost after its COMMIT was sent is
    # uncertain, never refused; its later answer from the stored record is replayed, never accepted.
    rows=[e for e in w.events('api','customer_audit') if e.get('principal')==t['tenant_id']]
    for e in rows:audited(w,e['correlation_id'],tenant=t['tenant_id'],credential='spending')
    assert [(e['verb'],e['outcome'],e['status'],e['error_kind'],e['operation_id']) for e in rows]==[
        ('deposit','succeeded',200,None,None),('deposit','refused',503,'overloaded',None),('create','refused',503,'overloaded',None),
        ('create','uncertain',500,'internal',op),('create','replayed',202,None,op),('deposit','succeeded',200,None,None)],rows
    assert failed['correlation_id']==rows[3]['correlation_id']
    assert w.h.sql(f"SELECT count(*) FROM provisiond.operations WHERE tenant_id='{t['tenant_id']}'")=='1'
    assert w.h.sql(f"SELECT count(*) FROM provisiond.idempotency_records WHERE scope_id='{t['tenant_id']}' AND key='overload-old-key'")=='1'
    hold.unlink()
    w.h.event('http_overload_observed',actual_sent_commit_held=True,new_key_business_begin=False,new_receipt=False,separate_read_budget=True,old_first_reply_lost_before_refusal=True,old_refused_before_business_begin=True,old_receipt_recovered=True,operation=op,provider_mutations=0,new_key_actual_begin_counts=[new_begin_before,new_begin_after],old_key_actual_begin_counts=[old_begin_before,old_begin_after])
    w.h.results.append(dict(test='W4-overload-new-and-lost-reply-old-key',result='pass'))


def worker_refusals(w,t):
    # OPS-43: first-refusal order is observed at real driver entries, not a mock return.
    h=w.h;w.stop_engine();account=t['account'];original=dict(w.descriptor,account=account)
    cases=[('account_first',1,'conflict','state'),('tenant',1,'conflict','tenant_suspended'),
        ('channel',2,'rate_limited',None),('caller',3,'invalid_request',None),('record',3,'conflict','incomplete_record'),
        ('ordering_capability',3,'unsupported',None),('listing_capability',4,'unsupported',None),
        ('absent',5,'invalid_request','offer_not_sellable'),('kind',5,'invalid_request','offer_not_sellable'),
        ('unsellable',5,'invalid_request','offer_not_sellable'),('native_price',6,'conflict','price_moved'),
        ('driver_caller',7,'invalid_request',None),('driver_system',7,'internal',None)]
    for name,last,kind,reason in cases:
        body=w.create_body(t)
        if name=='driver_caller':body['provider_options']={'location':'bad'}
        op=w.request('POST','/v1/machines',body,t,'worker-refusal-'+name,status=202)['id']
        descriptor=dict(original);current=dict(w.offer)
        if name=='account_first':h.sql(f"UPDATE provisiond.provider_account_status SET status='account_unreachable' WHERE provider_account='{account}'")
        if name in ['account_first','tenant']:h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{t['tenant_id']}'")
        if name=='channel':h.sql(f"INSERT INTO provisiond.channel_closures VALUES('{account}','orders',clock_timestamp()+interval '1 hour')");current['sellable']=False
        if name=='caller':h.sql(f"UPDATE provisiond.operations SET request=jsonb_set(request,'{{acknowledge_purchase}}','false') WHERE id='{op}'")
        if name=='record':h.sql(f"UPDATE provisiond.operations SET request_summary=request_summary #- '{{offer,machine_kind}}' WHERE id='{op}'")
        if name=='ordering_capability':descriptor['capabilities']=['list_offers','delete_machine']
        if name=='listing_capability':descriptor['capabilities']=['provision_virtual','delete_machine']
        if name=='kind':current['kind']='bare_metal'
        if name=='unsellable':current['sellable']=False
        if name=='native_price':current['setup_fee']='0.03'
        if name=='driver_system':descriptor['max_correlator_bytes']=1
        h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(descriptor),account))
        w.provider_control(offers={account:[] if name=='absent' else [current]})
        w.start_engine();w.wait_status(op,'failed');w.stop_engine()
        view=w.request('GET','/v1/operations/'+op,tenant=t)
        assert view['error']['kind']==kind,(name,view)
        if name=='account_first':w.operation_reads(t,op,'conflict',True,{'reason':'state'})
        if reason:assert view['error']['details']['reason']==reason,(name,view)
        assert 'refusals' not in view['error']['details']
        assert h.sql(f"SELECT reserved_sats||':'||state FROM provisiond.commitments WHERE operation_id='{op}'")=='0:closed'
        assert h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='0'
        steps=[e['step'] for e in w.events('engine','dispatch_step') if e['operation']==op]
        assert steps==list(range(1,last+1)),(name,steps)
        requests=[e for e in w.external()['events'] if e.get('command')==op and e['stage']=='request_received']
        assert [e['path'] for e in requests]==([] if last<5 else ['/offers']),(name,requests)
        h.event('worker_first_refusal_observed',case=name,steps=steps,error_kind=kind,external_requests=[e['path'] for e in requests])
        h.sql(f"UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account='{account}'")
        h.sql(f"UPDATE provisiond.tenants SET status='active' WHERE id='{t['tenant_id']}'")
        h.sql('DELETE FROM provisiond.channel_closures')
        h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(original),account))
        w.provider_control(offers={account:[w.offer]})
    # An exchange-only move changes future runway, never the accepted native price.
    op=w.request('POST','/v1/machines',w.create_body(t),t,'rate-only-create',status=202)['id']
    moved=dict(w.rate,rate_num=100);h.sql("UPDATE provisiond.rates SET value='%s' WHERE currency='USD'"%json.dumps(moved))
    w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    assert h.sql(f"SELECT sum(-amount_sats) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='31'
    h.sql("UPDATE provisiond.rates SET value='%s' WHERE currency='USD'"%json.dumps(w.rate))
    # Zero first-unit obligation still copies positive billing seconds and seeds at now.
    zero=dict(w.offer,recurring_price='0.00')
    h.sql("UPDATE provisiond.offer_listings SET offers='%s',read_at=clock_timestamp() WHERE provider_account='%s'"%(json.dumps([zero]),account))
    w.provider_control(offers={account:[zero]})
    op=w.request('POST','/v1/machines',w.create_body(t),t,'zero-unit-create',status=202)['id']
    w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    copied=h.sql(f"SELECT m.billing_unit_seconds||':'||(m.first_unit_debit_id IS NULL)||':'||(m.meter_seed_at=m.created_at AND m.state_observed_at<=m.created_at AND EXISTS(SELECT 1 FROM provisiond.meter_totals mt WHERE mt.subject_id=m.id AND mt.high_water_mark=m.meter_seed_at)) FROM provisiond.machines m JOIN provisiond.operations o ON o.machine_id=m.id WHERE o.id='{op}'")
    assert copied=='3600:true:true','zero first unit must retain billing duration without a debit'
    h.event('zero_unit_observed',billing_seconds=3600,unit_debit=False,seed_at_creation=True,high_water_matches_seed=True)
    h.sql("UPDATE provisiond.offer_listings SET offers='%s',read_at=clock_timestamp() WHERE provider_account='%s'"%(json.dumps([w.offer]),account))
    w.provider_control(offers={account:[w.offer]})
    h.results.append(dict(test='W4-worker-first-refusals-and-zero-unit',result='pass',cases=len(cases)))


# OPS-43 step 8: identify the licence write independently of the SET layout.
ORDER_LICENCE_WRITE = "correlator_kind=COALESCE(correlator_kind,'operation_uuid')"


def licensing(w,t):
    h=w.h;w.stop_engine()
    op=w.request('POST','/v1/machines',w.create_body(t),t,'licensing-ack-test',status=202)['id']
    gate=h.proxy.arm(ORDER_LICENCE_WRITE,'send')
    w.start_engine();connection=gate.wait()
    reply=h.proxy.arm('store COMMIT','commit_reply',session=connection['pid']);gate.release();reply.wait()
    assert h.sql(f"SELECT about_to_order_at IS NOT NULL FROM provisiond.operations WHERE id='{op}'")=='t'
    marker=h.sql(f"SELECT correlator_value||':'||about_to_order_at||':'||revision FROM provisiond.operations WHERE id='{op}'")
    h.event('defect_ack_boundary_observed',operation=op,mutation_before_ack=bool([e for e in w.external()['events'] if e.get('command')==op and e.get('path') in ['/keys','/order']]))
    assert not [e for e in w.external()['events'] if e.get('command')==op and e.get('path') in ['/keys','/order']],'step 8 must be acknowledged before provider mutation'
    # Lose only acknowledgement. Whole-transaction repeat must preserve the committed marker.
    h.proxy.close_connection(connection,'lost_step8_acknowledgement');reply.release()
    w.wait_status(op,'succeeded');w.stop_engine()
    assert h.sql(f"SELECT correlator_value||':'||about_to_order_at||':'||(revision-1) FROM provisiond.operations WHERE id='{op}'")==marker
    assert len([e for e in w.external()['events'] if e.get('command')==op and e['stage']=='accepted'])==1
    assert w.events('engine','whole_transaction_retry')
    h.event('step8_acknowledgement_observed',operation=op,markers_durable_before_ack=True,mutation_before_ack=False,whole_repeat_preserved_marker=True,orders=1)
    h.results.append(dict(test='W4-step8-acknowledgement',result='pass'))


def settlement_loss(w,t):
    h=w.h;w.stop_engine();w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]})
    op=w.request('POST','/v1/machines',w.create_body(t),t,'settlement-reply-loss',status=202)['id']
    statement=h.proxy.arm('SET status=$3,result=','send');w.start_engine();connection=statement.wait()
    reply=h.proxy.arm('store COMMIT','commit_reply',session=connection['pid']);statement.release();reply.wait()
    assert w.status(op)=='succeeded'
    before=h.sql(f"SELECT o.revision||':'||o.machine_id||':'||c.reserved_sats||':'||(SELECT count(*) FROM provisiond.ledger_entries WHERE operation_id=o.id) FROM provisiond.operations o JOIN provisiond.commitments c ON c.id=o.commitment_id WHERE o.id='{op}'")
    calls=len([e for e in w.external()['events'] if e.get('command')==op])
    h.proxy.close_connection(connection,'lost_verified_settlement_reply');reply.release()
    eventually(lambda:any(e.get('operation')==op for e in w.events('engine','settlement_finished')))
    w.stop_engine()
    after=h.sql(f"SELECT o.revision||':'||o.machine_id||':'||c.reserved_sats||':'||(SELECT count(*) FROM provisiond.ledger_entries WHERE operation_id=o.id) FROM provisiond.operations o JOIN provisiond.commitments c ON c.id=o.commitment_id WHERE o.id='{op}'")
    assert before==after and calls==len([e for e in w.external()['events'] if e.get('command')==op])
    h.event('verified_settlement_reply_loss_observed',operation=op,machine_money_revision_stable=True,provider_calls_repeated=False)
    h.results.append(dict(test='W4-verified-settlement-reply-loss',result='pass'))


def destinations(w,t,deposit):
    h=w.h;hold=w.control/'hold-funding';hold.touch();eventually(lambda:w.events('api','funding_held'))
    for suffix in ['new','read','replay']:
        # Every selected destination is read before sampling a new flush target.
        gate=h.proxy.arm('store post_read target','reply')
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            if suffix=='read':future=pool.submit(w.request,'GET','/v1/deposits/'+deposit['id'],None,t)
            else:future=pool.submit(w.request,'POST','/v1/deposits',{'amount_sats':63},t,'postread-key-test')
            c=gate.wait();pid=c['pid']
            assert any(e.get('session')==pid for e in w.events('api','destination_read'))
            assert not future.done()
            # Discard the selected value on loss of this exact physical session.
            h.proxy.close_connection(c,'lost_http_postread_session');gate.release()
            result=future.result(timeout=8)
            assert result['id']
            assert any(e.get('attempt')==2 and e.get('session')!=pid for e in w.events('api','destination_exposed'))
        h.event('http_destination_check_observed',path=suffix,held_after_read=True,response_withheld=True,lost_session_repeated_entire_read=True)
    hold.unlink();h.results.append(dict(test='W4-HTTP-destination-checks',result='pass',arms=['new','read','replay']))


def payment_atomic(w):
    t=w.enrol();deposit=w.request('POST','/v1/deposits',{'amount_sats':60},t,'atomic-rail-credit')
    payment_hash=w.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
    w.settlement(dict(rail='lightning',destination=deposit['lightning']['invoice'],payment_hash=payment_hash,amount_sats=60,settled=True,preimage_known=True,settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())))
    eventually(lambda:any(e.get('deposit')==deposit['id'] for e in w.events('api','rail_credit_acknowledged')))
    counts=w.h.sql(f"SELECT (SELECT count(*) FROM provisiond.payments WHERE deposit_id='{deposit['id']}')||':'||(SELECT count(*) FROM provisiond.ledger_entries WHERE deposit_id='{deposit['id']}')")
    w.h.event('w4_payment_atomicity_observed',counts=counts,adapter_acknowledged=True)
    assert counts=='1:1','rail payment and credit must be atomic'
    w.h.results.append(dict(test='W4-payment-atomicity',result='pass'))


def licensing_guards_and_crash(w,t):
    from w4_preflight import snapshot
    h=w.h;account=t['account'];w.stop_engine();w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]})
    for target in ['account','tenant']:
        op=w.request('POST','/v1/machines',w.create_body(t),t,'contended-guard-'+target,status=202)['id']
        hold=w.control/'hold-step-8';hold.touch();w.start_engine()
        eventually(lambda:any(e.get('operation')==op and e['step']==8 for e in w.events('engine','dispatch_step_held')))
        log=(h.root/('row-holder-'+target+'.stdout')).open('w');err=(h.root/('row-holder-'+target+'.stderr')).open('w')
        p=subprocess.Popen(['psql','-XAt','-v','ON_ERROR_STOP=1','-h','127.0.0.1','-p',str(h.ports[0]),'-U','administrator','-d','postgres'],stdin=subprocess.PIPE,stdout=log,stderr=err,text=True,env=h.env)
        log.close();err.close();h.extra.append(p)
        update=f"UPDATE provisiond.provider_account_status SET status='account_unreachable' WHERE provider_account='{account}'" if target=='account' else f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{t['tenant_id']}'"
        p.stdin.write('BEGIN; '+update+'; SELECT 9812;\n');p.stdin.flush()
        eventually(lambda:'9812' in (h.root/('row-holder-'+target+'.stdout')).read_text())
        hold.unlink()
        eventually(lambda:int(h.sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock' AND (query LIKE 'SELECT status FROM provisiond.provider_account_status%' OR query LIKE 'UPDATE provisiond.tenants SET status=status%')"))>=1)
        assert not [e for e in w.external()['events'] if e.get('command')==op and e.get('path') in ['/keys','/order']]
        p.stdin.write('COMMIT;\n');p.stdin.close();assert p.wait(timeout=5)==0
        w.wait_status(op,'failed');w.stop_engine()
        assert h.sql(f"SELECT about_to_order_at IS NULL AND correlator_value IS NULL FROM provisiond.operations WHERE id='{op}'")=='t'
        assert h.sql(f"SELECT reserved_sats||':'||state FROM provisiond.commitments WHERE operation_id='{op}'")=='0:closed'
        h.sql(f"UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account='{account}'")
        h.sql(f"UPDATE provisiond.tenants SET status='active' WHERE id='{t['tenant_id']}'")
        h.event('step8_contended_guard_observed',target_type=target,wait_event='Lock',marker_rolled_back=True,mutation=False)
    for mode,step in [('worker_failure',9),('crash_null',8),('crash_set',9)]:
        # OPS-11/15, WIR-9b/API-51: an actual interrupted marked create
        # retains uncertainty/reserve and must never advise another purchase.
        op=w.request('POST','/v1/machines',w.create_body(t),t,'worker-crash-'+mode,status=202)['id']
        if mode=='worker_failure':
            failure=w.control/'fail-step-9';failure.touch();w.start_engine();w.wait_status(op,'failed');w.stop_engine();failure.unlink()
            assert h.sql(f"SELECT about_to_order_at IS NOT NULL FROM provisiond.operations WHERE id='{op}'")=='t'
        else:
            hold=w.control/f'hold-step-{step}';hold.touch();w.start_engine()
            eventually(lambda:any(e.get('operation')==op and e['step']==step for e in w.events('engine','dispatch_step_held')))
            before=snapshot(w,op)
            assert before['status']=='running' and before['error'] is None and before['reserved']==43
            assert (before['marker'] is not None)==(mode=='crash_set')
            licensed=[e for e in w.events('engine','dispatch_license_acknowledged') if e.get('operation')==op]
            assert bool(licensed)==(mode=='crash_set')
            interrupted=w.engine;w.stop_engine()
            assert interrupted.returncode==-15
            assert snapshot(w,op)==before,'crash must leave the running claim unclassified'
            h.event('marked_create_interrupted',operation=op,mode=mode,step=step,state=before,
                    license_acknowledged=bool(licensed),process_exit_status=interrupted.returncode)
            hold.unlink();restarted=w.start_engine()
            w.wait_status(op,'failed' if mode=='crash_null' else 'needs_reconciliation')
            completed=[json.loads(line) for line in restarted.log.read_text().splitlines() if line.startswith('{')]
            assert any(e.get('event')=='restart_pass_complete' and e['running_found']==1 for e in completed)
            w.stop_engine()
            h.event('interrupted_create_restart_completed',operation=op,mode=mode,state=snapshot(w,op),
                    restart_pass_count=1,restarted_pid=restarted.pid)
        state=snapshot(w,op)
        assert state['machine'] is None
        if mode=='crash_set':
            assert state['status']=='needs_reconciliation' and state['reserved']==43 and state['closed'] is None
            assert state['marker']==before['marker'] and state['claim']==before['claim']
        else:
            assert state['status']=='failed' and state['reserved']==0 and state['closed']
        assert h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='0'
        assert not [e for e in w.external()['events'] if e.get('command')==op and e.get('path') in ['/keys','/order']]
        h.event('worker_crash_distinction_observed',mode=mode,state=w.status(op),step=step,provider_mutation=False)
        view=w.operation_reads(t,op,'network' if mode=='worker_failure' else 'internal',mode!='crash_set',{'accepted':None} if mode=='worker_failure' else {})
        assert state['error']==view['error'],'HTTP must retain the stored generated error'
    h.results.append(dict(test='W4-step8-row-contention-and-crash',result='pass'))


def admission_refusals(w,t):
    h=w.h;w.stop_engine();account=t['account'];key='collected-tail-key';body=w.create_body(t)
    h.sql(f"UPDATE provisiond.provider_account_status SET status='account_unreachable' WHERE provider_account='{account}'")
    unsellable=dict(w.offer,sellable=False)
    h.sql("UPDATE provisiond.offer_listings SET offers='%s' WHERE provider_account='%s'"%(json.dumps([unsellable]),account))
    h.sql(f"INSERT INTO provisiond.channel_closures VALUES('{account}','orders',clock_timestamp()+interval '1 hour')")
    h.sql('UPDATE provisiond.funding_health SET solvency_halt=true');h.sql('UPDATE provisiond.rates SET available=false')
    refused=w.request('POST','/v1/machines',body,t,key,status=409)['error']
    assert [e['kind'] for e in refused['details']['refusals']]==['conflict','invalid_request','rate_limited','halted','halted']
    assert refused['retryable'] is False and 'retry_after_ms' not in refused['details']
    assert refused['details']['not_checked']==[{'check':c,'because':b} for c in ['commitment_cap','balance'] for b in ['provider_account_not_healthy','offer_not_sellable','rate_unavailable']]
    assert all('required_sats' not in e['details'] for e in refused['details']['refusals'])
    assert h.sql(f"SELECT count(*) FROM provisiond.idempotency_records WHERE scope_id='{t['tenant_id']}' AND key='{key}'")=='0'
    h.sql(f"UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account='{account}'")
    h.sql("UPDATE provisiond.offer_listings SET offers='%s',read_at=clock_timestamp()-interval '2 hours' WHERE provider_account='%s'"%(json.dumps([w.offer]),account))
    h.sql('DELETE FROM provisiond.channel_closures');h.sql('UPDATE provisiond.funding_health SET solvency_halt=false');h.sql('UPDATE provisiond.rates SET available=true')
    assert w.request('POST','/v1/machines',body,t,key,status=502)['error']['kind']=='provider'
    h.sql(f"UPDATE provisiond.offer_listings SET read_at=clock_timestamp() WHERE provider_account='{account}'")
    op=w.request('POST','/v1/machines',body,t,key,status=202)['id']
    assert h.sql(f"SELECT count(*) FROM provisiond.idempotency_records WHERE scope_id='{t['tenant_id']}' AND key='{key}'")=='1'
    w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]});w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    # Collections are principal scoped, and every supplied predicate intersects.
    assert w.request('GET','/v1/operations?terminal=false&status=succeeded',tenant=t)['operations']==[]
    rows=w.request('GET','/v1/operations?limit=0',tenant=t);assert len(rows['operations'])==1
    w.request('GET','/v1/operations?limit=nope',tenant=t,status=400)
    h.event('rich_admission_refusal_observed',ordered_refusals=5,not_checked_reasons=6,no_refusal_receipt=True,stale_listing_refused=True,same_key_after_clear=True)
    h.results.append(dict(test='W4-rich-admission-tail',result='pass'))


def accepted_verification_error(w):
    from w4_publication import accepted_identifiers
    accepted_identifiers(w)


def temporary_keys(w):
    w.stop_engine();t=w.enrol();w.fund(t,'temporary-keys');h=w.h;account=t['account']
    d=dict(w.descriptor,account=account,temporary_keys=True)
    h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(d),account))
    w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]})
    for mode in ['reject_order','duplicate_key','normal','drop_key_reply']:
        w.provider_control(mode=mode)
        op=w.request('POST','/v1/machines',w.create_body(t),t,'temporary-key-'+mode,status=202)['id']
        w.start_engine();w.wait_status(op,'succeeded' if mode=='normal' else 'needs_reconciliation' if mode=='drop_key_reply' else 'failed');w.stop_engine()
        records=[e for e in w.external()['events'] if e.get('command')==op]
        paths=[e['path'] for e in records if e['stage']=='request_received']
        assert paths[0]=='/offers' and paths[1]=='/keys'
        if mode=='reject_order':assert paths==['/offers','/keys','/order','/keys/delete'] and not any(k['operation']==op for k in w.external()['keys'].values())
        if mode=='duplicate_key':assert paths==['/offers','/keys'] and not [e for e in records if e['stage']=='key_deleted']
        if mode=='normal':assert paths[:3]==['/offers','/keys','/order'] and [k['operation'] for k in w.external()['keys'].values()].count(op)==1
        if mode=='drop_key_reply':assert paths==['/offers','/keys'] and any(k['operation']==op for k in w.external()['keys'].values()) and not [e for e in records if e['stage']=='key_deleted']
        h.event('temporary_key_observed',mode=mode,operation=op,requests=paths,owns_only_acknowledged_registration=True,sweep_cleanup='not run')
    h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(dict(w.descriptor,account=account)),account))
    w.provider_control(mode='normal')
    h.results.append(dict(test='W4-temporary-key-ownership',result='pass',limits='settled-key sweep cleanup not run'))


def concurrency_and_resource(w):
    h=w.h;w.stop_engine();w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]})
    t=w.enrol();w.fund(t,'concurrent-balance');body=w.create_body(t)
    # PRV-36: an earlier order's slow reply widens the visibility window that each create reserves for.
    widened=int(h.sql(f"SELECT greatest(0,ceil(COALESCE(max(extract(epoch FROM o.observed_at-o.dispatched_at)),0))-{w.descriptor['visibility_seconds']})::bigint FROM provisiond.provider_observations o WHERE provider_account='{t['account']}'"))
    body['runway_seconds']=16000-widened
    tenant=t['tenant_id']
    # Each listener has one write checkout. Give the contender its own pool
    # so it can reach PostgreSQL while the first transaction is held.
    contender_port=h.ports[8]
    h.release_port(contender_port)
    contender=w.start('api',dict(PROVISIOND_API_LISTEN=f'{LOOPBACK}:{contender_port}',
        PROVISIOND_RAIL_SIMULATOR=f'{LOOPBACK}:{h.ports[6]}',
        PROVISIOND_LOCAL_PARAMETERS=str(w.parameters),PROVISIOND_TEST_CONTROL=str(w.control)))
    eventually(lambda:'api_listening' in contender.log.read_text() or contender.poll() is not None)
    assert contender.poll() is None, 'CNF-163: contender listener must start before holding the first create'
    # CNF-163 / LDG-35 / STO-27: hold the first insert's reply before COMMIT.
    gate=h.proxy.arm('INSERT INTO provisiond.commitments(tenant_id,operation_id', 'execute_reply')
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(http,h.ports[4],'POST','/v1/machines',body,t['spending_token'],'balance-race-0')
        try:
            pid=gate.wait()['pid']
            second=pool.submit(http,contender_port,'POST','/v1/machines',body,t['spending_token'],'balance-race-1')
            waiting=eventually(lambda:h.sql(f"""
                SELECT wait_event='advisory' AND query LIKE '%LDG-35%' AND EXISTS (
                    SELECT 1 FROM pg_locks WHERE pid=a.pid AND locktype='advisory'
                      AND classid=1347572814 AND objid=hashtext('{tenant}')::oid
                      AND objsubid=2 AND NOT granted
                )
                FROM pg_stat_activity a
                WHERE wait_event_type='Lock' AND {pid}=ANY(pg_blocking_pids(a.pid))
            """),seconds=1)
            assert waiting=='t', "CNF-163: second create must wait on the first create's tenant lock"
            assert not first.done() and not second.done(), 'CNF-163: both creates must be in flight at the lock witness'
            h.event('concurrent_create_tenant_lock_observed', first_insert_reply_held=True,
                    second_waiting_on_same_tenant=True, first_backend=pid)
        finally:
            gate.release()
        admitted,refused=first.result(timeout=8),second.result(timeout=8)
    contender.terminate()
    contender.wait(timeout=5)
    h.reserve_port(contender_port)
    assert (admitted[0],refused[0])==(202,402), 'CNF-163: first create must succeed and second must be refused'
    op=admitted[1]['id']
    # CNF-163: the losing request must be refused for balance and reserve nothing.
    reserve=h.sql(f"SELECT count(*)||':'||sum(reserved_sats) FROM provisiond.commitments WHERE tenant_id='{tenant}'")
    error=refused[1]['error']
    assert (error['kind'],error['details']['available_sats'],error['details']['required_sats'],reserve)==(
        'insufficient_balance',35,80,'1:80'), 'CNF-163: expect an 80-sat reserve and only 35 sats left for the second create'
    h.results.append(dict(test='W4-single-commitment-under-load',result='pass'))
    # CNF-95: the first 80-sat reserve leaves 35 sats. This shorter runway costs 36 sats.
    requests_before=sum(e['stage']=='request_received' for e in w.external()['events'])
    refused=w.request('POST','/v1/machines',dict(body,runway_seconds=1600-widened),t,'one-satoshi-short',status=402)['error']
    details=refused['details']
    remaining_ops=h.sql(f"SELECT id FROM provisiond.operations WHERE tenant_id='{t['tenant_id']}'")
    requests_after=sum(e['stage']=='request_received' for e in w.external()['events'])
    assert (refused['kind'], details['available_sats'], details['required_sats'], remaining_ops, requests_after)==(
        'insufficient_balance',35,36,op,requests_before), 'CNF-95: one satoshi short must enqueue no operation and send no provider request'
    h.results.append(dict(test='W4-one-satoshi-short',result='pass'))
    if w.case=='w4_concurrent_admission':
        admission_process_death(w)
        return
    w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    # Configure exactly one healthy account, so both new assignments are automatic.
    h.sql("UPDATE provisiond.provider_account_status SET status='account_unreachable' WHERE provider_account='sim-b'")
    a=w.enrol();w.fund(a,'resource-race-a');b=w.enrol();w.fund(b,'resource-race-b')
    assert a['account']==b['account']=='sim-a'
    descriptor=dict(w.descriptor,account='sim-a',offer_is_resource=True)
    h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='sim-a'"%json.dumps(descriptor));w.restart_api()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        requests=[pool.submit(http,h.ports[4],'POST','/v1/machines',w.create_body(tenant),tenant['spending_token'],'resource-race-key') for tenant in [a,b]]
        responses=[f.result(timeout=8) for f in requests]
    assert sorted(r[0] for r in responses)==[202,409],responses
    loser=next(r[1]['error'] for r in responses if r[0]==409)
    assert loser['details']=={'reason':'state'} and loser['retryable'] is False
    assert h.sql("SELECT count(*) FROM provisiond.resource_exclusions WHERE provider_account='sim-a'")=='1'
    op=next(r[1]['id'] for r in responses if r[0]==202);w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    assert h.sql("SELECT count(*) FROM provisiond.resource_exclusions WHERE provider_account='sim-a'")=='0'
    h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='sim-a'"%json.dumps(dict(w.descriptor,account='sim-a')))
    h.sql("UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account='sim-b'");w.restart_api()
    # Cursor identity and every filter are part of the sealed principal-scoped cursor.
    owner=w.request('GET','/v1/operations?limit=1',tenant=a)
    assert all(v['tenant']==a['tenant_id'] for v in owner['operations'])
    h.event('http_concurrent_admission_observed',same_balance_admitted=1,same_balance_refused=1,reserved_sats=80,resource_offer_admitted=1,resource_offer_conflict=1,assignments_automatic=True)
    h.results.append(dict(test='W4-HTTP-concurrent-admission',result='pass'))


def unavailable_activation(w):
    h=w.h;h.sql("UPDATE provisiond.provider_account_status SET status='account_unreachable'")
    t=w.enrol();w.fund(t,'unavailable-activation',assignment=False)
    assert w.request('GET','/v1/enrol/'+t['handle'])=={'status':'active'}
    assert any(e.get('tenant')==t['tenant_id'] for e in w.events('api','activation_without_healthy_assignment'))
    h.sql("UPDATE provisiond.provider_account_status SET status='healthy'")
    assert h.sql(f"SELECT count(*) FROM provisiond.tenant_provider_accounts WHERE tenant_id='{t['tenant_id']}'")=='0'
    h.event('no_healthy_activation_observed',activated=True,assigned=False,monitorable_event=True,later_assignment_sweep='not run')
    h.results.append(dict(test='W4-no-healthy-activation',result='pass',limits='later assignment sweep not run'))


def lost_ack_refusals(w):
    h=w.h;w.stop_engine();t=w.enrol();w.fund(t,'lost-ack-refusal');account=t['account']
    w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]})
    for target in ['account','tenant']:
        op=w.request('POST','/v1/machines',w.create_body(t),t,'lost-ack-refusal-'+target,status=202)['id']
        statement=h.proxy.arm(ORDER_LICENCE_WRITE,'send');w.start_engine();connection=statement.wait()
        reply=h.proxy.arm('store COMMIT','commit_reply',session=connection['pid']);statement.release();reply.wait()
        marker=h.sql(f"SELECT correlator_value||':'||about_to_order_at FROM provisiond.operations WHERE id='{op}'")
        if target=='account':h.sql(f"UPDATE provisiond.provider_account_status SET status='account_unreachable' WHERE provider_account='{account}'")
        else:h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{t['tenant_id']}'")
        h.proxy.close_connection(connection,'lost_step8_ack_then_guard_refusal');reply.release();w.wait_status(op,'failed');w.stop_engine()
        assert h.sql(f"SELECT correlator_value||':'||about_to_order_at FROM provisiond.operations WHERE id='{op}'")==marker
        assert h.sql(f"SELECT reserved_sats||':'||state FROM provisiond.commitments WHERE operation_id='{op}'")=='0:closed'
        assert not [e for e in w.external()['events'] if e.get('command')==op and e.get('path') in ['/keys','/order']]
        error=json.loads(h.sql(f"SELECT error::text FROM provisiond.operations WHERE id='{op}'"))
        assert error['details']['reason']==('state' if target=='account' else 'tenant_suspended')
        h.sql(f"UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account='{account}'")
        h.sql(f"UPDATE provisiond.tenants SET status='active' WHERE id='{t['tenant_id']}'")
        h.event('lost_ack_guard_refusal_observed',target_type=target,operation=op,prior_marker_preserved=True,recorded_failure=True,mutation=False)
    h.results.append(dict(test='W4-lost-step8-ack-guard-refusal',result='pass'))


def ceiling_restart(w):
    h=w.h;t=w.enrol();w.fund(t,'ceiling-restart');w.stop_engine()
    parameters=dict(PARAMETERS,created_limit=1,ceiling_seconds=86400)
    w.restart_api(parameters)
    body=w.create_body(t);op=w.request('POST','/v1/machines',body,t,'ceiling-first-key',status=202)['id']
    assert w.request('POST','/v1/machines',body,t,'ceiling-first-key',status=202)['id']==op
    error=w.request('POST','/v1/machines',body,t,'ceiling-second-key',status=429)['error']
    assert error['kind']=='ceiling_exceeded' and error['details']['ceiling']=='machines_created'
    w.restart_api(parameters)
    assert w.request('POST','/v1/machines',body,t,'ceiling-second-key',status=429)['error']['kind']=='ceiling_exceeded'
    assert h.sql(f"SELECT used FROM provisiond.ceiling_counters WHERE principal='{t['tenant_id']}' AND ceiling='machines_created'")=='1'
    assert h.sql(f"SELECT count(*) FROM provisiond.idempotency_records WHERE scope_id='{t['tenant_id']}' AND key='ceiling-second-key'")=='0'
    w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]});w.start_engine();w.wait_status(op,'succeeded');w.stop_engine();w.restart_api()
    h.event('durable_ceiling_observed',used=1,limit=1,interval_seconds=86400,replays_spend_slot=False,retained_across_restart=True)
    h.results.append(dict(test='W4-durable-ceiling-restart',result='pass'))


def query_leniency(w):
    from w4_regressions import funded
    w.stop_engine();t=funded(w,'query-leniency')
    op=w.request('POST','/v1/machines',w.create_body(t),t,'query-leniency-create',status=202)['id']
    view=w.request('GET','/v1/balance?commitments=true&terminal=false&requested_by=caller',tenant=t)
    w.h.event('query_leniency_observed',commitments=len(view['commitments']),expected_operation=op)
    assert len(view['commitments'])==1,'unknown balance query parameters must not filter commitments'
    assert view['commitments'][0]['operation_id']==op
    code,value,_=http(w.h.ports[4],'GET','/v1/operations?status=queued%2Crunning',token=t['spending_token'])
    w.h.event('decoded_query_observed',encoded_status=code)
    assert code==200,'encoded valid query values must be decoded'
    assert any(v['id']==op for v in value['operations'])
    assert w.request('GET','/v1/operations?%73tatus=succeeded%2Cfailed',tenant=t)['operations']==[]
    assert w.request('GET','/v1/balance?%63ommitments=%74rue',tenant=t)['commitments'][0]['operation_id']==op
    key='raw-target-fingerprint';body=w.create_body(t)
    # A raw target change remains a fingerprint change despite query equivalence.
    w.request('POST','/v1/deposits?ignored=%31',{'amount_sats':10},t,key)
    assert w.request('POST','/v1/deposits?ignored=1',{'amount_sats':10},t,key,status=409)['error']['details']['reason']=='idempotency_mismatch'
    w.h.results.append(dict(test='W4-decoded-query-and-raw-fingerprint',result='pass'))


def admission_field_repetition(w):
    t=w.enrol();w.fund(t,'admission-record-validation')
    op=w.request('POST','/v1/machines',w.create_body(t),t,'admission-record-validation',status=202)['id']
    w.h.sql(f"UPDATE provisiond.operations SET request_summary=jsonb_set(request_summary,'{{offer,accepted_terms,offer,currency}}','null') WHERE id='{op}'")
    w.start_engine();w.wait_status(op,'failed');w.stop_engine()
    error=w.request('GET','/v1/operations/'+op,tenant=t)['error']
    requests=[e['path'] for e in w.external()['events'] if e.get('command')==op and e['stage']=='request_received']
    w.h.event('admission_field_repetition_observed',reason=error['details'].get('reason'),provider_requests=requests)
    assert error['details'].get('reason')=='incomplete_record' and requests==[],'invalid admission fields must fail before List offers'
    w.h.results.append(dict(test='W4-admission-field-repetition',result='pass'))


def token_limits_and_expiry(w):
    """API-34/41/42, LDG-57 and STO-32 across the signup and watch deadlines."""
    h=w.h;w.stop_engine();parameters=dict(PARAMETERS,admission_delay_ms=500)
    w.restart_api(parameters)
    before=len(w.events('api','token_request_held'));issued=len(w.events('api','token_issued'));abandoned=len(w.events('api','token_request_abandoned'))
    count=h.sql('SELECT count(*) FROM provisiond.tenants')
    callers=[socket.create_connection(('127.0.0.1',h.ports[4])) for _ in range(2)]
    for caller in callers:caller.sendall(b'POST /v1/enrol/token HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}')
    eventually(lambda:len(w.events('api','token_request_held'))==before+2)
    refusal=w.request('POST','/v1/enrol/token',{},status=429)
    assert refusal['error']['kind']=='rate_limited'
    for caller in callers:caller.close()
    eventually(lambda:len(w.events('api','token_request_abandoned'))==abandoned+2)
    assert len(w.events('api','token_issued'))==issued and h.sql('SELECT count(*) FROM provisiond.tenants')==count
    pending=int(h.sql("SELECT count(*) FROM provisiond.tenants WHERE status='pending'"))
    w.restart_api(dict(PARAMETERS,pending_limit=pending+1))
    w.enrol();token=w.request('POST','/v1/enrol/token',{})
    assert w.request('POST','/v1/enrol',{'admission_token':token['admission_token']},status=429)['error']['kind']=='rate_limited'
    w.restart_api(dict(PARAMETERS,deposit_seconds=2,finality_seconds=3,tenant_seconds=6))
    t=w.enrol();deposit=w.request('POST','/v1/deposits',{'amount_sats':60},t,'expiry-deposit')
    payment_hash=h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
    instant=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
    w.settlement(dict(rail='lightning',destination=deposit['lightning']['invoice'],payment_hash=payment_hash,amount_sats=60,settled=True,preimage_known=True,settled_at=instant))
    eventually(lambda:h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{deposit['id']}'")=='1')
    eventually(lambda:h.sql(f"SELECT expires_at-clock_timestamp()<interval '2.5 seconds' FROM provisiond.enrolments WHERE tenant_id='{t['tenant_id']}'")=='t')
    assert w.request('POST','/v1/deposits',{'amount_sats':60},t,'closed-signup-window',status=409)['error']['details']['reason']=='signup_window_closed'
    eventually(lambda:h.sql(f"SELECT count(*) FROM provisiond.tenants WHERE id='{t['tenant_id']}'")=='0')
    assert w.request('GET','/v1/enrol/'+t['handle'],status=404)['error']['kind']=='not_found'
    address=deposit['onchain']['address']
    assert h.sql(f"SELECT address='{address}' AND expires_at<=clock_timestamp() FROM provisiond.deposits WHERE id='{deposit['id']}'")=='t'
    late=dict(rail='onchain',destination=address,txid=hashlib.sha256(b'orphan-credit').hexdigest(),
              vout=0,confirmations=2,amount_sats=55,settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
    code,reply,_=w.settlement(late)
    assert code==200 and reply=={'ok':True}
    rail=h.root/'rail'
    late_seq=next(e['sequence'] for e in reversed(trace_events(rail/'effects.jsonl'))
                  if e['stage']=='rail_observation' and e['value']==late)

    def later_polls():
        polls=[e for e in trace_events(rail/'settlement-requests.jsonl') if e['sequence']>late_seq]
        # The second poll starts after the watcher handled the first reply.
        return polls if len(polls)>=2 else None

    polls=eventually(later_polls)
    assert all(e['watch'] is not None and address not in e['watch']['onchain']
               and late_seq not in e['observations'] for e in polls), 'LDG-57/STO-32: ordinary polls must omit the expired payment destination'
    assert h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{deposit['id']}'")=='1'
    assert h.sql(f"SELECT balance_after FROM provisiond.ledger_entries WHERE tenant_id='{t['tenant_id']}' ORDER BY seq DESC LIMIT 1")=='60'
    w.restart_api()
    h.event('enrolment_limits_and_expiry_observed',held_requests_abandoned=2,tokens_left_after_abandonment=0,pending_ceiling_refused=True,closed_signup_refused=True,expired_credentials_removed=True,deposit_binding_retained=True,existing_credit_sats=60,late_observation=late_seq,ordinary_polls=[e['sequence'] for e in polls],ordinary_late_credit=False)
    h.results.append(dict(test='W4-enrolment-limits-TTL-orphan',result='pass'))


def error_redaction(w):
    from w6_continuation import dedicated_account,restore_accounts
    saved=dedicated_account(w,'sim-secret-error')
    t=w.enrol();w.fund(t,'error-redaction');w.provider_control(mode='secret_error')
    op=w.request('POST','/v1/machines',w.create_body(t),t,'redacted-provider-error',status=202)['id']
    w.start_engine();w.wait_status(op,'failed');w.stop_engine()
    stored=w.h.sql(f"SELECT error::text FROM provisiond.operations WHERE id='{op}'")
    rendered=json.dumps(w.request('GET','/v1/operations/'+op,tenant=t))
    leaked='TEST_ONLY_SECRET_MARKER' in stored or 'TEST_ONLY_SECRET_MARKER' in rendered
    w.h.event('provider_error_redaction_observed',operation=op,controlled_marker_leaked=leaked)
    assert not leaked,'provider error secrets must be redacted before persistence'
    assert w.h.sql("SELECT status FROM provisiond.provider_account_status WHERE provider_account='sim-secret-error'")== 'credentials_rejected'
    restore_accounts(w,saved)
    w.provider_control(mode='normal')
    w.h.results.append(dict(test='W4-provider-error-redaction',result='pass'))
    stored_text(w)


def ledger_identifies_nobody(w,*kinds):
    """CNF-102, LDG-21: every text the ledger holds, over the entry kinds named here at least."""
    columns=w.h.sql("SELECT string_agg(column_name,' ' ORDER BY column_name) FROM information_schema.columns WHERE table_schema='provisiond' AND table_name='ledger_entries' AND data_type NOT IN ('uuid','bigint','numeric','timestamp with time zone')")
    assert columns=='billing_period idempotency_key kind native_currency rate_source rounding_rule_version tenant_id',columns
    rows=json.loads(w.h.sql('SELECT jsonb_agg(to_jsonb(l)) FROM provisiond.ledger_entries l'))
    assert {r['kind'] for r in rows}>=set(kinds),{r['kind'] for r in rows}
    known=json.loads(w.h.sql('SELECT jsonb_agg(address)||jsonb_agg(invoice) FROM provisiond.deposits'))
    text=json.dumps(rows)
    assert not [v for v in [*PAYER.values(),*known,'127.0.0.1'] if v in text],'LDG-21'
    shapes=r'payment:(lightning:|onchain:)?[0-9a-f]{64}(:\d+)?|[a-z_]+:[0-9a-f-]{36}|usage:machine:[0-9a-f-]{36}:\d{4}-\d\d:.+|earlier:\d+'  # The last are a case's own rows.
    odd=[r['idempotency_key'] for r in rows if not re.fullmatch(shapes,r['idempotency_key'])]
    assert not odd,odd
    w.h.event('ledger_text_observed',rows=len(rows),kinds=sorted({r['kind'] for r in rows}))


def stored_text(w):
    """CNF-60, CNF-102 and CNF-58 on one create."""
    t=w.enrol();w.fund(t,'stored-text');w.provider_control(offers={'sim-a':[w.offer],'sim-b':[w.offer]})
    body=dict(w.create_body(t),hostname='request-only-marker')
    op=w.request('POST','/v1/machines',body,t,'stored-text',status=202)['id']
    reads=lambda:json.dumps([w.request('GET',path,tenant=t) for path in ('/v1/operations/'+op,'/v1/operations')]+[w.request('POST','/v1/machines',body,t,'stored-text',status=202)])
    assert 'request-only-marker' in w.h.sql(f"SELECT request::text FROM provisiond.operations WHERE id='{op}'")
    queued=reads();w.start_engine();w.wait_status(op,'succeeded');w.stop_engine()
    assert 'request-only-marker' not in queued+reads(),'API-21: the view never holds the stored request'
    ledger_identifies_nobody(w,'topup','setup_fee_debit','first_unit_debit')
    # STO-10: the schema refuses the value, so only a store without that check can hold it.
    w.h.sql(f"ALTER TABLE provisiond.operations DROP CONSTRAINT operations_status_check;UPDATE provisiond.operations SET status='paused' WHERE id='{op}'")
    for path in ('/v1/operations/'+op,'/v1/operations'):
        assert w.request('GET',path,tenant=t,status=500)['error']['kind']=='internal'
    engine=w.start('engine',dict(PROVISIOND_TEST_CONTROL=str(w.control)))
    eventually(lambda:engine.poll() is not None or 'restart_pass_complete' in engine.log.read_text())
    assert engine.poll()==1 and f'unrecognized status of operation {op}' in engine.error.read_text(),engine.error.read_text()
    assert w.status(op)=='paused','nothing reads it as another status'
    w.h.sql(f"UPDATE provisiond.operations SET status='succeeded' WHERE id='{op}';ALTER TABLE provisiond.operations ADD CONSTRAINT operations_status_check CHECK(status IN ('queued','running','succeeded','failed','needs_reconciliation'))")
    w.request('GET','/v1/operations/'+op,tenant=t)
    # The same for a tenant, whose unknown status must not pass for an active one.
    tenants="UPDATE provisiond.tenants SET status='%s' WHERE id='"+t['tenant_id']+"'"
    w.h.sql('ALTER TABLE provisiond.tenants DROP CONSTRAINT tenants_status_check;'+tenants%'paused')
    for method,path,body in (('GET','/v1/balance',None),('POST','/v1/deposits',{'amount_sats':60})):
        assert w.request(method,path,body,t,'unrecognized-tenant',status=500)['error']['kind']=='internal'
    w.h.sql(tenants%'active'+";ALTER TABLE provisiond.tenants ADD CONSTRAINT tenants_status_check CHECK(status IN ('pending','active','suspended'))")
    w.request('GET','/v1/balance',tenant=t)
    w.h.results.append(dict(test='W4-stored-text',result='pass'))


def halt_invoice(w):
    from w4_regressions import funded
    active=funded(w,'halt-create')
    t=w.enrol();deposit=w.request('POST','/v1/deposits',{'amount_sats':60},t,'halt-invoice-deposit')
    # LDG-20/40: this API successor must read the stored halt even before its first rail pass.
    w.stop_api()
    before=len(w.events('api','external_entry'))
    w.h.sql('UPDATE provisiond.funding_health SET solvency_halt=true')
    w.launch_api()
    eventually(lambda:len(w.events('api','external_entry'))>=before+2)
    eventually(lambda:w.request('GET','/v1/deposits/'+deposit['id'],tenant=t)['lightning']['cancelled'])
    view=w.request('GET','/v1/deposits/'+deposit['id'],tenant=t)
    w.h.event('halt_invoice_cancellation_observed',gate=view['gate'],cancelled=view['lightning']['cancelled'])
    assert view['gate']=='solvency' and view['lightning']['cancelled'],'solvency halt must cancel an unsettled invoice'
    refused=w.request('POST','/v1/deposits',{'amount_sats':60},t,'halt-refused-deposit',status=503)
    assert refused['error']['details']['gate']=='solvency'
    # pvr-jehj, SEC-32 (D-83): both solvency-halt refusals, the deposit's and the create's, are recorded.
    audited(w,refused['correlation_id'],principal=t['tenant_id'],tenant=t['tenant_id'],credential='spending',verb='deposit',
        outcome='refused',error_kind='halted',operation_id=None)
    created=w.request('POST','/v1/machines',w.create_body(active),active,'halt-refused-create',status=503)
    assert created['error']['kind']=='halted' and created['error']['details']['gate']=='solvency'
    audited(w,created['correlation_id'],principal=active['tenant_id'],tenant=active['tenant_id'],credential='spending',verb='create',
        outcome='refused',error_kind='halted',operation_id=None,operation_kind='create',machine_id=None)
    w.settlement(dict(rail='onchain',destination=deposit['onchain']['address'],txid=hashlib.sha256(b'halt-under-floor').hexdigest(),vout=0,confirmations=2,amount_sats=5,settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())))
    eventually(lambda:w.request('GET','/v1/deposits/'+deposit['id'],tenant=t)['credited_sats']==5)
    w.h.sql('UPDATE provisiond.funding_health SET solvency_halt=false')
    view=w.request('GET','/v1/deposits/'+deposit['id'],tenant=t)
    assert view['gate'] is None and view['lightning']['cancelled'] and not view['expired']
    w.h.results.append(dict(test='W4-halt-cancellation-and-under-floor-chain-credit',result='pass'))


def stop_cost_adapter(w):
    w.stop_engine();resource=dict(external_id='TEST-STOP-COST-PROBE',account='sim-a',channel='orders',correlator='test-fixture',name='stop-cost-fixture',region='test',state='running',public_ips=[],present=True)
    w.provider_control(fixture_resource=resource)
    w.h.run(['cargo','build','--example','provider-probe','--features','store-test-hooks','--locked'],timeout=120)
    previous_env=w.h.env
    w.h.env=dict(previous_env,**environment(w.h))
    try:result=w.h.run([str(w.h.target/'debug/examples/provider-probe'),'sim-a',resource['external_id']],timeout=12)
    finally:w.h.env=previous_env
    assert resource['external_id'] not in w.external()['resources']
    calls=[e['path'] for e in w.external()['events'] if e.get('command')=='stop-cost-fixture' and e['stage']=='request_received']
    assert calls==['/delete']
    assert 'external_entry' in result.stdout
    w.h.event('stop_cost_adapter_observed',independent_fixture=True,requests=calls,absence_confirmed=True,production_cancellation_workflow='not run')
    w.h.results.append(dict(test='W4-stop-cost-driver-adapter',result='pass'))


def forwarded_validation(w):
    t=w.enrol();w.fund(t,'forwarded-validation');body=w.create_body(t);body['ssh_public_keys']=['ssh-ed25519 invalid-key-material']
    op=w.request('POST','/v1/machines',body,t,'forwarded-key-validation',status=202)['id']
    w.start_engine();eventually(lambda:w.status(op) in ['succeeded','failed','needs_reconciliation']);w.stop_engine()
    view=w.request('GET','/v1/operations/'+op,tenant=t)
    w.h.event('forwarded_value_validation_observed',operation=op,state=view['status'],driver_field=view['error']['details'].get('field') if view['error'] else None)
    assert view['status']=='failed' and view['error']['details'].get('field')=='/ssh_public_keys/0','invalid forwarded key must be rejected before provider mutation'
    assert not [e for e in w.external()['events'] if e.get('command')==op and e.get('path') in ['/keys','/order']]
    w.h.results.append(dict(test='W4-forwarded-key-validation',result='pass'))


def live_provider_stop(w):
    from core import core_probe
    h=w.h;w.stop_engine();t=w.enrol();w.fund(t,'live-provider-stop');account=t['account']
    descriptor=dict(w.descriptor,account=account,call_seconds=5)
    h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(descriptor),account))
    op=w.request('POST','/v1/machines',w.create_body(t),t,'live-provider-stop-create',status=202)['id']
    h.run(['cargo','build','--example','core-probe','--features','store-test-hooks','--locked'],timeout=120)
    hold=h.root/'provider/hold-after-create';hold.touch()
    p=core_probe(h);p.command('engine_start');p.command('dispatch_provider')
    eventually(lambda:any(e.get('command')==op and e['stage']=='resource_created' for e in w.external()['events']))
    p.command('record_stop '+op);p.send('wait_records')
    eventually(lambda:p.p.poll() is not None or any(e.get('event')=='stop_record_finished' and e.get('operation')==op for e in p.events),seconds=5)
    observed=w.status(op);exited=p.p.poll()
    h.event('live_provider_stop_observed',operation=op,state=observed,exit_status=exited,provider_effect_retained=True)
    if exited is not None:p.expected_status=exited
    p.finish();hold.unlink()
    assert exited is None and observed=='needs_reconciliation','live provider I/O must cancel before the stop-record bound'
    assert h.sql(f"SELECT reserved_sats||':'||state FROM provisiond.commitments WHERE operation_id='{op}'")=='43:open'
    assert h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='0'
    w.operation_reads(t,op,'conflict',False,{'reason':'cut_off','attempted':'create_machine'})
    h.sql("UPDATE provisiond.provider_accounts SET descriptor='%s' WHERE account='%s'"%(json.dumps(dict(w.descriptor,account=account)),account))
    h.results.append(dict(test='W4-live-provider-stop',result='pass'))
