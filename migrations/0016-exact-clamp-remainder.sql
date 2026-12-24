-- STO-12/13: contract step at shared-row semantics 5. A release that binds bigint here is replaced.
-- LDG-31/STO-37: the satoshi remainder the clamp writes off is stated exactly. It is the excess of
-- a computed debit over the reservation, so no monetary range bounds it: at a high enough rate one
-- increment passes bigint, and refusing the row would roll back the debit, the meter and the exit.
-- Every retained value keeps its amount. The column stays a whole number of satoshis.
ALTER TABLE provisiond.operator_deficiencies
    ALTER COLUMN clamped_sats TYPE numeric,
    ADD CONSTRAINT operator_deficiencies_clamped_sats_whole CHECK
      (clamped_sats > '-Infinity' AND clamped_sats < 'Infinity' AND clamped_sats = trunc(clamped_sats));
