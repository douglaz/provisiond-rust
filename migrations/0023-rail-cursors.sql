-- STO-31, LDG-47/48/51: how far the settlements of the real nodes have been credited.
-- Each position moves only after every payment before it is credited or refused, so a
-- restart of either side asks for the rest again and a repeat changes nothing.
CREATE TABLE provisiond.rail_cursors (
    singleton boolean PRIMARY KEY CHECK (singleton),
    -- The node's own settlement index, and the invoice that has it. Another node, or one
    -- that lost its history, does not know that invoice at that index.
    settle_index bigint NOT NULL DEFAULT 0 CHECK (settle_index >= 0),
    settle_hash text,
    CHECK ((settle_index = 0) = (settle_hash IS NULL)),
    -- The last block whose payments all have the stated depth.
    block_hash text
);
INSERT INTO provisiond.rail_cursors VALUES (true);
GRANT SELECT, UPDATE ON provisiond.rail_cursors TO app;
