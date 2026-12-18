-- STO-12/13: offline view replacement preserves grants and shared-row semantics 5.
-- LDG-39: retain exposure from older paid markers whose cost was never booked.
CREATE OR REPLACE VIEW provisiond.pay_first_open_exposures AS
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

-- PRV-51 step 4: provider payment evidence in reconciliation also ends payer handoff.
CREATE OR REPLACE VIEW provisiond.pay_first_payable AS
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
  AND NOT EXISTS (
      SELECT 1 FROM provisiond.pay_first_steps s
      WHERE s.operation_id=i.operation_id
        AND (s.step='payment' OR (s.step='resolution_read' AND s.outcome->>'paid_seen'='true')))
  AND ((jsonb_typeof(r.outcome->'basis'->'admission_cap_msat') IS DISTINCT FROM 'number'
        AND jsonb_typeof(r.outcome->'basis'->'dispatch_cap_msat') IS DISTINCT FROM 'number')
       OR (i.outcome->'decoded'->>'amount_msat')::numeric
          <=provisiond.valid_pilot_cap_msat(a.descriptor->'internal_pilot'));
