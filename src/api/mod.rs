//! API-7/33/43/57, WIR-4/4a: local customer service; no provider dependency.
mod accounts;
mod audit;
mod auth;
mod billing;
mod catalogue;
mod correlation;
mod deposit_mint;
mod entrance;
mod extension;
mod funding;
mod invitations;
mod operator;
mod pacing;
mod routes;
mod selection;
mod status;
mod suspension;
use crate::{
    engine::{CreateRequest, DeleteRequest, Enqueue, EpisodeAction, Queue},
    http::{self, Request},
    local::Parameters,
    pricing,
    store::{CheckoutRefused, CommitOutcome, Store, Trace, Transaction},
    wire::{self, Error, Reason},
};
use anyhow::{Context, Result, ensure};
use audit::{Audit, Stage};
use auth::Admission;
use routes::{Act, Listener};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    net::{IpAddr, SocketAddr},
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use subtle::ConstantTimeEq;
use tokio::{
    net::{TcpListener, TcpStream},
    sync::Semaphore,
    task::JoinSet,
};
// STO-33/25, DOM-21, OPS-3: one stored deadline across every resolving
// operation receipt, including other scopes. Select candidate identities before
// aggregation, without narrowing the receipts by scope/tenant. A single statement
// observes state, deadline and time, including permanent receipt-only identities.
fn operation_history(operations: &str, receipts: &str, retention_seconds: i64) -> String {
    format!(
        "(SELECT COALESCE(o.id,d.resource_id) AS id,o.tenant_id,o.created_at,v.body,COALESCE(d.expires_at,o.age_deadline) AS expires_at,COALESCE(o.status IN ('succeeded','failed') AND COALESCE(d.expires_at,o.age_deadline)<=statement_timestamp(),false) AS expired FROM (SELECT candidate.id,candidate.tenant_id,candidate.created_at,candidate.status,candidate.updated_at+{retention_seconds}::bigint*interval '1 second' AS age_deadline FROM provisiond.operations candidate WHERE {operations} UNION ALL SELECT candidate.id,candidate.tenant_id,candidate.created_at,'failed',candidate.retained_until FROM provisiond.retired_operations candidate WHERE {operations}) o FULL JOIN (SELECT i.resource_id,max(i.expires_at) AS expires_at FROM provisiond.idempotency_records i WHERE i.resource_kind='operation' AND {receipts} GROUP BY i.resource_id) d ON d.resource_id=o.id LEFT JOIN provisiond.operation_views v ON v.id=o.id)"
    )
}
// STO-14/24/25/33: resolve all receipts for the settled candidate set once,
// including other scopes, rather than scanning live receipts per operation.
// Receipt presence is distinct from expiry; receiptless rows keep the strict age
// fallback. Both statements evaluate this relation afresh at statement time.
const SETTLED_RETENTION: &str = "(WITH candidates AS MATERIALIZED (
    SELECT o.id,o.updated_at FROM provisiond.operations o
    WHERE o.status IN ('succeeded','failed')
      AND NOT (o.installation_step IS NOT DISTINCT FROM 'cancelling' AND o.resolution='absent'
        AND o.resolution_evidence->>'first_unit_charged' IS NOT DISTINCT FROM 'true'
        AND o.resolved_at >= date_trunc('month',statement_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
      AND NOT (o.kind='create'
        AND COALESCE(o.request_summary->'temporary_key_ids','[]'::jsonb)<>'[]'::jsonb
        AND EXISTS (SELECT 1 FROM provisiond.machines m WHERE m.provider_account=o.provider_account
          AND (m.id=o.machine_id OR (m.correlator_kind='operation_uuid' AND m.correlator_value=o.id::text))
          AND (m.state<>'deleted' OR COALESCE(m.meter_stopped_at,m.updated_at)
              >=statement_timestamp()-$1::bigint*interval '1 second'))))
    SELECT c.id,COALESCE(r.expires_at,c.updated_at+$1::bigint*interval '1 second') AS retained_until
    FROM candidates c LEFT JOIN (SELECT r.resource_id,max(r.expires_at) AS expires_at
        FROM provisiond.idempotency_records r JOIN candidates c ON c.id=r.resource_id
        WHERE r.resource_kind='operation' GROUP BY r.resource_id) r ON r.resource_id=c.id
    WHERE (r.resource_id IS NOT NULL AND r.expires_at<=statement_timestamp())
       OR (r.resource_id IS NULL AND c.updated_at<statement_timestamp()-$1::bigint*interval '1 second'))";
// WIR-16: earliest_runway_until is the minimum non-null runway_until over the
// non-deleted billable machines: running, stopped and cancellation_scheduled
// (LDG-37) and failed, which does not stop the meter (LDG-74; D-82).
const BALANCE_TOTALS: &str = "CASE WHEN (SELECT ledger_valid FROM provisiond.spending_health WHERE singleton)
    THEN jsonb_build_object('balance_sats',COALESCE((SELECT balance_after FROM provisiond.ledger_entries WHERE tenant_id=$1 ORDER BY seq DESC LIMIT 1),0),'committed_sats',COALESCE((SELECT sum(reserved_sats) FROM provisiond.commitments WHERE tenant_id=$1 AND state='open'),0),'earliest_runway_until',(SELECT provisiond.wire_time(min(runway_until)) FROM provisiond.machines WHERE tenant_id=$1 AND state IN ('running','stopped','cancellation_scheduled','failed') AND NOT EXISTS(SELECT FROM provisiond.runway_graces g WHERE g.machine_id=machines.id AND g.closed_at IS NULL AND g.revive_at IS NULL))) ELSE 'null'::jsonb END";

fn operation_result(v: &Value) -> Result<Value> {
    if !v["body"].is_null() && v["expired"] != true {
        return Ok(v["body"].clone());
    }
    Err(if v["retained_until"].is_null() {
        Error::missing()
    } else {
        Error::new(
            "gone",
            "operation removed by retention; read machines and balance",
            false,
            json!({"retained_until":v["retained_until"]}),
        )
    }
    .into())
}

struct State {
    store: Arc<Store>,
    p: Parameters,
    admission: Admission,
    catalog: BTreeMap<String, Value>,
    queue: Box<dyn Enqueue>,
    sources: Mutex<BTreeMap<IpAddr, Arc<Semaphore>>>,
    rates: Mutex<BTreeMap<String, (Instant, i64)>>,
    source_rates: Mutex<BTreeMap<(IpAddr, bool), (Instant, i64)>>,
    operator_sources: Mutex<BTreeMap<(IpAddr, bool), (Instant, i64)>>,
    proxies: entrance::Proxies,
    /// D-219: the requests that one address holds, and how many it may.
    places: entrance::Places<IpAddr>,
    share: usize,
    /// D-219: the customers that are sending a large body, and the room for all of them.
    senders: entrance::Places<String>,
    large_bodies: Arc<Semaphore>,
    enrolment: invitations::Mode,
    deposit_limits: deposit_mint::Limits,
    trace: Trace,
    operators: Option<operator::Authority>,
    rail: Arc<funding::Rail>,
}
impl State {
    /// A panic inside one of these locks fails every later request that takes it.
    fn poisoned(&self) -> bool {
        self.sources.is_poisoned()
            || self.rates.is_poisoned()
            || self.source_rates.is_poisoned()
            || self.operator_sources.is_poisoned()
            || self.admission.poisoned()
    }
}
/// WIR-10a: the closed values of an operation view that a list may be filtered by.
const STATUSES: [&str; 5] = [
    "queued",
    "running",
    "succeeded",
    "failed",
    "needs_reconciliation",
];
const REQUESTERS: [&str; 3] = ["caller", "system", "operator"];
const SYSTEM_REASONS: [&str; 4] = [
    "exhausted",
    "late_attach_cleanup",
    "tenant_suspended",
    "rate_outage_bound",
];
fn unsupported() -> Error {
    Error::new(
        "unsupported",
        "operation outside local prototype",
        false,
        json!({"provider_account":null,"capability":"local_subset"}),
    )
}
fn gate(name: &str) -> Error {
    Error::new(
        "halted",
        "purchase gate closed",
        true,
        json!({"gate":name,"retry_after_ms":1000}),
    )
}
/// D-219: how many large bodies are in memory at once.
const LARGE_BODIES: usize = 2;
fn overload() -> Error {
    Error::new(
        "overloaded",
        "store checkout unavailable",
        true,
        json!({"retry_after_ms":250}),
    )
}
fn as_error(e: anyhow::Error) -> Error {
    if let Some(e) = e.downcast_ref::<Error>() {
        return e.clone();
    }
    if format!("{e:#}").contains("pool checkout") {
        overload()
    } else {
        Error::new(
            "internal",
            "local request could not complete",
            true,
            json!({}),
        )
    }
}
impl State {
    fn rate(&self, principal: &str, write: bool) -> Result<()> {
        self.rate_in(&self.rates, format!("{principal}:{write}"), write, false)
    }
    fn source_rate(&self, ip: IpAddr, write: bool, operator: bool) -> Result<()> {
        let table = if operator {
            &self.operator_sources
        } else {
            &self.source_rates
        };
        self.rate_in(table, (ip, write), write, true)
    }
    fn rate_in<K: Clone + Ord>(
        &self,
        table: &Mutex<BTreeMap<K, (Instant, i64)>>,
        key: K,
        write: bool,
        source: bool,
    ) -> Result<()> {
        let mut rates = table.lock().expect("rates");
        let interval = Duration::from_millis(self.p.n("rate_interval_ms") as u64);
        rates.retain(|_, (start, _)| start.elapsed() < interval);
        if !rates.contains_key(&key) && rates.len() >= 4096 {
            if !source {
                return Err(Error::new(
                    "rate_limited",
                    "traffic capacity",
                    true,
                    json!({"retry_after_ms":self.p.n("rate_interval_ms")}),
                )
                .into());
            }
            // A burst of distinct sources must not close admission to a new caller, nor end the
            // pause of a source that used up its allowance while another can make room.
            let oldest = rates
                .iter()
                .min_by_key(|(_, (start, left))| (*left == 0, *start))
                .map(|(key, _)| key.clone())
                .expect("full source rates");
            rates.remove(&oldest);
        }
        let entry = rates
            .entry(key)
            .or_insert((Instant::now(), self.p.pacing(source, write)));
        if entry.1 <= 0 {
            return Err(Error::new("rate_limited","request pacing",true,json!({"retry_after_ms":(interval-entry.0.elapsed().min(interval)).as_millis().max(1) as u64})).into());
        }
        entry.1 -= 1;
        Ok(())
    }
    async fn authenticate(&self, r: &Request) -> Result<Value> {
        let token = auth::bearer(r, "pvd_s_").ok_or_else(auth::spending_required)?;
        let digest = wire::digest(token.as_bytes());
        let tenant=self.store.value("SELECT COALESCE((SELECT jsonb_build_object('id',id,'status',status,'digest',credential_digest,'generation',credential_generation) FROM provisiond.tenants WHERE credential_digest=$1 AND issued_credential_generation=credential_generation),'null'::jsonb)::text",&[&digest]).await?;
        let stored = tenant["digest"]
            .as_str()
            .unwrap_or("0000000000000000000000000000000000000000000000000000000000000000");
        if !bool::from(digest.as_bytes().ct_eq(stored.as_bytes())) || tenant.is_null() {
            return Err(auth::spending_required().into());
        }
        Ok(tenant)
    }
    /// API-56/WIR-38/API-7: recovery-only maintenance, serialized per tenant.
    /// No response containing a live bearer is retained for replay.
    async fn revoke(&self, r: &Request, correlation: &str, audit: &Audit) -> Result<(u16, Value)> {
        let token = auth::bearer(r, "pvd_r_").ok_or_else(auth::recovery_required)?;
        let digest = wire::digest(token.as_bytes());
        let tenant = self.store.value("SELECT COALESCE((SELECT jsonb_build_object('id',id,'digest',recovery_digest) FROM provisiond.tenants WHERE recovery_digest=$1),'null'::jsonb)::text", &[&digest]).await?;
        if tenant.is_null()
            || !bool::from(
                digest
                    .as_bytes()
                    .ct_eq(tenant["digest"].as_str().unwrap_or("").as_bytes()),
            )
        {
            return Err(auth::recovery_required().into());
        }
        let id = tenant["id"].as_str().context("recovery tenant")?;
        // SEC-32: the recovery credential identified the caller; every outcome from here is recorded.
        audit.identify(id, "recovery", None);
        self.rate(id, true)?;
        let key = r
            .headers
            .get("idempotency-key")
            .map(String::as_str)
            .unwrap_or("");
        ensure!(
            (8..=200).contains(&key.len())
                && key
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b)),
            Error::new(
                "invalid_request",
                "invalid idempotency key",
                false,
                json!({})
            )
        );
        let body = wire::parse(&r.body)?;
        wire::least(wire::unknown(&body, &[]))?;
        let fingerprint = wire::fingerprint(&r.method, &r.target, &body);
        let component = self.store.component();
        let mut tx = component.begin().await?;
        tx.serialize_tenants(&[id]).await?;
        deposit_mint::vacant(&mut tx, id, key, &fingerprint).await?;
        let prior = tx.rows("SELECT fingerprint FROM provisiond.credential_replacements WHERE tenant_id=$1 AND key=$2", &[&id,&key]).await?;
        if let Some(row) = prior.first() {
            audit.stage(Stage::Replay);
            return Err(Error::conflict(if row.get::<_, String>(0) == fingerprint {
                Reason::CredentialAlreadyReplaced
            } else {
                Reason::IdempotencyMismatch
            })
            .into());
        }
        // STO-35 principal keys also conflict with ordinary retained requests.
        if !tx.rows("SELECT key FROM provisiond.idempotency_records WHERE scope_kind='tenant' AND scope_id=$1 AND key=$2", &[&id,&key]).await?.is_empty() {
            audit.stage(Stage::Replay);
            return Err(Error::conflict(Reason::IdempotencyMismatch).into());
        }
        let replacement = auth::secret("pvd_s_")?;
        let rows = tx.rows("UPDATE provisiond.tenants SET credential_digest=$2,credential_generation=credential_generation+1,issued_credential_generation=credential_generation+1 WHERE id=$1 AND recovery_digest=$3 RETURNING credential_generation,provisiond.wire_time(transaction_timestamp())", &[&id,&wire::digest(replacement.as_bytes()),&digest]).await?;
        let row = rows.first().ok_or_else(|| {
            Error::new(
                "authentication",
                "recovery credential expired",
                false,
                json!({"reason":"token"}),
            )
        })?;
        let generation: i64 = row.get(0);
        let revoked_at: String = row.get(1);
        tx.rows("INSERT INTO provisiond.credential_replacements(tenant_id,key,fingerprint) VALUES($1,$2,$3) RETURNING key", &[&id,&key,&fingerprint]).await?;
        self.commit_request(&component, tx, audit, correlation)
            .await?;
        Ok((
            200,
            json!({"spending_token":replacement,"credential_generation":generation,"revoked_at":revoked_at}),
        ))
    }
    async fn receipt(
        &self,
        tenant: &str,
        key: &str,
        fingerprint: &str,
        audit: Option<&Audit>,
    ) -> Result<Option<(u16, Value)>> {
        // STO-33/API-11: operation state and effective expiry are read together,
        // including logical expiry before housekeeping. Deposit responses retain
        // their same-session post-read destination check and original expiry rule.
        let history = operation_history(
            "candidate.id=r.resource_id AND r.resource_kind='operation'",
            "i.resource_id=r.resource_id AND r.resource_kind='operation'",
            self.p.n("retention_seconds"),
        );
        let sql = format!(
            "SELECT CASE WHEN EXISTS(SELECT 1 FROM provisiond.credential_replacements WHERE tenant_id=$1 AND key=$2) THEN jsonb_build_object('credential_replaced',true) ELSE COALESCE((SELECT jsonb_build_object('fingerprint',r.fingerprint,'resource_kind',r.resource_kind,'resource_id',r.resource_id,'machine_id',COALESCE((SELECT o.machine_id FROM provisiond.operations o WHERE o.id=r.resource_id),(SELECT o.machine_id FROM provisiond.retired_operations o WHERE o.id=r.resource_id)),'status',r.status,'body',r.response_body,'expires',provisiond.wire_time(r.expires_at),'expired',r.expires_at<=statement_timestamp(),'operation',jsonb_build_object('body',h.body,'expired',h.expired,'retained_until',provisiond.wire_time(h.expires_at))) FROM provisiond.idempotency_records r LEFT JOIN LATERAL {history} h ON r.resource_kind='operation' AND h.id=r.resource_id AND (h.tenant_id=$1 OR h.tenant_id IS NULL) WHERE r.scope_kind='tenant' AND r.scope_id=$1 AND r.key=$2),'null'::jsonb) END::text"
        );
        let v = self.store.destination_value(&sql, &[&tenant, &key]).await?;
        if v.is_null() {
            return Ok(None);
        }
        // SEC-32: a record under this key exists, so this request is a replay whatever follows:
        // the stored reply, or a refusal because it is gone or belongs to another request.
        if let Some(audit) = audit {
            audit.stage(Stage::Replay);
        }
        if v["credential_replaced"] == true || v["fingerprint"] != fingerprint {
            return Err(Error::conflict(Reason::IdempotencyMismatch).into());
        }
        if v["resource_kind"] == "operation" {
            // SEC-32: the matching replay names its operation, and the machine its operation row
            // names (live or retired), whether it is answered or refused as gone.
            if let Some(audit) = audit {
                if let Some(id) = v["resource_id"].as_str() {
                    audit.operation(id);
                }
                if let Some(machine) = v["machine_id"].as_str() {
                    audit.machine(machine);
                }
            }
            return Ok(Some((202, operation_result(&v["operation"])?)));
        }
        if v["expired"] == true {
            return Err(Error::new(
                "gone",
                "receipt retention ended; read machines and balance before deciding",
                false,
                json!({"retained_until":v["expires"]}),
            )
            .into());
        }
        Ok(Some((
            v["status"].as_u64().context("status")? as u16,
            v["body"].clone(),
        )))
    }
    async fn operation(&self, tenant: &str, id: &str) -> Result<Value> {
        // DOM-21/WIR-27: use the same snapshot and maximum as keyed replay.
        // Tombstone authorization remains tenant-scoped; deadline aggregation is
        // across all resolving receipts, never an arbitrary receipt LIMIT 1.
        let history = operation_history(
            "candidate.id::text=$2",
            "i.resource_id::text=$2",
            self.p.n("retention_seconds"),
        );
        let sql = format!(
            "SELECT COALESCE((SELECT jsonb_build_object('body',h.body,'expired',h.expired,'retained_until',provisiond.wire_time(h.expires_at)) FROM {history} h WHERE h.id::text=$2 AND (h.tenant_id=$1 OR (h.tenant_id IS NULL AND EXISTS(SELECT 1 FROM provisiond.idempotency_records r WHERE r.resource_kind='operation' AND r.resource_id=h.id AND r.scope_kind='tenant' AND r.scope_id=$1)))),'null'::jsonb)::text"
        );
        operation_result(&self.store.value(&sql, &[&tenant, &id]).await?)
    }
    async fn handle(
        &self,
        r: &Request,
        source: IpAddr,
        correlation: &str,
        audit: &Audit,
    ) -> Result<(u16, Value)> {
        let path = r.target.split('?').next().unwrap_or(&r.target);
        let write = r.method != "GET";
        let served = routes::act(&r.method, path, Listener::Customer);
        let act = served.map(|(act, _, _)| act);
        let named = served.map_or("", |(_, id, _)| id);
        if act == Some(Act::Token) {
            // WIR-49 uses per-source concurrency only. Disconnect is selected by connection().
            let slots = {
                let mut m = self.sources.lock().expect("sources");
                m.retain(|_, v| {
                    Arc::strong_count(v) > 1
                        || v.available_permits() < self.p.n("source_concurrency") as usize
                });
                if m.len() >= 4096 && !m.contains_key(&source) {
                    return Err(overload().into());
                }
                m.entry(source)
                    .or_insert_with(|| {
                        Arc::new(Semaphore::new(self.p.n("source_concurrency") as usize))
                    })
                    .clone()
            };
            let _permit = slots.try_acquire_owned().map_err(|_| {
                Error::new(
                    "rate_limited",
                    "too many held admission requests",
                    true,
                    // API-49/WIR-49: constant unrelated to admission/remaining delay.
                    json!({"retry_after_ms":1000}),
                )
            })?;
            let v = wire::parse(&r.body)?;
            wire::least(wire::unknown(&v, &[]))?;
            (self.trace)(json!({"event":"token_request_held","correlation_id":correlation}));
            tokio::time::sleep(Duration::from_millis(self.admission.delay_ms)).await;
            let (token, expiry) = self.admission.issue()?;
            (self.trace)(json!({"event":"token_issued","correlation_id":correlation}));
            return Ok((
                200,
                json!({"admission_token":token,"expires_at":auth::time(expiry)}),
            ));
        }
        if act == Some(Act::Enrol) {
            // API-33/40, WIR-12, CNF-8: reserve atomically before other body validation. A body that
            // does not parse holds no token, and is refused as any other without one.
            let v = wire::parse(&r.body).unwrap_or_default();
            let admission = self
                .admission
                .consume(v["admission_token"].as_str().unwrap_or(""))?;
            wire::least(wire::unknown(&v, &["admission_token", "invitation_code"]))?;
            let invitation = invitations::digest(self.enrolment, &v)?;
            let spending = auth::secret("pvd_s_")?;
            let recovery = auth::secret("pvd_r_")?;
            let handle = uuid::Uuid::new_v4().to_string();
            let id = uuid::Uuid::new_v4().to_string();
            let expiry = auth::now() + self.p.n("tenant_seconds");
            let component = self.store.component();
            let mut tx = match component.begin().await {
                Ok(tx) => tx,
                Err(error) => {
                    // STO-55/DOM-17: the retryable checkout refusal permits the
                    // same code again. BEGIN and later errors keep it consumed.
                    if error.is::<CheckoutRefused>() {
                        admission.release_after_checkout_refusal();
                    }
                    return Err(error);
                }
            };
            // STO-55 (D-93): housekeeping is the only other holder of this lock, and on its
            // reserved checkout it can now hold it beside a signup, through its COMMIT. The
            // signup has its connection, so a lock wait here is answered as any failure after
            // the checkout (500 `internal`, retryable; DOM-17 keeps `overloaded` for a refusal
            // before any transaction), but its admission token is usable again, as it was when
            // the shared checkout refused it: this is the transaction's first statement, the
            // session is discarded and no COMMIT is sent, so nothing was written.
            if let Err(error) = tx
                .rows("SELECT pg_advisory_xact_lock(1347572816,0)", &[])
                .await
            {
                if lock_wait(&error) {
                    drop(tx);
                    admission.release_after_checkout_refusal();
                }
                return Err(error);
            }
            let invitation = invitations::admit(&mut tx, &invitation).await?;
            let count: i64 = tx
                .rows(
                    "SELECT count(*) FROM provisiond.tenants WHERE status='pending'",
                    &[],
                )
                .await?[0]
                .get(0);
            if count >= self.p.n("pending_limit") {
                return Err(Error::new(
                    "rate_limited",
                    "pending enrolment capacity",
                    true,
                    json!({"retry_after_ms":1000}),
                )
                .into());
            }
            tx.rows(
                "INSERT INTO provisiond.tenant_identities(id) VALUES($1) RETURNING id",
                &[&id],
            )
            .await?;
            tx.rows("INSERT INTO provisiond.tenants(id,credential_digest,recovery_digest,status) VALUES($1,$2,$3,'pending') RETURNING id",&[&id,&wire::digest(spending.as_bytes()),&wire::digest(recovery.as_bytes())]).await?;
            tx.rows("INSERT INTO provisiond.enrolments(handle,tenant_id,expires_at,invitation_id) VALUES($1::text::uuid,$2,$3::text::timestamptz,$4::text::uuid) RETURNING handle",&[&handle,&id,&auth::time(expiry),&invitation]).await?;
            // SEC-32 (D-83): a signup is recorded once it writes, naming the tenant it creates;
            // there is no caller identity yet.
            audit.signup(&id);
            self.commit_request(&component, tx, audit, correlation)
                .await?;
            // API-37/55, WIR-12: store_both_secrets is the pinned fixture's text,
            // which the implemented recovery route (API-56) makes true (D-82).
            return Ok((
                200,
                json!({"handle":handle,"tenant_id":id,"status":"pending","expires_at":auth::time(expiry),"spending_token":spending,"recovery_credential":recovery,"disclosures":[{"code":"store_both_secrets","text":"These are shown once. Store the recovery credential where your everyday agent cannot reach it; it is the only thing that can revoke a stolen token."},{"code":"no_identity_recovery","text":"Losing both means losing the balance. No identity recovery or refund."},{"code":"signup_expiry","text":"An unfunded signup expires at expires_at. A below-minimum credit does not extend it and remains recoverable only by operator re-attribution, outside this prototype."}]}),
            ));
        }
        if act == Some(Act::Enrolment) {
            let v=self.store.value("SELECT COALESCE((SELECT jsonb_build_object('status',t.status) FROM provisiond.enrolments e JOIN provisiond.tenants t ON t.id=e.tenant_id WHERE e.handle::text=$1),'null'::jsonb)::text",&[&named]).await?;
            if v.is_null() {
                return Err(Error::missing().into());
            }
            return Ok((200, v));
        }
        // WIR-34: operator methods have no customer authentication oracle.
        if routes::hidden(&r.method, path) {
            return Err(Error::missing().into());
        }
        if act == Some(Act::Revoke) {
            return self.revoke(r, correlation, audit).await;
        }
        let tenant = self.authenticate(r).await?;
        let id = tenant["id"].as_str().context("tenant")?;
        // SEC-32: the spending token identified the caller; a changing request is recorded
        // whatever its outcome from here.
        audit.identify(id, "spending", tenant["generation"].as_i64());
        // STO-10, CNF-58: below, a status that is neither pending nor suspended may spend.
        ensure!(
            matches!(
                tenant["status"].as_str(),
                Some("pending" | "active" | "suspended")
            ),
            "unrecognized status of tenant {id}"
        );
        if tenant["status"] == "pending" && !matches!(act, Some(Act::Deposit | Act::DepositRead)) {
            return Err(Error::new(
                "not_activated",
                "funding required",
                false,
                json!({"activation_minimum_sats":self.p.n("activation_sats")}),
            )
            .into());
        }
        self.rate(id, write)?;
        if r.method == "GET" {
            return Ok((200, self.get(r, id, act, named).await?));
        }
        let key = r
            .headers
            .get("idempotency-key")
            .map(String::as_str)
            .unwrap_or("");
        if !(8..=200).contains(&key.len())
            || !key
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
        {
            return Err(Error::new(
                "invalid_request",
                "invalid idempotency key",
                false,
                json!({}),
            )
            .into());
        }
        let delete_machine = (act == Some(Act::Delete)).then_some(named);
        let extended_machine = (act == Some(Act::Extend)).then_some(named);
        // API-7: authorize the named object before parsing its action body.
        if let Some(machine) = delete_machine.or(extended_machine) {
            let owned=self.store.value("SELECT to_json(EXISTS(SELECT 1 FROM provisiond.machines WHERE id::text=$1 AND tenant_id=$2))::text",&[&machine,&id]).await?;
            if owned != true {
                return Err(Error::missing().into());
            }
            audit.machine(machine);
        }
        let v = wire::parse(&r.body)?;
        if delete_machine.is_some() {
            let mut bad = wire::unknown(&v, &["acknowledge_destruction"]);
            if v["acknowledge_destruction"] != true {
                bad.push("/acknowledge_destruction".into());
            }
            wire::least(bad)?;
        } else if extended_machine.is_some() {
            extension::validate(&v)?;
        } else if act == Some(Act::Create) {
            if let Some(account) = v["provider_account"]
                .as_str()
                .filter(|account| !account.is_empty())
            {
                self.authorize_account(id, account).await?;
            }
            let min = self
                .catalog
                .get(v["provider_account"].as_str().unwrap_or(""))
                .map(pricing::wind_seconds)
                .transpose()?;
            wire::validate_create_fields(&v, min)?;
        } else if act == Some(Act::Deposit) {
            let mut bad = wire::unknown(&v, &["amount_sats"]);
            if !v["amount_sats"].as_i64().is_some_and(|v| v > 0) {
                bad.push("/amount_sats".into());
            }
            wire::least(bad)?;
        } else {
            return Err(unsupported().into());
        }
        let fingerprint = wire::fingerprint(&r.method, &r.target, &v);
        if let Some(response) = self.receipt(id, key, &fingerprint, Some(audit)).await? {
            return Ok(response);
        }
        if tenant["status"] == "suspended" {
            return Err(Error::new("suspended", "tenant suspended", false, json!({})).into());
        }
        // API-7 step 5a repeats under tenant serialization to close concurrent replay.
        let component = self.store.component();
        let mut tx = match component.begin().await {
            Ok(tx) => tx,
            Err(error) => {
                #[cfg(feature = "store-test-hooks")]
                if crate::store::test_defect("w4_overload") {
                    self.store
                        .test_overload_entry(correlation, &wire::digest(key.as_bytes()))
                        .await?;
                }
                return Err(error);
            }
        };
        (self.trace)(
            json!({"event":"http_business_begin","correlation_id":correlation,"tenant":id,"key_digest":wire::digest(key.as_bytes())}),
        );
        tx.serialize_tenants(&[id]).await?;
        if !tx
            .rows(
                "SELECT key FROM provisiond.credential_replacements WHERE tenant_id=$1 AND key=$2",
                &[&id, &key],
            )
            .await?
            .is_empty()
        {
            audit.stage(Stage::Replay);
            return Err(Error::conflict(Reason::IdempotencyMismatch).into());
        }
        let prior=tx.rows("SELECT fingerprint FROM provisiond.idempotency_records WHERE scope_kind='tenant' AND scope_id=$1 AND key=$2",&[&id,&key]).await?;
        if !prior.is_empty() {
            audit.stage(Stage::Replay);
            tx.rollback().await?;
            return self
                .receipt(id, key, &fingerprint, Some(audit))
                .await?
                .context("replay disappeared");
        }
        // API-3/34, WIR-5/9a: expiry can reap the authenticated pending principal.
        let status = self.tenant_status(&mut tx, id).await?;
        deposit_mint::vacant(&mut tx, id, key, &fingerprint).await?;
        if act == Some(Act::Deposit) {
            let amount = v["amount_sats"].as_i64().context("amount")?;
            return self
                .deposit_request(
                    tx,
                    deposit_mint::Request {
                        tenant: id,
                        key,
                        fingerprint: &fingerprint,
                        status: &status,
                        amount,
                    },
                    audit,
                    correlation,
                )
                .await;
        }
        let response = if let Some(machine) = delete_machine {
            self.delete(&mut tx, id, machine, r, &v, correlation)
                .await?
        } else if let Some(machine) = extended_machine {
            self.extend(&mut tx, id, machine, key, &fingerprint, &v)
                .await?
        } else {
            self.create(&mut tx, id, key, &fingerprint, &v, correlation)
                .await?
        };
        // API-48, CNF-151: the row says whether this write answers with a result or an operation.
        ensure!(
            served.is_some_and(|(_, _, route)| route.status() == response.0),
            "answer differs from the routing table"
        );
        if audit.is_operation()
            && let Some(operation) = response.1["id"].as_str()
        {
            audit.operation(operation);
        }
        self.commit_request(&component, tx, audit, correlation)
            .await?;
        Ok(response)
    }
    async fn authorize_account(&self, tenant: &str, account: &str) -> Result<()> {
        // API-7 step 4: a named account needs a running descriptor and an assignment.
        if !self.catalog.contains_key(account) {
            return Err(Error::missing().into());
        }
        let v=self.store.value("SELECT to_json(EXISTS(SELECT 1 FROM provisiond.tenant_provider_accounts a JOIN provisiond.provider_account_status s USING(provider_account) WHERE tenant_id=$1 AND provider_account=$2))::text",&[&tenant,&account]).await?;
        if v != true {
            return Err(Error::missing().into());
        }
        Ok(())
    }
    /// API-3/34: recheck the tenant after acquiring its serialization lock.
    async fn tenant_status(&self, tx: &mut Transaction, id: &str) -> Result<String> {
        let rows = tx
            .rows("SELECT status FROM provisiond.tenants WHERE id=$1", &[&id])
            .await?;
        let status: String = rows.first().ok_or_else(auth::spending_required)?.get(0);
        if status == "suspended" {
            return Err(Error::new("suspended", "tenant suspended", false, json!({})).into());
        }
        Ok(status)
    }

    /// LDG-20/40, API-34: the latest instant a deposit minted now may expire, or why there is none.
    async fn deposit_expiry(
        &self,
        tx: &mut Transaction,
        tenant: &str,
        status: &str,
    ) -> Result<i64> {
        if let funding::Rail::Lightning(lnd) = &*self.rail {
            lnd.deposit_gate()?;
        }
        let health = tx
            .rows(
                "SELECT halted,stale FROM provisiond.solvency_verdict($1)",
                &[&self.p.n("solvency_check_age_seconds")],
            )
            .await?;
        for (column, name) in [(0, "solvency"), (1, "solvency_check_stale")] {
            if health[0].get(column) {
                return Err(gate(name).into());
            }
        }
        let mut expiry = auth::now()
            + match &*self.rail {
                funding::Rail::Lightning(lnd) => lnd.expiry,
                _ => self.p.n("deposit_seconds"),
            };
        if status == "pending" {
            let rows = tx.rows("SELECT floor(extract(epoch FROM expires_at))::bigint FROM provisiond.enrolments WHERE tenant_id=$1",&[&tenant]).await?;
            let remaining: i64 = rows
                .first()
                .ok_or_else(|| Error::conflict(Reason::SignupWindowClosed))?
                .get(0);
            expiry = expiry.min(remaining - self.p.n("finality_seconds"));
        }
        if expiry <= auth::now() {
            return Err(Error::conflict(Reason::SignupWindowClosed).into());
        }
        Ok(expiry)
    }
    /// STO-54: strictly increasing, also for a transaction that is rolled back.
    async fn derivation_index(tx: &mut Transaction) -> Result<i64> {
        let sql = "SELECT nextval('provisiond.deposit_derivation_index')";
        Ok(tx.rows(sql, &[]).await?[0].get(0))
    }
}
impl State {
    async fn ceiling(
        &self,
        tx: &mut Transaction,
        tenant: &str,
        name: &str,
        amount: i64,
        limit: i64,
        write: bool,
    ) -> Result<i64> {
        let interval = self.p.n("ceiling_seconds");
        let start = auth::now() / interval * interval;
        let used:i64=tx.rows("SELECT COALESCE((SELECT used FROM provisiond.ceiling_counters WHERE principal=$1 AND ceiling=$2 AND interval_start=$3),0)",&[&tenant,&name,&start]).await?[0].get(0);
        // API-7 step 5c: the zero-amount availability probe must refuse an
        // exhausted allowance before capability/tail reads price the new spend.
        let refused =
            (amount == 0 && used >= limit) || used.checked_add(amount).is_none_or(|n| n > limit);
        let error = || {
            Error::new(
                "ceiling_exceeded",
                "principal allowance exhausted",
                true,
                json!({"ceiling":name,"limit":limit,"interval_seconds":interval,"retry_after_ms":(start+interval-auth::now()).max(1)*1000}),
            )
        };
        if refused {
            return Err(error().into());
        }
        if write {
            let rows=tx.rows("INSERT INTO provisiond.ceiling_counters(principal,ceiling,interval_start,used) VALUES($1,$2,$3,$4) ON CONFLICT(principal,ceiling,interval_start) DO UPDATE SET used=provisiond.ceiling_counters.used+EXCLUDED.used WHERE provisiond.ceiling_counters.used+EXCLUDED.used<=$5 RETURNING used",&[&tenant,&name,&start,&amount,&limit]).await?;
            return Ok(rows.first().ok_or_else(error)?.get(0));
        }
        Ok(used)
    }
    async fn create(
        &self,
        tx: &mut Transaction,
        tenant: &str,
        key: &str,
        fingerprint: &str,
        v: &Value,
        correlation: &str,
    ) -> Result<(u16, Value)> {
        self.ceiling(
            tx,
            tenant,
            "machines_created",
            1,
            self.p.n("created_limit"),
            false,
        )
        .await?;
        self.ceiling(tx, tenant, "spend", 0, self.p.n("spend_limit"), false)
            .await?;
        let selected = self.create_offer(tx, tenant, v).await?;
        let account = selected.account.as_str();
        let descriptor = &selected.descriptor;
        let snapshot = &selected.snapshot;
        let offer_id = v["offer"].as_str().context("offer")?;
        let offer = selected.offer();
        if let Some(o) = offer {
            let ready_by = wire::ready_by(v);
            let minimum = o["min_ready_seconds"].as_i64().filter(|n| *n > 0);
            let valid = if o["kind"] == "bare_metal" {
                match (ready_by, minimum) {
                    (Some(instant), Some(seconds)) => tx.rows(
                        "SELECT $1::text::timestamptz >= clock_timestamp() + $2::bigint * interval '1 second'",
                        &[&instant, &seconds],
                    ).await?[0].get(0),
                    _ => false,
                }
            } else {
                v.get("ready_by").is_none()
            };
            wire::least(if valid {
                vec![]
            } else {
                vec!["/ready_by".into()]
            })?;
            crate::terms::validate_included_install(v, o)?;
        }
        let pay_first = pricing::pay_first(descriptor);
        let runway = v["runway_seconds"].as_i64().context("runway")?;
        let min_runway = pricing::wind_seconds(descriptor)?;
        // WIR-17: an unnamed create can validate its wind-down floor only after selection.
        if runway < min_runway {
            return Err(Error::new(
                "invalid_request",
                "runway below effective wind-down bound",
                false,
                json!({"field":"/runway_seconds","min_runway_seconds":min_runway}),
            )
            .into());
        }
        crate::terms::check_user_data(v, descriptor)?;
        let accepted_rate = &selected.rate;
        let rate = !accepted_rate.is_null();
        if let Some(o) = offer {
            let cap = pricing::capability(o["kind"].as_str().unwrap_or(""));
            if !pricing::has(descriptor, cap) {
                return Err(Error::new(
                    "unsupported",
                    "ordering capability unavailable",
                    false,
                    json!({"provider_account":account,"capability":cap}),
                )
                .into());
            }
        }
        let mut refusals = Vec::new();
        let healthy = snapshot["status"] == "healthy";
        let mut sellable = selected.sellable;
        // API-7: collect a quote failure as a sale refusal once a rate is available.
        let priced = if healthy && sellable && rate {
            let quote = selected.price(runway);
            sellable = quote.is_some();
            quote
        } else {
            None
        };
        if !healthy {
            refusals.push(Error::conflicting(
                Reason::State,
                "provider account unavailable",
                snapshot["status"] != "terminated",
            ));
        }
        if offer.is_some_and(|offer| offer["sold_out"] == true) {
            refusals.push(Error::sold_out());
        } else if !sellable {
            refusals.push(Error::new(
                "invalid_request",
                "offer not sellable",
                false,
                json!({"reason":"offer_not_sellable"}),
            ));
        }
        if snapshot["closed_ms"].as_i64().unwrap_or(0) > 0 {
            refusals.push(Error::new(
                "rate_limited",
                "ordering channel closed",
                true,
                json!({"retry_after_ms":snapshot["closed_ms"]}),
            ));
        }
        if snapshot["solvency"] == true || snapshot["ledger_valid"] != true {
            refusals.push(gate("solvency"));
        }
        if snapshot["check_stale"] != false {
            refusals.push(gate("solvency_check_stale"));
        }
        if !rate {
            refusals.push(gate("rate_unavailable"));
        }
        let cap = v["max_commitment_sats"].as_i64();
        let mut unchecked = Vec::new();
        for check in ["commitment_cap", "balance"] {
            if check == "commitment_cap" && cap.is_none() {
                continue;
            }
            for (applies, because) in [
                (!healthy, "provider_account_not_healthy"),
                (!sellable, "offer_not_sellable"),
                (!rate, "rate_unavailable"),
            ] {
                if applies {
                    unchecked.push(json!({"check":check,"because":because}));
                }
            }
        }
        if let Some(price) = &priced {
            if let Some(cap) = cap
                && cap < price.reserve
            {
                refusals.push(over_cap(cap, price.reserve));
            }
            let available = selected.available()?;
            if available < price.reserve {
                refusals.push(short_balance(available, price.reserve));
            }
        }
        if !refusals.is_empty() {
            return Err(tail_error(refusals, unchecked).into());
        }
        if snapshot["stale"] == true {
            return Err(
                Error::new("provider", "stored offer listing too old", true, json!({})).into(),
            );
        }
        let price = priced.context("price")?;
        let mut o = offer.context("offer")?.clone();
        o["billing_unit"] = pricing::declared_billing_unit(&o, descriptor)
            .context("billing unit")?
            .clone();
        self.ceiling(
            tx,
            tenant,
            "spend",
            price.reserve,
            self.p.n("spend_limit"),
            false,
        )
        .await?;
        // API-63: lock, retain refusing status, then healthy conditional write before opening money.
        let locked:String=tx.rows("SELECT status FROM provisiond.provider_account_status WHERE provider_account=$1 FOR UPDATE",&[&account]).await?[0].get(0);
        let guarded=tx.rows("UPDATE provisiond.provider_account_status SET status=status WHERE provider_account=$1 AND status='healthy' RETURNING status",&[&account]).await?;
        if guarded.is_empty() {
            return Err(tail_error(
                vec![Error::conflicting(
                    Reason::State,
                    "provider account unavailable",
                    locked != "terminated",
                )],
                vec![],
            )
            .into());
        }
        // D-152: under the same row lock, and before any money is set aside.
        tx.room_for(account, None, &o).await?;
        let declared = pricing::cancellation_bound_stamp(&o, descriptor)?;
        let request = CreateRequest {
            tenant: tenant.into(),
            scope_kind: "tenant".into(),
            scope_id: tenant.into(),
            key: key.into(),
            fingerprint: fingerprint.into(),
            receipt_seconds: self.p.n("receipt_seconds"),
            provider_account: account.into(),
            channel: descriptor["channel"].as_str().context("channel")?.into(),
            offer: offer_id.into(),
            offer_is_resource: descriptor["offer_is_resource"] == true,
            reserved_sats: price.reserve,
            setup: price.setup.clone(),
            first_unit: price.unit.clone(),
            offer_snapshot: json!({"offer_id":offer_id,"machine_kind":o["kind"],"install_strategies":o["install_strategies"],"recurring_price":o["recurring_price"],"currency":o["currency"],"recurring_period":if pay_first {"month"} else {"hour"},"declared_cancellation_bound":declared,"billing_unit_seconds":o["billing_unit"]["seconds"],"accepted_terms":{"offer":o,"rate":accepted_rate,"pricing_descriptor":descriptor,"wind_sats":price.wind_sats,"customer_num":price.per_second_num,"customer_den":price.per_second_den,"channel":descriptor["channel"]}}),
        };
        let id = self.queue.create(tx, &request).await.map_err(|e| {
            if e.to_string().contains("resource offer already") {
                anyhow::Error::from(Error::conflict(Reason::State))
            } else {
                e
            }
        })?;
        // API-69, OPS-43: bind the stored worker request to the same account.
        // WIR-3 fingerprints the original body before this field is filled.
        let mut request = v.clone();
        request["provider_account"] = json!(account);
        // STO-21, CNF-80: a key's comment often names a person or an address, and no order needs it.
        for key in request["ssh_public_keys"]
            .as_array_mut()
            .into_iter()
            .flatten()
        {
            let text = key.as_str().unwrap_or_default();
            *key = json!(
                text.split_whitespace()
                    .take(2)
                    .collect::<Vec<_>>()
                    .join(" ")
            );
        }
        tx.rows("UPDATE provisiond.operations SET request=$2::text::jsonb,correlation_id=$3,admitted_sats=$4,request_summary=CASE WHEN $5::text IS NULL THEN request_summary ELSE request_summary||jsonb_build_object('ready_by',$5::text) END WHERE id=$1::text::uuid RETURNING id",&[&id,&request.to_string(),&correlation,&price.reserve,&wire::ready_by(v)]).await?;
        self.ceiling(
            tx,
            tenant,
            "machines_created",
            1,
            self.p.n("created_limit"),
            true,
        )
        .await?;
        self.ceiling(
            tx,
            tenant,
            "spend",
            price.reserve,
            self.p.n("spend_limit"),
            true,
        )
        .await?;
        let body: Value = serde_json::from_str(
            &tx.rows(
                "SELECT body::text FROM provisiond.operation_views WHERE id=$1::text::uuid",
                &[&id],
            )
            .await?[0]
                .get::<_, String>(0),
        )?;
        tx.rows("UPDATE provisiond.idempotency_records SET response_body=$3::text::jsonb WHERE scope_kind='tenant' AND scope_id=$1 AND key=$2 RETURNING resource_id",&[&tenant,&key,&body.to_string()]).await?;
        Ok((202, body))
    }
}
fn over_cap(cap: i64, required: i64) -> Error {
    Error::new(
        "invalid_request",
        "commitment exceeds supplied cap",
        false,
        json!({"field":"/max_commitment_sats","max_commitment_sats":cap,"required_sats":required}),
    )
}
fn short_balance(available: i64, required: i64) -> Error {
    Error::new(
        "insufficient_balance",
        "available balance cannot fund commitment",
        false,
        json!({"available_sats":available,"required_sats":required}),
    )
}
fn tail_error(refusals: Vec<Error>, unchecked: Vec<Value>) -> Error {
    let mut e = refusals[0].clone();
    e.0["retryable"] = json!(refusals.iter().all(|e| e.0["retryable"] == true));
    e.0["details"]["refusals"] = json!(refusals.into_iter().map(|e| e.0).collect::<Vec<_>>());
    e.0["details"]["not_checked"] = json!(unchecked);
    e
}
impl State {
    async fn get(&self, r: &Request, tenant: &str, act: Option<Act>, id: &str) -> Result<Value> {
        if act == Some(Act::DepositRead) {
            let v=self.store.destination_value("SELECT COALESCE((SELECT r.response_body || jsonb_build_object('credits',COALESCE((SELECT jsonb_agg(jsonb_build_object('rail',p.rail,'amount_sats',p.amount_sats,'credited_at',provisiond.wire_time(p.created_at)) ORDER BY p.created_at,p.id) FROM provisiond.payments p WHERE p.deposit_id=d.id),'[]'::jsonb),'credited_sats',COALESCE((SELECT sum(amount_sats) FROM provisiond.payments WHERE deposit_id=d.id),0),'expired',d.expires_at<=clock_timestamp(),'gate',CASE WHEN f.solvency_halt THEN 'solvency' ELSE NULL END,'lightning',(r.response_body->'lightning')||jsonb_build_object('cancelled',d.lightning_cancelled)) FROM provisiond.deposits d JOIN provisiond.idempotency_records r ON r.resource_id=d.id AND r.resource_kind='deposit' CROSS JOIN provisiond.funding_health f WHERE d.id::text=$2 AND d.tenant_id=$1),'null'::jsonb)::text",&[&tenant,&id]).await?;
            if v.is_null() {
                return Err(Error::missing().into());
            }
            return Ok(v);
        }
        if act == Some(Act::Operation) {
            return self.operation(tenant, id).await;
        }
        if act == Some(Act::Machine) {
            let v=self.store.value("SELECT COALESCE((SELECT body FROM provisiond.machine_views WHERE tenant_id=$1 AND id::text=$2),'null'::jsonb)::text",&[&tenant,&id]).await?;
            if v.is_null() {
                return Err(Error::missing().into());
            }
            return Ok(v);
        }
        if matches!(act, Some(Act::Providers | Act::Offers)) {
            let bare_metal = query(&r.target, "include_kinds")?.as_deref() == Some("bare_metal");
            return self
                .provider_catalogue(tenant, (act == Some(Act::Offers)).then_some(id), bare_metal)
                .await;
        }
        if act == Some(Act::Balance) {
            let page = if query(&r.target, "commitments")?.as_deref() == Some("true") {
                self.page(r, tenant, "commitments").await.map(Some)
            } else {
                Ok(None)
            };
            let (mut v, page) = match page {
                Ok(Some(mut page)) => (page["totals"].take(), Ok(Some(page))),
                Err(error) if !error.is::<Error>() => return Err(error),
                page => {
                    // Preserve the totals read's precedence over pagination errors.
                    let sql = format!("SELECT {BALANCE_TOTALS}::text");
                    (self.store.value(&sql, &[&tenant]).await?, page)
                }
            };
            // LDG-70: an acknowledged audit mismatch withholds both totals from this snapshot.
            if v.is_null() {
                return Err(gate("solvency").into());
            }
            v["available_sats"] = json!(
                v["balance_sats"].as_i64().context("balance")?
                    - v["committed_sats"].as_i64().context("commitment")?
            );
            if let Some(mut page) = page? {
                v["commitments"] = page["items"].take();
                v["next_cursor"] = page["next_cursor"].take();
            }
            return Ok(v);
        }
        let collection = match act {
            Some(Act::Machines) => "machines",
            Some(Act::Operations) => "operations",
            _ => return Err(unsupported().into()),
        };
        let p = self.page(r, tenant, collection).await?;
        Ok(json!({collection:p["items"],"next_cursor":p["next_cursor"]}))
    }
    async fn page(&self, r: &Request, tenant: &str, collection: &str) -> Result<Value> {
        self.scoped_page(r, Some(tenant), tenant, collection).await
    }
    // OPS-26/API-23: optional effective tenant is available only to authenticated
    // operator reads. Customer callers always supply their own tenant above.
    async fn scoped_page(
        &self,
        r: &Request,
        tenant: Option<&str>,
        scope: &str,
        collection: &str,
    ) -> Result<Value> {
        let limit = wire::page_limit(query(&r.target, "limit")?.as_deref())?;
        let filter = match collection {
            "commitments" => String::new(),
            "machines" => query(&r.target, "state")?.unwrap_or_default(),
            _ => query(&r.target, "status")?.unwrap_or_default(),
        };
        let operation_query = |key| -> Result<String, Error> {
            Ok(if collection == "operations" {
                query(&r.target, key)?.unwrap_or_default()
            } else {
                String::new()
            })
        };
        let requested = operation_query("requested_by")?;
        let reason = operation_query("system_reason")?;
        let terminal = operation_query("terminal")?;
        for (value, allowed, field) in [
            (
                &filter,
                if collection == "machines" {
                    vec![
                        "requested",
                        "provisioning",
                        "running",
                        "stopped",
                        "rescue",
                        "rebuilding",
                        "deleting",
                        "cancellation_scheduled",
                        "deleted",
                        "failed",
                        "unknown",
                    ]
                } else {
                    STATUSES.to_vec()
                },
                "status",
            ),
            (&requested, REQUESTERS.to_vec(), "requested_by"),
            (&reason, SYSTEM_REASONS.to_vec(), "system_reason"),
        ] {
            if !value.is_empty() && !value.split(',').all(|s| allowed.contains(&s)) {
                return Err(Error::field(&wire::pointer(field)).into());
            }
        }
        if !terminal.is_empty() && !matches!(terminal.as_str(), "true" | "false") {
            return Err(Error::field("/terminal").into());
        }
        let mut cursor_time = String::new();
        let mut cursor_id = String::new();
        if let Some(cursor) = query(&r.target, "cursor")? {
            let data = self
                .admission
                .open(&cursor)
                .ok_or_else(|| Error::field("/cursor"))?;
            let value: Value = serde_json::from_str(&data).map_err(|_| Error::field("/cursor"))?;
            if value["tenant"] != scope
                || value["collection"] != collection
                || value["filter"] != filter
                || value["requested"] != requested
                || value["reason"] != reason
                || value["terminal"] != terminal
            {
                return Err(Error::field("/cursor").into());
            }
            cursor_time = value["time"]
                .as_str()
                .ok_or_else(|| Error::field("/cursor"))?
                .into();
            cursor_id = value["id"]
                .as_str()
                .ok_or_else(|| Error::field("/cursor"))?
                .into();
        }
        // STO-33/CNF-158: logical expiry also excludes settled collection rows,
        // independently of physical sweep timing. Unsettled rows never expire.
        let history = operation_history(
            "($1::text IS NULL OR candidate.tenant_id=$1)",
            "i.resource_id IN (SELECT id FROM provisiond.operations WHERE $1::text IS NULL OR tenant_id=$1)",
            self.p.n("retention_seconds"),
        );
        let operation_table = format!("(SELECT * FROM {history} h WHERE NOT h.expired)");
        let table = match collection {
            "machines" => "provisiond.machine_views",
            "operations" => &operation_table,
            _ => {
                "(SELECT id,tenant_id,opened_at AS created_at,jsonb_build_object('machine_id',machine_id,'operation_id',operation_id,'reserved_sats',reserved_sats,'runway_until',(SELECT provisiond.wire_time(runway_until) FROM provisiond.machines WHERE id=c.machine_id)) AS body FROM provisiond.commitments c WHERE state='open')"
            }
        };
        let status_field = if collection == "machines" {
            "state"
        } else {
            "status"
        };
        let page = "COALESCE(jsonb_agg(jsonb_build_object('body',body,'time',created_at::text,'id',id) ORDER BY created_at DESC,id),'[]'::jsonb)";
        // WIR-16: read the balance totals and commitments page in one snapshot.
        let select = if collection == "commitments" {
            format!("jsonb_build_object('totals',{BALANCE_TOTALS},'rows',{page})")
        } else {
            page.to_owned()
        };
        let sql = format!(
            "SELECT {select}::text FROM (SELECT * FROM {table} v WHERE ($1::text IS NULL OR tenant_id=$1) AND body IS NOT NULL AND ($2='' OR body->>'{status_field}'=ANY(string_to_array($2,','))) AND ($3='' OR body->>'requested_by'=ANY(string_to_array($3,','))) AND ($4='' OR body->>'system_reason'=ANY(string_to_array($4,','))) AND ($5='' OR (body->>'terminal')::boolean=$5::boolean) AND ($6='' OR created_at<NULLIF($6,'')::timestamptz OR (created_at=NULLIF($6,'')::timestamptz AND id::text>$7)) ORDER BY created_at DESC,id LIMIT $8) page"
        );
        let mut result = self
            .store
            .value(
                &sql,
                &[
                    &tenant,
                    &filter,
                    &requested,
                    &reason,
                    &terminal,
                    &cursor_time,
                    &cursor_id,
                    &(limit + 1),
                ],
            )
            .await?;
        let rows = if collection == "commitments" {
            &result["rows"]
        } else {
            &result
        };
        let rows = rows.as_array().context("page")?;
        let selected: Vec<_> = rows.iter().take(limit as usize).collect();
        let next = if rows.len() > limit as usize {
            let last = selected.last().context("last row")?;
            Some(self.admission.seal(&json!({"tenant":scope,"collection":collection,"filter":filter,"requested":requested,"reason":reason,"terminal":terminal,"time":last["time"],"id":last["id"]}).to_string()))
        } else {
            None
        };
        let mut page = json!({"items":selected.iter().map(|v|v["body"].clone()).collect::<Vec<_>>(),"next_cursor":next});
        if collection == "commitments" {
            page["totals"] = result["totals"].take();
        }
        Ok(page)
    }
}
/// WIR-32: a query value; any occurrence that does not decode is refused at `/{key}`
/// rather than read as absent, so a malformed limit, cursor or filter never becomes the
/// default page, page one or an unfiltered listing. When every occurrence decodes, the
/// first is used.
fn query(target: &str, key: &str) -> Result<Option<String>, Error> {
    let Some((_, pairs)) = target.split_once('?') else {
        return Ok(None);
    };
    let mut first = None;
    for pair in pairs.split('&') {
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        if decode_query(k).as_deref() == Some(key) {
            let value = decode_query(v).ok_or_else(|| Error::field(&format!("/{key}")))?;
            first.get_or_insert(value);
        }
    }
    Ok(first)
}
// WIR-2/3/5a: decode query semantics without changing the fingerprint's raw target.
fn decode_query(s: &str) -> Option<String> {
    let mut value = Vec::with_capacity(s.len());
    let mut bytes = s.bytes();
    while let Some(b) = bytes.next() {
        value.push(match b {
            b'%' => {
                let a = char::from(bytes.next()?).to_digit(16)?;
                let b = char::from(bytes.next()?).to_digit(16)?;
                (a * 16 + b) as u8
            }
            b'+' => b' ',
            other => other,
        });
    }
    // D-138: as in a body, the store cannot hold U+0000.
    String::from_utf8(value).ok().filter(|v| !v.contains('\0'))
}
/// D-119: how long the API waits for its traced lines to be written before it accepts a
/// connection or sends a reply. An output that stalls delays each by this much and no longer.
const TRACE_FLUSH_BOUND: Duration = Duration::from_secs(1);

impl State {
    async fn flush_trace(&self) {
        let deadline = tokio::time::Instant::now() + TRACE_FLUSH_BOUND;
        // A stalled output withholds no reply, so a flush that reached its bound is not an error.
        let _ = self.store.flush_trace_until(deadline).await;
    }
}

pub async fn serve(store: Store, trace: Trace) -> Result<()> {
    let store = Arc::new(store);
    status::beside(store.clone(), run(store, trace)).await
}
pub fn raise_test_alarm(seconds: Option<String>) -> Result<()> {
    status::raise_test_alarm(seconds)
}
async fn run(store: Arc<Store>, trace: Trace) -> Result<()> {
    store.compatible_schema().await?;
    // STO-55, OVR-17: each periodic component checks out from the checkouts the store sets
    // aside for it, never from the requests' share; a store without them refuses to serve.
    let (read, write) = store.pool_sizes();
    let (reads, writes) = crate::entry::pool_sizes(0, 0, crate::entry::API_PERIODIC);
    ensure!(
        read.periodic >= reads.periodic && write.periodic >= writes.periodic,
        "the store sets aside no checkout for the API's periodic components"
    );
    let needed = read.checkouts() + write.checkouts() + crate::store::MESSAGE_CONNECTIONS;
    let capacity = store
        .value(
            "SELECT to_json(current_setting('max_connections')::int
        - current_setting('superuser_reserved_connections')::int
        - current_setting('reserved_connections')::int)::text",
            &[],
        )
        .await?;
    ensure!(
        capacity.as_u64().is_some_and(|n| n >= needed as u64),
        "API pools and check message need {needed} ordinary PostgreSQL connections"
    );
    let incident = crate::store::incident::current(&store).await?;
    trace(json!({"event":"recovery_startup_decision","component":"api","incident":incident}));
    ensure!(
        incident.is_null()
            || incident["legacy"] == false
                && incident["steps_completed"].as_i64().unwrap_or(0) >= 2,
        "open recovery incident unsupported or pre-claim phase unacknowledged"
    );
    let p = Parameters::load()?;
    // OVR-10b, STO-13: validate the whole local service configuration before
    // binding or reporting readiness. --check-schema never enters this path.
    let rail = Arc::new(funding::Rail::load()?);
    let enrolment = invitations::Mode::load(rail.real_money())?;
    let deposit_limits = deposit_mint::Limits::load()?;
    let (address, proxies) = entrance::Proxies::load(rail.real_money())?;
    if enrolment == invitations::Mode::Open {
        let restricted = store.value("SELECT to_json(EXISTS(SELECT FROM provisiond.provider_accounts
            WHERE assignable AND descriptor->'internal_pilot'->'operator_only'='true'::jsonb))::text", &[]).await?;
        ensure!(
            restricted != true,
            "open enrolment is incompatible with an assignable operator_only account"
        );
    }
    if let funding::Rail::Lightning(lnd) = &*rail {
        ensure!(
            lnd.expiry < p.n("tenant_seconds") - p.n("finality_seconds"),
            "Lightning invoice_expiry_seconds must fit inside the signup window"
        );
    }
    let connections = crate::environment::positive("PROVISIOND_API_CONNECTIONS", 128, 4096)?;
    // D-219: used admission tokens are kept for as long as they are valid. With real money the
    // table has room for all that the connections can obtain in that time, each a whole number.
    ensure!(
        !rail.real_money()
            || p.n("admission_capacity") / connections as i64 * p.n("admission_delay_ms")
                >= p.n("admission_validity_seconds") * 1000,
        "admission_capacity must be at least PROVISIOND_API_CONNECTIONS * (admission_validity_seconds * 1000 / admission_delay_ms, rounded up)"
    );
    let customer_connections = Arc::new(Semaphore::new(connections));
    let operator_connections = Arc::new(Semaphore::new(crate::environment::positive(
        "PROVISIOND_OPERATOR_CONNECTIONS",
        16,
        4096,
    )?));
    let operators = operator::Authority::load()?;
    if let Some(authority) = &operators {
        authority.exclude_customer_credentials(&store).await?;
    }
    // SEC-39 (D-131): an open override is announced at each start, and names a principal that exists.
    if let Some(stated) = p.value.get("operator_ceiling_override") {
        let principal = stated["principal"].as_str().context("override principal")?;
        ensure!(
            operators.as_ref().is_some_and(|a| a.names(principal)),
            "operator_ceiling_override names no operator principal"
        );
        trace(
            json!({"event":"operator_ceiling_override","principal":principal,
            "incident":stated["incident"],"until":stated["until"],
            "open":p.ceiling_override(principal).is_some()}),
        );
    }
    let descriptors=store.value("SELECT COALESCE(jsonb_object_agg(account,descriptor),'{}'::jsonb)::text FROM provisiond.provider_accounts",&[]).await?;
    let descriptors = descriptors.as_object().context("catalog")?;
    if crate::entry::internal_test()? {
        crate::entry::internal_test_accounts(descriptors.iter())?;
        ensure!(
            rail.real_money() && enrolment == invitations::Mode::Invitation,
            "PROVISIOND_PROFILE=internal-test needs invitations and the Lightning rail on bitcoin"
        );
    }
    // OVR-10c, CNF-173: the engine alone receives a provider credential. One that a deployment also
    // gives this process, in its environment or its credentials directory, stops the start.
    let delivered = crate::environment::credentials_directory();
    for (account, name) in descriptors
        .iter()
        .filter_map(|(account, d)| Some((account, d["credential_name"].as_str()?)))
    {
        // The entry itself counts, whether or not this process can read what it links to.
        let absent = match delivered.as_ref().map(|d| d.join(name).symlink_metadata()) {
            None => true,
            Some(Err(error)) if error.kind() == std::io::ErrorKind::NotFound => true,
            Some(Err(_)) => anyhow::bail!(
                "cannot tell whether the credential {name} of provider account {account} was delivered to the API"
            ),
            Some(Ok(_)) => false,
        };
        ensure!(
            std::env::var_os(name).is_none() && absent,
            "the credential {name} of provider account {account} was delivered to the API"
        );
    }
    let catalog = descriptors
        .iter()
        .map(|(k, v)| Ok((k.clone(), crate::terms::engine_descriptor(k, v)?)))
        .collect::<Result<_>>()?;
    let admission = Admission::new(
        p.n("admission_delay_ms") as u64,
        p.n("admission_validity_seconds"),
        p.n("admission_capacity") as usize,
    )?;
    let state = Arc::new(State {
        store: store.clone(),
        p: p.clone(),
        admission,
        catalog,
        queue: Box::new(Queue),
        sources: Mutex::new(BTreeMap::new()),
        rates: Mutex::new(BTreeMap::new()),
        source_rates: Mutex::default(),
        operator_sources: Mutex::default(),
        proxies,
        places: entrance::Places::default(),
        share: (connections / 8).max(4),
        senders: entrance::Places::default(),
        large_bodies: Arc::new(Semaphore::new(LARGE_BODIES)),
        enrolment,
        deposit_limits,
        trace: trace.clone(),
        operators,
        rail: rail.clone(),
    });
    rail.verify(&store.component(), &p).await?;
    funding::recover(store.clone(), &p, &rail).await?;
    let funding_store = Arc::new(store.periodic()?);
    funding::refresh_holdings(&funding_store.component(), &rail, &p).await?;
    let operator_listener = if let Some(authority) = &state.operators {
        Some(TcpListener::bind(authority.address).await?)
    } else {
        None
    };
    let listener = TcpListener::bind(address).await?;
    let maintenance_store = Arc::new(store.periodic()?);
    let maintenance_parameters = p.clone();
    let mut maintenance =
        tokio::spawn(async move { housekeeping(maintenance_store, maintenance_parameters).await });
    let (batches, retry_queue) = tokio::sync::mpsc::channel(1);
    let mut settlement_retry = tokio::spawn(funding::retry_sightings(
        Arc::new(store.periodic()?),
        p.clone(),
        retry_queue,
    ));
    let mut funding = tokio::spawn(funding::watch(funding_store, p, rail, batches.clone()));
    let mut funding_observed = false;
    let mut maintenance_observed = false;
    let mut settlement_retry_observed = false;
    let mut requests = JoinSet::new();
    trace(
        json!({"event":"api_listening","address":address.to_string(),"parameters":state.p.value}),
    );
    state.flush_trace().await;
    let result: Result<()> = async {
        loop {
            tokio::select! {
                result = &mut funding => {
                    funding_observed = true;
                    return task_stopped("funding watcher", result);
                }
                result = &mut maintenance => {
                    maintenance_observed = true;
                    return task_stopped("housekeeping", result);
                }
                result = &mut settlement_retry => {
                    settlement_retry_observed = true;
                    return task_stopped("settlement sighting retry", result);
                }
                Some(result) = requests.join_next(), if !requests.is_empty() => {
                    if result.is_err() {
                        // D-138: a panic is that request's alone, unless it left shared state
                        // half changed.
                        trace(json!({"event":"api_request_task_failed"}));
                        ensure!(!state.poisoned(), "API request task panicked in shared state");
                    }
                }
                (socket, peer) = accepted(&listener, &trace), if customer_connections.available_permits() != 0 => {
                    let permit = customer_connections.clone().try_acquire_owned().expect("admitted connection");
                    let state = state.clone();
                    requests.spawn(connection_with_slot(socket, peer, state, false, permit));
                }
                (socket, peer) = async {match &operator_listener {Some(listener)=>accepted(listener, &trace).await,None=>std::future::pending().await}}, if operator_connections.available_permits() != 0 => {
                    let permit = operator_connections.clone().try_acquire_owned().expect("admitted connection");
                    let state = state.clone();
                    requests.spawn(connection_with_slot(socket, peer, state, true, permit));
                }
            }
        }
    }
    .await;
    drop(listener);
    drop(operator_listener);
    trace(json!({"event":"api_stopping","pending_requests":requests.len()}));
    // STO-7/55, OPS-49: cancellation drops only caller work. The existing
    // Process still owns every sent COMMIT, including one whose waiter ends here.
    // Reap periodic owners and every handler before releasing State/Store.
    let periodic_tasks = [
        (
            "settlement sighting retry",
            &mut settlement_retry,
            settlement_retry_observed,
        ),
        ("funding watcher", &mut funding, funding_observed),
        ("housekeeping", &mut maintenance, maintenance_observed),
    ];
    for (_, task, observed) in &periodic_tasks {
        if !*observed {
            task.abort();
        }
    }
    for (name, task, observed) in periodic_tasks {
        if !observed {
            let result = task.await;
            if !matches!(&result, Err(error) if error.is_cancelled())
                && let Err(error) = task_stopped(name, result)
            {
                trace(
                    json!({"event":"api_background_task_failed","component":name,"error":format!("{error:#}")}),
                );
            }
        }
    }
    // Retain the channel while both tasks run. Otherwise the retry task could
    // report a closed queue before the funding watcher's error is observed.
    drop(batches);
    let drained = tokio::time::timeout(Duration::from_secs(1), async {
        while let Some(result) = requests.join_next().await {
            if result.is_err() {
                trace(json!({"event":"api_request_task_failed"}));
            }
        }
    })
    .await
    .is_ok();
    requests.abort_all();
    while requests.join_next().await.is_some() {}
    trace(json!({"event":"api_tasks_finished","requests_drained":drained}));
    result
}
/// D-138: the next connection. A refused accept says nothing about the one after it: the caller
/// left, or the process has no free descriptor until a request ends.
async fn accepted(listener: &TcpListener, trace: &Trace) -> (TcpStream, SocketAddr) {
    loop {
        match listener.accept().await {
            Ok(connection) => return connection,
            Err(error) => {
                trace(json!({"event":"api_accept_failed","error":error.to_string()}));
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        }
    }
}
fn task_stopped(
    name: &str,
    result: std::result::Result<Result<()>, tokio::task::JoinError>,
) -> Result<()> {
    match result {
        Ok(Err(error)) => Err(error).with_context(|| format!("API {name} failed")),
        Ok(Ok(())) => anyhow::bail!("API {name} stopped unexpectedly"),
        Err(_) => anyhow::bail!("API {name} panicked or was cancelled"),
    }
}
/// API-54: the store refuses a write transaction while a `GET` is answered.
async fn answered<T>(r: &Request, work: impl Future<Output = T>) -> T {
    if r.method == "GET" {
        crate::store::reading(work).await
    } else {
        work.await
    }
}
async fn connection_with_slot(
    socket: TcpStream,
    peer: SocketAddr,
    state: Arc<State>,
    operator: bool,
    _permit: tokio::sync::OwnedSemaphorePermit,
) {
    let _ = connection(socket, peer, state, operator).await;
}
async fn connection(
    mut socket: TcpStream,
    peer: SocketAddr,
    state: Arc<State>,
    operator: bool,
) -> Result<()> {
    const READ: Duration = Duration::from_secs(5);
    let deadline = tokio::time::Instant::now() + READ;
    let mut reader = tokio::io::BufReader::new(&mut socket);
    let (mut r, len) = tokio::time::timeout_at(deadline, http::read_head(&mut reader)).await??;
    let path = r.target.split('?').next().unwrap_or(&r.target);
    let act = routes::act(&r.method, path, Listener::Customer).map(|(act, _, _)| act);
    let hidden = routes::hidden(&r.method, path);
    // WIR-4a: the source budget exempts only the customer preflight answered here.
    let preflight = !operator
        && !hidden
        && r.method == "OPTIONS"
        && len <= entrance::SMALL_BODY
        && (path == "/v1" || path.starts_with("/v1/"));
    let source = if operator {
        Ok(entrance::group(peer.ip()))
    } else {
        state.proxies.source(peer.ip(), &r)
    };
    // D-219: taken before anything is waited for, and held until the reply is written.
    let (_place, crowded) = match &source {
        Ok(ip) if !operator => match state.places.take(*ip, state.share) {
            Ok(place) => (Some(place), None),
            Err(error) => (None, Some(error)),
        },
        _ => (None, None),
    };
    let placed = crowded.is_none();
    let mut _large = None;
    let prepared = async {
        let ip = *source.as_ref().map_err(|_| Error::field("/source"))?;
        if let Some(error) = crowded {
            return Err(error);
        }
        if !preflight && (operator || r.method == "OPTIONS" || (!hidden && act != Some(Act::Token)))
        {
            state.source_rate(ip, r.method != "GET", operator)?;
        }
        if len <= entrance::SMALL_BODY {
            return Ok(entrance::SMALL_BODY);
        }
        if operator || act != Some(Act::Create) || len > http::LARGE_BODY {
            return Err(Error::field("/body").into());
        }
        let tenant = answered(&r, state.authenticate(&r)).await?;
        if tenant["status"] == "pending" {
            return Err(Error::new(
                "not_activated",
                "funding required",
                false,
                json!({"activation_minimum_sats":state.p.n("activation_sats")}),
            )
            .into());
        }
        // D-219: a large body and its value tree are the most memory that a request takes.
        let id = tenant["id"].as_str().context("tenant")?.to_owned();
        let sender = state.senders.take(id, 1)?;
        let room = state.large_bodies.clone().try_acquire_owned();
        _large = Some((sender, room.map_err(|_| overload())?));
        // Authorize again at the normal handler entry after receiving the body. The credential
        // and tenant state can change while the sender is still transmitting.
        Ok(http::LARGE_BODY)
    }
    .await;
    let read_limit = match &prepared {
        Ok(limit) => Some(*limit),
        // SEC-3 (D-88): screen a source-limited signup's correlation ID without
        // parsing its body. The same size and read deadline still apply.
        Err(_)
            if !operator
                && placed
                && act == Some(Act::Enrol)
                && source.is_ok()
                && len <= entrance::SMALL_BODY =>
        {
            Some(entrance::SMALL_BODY)
        }
        Err(_) => None,
    };
    if let Some(limit) = read_limit {
        tokio::time::timeout_at(deadline, http::read_body(&mut reader, &mut r, len, limit))
            .await??;
    }
    let prepared = prepared.map(|_| ());
    let _ = reader.into_inner();
    #[cfg(feature = "store-test-hooks")]
    if std::env::var("PROVISIOND_TEST_CONTROL").is_ok_and(|root| {
        std::fs::remove_file(std::path::Path::new(&root).join("panic-request")).is_ok()
    }) {
        panic!("the test asked for it");
    }
    // D-88: test-hook builds count the strict parses this request causes, the decision's included.
    #[cfg(feature = "store-test-hooks")]
    let parses = wire::PARSES.load(std::sync::atomic::Ordering::SeqCst);
    // WIR-4/API-28, SEC-3 (D-87, D-88): a request with an unread body or a possible
    // secret in its correlation ID gets a generated ID. The decision never parses the
    // body. The signup handler parses it once, after its allowance.
    let correlation = read_limit
        .and_then(|_| correlation::adopted(&r, operator))
        .map(str::to_owned)
        .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
    let mut headers = vec![
        ("X-Correlation-Id".into(), correlation.clone()),
        (
            "Access-Control-Expose-Headers".into(),
            "Retry-After, X-Correlation-Id".into(),
        ),
        ("Access-Control-Allow-Origin".into(), "*".into()),
        ("Vary".into(), "Origin".into()),
        ("Cache-Control".into(), "no-store".into()),
    ];
    // SEC-32/33/34 (D-83): the customer request's audit context. Only `handle` fills it; it is
    // read and printed below, here only, so every customer route reaches the same record.
    let audit = Audit::new(&r.method, r.target.split('?').next().unwrap_or(&r.target));
    if operator || hidden {
        headers.retain(|(k, _)| k == "X-Correlation-Id" || k == "Cache-Control");
    }
    let (status, body) = if prepared.is_ok() && preflight {
        headers.extend([
            (
                "Access-Control-Allow-Methods".into(),
                "GET, POST, OPTIONS".into(),
            ),
            (
                "Access-Control-Allow-Headers".into(),
                "Authorization, Content-Type, Idempotency-Key, X-Correlation-Id".into(),
            ),
            ("Access-Control-Max-Age".into(), "3600".into()),
        ]);
        (200, json!({}))
    } else {
        // WIR-49: dropping the held caller cancels issuance and frees its source slot.
        let result = if operator {
            answered(&r, state.operator_handle(&r, &correlation, prepared)).await
        } else if let Err(error) = prepared {
            Err(error)
        } else if r.target.split('?').next() == Some("/v1/enrol/token") && r.method == "POST" {
            let mut peek = [0];
            tokio::select! {result=state.handle(&r,source?,&correlation,&audit)=>result,_=socket.peek(&mut peek)=>{(state.trace)(json!({"event":"token_request_abandoned","correlation_id":correlation}));return Ok(());}}
        } else {
            // STO-7/CNF-296: cancel a real HTTP handler in a fixture while its
            // sent COMMIT remains owned by Process. Ordinary builds ignore it.
            tokio::select! {
                result = answered(&r, state.handle(&r, source?, &correlation, &audit)) => result,
                _ = async {
                    #[cfg(feature = "store-test-hooks")]
                    if std::env::var("PROVISIOND_TEST_CONTROL").is_ok_and(|root|std::path::Path::new(&root).join("cancel-disconnected").exists()) {
                        let mut peek = [0];
                        let _ = socket.peek(&mut peek).await;
                        return;
                    }
                    std::future::pending::<()>().await;
                } => {
                    // A cancelled handler gives no reply; its record says how far the write went.
                    if let Some(event) = audit.event(&correlation, None, &Value::Null) {
                        (state.trace)(event);
                    }
                    (state.trace)(json!({"event":"http_handler_cancelled","correlation_id":correlation}));
                    return Ok(());
                }
            }
        };
        let paced = result.and_then(|(status, mut body)| {
            pacing::pace(&mut body, &state.catalog)?;
            Ok((status, body))
        });
        paced.unwrap_or_else(|e| {
            let e = as_error(e);
            (
                e.status(),
                json!({"error":e.0,"correlation_id":correlation}),
            )
        })
    };
    // API-49: an operation's own pace, also when the operation records a provider's rate limit.
    let pacing = body["poll_after_ms"]
        .as_u64()
        .or_else(|| body["error"]["details"]["retry_after_ms"].as_u64());
    if let Some(ms) = pacing {
        headers.push(("Retry-After".into(), ms.div_ceil(1000).to_string()));
    }
    // CNF-173: with the control file present, a test-hook build reads its whole environment here,
    // while it serves, and says which names it found and whether any value holds the file's word.
    #[cfg(feature = "store-test-hooks")]
    if let Some(word) = std::env::var("PROVISIOND_TEST_CONTROL")
        .ok()
        .and_then(|root| std::fs::read(format!("{root}/enumerate-environment")).ok())
    {
        use std::os::unix::ffi::OsStrExt;
        let held = |v: &std::ffi::OsStr| v.as_bytes().windows(word.len()).any(|w| w == word);
        (state.trace)(json!({"event":"test_environment",
            "names":std::env::vars_os().map(|(k,_)|k.to_string_lossy().into_owned()).collect::<Vec<_>>(),
            "word":std::env::vars_os().any(|(_,v)|held(&v))}));
    }
    // D-88: with the control file present, a test-hook build prints how many strict parses the
    // request caused (exact while requests do not overlap, as in the focused case that reads it).
    #[cfg(feature = "store-test-hooks")]
    if std::env::var("PROVISIOND_TEST_CONTROL").is_ok_and(|root| {
        std::path::Path::new(&root)
            .join("count-strict-parses")
            .exists()
    }) {
        let count = wire::PARSES.load(std::sync::atomic::Ordering::SeqCst) - parses;
        (state.trace)(
            json!({"event":"test_strict_parses","correlation_id":correlation,"count":count}),
        );
    }
    let answer = (status, body);
    reply(
        &mut socket,
        &state,
        &r,
        &correlation,
        &audit,
        answer,
        &headers,
    )
    .await
}

/// The end of `connection`, and the only place that sends a reply: it traces the request's
/// audit record and access line, waits for them to be written, then answers.
async fn reply(
    socket: &mut TcpStream,
    state: &State,
    r: &Request,
    correlation: &str,
    audit: &Audit,
    (status, body): (u16, Value),
    headers: &[(String, String)],
) -> Result<()> {
    // SEC-32 (D-83): at most one audit record per request, beside its generic access line.
    if let Some(event) = audit.event(correlation, Some(status), &body) {
        (state.trace)(event);
    }
    (state.trace)(
        json!({"event":"http_response","method":r.method,"path":r.target.split('?').next()
            .filter(|path| !path.to_ascii_lowercase().contains(wire::CREDENTIAL_STEM)),
            "status":status,"correlation_id":correlation}),
    );
    // SEC-32 (D-119): a client that has its reply finds the request's lines written.
    state.flush_trace().await;
    // API-11: lose delivery only after the actual transaction acknowledged.
    #[cfg(feature = "store-test-hooks")]
    if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
        let hold = std::path::Path::new(&root).join("hold-http-response");
        if hold.exists() {
            (state.trace)(
                json!({"event":"http_response_held","correlation_id":correlation,"status":status}),
            );
            let mut peek = [0];
            tokio::select! {
                _ = async {while hold.exists() {tokio::time::sleep(Duration::from_millis(2)).await;}} => {},
                _ = socket.peek(&mut peek) => {
                    (state.trace)(json!({"event":"http_reply_lost","correlation_id":correlation}));
                    return Ok(());
                }
            }
        }
    }
    tokio::time::timeout(
        Duration::from_secs(5),
        http::respond(socket, status, &body, headers),
    )
    .await?
}

/// STO-55 (D-93): a statement of housekeeping's transaction refused on a lock wait or deadlock.
fn lock_wait(error: &anyhow::Error) -> bool {
    matches!(crate::store::sqlstate(error), Some("55P03" | "40P01"))
}

/// STO-7/55 (D-70, D-93, D-138): a housekeeping pass that failed is tried again on the next tick.
fn skipped(component: &crate::store::Component, stage: &str, error: &anyhow::Error) {
    let contexts: Vec<_> = error.chain().take(2).map(ToString::to_string).collect();
    component.trace(
        json!({"event":"housekeeping_tick_skipped","stage":stage,"error_contexts":contexts}),
    );
}

// API-34/42, STO-14/25: only expired pending credentials and settled request records.
async fn housekeeping(store: Arc<Store>, p: Parameters) -> Result<()> {
    let component = store.component();
    loop {
        tokio::time::sleep(Duration::from_secs(1)).await;
        // STO-7/55: failed reads/checkouts skip this tick before business work.
        match crate::store::incident::frozen(&store).await {
            Ok(false) => {}
            Ok(true) => continue,
            Err(error) => {
                skipped(&component, "freeze_read", &error);
                continue;
            }
        }
        let probe = format!(
            "SELECT to_json(EXISTS(SELECT 1 FROM provisiond.enrolments e JOIN provisiond.tenants t ON t.id=e.tenant_id WHERE t.status='pending' AND e.expires_at<statement_timestamp()
                AND NOT EXISTS(SELECT FROM provisiond.deposits d WHERE d.tenant_id=t.id
                  AND (d.expires_at+$2::bigint*interval '1 second'>statement_timestamp()
                      OR (d.lightning_only AND NOT d.lightning_final))))
                OR EXISTS(SELECT 1 FROM {SETTLED_RETENTION} due) OR EXISTS(SELECT FROM provisiond.deposit_mints WHERE bridge_until<=statement_timestamp()))::text"
        );
        let work = match store
            .value(
                &probe,
                &[&p.n("retention_seconds"), &p.n("finality_seconds")],
            )
            .await
        {
            Ok(work) => work,
            Err(error) => {
                skipped(&component, "work_probe", &error);
                continue;
            }
        };
        if work != true {
            continue;
        }
        let mut tx = match component.begin().await {
            Ok(tx) => tx,
            Err(error) => {
                skipped(&component, "transaction_entry", &error);
                continue;
            }
        };
        // STO-55 (D-93): housekeeping's reserved checkout lets its transaction run beside a
        // request's, where the one shared write checkout used to keep them apart and skip the
        // tick. A lock wait (55P03) or deadlock (40P01) before COMMIT skips the tick likewise;
        // the failed transaction's session is discarded and no COMMIT was sent.
        let pass: Result<bool> = async {
            // STO-54: serialize the live freeze check with new establishment/marks.
            crate::store::incident::lock(&mut tx).await?;
            if !tx.rows("SELECT id FROM provisiond.recovery_incidents WHERE closed_at IS NULL AND (grace_ends_at IS NULL OR grace_ends_at>transaction_timestamp())", &[]).await?.is_empty() {
                return Ok(false);
            }
            tx.rows("SELECT pg_advisory_xact_lock(1347572816,0)", &[])
                .await?;
        let expired=tx.rows("SELECT e.tenant_id FROM provisiond.enrolments e JOIN provisiond.tenants t ON t.id=e.tenant_id WHERE t.status='pending' AND e.expires_at<transaction_timestamp() AND NOT EXISTS(SELECT 1 FROM provisiond.deposits d WHERE d.tenant_id=t.id AND (d.expires_at+$1::bigint*interval '1 second'>transaction_timestamp()
            OR (d.lightning_only AND NOT d.lightning_final))) ORDER BY e.tenant_id",&[&p.n("finality_seconds")]).await?;
        for row in expired {
            let tenant: String = row.get(0);
            tx.serialize_tenants(&[&tenant]).await?;
            tx.rows(
                "DELETE FROM provisiond.tenants WHERE id=$1 AND status='pending'
                 AND NOT EXISTS(SELECT FROM provisiond.deposits d WHERE d.tenant_id=$1
                    AND (d.expires_at+$2::bigint*interval '1 second'>statement_timestamp()
                    OR (d.lightning_only AND NOT d.lightning_final))) RETURNING id",
                &[&tenant,&p.n("finality_seconds")],
            )
            .await?;
            tx.rows("DELETE FROM provisiond.enrolments e WHERE tenant_id=$1 AND NOT EXISTS(SELECT 1 FROM provisiond.tenants t WHERE t.id=e.tenant_id) RETURNING handle",&[&tenant]).await?;
        }
        // WIR-27/51, API-7/11: the deleted set, actual horizons and strict
        // validation/audit metadata share one statement snapshot.
        let purge = format!(
            "WITH due AS MATERIALIZED (SELECT id,retained_until FROM {SETTLED_RETENTION} eligible), removed AS (DELETE FROM provisiond.operations o USING due WHERE o.id=due.id RETURNING o.id,o.tenant_id,o.created_at,o.kind,o.machine_id) INSERT INTO provisiond.retired_operations(id,tenant_id,created_at,retained_until,kind,machine_id) SELECT o.id,o.tenant_id,o.created_at,due.retained_until,o.kind,o.machine_id FROM removed o JOIN due ON due.id=o.id RETURNING id"
        );
        tx.rows(&purge, &[&p.n("retention_seconds")]).await?;
        tx.rows("DELETE FROM provisiond.deposit_mints WHERE bridge_until<=statement_timestamp() RETURNING attempt", &[]).await?;
            Ok(true)
        }
        .await;
        match pass {
            Ok(true) => {}
            Ok(false) => {
                if let Err(error) = tx.rollback().await {
                    skipped(&component, "rollback", &error);
                }
                continue;
            }
            Err(error) => {
                let stage = if lock_wait(&error) {
                    "transaction_lock"
                } else {
                    "transaction"
                };
                skipped(&component, stage, &error);
                drop(tx);
                continue;
            }
        }
        // D-138: the pass only removes what is due, so the next one finds what a lost COMMIT left.
        let committed = async {
            ensure!(
                component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
                "housekeeping unacknowledged"
            );
            Ok(())
        };
        if let Err(error) = committed.await {
            skipped(&component, "commit", &error);
        }
    }
}

#[cfg(test)]
mod query_tests {
    use super::query;

    /// WIR-32: a malformed occurrence is refused even after a valid one.
    #[test]
    fn wir32_every_occurrence_of_a_recognized_key_must_decode() {
        assert_eq!(
            query("/v1/machines?state=", "state").unwrap().as_deref(),
            Some("")
        );
        assert_eq!(
            query("/v1/machines?state=a&state=b", "state")
                .unwrap()
                .as_deref(),
            Some("a")
        );
        assert_eq!(query("/v1/machines?other=%", "state").unwrap(), None);
        for target in [
            "/v1/machines?state=%",
            "/v1/machines?state=&state=%",
            "/v1/machines?state=%00",
        ] {
            assert!(query(target, "state").is_err(), "{target}");
        }
    }
}
#[cfg(test)]
mod reply_tests {
    use super::*;
    use crate::store::Process;
    use std::{sync::mpsc, thread};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    /// What one request's client saw: its reply, how long the exchange took, and the events the
    /// sink had taken when the reply ended.
    struct Seen {
        reply: String,
        took: Duration,
        written: Vec<Value>,
    }

    fn state(process: &Arc<Process>) -> Result<Arc<State>> {
        paced_state(
            process,
            json!({"source_concurrency":2,"rate_interval_ms":60_000,"read_limit":1}),
        )
    }

    fn paced_state(process: &Arc<Process>, value: Value) -> Result<Arc<State>> {
        let settings = crate::store::Settings::test_unreachable(Duration::from_millis(250));
        Ok(Arc::new(State {
            store: Arc::new(Store::new(
                settings,
                process.clone(),
                1,
                1,
                process.trace(),
            )?),
            p: Parameters { value },
            admission: Admission::new(1, 60, 16)?,
            catalog: BTreeMap::new(),
            queue: Box::new(Queue),
            sources: Mutex::default(),
            rates: Mutex::default(),
            source_rates: Mutex::default(),
            operator_sources: Mutex::default(),
            proxies: entrance::Proxies::default(),
            places: entrance::Places::default(),
            share: 2,
            senders: entrance::Places::default(),
            large_bodies: Arc::new(Semaphore::new(LARGE_BODIES)),
            enrolment: invitations::Mode::Open,
            deposit_limits: deposit_mint::Limits::load()?,
            trace: process.trace(),
            operators: None,
            rail: Arc::new(funding::Rail::Simulator(([127, 0, 0, 1], 9).into())),
        }))
    }

    #[tokio::test]
    async fn a_full_source_table_does_not_close_customer_admission() {
        let mut process = Process::new(Arc::new(|_| {}));
        let (first, second, entries, paused, tenant) = {
            let state = state(&process).unwrap();
            let mut sources = state.source_rates.lock().unwrap();
            let now = Instant::now();
            sources.extend((0..4096u128).map(|n| {
                let ip = std::net::Ipv6Addr::from(n << 64).into();
                ((ip, false), (now, i64::from(n != 0)))
            }));
            drop(sources);
            let caller = std::net::Ipv6Addr::from(4096u128 << 64).into();
            let first = state.source_rate(caller, false, false);
            let second = state.source_rate(caller, false, false);
            let entries = state.source_rates.lock().unwrap().len();
            let paused = std::net::Ipv6Addr::from(0).into();
            let paused = state.source_rate(paused, false, false);
            (first, second, entries, paused, state.rate("tenant", false))
        };
        Arc::get_mut(&mut process)
            .unwrap()
            .shutdown(Duration::from_secs(5))
            .await
            .unwrap();
        assert!(first.is_ok(), "full source table refused a new caller");
        assert!(second.is_err());
        assert_eq!(entries, 4096);
        assert!(paused.is_err(), "a burst ended the pause of a source");
        assert!(tenant.is_ok());
    }

    /// D-211: a customer who used up its own allowance leaves some for the others behind the address,
    /// and the address still has a limit.
    #[tokio::test]
    async fn one_customer_does_not_use_up_the_address_of_another() {
        let mut process = Process::new(Arc::new(|_| {}));
        let admitted = {
            let state = paced_state(
                &process,
                json!({"rate_interval_ms":60_000,"read_limit":2,"source_read_limit":5}),
            )
            .unwrap();
            let caller = std::net::Ipv4Addr::new(192, 0, 2, 1).into();
            ["one", "one", "one", "two", "two", "three"].map(|tenant| {
                (
                    state.source_rate(caller, false, false).is_ok(),
                    state.rate(tenant, false).is_ok(),
                )
            })
        };
        Arc::get_mut(&mut process)
            .unwrap()
            .shutdown(Duration::from_secs(5))
            .await
            .unwrap();
        let (ok, no) = (true, false);
        assert_eq!(
            admitted,
            [(ok, ok), (ok, ok), (ok, no), (ok, ok), (ok, ok), (no, ok)]
        );
    }

    /// Serves one `POST /v1/enrol/token`, which needs no database, with `serve`. The process's
    /// sink calls `stall` before it takes each event. `release` then lets a stalled sink go, and
    /// the process stops before the caller asserts, so a failed assertion cannot abort the tests.
    async fn exchange(
        stall: impl Fn() + Send + Sync + 'static,
        release: impl FnOnce(),
        serve: impl AsyncFnOnce(TcpStream, SocketAddr, Arc<State>) -> Result<()>,
    ) -> Seen {
        let log = Arc::new(Mutex::new(Vec::new()));
        let taken = log.clone();
        let mut process = Process::new(Arc::new(move |event| {
            stall();
            taken.lock().unwrap().push(event);
        }));
        let seen = async {
            let state = state(&process)?;
            let listener = TcpListener::bind("127.0.0.1:0").await?;
            let started = Instant::now();
            let mut client = TcpStream::connect(listener.local_addr()?).await?;
            let (socket, peer) = listener.accept().await?;
            let read = async {
                client
                    .write_all(b"POST /v1/enrol/token HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}")
                    .await?;
                let mut reply = String::new();
                client.read_to_string(&mut reply).await?;
                Ok(Seen {
                    reply,
                    took: started.elapsed(),
                    written: log.lock().unwrap().clone(),
                })
            };
            let both = async { tokio::try_join!(serve(socket, peer, state), read) };
            Ok::<_, anyhow::Error>(tokio::time::timeout(Duration::from_secs(5), both).await??.1)
        }
        .await;
        release();
        let stopped = Arc::get_mut(&mut process)
            .expect("sole process owner")
            .shutdown(Duration::from_secs(5))
            .await;
        stopped.unwrap();
        seen.unwrap()
    }

    /// D-219: requests without their body take the places of their own address only, also on a path
    /// that no allowance counts.
    #[tokio::test]
    async fn an_address_holds_only_its_share_of_the_connections() {
        let mut process = Process::new(Arc::new(|_| {}));
        let replies = async {
            let state = state(&process)?;
            let listener = TcpListener::bind("127.0.0.1:0").await?;
            let mut held = tokio::task::JoinSet::new();
            let mut replies = Vec::new();
            for (address, target) in [
                (1, "/v1/tenants/t/actions/suspend"),
                (1, "/v1/enrol/token"),
                (1, "/v1/tenants/t/actions/suspend"),
                (1, "/v1/enrol/token"),
                (1, "/v1/enrol"),
                (2, "/v1/tenants/t/actions/suspend"),
            ] {
                let mut client = TcpStream::connect(listener.local_addr()?).await?;
                let (socket, _) = listener.accept().await?;
                let peer = (std::net::Ipv4Addr::new(192, 0, 2, address), 1).into();
                let served = state.clone();
                held.spawn(async move { connection(socket, peer, served, false).await });
                client
                    .write_all(
                        format!("POST {target} HTTP/1.1\r\nContent-Length: 1\r\n\r\n").as_bytes(),
                    )
                    .await?;
                let mut reply = [0; 12];
                let answered =
                    tokio::time::timeout(Duration::from_secs(1), client.read_exact(&mut reply))
                        .await;
                replies.push(
                    answered
                        .is_ok()
                        .then(|| String::from_utf8_lossy(&reply).into_owned()),
                );
                // The caller stays: a closed connection would end the wait for its body.
                held.spawn(async move {
                    let _client = client;
                    std::future::pending().await
                });
            }
            held.shutdown().await;
            ensure!(
                state.places.take([192, 0, 2, 1].into(), 1).is_ok(),
                "a place was not freed"
            );
            Ok::<_, anyhow::Error>(replies)
        }
        .await;
        Arc::get_mut(&mut process)
            .unwrap()
            .shutdown(Duration::from_secs(5))
            .await
            .unwrap();
        let refused = Some("HTTP/1.1 429".to_owned());
        assert_eq!(
            replies.unwrap(),
            [None, None, refused.clone(), refused.clone(), refused, None]
        );
    }

    fn names(events: &[Value]) -> Vec<&str> {
        events.iter().filter_map(|e| e["event"].as_str()).collect()
    }

    fn slow() {
        thread::sleep(Duration::from_millis(50));
    }

    /// D-119: a client that has its reply finds every line of its request already written.
    #[tokio::test]
    async fn a_reply_follows_every_line_its_request_traced() {
        let seen = exchange(
            slow,
            || (),
            async |socket, peer, state| connection(socket, peer, state, false).await,
        )
        .await;
        assert!(seen.reply.starts_with("HTTP/1.1 200 "), "{}", seen.reply);
        assert_eq!(
            names(&seen.written),
            ["token_request_held", "token_issued", "http_response"],
            "the reply arrived before its request's lines were written"
        );
    }

    /// SEC-32, D-119: the audit record of an identified caller's request is written, beside the
    /// access line and everything traced earlier, before the reply ends.
    #[tokio::test]
    async fn a_reply_follows_its_audit_record() {
        let seen = exchange(
            slow,
            || (),
            async |mut socket, _, state| {
                let r = http::read(&mut socket).await?;
                (state.trace)(json!({"event":"earlier"}));
                let audit = Audit::new("POST", "/v1/machines");
                audit.identify("t", "spending", Some(1));
                let answer = (503, json!({"error":overload().0}));
                reply(&mut socket, &state, &r, "c", &audit, answer, &[]).await
            },
        )
        .await;
        assert!(seen.reply.starts_with("HTTP/1.1 503 "), "{}", seen.reply);
        assert_eq!(
            names(&seen.written),
            ["earlier", "customer_audit", "http_response"],
            "the reply arrived before its request's lines were written"
        );
    }

    /// D-119: an output that takes nothing delays a reply by the flush's bound, and no longer.
    #[tokio::test]
    async fn a_stalled_output_delays_a_reply_only_by_the_flush_bound() {
        // Dropping the sender opens the gate: every wait on it then returns at once.
        let (gate, opened) = mpsc::channel::<()>();
        let opened = Mutex::new(opened);
        let stall = move || {
            let _ = opened.lock().unwrap().recv();
        };
        let seen = exchange(
            stall,
            || drop(gate),
            async |socket, peer, state| connection(socket, peer, state, false).await,
        )
        .await;
        assert!(seen.reply.starts_with("HTTP/1.1 200 "), "{}", seen.reply);
        assert!(seen.written.is_empty(), "the output did not stall");
        assert!(
            seen.took >= Duration::from_secs(1) && seen.took < Duration::from_secs(3),
            "{:?}",
            seen.took
        );
    }
}
