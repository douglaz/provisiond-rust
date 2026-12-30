-- D-153, PRV-13b: the outgoing traffic that the provider counted for a machine in its billing month, and
-- when the engine read that counter. D-154: why the machine's deletion was sent.
ALTER TABLE provisiond.machines
    ADD COLUMN traffic_bytes bigint CHECK (traffic_bytes>=0),
    ADD COLUMN traffic_observed_at timestamptz,
    ADD CHECK ((traffic_bytes IS NULL) = (traffic_observed_at IS NULL)),
    -- The allowance that the provider states for this one server.
    ADD COLUMN traffic_allowance_bytes bigint CHECK (traffic_allowance_bytes>=0),
    ADD COLUMN end_reason text CHECK (end_reason IN ('customer','runway_over','rate_outage','traffic_limit','other'));

-- The bound that the customer accepted: the allowance less its headroom. NULL without an allowance.
CREATE FUNCTION provisiond.traffic_limit(terms jsonb) RETURNS bigint LANGUAGE sql IMMUTABLE
SET search_path=pg_catalog AS $$
    SELECT (terms#>>'{offer,traffic_bound,allowance_bytes}')::bigint
          -(terms#>>'{offer,traffic_bound,headroom_bytes}')::bigint $$;

-- D-153: the provider counts by the month and does not say at which hour its month turns. So the counter of
-- an earlier month is never this month's use, and one read in the first six hours cancels nothing.
CREATE FUNCTION provisiond.traffic_month() RETURNS timestamptz LANGUAGE sql STABLE
SET search_path=pg_catalog AS $$
    SELECT date_trunc('month',transaction_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' $$;
CREATE FUNCTION provisiond.traffic_reached(bytes bigint,read_at timestamptz,terms jsonb) RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT COALESCE(bytes>=provisiond.traffic_limit(terms)
        AND read_at>=provisiond.traffic_month()+interval '6 hours',false) $$;

-- D-153: the machines to cancel. An open episode carries the machine's one cancellation (OPS-39), and one
-- reading opens one at most: the worker that found the counter below the bound, or unread, waits for the next.
CREATE VIEW provisiond.traffic_bound_machines AS
SELECT m.id AS machine_id,m.tenant_id,m.traffic_observed_at FROM provisiond.machines m
JOIN provisiond.routable_machines r ON r.id=m.id
WHERE provisiond.traffic_reached(m.traffic_bytes,m.traffic_observed_at,m.native_terms)
  AND NOT EXISTS (SELECT 1 FROM provisiond.episodes e WHERE e.machine_id=m.id
      AND e.reasons ? 'traffic_allowance' AND e.closed_at>=m.traffic_observed_at);

-- D-153: a machine with a bound whose counter nobody could read for the account's stated time.
CREATE VIEW provisiond.traffic_conditions AS
SELECT 'traffic_counter_unread' AS name,m.id::text AS subject,jsonb_build_object('machine',m.id,
    'provider_account',m.provider_account,'read_at',provisiond.wire_time(m.traffic_observed_at)) AS details
FROM provisiond.machines m JOIN provisiond.provider_accounts p ON p.account=m.provider_account
WHERE m.meter_stopped_at IS NULL AND provisiond.traffic_limit(m.native_terms) IS NOT NULL
  AND COALESCE(m.traffic_observed_at,m.created_at)
      +(p.descriptor->>'traffic_unread_seconds')::bigint*interval '1 second'<transaction_timestamp()
UNION ALL
-- The customer was sold a bound from the allowance of the server's type, so a smaller one only alarms.
SELECT 'traffic_allowance_smaller',m.id::text,jsonb_build_object('machine',m.id,'provider_account',m.provider_account,
    'allowance_bytes',m.traffic_allowance_bytes,'limit_bytes',provisiond.traffic_limit(m.native_terms))
FROM provisiond.machines m WHERE m.meter_stopped_at IS NULL
  AND m.traffic_allowance_bytes<(m.native_terms#>>'{offer,traffic_bound,allowance_bytes}')::bigint;
GRANT SELECT ON provisiond.traffic_bound_machines,provisiond.traffic_conditions TO app;

CREATE OR REPLACE VIEW provisiond.machine_views AS SELECT m.id,m.tenant_id,m.created_at,
 jsonb_build_object('id',m.id,'name',m.name,'kind',m.kind,'state',m.state,'state_observed_at',provisiond.wire_time(m.state_observed_at),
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
 'rate_outage_deadline',(SELECT provisiond.wire_time(d.deadline) FROM provisiond.outage_deadlines d WHERE d.machine_id=m.id),
 'effective_cancellation_date',provisiond.wire_time(m.effective_cancellation_date),
 'earliest_cancellation_date',provisiond.wire_time(m.earliest_cancellation_date),
 'created_at',provisiond.wire_time(m.created_at),'updated_at',provisiond.wire_time(m.updated_at)) AS body
 FROM provisiond.machines m LEFT JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open';
