-- LDG-38, LDG-75: the part of a native minor unit that a month's increments have not posted yet, or
-- have posted ahead of use. Its denominator is the machine's accepted period in microseconds.
ALTER TABLE provisiond.meter_totals ADD COLUMN native_carry numeric NOT NULL DEFAULT 0
    CHECK (native_carry > '-Infinity' AND native_carry < 'Infinity' AND native_carry = trunc(native_carry));

-- LDG-37, OVR-19: when the meter must next close an increment for each machine. The cadence is the
-- account's stated `meter_seconds`, the same number PRV-13b's wind-down reserves for. A century
-- bounds it so that the due instant always exists. A machine whose meter stopped, whose scheduled
-- end is already charged or whose meter state is quarantined has none, except that a quarantined
-- machine's open outage still closes once its rate has returned (LDG-64, LDG-72).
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
          AND EXISTS (SELECT 1 FROM provisiond.fixture_rate_boundaries(d.currency) b
              WHERE b.t>d.absorbed_from AND b.t<=transaction_timestamp()
                AND (SELECT r.available FROM provisiond.fixture_rate_at(d.currency,b.t) r)))
      ELSE s.stop IS NULL OR t.mark<s.stop END;

-- LDG-37, CNF-299: the accounts whose meter is more than one cadence behind an increment that fell
-- due, each with the details its alarm episode carries.
CREATE VIEW provisiond.meter_lateness AS
SELECT provider_account,jsonb_build_object('provider_account',provider_account,
       'cadence_seconds',min(cadence_seconds),'machines',count(*),
       'oldest_due_at',provisiond.wire_time(min(due_at))) AS details
FROM provisiond.meter_schedule
WHERE due_at+cadence_seconds*interval '1 second'<transaction_timestamp()
GROUP BY provider_account;
GRANT SELECT ON provisiond.meter_schedule, provisiond.meter_lateness TO app;

-- LDG-13/16/72, STO-54: the machines the exhaustion sweep must route: the stored runway date has
-- passed, equality included, and the currency has a rate. A machine attached while its currency had
-- no rate has no date yet, so the sweep derives one. A pay-first machine ends at its paid date
-- instead (PRV-51). A restore's grace freezes the sweep until it ends, and an open episode already
-- carries the machine's one cancellation (OPS-39).
CREATE VIEW provisiond.exhausted_machines AS
SELECT m.id AS machine_id,m.tenant_id,m.runway_until
FROM provisiond.machines m
JOIN provisiond.current_rates r ON r.currency=m.native_terms->'offer'->>'currency' AND r.available
WHERE COALESCE(m.runway_until<=transaction_timestamp(),true) AND m.meter_stopped_at IS NULL
  AND NOT m.meter_quarantined AND m.effective_cancellation_date IS NULL
  AND NOT EXISTS (SELECT 1 FROM provisiond.episodes e
      WHERE e.machine_id=m.id AND e.key='delete' AND e.state<>'closed')
  AND NOT EXISTS (SELECT 1 FROM provisiond.recovery_incidents i
      WHERE i.closed_at IS NULL AND (i.grace_ends_at IS NULL OR i.grace_ends_at>transaction_timestamp()));
GRANT SELECT ON provisiond.exhausted_machines TO app;
