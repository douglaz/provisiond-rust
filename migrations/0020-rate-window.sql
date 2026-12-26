-- STO-49, LDG-4/58/59: one row for each accepted rate observation, stamped with the verdict of its
-- window. The history that only fixtures fed becomes that table and keeps every row. The input that
-- held a fixture's current rate goes: a rate now comes from a pass, or there is none.
DROP VIEW provisiond.exhausted_machines, provisiond.meter_lateness, provisiond.meter_schedule,
    provisiond.current_rates, provisiond.rate_observations;
DROP FUNCTION provisiond.fixture_rate_boundaries(text), provisiond.fixture_rate_at(text,timestamptz);
DROP TABLE provisiond.rates;
DROP FUNCTION provisiond.retain_fixture_rate();
DROP TRIGGER fixture_rate_stamped ON provisiond.fixture_rate_history;
DROP FUNCTION provisiond.stamp_fixture_rate();
ALTER TABLE provisiond.fixture_rate_history RENAME TO rate_observations;
-- LDG-58: the observation's own price, beside the verdict its pass computed over the window.
ALTER TABLE provisiond.rate_observations
    ADD COLUMN rate_num bigint, ADD COLUMN rate_den bigint, ADD COLUMN source text,
    ADD COLUMN haircut_bps bigint, ADD COLUMN minor_scale bigint, ADD COLUMN rounding_version text;
UPDATE provisiond.rate_observations SET rounding_version='ceil-v1',source=value->>'source',
    rate_num=COALESCE((value->>'rate_num')::bigint,window_rate_num),
    rate_den=COALESCE((value->>'rate_den')::bigint,window_rate_den),
    haircut_bps=(value->>'haircut_bps')::bigint,minor_scale=(value->>'minor_scale')::bigint;
ALTER TABLE provisiond.rate_observations DROP COLUMN sequence, DROP COLUMN value, DROP COLUMN available,
    ALTER COLUMN accepted_at DROP DEFAULT, ALTER COLUMN staleness_bound_seconds DROP DEFAULT,
    -- A fixture could retain a row without a price. No later row may lack one.
    ADD CONSTRAINT rate_observation_complete CHECK (rate_num>0 AND rate_den>0 AND source<>''
        AND haircut_bps BETWEEN 0 AND 10000 AND minor_scale BETWEEN 0 AND 18 AND rounding_version<>''
        AND num_nulls(rate_num,rate_den,source,haircut_bps,minor_scale,rounding_version)=0) NOT VALID;
-- STO-49: a later acceptance_order never has an earlier accepted_at, so this is also that order.
CREATE INDEX rate_acceptance ON provisiond.rate_observations(currency,accepted_at,acceptance_order);
-- A stamp is never rewritten: the application may add a row and prune one, and update none.
GRANT SELECT,INSERT,DELETE ON provisiond.rate_observations TO app;

-- LDG-59: the end of the bound of the newest observation accepted by an instant.
CREATE FUNCTION provisiond.rate_fresh_until(c text, t timestamptz) RETURNS timestamptz
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT observed_at+staleness_bound_seconds*interval '1 second' FROM provisiond.rate_observations
    WHERE currency=c AND accepted_at<=t ORDER BY observed_at DESC LIMIT 1
$$;
-- LDG-58/59, effective time: the rate at an instant is the verdict of the last pass accepted by then,
-- while the newest observation accepted by then is inside its own stamped bound.
CREATE FUNCTION provisiond.rate_at(c text, t timestamptz) RETURNS TABLE(value jsonb,available boolean)
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT jsonb_build_object('currency',c,'minor_scale',v.minor_scale,'rate_num',v.window_rate_num,
               'rate_den',v.window_rate_den,'haircut_bps',v.haircut_bps,'source',v.source,
               'observed_at',provisiond.wire_time(v.observed_at)),
           v.window_rate_num IS NOT NULL AND provisiond.rate_fresh_until(c,t)>t
    FROM provisiond.rate_observations v WHERE v.currency=c AND v.accepted_at<=t
    ORDER BY v.acceptance_order DESC LIMIT 1
$$;
-- The first instant after another at which that answer can change: the next acceptance, or the end of
-- the bound that holds now.
CREATE FUNCTION provisiond.rate_next_change(c text, t timestamptz) RETURNS timestamptz
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT LEAST((SELECT min(accepted_at) FROM provisiond.rate_observations WHERE currency=c AND accepted_at>t),
        (SELECT f FROM provisiond.rate_fresh_until(c,t) f WHERE f>t))
$$;
-- STO-37, LDG-64: the start of the outage that covers an instant, replayed from the stamps alone.
-- Null while there is a rate, and where no row was ever accepted. This and the next two functions
-- walk the rows in acceptance order. The first two stop at the answer and always use the index: a
-- history can hold months of passes, and every machine view and sweep asks. A row gives a rate from its acceptance until the next
-- acceptance or until the newest observation accepted by then reaches its bound.
CREATE FUNCTION provisiond.rate_outage_start(c text, instant timestamptz) RETURNS timestamptz
LANGUAGE plpgsql STABLE SET search_path=pg_catalog SET enable_seqscan=off SET enable_sort=off AS $$
DECLARE o record; fresh timestamptz; later timestamptz;
BEGIN
    FOR o IN SELECT accepted_at,window_rate_num FROM provisiond.rate_observations
        WHERE currency=c AND accepted_at<=instant ORDER BY accepted_at DESC,acceptance_order DESC
    LOOP
        IF o.window_rate_num IS NOT NULL AND o.accepted_at<COALESCE(later,'infinity') THEN
            fresh:=provisiond.rate_fresh_until(c,o.accepted_at);
            IF later IS NULL AND fresh>instant THEN
                RETURN NULL;
            ELSIF fresh>o.accepted_at THEN
                RETURN LEAST(fresh,later);
            END IF;
        END IF;
        later:=o.accepted_at;
    END LOOP;
    RETURN later;
END $$;
-- LDG-58/64: the first instant after another at which a pass gave a rate.
CREATE FUNCTION provisiond.rate_return(c text, after timestamptz) RETURNS timestamptz
LANGUAGE plpgsql STABLE SET search_path=pg_catalog SET enable_seqscan=off SET enable_sort=off AS $$
DECLARE o record;
BEGIN
    FOR o IN SELECT accepted_at FROM provisiond.rate_observations r
        WHERE currency=c AND accepted_at>after AND window_rate_num IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM provisiond.rate_observations l
              WHERE l.currency=c AND l.accepted_at=r.accepted_at AND l.acceptance_order>r.acceptance_order)
        ORDER BY accepted_at,acceptance_order
    LOOP
        IF provisiond.rate_fresh_until(c,o.accepted_at)>o.accepted_at THEN
            RETURN o.accepted_at;
        END IF;
    END LOOP;
    RETURN NULL;
END $$;
-- OPS-41 step 3, STO-56: the seconds with a rate between two instants, as in 0004 but in one walk.
CREATE OR REPLACE FUNCTION provisiond.recovery_rate_present(c text, lo timestamptz, hi timestamptz)
RETURNS numeric LANGUAGE plpgsql STABLE SET search_path=pg_catalog AS $$
DECLARE o record; newest timestamptz; fresh timestamptz; total numeric:=0;
BEGIN
    FOR o IN SELECT accepted_at,observed_at,window_rate_num,
            observed_at+staleness_bound_seconds*interval '1 second' AS until,
            lead(accepted_at,1,hi) OVER (ORDER BY acceptance_order) AS later
        FROM provisiond.rate_observations WHERE currency=c AND accepted_at<hi ORDER BY acceptance_order
    LOOP
        IF newest IS NULL OR o.observed_at>newest THEN
            newest:=o.observed_at; fresh:=o.until;
        END IF;
        IF o.window_rate_num IS NOT NULL THEN
            total:=total+greatest(0,extract(epoch FROM LEAST(o.later,fresh)-greatest(o.accepted_at,lo)));
        END IF;
    END LOOP;
    RETURN total;
END $$;
CREATE VIEW provisiond.current_rates AS SELECT c.currency,r.value,r.available
FROM (SELECT DISTINCT currency FROM provisiond.rate_observations) c
CROSS JOIN LATERAL provisiond.rate_at(c.currency,statement_timestamp()) r;

-- LDG-64, WIR-11: when each machine's outage reaches the maximum the operator tolerates. It is
-- computed at every read and stored nowhere. A pay-first machine has none: its whole period is paid
-- at the conversion it accepted (PRV-51). That is each machine of an `lnvps` account: the stored
-- account names its kind, and the driver declares the payment. A century bounds the sum so that the
-- instant exists.
CREATE VIEW provisiond.outage_deadlines AS
SELECT m.id AS machine_id,m.tenant_id,o.start+LEAST((p.descriptor->>'max_rate_outage_seconds')::bigint,3155760000)
           *interval '1 second' AS deadline
FROM provisiond.machines m
JOIN provisiond.provider_accounts p ON p.account=m.provider_account
CROSS JOIN LATERAL (SELECT provisiond.rate_outage_start(
    m.native_terms->'offer'->>'currency',statement_timestamp()) AS start) o
WHERE p.descriptor->>'kind' IS DISTINCT FROM 'lnvps' AND o.start IS NOT NULL;
CREATE OR REPLACE VIEW provisiond.machine_views AS SELECT m.id,m.tenant_id,m.created_at,
 jsonb_build_object('id',m.id,'name',m.name,'kind',m.kind,'state',m.state,'state_observed_at',provisiond.wire_time(m.state_observed_at),
 'region',m.region,'public_ips',m.public_ips,'provider_account',m.provider_account,
 'committed_sats',COALESCE(c.reserved_sats,0),'runway_until',provisiond.wire_time(m.runway_until),
 'network_restriction',jsonb_build_object('status','unknown','source',NULL,'observed_at',NULL),
 'install_strategies',m.install_strategies,'last_install',NULL,
 'rate_outage_deadline',(SELECT provisiond.wire_time(d.deadline) FROM provisiond.outage_deadlines d WHERE d.machine_id=m.id),
 'effective_cancellation_date',provisiond.wire_time(m.effective_cancellation_date),
 'earliest_cancellation_date',provisiond.wire_time(m.earliest_cancellation_date),
 'created_at',provisiond.wire_time(m.created_at),'updated_at',provisiond.wire_time(m.updated_at)) AS body
 FROM provisiond.machines m LEFT JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open';

-- LDG-37, LDG-64, LDG-72: as in 0019, over the renamed history.
CREATE VIEW provisiond.meter_schedule AS
SELECT m.id AS machine_id,m.tenant_id,m.provider_account,c.seconds AS cadence_seconds,t.mark,
       CASE WHEN m.meter_quarantined THEN transaction_timestamp()
            ELSE LEAST(t.mark+c.seconds*interval '1 second',s.stop) END AS due_at
FROM provisiond.machines m
JOIN provisiond.provider_accounts p ON p.account=m.provider_account
CROSS JOIN LATERAL (SELECT max(high_water_mark) AS mark FROM provisiond.meter_totals
    WHERE subject_kind='machine' AND subject_id=m.id) t
CROSS JOIN LATERAL (SELECT CASE WHEN m.state='cancellation_scheduled'
    THEN m.effective_cancellation_date END AS stop) s
CROSS JOIN LATERAL (SELECT LEAST((p.descriptor->>'meter_seconds')::bigint,3155760000) AS seconds) c
WHERE m.meter_stopped_at IS NULL AND m.native_terms IS NOT NULL AND t.mark IS NOT NULL
  AND CASE WHEN m.meter_quarantined THEN EXISTS (
        SELECT 1 FROM provisiond.operator_deficiencies d
        WHERE d.subject_kind='machine' AND d.subject_id=m.id AND d.cause='rate_outage'
          AND d.absorbed_until IS NULL
          AND provisiond.rate_return(d.currency,d.absorbed_from)<=transaction_timestamp())
      ELSE s.stop IS NULL OR t.mark<s.stop END;
CREATE VIEW provisiond.meter_lateness AS
SELECT provider_account,jsonb_build_object('provider_account',provider_account,
       'cadence_seconds',min(cadence_seconds),'machines',count(*),
       'oldest_due_at',provisiond.wire_time(min(due_at))) AS details
FROM provisiond.meter_schedule
WHERE due_at+cadence_seconds*interval '1 second'<transaction_timestamp()
GROUP BY provider_account;
-- STO-54, OPS-39: what both sweeps may still route: a machine not recorded gone, with no open
-- episode, outside a restore's grace.
CREATE VIEW provisiond.routable_machines AS
SELECT m.* FROM provisiond.machines m
WHERE m.meter_stopped_at IS NULL AND m.state<>'deleted'
  AND NOT EXISTS (SELECT 1 FROM provisiond.episodes e
      WHERE e.machine_id=m.id AND e.key='delete' AND e.state<>'closed')
  AND NOT EXISTS (SELECT 1 FROM provisiond.recovery_incidents i
      WHERE i.closed_at IS NULL AND (i.grace_ends_at IS NULL OR i.grace_ends_at>transaction_timestamp()));
-- LDG-13/16/72: as in 0019.
CREATE VIEW provisiond.exhausted_machines AS
SELECT m.id AS machine_id,m.tenant_id,m.runway_until FROM provisiond.routable_machines m
JOIN provisiond.current_rates r ON r.currency=m.native_terms->'offer'->>'currency' AND r.available
WHERE COALESCE(m.runway_until<=transaction_timestamp(),true)
  AND NOT m.meter_quarantined AND m.effective_cancellation_date IS NULL;
-- LDG-64: the machines the outage's bound cancels, whether or not the meter opened a record. An
-- instant reached has passed.
CREATE VIEW provisiond.outage_bound_machines AS
SELECT d.machine_id,d.tenant_id,d.deadline FROM provisiond.outage_deadlines d
JOIN provisiond.routable_machines m ON m.id=d.machine_id
WHERE d.deadline<=statement_timestamp();

-- PRV-13e: how old each stored date is. Every writer of the date passes here, so none can forget it.
ALTER TABLE provisiond.machines ADD COLUMN runway_derived_at timestamptz;
CREATE FUNCTION provisiond.stamp_runway() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog AS $$ BEGIN
    NEW.runway_derived_at=CASE WHEN NEW.runway_until IS NOT NULL THEN transaction_timestamp() END;
    RETURN NEW;
END $$;
CREATE TRIGGER runway_stamped BEFORE INSERT OR UPDATE OF runway_until ON provisiond.machines
    FOR EACH ROW EXECUTE FUNCTION provisiond.stamp_runway();

-- LDG-60: how many passes in a row left a source out, and why. It is a report. The source set comes
-- from the configuration alone (LDG-61), and nothing reads this table to choose a source.
CREATE TABLE provisiond.rate_source_exclusions (
    currency text NOT NULL,
    source text NOT NULL,
    reason text NOT NULL,
    passes bigint NOT NULL CHECK (passes>0),
    since timestamptz NOT NULL,
    PRIMARY KEY (currency,source)
);
GRANT SELECT,INSERT,UPDATE,DELETE ON provisiond.rate_source_exclusions TO app;
-- LDG-60/64: what the alarm pass raises, once an episode. An outage is named by its start, so that
-- the next one alarms again. Three passes in a row, the fewest a window holds, make an exclusion
-- repeated.
CREATE VIEW provisiond.rate_conditions AS
SELECT 'rate_outage' AS name,b.currency||'/'||COALESCE(provisiond.wire_time(s.start),'unknown') AS subject,
       jsonb_build_object('currency',b.currency,'started_at',provisiond.wire_time(s.start),
           'machines',e.machines,'deadline',provisiond.wire_time(e.deadline)) AS details
FROM (SELECT p.descriptor->>'currency' AS currency FROM provisiond.provider_accounts p
      WHERE p.descriptor->>'kind' IS DISTINCT FROM 'lnvps'
      UNION SELECT m.native_terms->'offer'->>'currency' FROM provisiond.machines m
      JOIN provisiond.provider_accounts p ON p.account=m.provider_account
      WHERE m.meter_stopped_at IS NULL AND p.descriptor->>'kind' IS DISTINCT FROM 'lnvps') b
CROSS JOIN LATERAL (SELECT provisiond.rate_outage_start(b.currency,statement_timestamp()) AS start) s
CROSS JOIN LATERAL (SELECT count(d.machine_id) AS machines,min(d.deadline) AS deadline
    FROM provisiond.outage_deadlines d JOIN provisiond.machines m ON m.id=d.machine_id
    WHERE m.meter_stopped_at IS NULL AND m.native_terms->'offer'->>'currency'=b.currency) e
WHERE b.currency<>'BTC' AND NOT COALESCE((SELECT r.available FROM provisiond.rate_at(b.currency,statement_timestamp()) r),false)
UNION ALL
SELECT 'rate_source_excluded',currency||'/'||source,jsonb_build_object('currency',currency,'source',source,
       'reason',reason,'passes',passes,'since',provisiond.wire_time(since))
FROM provisiond.rate_source_exclusions WHERE passes>=3;
GRANT SELECT ON provisiond.current_rates,provisiond.outage_deadlines,provisiond.meter_schedule,
    provisiond.meter_lateness,provisiond.exhausted_machines,provisiond.outage_bound_machines,
    provisiond.rate_conditions TO app;
