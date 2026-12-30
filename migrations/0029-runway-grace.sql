-- D-181: the runway grace. The paid runway of a machine is over, the server is switched off, and its disk is
-- kept for a while at the operator's cost. It has nothing to do with a restore's grace (STO-56).
CREATE TABLE provisiond.runway_graces (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    machine_id uuid NOT NULL REFERENCES provisiond.machines,
    -- Written once, when the grace begins.
    paid_until timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    delete_at timestamptz NOT NULL,
    -- The customer pays for no time after this: the latest end that the reservation holds money for, and then the
    -- reading that showed the server off. `settled_at` is when the rest of the reservation went back.
    charge_until timestamptz NOT NULL,
    -- How long a switch may take before it is an alarm: the account's wind-down when the grace began.
    patience_seconds bigint NOT NULL CHECK (patience_seconds>0),
    settled_at timestamptz,
    -- The switching off: the first request, and the reading that proved it.
    shutdown_at timestamptz,
    off_at timestamptz,
    -- The revival that a customer bought, and the first request to switch on for it.
    revive_at timestamptz,
    revive_sats bigint CHECK (revive_sats>0),
    poweron_at timestamptz,
    -- When the server is looked at next. NULL while it is off and is to stay off.
    step_at timestamptz DEFAULT transaction_timestamp(),
    -- When the engine last looked after this row, and when it last found that an extension would have been
    -- refused for a reason on the operator's side.
    watched_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    refused_at timestamptz,
    -- The server runs again for its customer, or is gone.
    closed_at timestamptz,
    CHECK (paid_until<=ends_at AND ends_at<=delete_at),
    CHECK ((revive_at IS NULL)=(revive_sats IS NULL))
);
CREATE UNIQUE INDEX runway_grace_open ON provisiond.runway_graces(machine_id) WHERE closed_at IS NULL;
GRANT SELECT,INSERT,UPDATE ON provisiond.runway_graces TO app;
CREATE FUNCTION provisiond.in_runway_grace(machine uuid) RETURNS boolean LANGUAGE sql STABLE
SET search_path=pg_catalog AS $$
    SELECT EXISTS(SELECT 1 FROM provisiond.runway_graces WHERE machine_id=machine AND closed_at IS NULL) $$;

-- LDG-31/64/75, D-181: the time that the operator bears in a grace is a span, like that of a closed rate outage.
ALTER TABLE provisiond.operator_deficiencies DROP CONSTRAINT deficiency_outage_seconds,
    DROP CONSTRAINT operator_deficiencies_check1;
ALTER TABLE provisiond.operator_deficiencies ADD CONSTRAINT deficiency_outage_seconds CHECK (CASE
    WHEN cause NOT IN ('rate_outage','runway_grace')
        THEN absorbed_from IS NULL AND absorbed_until IS NULL AND absorbed_seconds=0
    WHEN absorbed_from IS NULL THEN false
    WHEN absorbed_until IS NULL THEN absorbed_seconds=0 AND cause='rate_outage'
    ELSE absorbed_until>=absorbed_from
        AND absorbed_seconds=ceil(extract(epoch FROM absorbed_until-absorbed_from)) END);
CREATE OR REPLACE VIEW provisiond.provider_cost_records AS
SELECT 'ledger_entry'::text AS record,l.id AS record_id,l.kind AS cause,
       COALESCE(m.provider_account,p.provider_account) AS provider_account,
       l.native_currency AS currency,
       CASE WHEN l.native_currency='BTC' AND l.rate_den>0
            THEN round(l.native_minor*l.rate_num*1000/l.rate_den)
            ELSE l.native_minor END AS native_minor,
       COALESCE(l.billing_period,to_char(l.created_at AT TIME ZONE 'UTC','YYYY-MM')) AS month,
       NULL::timestamptz AS absorbed_from,NULL::timestamptz AS absorbed_until,NULL::jsonb AS native_terms,
       EXISTS (SELECT 1 FROM provisiond.pay_first_order_costs c
               WHERE c.discharged AND c.record='ledger_entry' AND c.record_id=l.id) AS discharged
FROM provisiond.ledger_entries l
LEFT JOIN provisiond.machines m ON m.id=l.machine_id
LEFT JOIN provisiond.pay_first_orders p ON p.operation_id=l.operation_id
WHERE l.kind IN ('usage_debit','setup_fee_debit','operation_fee_debit','first_unit_debit','correction')
  AND l.native_minor IS NOT NULL AND l.native_currency IS NOT NULL
UNION ALL
SELECT 'deficiency',d.id,d.cause,d.provider_account,d.currency,
       CASE WHEN d.currency='BTC' AND d.rate_den>0
            THEN round(d.native_minor*d.rate_num*1000/d.rate_den)
            ELSE d.native_minor END,
       to_char(d.opened_at AT TIME ZONE 'UTC','YYYY-MM'),
       CASE WHEN w.span THEN COALESCE(d.absorbed_from,d.opened_at) END,
       CASE WHEN w.span THEN d.absorbed_until END,
       CASE WHEN w.span THEN m.native_terms END,
       EXISTS (SELECT 1 FROM provisiond.pay_first_order_costs c
               WHERE c.discharged AND c.record='deficiency' AND c.record_id=d.id)
FROM provisiond.operator_deficiencies d
CROSS JOIN LATERAL (SELECT d.cause IN ('rate_outage','runway_grace') AS span) w
LEFT JOIN provisiond.machines m ON m.id=d.machine_id
WHERE d.cause IN ('clamp_overflow','rate_outage','runway_grace','unrecoverable_setup_fee','unrecoverable_first_unit');

-- LDG-37: as in 0020, and nothing falls due after the time that the customer pays for.
CREATE OR REPLACE VIEW provisiond.meter_schedule AS
SELECT m.id AS machine_id,m.tenant_id,m.provider_account,c.seconds AS cadence_seconds,t.mark,
       CASE WHEN m.meter_quarantined THEN transaction_timestamp()
            ELSE LEAST(t.mark+c.seconds*interval '1 second',s.stop) END AS due_at
FROM provisiond.machines m
JOIN provisiond.provider_accounts p ON p.account=m.provider_account
LEFT JOIN provisiond.runway_graces g ON g.machine_id=m.id AND g.closed_at IS NULL
CROSS JOIN LATERAL (SELECT max(high_water_mark) AS mark FROM provisiond.meter_totals
    WHERE subject_kind='machine' AND subject_id=m.id) t
CROSS JOIN LATERAL (SELECT LEAST(g.charge_until,CASE WHEN m.state='cancellation_scheduled'
    THEN m.effective_cancellation_date END) AS stop) s
CROSS JOIN LATERAL (SELECT LEAST((p.descriptor->>'meter_seconds')::bigint,3155760000) AS seconds) c
WHERE m.meter_stopped_at IS NULL AND m.native_terms IS NOT NULL AND t.mark IS NOT NULL
  AND CASE WHEN m.meter_quarantined THEN EXISTS (
        SELECT 1 FROM provisiond.operator_deficiencies d
        WHERE d.subject_kind='machine' AND d.subject_id=m.id AND d.cause='rate_outage'
          AND d.absorbed_until IS NULL
          AND provisiond.rate_return(d.currency,d.absorbed_from)<=transaction_timestamp())
      ELSE s.stop IS NULL OR t.mark<s.stop END;

-- LDG-13/16/64/72, D-153: as in 0020 and 0027, without the machines in a runway grace. That grace has an end of
-- its own, so no other bound ends one, and no bound of theirs is shown.
CREATE OR REPLACE VIEW provisiond.exhausted_machines AS
SELECT m.id AS machine_id,m.tenant_id,m.runway_until FROM provisiond.routable_machines m
JOIN provisiond.current_rates r ON r.currency=m.native_terms->'offer'->>'currency' AND r.available
WHERE COALESCE(m.runway_until<=transaction_timestamp(),true)
  AND NOT m.meter_quarantined AND m.effective_cancellation_date IS NULL
  AND NOT provisiond.in_runway_grace(m.id);
CREATE OR REPLACE VIEW provisiond.outage_deadlines AS
SELECT m.id AS machine_id,m.tenant_id,o.start+LEAST((p.descriptor->>'max_rate_outage_seconds')::bigint,3155760000)
           *interval '1 second' AS deadline
FROM provisiond.machines m
JOIN provisiond.provider_accounts p ON p.account=m.provider_account
CROSS JOIN LATERAL (SELECT provisiond.machine_outage_start(m.id,
    m.native_terms->'offer'->>'currency',statement_timestamp()) AS start) o
WHERE p.descriptor->>'kind' IS DISTINCT FROM 'lnvps' AND o.start IS NOT NULL
  AND NOT provisiond.in_runway_grace(m.id);
CREATE OR REPLACE VIEW provisiond.traffic_bound_machines AS
SELECT m.id AS machine_id,m.tenant_id,m.traffic_observed_at FROM provisiond.machines m
JOIN provisiond.routable_machines r ON r.id=m.id
WHERE provisiond.traffic_reached(m.traffic_bytes,m.traffic_observed_at,m.native_terms)
  AND NOT EXISTS (SELECT 1 FROM provisiond.episodes e WHERE e.machine_id=m.id
      AND e.reasons ? 'traffic_allowance' AND e.closed_at>=m.traffic_observed_at)
  AND NOT provisiond.in_runway_grace(m.id);

-- D-182: the machines whose grace is over. The deletion waits until an hour after the last moment at which the
-- operator's side would have refused an extension, and never more than a day for that. After a stop of the engine
-- (three minutes, as in the engine) it waits until the engine has noted it, whichever of its loops runs first.
-- The worker tests it again before it fences a deletion.
CREATE VIEW provisiond.runway_grace_ends AS
SELECT g.machine_id,g.delete_at,LEAST(g.delete_at+interval '24 hours',GREATEST(g.delete_at,g.refused_at+interval '1 hour',
    CASE WHEN g.watched_at<=transaction_timestamp()-interval '180 seconds' THEN 'infinity'::timestamptz END)) AS deletes_from
FROM provisiond.runway_graces g WHERE g.closed_at IS NULL AND g.revive_at IS NULL;
CREATE VIEW provisiond.runway_grace_over_machines AS
SELECT e.machine_id,m.tenant_id,e.delete_at FROM provisiond.runway_grace_ends e
JOIN provisiond.routable_machines m ON m.id=e.machine_id WHERE e.deletes_from<=transaction_timestamp();
-- What an operator has to know at once.
CREATE VIEW provisiond.runway_grace_conditions AS
SELECT c.name,g.id||COALESCE('/'||provisiond.wire_time(g.revive_at),'') AS subject,jsonb_build_object('machine',m.id,
    'provider_account',m.provider_account,'since',provisiond.wire_time(c.since),'delete_at',provisiond.wire_time(g.delete_at)) AS details
FROM provisiond.runway_graces g JOIN provisiond.machines m ON m.id=g.machine_id
CROSS JOIN LATERAL (SELECT g.patience_seconds*interval '1 second' AS patience) w
CROSS JOIN LATERAL (
    SELECT 'runway_grace_not_off' AS name,g.charge_until AS since WHERE g.off_at IS NULL
        AND GREATEST(g.charge_until,COALESCE(g.shutdown_at+w.patience,transaction_timestamp()))
            <transaction_timestamp()
    UNION ALL
    SELECT 'runway_revival_failed',g.revive_at
    WHERE g.revive_at+w.patience<transaction_timestamp()) c
WHERE g.closed_at IS NULL;
GRANT SELECT ON provisiond.runway_grace_ends,provisiond.runway_grace_over_machines,provisiond.runway_grace_conditions TO app;

-- D-183: `grace` is there until an extension revives the machine or the deletion is fenced, and at no other time. An
-- account pass can see the server running before the revival is recorded with the new date: until then it is stopped.
CREATE OR REPLACE VIEW provisiond.machine_views AS SELECT m.id,m.tenant_id,m.created_at,
 jsonb_build_object('id',m.id,'name',m.name,'kind',m.kind,'state',CASE WHEN EXISTS(SELECT 1 FROM provisiond.runway_graces g WHERE g.machine_id=m.id
   AND g.closed_at IS NULL AND g.revive_at IS NOT NULL AND g.off_at IS NOT NULL) THEN 'stopped' ELSE m.state END,'state_observed_at',provisiond.wire_time(m.state_observed_at),
 'region',m.region,'public_ips',m.public_ips,'provider_account',m.provider_account,
 'committed_sats',COALESCE(c.reserved_sats,0),'runway_until',provisiond.wire_time(m.runway_until),
 'network_restriction',jsonb_build_object(
   'status',CASE WHEN m.provider_restricted THEN 'restricted' ELSE 'unknown' END,
   'source',CASE WHEN m.provider_restricted THEN 'provider_api' END,
   'observed_at',CASE WHEN m.provider_restricted THEN provisiond.wire_time(m.provider_observed_at) END),
 'install_strategies',m.install_strategies,'last_install',NULL,
 'traffic',CASE WHEN provisiond.traffic_limit(m.native_terms) IS NOT NULL THEN jsonb_build_object(
   'limit_bytes',provisiond.traffic_limit(m.native_terms),
   'used_bytes',CASE WHEN m.traffic_observed_at>=provisiond.traffic_month() THEN m.traffic_bytes END,
   'observed_at',CASE WHEN m.traffic_observed_at>=provisiond.traffic_month()
       THEN provisiond.wire_time(m.traffic_observed_at) END) END,
 'end_reason',CASE WHEN m.meter_stopped_at IS NOT NULL OR m.destroy_committed IS NOT NULL THEN m.end_reason END,
 'grace',(SELECT jsonb_build_object('ends_at',provisiond.wire_time(g.ends_at)) FROM provisiond.runway_graces g
   WHERE g.machine_id=m.id AND g.closed_at IS NULL AND g.revive_at IS NULL AND m.destroy_committed IS NULL),
 'rate_outage_deadline',(SELECT provisiond.wire_time(d.deadline) FROM provisiond.outage_deadlines d WHERE d.machine_id=m.id),
 'effective_cancellation_date',provisiond.wire_time(m.effective_cancellation_date),
 'earliest_cancellation_date',provisiond.wire_time(m.earliest_cancellation_date),
 'created_at',provisiond.wire_time(m.created_at),'updated_at',provisiond.wire_time(m.updated_at)) AS body
 FROM provisiond.machines m LEFT JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open';
