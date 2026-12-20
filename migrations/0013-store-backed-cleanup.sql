-- STO-12/13: additive schema at shared-row semantics 5.
-- PRV-9 (ADR-0056): the sweep binds a temporary key to its operation only through the identifier
-- the provider gave that registration, which the operation's request_summary records among "any
-- provider-side identifiers that were created" (STO-50). The closed enumeration gains that one
-- member: a JSON array of registration identifiers, never a public key or fingerprint.
ALTER TABLE provisiond.operations DROP CONSTRAINT operations_request_summary_check;
ALTER TABLE provisiond.operations ADD CONSTRAINT operations_request_summary_check
 CHECK (jsonb_typeof(request_summary)='object' AND
   request_summary - ARRAY['kind','machine_id','provider_account','external_id','correlator',
     'offer','setup_fee','first_unit','write_started_at','rescue_exited_cleanly',
     'temporary_key_ids'] = '{}' AND
   (NOT request_summary ? 'temporary_key_ids' OR
    jsonb_typeof(request_summary->'temporary_key_ids')='array'));
-- PRV-9/OPS-32: what the latest complete account pass kept and reported. A complete pass replaces
-- its account's rows; an interrupted pass writes none. The alarm pass raises one episode per row.
-- Each row names the provider account and the resource: a temporary key with no stored owner, or
-- a billable resource no machines row records.
CREATE TABLE provisiond.cleanup_reports (
    provider_account text NOT NULL,
    resource_kind text NOT NULL CHECK (resource_kind IN ('key','machine')),
    resource_id text NOT NULL CHECK (resource_id <> ''),
    details jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(details)='object'),
    observed_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (provider_account, resource_kind, resource_id)
);
GRANT SELECT, INSERT, DELETE ON provisiond.cleanup_reports TO app;
