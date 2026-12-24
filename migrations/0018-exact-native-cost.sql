-- STO-12/13, LDG-31/38/75, STO-37: retain exact elapsed native costs on both
-- sides of a clamp. The satoshi ledger and the HTTP monetary range stay bounded.
DROP VIEW provisiond.provider_cost_records, provisiond.pay_first_open_exposures,
          provisiond.pay_first_uncovered_cost, provisiond.pay_first_order_costs;

ALTER TABLE provisiond.ledger_entries
    ALTER COLUMN native_minor TYPE numeric,
    ADD CONSTRAINT ledger_entries_native_minor_whole CHECK
      (native_minor > '-Infinity' AND native_minor < 'Infinity' AND native_minor = trunc(native_minor));
ALTER TABLE provisiond.operator_deficiencies
    ALTER COLUMN native_minor TYPE numeric,
    ADD CONSTRAINT operator_deficiencies_native_minor_whole CHECK
      (native_minor > '-Infinity' AND native_minor < 'Infinity' AND native_minor = trunc(native_minor));

-- LDG-75: the first-unit and setup cost records matched to each order, derived at read
-- time. BTC amounts are millisatoshis under the identity that recorded them (LDG-4).
CREATE VIEW provisiond.pay_first_order_costs AS
SELECT a.operation_id,a.provider_account,c.record,c.record_id,c.cause,c.currency,
       CASE WHEN c.currency='BTC' AND c.rate_den>0
            THEN round(c.native_minor*c.rate_num*1000/c.rate_den)
            ELSE c.native_minor END AS native_minor,
       c.month,a.discharged
FROM provisiond.pay_first_attribution a
CROSS JOIN LATERAL (
    SELECT 'ledger_entry' AS record,l.id AS record_id,l.kind AS cause,l.native_currency AS currency,
           l.native_minor,l.rate_num,l.rate_den,
           COALESCE(l.billing_period,to_char(l.created_at AT TIME ZONE 'UTC','YYYY-MM')) AS month
    FROM provisiond.ledger_entries l
    WHERE l.tenant_id=a.tenant_id
      AND l.idempotency_key IN ('first_unit_debit:'||a.operation_id,'setup_fee_debit:'||a.operation_id)
    UNION ALL
    SELECT 'deficiency',d.id,d.cause,d.currency,d.native_minor,d.rate_num,d.rate_den,
           to_char(d.opened_at AT TIME ZONE 'UTC','YYYY-MM')
    FROM provisiond.operator_deficiencies d
    WHERE d.operation_id=a.operation_id AND d.provider_account=a.provider_account
      AND (d.cause IN ('unrecoverable_first_unit','unrecoverable_setup_fee')
           OR d.idempotency_key IN ('first_unit_debit:'||a.operation_id,'setup_fee_debit:'||a.operation_id))
) c;

-- LDG-75: order coverage. A discharged order leaves accrual and covers no other charge
-- in its month; every other matched cost stays uncovered.
CREATE VIEW provisiond.pay_first_uncovered_cost AS
SELECT provider_account,currency,month,sum(native_minor) AS native_minor
FROM provisiond.pay_first_order_costs WHERE NOT discharged
GROUP BY provider_account,currency,month;

-- LDG-39: retain exposure from older paid markers whose cost was never booked.
CREATE VIEW provisiond.pay_first_open_exposures AS
SELECT p.operation_id,p.tenant_id,p.provider_account
FROM provisiond.pay_first_orders p
WHERE EXISTS (SELECT 1 FROM provisiond.pay_first_steps s
              WHERE s.operation_id=p.operation_id AND s.step='invoice_requested')
  AND NOT EXISTS (
      SELECT 1 FROM provisiond.pay_first_steps s
      WHERE s.operation_id=p.operation_id AND s.step='exposure_closed'
        AND (s.outcome->>'reason' IS DISTINCT FROM 'paid' OR EXISTS (
            SELECT 1 FROM provisiond.pay_first_order_costs c WHERE c.operation_id=p.operation_id)))
  AND NOT EXISTS (SELECT 1 FROM provisiond.operations o
                  WHERE o.id=p.operation_id AND o.status NOT IN ('succeeded','failed'))
  AND NOT EXISTS (SELECT 1 FROM provisiond.ledger_entries l
                  WHERE l.tenant_id=p.tenant_id AND l.idempotency_key IN
                      ('first_unit_debit:'||p.operation_id,'setup_fee_debit:'||p.operation_id));

-- LDG-75: every recorded provider cost with its account, currency and month. BTC amounts are
-- millisatoshis under the identity that recorded them (LDG-4). A closed rate outage carries
-- its absorbed window and the machine's native terms for monthly apportionment; an open one
-- has no finalized cost (LDG-40). Excluded causes (exception_branch, account_loss,
-- late_attach_cleanup) never appear. `discharged` marks a pay-first order's first-unit and
-- setup records whose invoice a confirmed payment discharged; they leave accrual.
CREATE VIEW provisiond.provider_cost_records AS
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
       CASE WHEN d.cause='rate_outage' THEN COALESCE(d.absorbed_from,d.opened_at) END,
       CASE WHEN d.cause='rate_outage' THEN d.absorbed_until END,
       CASE WHEN d.cause='rate_outage' THEN m.native_terms END,
       EXISTS (SELECT 1 FROM provisiond.pay_first_order_costs c
               WHERE c.discharged AND c.record='deficiency' AND c.record_id=d.id)
FROM provisiond.operator_deficiencies d
LEFT JOIN provisiond.machines m ON m.id=d.machine_id
WHERE d.cause IN ('clamp_overflow','rate_outage','unrecoverable_setup_fee','unrecoverable_first_unit');
GRANT SELECT ON provisiond.provider_cost_records TO app;

GRANT SELECT ON provisiond.pay_first_order_costs, provisiond.pay_first_uncovered_cost,
    provisiond.pay_first_open_exposures TO app;
