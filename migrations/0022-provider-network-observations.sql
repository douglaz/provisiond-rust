-- PRV-35, WIR-47: a clear mapped read records false, which renders unknown.
ALTER TABLE provisiond.machines
    ADD COLUMN provider_restricted boolean,
    ADD COLUMN provider_observed_at timestamptz,
    ADD CHECK ((provider_restricted IS NULL) = (provider_observed_at IS NULL));

CREATE OR REPLACE VIEW provisiond.machine_views AS SELECT m.id,m.tenant_id,m.created_at,
 jsonb_build_object('id',m.id,'name',m.name,'kind',m.kind,'state',m.state,'state_observed_at',provisiond.wire_time(m.state_observed_at),
 'region',m.region,'public_ips',m.public_ips,'provider_account',m.provider_account,
 'committed_sats',COALESCE(c.reserved_sats,0),'runway_until',provisiond.wire_time(m.runway_until),
 'network_restriction',jsonb_build_object(
   'status',CASE WHEN m.provider_restricted THEN 'restricted' ELSE 'unknown' END,
   'source',CASE WHEN m.provider_restricted THEN 'provider_api' END,
   'observed_at',CASE WHEN m.provider_restricted THEN provisiond.wire_time(m.provider_observed_at) END),
 'install_strategies',m.install_strategies,'last_install',NULL,
 'rate_outage_deadline',(SELECT provisiond.wire_time(d.deadline) FROM provisiond.outage_deadlines d WHERE d.machine_id=m.id),
 'effective_cancellation_date',provisiond.wire_time(m.effective_cancellation_date),
 'earliest_cancellation_date',provisiond.wire_time(m.earliest_cancellation_date),
 'created_at',provisiond.wire_time(m.created_at),'updated_at',provisiond.wire_time(m.updated_at)) AS body
 FROM provisiond.machines m LEFT JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open';
