"""LDG-72: real restore preparation, offline migration and startup alarms."""
import json
from pathlib import Path
import subprocess

from core import RELEASE_HISTORY, binary, environment, offline_migration
from harness import eventually
from w6 import create


REASON = 'migration/import audit: missing evidence, range or high-water failure'
RANGE = 'rounding credit out of range'
HIGH_WATER = 'high-water check failed for a usage debit'


def alarms(stderr):
    return [event for line in stderr.splitlines() if line.lstrip().startswith('{')
            for event in [json.loads(line)] if event.get('event') == 'alarm']


def expected_alarms(component, reasons):
    return [dict(event='alarm', component=component, threshold_ms=0,
                 operator_action_required=True,
                 message=f'LDG-72 meter quarantine for machine {machine}: {reason}')
            for machine, reason in sorted(reasons.items())]


def seed_high_water(h, machine):
    # Retain one historical debit and its reservation decrement. The mark is
    # one second behind the end in that real ledger row's LDG-8 key.
    h.sql(f"""
        BEGIN;
        UPDATE provisiond.meter_totals
           SET high_water_mark=(billing_period||'-01T01:00:00Z')::timestamptz
         WHERE subject_kind='machine' AND subject_id='{machine}';
        INSERT INTO provisiond.ledger_entries
          (tenant_id,seq,kind,amount_sats,balance_after,idempotency_key,machine_id,commitment_id)
        SELECT m.tenant_id,l.seq+1,'usage_debit',-1,l.balance_after-1,
               'usage:machine:'||m.id||':'||t.billing_period||':'||
                 to_char((t.high_water_mark+interval '1 second') AT TIME ZONE 'UTC',
                         'YYYY-MM-DD"T"HH24:MI:SS"Z"'),m.id,c.id
          FROM provisiond.machines m
          JOIN provisiond.meter_totals t ON t.subject_id=m.id AND t.subject_kind='machine'
          JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open'
          CROSS JOIN LATERAL (SELECT seq,balance_after FROM provisiond.ledger_entries
            WHERE tenant_id=m.tenant_id ORDER BY seq DESC LIMIT 1) l
         WHERE m.id='{machine}';
        UPDATE provisiond.commitments SET reserved_sats=reserved_sats-1,version=version+1
         WHERE machine_id='{machine}' AND state='open';
        COMMIT;
    """)


def audit_state(h):
    return json.loads(h.sql("""
        SELECT COALESCE(jsonb_object_agg(m.id, jsonb_build_object(
            'quarantined',m.meter_quarantined,'reason',a.reason,
            'range_failure',EXISTS(SELECT 1 FROM provisiond.meter_totals t
              WHERE t.subject_kind='machine' AND t.subject_id=m.id
                AND (t.credit_num<0 OR t.credit_num>=t.credit_den)),
            'mark_behind',EXISTS(SELECT 1 FROM provisiond.ledger_entries l
              JOIN provisiond.meter_totals t ON t.subject_kind='machine' AND t.subject_id=m.id
                AND t.billing_period=split_part(l.idempotency_key,':',4)
              WHERE l.machine_id=m.id AND l.kind='usage_debit'
                AND t.high_water_mark<
                  substring(l.idempotency_key FROM '^usage:machine:[^:]+:[^:]+:(.+)$')::timestamptz)
        )), '{}') FROM provisiond.machines m
        LEFT JOIN provisiond.meter_alerts a ON a.machine_id=m.id
    """))


def expected_state(machines, *, range_failure=None, mark_behind=None):
    return {machine: dict(quarantined=machine in (range_failure, mark_behind),
                          reason=REASON if machine in (range_failure, mark_behind) else None,
                          range_failure=machine == range_failure, mark_behind=machine == mark_behind)
            for machine in machines}


def lose_commit_reply(h, name, args, env, committed):
    gate = h.proxy.arm('store COMMIT', 'commit_reply')
    try:
        child = subprocess.Popen([str(h.target/'debug'/name), *args], env=env, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        h.extra.append(child)
        connection = gate.wait()
        assert committed(), f'{name} did not commit its meter audit before reply loss'
        h.proxy.close_connection(connection, 'lost_meter_audit_reply')
    finally:
        gate.release()
        h.proxy.gates.remove(gate)
    _, stderr = child.communicate(timeout=12)
    assert child.returncode == 1, (name, child.returncode)
    assert not any('LDG-72 meter quarantine' in event['message'] for event in alarms(stderr))
    h.event('meter_audit_commit_reply_lost', component=name, exit_status=child.returncode)


def prepare_audit(w, predecessor=None, *, lose_reply=False):
    from w7 import establish, wait_for_recovery_checkout

    wait_for_recovery_checkout(w.h)
    incident, _ = establish(w, predecessor=predecessor)
    return incident, prepare_incident(w, incident, lose_reply=lose_reply)


def prepare_incident(w, incident, *, lose_reply=False):
    from w7 import record

    h = w.h
    previous = h.env
    h.env = dict(previous, **environment(h), PROVISIOND_COMPONENTS_STOPPED='yes')
    try:
        if lose_reply:
            lose_commit_reply(h, 'recovery', ['prepare'], h.env,
                              lambda: record(w)['steps_completed'] == 1)
        result = h.run([str(h.target/'debug/recovery'), 'prepare'], timeout=12)
    finally:
        h.env = previous
    prepared = record(w)
    assert json.loads(result.stdout) == prepared
    assert prepared['id'] == incident and prepared['steps_completed'] == 1
    return alarms(result.stderr)


def stage_release_two(h, archived='audit_seed'):
    # Keep the real simulator machines and their retained records in a schema-2
    # fixture. Nothing executes an older service or changes the shipped SQL.
    h.sql(f'ALTER SCHEMA provisiond RENAME TO {archived}; CREATE SCHEMA provisiond AUTHORIZATION migrator;')
    migrations = [Path('migrations')/name for name in ('0001-core.sql', '0002-local-service.sql')]
    h.sql(f"""
        CREATE TABLE provisiond.schema_migrations
          (version bigint PRIMARY KEY, semantics bigint NOT NULL,
           completed_at timestamptz NOT NULL DEFAULT transaction_timestamp());
        INSERT INTO provisiond.schema_migrations
          SELECT version,semantics,completed_at FROM {archived}.schema_migrations WHERE version<=2;
    """ + '\n'.join(path.read_text() for path in migrations), role='migrator')
    tables = ('tenant_identities', 'tenants', 'provider_accounts',
              'tenant_provider_accounts', 'offer_listings', 'rates', 'deposits', 'ledger_entries',
              'machines', 'commitments', 'operations', 'meter_totals')
    for table in tables:
        columns = h.sql(f"""
            SELECT string_agg(quote_ident(column_name),',' ORDER BY ordinal_position)
              FROM information_schema.columns
             WHERE table_schema='provisiond' AND table_name='{table}'
        """)
        assert columns, table
        h.sql(f'INSERT INTO provisiond.{table}({columns}) SELECT {columns} FROM {archived}.{table}')
    assert h.sql("SELECT string_agg(version::text,',' ORDER BY version) FROM provisiond.schema_migrations") == '1,2'
    assert h.sql("SELECT to_regclass('provisiond.meter_alerts') IS NULL") == 't'


def migrate_audit(h, range_failure=None, *, lose_reply=False):
    if range_failure:
        # Schema 2 has no rounding-credit column. Inject the range fault when
        # the real release adds that column and before its audit can run.
        h.sql(f"""
            CREATE FUNCTION fixture.inject_meter_range() RETURNS event_trigger
            LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_event_trigger_ddl_commands()
                           WHERE objid='provisiond.meter_totals'::regclass)
                   AND EXISTS (SELECT 1 FROM pg_attribute
                               WHERE attrelid='provisiond.meter_totals'::regclass
                                 AND attname='credit_num' AND NOT attisdropped) THEN
                    UPDATE provisiond.meter_totals SET credit_num=credit_den
                     WHERE subject_kind='machine' AND subject_id='{range_failure}';
                END IF;
            END $$;
            CREATE EVENT TRIGGER audit_range_fixture ON ddl_command_end WHEN TAG IN ('ALTER TABLE')
              EXECUTE FUNCTION fixture.inject_meter_range();
        """)
    try:
        if lose_reply:
            with offline_migration(h):
                lose_commit_reply(h, 'migrate', [], dict(h.env, **environment(h, 'migrator')),
                                  lambda: h.sql('SELECT max(version) FROM provisiond.schema_migrations') == '3')
        result = binary(h, 'migrate', role='migrator')
    finally:
        if range_failure:
            h.sql('DROP EVENT TRIGGER audit_range_fixture; DROP FUNCTION fixture.inject_meter_range();')
    history = h.sql('SELECT json_agg(json_build_array(version,semantics) ORDER BY version) FROM provisiond.schema_migrations')
    assert json.loads(history) == RELEASE_HISTORY, history
    return alarms(result.stderr)


def meter_audit_alarms(w):
    from w7 import bootstrap, promote

    h = w.h
    healthy, bad_range, bad_mark = [create(w, 'audit-'+kind)[2]
                                  for kind in ('healthy', 'range', 'mark')]
    machines = (healthy, bad_range, bad_mark)
    promote(w)
    bootstrap(w)
    predecessor, healthy_alarms = prepare_audit(w)
    assert audit_state(h) == expected_state(machines)

    h.sql(f"UPDATE provisiond.meter_totals SET credit_num=credit_den WHERE subject_id='{bad_range}'")
    seed_high_water(h, bad_mark)
    expected = expected_state(machines, range_failure=bad_range, mark_behind=bad_mark)
    predecessor, restored = prepare_audit(w, predecessor)
    assert audit_state(h) == expected
    incident, restore_retry = prepare_audit(w, predecessor, lose_reply=True)
    assert audit_state(h) == expected

    # The retry uses the same reporter as serving startup. The retained alarm
    # must survive a real refusal of the optional detailed ledger read.
    h.sql('REVOKE SELECT ON provisiond.ledger_entries FROM app')
    try:
        assert h.sql("SELECT has_table_privilege('app','provisiond.ledger_entries','SELECT')") == 'f'
        retained = prepare_incident(w, incident)
        h.event('meter_alarm_detail_refused', component='recovery')
    finally:
        h.sql('GRANT SELECT ON provisiond.ledger_entries TO app')

    stage_release_two(h)
    migrated = migrate_audit(h, range_failure=bad_range)
    assert audit_state(h) == expected
    stage_release_two(h, archived='audit_seed_retry')
    migration_retry = migrate_audit(h, range_failure=bad_range, lose_reply=True)
    assert audit_state(h) == expected
    reasons = {bad_range: RANGE, bad_mark: HIGH_WATER}
    observed = dict(healthy_restore=healthy_alarms, failed_restore=restored, migration=migrated,
                    restore_retry=restore_retry, migration_retry=migration_retry, retained=retained)
    required = dict(healthy_restore=[],
                    failed_restore=expected_alarms('recovery', reasons), migration=expected_alarms('migrate', reasons),
                    restore_retry=expected_alarms('recovery', reasons), migration_retry=expected_alarms('migrate', reasons),
                    retained=expected_alarms('recovery', dict.fromkeys(reasons, REASON)))
    h.event('w7_causal_trace', scenario=w.case, machines=expected, observed=observed, required=required)
    assert observed == required, ('LDG-72 meter quarantine operator alarms', observed, required)


def meter_audit_startup(w):
    from w7 import bootstrap, establish, operator, promote, record, wait_for_recovery_checkout

    h = w.h
    healthy, corrupted = [create(w, 'startup-'+kind)[2] for kind in ('healthy', 'corrupted')]
    machines = (healthy, corrupted)
    promote(w)
    bootstrap(w)

    def prepare_and_start(predecessor, failure=None):
        reasons = {failure: RANGE} if failure else {}
        wait_for_recovery_checkout(h)
        incident, _ = establish(w, predecessor=predecessor)
        operator(w, 'prepare', expected_alarms=expected_alarms('recovery', reasons))
        assert record(w)['steps_completed'] == 1
        state = expected_state(machines, range_failure=failure)
        assert audit_state(h) == state

        w.quiesced = False
        engine = w.start_engine()
        eventually(lambda: record(w)['steps_completed'] == 2)
        w.launch_api()
        api = w.api
        eventually(lambda: record(w)['steps_completed'] == 3)
        w.stop_engine()
        w.stop_api()
        w.quiesced = True
        assert audit_state(h) == state
        observed = dict(engine=alarms(engine.error.read_text()), api=alarms(api.error.read_text()))
        required = {component: expected_alarms(component, reasons) for component in ('engine', 'api')}
        h.event('w7_causal_trace', scenario=w.case, incident=incident, machines=state,
                observed=observed, required=required)
        assert observed == required, ('LDG-72 startup operator alarms', observed, required)
        return incident

    predecessor = prepare_and_start(None)
    h.sql(f"UPDATE provisiond.meter_totals SET credit_num=credit_den WHERE subject_id='{corrupted}'")
    prepare_and_start(predecessor, corrupted)

