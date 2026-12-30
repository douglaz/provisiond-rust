//! API-58, WIR-39/41, SEC-45: an operator suspends a tenant, and lifts a suspension.
use super::{
    operator::{idempotency_key, receipt},
    *,
};

/// D-202: what the operator's views of a suspension say beside the operation: every machine that the tenant had when
/// it was suspended or got after it, and the orders that can still become one. `gone` is what a provider's reading
/// proved, so it is `null` until then. That reading can be from before the suspension and be written after it.
const REPORT: &str = "SELECT jsonb_build_object('machines',(
        SELECT COALESCE(jsonb_agg(jsonb_build_object('machine_id',m.id,'provider_account',m.provider_account,
            'external_id',m.external_id,'public_ips',m.public_ips,'state',m.state,
            'gone',CASE WHEN m.meter_stopped_at IS NOT NULL THEN provisiond.wire_time(m.state_observed_at) END,
            'episode_id',e.id,'episode_state',e.state,'operation_id',o.id,'operation_status',o.status)
            ORDER BY m.created_at,m.id),'[]')
        FROM provisiond.machines m
        LEFT JOIN LATERAL (SELECT * FROM provisiond.episodes e WHERE e.machine_id=m.id AND e.key='delete'
            ORDER BY e.state='closed',e.opened_at DESC LIMIT 1) e ON true
        LEFT JOIN provisiond.operations o ON o.id=e.current_operation_id
        WHERE m.tenant_id=p.tenant_id AND (m.meter_stopped_at IS NULL OR m.updated_at>=p.created_at)),
     'unsettled_creates',(SELECT COALESCE(jsonb_agg(c.id ORDER BY c.created_at,c.id),'[]')
        FROM provisiond.operations c WHERE c.tenant_id=p.tenant_id AND c.kind='create' AND c.machine_id IS NULL
            AND c.status IN ('queued','running','needs_reconciliation')))::text
     FROM provisiond.operations p WHERE p.id::text=$1";

fn with_report(mut operation: Value, report: Value) -> Value {
    for name in ["machines", "unsettled_creates"] {
        operation[name] = report[name].clone();
    }
    operation
}

impl State {
    /// The operator's read of an operation. For any other kind it is the ordinary view.
    pub(super) async fn suspension_report(&self, operation: Value) -> Result<Value> {
        if operation["kind"] != "suspend_tenant" {
            return Ok(operation);
        }
        let id = operation["id"].as_str().context("operation id")?;
        let report = self.store.value(REPORT, &[&id]).await?;
        Ok(with_report(operation, report))
    }
    pub(super) async fn tenant_action(
        &self,
        r: &Request,
        correlation: &str,
        principal: &str,
        tenant_override: Option<&str>,
        (tenant, verb): (&str, &str),
    ) -> Result<(u16, Value)> {
        let mut event = json!({"event":"operator_decision","correlation_id":correlation,"principal":principal,
            "tenant":null,"admin_override":tenant_override,"target":tenant,"target_kind":"tenant","verb":verb,
            "reason":null,"operation_id":null,"operation_kind":null,"machine_id":null});
        if uuid::Uuid::parse_str(tenant).is_err() {
            event["target"] = Value::Null;
        }
        let mut outcome = "refused";
        let result = async {
            let key = idempotency_key(r)?;
            if tenant_override.is_some_and(|only| only != tenant) {
                return Err(Error::missing().into());
            }
            let body = wire::parse(&r.body)?;
            if verb == "suspend" {
                let mut bad = wire::unknown(&body, &["acknowledge_destruction", "reason"]);
                if body["acknowledge_destruction"] != true {
                    bad.push("/acknowledge_destruction".into());
                }
                // SEC-32: the audit holds it as it is, so it is a reference and no prose.
                match body["reason"].as_str().filter(|reason| wire::opaque(reason)) {
                    Some(reason) => event["reason"] = json!(reason),
                    None => bad.push("/reason".into()),
                }
                wire::least(bad)?;
            } else {
                wire::least(wire::unknown(&body, &[]))?;
            }
            let fingerprint = wire::fingerprint(&r.method, &r.target, &body);
            let component = self.store.component();
            let mut tx = component.begin().await?;
            if let Some(response) = receipt(&mut tx, principal, key, &fingerprint).await? {
                tx.rollback().await?;
                outcome = "replayed";
                return Ok(response);
            }
            let known = "SELECT id FROM provisiond.tenants WHERE id=$1";
            if tx.rows(known, &[&tenant]).await?.is_empty() {
                return Err(Error::missing().into());
            }
            event["tenant"] = json!(tenant);
            tx.serialize_tenants(&[tenant]).await?;
            self.operator_ceiling(&mut tx, principal, verb, &mut event).await?;
            let (status, resource, id, response) = if verb == "suspend" {
                // API-58 step 1: every write of the tenant takes the same lock and reads this status after it.
                let suspended = "UPDATE provisiond.tenants SET status='suspended' WHERE id=$1 RETURNING id";
                if tx.rows(suspended, &[&tenant]).await?.is_empty() {
                    // A signup that expired since it was read above.
                    return Err(Error::missing().into());
                }
                let id = self.queue.suspend(&mut tx, tenant, correlation, &body).await?;
                event["operation_id"] = json!(id);
                event["operation_kind"] = json!("suspend_tenant");
                let view = "SELECT body::text FROM provisiond.operation_views WHERE id::text=$1";
                let mut read = Vec::new();
                for sql in [view, REPORT] {
                    let rows = tx.rows(sql, &[&id]).await?;
                    let text: &str = rows.first().context("admitted suspension")?.get(0);
                    read.push(serde_json::from_str::<Value>(text)?);
                }
                let report = read.pop().context("report")?;
                let view = read.pop().context("operation")?;
                (202, "operation", id, with_report(view, report))
            } else {
                // WIR-41: the parent's own state is the fence. Under a live one a new machine would be deleted too.
                let running = "SELECT id FROM provisiond.operations WHERE tenant_id=$1 AND kind='suspend_tenant' AND status IN ('queued','running')";
                if !tx.rows(running, &[&tenant]).await?.is_empty() {
                    return Err(Error::conflict(Reason::SuspensionInFlight).into());
                }
                let active = "UPDATE provisiond.tenants SET status='active',activated_at=COALESCE(activated_at,transaction_timestamp()) WHERE id=$1 AND status<>'pending' RETURNING id";
                if tx.rows(active, &[&tenant]).await?.is_empty() {
                    // API-34: only a payment activates a signup.
                    return Err(Error::conflict(Reason::State).into());
                }
                let response = json!({"tenant_id":tenant,"status":"active"});
                (200, "tenant", uuid::Uuid::new_v4().to_string(), response)
            };
            tx.rows("INSERT INTO provisiond.idempotency_records(scope_kind,scope_id,key,fingerprint,resource_kind,resource_id,status,response_body,expires_at) VALUES('operator',$1,$2,$3,$4,$5::text::uuid,$6,$7::text::jsonb,transaction_timestamp()+$8::bigint*interval '1 second') RETURNING resource_id",&[&principal,&key,&fingerprint,&resource,&id,&status,&response.to_string(),&self.p.n("receipt_seconds")]).await?;
            self.commit_decision(&component, tx, &event, &mut outcome).await?;
            Ok((status as u16, response))
        }
        .await;
        self.decided(event, outcome, &result);
        result
    }
}
