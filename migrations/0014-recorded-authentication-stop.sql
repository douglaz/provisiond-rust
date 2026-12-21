-- STO-12/13: shared-row semantics 5. This release drops a column the previous one read.
-- PRV-41 (ADR-0057): "The stop MUST store nothing about the credential itself, neither a copy nor
-- any value derived from it." The stop is the account's own `credentials_rejected`, recorded as a
-- driver observation, so an operator can record `healthy` over it (API-63).
-- A digest says only that some LNVPS account shares the refused credential, and the previous release
-- stored it on the account that met the refusal. The store cannot tell which others hold that
-- credential, so any digest stops every LNVPS account and an operator records `healthy` on the
-- unaffected ones.
UPDATE provisiond.provider_account_status s SET status='credentials_rejected',
    source='driver_observation',updated_at=transaction_timestamp()
 WHERE status<>'terminated' AND (cardinality(rejected_lnvps_credentials)>0
    OR (status='credentials_rejected' AND source='provider')
    OR (EXISTS(SELECT 1 FROM provisiond.provider_accounts a
            WHERE a.account=s.provider_account AND a.descriptor->>'kind'='lnvps')
        AND EXISTS(SELECT 1 FROM provisiond.provider_account_status d
            WHERE cardinality(d.rejected_lnvps_credentials)>0)));
-- STO-47: the offline recovery step, which an operator runs, recorded every other status here.
UPDATE provisiond.provider_account_status SET source='operator_record',updated_at=transaction_timestamp()
 WHERE source='provider';
ALTER TABLE provisiond.provider_account_status DROP COLUMN rejected_lnvps_credentials;
