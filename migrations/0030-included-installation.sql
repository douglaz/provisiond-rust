-- STO-9, OPS-52: only an unresolved create with an included installation may retain its inputs.
ALTER TABLE provisiond.operations
    ADD COLUMN installation_request jsonb,
    ADD COLUMN installation_step text,
    ADD COLUMN installation_attempt integer,
    ADD COLUMN installation_pins jsonb,
    ADD COLUMN installation_step_at timestamptz,
    ADD COLUMN installation_cancel_sent_at timestamptz,
    ADD CONSTRAINT installation_request_unresolved CHECK (
        installation_request IS NULL OR (kind='create' AND status='needs_reconciliation' AND request IS NULL
            AND request_summary#>>'{offer,accepted_terms,offer,included_install}' IS NOT NULL)),
    ADD CONSTRAINT installation_step_valid CHECK (
        (installation_step IS NULL AND installation_attempt IS NULL AND installation_step_at IS NULL)
        OR (kind='create' AND installation_step IN ('installing','restarting','cancelling')
            AND installation_attempt IS NOT NULL AND installation_attempt BETWEEN 0 AND 2
            AND installation_step_at IS NOT NULL AND request_summary->>'external_id' IS NOT NULL));

-- STO-50/OPS-53: the deadline is the only additional request field retained here.
ALTER TABLE provisiond.operations DROP CONSTRAINT operations_request_summary_check;
ALTER TABLE provisiond.operations ADD CONSTRAINT operations_request_summary_check CHECK (
    jsonb_typeof(request_summary)='object' AND
    request_summary - ARRAY['kind','machine_id','provider_account','external_id','correlator',
        'offer','setup_fee','first_unit','write_started_at','rescue_exited_cleanly','temporary_key_ids',
        'ready_by'] = '{}'::jsonb AND
    (NOT request_summary ? 'temporary_key_ids' OR jsonb_typeof(request_summary->'temporary_key_ids')='array') AND
    (NOT request_summary ? 'ready_by' OR (kind='create'
        AND request_summary#>>'{offer,machine_kind}' IS NOT DISTINCT FROM 'bare_metal'
        AND jsonb_typeof(request_summary->'ready_by')='string')));

CREATE FUNCTION provisiond.installation_input(body jsonb, summary jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog AS $$
    SELECT CASE WHEN summary#>>'{offer,accepted_terms,offer,included_install}' IS NOT NULL
        AND body IS NOT NULL THEN jsonb_build_object(
            'hostname', body->'hostname', 'ssh_public_keys', body->'ssh_public_keys', 'user_data', body->'user_data')
    END
$$;
