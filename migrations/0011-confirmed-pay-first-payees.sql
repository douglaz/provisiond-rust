-- STO-12/13: offline contract step at shared-row semantics 5.
-- PRV-51 steps 4–5 and STO-61: establish continuity from confirmed payment of
-- the recorded invoice. Keep schema 10's candidate keys as passive history.
CREATE TABLE provisiond.pay_first_payee_history (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provider_account text NOT NULL,
    pubkey text NOT NULL CHECK (pubkey ~ '^0[23][0-9a-f]{64}$'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    payment_step bigint REFERENCES provisiond.pay_first_steps(sequence),
    operator_ref text CHECK (length(btrim(operator_ref))>0),
    CHECK ((payment_step IS NULL)<>(operator_ref IS NULL))
);
CREATE INDEX pay_first_payee_latest ON provisiond.pay_first_payee_history(provider_account,sequence DESC);
CREATE TRIGGER pay_first_payee_history_retained BEFORE UPDATE OR DELETE OR TRUNCATE
    ON provisiond.pay_first_payee_history FOR EACH STATEMENT EXECUTE FUNCTION provisiond.forbid_removal();

CREATE VIEW provisiond.pay_first_active_payees AS
SELECT DISTINCT ON (provider_account) provider_account,sequence,pubkey
FROM provisiond.pay_first_payee_history ORDER BY provider_account,sequence DESC;
GRANT SELECT ON provisiond.pay_first_active_payees TO app;

-- A subscription total or an unrelated paid hash supplies no evidence for this key.
CREATE VIEW provisiond.pay_first_paid_payees AS
SELECT d.provider_account,i.outcome->'decoded'->>'payee_pubkey' AS pubkey,s.sequence AS payment_step
FROM provisiond.pay_first_steps s
JOIN provisiond.pay_first_decisions d ON d.operation_id=s.operation_id AND d.status='payable'
JOIN provisiond.pay_first_steps i ON i.operation_id=s.operation_id AND i.step='invoice'
WHERE i.outcome->>'status'='recorded'
  AND i.outcome->'decoded'->>'payee_pubkey' ~ '^0[23][0-9a-f]{64}$'
  AND ((s.step='payment' AND s.outcome->>'status'='paid'
        AND s.outcome->>'payment_hash'=i.outcome->'decoded'->>'payment_hash')
       OR (s.step='resolution_read' AND s.outcome->'recorded_invoice_paid'='true'::jsonb));

-- Seed each account from its earliest retained matching payment evidence, including
-- retired operations. Schema 10's unconfirmed candidate alone supplies no pin.
INSERT INTO provisiond.pay_first_payee_history(provider_account,pubkey,payment_step)
SELECT DISTINCT ON (provider_account) provider_account,pubkey,payment_step
FROM provisiond.pay_first_paid_payees ORDER BY provider_account,payment_step;

CREATE FUNCTION provisiond.pin_pay_first_paid_payee() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    paid record;
BEGIN
    SELECT * INTO paid FROM provisiond.pay_first_paid_payees WHERE payment_step=NEW.sequence;
    IF FOUND THEN
        -- Serialize with the payable decision and operator rotation on this account.
        PERFORM 1 FROM provisiond.provider_accounts WHERE account=paid.provider_account FOR UPDATE;
        INSERT INTO provisiond.pay_first_payee_history(provider_account,pubkey,payment_step)
        SELECT paid.provider_account,paid.pubkey,paid.payment_step
        WHERE NOT EXISTS (SELECT 1 FROM provisiond.pay_first_active_payees k
                          WHERE k.provider_account=paid.provider_account);
    END IF;
    RETURN NULL;
END $$;
REVOKE EXECUTE ON FUNCTION provisiond.pin_pay_first_paid_payee() FROM PUBLIC;

CREATE TRIGGER pay_first_pin_on_payment AFTER INSERT ON provisiond.pay_first_steps
    FOR EACH ROW WHEN ((NEW.step='payment' AND NEW.outcome->>'status'='paid')
        OR (NEW.step='resolution_read' AND NEW.outcome->'recorded_invoice_paid'='true'::jsonb))
    EXECUTE FUNCTION provisiond.pin_pay_first_paid_payee();

-- The schema owner records an independently verified rotation. Compare the active
-- sequence so a delayed command cannot supersede a more recent rotation.
CREATE FUNCTION provisiond.advance_pay_first_payee(account_name text, expected_sequence bigint,
                                                   new_pubkey text, evidence_ref text) RETURNS bigint
LANGUAGE plpgsql VOLATILE STRICT SET search_path=pg_catalog AS $$
DECLARE
    active record;
    advanced bigint;
BEGIN
    PERFORM 1 FROM provisiond.provider_accounts WHERE account=account_name FOR UPDATE;
    SELECT * INTO STRICT active FROM provisiond.pay_first_active_payees WHERE provider_account=account_name;
    IF active.sequence<>expected_sequence OR active.pubkey=new_pubkey THEN
        RAISE EXCEPTION 'payee rotation requires the current sequence and a different key';
    END IF;
    INSERT INTO provisiond.pay_first_payee_history(provider_account,pubkey,operator_ref)
    VALUES (account_name,new_pubkey,evidence_ref) RETURNING sequence INTO advanced;
    RETURN advanced;
END $$;
REVOKE EXECUTE ON FUNCTION provisiond.advance_pay_first_payee(text,bigint,text,text) FROM PUBLIC;

-- PRV-51/OVR-21/LDG-68: preserve gross accounting and serialize decisions at
-- READ COMMITTED on the same account row as payment-derived and operator pins.
CREATE OR REPLACE FUNCTION provisiond.record_pay_first_decision(op uuid) RETURNS boolean
LANGUAGE plpgsql VOLATILE STRICT SET search_path=pg_catalog AS $$
DECLARE
    decided timestamptz := now();
    day_start timestamp := date_trunc('day', decided AT TIME ZONE 'UTC');
    month_start timestamp := date_trunc('month', decided AT TIME ZONE 'UTC');
    provider text;
    settings jsonb;
    basis jsonb;
    invoice jsonb;
    amount numeric;
    opt_in jsonb;
    pilot boolean;
    refusal text;
    cap numeric;
    payee text;
    day_spend numeric;
    month_spend numeric;
    prior text;
BEGIN
    SELECT o.provider_account INTO STRICT provider FROM provisiond.pay_first_orders o WHERE o.operation_id=op;
    SELECT a.descriptor INTO STRICT settings FROM provisiond.provider_accounts a WHERE a.account=provider FOR UPDATE;
    SELECT d.status INTO prior FROM provisiond.pay_first_decisions d WHERE d.operation_id=op;
    IF FOUND THEN
        RETURN prior='payable';
    END IF;

    SELECT s.outcome INTO STRICT invoice FROM provisiond.pay_first_steps s
        WHERE s.operation_id=op AND s.step='invoice';
    SELECT s.outcome->'basis' INTO STRICT basis FROM provisiond.pay_first_steps s
        WHERE s.operation_id=op AND s.step='invoice_requested';
    amount := (invoice->'decoded'->>'amount_msat')::numeric;
    payee := invoice->'decoded'->>'payee_pubkey';
    opt_in := settings->'internal_pilot';
    pilot := (opt_in IS NOT NULL AND opt_in<>'false'::jsonb)
        OR jsonb_typeof(basis->'admission_cap_msat') IS NOT DISTINCT FROM 'number'
        OR jsonb_typeof(basis->'dispatch_cap_msat') IS NOT DISTINCT FROM 'number';
    cap := provisiond.valid_pilot_cap_msat(opt_in);

    IF EXISTS (SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL) THEN
        refusal := 'recovery_incident';
    ELSIF pilot AND cap IS NULL THEN
        refusal := 'pilot_disabled_or_invalid';
    ELSIF invoice->>'status' IS DISTINCT FROM 'recorded' THEN
        refusal := COALESCE(invoice->>'reason','undecodable');
    ELSIF amount IS NULL OR amount<=0 OR COALESCE(payee !~ '^0[23][0-9a-f]{64}$',true) OR (pilot AND amount>cap) THEN
        refusal := 'invoice_terms';
    ELSIF (invoice->'decoded'->>'expires_at')::timestamptz<=clock_timestamp() THEN
        refusal := 'expired';
    ELSIF EXISTS (SELECT 1 FROM provisiond.pay_first_active_payees k
                  WHERE k.provider_account=provider AND k.pubkey<>payee) THEN
        refusal := 'payee';
    ELSIF pilot THEN
        SELECT COALESCE(sum(d.decoded_amount_msat) FILTER (WHERE
                   d.decided_at>=day_start AT TIME ZONE 'UTC' AND
                   d.decided_at<(day_start+interval '1 day') AT TIME ZONE 'UTC'),0),
               COALESCE(sum(d.decoded_amount_msat),0)
          INTO day_spend,month_spend
          FROM provisiond.pay_first_decisions d
          WHERE d.provider_account=provider AND d.status='payable'
            AND d.decided_at>=month_start AT TIME ZONE 'UTC'
            AND d.decided_at<(month_start+interval '1 month') AT TIME ZONE 'UTC';
        IF day_spend+amount>(opt_in->'max_daily_invoice_sats')::numeric*1000 THEN
            refusal := 'daily_ceiling';
        ELSIF month_spend+amount>(opt_in->'max_monthly_invoice_sats')::numeric*1000 THEN
            refusal := 'monthly_ceiling';
        END IF;
    END IF;

    INSERT INTO provisiond.pay_first_decisions
        (operation_id,provider_account,decided_at,decoded_amount_msat,status,reason,pilot)
    VALUES (op,provider,decided,amount,CASE WHEN refusal IS NULL THEN 'payable' ELSE 'refused' END,refusal,pilot);
    IF refusal IS NULL THEN
        INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
        VALUES (op,'payable',jsonb_build_object('status','payable','payment_hash',invoice->'decoded'->>'payment_hash'));
    END IF;
    RETURN refusal IS NULL;
END $$;

-- PRV-51/OVR-20: retain the existing payer handoff grants.
CREATE OR REPLACE VIEW provisiond.pay_first_payable AS
SELECT i.operation_id,i.outcome AS invoice
FROM provisiond.pay_first_steps i
JOIN provisiond.pay_first_decisions d ON d.operation_id=i.operation_id AND d.status='payable'
JOIN provisiond.operations o ON o.id=i.operation_id
JOIN provisiond.provider_accounts a ON a.account=o.provider_account
WHERE i.step='invoice'
  AND i.outcome->'decoded'->>'payee_pubkey' ~ '^0[23][0-9a-f]{64}$'
  AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_active_payees k
                  WHERE k.provider_account=d.provider_account
                    AND k.pubkey<>i.outcome->'decoded'->>'payee_pubkey')
  AND o.status IN ('running','needs_reconciliation') AND o.resolution IS NULL
  AND d.provider_account=o.provider_account
  AND NOT EXISTS (SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL)
  AND (i.outcome->'decoded'->>'expires_at')::timestamptz>clock_timestamp()
  AND NOT EXISTS (
      SELECT 1 FROM provisiond.pay_first_steps s
      WHERE s.operation_id=i.operation_id
        AND (s.step='payment' OR (s.step='resolution_read' AND s.outcome->>'paid_seen'='true')))
  -- A valid opt-in keeps the price basis of an invoice decided outside the pilot.
  AND CASE
      WHEN d.pilot THEN
          d.decoded_amount_msat<=provisiond.valid_pilot_cap_msat(a.descriptor->'internal_pilot')
      WHEN COALESCE(a.descriptor->'internal_pilot'='false'::jsonb,true) THEN true
      ELSE provisiond.valid_pilot_cap_msat(a.descriptor->'internal_pilot') IS NOT NULL
  END;
