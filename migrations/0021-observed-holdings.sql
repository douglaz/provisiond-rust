-- LDG-53, SEC-48, OVR-17. One short-lived pair of read-only holdings totals.
CREATE TABLE provisiond.holdings_observation (
    singleton boolean PRIMARY KEY CHECK (singleton),
    read_at timestamptz,
    channel_sats bigint,
    onchain_sats bigint,
    CHECK (num_nonnulls(read_at, channel_sats, onchain_sats) IN (0, 3)),
    CHECK (channel_sats >= 0 AND onchain_sats >= 0
           AND channel_sats::numeric + onchain_sats <= 9007199254740991)
);
INSERT INTO provisiond.holdings_observation VALUES (true);
GRANT SELECT, UPDATE ON provisiond.holdings_observation TO app;

-- The transport deadline is measured from dispatch of the two reads. A future
-- timestamp is equally unusable. Each call sees a single pair.
CREATE VIEW provisiond.current_holdings AS
SELECT read_at, channel_sats + onchain_sats AS held_sats
FROM provisiond.holdings_observation
WHERE read_at BETWEEN statement_timestamp() - interval '2 seconds' AND statement_timestamp();
GRANT SELECT ON provisiond.current_holdings TO app;
