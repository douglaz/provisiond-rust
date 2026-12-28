-- STO-37 (ADR-0064): the acceptance time of the qualifying return that ended the row's outage. Null
-- while none is recorded, and on every other cause.
ALTER TABLE provisiond.operator_deficiencies ADD COLUMN outage_ended_at timestamptz
    CONSTRAINT outage_end_cause CHECK (outage_ended_at IS NULL OR cause='rate_outage');
-- The stored history shows the return, or the end stays null.
UPDATE provisiond.operator_deficiencies SET outage_ended_at=provisiond.rate_return(currency,absorbed_from)
WHERE cause='rate_outage' AND absorbed_from IS NOT NULL;
-- What the write that accepts a return has to close or to end.
CREATE INDEX rate_outage_unended ON provisiond.operator_deficiencies(currency)
    WHERE cause='rate_outage' AND (absorbed_until IS NULL OR outage_ended_at IS NULL);

-- LDG-64 (ADR-0064): as in 0024, but a row of an outage that has ended never gives the start: one that
-- carries its end, or one with a charge for a later time. Where no row gives it, the start is the
-- machine's mark, or the end of its latest closed window where that is later, because the operator
-- already bore the time up to there. A row that shows no end counts as the present outage's.
CREATE OR REPLACE FUNCTION provisiond.machine_outage_start(machine uuid, c text, instant timestamptz) RETURNS timestamptz
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT CASE WHEN c<>'BTC' THEN COALESCE(provisiond.rate_outage_start(c,instant),
        CASE WHEN NOT COALESCE((SELECT r.available FROM provisiond.rate_at(c,instant) r),false) THEN COALESCE(
            (SELECT min(d.absorbed_from) FROM provisiond.operator_deficiencies d
             WHERE d.cause='rate_outage' AND d.subject_kind='machine' AND d.subject_id=machine
               AND d.outage_ended_at IS NULL
               AND d.absorbed_from>=COALESCE((SELECT max(e.increment_end) FROM provisiond.ledger_entries e
                   WHERE e.machine_id=machine AND e.kind='usage_debit'),'-infinity')),
            GREATEST((SELECT max(t.high_water_mark) FROM provisiond.meter_totals t
                 WHERE t.subject_kind='machine' AND t.subject_id=machine),
                (SELECT max(d.absorbed_until) FROM provisiond.operator_deficiencies d
                 WHERE d.cause='rate_outage' AND d.subject_kind='machine' AND d.subject_id=machine))) END) END
$$;
