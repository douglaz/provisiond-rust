-- STO-12/13: additive schema at shared-row semantics 5.
-- STO-57/LDG-75: append-only provider invoices, payments and voids. Accrual has no row,
-- counter or separate writer; it is derived from the views below at read time.
CREATE TABLE provisiond.provider_billing (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider_account text NOT NULL REFERENCES provisiond.provider_accounts,
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    kind text NOT NULL CHECK (kind IN ('invoice','payment','void')),
    amount_minor bigint,
    provider_ref text CHECK (provider_ref <> ''),
    billing_period text CHECK (billing_period ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
    occurred_at timestamptz NOT NULL,
    voids_row_id uuid UNIQUE REFERENCES provisiond.provider_billing,
    operator_ref text NOT NULL CHECK (operator_ref <> ''),
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    CHECK ((kind='invoice' AND amount_minor IS NOT NULL AND provider_ref IS NOT NULL
            AND billing_period IS NOT NULL AND voids_row_id IS NULL)
        OR (kind='payment' AND amount_minor IS NOT NULL AND amount_minor>0 AND provider_ref IS NOT NULL
            AND billing_period IS NULL AND voids_row_id IS NULL)
        OR (kind='void' AND amount_minor IS NULL AND provider_ref IS NULL
            AND billing_period IS NULL AND voids_row_id IS NOT NULL))
);
-- STO-57: references stay reserved permanently, even after a void.
CREATE UNIQUE INDEX provider_billing_reference ON provisiond.provider_billing (provider_account, kind, provider_ref)
    WHERE provider_ref IS NOT NULL;
CREATE INDEX provider_billing_coverage ON provisiond.provider_billing (provider_account, currency, billing_period);
CREATE INDEX provider_billing_reads ON provisiond.provider_billing (provider_account, created_at, id);
-- STO-57: a void names an invoice or payment of the same account and currency.
CREATE FUNCTION provisiond.check_billing_void() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog AS $$
BEGIN
    IF NEW.kind='void' AND NOT EXISTS (
        SELECT 1 FROM provisiond.provider_billing t WHERE t.id=NEW.voids_row_id AND t.kind<>'void'
          AND t.provider_account=NEW.provider_account AND t.currency=NEW.currency) THEN
        RAISE EXCEPTION 'a void must name an invoice or payment of the same account and currency'
            USING ERRCODE='check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER provider_billing_void_target BEFORE INSERT ON provisiond.provider_billing
    FOR EACH ROW EXECUTE FUNCTION provisiond.check_billing_void();
CREATE TRIGGER provider_billing_retained BEFORE UPDATE OR DELETE OR TRUNCATE ON provisiond.provider_billing
    FOR EACH STATEMENT EXECUTE FUNCTION provisiond.forbid_removal();
GRANT SELECT, INSERT ON provisiond.provider_billing TO app;
-- WIR-53/54: the stored row in STO-57's shape, shared by the record result and the read.
CREATE FUNCTION provisiond.provider_billing_row(b provisiond.provider_billing) RETURNS jsonb
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
SELECT jsonb_build_object('id',b.id,'provider_account',b.provider_account,'currency',b.currency,
    'kind',b.kind,'amount_minor',b.amount_minor,'provider_ref',b.provider_ref,
    'billing_period',b.billing_period,'occurred_at',provisiond.wire_time(b.occurred_at),
    'voids_row_id',b.voids_row_id,'operator_ref',b.operator_ref,
    'created_at',provisiond.wire_time(b.created_at)) $$;
GRANT EXECUTE ON FUNCTION provisiond.provider_billing_row(provisiond.provider_billing) TO app;

-- Provider data can carry malformed instants; a read never fails on them.
CREATE FUNCTION provisiond.try_timestamptz(value text) RETURNS timestamptz LANGUAGE plpgsql
IMMUTABLE STRICT SET search_path=pg_catalog AS $$
BEGIN
    RETURN value::timestamptz;
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END $$;
GRANT EXECUTE ON FUNCTION provisiond.try_timestamptz(text) TO PUBLIC;
-- An RFC 3339 instant, as the engine's delivery check parses one; anything else (`infinity`, a
-- bare date, an out-of-range field) is no instant at all and takes no part in ordering.
CREATE FUNCTION provisiond.rfc3339_instant(value text) RETURNS timestamptz LANGUAGE sql
IMMUTABLE STRICT SET search_path=pg_catalog AS $$
SELECT CASE WHEN value ~ '^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])[Tt ]([01][0-9]|2[0-3]):[0-5][0-9]:([0-5][0-9]|60)(\.[0-9]+)?([Zz]|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$'
            THEN provisiond.try_timestamptz(value) END $$;
GRANT EXECUTE ON FUNCTION provisiond.rfc3339_instant(text) TO PUBLIC;

-- LDG-75/WIR-54/STO-61: the confirmed payment of the order's recorded invoice: the worker's paid
-- record for that invoice's payment hash, or a provider read that lists that invoice itself as
-- paid, whatever its payable verdict. Confirmation and amount are separate evidence: the
-- confirmation instant is the first in append order (the instant the provider's reply arrived),
-- and the amount is the first any confirmation supplies, null while none has. A read retained
-- before reads kept that evidence counts only when it matched a payable invoice, confirmed at its
-- observation. Only a known invoice amount paid in full discharges. Other payments on the same
-- subscription are not this invoice's payment; the reconciliation conditions below keep them
-- visible.
CREATE VIEW provisiond.pay_first_invoice_payments AS
SELECT p.operation_id,c.amount_msat,c.confirmed_at,
       COALESCE(i.amount_msat::numeric>0 AND c.amount_msat::numeric>=i.amount_msat::numeric,false) AS discharges
FROM provisiond.pay_first_orders p
JOIN provisiond.pay_first_steps invoice ON invoice.operation_id=p.operation_id AND invoice.step='invoice'
    AND jsonb_typeof(invoice.outcome->'decoded'->'payment_hash')='string'
CROSS JOIN LATERAL (
    SELECT invoice.outcome->'decoded'->>'payment_hash' AS hash,
           CASE WHEN invoice.outcome->'decoded'->>'amount_msat' ~ '^(0|[1-9][0-9]*)$'
                THEN invoice.outcome->'decoded'->>'amount_msat' END AS amount_msat
) i
CROSS JOIN LATERAL (
    SELECT (array_agg(e.confirmed_at ORDER BY e.sequence))[1] AS confirmed_at,
           (array_agg(e.amount_msat ORDER BY e.sequence) FILTER (WHERE e.amount_msat IS NOT NULL))[1] AS amount_msat
    FROM provisiond.pay_first_steps s
    CROSS JOIN LATERAL (SELECT CASE WHEN s.step='resolution_read'
                                     AND jsonb_typeof(s.outcome->'invoice_payment')='object'
                                     AND s.outcome->'invoice_payment'->>'payment_hash'=i.hash
                                THEN s.outcome->'invoice_payment' END AS payment) own
    CROSS JOIN LATERAL (
        SELECT s.sequence,
               CASE WHEN a.text ~ '^(0|[1-9][0-9]*)$' THEN a.text END AS amount_msat,
               COALESCE(provisiond.try_timestamptz(CASE WHEN s.step='payment' THEN s.outcome->>'read_at'
                                                        WHEN own.payment IS NOT NULL THEN own.payment->>'confirmed_at'
                                                        ELSE s.outcome->>'observed_at' END),
                        s.recorded_at) AS confirmed_at
        FROM (SELECT CASE WHEN s.step='payment' THEN s.outcome->>'amount_msat'
                          WHEN own.payment IS NOT NULL THEN own.payment->>'amount_msat'
                          ELSE i.amount_msat END AS text) a
    ) e
    WHERE s.operation_id=p.operation_id
      AND ((s.step='payment' AND s.outcome->>'status'='paid'
            AND COALESCE(s.outcome->>'payment_hash',i.hash)=i.hash)
           OR own.payment IS NOT NULL
           OR (s.step='resolution_read' AND s.outcome->>'recorded_invoice_paid'='true'
               AND NOT s.outcome ? 'invoice_payment'))
    HAVING count(*)>0
) c;
GRANT SELECT ON provisiond.pay_first_invoice_payments TO app;

-- STO-12/13: offline view replacement preserves grants and shared-row semantics 5.
-- LDG-75: the order's invoice is discharged only by its own confirmed full payment above, never
-- by the total paid across the order's subscription.
CREATE OR REPLACE VIEW provisiond.pay_first_attribution AS
SELECT p.operation_id,p.tenant_id,p.provider_account,p.native_currency,
       ordered.outcome->>'vm_id' AS provider_vm,
       ordered.outcome->>'subscription_id' AS provider_subscription,
       requested.outcome->'basis' AS basis,
       invoice.outcome->'decoded' AS invoice,
       paid.msat AS paid_msat,
       COALESCE(pay.discharges,false) AS discharged
FROM provisiond.pay_first_orders p
LEFT JOIN provisiond.pay_first_steps ordered ON ordered.operation_id=p.operation_id AND ordered.step='order'
LEFT JOIN provisiond.pay_first_steps requested
    ON requested.operation_id=p.operation_id AND requested.step='invoice_requested'
LEFT JOIN provisiond.pay_first_steps invoice ON invoice.operation_id=p.operation_id AND invoice.step='invoice'
LEFT JOIN LATERAL (
    SELECT max(CASE WHEN s.step='payment' AND jsonb_typeof(s.outcome->'amount_msat')='number'
                    THEN (s.outcome->>'amount_msat')::bigint
                    WHEN s.step='resolution_read' AND jsonb_typeof(s.outcome->'paid_msat')='number'
                    THEN (s.outcome->>'paid_msat')::bigint END) AS msat
    FROM provisiond.pay_first_steps s
    WHERE s.operation_id=p.operation_id
      AND ((s.step='payment' AND s.outcome->>'status'='paid') OR s.step='resolution_read')
) paid ON true
LEFT JOIN provisiond.pay_first_invoice_payments pay ON pay.operation_id=p.operation_id;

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
            THEN (l.native_minor::numeric*l.rate_num*1000/l.rate_den)::bigint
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
            THEN (d.native_minor::numeric*d.rate_num*1000/d.rate_den)::bigint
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

-- WIR-54/STO-61: one retained attribution element per pay-first create, readable after the
-- operation row is pruned. The encoded invoice is never selected.
CREATE VIEW provisiond.pay_first_billing_orders AS
SELECT p.operation_id,p.provider_account,
       jsonb_build_object(
         'operation_id',p.operation_id,
         'provider_order',ordered.outcome->>'vm_id',
         'payment_hash',invoice.outcome->'decoded'->>'payment_hash',
         'decoded_invoice_msat',CASE WHEN invoice.outcome->'decoded'->>'amount_msat' ~ '^(0|[1-9][0-9]*)$'
                                     THEN invoice.outcome->'decoded'->>'amount_msat' END,
         'native_currency',native.currency,
         'native_amount_minor',native.amount,
         'conversion',CASE WHEN native.currency IS NULL OR native.currency='BTC'
                             OR basis->>'rate_num' IS NULL OR basis->>'rate_den' IS NULL THEN NULL
                           ELSE jsonb_build_object('rate_num',basis->>'rate_num','rate_den',basis->>'rate_den',
                             'source',basis->>'rate_source',
                             'observed_at',provisiond.wire_time(provisiond.try_timestamptz(basis->>'rate_observed_at')),
                             'rounding_version',basis->>'rounding_rule_version') END,
         'payment',payment.body,
         'first_unit',costs.first_unit,
         'setup_fee',costs.setup_fee) AS body
FROM provisiond.pay_first_orders p
LEFT JOIN provisiond.pay_first_steps ordered ON ordered.operation_id=p.operation_id AND ordered.step='order'
LEFT JOIN provisiond.pay_first_steps requested
    ON requested.operation_id=p.operation_id AND requested.step='invoice_requested'
LEFT JOIN provisiond.pay_first_steps invoice ON invoice.operation_id=p.operation_id AND invoice.step='invoice'
CROSS JOIN LATERAL (SELECT requested.outcome->'basis' AS basis) b
-- STO-61: the claim-rechecked period and setup amounts; BTC in millisatoshis (LDG-4).
CROSS JOIN LATERAL (
    SELECT CASE WHEN amount ~ '^(0|[1-9][0-9]*)$' THEN basis->>'currency' END AS currency,
           CASE WHEN amount ~ '^(0|[1-9][0-9]*)$' THEN amount END AS amount
    FROM (SELECT CASE WHEN jsonb_typeof(basis->'period_minor')<>'number'
                        OR jsonb_typeof(basis->'setup_minor')<>'number'
                        OR jsonb_typeof(basis->'currency')<>'string' THEN NULL
                      WHEN basis->>'currency'<>'BTC'
                      THEN ((basis->>'period_minor')::numeric+(basis->>'setup_minor')::numeric)::text
                      WHEN jsonb_typeof(basis->'rate_num')='number' AND jsonb_typeof(basis->'rate_den')='number'
                           AND (basis->>'rate_den')::numeric>0
                      THEN trunc(((basis->>'period_minor')::numeric+(basis->>'setup_minor')::numeric)
                                 *(basis->>'rate_num')::numeric*1000/(basis->>'rate_den')::numeric)::text
                 END AS amount) t
) native
-- WIR-54: the invoice's first confirmed payment in append order.
LEFT JOIN LATERAL (
    SELECT jsonb_build_object('amount_msat',f.amount_msat,
                              'confirmed_at',provisiond.wire_time(f.confirmed_at)) AS body
    FROM provisiond.pay_first_invoice_payments f WHERE f.operation_id=p.operation_id
) payment ON true
-- LDG-75/STO-61: the record that carries each cost; a customer debit before a deficiency.
CROSS JOIN LATERAL (
    SELECT (SELECT jsonb_build_object('kind',r.kind,'id',r.id) FROM (
                SELECT 'ledger_entry' AS kind,l.id,0 AS rank FROM provisiond.ledger_entries l
                WHERE l.tenant_id=p.tenant_id AND l.idempotency_key='first_unit_debit:'||p.operation_id
                UNION ALL
                SELECT 'deficiency',d.id,1 FROM provisiond.operator_deficiencies d
                WHERE d.operation_id=p.operation_id AND d.provider_account=p.provider_account
                  AND (d.cause='unrecoverable_first_unit' OR d.idempotency_key='first_unit_debit:'||p.operation_id)
            ) r ORDER BY r.rank,r.id LIMIT 1) AS first_unit,
           (SELECT jsonb_build_object('kind',r.kind,'id',r.id) FROM (
                SELECT 'ledger_entry' AS kind,l.id,0 AS rank FROM provisiond.ledger_entries l
                WHERE l.tenant_id=p.tenant_id AND l.idempotency_key='setup_fee_debit:'||p.operation_id
                UNION ALL
                SELECT 'deficiency',d.id,1 FROM provisiond.operator_deficiencies d
                WHERE d.operation_id=p.operation_id AND d.provider_account=p.provider_account
                  AND (d.cause='unrecoverable_setup_fee' OR d.idempotency_key='setup_fee_debit:'||p.operation_id)
            ) r ORDER BY r.rank,r.id LIMIT 1) AS setup_fee
) costs;
GRANT SELECT ON provisiond.pay_first_billing_orders TO app;

-- One alarm per condition episode. A row exists while its condition holds or its line is
-- unwritten; the engine's monitor deletes a written row when the condition clears, and retires an
-- unwritten one it saw clear once its line is written, so a recurrence alarms again. The row keeps the alarm's payload under a stable id until its line
-- is written, so an episode committed by a pass that stopped before writing it is alarmed by
-- the next pass under that id, after a restart too, even if its condition has cleared.
CREATE TABLE provisiond.alarm_episodes (
    id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    name text NOT NULL,
    subject text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}',
    raised_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    alerted_at timestamptz,
    PRIMARY KEY (name, subject)
);
GRANT SELECT, INSERT, DELETE ON provisiond.alarm_episodes TO app;
GRANT UPDATE (details, alerted_at) ON provisiond.alarm_episodes TO app;

-- Reconciliation conditions the books and the provider's record can disagree on. Headroom
-- is computed by the engine from the same derivation as the billing read.
CREATE VIEW provisiond.reconciliation_conditions AS
-- Provider payment evidence that matches no payable verdict for this order's invoice. Two
-- triggers, either of which raises it:
-- 1. Unlinked payment. The latest decisive provider page, from the worker's own polls or from a
--    reconciliation read, judges it: a page listing a paid hash other than the invoice's is
--    positive evidence; a complete page without one clears it; an incomplete page without one
--    decides nothing. A reconciliation read retained before reads kept those paid identities
--    decides by whether it matched the recorded invoice.
-- 2. Paid evidence without a payable verdict. Any page that showed a payment, or a paid record,
--    on an order with no payable verdict. That evidence is historical, so a later clean page does
--    not clear it; only a payable verdict could, and a decided invoice is never re-decided.
SELECT 'provider_payment_unrecorded'::text AS name,p.operation_id::text AS subject,
       jsonb_build_object('provider_account',p.provider_account,'operation_id',p.operation_id) AS details
FROM provisiond.pay_first_orders p
LEFT JOIN LATERAL (
    SELECT s.outcome FROM provisiond.pay_first_steps s
    WHERE s.operation_id=p.operation_id
      AND ((s.step='resolution_read'
            AND (jsonb_typeof(s.outcome->'unlinked_paid') IS DISTINCT FROM 'array'
                 OR jsonb_array_length(s.outcome->'unlinked_paid')>0
                 OR s.outcome->>'provider_complete'='true'))
           OR (s.step IN ('payment','payment_listing')
               AND jsonb_typeof(s.outcome->'unlinked_paid')='array'
               AND (jsonb_array_length(s.outcome->'unlinked_paid')>0
                    OR s.outcome->>'provider_complete'='true')))
    ORDER BY s.sequence DESC LIMIT 1
) r ON true
WHERE CASE WHEN jsonb_typeof(r.outcome->'unlinked_paid')='array'
           THEN jsonb_array_length(r.outcome->'unlinked_paid')>0
           ELSE r.outcome->>'paid_seen'='true' AND r.outcome->>'recorded_payment_seen' IS DISTINCT FROM 'true' END
   OR (EXISTS (SELECT 1 FROM provisiond.pay_first_steps s WHERE s.operation_id=p.operation_id
                 AND ((s.step='resolution_read' AND s.outcome->>'paid_seen'='true')
                      OR (s.step='payment' AND s.outcome->>'status'='paid')))
       AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_decisions d
                       WHERE d.operation_id=p.operation_id AND d.status='payable')
       AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_steps s WHERE s.operation_id=p.operation_id
                       AND s.step='payable' AND s.outcome->>'status'='payable'))
UNION ALL
-- PRV-51: a saved payment method, or provider credit set to apply, was observed.
SELECT 'provider_credit_or_saved_method',s.operation_id::text||':'||s.step,
       jsonb_build_object('provider_account',p.provider_account,'operation_id',s.operation_id,'step',s.step)
FROM provisiond.pay_first_steps s JOIN provisiond.pay_first_orders p ON p.operation_id=s.operation_id
WHERE (s.step='saved_payment_methods' AND s.outcome->>'empty'='false')
   OR (s.step IN ('credit_setting','provider_credit') AND s.outcome->>'auto_apply'='true')
UNION ALL
-- PRV-51 step 7: a confirmed payment of the order's invoice, the latest paid expiry the provider
-- recorded for its machine (by append order, so a later shorter expiry replaces a longer one)
-- has passed, and no retained delivery qualified, that is, was observed before the expiry the
-- same evidence carried. Only an RFC 3339 instant, as the delivery check parses it, is an
-- expiry. The worker retains each expiry as it observes it and the provider reads retain theirs,
-- whether or not delivery qualified; a provider read retains a timely delivery whatever the
-- payable verdict, apart from the machine that customer settlement uses.
SELECT 'paid_undelivered_past_expiry',p.operation_id::text,
       jsonb_build_object('provider_account',p.provider_account,'operation_id',p.operation_id,
                          'paid_expiry',provisiond.wire_time(e.expires))
FROM provisiond.pay_first_orders p
JOIN provisiond.pay_first_invoice_payments pay ON pay.operation_id=p.operation_id
CROSS JOIN LATERAL (
    SELECT o.expires FROM provisiond.pay_first_steps s
    CROSS JOIN LATERAL (
        SELECT provisiond.rfc3339_instant(CASE WHEN jsonb_typeof(s.outcome->'paid_expiry')='string'
                                               THEN s.outcome->>'paid_expiry'
                                               ELSE s.outcome->'machine'->>'expires' END) AS expires) o
    WHERE s.operation_id=p.operation_id AND o.expires IS NOT NULL
    ORDER BY s.sequence DESC LIMIT 1
) e
WHERE e.expires<=clock_timestamp()
  AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_steps s WHERE s.operation_id=p.operation_id
                  AND ((provisiond.try_timestamptz(CASE WHEN s.step='delivery' AND s.outcome->>'status'='delivered'
                                                        THEN s.outcome->>'read_at'
                                                        WHEN s.step='resolution_read'
                                                         AND jsonb_typeof(s.outcome->'machine')='object'
                                                        THEN s.outcome->>'observed_at' END)
                        <provisiond.rfc3339_instant(s.outcome->'machine'->>'expires'))
                       OR (s.step='resolution_read'
                           AND provisiond.try_timestamptz(s.outcome->'timely_delivery'->>'observed_at')
                               <provisiond.rfc3339_instant(s.outcome->'timely_delivery'->>'expires'))))
UNION ALL
-- LDG-70: the audit path's latched mismatch; the audit is not repeated here.
SELECT 'ledger_audit_mismatch','deployment','{}'::jsonb
FROM provisiond.spending_health WHERE singleton AND NOT ledger_valid
UNION ALL
-- OVR-21: an invoice refused at a UTC day or month spend ceiling.
SELECT 'spend_window_ceiling',d.operation_id::text,
       jsonb_build_object('provider_account',d.provider_account,'operation_id',d.operation_id,'reason',d.reason)
FROM provisiond.pay_first_decisions d
WHERE d.status='refused' AND d.reason IN ('daily_ceiling','monthly_ceiling');
GRANT SELECT ON provisiond.reconciliation_conditions TO app;
