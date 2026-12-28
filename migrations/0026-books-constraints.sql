-- STO-12/13: contract step at shared-row semantics 5. Each part of the model's well-formedness of the
-- books (`TenantWf`, `BooksWf`, `SnapOk` in lean/Provisiond/Solvency.lean) that one row or one key can
-- state, and that no earlier migration states. docs/testing.md lists every part and what checks it.
-- Existing rows are checked: a row that breaks one refuses the migration, and docs/release.md finds it.

-- LDG-32: closing a commitment releases all of it.
ALTER TABLE provisiond.commitments
    ADD CONSTRAINT commitment_closed_holds_nothing CHECK (state='open' OR reserved_sats=0),
    ADD CONSTRAINT commitment_of_tenant UNIQUE (id,tenant_id);

-- LDG-30/39: a machine's commitment is its tenant's, and a debit is paid by its own tenant's commitment.
ALTER TABLE provisiond.machines
    ADD CONSTRAINT machine_of_tenant UNIQUE (id,tenant_id),
    ADD CONSTRAINT machine_customer_rate CHECK (customer_rate_num>=0 AND customer_rate_den>0);
ALTER TABLE provisiond.commitments
    ADD CONSTRAINT commitment_machine_same_tenant FOREIGN KEY (machine_id,tenant_id)
        REFERENCES provisiond.machines(id,tenant_id);
ALTER TABLE provisiond.ledger_entries
    ADD CONSTRAINT ledger_commitment_same_tenant FOREIGN KEY (commitment_id,tenant_id)
        REFERENCES provisiond.commitments(id,tenant_id),
    ADD CONSTRAINT ledger_debit_has_commitment CHECK
        (kind NOT IN ('usage_debit','setup_fee_debit','first_unit_debit') OR commitment_id IS NOT NULL),
-- LDG-1/31: what a customer owes is never less than nothing, and a credit adds.
    ADD CONSTRAINT ledger_sign CHECK
        (CASE kind WHEN 'topup' THEN amount_sats>0 WHEN 'correction' THEN true ELSE amount_sats<0 END),
    ADD CONSTRAINT ledger_entry_amount UNIQUE (id,tenant_id,amount_sats);

-- LDG-47: a payment and its credit have one tenant and one amount.
ALTER TABLE provisiond.payments
    ADD CONSTRAINT payment_credited_exactly FOREIGN KEY (ledger_entry_id,credited_tenant_id,amount_sats)
        REFERENCES provisiond.ledger_entries(id,tenant_id,amount_sats);

-- LDG-31/64, STO-37: the operator's part of a clamped debit is an amount, and an outage's seconds are
-- those between its two ends, rounded up. A subject has one open outage at a time.
ALTER TABLE provisiond.operator_deficiencies
    ADD CONSTRAINT deficiency_clamp_positive CHECK (clamped_sats>0),
    ADD CONSTRAINT deficiency_outage_seconds CHECK (CASE
        WHEN cause<>'rate_outage' THEN absorbed_from IS NULL AND absorbed_until IS NULL
        WHEN absorbed_from IS NULL THEN false
        WHEN absorbed_until IS NULL THEN absorbed_seconds=0
        ELSE absorbed_until>=absorbed_from
            AND absorbed_seconds=ceil(extract(epoch FROM absorbed_until-absorbed_from)) END);
CREATE UNIQUE INDEX rate_outage_one_open ON provisiond.operator_deficiencies(subject_kind,subject_id)
    WHERE cause='rate_outage' AND absorbed_until IS NULL;

-- OPS-42/48: a fence is one of the machine's own episodes, and a gone machine has none.
ALTER TABLE provisiond.episodes ADD CONSTRAINT episode_of_machine UNIQUE (id,machine_id);
ALTER TABLE provisiond.machines
    ADD CONSTRAINT machine_fence_own_episode FOREIGN KEY (destroy_committed,id)
        REFERENCES provisiond.episodes(id,machine_id),
    ADD CONSTRAINT machine_gone_unfenced CHECK (meter_stopped_at IS NULL OR destroy_committed IS NULL);
