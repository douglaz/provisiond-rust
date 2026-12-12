-- STO-12/13/32, LDG-57: build the active watch set's index in the offline release.
-- Stop all components; prevent restart; disable application login; drain all
-- application sessions; migrate; enable login; start engine; start api.
-- Schema 6 is additive at shared-row semantics 5 with no contract step.
CREATE INDEX deposit_expiry ON provisiond.deposits (expires_at);

-- LDG-48/51, STO-31, API-34: retain the identity of a payment already seen.
-- Lightning is final at capture. On-chain always rechecks depth by outpoint.
CREATE TABLE provisiond.pending_settlements (
    payment_ref text PRIMARY KEY,
    deposit_id uuid NOT NULL REFERENCES provisiond.deposits (id),
    rail text NOT NULL CHECK (rail IN ('onchain', 'lightning')),
    amount_sats bigint NOT NULL CHECK (amount_sats > 0),
    first_seen timestamptz NOT NULL DEFAULT statement_timestamp(),
    lightning_observation jsonb,
    CHECK ((rail = 'lightning') = (lightning_observation IS NOT NULL))
);
GRANT SELECT, INSERT, DELETE ON provisiond.pending_settlements TO app;
