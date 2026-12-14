-- STO-12/13, PRV-51: additive schema at shared-row semantics 5.
-- PRV-41: account labels can share one rejected LNVPS credential.
ALTER TABLE provisiond.provider_account_status
    ADD COLUMN rejected_lnvps_credentials text[] NOT NULL DEFAULT '{}';
ALTER TABLE provisiond.machines ADD COLUMN effective_cancellation_date timestamptz;
CREATE OR REPLACE VIEW provisiond.machine_views AS SELECT m.id,m.tenant_id,m.created_at,
 jsonb_build_object('id',m.id,'name',m.name,'kind',m.kind,'state',m.state,'state_observed_at',provisiond.wire_time(m.state_observed_at),
 'region',m.region,'public_ips',m.public_ips,'provider_account',m.provider_account,
 'committed_sats',COALESCE(c.reserved_sats,0),'runway_until',provisiond.wire_time(m.runway_until),
 'network_restriction',jsonb_build_object('status','unknown','source',NULL,'observed_at',NULL),
 'install_strategies',m.install_strategies,'last_install',NULL,'rate_outage_deadline',NULL,
 'effective_cancellation_date',provisiond.wire_time(m.effective_cancellation_date),
 'earliest_cancellation_date',provisiond.wire_time(m.earliest_cancellation_date),
 'created_at',provisiond.wire_time(m.created_at),'updated_at',provisiond.wire_time(m.updated_at)) AS body
 FROM provisiond.machines m LEFT JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open';

-- Retain the step history when operations age out (STO-33).
CREATE TABLE provisiond.pay_first_steps (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    operation_id uuid NOT NULL,
    step text NOT NULL,
    outcome jsonb NOT NULL CHECK (jsonb_typeof(outcome) = 'object'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX pay_first_worker_step ON provisiond.pay_first_steps (operation_id, step)
    WHERE step NOT IN ('resolution_read', 'payment_listing', 'delivery_in_progress');
CREATE INDEX pay_first_operation_history ON provisiond.pay_first_steps (operation_id, sequence DESC);
CREATE TRIGGER pay_first_steps_retained BEFORE UPDATE OR DELETE OR TRUNCATE ON provisiond.pay_first_steps
    FOR EACH STATEMENT EXECUTE FUNCTION provisiond.forbid_removal();
GRANT SELECT, INSERT ON provisiond.pay_first_steps TO app;
GRANT USAGE ON SEQUENCE provisiond.pay_first_steps_sequence_seq TO app;
