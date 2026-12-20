-- STO-12/13: shared-row semantics 5. This release drops a column the previous one read.
-- PRV-41 (ADR-0057): "The stop MUST store nothing about the credential itself, neither a copy nor
-- any value derived from it." The stop is the account's own `credentials_rejected`, recorded as a
-- driver observation, so an operator can record `healthy` over it (API-63).
UPDATE provisiond.provider_account_status SET status='credentials_rejected',
    source='driver_observation',updated_at=transaction_timestamp()
 WHERE status<>'terminated' AND (cardinality(rejected_lnvps_credentials)>0
    OR (status='credentials_rejected' AND source='provider'));
-- STO-47: the offline recovery step, which an operator runs, recorded every other status here.
UPDATE provisiond.provider_account_status SET source='operator_record',updated_at=transaction_timestamp()
 WHERE source='provider';
ALTER TABLE provisiond.provider_account_status DROP COLUMN rejected_lnvps_credentials;
