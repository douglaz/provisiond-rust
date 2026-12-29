-- API-32 to API-35 and WIR-12. A pending enrolment can share an invitation.
CREATE TABLE provisiond.invitations (
    id uuid PRIMARY KEY,
    code_digest text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    used_at timestamptz,
    withdrawn_at timestamptz
);
ALTER TABLE provisiond.enrolments
    ADD COLUMN invitation_id uuid REFERENCES provisiond.invitations;
GRANT SELECT, INSERT, UPDATE ON provisiond.invitations TO app;

-- LDG-46/49, STO-55. Reserve the unpaid slot and key before leaving for the nodes.
CREATE TABLE provisiond.deposit_mints (
    tenant_id text NOT NULL REFERENCES provisiond.tenants ON DELETE CASCADE,
    key text NOT NULL,
    fingerprint text NOT NULL,
    attempt uuid NOT NULL,
    bridge_until timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, key)
);
CREATE INDEX deposit_mints_until ON provisiond.deposit_mints (bridge_until);
GRANT SELECT, INSERT, UPDATE, DELETE ON provisiond.deposit_mints TO app;
CREATE INDEX deposits_tenant_expiry ON provisiond.deposits(tenant_id, expires_at);

-- LDG-48/51/57. No on-chain binding on the Lightning-only rail; keep its
-- final observation independently of the wall-clock expiry and of replay.
ALTER TABLE provisiond.deposits
    ALTER COLUMN address DROP NOT NULL,
    ADD COLUMN lightning_only boolean NOT NULL DEFAULT false,
    ADD COLUMN lightning_final boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT deposit_destination_shape CHECK ((address IS NULL) = lightning_only);
CREATE INDEX deposits_lightning_open ON provisiond.deposits(id)
    WHERE lightning_only AND NOT lightning_final;

-- LDG-20/40/53. A missing or old Lightning holding closes the gates immediately.
ALTER TABLE provisiond.holdings_observation
    ADD COLUMN lightning_only boolean NOT NULL DEFAULT false;
CREATE OR REPLACE FUNCTION provisiond.solvency_verdict(max_age_seconds bigint) RETURNS TABLE(halted boolean,stale boolean)
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT f.solvency_halt,COALESCE(extract(epoch FROM statement_timestamp()-f.solvency_checked_at)
        NOT BETWEEN 0 AND max_age_seconds,true)
        OR (h.lightning_only AND NOT EXISTS (SELECT FROM provisiond.current_holdings))
    FROM provisiond.funding_health f CROSS JOIN provisiond.holdings_observation h
    WHERE f.singleton AND h.singleton
$$;
