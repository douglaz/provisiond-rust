-- STO-12/13: offline contract step at shared-row semantics 5.
-- OVR-19/21: validate the same opt-in record at startup and at payer handoff.
CREATE OR REPLACE FUNCTION provisiond.valid_pilot_cap_msat(pilot jsonb) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
DECLARE
    cap_sats numeric;
    ceiling text;
    sats numeric;
    rate jsonb := pilot->'eur_rate';
    age_seconds numeric;
BEGIN
    IF jsonb_typeof(pilot)<>'object'
       OR pilot->'dedicated_payer' IS DISTINCT FROM 'true'::jsonb
       OR pilot->'operator_only' IS DISTINCT FROM 'true'::jsonb
       OR jsonb_typeof(pilot->'max_invoice_sats') IS DISTINCT FROM 'number' THEN
        RETURN NULL;
    END IF;
    IF pilot - ARRAY['max_invoice_sats','max_daily_invoice_sats','max_monthly_invoice_sats',
                     'dedicated_payer','operator_only','eur_rate','traffic_evidence'] <> '{}' THEN
        RETURN NULL;
    END IF;
    cap_sats := (pilot->'max_invoice_sats')::numeric;
    -- Rust requires a whole number in integer form and a cap at most u64::MAX / 1000.
    IF scale(cap_sats)<>0 OR cap_sats NOT BETWEEN 1 AND 18446744073709551 THEN
        RETURN NULL;
    END IF;
    FOREACH ceiling IN ARRAY ARRAY['max_daily_invoice_sats','max_monthly_invoice_sats'] LOOP
        IF jsonb_typeof(pilot->ceiling) IS DISTINCT FROM 'number' THEN
            RETURN NULL;
        END IF;
        sats := (pilot->ceiling)::numeric;
        IF scale(sats)<>0 OR sats NOT BETWEEN 1 AND 9223372036854775 THEN
            RETURN NULL;
        END IF;
    END LOOP;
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
-- STO-61: neither operation retention nor payment outcomes remove attribution.
CREATE TABLE provisiond.pay_first_decisions (
    operation_id uuid PRIMARY KEY,
    provider_account text NOT NULL,
    decided_at timestamptz NOT NULL,
    decoded_amount_msat numeric,
    status text NOT NULL CHECK (status IN ('payable','refused')),
    reason text,
    pilot boolean NOT NULL,
    CHECK (status='refused' OR (decoded_amount_msat IS NOT NULL AND decoded_amount_msat>0))
);
CREATE INDEX pay_first_spend_window ON provisiond.pay_first_decisions(provider_account, decided_at)
    INCLUDE (decoded_amount_msat) WHERE status='payable';

-- Keep earlier gross payable spend. Schema 9 retained the step's recording instant.
-- A legacy invoice has no verified payee and cannot use the new handoff.
INSERT INTO provisiond.pay_first_decisions
    (operation_id,provider_account,decided_at,decoded_amount_msat,status,reason,pilot)
SELECT o.operation_id,o.provider_account,COALESCE(p.recorded_at,i.recorded_at),
    (i.outcome->'decoded'->>'amount_msat')::numeric,
    CASE WHEN p.outcome->>'status'='payable' THEN 'payable' ELSE 'refused' END,
    COALESCE(i.outcome->>'reason',p.outcome->>'reason'),
    (jsonb_typeof(r.outcome->'basis'->'admission_cap_msat') IS NOT DISTINCT FROM 'number'
     OR jsonb_typeof(r.outcome->'basis'->'dispatch_cap_msat') IS NOT DISTINCT FROM 'number')
FROM provisiond.pay_first_orders o
JOIN provisiond.pay_first_steps i ON i.operation_id=o.operation_id AND i.step='invoice'
LEFT JOIN provisiond.pay_first_steps p ON p.operation_id=o.operation_id AND p.step='payable'
LEFT JOIN provisiond.pay_first_steps r ON r.operation_id=o.operation_id AND r.step='invoice_requested'
WHERE i.outcome->>'status'='refused' OR p.outcome->>'status' IN ('payable','expired');

CREATE TABLE provisiond.pay_first_payees (
    provider_account text PRIMARY KEY,
    pubkey text NOT NULL CHECK (pubkey ~ '^0[23][0-9a-f]{64}$')
);
CREATE TRIGGER pay_first_decisions_retained BEFORE UPDATE OR DELETE OR TRUNCATE ON provisiond.pay_first_decisions
    FOR EACH STATEMENT EXECUTE FUNCTION provisiond.forbid_removal();
CREATE TRIGGER pay_first_payees_retained BEFORE UPDATE OR DELETE OR TRUNCATE ON provisiond.pay_first_payees
    FOR EACH STATEMENT EXECUTE FUNCTION provisiond.forbid_removal();
GRANT SELECT, INSERT ON provisiond.pay_first_decisions, provisiond.pay_first_payees TO app;

-- PRV-51/OVR-21/LDG-68: the caller holds the fenced operation lock. At READ
-- COMMITTED the queries after the account lock see any decision that held it first.
CREATE FUNCTION provisiond.record_pay_first_decision(op uuid) RETURNS boolean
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
    ELSIF amount IS NULL OR amount<=0 OR payee IS NULL OR (pilot AND amount>cap) THEN
        refusal := 'invoice_terms';
    ELSIF (invoice->'decoded'->>'expires_at')::timestamptz<=clock_timestamp() THEN
        refusal := 'expired';
    ELSIF EXISTS (SELECT 1 FROM provisiond.pay_first_payees k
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
        INSERT INTO provisiond.pay_first_payees(provider_account,pubkey) VALUES (provider,payee)
            ON CONFLICT DO NOTHING;
        INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
        VALUES (op,'payable',jsonb_build_object('status','payable','payment_hash',invoice->'decoded'->>'payment_hash'));
    END IF;
    RETURN refusal IS NULL;
END $$;
REVOKE EXECUTE ON FUNCTION provisiond.record_pay_first_decision(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION provisiond.record_pay_first_decision(uuid) TO app;

-- PRV-51/OVR-20: CREATE OR REPLACE retains payer handoff grants.
CREATE OR REPLACE VIEW provisiond.pay_first_payable AS
SELECT i.operation_id,i.outcome AS invoice
FROM provisiond.pay_first_steps i
JOIN provisiond.pay_first_decisions d ON d.operation_id=i.operation_id AND d.status='payable'
JOIN provisiond.pay_first_payees k ON k.provider_account=d.provider_account
  AND k.pubkey=i.outcome->'decoded'->>'payee_pubkey'
JOIN provisiond.operations o ON o.id=i.operation_id
JOIN provisiond.provider_accounts a ON a.account=o.provider_account
WHERE i.step='invoice'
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
