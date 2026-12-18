-- STO-12/13: additive schema at shared-row semantics 5.
-- STO-61/STO-37: a pay-first order's tenant, provider account and native currency outlive
-- its operation row. The provider order, request basis, invoice and payment evidence stay
-- in pay_first_steps under the same operation identifier.
CREATE TABLE provisiond.pay_first_orders (
    operation_id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    provider_account text NOT NULL,
    -- Null only for an order retired before this table whose steps name no currency.
    native_currency text,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
SELECT o.id,o.tenant_id,o.provider_account,
       o.request_summary->'offer'->'accepted_terms'->'offer'->>'currency'
FROM provisiond.operations o
WHERE o.kind='create' AND o.provider_account IS NOT NULL
  AND EXISTS (SELECT 1 FROM provisiond.pay_first_steps s WHERE s.operation_id=o.id);
-- A retired create keeps only what its steps recorded.
INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
SELECT r.id,r.tenant_id,k.outcome->>'provider_account',b.outcome->'basis'->>'currency'
FROM provisiond.retired_operations r
JOIN provisiond.pay_first_steps k ON k.operation_id=r.id AND k.step='ssh_key'
LEFT JOIN provisiond.pay_first_steps b ON b.operation_id=r.id AND b.step='invoice_requested'
WHERE r.kind='create' AND k.outcome->>'provider_account' IS NOT NULL
ON CONFLICT DO NOTHING;
CREATE TRIGGER pay_first_orders_retained BEFORE UPDATE OR DELETE OR TRUNCATE ON provisiond.pay_first_orders
    FOR EACH STATEMENT EXECUTE FUNCTION provisiond.forbid_removal();
GRANT SELECT, INSERT ON provisiond.pay_first_orders TO app;
CREATE INDEX operator_deficiencies_operation ON provisiond.operator_deficiencies (operation_id);

-- STO-61: one row per order with the evidence LDG-39 and LDG-75 read after retention.
-- A payment is confirmed by the worker's matching paid record or a provider read that
-- states the paid amount. The order's invoice is discharged by a confirmed payment of at
-- least its amount, or by a provider read that lists that invoice itself as paid.
CREATE VIEW provisiond.pay_first_attribution AS
SELECT p.operation_id,p.tenant_id,p.provider_account,p.native_currency,
       ordered.outcome->>'vm_id' AS provider_vm,
       ordered.outcome->>'subscription_id' AS provider_subscription,
       requested.outcome->'basis' AS basis,
       invoice.outcome->'decoded' AS invoice,
       paid.msat AS paid_msat,
       COALESCE(paid.matched
           OR paid.msat>=COALESCE((invoice.outcome->'decoded'->>'amount_msat')::bigint,1),false) AS discharged
FROM provisiond.pay_first_orders p
LEFT JOIN provisiond.pay_first_steps ordered ON ordered.operation_id=p.operation_id AND ordered.step='order'
LEFT JOIN provisiond.pay_first_steps requested
    ON requested.operation_id=p.operation_id AND requested.step='invoice_requested'
LEFT JOIN provisiond.pay_first_steps invoice ON invoice.operation_id=p.operation_id AND invoice.step='invoice'
LEFT JOIN LATERAL (
    SELECT max(CASE WHEN s.step='payment' AND jsonb_typeof(s.outcome->'amount_msat')='number'
                    THEN (s.outcome->>'amount_msat')::bigint
                    WHEN s.step='resolution_read' AND jsonb_typeof(s.outcome->'paid_msat')='number'
                    THEN (s.outcome->>'paid_msat')::bigint END) AS msat,
           bool_or(s.step='resolution_read' AND s.outcome->>'recorded_invoice_paid'='true') AS matched
    FROM provisiond.pay_first_steps s
    WHERE s.operation_id=p.operation_id
      AND ((s.step='payment' AND s.outcome->>'status'='paid') OR s.step='resolution_read')
) paid ON true;

-- LDG-75: the first-unit and setup cost records matched to each order, derived at read
-- time. BTC amounts are millisatoshis under the identity that recorded them (LDG-4).
CREATE VIEW provisiond.pay_first_order_costs AS
SELECT a.operation_id,a.provider_account,c.record,c.record_id,c.cause,c.currency,
       CASE WHEN c.currency='BTC' AND c.rate_den>0
            THEN (c.native_minor::numeric*c.rate_num*1000/c.rate_den)::bigint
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
SELECT provider_account,currency,month,sum(native_minor)::bigint AS native_minor
FROM provisiond.pay_first_order_costs WHERE NOT discharged
GROUP BY provider_account,currency,month;

-- LDG-39: a settled or retired order whose requested invoice may still be paid. It
-- stays listed until payment evidence or unpaid expiry closes it.
CREATE VIEW provisiond.pay_first_open_exposures AS
SELECT p.operation_id,p.tenant_id,p.provider_account
FROM provisiond.pay_first_orders p
WHERE EXISTS (SELECT 1 FROM provisiond.pay_first_steps s
              WHERE s.operation_id=p.operation_id AND s.step='invoice_requested')
  AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_steps s
                  WHERE s.operation_id=p.operation_id AND s.step='exposure_closed')
  AND NOT EXISTS (SELECT 1 FROM provisiond.operations o
                  WHERE o.id=p.operation_id AND o.status NOT IN ('succeeded','failed'))
  AND NOT EXISTS (SELECT 1 FROM provisiond.ledger_entries l
                  WHERE l.tenant_id=p.tenant_id AND l.idempotency_key IN
                      ('first_unit_debit:'||p.operation_id,'setup_fee_debit:'||p.operation_id));
GRANT SELECT ON provisiond.pay_first_attribution, provisiond.pay_first_order_costs,
    provisiond.pay_first_uncovered_cost, provisiond.pay_first_open_exposures TO app;

-- OVR-19/20: match Pilot and EurBasis in the LNVPS adapter. Only a valid opt-in states a cap.
CREATE FUNCTION provisiond.valid_pilot_cap_msat(pilot jsonb) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
DECLARE
    cap_sats numeric;
    rate jsonb := pilot->'eur_rate';
    age_seconds numeric;
BEGIN
    IF jsonb_typeof(pilot)<>'object'
       OR pilot->'dedicated_payer' IS DISTINCT FROM 'true'::jsonb
       OR pilot->'operator_only' IS DISTINCT FROM 'true'::jsonb
       OR jsonb_typeof(pilot->'max_invoice_sats') IS DISTINCT FROM 'number' THEN
        RETURN NULL;
    END IF;
    IF pilot - ARRAY['max_invoice_sats','dedicated_payer','operator_only','eur_rate','traffic_evidence'] <> '{}' THEN
        RETURN NULL;
    END IF;
    cap_sats := (pilot->'max_invoice_sats')::numeric;
    -- Rust requires a whole number in integer form and a cap at most u64::MAX / 1000.
    IF scale(cap_sats)<>0 OR cap_sats NOT BETWEEN 1 AND 18446744073709551 THEN
        RETURN NULL;
    END IF;
    IF rate IS NOT NULL AND rate<>'null'::jsonb THEN
        IF jsonb_typeof(rate)<>'object'
           OR rate->'source' IS DISTINCT FROM '"lnvps_exchange_rate"'::jsonb
           OR jsonb_typeof(rate->'max_age_seconds') IS DISTINCT FROM 'number'
           OR jsonb_typeof(rate->'offers') IS DISTINCT FROM 'array'
           OR jsonb_typeof(rate->'approval') IS DISTINCT FROM 'string' THEN
            RETURN NULL;
        END IF;
        age_seconds := (rate->'max_age_seconds')::numeric;
        -- Chrono's TimeDelta::try_seconds accepts whole seconds up to i64::MAX / 1000.
        -- Trim the Unicode whitespace recognized by Rust's str::trim.
        IF rate - ARRAY['source','max_age_seconds','offers','approval'] <> '{}'
           OR scale(age_seconds)<>0 OR age_seconds NOT BETWEEN 1 AND 9223372036854775
           OR jsonb_array_length(rate->'offers')=0
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(rate->'offers') AS offer
                      WHERE jsonb_typeof(offer)<>'string')
           OR length(btrim(rate->>'approval', U&'\0009\000A\000B\000C\000D\0020\0085\00A0\1680'
               '\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A\2028\2029\202F\205F\3000'))=0 THEN
            RETURN NULL;
        END IF;
    END IF;
    RETURN cap_sats*1000;
END $$;
-- This function validates only its argument. The deployment controls access to the view.
GRANT EXECUTE ON FUNCTION provisiond.valid_pilot_cap_msat(jsonb) TO PUBLIC;

-- PRV-51/OVR-20: the payer handoff, the one read the operator's payer needs. An invoice
-- capped at admission or dispatch is payable only while that account's pilot is on and
-- its current per-invoice cap admits the amount, so disabling it withholds every
-- unsubmitted payment at once. No role is granted this view here; the deployment grants
-- it to the payer's read-only role.
CREATE VIEW provisiond.pay_first_payable AS
SELECT i.operation_id,i.outcome AS invoice
FROM provisiond.pay_first_steps i
JOIN provisiond.pay_first_steps p ON p.operation_id=i.operation_id AND p.step='payable'
JOIN provisiond.operations o ON o.id=i.operation_id
JOIN provisiond.provider_accounts a ON a.account=o.provider_account
LEFT JOIN provisiond.pay_first_steps r ON r.operation_id=i.operation_id AND r.step='invoice_requested'
WHERE i.step='invoice'
  AND o.status IN ('running','needs_reconciliation') AND o.resolution IS NULL
  AND p.outcome->>'status'='payable'
  AND p.outcome->>'payment_hash'=i.outcome->'decoded'->>'payment_hash'
  AND (i.outcome->'decoded'->>'expires_at')::timestamptz>clock_timestamp()
  AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_steps s
                  WHERE s.operation_id=i.operation_id AND s.step='payment')
  AND ((jsonb_typeof(r.outcome->'basis'->'admission_cap_msat') IS DISTINCT FROM 'number'
        AND jsonb_typeof(r.outcome->'basis'->'dispatch_cap_msat') IS DISTINCT FROM 'number')
       OR (i.outcome->'decoded'->>'amount_msat')::numeric
          <=provisiond.valid_pilot_cap_msat(a.descriptor->'internal_pilot'));
