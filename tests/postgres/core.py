"""STO/OPS/LDG transactional acceptance through Rust and concurrent PostgreSQL.

SQL below prepares isolated fixtures and inspects independent state; the business
mutations under test go through the actual Rust transaction entry and owner.
"""
import json
import re
import subprocess
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from scenarios import prepare, Probe
from harness import eventually


# STO-12/13: expected history for the offline release.
RELEASE_HISTORY = [
    [1, 1], [2, 2], [3, 3], [4, 4], [5, 5],
    [6, 5], [7, 5], [8, 5], [9, 5], [10, 5],
    [11, 5], [12, 5], [13, 5], [14, 5], [15, 5],
    [16, 5], [17, 5], [18, 5], [19, 5], [20, 5],
    [21, 5], [22, 5], [23, 5], [24, 5], [25, 5],
    [26, 5], [27, 5], [28, 5], [29, 5], [30, 5],
]
RELEASE_VERSION, RELEASE_SEMANTICS = RELEASE_HISTORY[-1]


def environment(h,role='app',defect=None):
    env=dict(PROVISIOND_PROFILE='local-simulator',
        PROVISIOND_DATABASE_URL=f'host=127.0.0.1 port={h.ports[3]} user={role} password={h.passwords[role]} dbname=postgres sslmode=disable',
        PROVISIOND_STANDBY_NAME='provisiond_sync',PROVISIOND_STANDBY_ROLE='replicator',
        PROVISIOND_STANDBY_ADDRESS='127.0.0.1',PROVISIOND_STARTUP_WAIT_MS='500',
        PROVISIOND_APPLICATION_ROLES='app',
        PROVISIOND_PROVIDER_SIMULATOR=f'127.0.0.1:{h.ports[5]}')
    if defect: env['STORE_TEST_DEFECT']=defect
    return env


def engine_profile(h):
    """OVR-19/OPS-51 (D-94): an ordinary engine start reads the local profile (its listing age and
    offer-listing refresh interval). Phases without the workflow fixture give it the fixture's."""
    from workflow import PARAMETERS
    path=h.root/'engine-parameters.json'
    if not path.exists():path.write_text(json.dumps(PARAMETERS))
    return dict(PROVISIOND_LOCAL_PARAMETERS=str(path))


def core_probe(h,defect=None,boundary=None,**extra):
    env=dict(environment(h),**extra)
    if boundary: env["STORE_TEST_BOUNDARY"]=boundary
    return Probe(h,defect=defect,program='core-probe',extra_env=env)


@contextmanager
def offline_migration(h):
    """STO-13: fixture deployment disables login and observes drained sessions."""
    login=h.sql("SELECT rolcanlogin FROM pg_roles WHERE rolname='app'")=='t'
    h.sql('ALTER ROLE app NOLOGIN')
    try:
        eventually(lambda:h.sql("SELECT count(*) FROM pg_stat_activity WHERE usename='app'")=='0')
        yield
    finally:
        if login:h.sql('ALTER ROLE app LOGIN')


def rate_fixture(h):
    """Install the tests' rate input on a schema that has the accepted observations and not yet the input."""
    if h.sql("SELECT to_regclass('provisiond.rate_source_exclusions') IS NOT NULL AND to_regclass('provisiond.rates') IS NULL")=='t':
        h.sql(Path(__file__).with_name('rate_fixture.sql').read_text())


def binary(h,name,*args,role='app',ok=True,defect=None,offline=True):
    old=h.env
    h.env=dict(old,**environment(h,role,defect),**(engine_profile(h) if name=='engine' else {}))
    try:
        with offline_migration(h) if name=='migrate' and offline else nullcontext():
            result=h.run([str(h.target/'debug'/name),*args],ok=ok,timeout=180 if name=='migrate' else 12)
    finally:
        h.env=old
    if name=='migrate':rate_fixture(h)
    return result


def charge(sats):
    return dict(sats=sats,native_minor=sats,currency='SIM',rate_num=1,rate_den=1,
        rate_source='simulator-fixed-rational',rate_observed_at='2026-11-06T00:00:00Z',
        haircut_bps=0,rounding_rule_version='ceil-v1')


def request(tenant,key,reserve=60,resource=False,offer='catalogue',unit=10):
    value=dict(tenant=tenant,key=key,reserve=reserve,resource=resource,offer=offer,
        setup=charge(5),snapshot=dict(offer_id=offer,machine_kind='virtual',install_strategies=[],
            recurring_price='1',currency='SIM',recurring_period='hour',declared_cancellation_bound=None))
    if unit:
        value['first_unit']=dict(charge(unit),seconds=3600)
    return value


def command(p,cmd,value,ok=True):
    return p.command(cmd+' '+json.dumps(value,separators=(',',':')),ok=ok)


def deposit(h,tenant,key):
    # A retained destination fixture, not a funding-request API implementation.
    return h.sql(f"INSERT INTO provisiond.deposits(tenant_id,requested_sats,payment_hash,address,derivation_index,idempotency_key,expires_at) VALUES('{tenant}',999,'hash-{key}','address-{key}',(SELECT COALESCE(max(derivation_index),0)+1 FROM provisiond.deposits),'{key}',clock_timestamp()+interval '1 hour') RETURNING id",role='migrator').splitlines()[0]


def fund(h,tenant,key,amount=100,defect=None):
    d=deposit(h,tenant,key)
    value=dict(deposit=d,rail='lightning',reference='hash-'+key,amount=amount)
    # Setup funding is an API replay, never an engine retry or a changed checkout
    # bound. Retain each refusal; only a cold-checkout refusal admits this replay.
    for attempt in range(3):
        p=core_probe(h,defect)
        result=command(p,'payment',value,ok=None)
        p.finish()
        if result['ok']:return d,value,result
        assert 'whole pool checkout deadline' in result['error'],result
        h.event('fixture_funding_checkout_refused',attempt=attempt+1,request_replay=True,checkout_ms=250)
    raise AssertionError('fixture funding never acknowledged after three API requests')


def stop_migration_before(h, statement, name):
    from w8 import child
    with offline_migration(h):
        gate = h.proxy.arm(statement, 'send')
        try:
            migrator = child(h, name, 'migrate')
            h.proxy.close_connection(gate.wait(), name)
        finally:
            gate.release()
        assert migrator.wait(timeout=12) == 1


def preexisting_recovery_attestation(h):
    """STO-12/56: an upgrade cannot confer operator provenance on existing JSON."""
    from w8 import history

    stop_migration_before(h, 'CREATE FUNCTION provisiond.guard_recovery_attestations', 'schema-14-prefix')
    before = history(h)
    assert [row[:2] for row in json.loads(before)] == RELEASE_HISTORY[:14]
    incident = h.sql("""INSERT INTO provisiond.recovery_incidents
        (id,restore_instant,rederivation_seconds,derivation_gap,history_evidence_ref,history_evidence)
        VALUES (gen_random_uuid(),now(),1,1,'fixture-history','{}') RETURNING id""").splitlines()[0]
    h.sql(f"""UPDATE provisiond.recovery_incidents
        SET history_evidence='{{"legacy_termination_evidence":{{"fixture-account":"fixture-reference"}}}}'
        WHERE id='{incident}'""", role='app')
    incident_row = f"SELECT to_jsonb(r) FROM provisiond.recovery_incidents r WHERE id='{incident}'"
    retained = h.sql(incident_row)
    assert 'legacy_termination_evidence' in retained
    refused = binary(h, 'migrate', role='migrator', ok=False)
    assert refused.returncode == 1, 'STO-56 migration accepted preexisting recovery attestation data'
    assert 'inspect preexisting legacy_termination_evidence' in refused.stderr and incident in refused.stderr
    assert history(h) == before and h.sql(incident_row) == retained
    # Restore the fixture's original evidence and let the normal upgrade complete.
    h.sql(f"UPDATE provisiond.recovery_incidents SET history_evidence='{{}}' WHERE id='{incident}'")


def migrations(h):
    for name in ('api','engine'):
        r=binary(h,name,'--check-schema',ok=False)
        assert r.returncode!=0 and 'schema_compatible' not in r.stdout
    preexisting_recovery_attestation(h)
    # LDG-40, STO-13: changing the column default must preserve an active halt.
    h.sql('UPDATE provisiond.funding_health SET solvency_halt=true')
    # STO-13: serving binaries that expect schema 15 refuse the real schema 16 upgrade.
    from w8 import history
    stop_migration_before(h, 'ALTER COLUMN solvency_halt SET DEFAULT false', 'schema-16-prefix')
    assert [row[:2] for row in json.loads(history(h))] == RELEASE_HISTORY[:16]
    for name in ('api', 'engine'):
        r = binary(h, name, defect='schema_15', ok=False)
        assert r.returncode == 1 and 'schema range 15..=15' in r.stderr, r.stderr
        assert 'recorded schema/semantics' in r.stderr, r.stderr
        assert all(event not in r.stdout for event in ('schema_compatible', 'api_listening', 'startup_lock_acquired'))
    h.event('schema_15_binaries_refuse_schema_16', binaries=['api', 'engine'], supported_schema=15, recorded_schema=16)
    binary(h,'migrate',role='migrator')
    assert h.sql('SELECT solvency_halt FROM provisiond.funding_health')=='t'
    assert h.sql("SELECT column_default FROM information_schema.columns WHERE table_schema='provisiond' AND table_name='funding_health' AND column_name='solvency_halt'")=='false','LDG-40 requires a default-false halt column'
    assert h.sql('SELECT version||\'/\'||semantics FROM provisiond.schema_migrations ORDER BY version DESC LIMIT 1')==f'{RELEASE_VERSION}/{RELEASE_SEMANTICS}'
    # STO-12: each history row and its DDL belong to one migration transaction.
    # Release 5 updates historical declaration columns (and thus xmin); the
    # original transaction timestamps still prove distinct completion transactions.
    transactions=h.sql('SELECT count(DISTINCT completed_at) FROM provisiond.schema_migrations')
    h.event('migration_transaction_partition_observed',history_rows=len(RELEASE_HISTORY),transactions=int(transactions))
    assert int(transactions)==len(RELEASE_HISTORY),'each migration must commit in its own transaction'
    # CNF-80 (STO-21, ADR-0005): each column was read against the prohibition; an unread one fails here.
    found=set(h.sql("SELECT table_name||'.'||column_name FROM information_schema.columns WHERE table_schema='provisiond' AND table_name<>'rates' AND table_name NOT LIKE 'fixture%'").splitlines())
    reviewed={f'{table}.{column}' for table,_,columns in (line.partition(':') for line in Path('tests/postgres/columns.txt').read_text().splitlines() if not line.startswith('#')) for column in columns.split()}
    assert found==reviewed,f'CNF-80: columns not reviewed {sorted(found-reviewed)}; reviewed and gone {sorted(reviewed-found)}'
    h.results.append(dict(test='reviewed-columns',result='pass',columns=len(found)))
    assert h.sql('SELECT count(*) FROM provisiond.startup_generation')=='1'
    binary(h,'migrate',role='migrator')
    # STO-12/13: a populated release-1 database upgrades without reapplying its DDL
    # or replacing its retained identities, money, destinations or completion row.
    h.sql('DROP SCHEMA provisiond CASCADE; CREATE SCHEMA provisiond AUTHORIZATION migrator;')
    release_one=Path('migrations/0001-core.sql').read_text()
    h.sql("BEGIN; CREATE TABLE provisiond.schema_migrations (version bigint PRIMARY KEY, semantics bigint NOT NULL, completed_at timestamptz NOT NULL DEFAULT transaction_timestamp()); "+release_one+" INSERT INTO provisiond.schema_migrations(version,semantics) VALUES(1,1); COMMIT;",role='migrator')
    h.sql("INSERT INTO provisiond.tenant_identities(id) VALUES('upgrade-tenant'); INSERT INTO provisiond.tenants(id,credential_digest,recovery_digest,status) VALUES('upgrade-tenant','test-digest','test-recovery-digest','active');")
    retained_deposit=deposit(h,'upgrade-tenant','offline-upgrade')
    h.sql(f"INSERT INTO provisiond.ledger_entries(tenant_id,seq,kind,amount_sats,balance_after,idempotency_key,deposit_id) VALUES('upgrade-tenant',1,'topup',37,37,'upgrade-credit','{retained_deposit}');")
    legacy_machine=h.sql("INSERT INTO provisiond.machines(tenant_id,provider_account,external_id,offer_id,kind,state,billing_unit_seconds) VALUES('upgrade-tenant','upgrade-account','TEST-UPGRADE-RESOURCE','test-offer','virtual','running',3600) RETURNING id").splitlines()[0]
    h.sql(f"INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,operation_id,cause,native_minor,currency,clamped_sats,rate_num,rate_den,idempotency_key) VALUES('upgrade-account','{legacy_machine}',gen_random_uuid(),'clamp_overflow',3,'SIM',7,2,3,'upgrade-deficiency')")
    deficiency_opened=h.sql("SELECT created_at::text FROM provisiond.operator_deficiencies WHERE idempotency_key='upgrade-deficiency'")
    retained="SELECT jsonb_build_object('generation',(SELECT generation FROM provisiond.startup_generation),'history',(SELECT to_jsonb(v)-'stop_order'-'contract_step'-'rollback_floor' FROM provisiond.schema_migrations v WHERE version=1),'tenant',(SELECT to_jsonb(t)-'issued_credential_generation' FROM provisiond.tenants t WHERE id='upgrade-tenant'),'deposit',(SELECT to_jsonb(d)-'invoice'-'lightning_cancelled'-'lightning_final'-'lightning_only' FROM provisiond.deposits d WHERE tenant_id='upgrade-tenant'),'ledger',(SELECT to_jsonb(l)-'billing_period'-'increment_end' FROM provisiond.ledger_entries l WHERE tenant_id='upgrade-tenant'))::text"
    before_upgrade=h.sql(retained)
    for name in ('api','engine'):
        r=binary(h,name,'--check-schema',ok=False)
        assert r.returncode==1 and 'recorded schema/semantics' in r.stderr
        assert 'startup_lock_acquired' not in r.stdout and 'generation_advanced' not in r.stdout
    binary(h,'migrate',role='migrator')
    assert h.sql(retained)==before_upgrade,'offline upgrade must preserve release-1 records'
    # CNF-93 (LDG-5/STO-22): exercise the storage guard against the retained row.
    for verb in ("UPDATE provisiond.ledger_entries SET amount_sats=1", "DELETE FROM provisiond.ledger_entries"):
        try:
            h.sql(f"{verb} WHERE idempotency_key='upgrade-credit'",role='migrator')
        except AssertionError as error:
            assert str(error).startswith('psql exited 3:') and 'retained state cannot be removed' in str(error), (
                f'CNF-93: unexpected refusal of {verb}'
            )
        else:
            raise AssertionError(f'CNF-93: {verb} must be refused')
    h.results.append(dict(test='ledger-append-only',result='pass'))
    assert h.sql("SELECT billing_period IS NULL AND increment_end IS NULL FROM provisiond.ledger_entries WHERE tenant_id='upgrade-tenant'")=='t'
    assert json.loads(h.sql('SELECT json_agg(json_build_array(version,semantics) ORDER BY version) FROM provisiond.schema_migrations'))==RELEASE_HISTORY
    assert h.sql("SELECT to_regclass('provisiond.enrolments') IS NOT NULL")=='t'
    # LDG-31/STO-37: schema 16 widens the recorded clamp remainder and keeps its amount.
    assert h.sql("SELECT pg_typeof(clamped_sats)||':'||clamped_sats FROM provisiond.operator_deficiencies WHERE idempotency_key='upgrade-deficiency'")=='numeric:7'
    assert h.sql("SELECT opened_at::text FROM provisiond.operator_deficiencies WHERE idempotency_key='upgrade-deficiency'")==deficiency_opened
    assert h.sql("SELECT subject_kind||':'||(subject_id=machine_id)||':'||absorbed_seconds||':'||provider_account||':'||native_minor||':'||rate_num||'/'||rate_den FROM provisiond.operator_deficiencies WHERE idempotency_key='upgrade-deficiency'")=='machine:true:0:upgrade-account:3:2/3'
    h.event('migration_upgrade_preserved',from_version=1,to_version=RELEASE_VERSION,prior_completion_unchanged=True,identities_money_destinations_unchanged=True,older_schema_refused_before_startup=True)
    # Genuine concurrent fresh runners, each supervised and waited before assertions.
    h.sql('DROP SCHEMA provisiond CASCADE; CREATE SCHEMA provisiond AUTHORIZATION migrator;')
    with offline_migration(h):
        children=[]
        for n in range(2):
            log=(h.root/f'migrate-concurrent-{n}.log').open('w')
            p=subprocess.Popen([str(h.target/'debug/migrate')],env=dict(h.env,**environment(h,'migrator')),stdout=log,stderr=log,text=True)
            log.close();h.extra.append(p);children.append(p)
        statuses=[p.wait(timeout=12) for p in children]
    h.event('migration_concurrent_observed',statuses=statuses,history=h.sql('SELECT count(*) FROM provisiond.schema_migrations'))
    assert statuses==[0,0]
    assert int(h.sql('SELECT count(*) FROM provisiond.schema_migrations'))==len(RELEASE_HISTORY)
    # Failed DDL/history transaction cannot expose partial schema or completion.
    h.sql('DROP SCHEMA provisiond CASCADE; CREATE SCHEMA provisiond AUTHORIZATION migrator;')
    r=binary(h,'migrate',role='migrator',defect='migration_failure',ok=False)
    assert r.returncode==1
    assert h.sql("SELECT to_regclass('provisiond.operations') IS NULL AND to_regclass('provisiond.schema_migrations') IS NULL")=='t'
    h.event('migration_failure_atomicity_observed',exit_status=r.returncode,ddl_visible=False,history_visible=False)
    # COMMIT actually lands before its reply is lost. Next invocation inspects it.
    with offline_migration(h):
        gate=h.proxy.arm('store COMMIT','commit_reply')
        log=(h.root/'migration-uncertain.log').open('w')
        p=subprocess.Popen([str(h.target/'debug/migrate')],env=dict(h.env,**environment(h,'migrator')),stdout=log,stderr=log,text=True)
        log.close();h.extra.append(p)
        c=gate.wait()
        assert h.sql('SELECT count(*) FROM provisiond.schema_migrations')=='1'
        h.proxy.close_connection(c,'lost_migration_reply')
        gate.release()
        assert p.wait(timeout=12)==1
    h.event('migration_uncertain_observed',durable_version=1,exit_status=1)
    binary(h,'migrate',role='migrator')
    for version,semantics in ((0,RELEASE_SEMANTICS),(RELEASE_VERSION+1,RELEASE_SEMANTICS),(RELEASE_VERSION,RELEASE_SEMANTICS-1)):
        h.sql(f'UPDATE provisiond.schema_migrations SET version={version},semantics={semantics},rollback_floor=LEAST({semantics},{RELEASE_SEMANTICS}) WHERE version={RELEASE_VERSION}')
        for name in ('api','engine'):
            r=binary(h,name,'--check-schema',ok=False)
            assert r.returncode==1 and 'recorded schema/semantics' in r.stderr
            assert 'startup_lock_acquired' not in r.stdout and 'generation_advanced' not in r.stdout
        h.sql(f'UPDATE provisiond.schema_migrations SET version={RELEASE_VERSION},semantics={RELEASE_SEMANTICS},rollback_floor={RELEASE_SEMANTICS} WHERE version={version}')
    for name in ('api','engine'):
        r=binary(h,name,'--check-schema')
        assert 'schema_compatible' in r.stdout
    r=binary(h,'api',ok=False)
    assert r.returncode==1 and 'missing local parameters file' in r.stderr
    # Initial acquisition failure is one attempt with returned layer reason.
    completed=h.sql('SELECT json_agg(v ORDER BY version) FROM provisiond.schema_migrations v')
    h.proxy.refuse_after=len(h.proxy.connections)
    before=len(h.proxy.connections)
    r=binary(h,'migrate',role='migrator',ok=False)
    assert r.returncode==1 and 'initial acquisition failed' in r.stderr
    assert len(h.proxy.connections)==before+1
    h.proxy.refuse_after=None
    assert h.sql('SELECT json_agg(v ORDER BY version) FROM provisiond.schema_migrations v')==completed, 'STO-13 acquisition failure must retain every completed migration'
    h.event('migration_connection_failure_observed',stage='initial',exit_status=r.returncode,reason=r.stderr)
    # Lock-timeout retry reacquires once; refusal of that reconnect must carry
    # its own stage and returned reason, with no further connection attempt.
    log=(h.root/'migration-lock-holder.log').open('w')
    holder=subprocess.Popen(['psql','-XAt','-v','ON_ERROR_STOP=1','-h','127.0.0.1','-p',str(h.ports[0]),'-U','administrator','-d','postgres'],stdin=subprocess.PIPE,stdout=log,stderr=log,text=True,env=h.env)
    log.close();h.extra.append(holder)
    holder.stdin.write('BEGIN; SELECT pg_advisory_xact_lock(5787775703206938450);\n');holder.stdin.flush()
    eventually(lambda:h.sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted")=='1')
    h.proxy.refuse_after=len(h.proxy.connections)+1
    before=len(h.proxy.connections)
    r=binary(h,'migrate',role='migrator',ok=False)
    holder.stdin.close();assert holder.wait(timeout=5)==0
    h.proxy.refuse_after=None
    h.event('migration_connection_failure_observed',stage='reconnect',exit_status=r.returncode,reason=r.stderr,connections=len(h.proxy.connections)-before)
    assert r.returncode==1 and 'reconnect failed' in r.stderr
    assert len(h.proxy.connections)==before+2
    assert h.sql('SELECT json_agg(v ORDER BY version) FROM provisiond.schema_migrations v')==completed, 'STO-13 reconnect failure must retain every completed migration'
    from w8 import migration_boundaries
    migration_boundaries(h)
    h.results.append(dict(test='REL-02',result='pass',arms='real binary compatibility; separate migration transactions; populated release-1 upgrade; fresh/rerun/concurrent/failed/uncertain migrations'))


def money(h,defect=None):
    # No live tenants row: LDG-35's primitive and retained payments must still work.
    d=deposit(h,'departed-money','money')
    value=dict(deposit=d,rail='lightning',reference='hash-money',amount=100)
    if defect=='payment_atomic':
        a=core_probe(h,defect)
        command(a,'payment',value,ok=False)
        a.finish()
        counts=h.sql("SELECT (SELECT count(*) FROM provisiond.payments WHERE payment_ref='hash-money')||':'||(SELECT count(*) FROM provisiond.ledger_entries WHERE tenant_id='departed-money')")
        h.event('payment_split_intermediate_observed',counts=counts,durable=True)
        assert counts=='1:1', 'payment and credit must be atomic'
        raise AssertionError('payment split fault failed to activate')
    a=core_probe(h,defect);b=core_probe(h)
    a.send('payment '+json.dumps(value));b.send('payment '+json.dumps(value))
    ra=a.result('payment',ok=None);rb=b.result('payment',ok=None)
    a.finish();b.finish()
    counts=h.sql("SELECT (SELECT count(*) FROM provisiond.payments WHERE payment_ref='hash-money')||':'||(SELECT count(*) FROM provisiond.ledger_entries WHERE tenant_id='departed-money')")
    h.event('payment_atomicity_observed',counts=counts,first_request_ok=ra['ok'],second_request_ok=rb['ok'])
    assert counts=='1:1', 'payment and credit must be atomic'
    assert ra['ok'] and rb['ok'], 'duplicate settlement must be a successful replay'
    p=core_probe(h)
    command(p,'payment',value)
    value.update(rail='onchain',reference='simulated-tx:0',amount=7)
    command(p,'payment',value)
    assert h.sql("SELECT string_agg(seq||':'||amount_sats||':'||balance_after,',' ORDER BY seq) FROM provisiond.ledger_entries WHERE tenant_id='departed-money'")=='1:100:100,2:7:107'
    p.command('audit departed-money')
    p.finish()
    fund(h,'admission-tenant','admission')
    # Actual concurrent Rust clients authorize against one available balance.
    a=core_probe(h);b=core_probe(h)
    a.send('admit '+json.dumps(request('admission-tenant','a')))
    b.send('admit '+json.dumps(request('admission-tenant','b')))
    results=[a.result('admit',ok=None),b.result('admit',ok=None)]
    a.finish();b.finish()
    assert sum(r['ok'] for r in results)==1
    assert h.sql("SELECT count(*)||':'||sum(reserved_sats) FROM provisiond.commitments WHERE tenant_id='admission-tenant'")=='1:60'
    assert h.sql("SELECT count(*) FROM provisiond.operations WHERE tenant_id='admission-tenant'")=='1'
    assert h.sql("SELECT count(*) FROM provisiond.idempotency_records WHERE scope_id='admission-tenant'")=='1'
    h.event('concurrent_admission_observed',admitted=1,refused=1,reserved=60,balance=100,live_tenant=False)
    # Cross-tenant shared resource exclusion, catalogue does not acquire one.
    fund(h,'resource-a','resource-a');fund(h,'resource-b','resource-b')
    a=core_probe(h);b=core_probe(h)
    command(a,'admit',request('resource-a','resource-a',resource=True,offer='one-resource'))
    command(b,'admit',request('resource-b','resource-b',resource=True,offer='one-resource'),ok=False)
    command(b,'admit',request('resource-b','catalogue-b',resource=False))
    assert h.sql("SELECT count(*) FROM provisiond.resource_exclusions WHERE offer_id='one-resource'")=='1'
    a.finish();b.finish()
    a=core_probe(h);b=core_probe(h)
    command(a,'pair_hold',['departed-z','departed-a'])
    b.send('pair_hold '+json.dumps(['departed-a','departed-z']))
    eventually(lambda:h.sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE '%LDG-35%'")=='1',seconds=1)
    a.command('commit');a.command('await')
    b.result('pair_hold');b.command('rollback')
    a.finish();b.finish()
    h.event('tenant_pair_serialization_observed',input_orders=['z,a','a,z'],acquisition_order='a,z',live_tenant_rows=False)
    h.results.extend([dict(test='MONEY-01',result='pass'),dict(test='MONEY-03',result='pass'),dict(test='resource-offer-exclusion',result='pass')])


def core_scenarios(h,case=None,defect=None):
    prepare(h)
    if case in (None,'migrations'):
        migrations(h)
        schema_constraints(h)
    else: binary(h,'migrate',role='migrator')
    import ownership
    for name in ('claim_cancel','defer_cancel','licensing_stop','outcome_stop','replacement_outcome','deadline','lock_observers','terminal_zero','terminal_capacity','loss_stop','queued_claim','displaced_record','surface','predispatch','startup'):
        if case in (None,name): getattr(ownership,name)(h,defect)
    if case=='queued_claim_pool': ownership.queued_claim(h,defect,only='pool')
    if case in (None,'money'): money(h,defect)
    if case in (None,'claims'):
        claim_turns(h)
        claims(h,defect)
        settlement_loss(h)
        claim_loss(h)
    if case in (None,'generation'):
        generation(h,defect)
        licensed_uncertainty(h)
        advance_warning(h)
        startup_contracts(h)
        second_engine(h)
    if case in (None,'external'): external(h)
    if case in (None,'stops'):
        stops(h)
        retry_exhaustion(h)
    if case in (None,'money'): audit_fault(h)
    if case is None:
        h.results.extend([dict(test='ENG-05',result='not run',reason='covered in the dedicated W6 phase, not this store-only phase'),dict(test='ENG-07',result='not run',reason='dedicated replication-freeze stop-record drill belongs to later work'),dict(test='DB-10',result='not run',reason='W8 deployment-wide saturation')])


def empty_queue(h):
    # Fixture isolation between scenarios without deleting ledger/deposit history.
    h.sql("UPDATE provisiond.operations SET status='failed',request=NULL WHERE status IN ('queued','running')")


def enqueue(h,tenant,key,**kwargs):
    fund(h,tenant,key)
    value=request(tenant,key,**kwargs)
    # Idempotent API setup replay, as for fund(); never repeat an engine startup
    # or a target fault probe, and never retry a business refusal.
    for attempt in range(3):
        p=core_probe(h)
        result=command(p,'admit',value,ok=None)
        p.finish()
        if result['ok']:return result['value']['id']
        assert 'whole pool checkout deadline' in result['error'],result
        h.event('fixture_admission_checkout_refused',attempt=attempt+1,request_replay=True,checkout_ms=250,engine_startup_repeated=False)
    raise AssertionError('fixture admission never acknowledged after three API requests')


def claim_turns(h):
    """SEC-31, OPS-24: an attempt that is deferred again and again takes its turn behind another tenant's."""
    empty_queue(h)
    waiting,later=(enqueue(h,name,name,resource=True,offer=name) for name in ('turns-waiting','turns-later'))
    p=core_probe(h);p.command('engine_start');order=[]
    for _ in range(4):
        claim=p.command('claim')['value'];order.append(claim['id'])
        assert command(p,'defer',claim)['value']['affected']
        eventually(lambda:h.sql("SELECT count(*) FROM provisiond.operations WHERE status='queued' AND available_at<=clock_timestamp()")=='2')
    p.finish()
    assert order==[waiting,later]*2, 'SEC-31: an older waiting operation must not keep a later one from being claimed'
    h.results.append(dict(test='claims-take-turns',result='pass'))


def claims(h,defect=None):
    empty_queue(h)
    op=enqueue(h,'claims','claims')
    p=core_probe(h,defect)
    p.command('engine_start')
    # CNF-26 (OPS-5): both workers race for the same single queued row.
    raced=p.command('claim_race')['value']['claims']
    winners=[claim for claim in raced if claim is not None]
    assert [(claim['id'],claim['number']) for claim in winners]==[(op,1)] and raced.count(None)==1, (
        'CNF-26: exactly one worker may claim the only queued operation')
    a=winners[0]
    h.results.append(dict(test='single-queued-claim-race',result='pass'))
    assert command(p,'defer',a)['value']['affected']
    time.sleep(.06)
    b=p.command('claim')['value'];assert b['id']==op and b['number']==2
    stale=command(p,'defer',a)['value']['affected']
    h.event('stale_claim_guard_observed',old_number=1,new_number=2,affected=stale)
    assert not stale, 'stale claim must affect zero rows'
    assert not command(p,'settle',a)['value']['affected']
    row=f"SELECT status||':'||claim_number FROM provisiond.operations WHERE id='{op}'"
    assert h.sql(row)=='running:2'
    # CNF-27: the product's own defer statement, with the first execution's number and then without the claim term.
    (write,)=re.findall(r'"(UPDATE provisiond\.operations SET status=\'queued\'[^"]* AND \(claim_number=\$2 OR \$3\)[^"]*)"',Path('src/engine/queue.rs').read_text())
    for n,value in enumerate((op,a['number'],'false','claims',a['kind']),1):write=write.replace(f'${n}',f"'{value}'")
    reached=lambda statement:h.sql(f'BEGIN;{statement};ROLLBACK').splitlines().count(op)
    assert (reached(write),reached(write.replace(f" AND (claim_number='{a['number']}' OR 'false')",'')))==(0,1),'CNF-27: only the claim term protects the second execution'
    assert h.sql(row)=='running:2'
    b['external_id']='verified-simulator-claims'
    assert command(p,'verified',b)['value']['affected']
    before=h.sql(f"SELECT revision||':'||updated_at FROM provisiond.operations WHERE id='{op}'")
    assert command(p,'verified',b)['value']['affected']
    assert h.sql(f"SELECT revision||':'||updated_at FROM provisiond.operations WHERE id='{op}'")==before
    # Same target/columns from older execution cannot pass the repeat branch.
    a['external_id']=b['external_id']
    assert not command(p,'verified',a)['value']['affected']
    machine=h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")
    assert h.sql(f"SELECT count(*)||':'||sum(-amount_sats) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='2:15'
    assert h.sql(f"SELECT reserved_sats||':'||version FROM provisiond.commitments WHERE operation_id='{op}'")=='45:2'
    assert h.sql(f"SELECT first_unit_debit_id IS NOT NULL FROM provisiond.machines WHERE id='{machine}'")=='t'
    p.finish()
    h.results.append(dict(test='ENG-04',result='pass',arms='both claim guard branches, defer, exact multirow repeat'))
    # Per-machine uniqueness: two queued operations, one running winner. The losing
    # atomic claim rolls back its number and short-defers instead of failing it.
    h.sql(f"INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,request_summary,correlation_id) VALUES('claims','power-1','power','queued','{machine}','{{\"kind\":\"power\"}}','power-1'),('claims','power-2','power','queued','{machine}','{{\"kind\":\"power\"}}','power-2')",role='migrator')
    h.sql("CREATE FUNCTION fixture.pause_machine_claim() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF OLD.kind='power' AND OLD.status='queued' AND NEW.status='running' THEN PERFORM pg_sleep(0.1); END IF; RETURN NEW; END $$; CREATE TRIGGER pause_claim BEFORE UPDATE OF status ON provisiond.operations FOR EACH ROW EXECUTE FUNCTION fixture.pause_machine_claim()",role='migrator')
    p=core_probe(h);p.command('engine_start')
    p.send('claim_race')
    eventually(lambda:h.sql("SELECT count(*) FROM pg_stat_activity WHERE usename='app' AND wait_event='PgSleep' AND query LIKE 'UPDATE provisiond.operations SET status=%'")=='2',seconds=1)
    h.event('concurrent_claims_observed',active_postgresql_claim_transactions=2,driver='actual Rust Engine::claim',pause_ms=100)
    raced=p.result('claim_race')['value']['claims']
    winners=[c for c in raced if c is not None]
    assert len(winners)==1 and sum(c is None for c in raced)==1
    refusal='duplicate key value violates unique constraint "operation_machine_running"'
    assert (h.root/'primary.log').read_text().count(refusal)==1,'CNF-27: the store refuses the second claim'
    holder=winners[0];assert holder['number']==1
    h.sql('DROP TRIGGER pause_claim ON provisiond.operations; DROP FUNCTION fixture.pause_machine_claim()',role='migrator')
    p.command('execute_pending '+holder['id'],ok=False)
    assert not any(e.get('event')=='simulator_accepted' and e.get('operation')==holder['id'] for e in p.events)
    assert p.command('claim')['value'] is None
    assert h.sql(f"SELECT count(*) FROM provisiond.operations WHERE machine_id='{machine}' AND status='queued' AND claim_number=0")=='1'
    h.sql(f"UPDATE provisiond.operations SET yielded_at=clock_timestamp() WHERE id='{holder['id']}'")
    time.sleep(.06)
    other=p.command('claim')['value'];assert other and other['id']!=holder['id']
    assert not command(p,'reacquire',holder)['value']['affected']
    assert h.sql(f"SELECT status||':'||claim_number FROM provisiond.operations WHERE id='{holder['id']}'")=='queued:1'
    assert h.sql(f"SELECT status FROM provisiond.operations WHERE id='{other['id']}'")=='running'
    # OPS-21, WIR-9a: power has a stored marker but no driver observing a response.
    h.sql(f"UPDATE provisiond.operations SET write_started_at=clock_timestamp() WHERE id='{other['id']}'")
    p.command('record_stop '+other['id'])
    p.command('wait_records')
    details=h.sql(f"SELECT error->'details' FROM provisiond.operations WHERE id='{other['id']}' AND status='needs_reconciliation'")
    assert json.loads(details)==dict(reason='cut_off',attempted='power'),details
    p.finish()
    h.results.append(dict(test='atomic-claim-machine-index',result='pass',arms='two overlapping Rust/PostgreSQL claims and refused yielded reacquire'))
    # STO-55: reserve a worker before awaiting its claim transaction, including
    # calls still waiting for a checkout. Completed claims retain that capacity.
    empty_queue(h)
    for n in range(4):
        enqueue(h,f'worker-slot-{n}',f'worker-slot-{n}')
    p=core_probe(h);p.command('engine_start')
    raced=p.command('claim_slots')['value']['claims']
    admitted=[c for c in raced if c and 'id' in c]
    refused=[c for c in raced if c and 'error' in c]
    h.event('worker_capacity_observed',concurrent_calls=4,configured_workers=3,admitted=len(admitted),refused=len(refused),results=raced)
    assert len(admitted)==3 and len(refused)==1, 'four concurrent claims must reserve only three configured workers'
    assert 'all configured workers occupied' in refused[0]['error']
    assert h.sql("SELECT count(*) FROM provisiond.operations WHERE tenant_id LIKE 'worker-slot-%' AND status='running'")=='3'
    assert h.sql("SELECT count(*) FROM provisiond.operations WHERE tenant_id LIKE 'worker-slot-%' AND status='queued' AND claim_number=0")=='1'
    again=p.command('claim',ok=False)
    assert 'all configured workers occupied' in again['error']
    p.finish()
    h.results.append(dict(test='worker-capacity-concurrent-claims',result='pass',arms='three retained permits, fourth refused before transaction'))


def settlement_loss(h):
    empty_queue(h)
    op=enqueue(h,'settlement-loss','settlement-loss',resource=True,offer='settlement-resource')
    p=core_probe(h);p.command('engine_start')
    c=p.command('claim')['value'];assert c['id']==op
    assert command(p,'license',c)['value']['outcome']=='acknowledged'
    p.command('external provider')
    c['external_id']='simulator-landed-once'
    gate=h.proxy.arm('store COMMIT','commit_reply')
    p.send('verified '+json.dumps(c))
    connection=gate.wait()
    assert h.sql(f"SELECT status FROM provisiond.operations WHERE id='{op}'")=='succeeded'
    before=h.sql(f"SELECT revision||':'||updated_at FROM provisiond.operations WHERE id='{op}'")
    h.event('settlement_reply_loss_activated',operation=op,durable_status='succeeded',provider='simulator')
    h.proxy.close_connection(connection,'lost_settlement_reply')
    gate.release()
    assert p.result('verified')['value']['affected']
    assert h.sql(f"SELECT revision||':'||updated_at FROM provisiond.operations WHERE id='{op}'")==before
    assert h.sql(f"SELECT count(*)||':'||sum(-amount_sats) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='2:15'
    assert h.sql(f"SELECT reserved_sats||':'||version FROM provisiond.commitments WHERE operation_id='{op}'")=='45:2'
    assert h.sql(f"SELECT count(*) FROM provisiond.resource_exclusions WHERE operation_id='{op}'")=='0'
    assert h.sql("SELECT count(*) FROM provisiond.machines WHERE external_id='simulator-landed-once'")=='1'
    assert len([e for e in p.events if e.get('event')=='simulator_effect'])==1
    p.finish()
    h.results.append(dict(test='ENG-06',result='pass',arms='whole verified-create write set repeated; no external repeat'))
    # CNF-294 (OPS-8, OPS-49): the repeat of a defer that landed finds its row queued, and the worker goes on.
    empty_queue(h);op=enqueue(h,'defer-loss','defer-loss')
    p=core_probe(h);p.command('engine_start');c=p.command('claim')['value'];assert c['id']==op
    row=f"SELECT status||':'||claim_number||':'||revision||':'||updated_at FROM provisiond.operations WHERE id='{op}'"
    gate=h.proxy.arm('store COMMIT','commit_reply');p.send('defer '+json.dumps(c));connection=gate.wait()
    before=h.sql(row);assert before.startswith('queued:1:')
    h.proxy.close_connection(connection,'lost_defer_reply');gate.release()
    assert not p.result('defer')['value']['affected'] and h.sql(row)==before,'CNF-294: the repeated defer affects no row'
    time.sleep(.06);c=p.command('claim')['value'];assert (c['id'],c['number'])==(op,2)
    # The server refuses the settlement's first try at its statement timeout. The repeat finds the row running.
    h.sql("""CREATE SEQUENCE fixture.slow_settlement; GRANT USAGE ON SEQUENCE fixture.slow_settlement TO app;
        CREATE FUNCTION fixture.slow_settlement() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
            IF NEW.status='succeeded' AND nextval('fixture.slow_settlement')=1 THEN PERFORM pg_sleep(3); END IF; RETURN NEW; END $$;
        CREATE TRIGGER slow_settlement BEFORE UPDATE OF status ON provisiond.operations FOR EACH ROW EXECUTE FUNCTION fixture.slow_settlement()""",role='migrator')
    marker,refused=len(p.events),'canceling statement due to statement timeout';log=(h.root/'primary.log').read_text().count(refused)
    c['external_id']='simulator-after-timeout'
    assert command(p,'verified',c)['value']['affected']
    repeats=[e for e in p.events[marker:] if e.get('event')=='whole_transaction_retry']
    assert (h.root/'primary.log').read_text().count(refused)==log+1 and len(repeats)==1,(log,repeats)
    assert h.sql(row).startswith('succeeded:2:') and h.sql(f"SELECT count(*)||':'||sum(-amount_sats) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='2:15'
    h.sql('DROP TRIGGER slow_settlement ON provisiond.operations; DROP FUNCTION fixture.slow_settlement(); DROP SEQUENCE fixture.slow_settlement',role='migrator')
    p.finish()
    h.results.append(dict(test='defer-reply-and-settlement-timeout',result='pass'))


def claim_loss(h):
    empty_queue(h)
    op=enqueue(h,'claim-loss','claim-loss')
    p=core_probe(h);p.command('engine_start')
    gate=h.proxy.arm('store COMMIT','commit_reply')
    p.send('claim');c=gate.wait()
    assert h.sql(f"SELECT status||':'||claim_number FROM provisiond.operations WHERE id='{op}'")=='running:1'
    h.event('claim_reply_loss_activated',operation=op,durable_claim_number=1)
    h.proxy.close_connection(c,'lost_claim_reply');gate.release()
    p.result('claim',ok=False)
    p.expected_status=71;p.finish()
    assert not any(e.get('event')=='simulator_effect' for e in p.events)
    n=core_probe(h);n.command('engine_start')
    assert h.sql(f"SELECT status FROM provisiond.operations WHERE id='{op}'")=='failed'
    assert h.sql(f"SELECT reserved_sats||':'||state FROM provisiond.commitments WHERE operation_id='{op}'")=='0:closed'
    n.finish()
    h.results.append(dict(test='ENG-03',result='pass',arms='claim reply lost after durable claim; fatal exit; restart recovery'))
    # Generation advance reply loss is fatal before startup sweep/claims.
    p=core_probe(h)
    h.wait_for_standby_flush()
    gate=h.proxy.arm('store COMMIT','commit_reply')

    def startup_error():
        # A startup reply already read from stdout takes precedence over EOF.
        closed=p.stdout_closed.is_set()
        for e in p.events:
            if e.get('event')=='result' and e['command']=='engine_start' and not e['ok']:
                return e['error']
        return 'stdout closed before fault activation' if closed else None

    try:
        p.send('engine_start')
    except BrokenPipeError:
        reason=startup_error() or 'stdin closed before sending the startup command'
    else:
        c=gate.wait(interrupted=startup_error)
        reason=startup_error() if c is None else None
    if reason is not None:
        h.results.append(dict(test='generation-advance-reply-loss',result='not run',
                              reason='engine_start failed before fault activation'))
        raise p.failure('engine_start',reason,exit_grace=.1)
    h.event('advance_reply_loss_activated',durable_generation=h.sql('SELECT generation FROM provisiond.startup_generation'))
    h.proxy.close_connection(c,'lost_advance_reply');gate.release()
    p.result('engine_start',ok=False);p.expected_status=71;p.finish()
    assert not any(e.get('event')=='restart_pass_complete' for e in p.events)
    h.results.append(dict(test='generation-advance-reply-loss',result='pass'))


def generation(h,defect=None):
    empty_queue(h)
    # Each exposed engine entry invokes the shared generation-first path. Suppress
    # only old lock-session death delivery so its generation check must refuse it.
    # `w5_superseded` drives the paths that an engine's own loops take (CNF-367).
    paths=['begin'] if defect else ['begin','defer','record_stop']
    for index,path in enumerate(paths):
        active=enqueue(h,'stale-record','stale-record') if path=='record_stop' else None
        p=core_probe(h,defect);old=p.command('engine_start')['value']
        if active: assert p.command('claim')['value']['id']==active
        new=dict(generation=h.sql('UPDATE provisiond.startup_generation SET generation=gen_random_uuid() RETURNING generation').splitlines()[0])
        assert old['generation']!=new['generation']
        marker=len(h.events)
        c=dict(id='00000000-0000-0000-0000-000000000001',tenant='stale',kind='create',number=1)
        if path=='begin': r=p.command('begin',ok=None)
        elif path=='defer':
            # OPS-50: defer's process owner exits even with a live unpolled
            # receipt. Observe that exit rather than requiring API delivery.
            p.send('defer_unpolled '+json.dumps(c,separators=(',',':')))
            refused=p.p.wait(timeout=3)==71
        else:
            p.command('record_stop '+active)
            r=p.command('wait_records',ok=None)
        if path!='defer':refused=not r['ok']
        h.event('stale_generation_observed',path=path,refused=refused,old_generation=old['generation'],new_generation=new['generation'])
        assert refused, 'stale engine generation must refuse transaction'
        p.expected_status=71;p.finish()
        assert any(e.get('event')=='engine_superseded' for e in p.events)
        assert not any(e.get('event')=='whole_transaction_retry' for e in p.events)
        after=[e for e in h.events[marker:] if e.get('event')=='client_observation' and e.get('probe')==p.index]
        if path!='defer':assert any(e['message'].get('event')=='fatal_process_exit' for e in after)
    # CNF-368/369: separate admitted Rust session outside the pool, with test-only
    # disabled statement/idle timeouts, holds a share lock and an uncommitted claim.
    for bound in (500,80):
        empty_queue(h);op=enqueue(h,'share-'+str(bound),'share-'+str(bound))
        old=h.sql('SELECT generation FROM provisiond.startup_generation')
        p=core_probe(h);held=p.command('generation_holder')['value'];assert held['id']==op
        if bound==500:
            n=core_probe(h);n.send('engine_start '+str(bound))
            eventually(lambda:h.sql("SELECT count(*) FROM pg_stat_activity WHERE usename='app' AND wait_event_type='Lock' AND query LIKE '%OPS-15 advance%'")=='1',seconds=1)
            assert h.sql('SELECT generation FROM provisiond.startup_generation')==old
            p.command('commit');assert p.command('await')['value']['outcome']=='acknowledged'
            n.result('engine_start')
            assert h.sql(f"SELECT status FROM provisiond.operations WHERE id='{op}'")=='failed'
            h.event('generation_share_wait_observed',blocked_before_release=True,advanced_after_release=True,claimed_row_swept=True)
            n.finish()
        else:
            env=dict(h.env,**environment(h),**engine_profile(h))
            env['PROVISIOND_STARTUP_WAIT_MS']=str(bound)
            argv=[str(h.target/'debug/engine')]
            r=subprocess.run(argv,env=env,capture_output=True,text=True,timeout=8)
            h.commands.append(dict(command=argv,configuration='contended startup wait',exit_status=r.returncode))
            assert r.returncode==1 and 'engine unavailable after fatal startup' in r.stderr and 'timeout' in r.stderr, 'CNF-369: held generation lock must trigger a loud startup timeout'
            assert h.sql('SELECT generation FROM provisiond.startup_generation')==old, 'CNF-369: contended timeout must leave the generation unchanged'
            assert h.sql(f"SELECT status||':'||claim_number FROM provisiond.operations WHERE id='{op}'")=='queued:0', 'CNF-369: timed-out engine must not claim the operation'
            assert not any(event in r.stdout for event in ('generation_advanced','dispatch_step','external_entry')), 'CNF-369: timed-out engine must not advance or dispatch'
            p.command('commit')
            assert p.command('await')['value']['outcome']=='acknowledged', 'CNF-369: original session must still commit'
            h.event('generation_share_timeout_observed',wait_ms=80,generation_unchanged=True,holder_commit_acknowledged=True,alarm=True)
        p.finish()
    # Numeric validation is exercised by real startup entry attempts, before any
    # session is acquired; the minimum also receives actual server SET replies.
    invalid=(None,'0','-1','NaN','inf','0.4','0.6','1.5','2147483648')
    old=h.sql('SELECT generation FROM provisiond.startup_generation')
    empty_queue(h);unclaimed=enqueue(h,'invalid-start','invalid-start')
    for value in invalid:
        env=dict(h.env,**environment(h),**engine_profile(h))
        if value is None:
            del env['PROVISIOND_STARTUP_WAIT_MS']
        else:
            env['PROVISIOND_STARTUP_WAIT_MS']=value
        argv=[str(h.target/'debug/engine')]
        before=len(h.proxy.connections)
        r=subprocess.run(argv,env=env,capture_output=True,text=True,timeout=8)
        assert r.returncode==1 and 'engine unavailable after fatal startup' in r.stderr, f'CNF-369: invalid bound {value} must refuse startup'
        assert len(h.proxy.connections)==before and not any(event in r.stdout for event in (
            'generation_advanced','dispatch_step','external_entry')), f'CNF-369: invalid bound {value} must refuse before database or provider work'
        assert h.sql('SELECT generation FROM provisiond.startup_generation')==old and h.sql(
            f"SELECT status||':'||claim_number FROM provisiond.operations WHERE id='{unclaimed}'")=='queued:0', f'CNF-369: invalid bound {value} must preserve the generation and unclaimed operation'
        h.commands.append(dict(command=argv,configuration='invalid startup wait',exit_status=r.returncode))
    p=core_probe(h);minimum=p.command('engine_start 1',ok=None)
    applied=[e for e in p.events if e.get('event')=='advance_timeout_settings_applied']
    assert applied and applied[-1]['statement_ms']==applied[-1]['lock_ms']==1, 'CNF-369: one millisecond must set both advance timeouts'
    if not minimum['ok']:p.expected_status=71
    p.finish()
    # UUID choices stay fresh even after reinstalling an earlier value in this
    # isolated history fixture. This does not run a product recovery incident.
    values=[]
    for _ in range(3):
        p=core_probe(h);values.append(p.command('engine_start')['value']['generation']);p.finish()
    h.sql(f"UPDATE provisiond.startup_generation SET generation='{values[0]}'")
    p=core_probe(h);values.append(p.command('engine_start')['value']['generation']);p.finish()
    assert len(set(values))==4
    h.event('fresh_generation_choices_observed',values=values,isolated_restored_value_fixture=True)
    h.results.append(dict(test='ENG-01',result='pass',arms='generation entry paths; held share; wait timeout; fresh UUID after restored value'))


def external(h):
    p=core_probe(h);p.command('engine_start')
    p.command('begin')
    p.command('begin',ok=False)
    for interface in ('provider','rail','rescue'):
        p.command('external '+interface,ok=False)
    gate=h.proxy.arm('store COMMIT','commit_reply')
    marker=len(p.events)
    p.command('commit');c=gate.wait()
    p.command('drop_receipt')
    for interface in ('provider','rail','rescue'):
        p.command('external '+interface,ok=False)
    p.command('begin',ok=False)
    assert not any(e.get('event')=='simulator_effect' for e in p.events)
    gate.release()
    eventually(lambda:any(e.get('event')=='commit_owner_completed' and e.get('session')==c['pid'] for e in p.events[marker:]))
    for interface in ('provider','rail','rescue'):p.command('external '+interface)
    assert len([e for e in p.events if e.get('event')=='simulator_effect'])==3
    # CNF-298 (STO-7): the server ends a transaction that is held open past its bound.
    ended='terminating connection due to idle-in-transaction timeout';log=lambda:(h.root/'primary.log').read_text().count(ended);before=log()
    p.command('begin');open_="SELECT count(*) FROM pg_stat_activity WHERE usename='app' AND state LIKE 'idle in transaction%'"
    assert h.sql(open_)=='1';began=time.monotonic();eventually(lambda:h.sql(open_)=='0');held=time.monotonic()-began
    assert log()==before+1 and held<2.5,(before,log(),held);p.command('commit')
    outcome=p.command('await',ok=None);assert not outcome['ok'] or outcome['value']['outcome']!='acknowledged',outcome
    h.results.append(dict(test='idle-transaction-ended-by-the-server',result='pass'))
    p.finish()
    h.results.append(dict(test='ENG-08',result='pass',arms='provider/rail/rescue and original sent-COMMIT component ownership'))


def stops(h):
    empty_queue(h)
    ids=[enqueue(h,'stop-'+str(n),'stop-'+str(n)) for n in range(3)]
    p=core_probe(h);startup=p.command('engine_start')['value']
    claims=[p.command('claim')['value'] for _ in range(3)]
    assert set(c['id'] for c in claims)==set(ids)
    p.command('execute_pending '+claims[0]['id'])
    eventually(lambda:any(e.get('event')=='simulator_accepted' for e in p.events))
    p.command('execute_return '+claims[1]['id'])
    eventually(lambda:any(e.get('event')=='execute_returned' and e.get('operation')==claims[1]['id'] for e in p.events))
    # Hold the two tenants' actual advisory primitives. The after-return
    # settlement and the earlier cut-off record both see real lock_timeout errors
    # and repeat whole transactions before lock loss; release only after detection.
    holder=tenant_holder(h,[claims[1]['tenant'],claims[2]['tenant']],'stop-records')
    p.command('start_settlement '+claims[1]['id'])
    p.command('record_stop '+claims[2]['id'])
    eventually(lambda:len([e for e in p.events if e.get('event')=='whole_transaction_retry'])>=2,seconds=1.5)
    started=next(e for e in p.events if e.get('event')=='stop_record_started' and e['operation']==claims[2]['id'])
    marker=len(p.events)
    h.sql(f"SELECT pg_terminate_backend({startup['lock_pid']})")
    # OPS-21/47 fixture precondition: wait for client disconnection, not a
    # 200 ms delivery assumption. The already-running 1000 ms record bound
    # and all subsequent stop/settlement assertions remain in force.
    eventually(lambda:any(e.get('event')=='driver_dead' for e in p.events[marker:]))
    p.send('poll_lock')
    eventually(lambda:any(e.get('event')=='startup_lock_lost' for e in p.events))
    holder.stdin.close();assert holder.wait(timeout=5)==0
    h.event('fault_released',fault='tenant_lock_contention',label='stop-records')
    p.result('poll_lock',ok=False);p.expected_status=71;p.finish()
    states={row.split('|')[0]:row.split('|')[1:] for row in h.sql("SELECT id,status,error->>'kind',error->'details'->>'reason' FROM provisiond.operations WHERE id IN ("+','.join("'"+i+"'" for i in ids)+")").splitlines()}
    assert states[claims[0]['id']][:2]==['needs_reconciliation','conflict']
    assert states[claims[1]['id']][:2]==['succeeded','']
    assert h.sql(f"SELECT count(*)||':'||sum(-amount_sats) FROM provisiond.ledger_entries WHERE operation_id='{claims[1]['id']}'")=='2:15'
    assert states[claims[2]['id']][:2]==['failed','conflict']
    starts=[e for e in p.events if e.get('event')=='stop_record_started']
    assert len(starts)==3 and sum(e['operation']==claims[2]['id'] for e in starts)==1
    assert started['bound_ms']==1000
    h.event('lock_loss_records_observed',states=states,records=3,original_pending_bound_ms=1000,exit_status=71)
    h.results.append(dict(test='ENG-02',result='pass',arms='active execute cancellation; after-return outcome; pending record retains bound'))
    # Record timeout and later stop are exits. Neither invents an acknowledgment.
    for mode in ('expiry','later'):
        empty_queue(h);op=enqueue(h,'stop-'+mode,'stop-'+mode)
        p=core_probe(h);p.command('engine_start');p.command('claim')
        gate=h.proxy.arm('OPS-50 first statement','reply')
        p.command('record_stop '+op);gate.wait()
        start=time.monotonic()
        if mode=='expiry':
            p.send('wait_records');assert p.p.wait(timeout=1.5)==71
        else:p.command('later_stop',ok=False)
        p.expected_status=71;p.finish();elapsed=time.monotonic()-start
        if mode=='expiry': assert .8<=elapsed<1.5
        gate.release()
        h.event('stop_record_exit_observed',mode=mode,bound_ms=1000,elapsed_seconds=elapsed,exit_status=71,record_not_observed_landed=True)
    h.results.append(dict(test='stop-record-exits',result='pass',arms='bound expiry and later stop; replication-freeze arm deferred'))


def audit_fault(h):
    p=core_probe(h)
    # Append a corrupted balance fixture without disabling append-only protection.
    h.sql("INSERT INTO provisiond.ledger_entries(tenant_id,seq,kind,amount_sats,balance_after,idempotency_key) VALUES('corrupt-audit',1,'operation_fee_debit',-1,3,'corrupt-fixture')",role='migrator')
    p.command('audit corrupt-audit',ok=False)
    assert h.sql('SELECT ledger_valid FROM provisiond.spending_health')=='f'
    command(p,'admit',request('departed-money','audit-must-refuse'),ok=False)
    p.finish()
    h.results.append(dict(test='ledger-audit-fails-closed',result='pass'))


def licensed_uncertainty(h):
    empty_queue(h);op=enqueue(h,'licensed','licensed',resource=True,offer='licensed-resource')
    p=core_probe(h);p.command('engine_start');c=p.command('claim')['value'];assert c['id']==op
    command(p,'license',c)
    # A generation read licensed this simulator call before the later advance.
    # No new transaction is needed to dispatch what was already licensed.
    advanced=h.sql('UPDATE provisiond.startup_generation SET generation=gen_random_uuid() RETURNING generation').splitlines()[0]
    p.command('external provider')
    assert len([e for e in p.events if e.get('event')=='simulator_effect'])==1
    command(p,'verified',dict(c,external_id='licensed-simulator-resource'),ok=False)
    p.expected_status=71;p.finish()
    assert h.sql(f"SELECT status FROM provisiond.operations WHERE id='{op}'")=='running'
    n=core_probe(h);n.command('engine_start')
    assert h.sql(f"SELECT status FROM provisiond.operations WHERE id='{op}'")=='needs_reconciliation'
    assert h.sql(f"SELECT count(*) FROM provisiond.resource_exclusions WHERE operation_id='{op}'")=='1'
    n.finish()
    h.event('already_licensed_simulator_uncertainty_observed',operation=op,later_generation=advanced,simulated_calls=1,repeated_purchase=False,unresolved_exclusion_retained=True)
    h.results.append(dict(test='licensed-call-uncertainty',result='pass',arms='does not claim automatic reconciliation/ENG-05'))


def advance_warning(h):
    empty_queue(h)
    h.sql("CREATE FUNCTION provisiond.warn_generation_commit() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE WARNING 'generation COMMIT warning fixture'; RETURN NEW; END $$; CREATE CONSTRAINT TRIGGER warn_generation AFTER UPDATE ON provisiond.startup_generation DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION provisiond.warn_generation_commit()",role='migrator')
    p=core_probe(h);p.command('engine_start',ok=False);p.expected_status=71;p.finish()
    assert any(e.get('event')=='driver_notice' and e.get('severity')=='WARNING' for e in p.events)
    assert not any(e.get('event') in ('generation_advanced','restart_pass_complete') for e in p.events)
    h.sql('DROP TRIGGER warn_generation ON provisiond.startup_generation; DROP FUNCTION provisiond.warn_generation_commit()',role='migrator')
    h.results.append(dict(test='generation-advance-warning-fatal',result='pass'))


def tenant_holder(h,tenants,label):
    log=(h.root/('tenant-holder-'+label+'.log')).open('w')
    p=subprocess.Popen(['psql','-XAt','-v','ON_ERROR_STOP=1','-h','127.0.0.1','-p',str(h.ports[0]),'-U','administrator','-d','postgres'],stdin=subprocess.PIPE,stdout=log,stderr=log,text=True,env=h.env)
    log.close();h.extra.append(p)
    sql='BEGIN;'+''.join(" SELECT pg_advisory_xact_lock(1347572814,hashtext('"+t+"'));" for t in sorted(tenants))+'\n'
    p.stdin.write(sql);p.stdin.flush()
    eventually(lambda:h.sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=1347572814 AND granted")==str(len(tenants)))
    h.event('fault_activated',fault='tenant_lock_contention',label=label,tenants=tenants)
    return p


def retry_exhaustion(h):
    empty_queue(h);op=enqueue(h,'retry-bound','retry-bound')
    p=core_probe(h);p.command('engine_start');c=p.command('claim')['value']
    assert c['id']==op
    holder=tenant_holder(h,[c['tenant']],'retry-exhaustion')
    start=time.monotonic()
    command(p,'settle',c,ok=False);p.expected_status=71;p.finish()
    elapsed=time.monotonic()-start
    assert elapsed>=2 and elapsed<3.5
    assert any(e.get('event')=='whole_transaction_retry' for e in p.events)
    holder.stdin.close();assert holder.wait(timeout=5)==0
    assert h.sql(f"SELECT status FROM provisiond.operations WHERE id='{op}'")=='running'
    assert h.sql(f"SELECT count(*) FROM provisiond.ledger_entries WHERE operation_id='{op}'")=='0'
    h.event('store_retry_bound_observed',store_retry_ms=2000,elapsed_seconds=elapsed,exit_status=71,external_repeated=False)
    h.results.append(dict(test='store-retry-lock-timeout-exhaustion',result='pass'))


def startup_contracts(h):
    # STO-55/OPS-49/STO-7 (D-119, D-126): the engine's pools are its workers, one read and three
    # periodic checkouts; with the lock, observer, startup advance and check-message
    # connection, 14 workers need 22 of the 21 ordinary slots and would fit without the
    # message connection; 18 and 25 workers exceed the capacity either way.
    for workers in (14,18,25):
        try:
            r=subprocess.run([str(h.target/'debug/engine')],env=dict(h.env,**environment(h),**engine_profile(h),PROVISIOND_WORKERS=str(workers)),capture_output=True,text=True,timeout=8)
        except subprocess.TimeoutExpired as error:
            raise AssertionError(f'engine with {workers} workers ran past its startup fit check') from error
        assert r.returncode==1 and 'engine pools plus lock, observer, startup advance and check message exceed ordinary PostgreSQL capacity' in r.stderr,(workers,r.returncode,r.stderr[-400:])
        assert 'startup_lock_acquired' not in r.stdout and 'generation_advanced' not in r.stdout
        h.commands.append(dict(command=[str(h.target/'debug/engine')],configuration='oversized engine startup budget',workers=workers,required_ordinary_slots=workers+8,available_ordinary_slots=21,exit_status=r.returncode))
    h.results.append(dict(test='observer-in-startup-capacity',result='pass',arms='dedicated observer and transient advance included before lock/work'))
    r=h.run(['psql','-XAt','-v','ON_ERROR_STOP=1','-h','127.0.0.1','-p',str(h.ports[0]),'-U','app','-d','postgres'],sql='BEGIN READ ONLY; SELECT generation FROM provisiond.startup_generation FOR SHARE;',ok=False)
    assert r.returncode!=0 and 'read-only transaction' in r.stderr
    h.event('provider_licensing_mode_observed',read_only_share_refused=True,engine_share_mode='BEGIN READ WRITE',app_has_generation_update_privilege=True)
    h.results.append(dict(test='startup-configuration-and-licensing-mode',result='pass'))


def second_engine(h):
    """CNF-290 (OPS-47, STO-51, STO-55): an engine at a held startup lock, then at a store it cannot reach."""
    empty_queue(h);op=enqueue(h,'second-engine','second-engine')
    generation=lambda:h.sql('SELECT generation FROM provisiond.startup_generation')
    def start(name,wait):
        with (h.root/f'second-engine-{name}.log').open('w') as output:
            p=subprocess.Popen([str(h.target/'debug/engine')],env=dict(h.env,**dict(environment(h),PROVISIOND_STARTUP_WAIT_MS=str(wait)),**engine_profile(h)),stdout=output,stderr=output,text=True)
        h.extra.append(p);return p,lambda:(h.root/f'second-engine-{name}.log').read_text()
    first=core_probe(h);first.command('engine_start');held=generation()
    began=time.monotonic();p,log=start('refused',500);status=p.wait(timeout=8);waited=time.monotonic()-began
    h.event('second_engine_refused',exit_status=status,waited_ms=round(waited*1000),bound_ms=500)
    assert status==1 and waited>=.5 and 'startup lock refused within wait bound; no work performed' in log(),log()
    assert not any(name in log() for name in ('startup_lock_acquired','generation_advanced','dispatch_step','external_entry')),'CNF-290: a refused engine does no work'
    assert (generation(),h.sql(f"SELECT status||':'||claim_number FROM provisiond.operations WHERE id='{op}'"))==(held,'queued:0')
    empty_queue(h)
    waiting,log=start('released',8000);lock="SELECT count(*) FROM pg_stat_activity WHERE query LIKE 'SELECT pg_try_advisory_lock(%'"
    eventually(lambda:h.sql(lock)=='1');assert waiting.poll() is None and 'startup_lock_acquired' not in log()
    first.finish()
    eventually(lambda:'restart_pass_complete' in log());assert generation()!=held
    waiting.terminate();waiting.wait(timeout=8)
    # STO-55 (OVR-19): the harness is the supervisor and starts the engine as the deployed unit states.
    unit=dict(line.split('=',1) for line in Path('deploy/systemd/provisiond-engine@.service').read_text().splitlines() if '=' in line and not line.startswith('#'))
    assert unit['Restart']=='on-failure';delay=int(unit['RestartSec'].removesuffix('s'))
    limit=int(unit['StartLimitBurst'])
    def supervise(name,returns=None):
        """The starts of one outage: the exit status and the connections of each that failed, and the engine that runs at last."""
        held=generation();h.proxy.refuse_after=len(h.proxy.connections);failed=[]
        try:
            for attempt in range(limit):
                before=len(h.proxy.connections);p,log=start(f'{name}-{attempt}',500)
                eventually(lambda:p.poll() is not None or 'restart_pass_complete' in log())
                if p.poll() is None:break
                failed.append((p.returncode,len(h.proxy.connections)-before));assert '"event":"alarm"' in log(),'CNF-373: each failed start is alarmed'
                assert 'startup_lock_acquired' not in log() and generation()==held,'CNF-290: no work without the store'
                if attempt==returns:h.proxy.refuse_after=None
                if attempt+1<limit:time.sleep(delay*2**attempt)
        finally:h.proxy.refuse_after=None
        h.event('engine_restarts_observed',outage=name,failed_starts=failed,start_limit=limit,first_delay_s=delay)
        return failed,p
    failed,p=supervise('returns',returns=1)
    assert [status for status,_ in failed]==[1,1] and p.poll() is None,failed
    p.terminate();p.wait(timeout=8)
    # CNF-373: an outage that outlasts the policy. The starts stop at the limit, each with one connection.
    failed,p=supervise('lasts');assert failed==[(1,1)]*limit and p.poll()==1,failed
    h.results.append(dict(test='second-engine-at-the-startup-lock',result='pass'))
    h.results.append(dict(test='engine-restarts-follow-the-deployed-policy',result='pass'))


def schema_constraints(h):
    for sql,reason in [
        ('DELETE FROM provisiond.startup_generation','retained state cannot be removed'),
        ('DELETE FROM provisiond.deposits','retained state cannot be removed'),
        ("UPDATE provisiond.tenant_identities SET id='reused'",'retained state cannot be removed'),
        ('INSERT INTO provisiond.startup_generation(singleton) VALUES(false)','check constraint'),
    ]:
        r=h.run(['psql','-XAt','-v','ON_ERROR_STOP=1','-h','127.0.0.1','-p',str(h.ports[0]),'-U','migrator','-d','postgres'],sql=sql,ok=False)
        assert r.returncode!=0 and reason in r.stderr
    assert h.sql('SELECT count(*) FROM provisiond.startup_generation')=='1'
    assert h.sql("SELECT count(*) FROM pg_constraint WHERE contype='f' AND conrelid IN ('provisiond.ledger_entries'::regclass,'provisiond.deposits'::regclass) AND confrelid='provisiond.tenants'::regclass")=='0'
    assert h.sql("SELECT pg_has_role('migrator','pg_read_all_stats','member') OR pg_has_role('migrator','stats_reader','member')")=='f'
    h.results.append(dict(test='schema-retention-constraints',result='pass'))
    # CNF-107 (STO-17): try both duplicate ownership routes at the storage boundary.
    insert="INSERT INTO provisiond.machines(tenant_id,provider_account,external_id,offer_id,kind,state,billing_unit_seconds)"
    for tenant in ('original-owner','other-owner'):
        try:
            h.sql(f"BEGIN; {insert} VALUES('original-owner','ownership-account','ownership-resource','offer','virtual','deleted',0); "
                  f"{insert} VALUES('{tenant}','ownership-account','ownership-resource','offer','virtual','running',0); ROLLBACK;",role='migrator')
        except AssertionError as error:
            assert str(error).startswith('psql exited 3:') and 'machines_provider_account_external_id_key' in str(error), (
                f'CNF-107: unexpected storage error for duplicate external identity under {tenant}')
        else:
            raise AssertionError(f'CNF-107: the store must reject duplicate external identity for {tenant}')
    h.results.append(dict(test='provider-machine-identity-unique',result='pass'))
