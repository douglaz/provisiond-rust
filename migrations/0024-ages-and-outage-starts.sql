-- LDG-59, STO-49 (ADR-0061): a row's stamp is the time that its oldest counted quote had left. A quote
-- in its last second leaves none, and such a row gives no rate.
ALTER TABLE provisiond.rate_observations
    DROP CONSTRAINT fixture_rate_history_staleness_bound_seconds_check,
    ADD CONSTRAINT rate_observation_stamp CHECK (staleness_bound_seconds>=0);

-- STO-37, LDG-64: as in 0020, but null as well where rows exist and none of them ever gave a rate. The
-- history then holds no start, as where the currency has no row.
CREATE OR REPLACE FUNCTION provisiond.rate_outage_start(c text, instant timestamptz) RETURNS timestamptz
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
    RETURN NULL;
END $$;

-- LDG-64: the start of the outage that covers an instant, for one machine. Where the history gives none
-- it is the instant through which the machine was last charged: the start of its earliest outage row
-- with no charge for any later time, or else its mark. Null while there is a rate. BTC needs none
-- (LDG-4). The machine view, the sweep and the worker all read it through `outage_deadlines`, and the
-- meter opens its row at the mark that this reads.
CREATE INDEX usage_charged_through ON provisiond.ledger_entries(machine_id,increment_end DESC)
    WHERE kind='usage_debit';
CREATE INDEX rate_outage_subject ON provisiond.operator_deficiencies(subject_id,absorbed_from)
    WHERE cause='rate_outage';
CREATE FUNCTION provisiond.machine_outage_start(machine uuid, c text, instant timestamptz) RETURNS timestamptz
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT CASE WHEN c<>'BTC' THEN COALESCE(provisiond.rate_outage_start(c,instant),
        CASE WHEN NOT COALESCE((SELECT r.available FROM provisiond.rate_at(c,instant) r),false) THEN COALESCE(
            (SELECT min(d.absorbed_from) FROM provisiond.operator_deficiencies d
             WHERE d.cause='rate_outage' AND d.subject_kind='machine' AND d.subject_id=machine
               AND d.absorbed_from>=COALESCE((SELECT max(e.increment_end) FROM provisiond.ledger_entries e
                   WHERE e.machine_id=machine AND e.kind='usage_debit'),'-infinity')),
            (SELECT max(t.high_water_mark) FROM provisiond.meter_totals t
             WHERE t.subject_kind='machine' AND t.subject_id=machine)) END) END
$$;
CREATE OR REPLACE VIEW provisiond.outage_deadlines AS
SELECT m.id AS machine_id,m.tenant_id,o.start+LEAST((p.descriptor->>'max_rate_outage_seconds')::bigint,3155760000)
           *interval '1 second' AS deadline
FROM provisiond.machines m
JOIN provisiond.provider_accounts p ON p.account=m.provider_account
CROSS JOIN LATERAL (SELECT provisiond.machine_outage_start(m.id,
    m.native_terms->'offer'->>'currency',statement_timestamp()) AS start) o
WHERE p.descriptor->>'kind' IS DISTINCT FROM 'lnvps' AND o.start IS NOT NULL;

-- LDG-40, OVR-19 (ADR-0062): when the last counted check began. Null until there is one.
ALTER TABLE provisiond.funding_health ADD COLUMN solvency_checked_at timestamptz;
-- LDG-40, API-7: the verdict and whether it is too old, from the caller's snapshot and at its instant.
-- A time later than that instant has no known age, so it does not serve either.
CREATE FUNCTION provisiond.solvency_verdict(max_age_seconds bigint) RETURNS TABLE(halted boolean,stale boolean)
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT solvency_halt,COALESCE(extract(epoch FROM statement_timestamp()-solvency_checked_at)
        NOT BETWEEN 0 AND max_age_seconds,true)
    FROM provisiond.funding_health WHERE singleton
$$;
