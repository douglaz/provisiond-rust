//! OPS-27/28/29/30/32/33: read-only provider evidence, retained across store retries.
mod installation;
use super::credentials::ReadTiming;
use super::resolution::Resolution;
use super::startup::{PassEnd, Unowned};
use super::*;
use crate::engine::provider::was_not_sent;
use crate::store::parse_pg_time;
use serde_json::Map;
use std::collections::BTreeSet;

/// STO-53, PRV-36: account $1's effective window, under the samples stored now.
const WINDOW: &str = "greatest(COALESCE((SELECT (descriptor->>'visibility_seconds')::numeric FROM provisiond.provider_accounts WHERE account=$1),1),COALESCE((SELECT max(extract(epoch FROM observed_at-dispatched_at)) FROM provisiond.provider_observations WHERE provider_account=$1),0))*interval '1 second'";

/// STO-54: whether a pass that began at `started` is, for every open recovery, separated from the
/// first complete pass of account $1 by `window`.
fn recovery_clear(window: &str, started: &str) -> String {
    format!(
        "NOT EXISTS(SELECT 1 FROM provisiond.recovery_incidents r WHERE r.closed_at IS NULL AND NOT EXISTS(SELECT 1 FROM provisiond.recovery_account_passes p WHERE p.incident_id=r.id AND p.provider_account=$1 AND p.first_completed_at+{window}<={started}::text::timestamptz))"
    )
}
/// PRV-36: whether machine `m`'s create had ended its wait `window` before the listing at `listed`.
fn machine_past(window: &str, listed: &str) -> String {
    format!(
        "COALESCE({listed}::text::timestamptz-(SELECT COALESCE(o.mutation_wait_ended_at,o.updated_at) FROM provisiond.operations o WHERE o.machine_id=m.id AND o.kind='create' ORDER BY o.created_at LIMIT 1)>={window},true)"
    )
}
impl Transaction {
    /// PRV-36: whether a read begun at `started` came after the create's wait and its account's window.
    pub(super) async fn create_past_window(&mut self, id: &str, started: &str) -> Result<bool> {
        let account = self
            .rows(
                "SELECT provider_account FROM provisiond.operations WHERE id=$1::text::uuid",
                &[&id],
            )
            .await?[0]
            .get::<_, String>(0);
        let sql = format!(
            "SELECT $3::text::timestamptz-COALESCE(mutation_wait_ended_at,updated_at)>={WINDOW} FROM provisiond.operations WHERE id=$2::text::uuid"
        );
        Ok(self.rows(&sql, &[&account, &id, &started]).await?[0].get(0))
    }
}
async fn past_recovery_window(tx: &mut Transaction, account: &str, started: &str) -> Result<bool> {
    let sql = format!("SELECT {}", recovery_clear(WINDOW, "$2"));
    Ok(tx.rows(&sql, &[&account, &started]).await?[0].get(0))
}
/// STO-53/54: both of an absence's windows, from one statement and one value of the window.
async fn absence_past_window(
    tx: &mut Transaction,
    account: &str,
    started: &str,
    listed: &chrono::DateTime<chrono::Utc>,
    machine: &str,
) -> Result<bool> {
    let sql = format!(
        "WITH w AS MATERIALIZED (SELECT {WINDOW} AS v) SELECT {} AND {} FROM w, provisiond.machines m WHERE m.id=$4::text::uuid",
        recovery_clear("w.v", "$2"),
        machine_past("w.v", "$3")
    );
    let rows = tx
        .rows(&sql, &[&account, &started, &listed.to_rfc3339(), &machine])
        .await?;
    Ok(rows.first().is_some_and(|row| row.get(0)))
}
/// The account's machines, each with whether its create's wait had ended the effective window
/// before the listing at `listed`.
async fn managed_machines(
    tx: &mut Transaction,
    account: &str,
    listed: &chrono::DateTime<chrono::Utc>,
) -> Result<Value> {
    let sql = format!(
        "SELECT COALESCE(jsonb_agg(to_jsonb(m)||jsonb_build_object('past_window',{})),'[]')::text FROM provisiond.machines m WHERE provider_account=$1",
        machine_past(WINDOW, "$2")
    );
    let rows = tx.rows(&sql, &[&account, &listed.to_rfc3339()]).await?;
    Ok(serde_json::from_str(&rows[0].get::<_, String>(0))?)
}

/// PRV-51/OPS-32: the provider lists a pay-first order as a machine before it is paid and while it
/// is being made. While its create works on it, or waits with nothing that shows a payment, the
/// order has bought nothing that nobody recorded. A create that stopped with evidence of a payment
/// or a delivery is left in: the operator has a paid machine with no row until they resolve it. So is
/// an order whose commitment is released (OPS-33).
async fn ordered_machines(tx: &mut Transaction, account: &str) -> Result<Vec<String>> {
    let rows = tx
        .rows(
            "SELECT s.outcome->>'vm_id' FROM provisiond.pay_first_orders p
             JOIN provisiond.pay_first_steps s ON s.operation_id=p.operation_id AND s.step='order'
             JOIN provisiond.operations o ON o.id=p.operation_id
                AND o.status IN ('queued','running','needs_reconciliation')
             JOIN provisiond.commitments c ON c.id=o.commitment_id AND c.state='open'
             WHERE p.provider_account=$1 AND s.outcome->>'vm_id' IS NOT NULL
               AND (o.status IN ('queued','running') OR NOT EXISTS (
                    SELECT 1 FROM provisiond.pay_first_steps e WHERE e.operation_id=o.id AND (
                        (e.step='payment' AND e.outcome->>'status'='paid') OR
                        (e.step='delivery' AND e.outcome->>'status'='delivered') OR
                        (e.step='resolution_read' AND e.outcome->>'paid_seen'='true') OR
                        (e.step IN ('payment','payment_listing')
                            AND e.outcome->'unlinked_paid'->0 IS NOT NULL))))",
            &[&account],
        )
        .await?;
    Ok(rows.iter().map(|row| row.get(0)).collect())
}

/// PRV-36: settle on a read begun at `read_at` only if that was past the effective window from
/// `window_start`, which a sample committed meanwhile can have widened. A machine found settles anyway.
/// `None`: deferred, and nothing written.
async fn resolve_past_window(
    tx: &mut Transaction,
    account: &str,
    read_at: &chrono::DateTime<chrono::Utc>,
    window_start: &str,
    resolution: &Resolution,
) -> Result<Option<bool>> {
    crate::ledger::serialize(tx, &[&resolution.tenant]).await?;
    let sql = format!("SELECT $2::text::timestamptz-$3::text::timestamptz>={WINDOW}");
    let rows = tx
        .rows(&sql, &[&account, &read_at.to_rfc3339(), &window_start])
        .await?;
    if resolution.verb != "observed" && !rows[0].get::<_, bool>(0) {
        return Ok(None);
    }
    tx.resolve(resolution).await.map(Some)
}
/// PRV-36: when the machine was read gone, if it was. No later read that shows it undoes that.
async fn recorded_gone(
    tx: &mut Transaction,
    tenant: &str,
    machine: &str,
) -> Result<Option<chrono::DateTime<chrono::Utc>>> {
    crate::ledger::serialize(tx, &[tenant]).await?;
    let rows = tx
        .rows(
            "SELECT state_observed_at::text FROM provisiond.machines
             WHERE id=$1::text::uuid AND meter_stopped_at IS NOT NULL",
            &[&machine],
        )
        .await?;
    rows.first()
        .map(|row| parse_pg_time(row.get(0)))
        .transpose()
}
/// OPS-27/33: keep an unresolved create's search evidence for later passes.
async fn record_search(
    tx: &mut Transaction,
    id: &str,
    tenant: &str,
    evidence: &Value,
) -> Result<()> {
    crate::ledger::serialize(tx, &[tenant]).await?;
    let ids = evidence["provider_identifiers"].to_string();
    tx.rows("UPDATE provisiond.operations SET resolution_attempted_at=clock_timestamp(),error=jsonb_set(error,'{details}',COALESCE(error->'details','{}')||jsonb_build_object('reconciliation', $2::text::jsonb,'provider_identifiers',COALESCE(error->'details'->'provider_identifiers','{}')||jsonb_build_object('reconciliation',$3::text::jsonb))),updated_at=CASE WHEN error->'details'->'reconciliation' IS DISTINCT FROM $2::text::jsonb THEN clock_timestamp() ELSE updated_at END,revision=revision+CASE WHEN error->'details'->'reconciliation' IS DISTINCT FROM $2::text::jsonb THEN 1 ELSE 0 END WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL RETURNING id",&[&id,&evidence.to_string(),&ids]).await?;
    Ok(())
}
const CHARGE_FLAGS: [&str; 2] = ["setup_fee_charged", "first_unit_charged"];

/// LDG-39/67: keep each positive charge observation with its resource identity.
fn retain_charges(charges: &mut Map<String, Value>, external: &str, evidence: &Value) {
    for field in CHARGE_FLAGS {
        if evidence[field] == true {
            charges.entry(external).or_insert_with(|| json!({}))[field] = Value::Bool(true);
        }
    }
}

/// OPS-33: an empty search deferred by the visibility window can keep a prior
/// positive match without changing the count from this search.
fn deferred_evidence(previous: &Value, evidence: &Value) -> Value {
    let mut kept = evidence.clone();
    if kept["matches"] == 0
        && (previous["single_match"] == true
            || previous["authoritative"] == true && previous["matches"] == 1)
    {
        kept["single_match"] = json!(true);
        for field in CHARGE_FLAGS {
            if previous[field] == true {
                kept[field] = json!(true);
            }
        }
    }
    kept
}
/// The attempt of an unresolved delete that read nothing it can settle on.
async fn record_delete_attempt(tx: &mut Transaction, id: &str) -> Result<()> {
    tx.rows("UPDATE provisiond.operations SET resolution_attempted_at=clock_timestamp() WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL RETURNING id",&[&id]).await?;
    Ok(())
}

impl Engine {
    /// PRV-41: every reconciliation read and key cleanup uses the same durable
    /// credential stop. A pending snapshot never licenses a later rejected call.
    async fn reconciliation_call(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        path: &str,
        body: &Value,
    ) -> Result<std::result::Result<Value, crate::wire::Error>> {
        self.credential_read(component, d, descriptor, path, body, ReadTiming::default())
            .await
    }
    // OPS-49 fixture: retain completed read-only evidence without a store owner.
    // Ordinary binaries never read this file or pause their reconciliation.
    // OPS-15: creates wait for their account's first pass, so a pass is held only once its own account
    // has converged, and the sweep drops held evidence (false) until every account has.
    async fn reconciliation_read_boundary(
        &self,
        component: &Component,
        subject: &str,
    ) -> Result<bool> {
        #[cfg(feature = "store-test-hooks")]
        if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
            let hold = std::path::Path::new(&root).join("hold-reconciliation-record");
            if hold.exists() && !self.test_converged(subject) {
                return Ok(false);
            }
            if hold.exists() {
                component.trace(json!({"event":"reconciliation_evidence_held","subject":subject,"checkout_held":false}));
                while hold.exists() {
                    self.database.ensure_new_work()?;
                    tokio::time::sleep(Duration::from_millis(2)).await;
                }
            }
        }
        let _ = (component, subject);
        Ok(true)
    }
    async fn reconcile_delete(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        row: &Value,
    ) -> Result<()> {
        let id = row["id"].as_str().context("delete operation")?;
        let tenant = row["tenant_id"].as_str().context("delete tenant")?;
        let account = row["provider_account"].as_str().context("delete account")?;
        let wait_ended = row["wait_ended"].as_str().context("delete wait end")?;
        let wait = chrono::DateTime::parse_from_rfc3339(wait_ended)?;
        let read_at = chrono::Utc::now();
        if (read_at - wait.with_timezone(&chrono::Utc)).num_milliseconds()
            < row["effective_visibility_ms"]
                .as_i64()
                .context("effective window")?
        {
            return Ok(());
        }
        let external = row["request_summary"]["external_id"]
            .as_str()
            .context("retained delete identity")?;
        let machine = row["machine_id"].as_str().context("delete machine")?;
        let _exit_read = self.begin_exit_read(machine);
        let mut scheduled = Value::Null;
        let robot = descriptor["kind"] == crate::terms::ROBOT;
        let (verb, observed_at) = if crate::pricing::pay_first(descriptor) {
            let at = self
                .read_pay_first_delete_resolution(component, d, row)
                .await?;
            (at.map(|_| "applied"), at.unwrap_or_else(chrono::Utc::now))
        } else {
            let result = self
                .reconciliation_call(
                    component,
                    d,
                    descriptor,
                    "/get",
                    &json!({"account":account,"operation":id,"external_id":external,"resolution":true,
                        "delete_resolution":robot}),
                )
                .await?;
            let verb = match result {
                Err(error) if was_not_sent(&error) => return Ok(()),
                Ok(v) if v.is_null() => Some("applied"),
                Ok(v) if v["external_id"] == external && v["account"] == account => {
                    match v["present"].as_bool() {
                        Some(false) => Some("applied"),
                        Some(true) if robot && v["scheduled"].is_object() => {
                            scheduled = v["scheduled"].clone();
                            Some("applied")
                        }
                        // Robot can keep showing the server after accepting an
                        // immediate cancellation. Presence alone settles nothing.
                        Some(true) if robot => None,
                        Some(true) => Some("not_applied"),
                        None => None,
                    }
                }
                _ => None,
            };
            (verb, chrono::Utc::now())
        };
        if !self.reconciliation_read_boundary(component, id).await? {
            return Ok(());
        }
        component.trace(json!({"event":"delete_resolution_read","operation":id,"resolution":verb}));
        if let Some(verb) = verb {
            let r = Resolution {
                id: id.into(),
                tenant: tenant.into(),
                verb: verb.into(),
                resolver: "engine".into(),
                automatic: true,
                evidence: json!({"source":"direct_read","external_id":external,"past_effective_window":true,"scheduled":scheduled}),
                machine: Value::Null,
                earliest_date: None,
                observed_at,
            };
            let (account, wait_ended) = (account.to_owned(), wait_ended.to_owned());
            let machine = machine.to_owned();
            self.transaction(component, move |tx| {
                let (mut r, account, wait_ended) = (r.clone(), account.clone(), wait_ended.clone());
                let machine = machine.clone();
                Box::pin(async move {
                    if r.verb == "not_applied"
                        && let Some(gone) = recorded_gone(tx, &r.tenant, &machine).await?
                    {
                        r.verb = "applied".into();
                        r.observed_at = gone;
                        r.evidence["source"] = json!("recorded_absence");
                    }
                    if resolve_past_window(tx, &account, &read_at, &wait_ended, &r)
                        .await?
                        .is_none()
                    {
                        record_delete_attempt(tx, &r.id).await?;
                    }
                    Ok(())
                })
            })
            .await?;
        } else {
            let id = id.to_owned();
            self.transaction(component, move |tx| {
                let id = id.clone();
                Box::pin(async move { record_delete_attempt(tx, &id).await })
            })
            .await?;
        }
        Ok(())
    }
    /// OPS-47/50/49: supervised periodic work uses generation-first transactions
    /// and refuses a new pass after detected lifetime-lock loss.
    pub async fn reconcile_operations(&self, d: &Dispatcher) -> Result<()> {
        self.database.ensure_new_work()?;
        self.test_hold("hold-resolution-sweep", "operations")
            .await?;
        // OPS-32/LDG-69: no worker permit or machine hold is acquired, and no
        // pool checkout is retained across the provider reads below. STO-55: this
        // periodic component checks out from the write checkout set aside for it.
        let component = self.database.reconciliation_component();
        let (pending,assigned)=self.transaction(&component,|tx|Box::pin(async move {
            // OPS-33: normalize older unresolved rows once, before any mutable
            // evidence write. New startup classifications already have an origin.
            let legacy=tx.rows("SELECT id::text,tenant_id FROM provisiond.operations WHERE status='needs_reconciliation' AND mutation_wait_ended_at IS NULL ORDER BY tenant_id,id",&[]).await?;
            for row in legacy {
                let id:String=row.get(0);let tenant:String=row.get(1);
                crate::ledger::serialize(tx,&[&tenant]).await?;
                tx.rows("UPDATE provisiond.operations SET mutation_wait_ended_at=updated_at WHERE id=$1::text::uuid AND tenant_id=$2 AND status='needs_reconciliation' AND mutation_wait_ended_at IS NULL RETURNING id",&[&id,&tenant]).await?;
            }
            // OPS-27: a durable LNVPS absence is usable even after credential rejection.
            let rows=tx.rows("SELECT COALESCE(jsonb_agg((to_jsonb(o)-'installation_request')||jsonb_build_object(
                'restoring',EXISTS(SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL),'wait_ended',COALESCE(o.mutation_wait_ended_at,o.updated_at),'effective_visibility_ms',ceil(1000*greatest(COALESCE((a.descriptor->>'visibility_seconds')::numeric,1),COALESCE((SELECT max(extract(epoch FROM p.observed_at-p.dispatched_at)) FROM provisiond.provider_observations p WHERE p.provider_account=o.provider_account),0)))::bigint)),'[]')::text
             FROM provisiond.operations o JOIN provisiond.provider_accounts a ON a.account=o.provider_account
             WHERE o.status='needs_reconciliation' AND o.resolution IS NULL AND (
                EXISTS(SELECT 1 FROM provisiond.provider_account_status s WHERE s.provider_account=o.provider_account AND s.status NOT IN ('credentials_rejected','terminated'))
                OR (o.kind='delete' AND a.descriptor->>'kind'='lnvps' AND EXISTS(
                    SELECT 1 FROM provisiond.pay_first_steps s WHERE s.operation_id=o.id
                       AND s.step IN ('resolution_read','delete_gone') AND s.outcome->>'status'='absent'
                       AND s.outcome->>'http_status'='404'
                       AND s.outcome->>'external_id'=o.request_summary->>'external_id'))
             )",&[]).await?;
            Ok((serde_json::from_str::<Value>(&rows[0].get::<_,String>(0))?,tx.assign_tenants().await?))
        })).await?;
        for (tenant, account) in assigned {
            component.trace(
                json!({"event":"tenant_assigned","tenant":tenant,"provider_account":account}),
            );
        }
        self.test_hold("hold-provider-read", "operations").await?;
        let pending = pending.as_array().context("pending operations")?;
        for row in pending {
            self.database.ensure_new_work()?;
            let id = row["id"].as_str().context("pending operation")?;
            let Some(account) = row["provider_account"].as_str() else {
                continue;
            };
            let Some(descriptor) = d.catalog.get(account) else {
                continue;
            };
            let resolution = async {
                if row["kind"] == "create" {
                    if descriptor["kind"] == crate::terms::ROBOT {
                        Box::pin(self.reconcile_delivery(&component, d, descriptor, row)).await?;
                    } else if crate::pricing::pay_first(descriptor) {
                        self.read_pay_first_resolution(&component, d, account, id, true)
                            .await?;
                    } else {
                        self.reconcile_create(&component, d, descriptor, row)
                            .await?;
                    }
                } else if row["kind"] == "delete" {
                    self.reconcile_delete(&component, d, descriptor, row)
                        .await?;
                }
                Ok(((), true))
            };
            self.subject(&component, "resolution", id, resolution)
                .await?;
        }
        self.subjects_left(&component, "resolution", |id| {
            pending.iter().any(|row| row["id"] == id)
        })
        .await?;
        // OPS-33 is local money bookkeeping, independent of PRV-36 read
        // eligibility and credential health. Run after the pending-operation reads
        // so a newly observed in-progress match is retained before this check.
        let expired=self.transaction(&component,|tx|Box::pin(async move {
            let rows=tx.rows("SELECT o.id::text,o.tenant_id FROM provisiond.operations o JOIN provisiond.provider_accounts a ON a.account=o.provider_account JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account WHERE o.kind='create' AND o.status='needs_reconciliation' AND o.resolution IS NULL AND o.installation_step IS NULL AND COALESCE(o.error->'details'->'reconciliation'->>'in_progress','false')<>'true' AND COALESCE(o.error->'details'->'reconciliation'->>'single_match','false')<>'true' AND NOT (COALESCE(o.error->'details'->'reconciliation'->>'authoritative','false')='true' AND COALESCE(o.error->'details'->'reconciliation'->>'matches','0')='1') AND clock_timestamp()>=COALESCE(o.mutation_wait_ended_at,o.updated_at)+(a.descriptor->>'negative_seconds')::bigint*interval '1 second' AND EXISTS(SELECT 1 FROM provisiond.commitments c WHERE c.id=o.commitment_id AND c.state='open') ORDER BY o.tenant_id,o.id",&[]).await?;
            Ok(rows.iter().map(|row|(row.get(0),row.get(1))).collect::<Vec<(String,String)>>())
        })).await?;
        for (id, tenant) in &expired {
            self.database.ensure_new_work()?;
            let (operation, tenant) = (id.clone(), tenant.clone());
            let release = self.transaction(&component, move |tx| {
                let (id, tenant) = (operation.clone(), tenant.clone());
                Box::pin(async move { tx.release_negative(&id, &tenant).await })
            });
            let release = async { Ok((release.await?, true)) };
            self.subject(&component, "release", id, release).await?;
        }
        self.subjects_left(&component, "release", |id| {
            expired.iter().any(|(e, _)| e == id)
        })
        .await?;
        // LDG-39: reads for resolved or retired orders track payer exposure after
        // OPS-33 has released eligible customer commitments.
        let exposures = self
            .transaction(&component, |tx| {
                Box::pin(async move { tx.pay_first_exposures().await })
            })
            .await?;
        for (id, account, readable) in &exposures {
            self.database.ensure_new_work()?;
            if *readable
                && d.catalog
                    .get(account)
                    .is_some_and(crate::pricing::pay_first)
            {
                let read = self.read_pay_first_resolution(&component, d, account, id, false);
                let read = async { Ok((read.await?, true)) };
                self.subject(&component, "exposure", id, read).await?;
            }
        }
        self.subjects_left(&component, "exposure", |id| {
            exposures.iter().any(|(e, ..)| e == id)
        })
        .await?;
        component.trace(json!({"event":"resolution_sweep_complete"}));
        Ok(())
    }

    /// OPS-53: deadlines advance independently of provider reconciliation and SSH.
    pub async fn release_dedicated_deadlines(&self, d: &Dispatcher) -> Result<()> {
        if !d
            .catalog
            .values()
            .any(|descriptor| descriptor["kind"] == crate::terms::ROBOT)
        {
            return Ok(());
        }
        self.database.ensure_new_work()?;
        let component = self.database.reconciliation_component();
        let due = self
            .transaction(&component, |tx| {
                Box::pin(async move {
                    let rows = tx.rows(
                "SELECT o.id::text,o.tenant_id FROM provisiond.operations o WHERE kind='create'
                 AND status IN ('queued','running','needs_reconciliation')
                 AND clock_timestamp()>=(request_summary->>'ready_by')::timestamptz
                 AND COALESCE(error#>>'{details,reason}','')<>'not_ready_in_time'
                 ORDER BY tenant_id,id", &[],
            ).await?;
                    Ok(rows
                        .iter()
                        .map(|r| (r.get::<_, String>(0), r.get::<_, String>(1)))
                        .collect::<Vec<_>>())
                })
            })
            .await?;
        for (id, tenant) in due {
            self.transaction(&component, move |tx| {
                let (id, tenant) = (id.clone(), tenant.clone());
                Box::pin(async move { tx.release_ready_by(&id, &tenant).await })
            })
            .await?;
        }
        Ok(())
    }

    /// OPS-32/47: one account's scheduled pass, in the shared periodic reservation and independent
    /// of every other account's. OPS-15: the first one after a start ends the account's startup
    /// wait, and the last account's first one is followed by the summary.
    pub async fn sweep_account(&self, d: &Dispatcher, account: &str) -> Result<()> {
        self.database.ensure_new_work()?;
        let component = self.database.reconciliation_component();
        let descriptor = d.catalog.get(account).context("configured descriptor")?;
        let owned = account.to_owned();
        let status = self
            .transaction(&component, move |tx| {
                let account = owned.clone();
                Box::pin(
                    async move { crate::engine::provider::account_status(tx, &account, "").await },
                )
            })
            .await?;
        let end = match status.as_deref() {
            Some("terminated") => {
                self.subjects_left(&component, "account", |id| id != account)
                    .await?;
                None
            }
            // PRV-41: the stop skips the pass.
            Some("credentials_rejected") => Some(PassEnd::stopped("authentication")),
            _ if d.credential(account)?.refused() => Some(PassEnd::stopped("authentication")),
            _ => {
                let pass = async {
                    let end = self
                        .account_pass(&component, d, account, descriptor)
                        .await?;
                    let complete = end.error_kind.is_none();
                    Ok((end, complete))
                };
                let end = self.subject(&component, "account", account, pass).await?;
                Some(end.unwrap_or_else(|| PassEnd::stopped("internal")))
            }
        };
        if self.pass_ended(account, end) == d.catalog.len() {
            self.startup_summary().await?;
        }
        Ok(())
    }
    async fn account_pass(
        &self,
        component: &Component,
        d: &Dispatcher,
        account: &str,
        descriptor: &Value,
    ) -> Result<PassEnd> {
        component.trace(json!({"event":"account_pass_begun","provider_account":account}));
        // STO-54/OPS-32: first complete post-event pass cannot record absence;
        // only a later pass separated by the current effective window may do so.
        let owned = account.to_owned();
        let (started, recovery_absence) = self
            .transaction(component, move |tx| {
                let account = owned.clone();
                Box::pin(async move {
                    let at = tx.rows("SELECT transaction_timestamp()::text", &[]).await?;
                    let started: String = at[0].get(0);
                    let absence = past_recovery_window(tx, &account, &started).await?;
                    Ok((started, absence))
                })
            })
            .await?;
        let mut resources = BTreeMap::new();
        let mut complete = true;
        // OPS-15: the kind of the first error this pass met. A partial reply is the provider's.
        let mut met: Option<String> = None;
        let kind = |error: &crate::wire::Error| error.0["kind"].as_str().map(str::to_owned);
        'channels: for channel in descriptor["channels"]
            .as_array()
            .context("account channels")?
        {
            let mut cursor = Value::Null;
            let mut visited = std::collections::BTreeSet::new();
            loop {
                self.database.ensure_new_work()?;
                let page=self.reconciliation_call(component, d, descriptor,"/enumerate",&json!({"account":account,"channel":channel,"cursor":cursor,"resolution":true})).await?;
                let page = match page {
                    Ok(page) => page,
                    Err(error) => {
                        complete = false;
                        met = met.or_else(|| kind(&error));
                        if error.0["kind"] == "rate_limited" {
                            break 'channels;
                        }
                        break;
                    }
                };
                let Some(list) = page["resources"].as_array() else {
                    complete = false;
                    break;
                };
                for resource in list {
                    if resource["account"] != account
                        || !resource["external_id"].as_str().is_some_and(safe_identity)
                    {
                        complete = false;
                        continue;
                    }
                    resources.insert(
                        resource["external_id"]
                            .as_str()
                            .expect("validated identity")
                            .to_owned(),
                        resource.clone(),
                    );
                }
                if page["next"].is_null() {
                    complete &= page["complete"] == true;
                    break;
                }
                cursor = page["next"].clone();
                if !visited.insert(cursor.to_string()) {
                    complete = false;
                    break;
                }
            }
        }
        // OPS-32/PRV-9 (ADR-0056): key cleanup needs a complete key listing. LDG-74 still
        // requires reconciling the completed machine listing if the key inventory is unavailable.
        // A throttle interrupts both kinds of work, but already-listed machines can be observed.
        let keys = if descriptor["temporary_keys"] == true && complete {
            let listing = self
                .reconciliation_call(
                    component,
                    d,
                    descriptor,
                    "/keys/list",
                    &json!({"account":account,"resolution":true,"require_complete":true}),
                )
                .await?;
            match listing {
                Ok(mut listing) if listing["complete"] == true => match listing["keys"].take() {
                    Value::Array(keys) if keys.iter().all(Value::is_object) => Some(keys),
                    _ => None,
                },
                Err(error) => {
                    complete &= error.0["kind"] != "rate_limited";
                    met = met.or_else(|| kind(&error));
                    None
                }
                _ => None,
            }
        } else {
            None
        };
        let observed_at = chrono::Utc::now();
        self.reconciliation_read_boundary(component, account)
            .await?;
        let owned = account.to_owned();
        let (ordered, managed) = self
            .transaction(component, move |tx| {
                let account = owned.clone();
                Box::pin(async move {
                    // The orders first: a create that settles between the two reads is then in both.
                    let ordered = ordered_machines(tx, &account).await?;
                    Ok((ordered, managed_machines(tx, &account, &observed_at).await?))
                })
            })
            .await?;
        let mut known: std::collections::BTreeSet<_> = ordered.into_iter().collect();
        if descriptor["kind"] == crate::terms::ROBOT {
            let installed = self.transaction(component, |tx| {
                let account = account.to_owned();
                Box::pin(async move {
                    let rows = tx.rows(
                        "SELECT request_summary->>'external_id',error#>>'{details,reconciliation,ready_ipv4}'
                         FROM provisiond.operations WHERE provider_account=$1 AND kind='create'
                         AND status='needs_reconciliation' AND installation_step IS NOT NULL
                         AND correlator_kind='ssh_key_fingerprint'
                         AND (NOT restore_markers_untrusted OR installation_step='cancelling')",
                        &[&account],
                    ).await?;
                    Ok(rows.iter().map(|r| (r.get::<_,String>(0),r.get::<_,String>(1))).collect::<Vec<_>>())
                })
            }).await?;
            for (id, address) in installed {
                if resources
                    .get(&id)
                    .and_then(|r| r["public_ips"].as_array())
                    .is_some_and(|ips| ips.contains(&json!(address)))
                {
                    known.insert(id);
                }
            }
        }
        let robot = descriptor["kind"] == crate::terms::ROBOT;
        if robot {
            // Only report a remaining address that this account recorded on a machine.
            // The untouchable exception affects the account report, never write authority.
            let addresses: BTreeSet<_> = managed
                .as_array()
                .into_iter()
                .flatten()
                .flat_map(|m| {
                    m["public_ips"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(Value::as_str)
                })
                .collect();
            resources.retain(|id, resource| {
                !provider::untouchable(descriptor, id)
                    && (resource["attachment"] != true
                        || resource["address"]
                            .as_str()
                            .is_some_and(|ip| addresses.contains(ip)))
            });
        }
        let capped = crate::terms::caps(descriptor)?.is_some();
        let pay_first = crate::pricing::pay_first(descriptor);
        let mut observations = Vec::new();
        let mut exit_reads = Vec::new();
        for machine in managed.as_array().context("managed account machines")? {
            let external = machine["external_id"]
                .as_str()
                .context("managed identity")?;
            known.insert(external.to_owned());
            if let Some(stopped) = machine["meter_stopped_at"].as_str() {
                // D-152: one that was recorded gone and is listed again after the provider's lag costs
                // money that no cap counts, so it is reported like any other without an owner.
                let seconds = descriptor["visibility_seconds"].as_i64().unwrap_or(1);
                let lag = chrono::TimeDelta::seconds(seconds);
                if capped && parse_pg_time(stopped)? + lag < parse_pg_time(&started)? {
                    known.remove(external);
                }
                let id = &machine["id"];
                self.subjects_left(component, "observation", |open| *id != open)
                    .await?;
                continue;
            }
            let observation = if let Some(resource) = resources.get(external) {
                Some((false, resource.clone(), observed_at, "account_list"))
            } else if complete && recovery_absence {
                if machine["past_window"] != true {
                    continue;
                }
                // LDG-74: an absence found here is written only once the whole pass is complete.
                exit_reads
                    .push(self.begin_exit_read(machine["id"].as_str().context("machine id")?));
                let mut get = json!({"account":account,"external_id":external,"resolution":true});
                if pay_first {
                    get["observe_absence"] = json!(true);
                }
                match self
                    .reconciliation_call(component, d, descriptor, "/get", &get)
                    .await?
                {
                    Ok(v) if !pay_first && v.is_null() => {
                        Some((true, v, chrono::Utc::now(), "direct_read"))
                    }
                    Ok(v)
                        if v["present"] == false
                            && v["external_id"] == external
                            && v["account"] == account =>
                    {
                        let at = if pay_first {
                            serde_json::from_value(v["reply_observed_at"].clone())
                                .context("LNVPS absence reply time")?
                        } else {
                            chrono::Utc::now()
                        };
                        Some((true, v, at, "direct_read"))
                    }
                    Ok(v)
                        if v["present"] == true
                            && v["external_id"] == external
                            && v["account"] == account =>
                    {
                        Some((false, v, chrono::Utc::now(), "direct_read"))
                    }
                    // OPS-32: a read that says neither present nor absent leaves the pass
                    // incomplete from here on, whether it failed or answered something else.
                    reply => {
                        complete = false;
                        met = met.or_else(|| reply.err().as_ref().and_then(kind));
                        None
                    }
                }
            } else {
                None
            };
            if let Some(observation) = observation {
                observations.push((machine, observation));
            }
        }
        // OPS-32: a later read can interrupt the pass. Present states already observed remain
        // usable, but an interrupted pass records none of its absences.
        let mut unwritten = false;
        for (machine, (gone, resource, at, source)) in observations {
            if gone && !complete {
                continue;
            }
            let id = machine["id"].as_str().context("machine id")?.to_owned();
            if gone {
                self.test_hold("hold-gone-write", &id).await?;
            }
            let tenant = machine["tenant_id"]
                .as_str()
                .context("machine tenant")?
                .to_owned();
            let (account, started) = (account.to_owned(), started.clone());
            let subject = id.clone();
            let write=self.transaction(component,move|tx|{let id=id.clone();let tenant=tenant.clone();let resource=resource.clone();let (account,started)=(account.clone(),started.clone());Box::pin(async move{
                    crate::ledger::serialize(tx,&[&tenant]).await?;
                    // STO-53/54: a sample committed since the pass began can have widened the window.
                    if gone && !absence_past_window(tx,&account,&started,&observed_at,&id).await? {
                        return Ok(());
                    }
                    // PRV-13: a cancellation at work brings the instant at which the charge ends.
                    if gone && robot && !tx.rows("SELECT 1 FROM provisiond.operations
                        WHERE machine_id=$1::text::uuid AND kind='delete' AND status='running'",&[&id]).await?.is_empty() {
                        return Ok(());
                    }
                    if pay_first && (gone || resource["present"]==true) {
                        let evidence = json!({"source":source,"present":!gone,"observed_at":at,
                            "state":resource["state"],"expires":resource["expires"],
                            "http_status":if gone {Some(404)} else {None}});
                        tx.record_pay_first_observation(&id,&evidence,&at).await?;
                    }
                    if gone {tx.record_gone(&id,&at).await?;} else if !pay_first && resource["present"]==true {
                        tx.rows("UPDATE provisiond.machines SET state=CASE WHEN $4 AND effective_cancellation_date IS NOT NULL
                            THEN 'cancellation_scheduled' ELSE $2 END,state_observed_at=$3::text::timestamptz
                            WHERE id=$1::text::uuid AND meter_stopped_at IS NULL
                            AND (state_observed_at IS NULL OR state_observed_at<=$3::text::timestamptz)
                            RETURNING id",&[&id,&resource["state"].as_str().unwrap_or("unknown"),&at.to_rfc3339(),&robot]).await?;
                    }
                    // D-153: the provider gives no time for its counter, so this is the time of the read.
                    if !gone && let Some(allowance)=resource["traffic_allowance_bytes"].as_i64() {
                        tx.rows("UPDATE provisiond.machines SET traffic_allowance_bytes=$2
                            WHERE id=$1::text::uuid AND meter_stopped_at IS NULL",&[&id,&allowance]).await?;
                    }
                    if !gone && let Some(bytes)=resource["traffic_bytes"].as_i64() {
                        tx.rows("UPDATE provisiond.machines
                            SET traffic_bytes=$2,traffic_observed_at=$3::text::timestamptz
                            WHERE id=$1::text::uuid AND meter_stopped_at IS NULL
                            AND (traffic_observed_at IS NULL OR traffic_observed_at<=$3::text::timestamptz)",
                            &[&id,&bytes,&at.to_rfc3339()]).await?;
                    }
                    // PRV-35: a successful mapped observation has its own provenance and time.
                    // An action lock or an absent mapping leaves the last network reading alone.
                    if !gone && resource["present"]==true
                        && let Some(restricted)=resource["provider_restricted"].as_bool()
                    {
                        tx.rows("UPDATE provisiond.machines
                            SET provider_restricted=$2,provider_observed_at=$3::text::timestamptz
                            WHERE id=$1::text::uuid AND meter_stopped_at IS NULL
                            AND (provider_observed_at IS NULL OR provider_observed_at<=$3::text::timestamptz)",
                            &[&id,&restricted,&at.to_rfc3339()]).await?;
                    }
                    Ok(())
                })});
            let write = async { Ok((write.await?, true)) };
            unwritten |= self
                .subject(component, "observation", &subject, write)
                .await?
                .is_none();
        }
        drop(exit_reads);
        if robot {
            // OPS-52: a delivered server has no known owner until the search matches its order. No
            // more of them than recent orders without a match wait for that; a longer wait has the
            // delivery alarm.
            let waiting = self
                .transaction(component, |tx| {
                    let account = account.to_owned();
                    let seconds = descriptor["delivery_alarm_seconds"].as_i64();
                    Box::pin(async move {
                        Ok(tx
                            .rows(
                                "SELECT count(*) FROM provisiond.operations
                                 WHERE provider_account=$1 AND kind='create' AND installation_step IS NULL
                                 AND status IN ('running','needs_reconciliation') AND resolution IS NULL
                                 AND about_to_order_at>clock_timestamp()-$2::bigint*interval '1 second'",
                                &[&account, &seconds],
                            )
                            .await?[0]
                            .get::<_, i64>(0))
                    })
                })
                .await?;
            let unmatched: Vec<_> = resources
                .iter()
                .filter(|(id, r)| !known.contains(*id) && r["attachment"] != true)
                .map(|(id, _)| id.clone())
                .collect();
            if unmatched.len() as i64 <= waiting {
                known.extend(unmatched);
            }
        }
        let mut unowned = Vec::new();
        for (external, resource) in resources.iter().filter(|(id, _)| !known.contains(*id)) {
            unowned.push(Unowned::new("machine", resource));
            component.trace(json!({"event":"unrecorded_provider_resource","provider_account":account,"external_id":external,"auto_attached":false}));
        }
        if !complete {
            let error_kind = met.unwrap_or_else(|| "provider".into());
            component.trace(
                json!({"event":"account_pass_complete","provider_account":account,
                "complete":false,"error_kind":error_kind,"resources":resources.len()}),
            );
            return Ok(PassEnd {
                error_kind: Some(error_kind),
                unowned,
            });
        }
        // OPS-15/STO-54: the account is listed in full only with its temporary keys, which a crash
        // can also leave behind. Without that listing this is no complete pass for recovery, and
        // the creates go on waiting.
        let listed = keys.is_some() || descriptor["temporary_keys"] != true;
        // The listing is complete also when one machine's observation could not be written. Recovery
        // still waits for a pass that recorded everything it saw.
        if listed && !unwritten {
            let account = account.to_owned();
            self.transaction(component,move|tx|{let (account,started)=(account.clone(),started.clone());Box::pin(async move {
                let recovery_absence=recovery_absence && past_recovery_window(tx,&account,&started).await?;
                tx.rows("INSERT INTO provisiond.recovery_account_passes(incident_id,provider_account,first_completed_at) SELECT id,$1,transaction_timestamp() FROM provisiond.recovery_incidents WHERE closed_at IS NULL ON CONFLICT(incident_id,provider_account) DO UPDATE SET second_completed_at=CASE WHEN $2 THEN COALESCE(provisiond.recovery_account_passes.second_completed_at,EXCLUDED.first_completed_at) ELSE provisiond.recovery_account_passes.second_completed_at END RETURNING incident_id", &[&account,&recovery_absence]).await?;
                Ok(())
            })}).await?;
        }
        // OPS-32 (ADR-0056): key verdicts require both complete machine reads and a complete
        // key listing. Without key evidence only the machine reports can be replaced.
        let keys = keys.as_deref();
        let has_registration_ids = d.driver(account)?.has_key_registration_ids(descriptor);
        let (reports, deletions, unowned_keys) = self
            .cleanup_verdicts(
                component,
                account,
                &resources,
                &known,
                keys,
                has_registration_ids,
            )
            .await?;
        let kinds: &[&str] = if keys.is_some() {
            &["machine", "key"]
        } else {
            &["machine"]
        };
        let owned = account.to_owned();
        self.transaction(component, move |tx| {
            let (account, reports) = (owned.clone(), reports.clone());
            Box::pin(async move { tx.replace_cleanup_reports(&account, kinds, &reports).await })
        })
        .await?;
        unowned.extend(unowned_keys);
        let error_kind = (!listed).then(|| met.unwrap_or_else(|| "provider".into()));
        if listed {
            self.converged(component, account);
        }
        for command in deletions {
            // OPS-12 (ADR-0059): a delete whose reply is lost is not repeated in this pass. The next
            // complete pass may name the same registration again, while PRV-9 still permits it.
            let reply = self
                .reconciliation_call(component, d, descriptor, "/keys/delete", &command)
                .await?;
            component.trace(json!({"event":"temporary_key_delete","provider_account":account,
                "operation":command["operation"],"key_id":command["key_id"],
                "outcome":match &reply {Ok(_) => json!("gone"), Err(error) => error.0["kind"].clone()}}));
            // OPS-32: a delete into the throttle stops this pass's deletions; the next complete
            // pass lists and decides again. A delete answered already-gone is a success (OPS-11).
            // PRV-41: once the credential is stopped no later delete would be sent.
            if reply.is_err_and(|error| error.0["kind"] == "rate_limited" || was_not_sent(&error)) {
                break;
            }
        }
        component.trace(
            json!({"event":"account_pass_complete","provider_account":account,
            "complete":true,"keys_listed":listed,"resources":resources.len()}),
        );
        Ok(PassEnd {
            error_kind,
            unowned,
        })
    }

    /// PRV-9/OPS-32 (ADR-0056): one verdict per listed resource. A key is deleted only where the
    /// store binds its registration to the operation its tag names, that operation has settled,
    /// no machine it produced reads `provisioning` and the provider does not report the key in
    /// use. A bound key kept only because it is live is kept silently. Every other key, whatever
    /// its name or tag, has no stored owner and is kept and reported, as is a billable resource
    /// no `machines` row records. A key named only by its fingerprint has no registration
    /// identifier, so on such a provider (Robot) every key is reported and none deleted.
    async fn cleanup_verdicts(
        &self,
        component: &Component,
        account: &str,
        resources: &BTreeMap<String, Value>,
        known: &std::collections::BTreeSet<String>,
        keys: Option<&[Value]>,
        has_registration_ids: bool,
    ) -> Result<(Vec<Value>, Vec<Value>, Vec<Unowned>)> {
        let mut reports: Vec<Value> = resources
            .iter()
            .filter(|(id, _)| !known.contains(*id))
            .map(|(id, resource)| {
                let mut details = json!({"provider_account":account,"resource_kind":"machine",
                    "external_id":id,"channel":resource["channel"],"correlator":resource["correlator"]});
                if resource["attachment"] == true {
                    details["address"] = resource["address"].clone();
                } else if resource["channel"] == "server_market" {
                    details["address"] = resource["public_ips"][0].clone();
                }
                json!({"kind":"machine","resource":id,"details":details})
            })
            .collect();
        let (mut deletions, mut unowned) = (Vec::new(), Vec::new());
        let Some(keys) = keys else {
            return Ok((reports, deletions, unowned));
        };
        let tag = |key: &Value| {
            key["operation"]
                .as_str()
                .and_then(|s| uuid::Uuid::parse_str(s).ok())
                .map(|id| id.to_string())
        };
        let registration_id = |key: &Value| {
            has_registration_ids
                .then(|| super::keys::registration_id(&key["id"]))
                .flatten()
        };
        let input: Vec<Value> = keys
            .iter()
            .map(|key| json!({"operation":tag(key),"registration":registration_id(key)}))
            .collect();
        let listing: serde_json::Map<String, Value> = resources
            .iter()
            .map(|(id, resource)| (id.clone(), resource["state"].clone()))
            .collect();
        let owned = account.to_owned();
        let bindings = self
            .transaction(component, move |tx| {
                let (account, input, listing) = (
                    owned.clone(),
                    Value::Array(input.clone()),
                    Value::Object(listing.clone()),
                );
                Box::pin(async move { tx.key_bindings(&account, &input, &listing).await })
            })
            .await?;
        for (key, binding) in keys.iter().zip(bindings) {
            if binding["bound"] != true {
                unowned.push(Unowned::new("key", key));
                let resource = registration_id(key)
                    .or_else(|| key["fingerprint"].as_str().map(str::to_owned))
                    .unwrap_or_else(|| key["operation"].to_string());
                reports.push(json!({"kind":"key","resource":resource,"details":{
                    "provider_account":account,"resource_kind":"key","registration":key["id"],
                    "tag":key["operation"],"fingerprint":key["fingerprint"]}}));
            } else if binding["settled"] == true
                && binding["provisioning"] != true
                && key["in_use"] != true
            {
                deletions.push(json!({"account":account,"operation":tag(key),"key_id":key["id"]}));
            }
        }
        Ok((reports, deletions, unowned))
    }

    /// PRV-32/42/43 and OPS-33: transaction attribution and current server
    /// presence are separate proofs. A ready transaction gets its own
    /// visibility window, starting when we first read it as ready.
    async fn reconcile_delivery(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        row: &Value,
    ) -> Result<()> {
        let id = row["id"].as_str().context("operation")?;
        let tenant = row["tenant_id"].as_str().context("tenant")?;
        let account = row["provider_account"].as_str().context("account")?;
        if row["installation_step"].is_string() {
            let previous = &row["error"]["details"]["reconciliation"];
            let overdue = row["about_to_order_at"]
                .as_str()
                .and_then(|at| chrono::DateTime::parse_from_rfc3339(at).ok())
                .is_some_and(|at| {
                    (chrono::Utc::now() - at.with_timezone(&chrono::Utc)).num_seconds()
                        >= descriptor["delivery_alarm_seconds"]
                            .as_i64()
                            .unwrap_or(i64::MAX)
                });
            if overdue && previous["delivery_alarm"] != true {
                crate::alarm::named_alarm(
                    "engine",
                    "provider_delivery_overdue",
                    id,
                    "Robot order is still unresolved; check the recorded installation step",
                    &json!({"provider_account":account,"operation":id}),
                );
                let mut evidence = previous.clone();
                evidence["delivery_alarm"] = json!(true);
                self.transaction(component, |tx| {
                    let (id, tenant, evidence) =
                        (id.to_owned(), tenant.to_owned(), evidence.clone());
                    Box::pin(async move { record_search(tx, &id, &tenant, &evidence).await })
                })
                .await?;
            }
            return Ok(());
        }
        let wait_ended = row["wait_ended"].as_str().context("wait end")?;
        let previous = &row["error"]["details"]["reconciliation"];
        let read_at = chrono::Utc::now();
        let wait = chrono::DateTime::parse_from_rfc3339(wait_ended)?;
        let ordered = row["about_to_order_at"]
            .as_str()
            .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok());
        // OPS-33: past this margin inside the provider's 30-day history, a missing row proves
        // nothing. What was read before keeps its reserve, and a row that is still shown counts.
        let past_horizon = ordered.is_some_and(|at| {
            read_at - at.with_timezone(&chrono::Utc) >= chrono::TimeDelta::days(28)
        });
        let age = (read_at - wait.with_timezone(&chrono::Utc)).num_milliseconds();
        let visibility = row["effective_visibility_ms"]
            .as_i64()
            .context("visibility window")?;
        let channel = "server_market";
        let mut fingerprint = row["correlator_value"]
            .as_str()
            .filter(|_| row["correlator_kind"] == "ssh_key_fingerprint")
            .map(str::to_owned);
        let untrusted = row["restore_markers_untrusted"] == true
            || row["restoring"] == true
            || row["error"]["details"]["incident_id"].is_string();
        // Without the acknowledged fingerprint the POST was never licensed during an ordinary
        // restart. A restore can lose that write after Robot accepted it.
        let mut certain_absence = fingerprint.is_none() && ordered.is_some() && !untrusted;
        let (mut duplicate, mut conflict) = (false, false);
        if fingerprint.is_none() && ordered.is_some() && untrusted {
            (fingerprint, duplicate) = self
                .recover_delivery_key(component, d, descriptor, account, row)
                .await?;
        }
        let mut evidence = json!({
            "source":"auction_transactions","authoritative":false,"matches":0,
            "provider_identifiers":previous["provider_identifiers"].as_array().cloned().unwrap_or_default(),
            "in_progress":previous["in_progress"] == true,
            "single_match":previous["single_match"] == true,
            "ready_seen_at":previous["ready_seen_at"],
            "ready_ipv4":previous["ready_ipv4"],
            "ready_ssh_port":previous["ready_ssh_port"],
            "identity_alarm":previous["identity_alarm"] == true,
            "delivery_mismatch":previous["delivery_mismatch"] == true
                || previous.get("delivery_mismatch").is_none() && previous["identity_alarm"] == true
                    && previous["ready_ipv4"].is_string(),
            "delivery_alarm":previous["delivery_alarm"] == true,
        });
        let mut machine = Value::Null;

        let mut corroborated_transaction = false;
        if let Some(fingerprint) = fingerprint.as_deref() {
            let input = json!({"account":account,"operation":id,"channel":channel,
                "correlator":fingerprint,"resolution":true});
            let found = self
                .reconciliation_call(component, d, descriptor, "/search", &input)
                .await?;
            duplicate = found.as_ref().is_err_and(|error| {
                error.0["details"]["reason"] == "duplicate_delivery_fingerprint"
            });
            if let Ok(found) = found {
                evidence["authoritative"] =
                    json!(ordered.is_some() && !past_horizon && found["authoritative"] == true);
                if evidence["single_match"] == false && found["cancelled"] == true {
                    certain_absence = true;
                    evidence["order_cancelled"] = json!(true);
                    evidence["in_progress"] = json!(false);
                } else if evidence["single_match"] == false && found["in_progress"] == true {
                    evidence["in_progress"] = json!(true);
                } else if let Some([resource]) = found["resources"].as_array().map(Vec::as_slice)
                    && resource["account"] == account
                    && resource["channel"] == channel
                    && resource["correlator"] == fingerprint
                    && found["product_id"] == row["request_summary"]["offer"]["offer_id"]
                    && let Some(external) = resource["external_id"]
                        .as_str()
                        .filter(|n| safe_identity(n))
                {
                    // PRV-42: one order delivers one server. Another number or address than the
                    // retained one is no proof of either.
                    let differs =
                        |prior: &Value, now: &str| prior.as_str().is_some_and(|p| p != now);
                    conflict = differs(&previous["provider_identifiers"][0], external)
                        || resource["server_ip"]
                            .as_str()
                            .is_some_and(|ip| differs(&evidence["ready_ipv4"], ip));
                    if conflict {
                        evidence["authoritative"] = json!(false);
                        evidence["delivery_mismatch"] = json!(true);
                        evidence["identity_alarm"] = json!(true);
                    } else {
                        if evidence["ready_ipv4"].is_null() {
                            evidence["ready_seen_at"] = json!(read_at);
                            evidence["ready_ipv4"] = resource["server_ip"].clone();
                        }
                        evidence["provider_identifiers"] = json!([external]);
                        evidence["in_progress"] = json!(false);
                        evidence["single_match"] = json!(true);
                        corroborated_transaction = true;
                    }
                }
            }
            // The ready identity survives omissions, a failed list read and contrary transaction
            // states. Only a direct read can attach or establish absence.
            if !duplicate
                && !conflict
                && evidence["single_match"] == true
                && evidence["ready_ipv4"].is_string()
                && let Some(external) = evidence["provider_identifiers"][0].as_str()
            {
                let get = json!({"account":account,"operation":id,"external_id":external,
                    "correlator":fingerprint,"resolution":true,"delivery_ipv4":evidence["ready_ipv4"]});
                match self
                    .reconciliation_call(component, d, descriptor, "/get", &get)
                    .await?
                {
                    Ok(got) if got["present"] == true && got["state"] == "running" => {
                        if corroborated_transaction {
                            evidence["delivery_mismatch"] = json!(false);
                        }
                        if evidence["delivery_mismatch"] == false
                            && (!untrusted || corroborated_transaction && row["restoring"] != true)
                        {
                            evidence["ready_ssh_port"] = got["fixture_ssh_port"].clone();
                            machine = got;
                        }
                    }
                    Ok(got) if got.is_null() && evidence["delivery_mismatch"] == false => {
                        let past_visibility = evidence["ready_seen_at"]
                            .as_str()
                            .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
                            .is_some_and(|at| {
                                (read_at - at.with_timezone(&chrono::Utc)).num_milliseconds()
                                    >= visibility
                            });
                        evidence["direct_absence"] = json!(past_visibility);
                    }
                    Err(error) if error.0["details"]["reason"] == "delivery_identity" => {
                        evidence["delivery_mismatch"] = json!(true);
                        evidence["identity_alarm"] = json!(true);
                    }
                    _ => {}
                }
                evidence["matches"] = json!(1);
            }
        }
        if duplicate {
            evidence["identity_alarm"] = json!(true);
        }
        if !self.reconciliation_read_boundary(component, id).await? {
            return Ok(());
        }
        let negative = descriptor["negative_seconds"]
            .as_i64()
            .context("negative window")?
            * 1000;
        let absent = certain_absence
            || evidence["direct_absence"] == true
            || row["request_summary"]["ready_by"].is_null()
                && evidence["authoritative"] == true
                && evidence["matches"] == 0
                && evidence["in_progress"] == false
                && evidence["single_match"] == false
                && age >= negative
                && age >= visibility;
        if !absent && evidence["delivery_alarm"] == false {
            let begin = ordered.unwrap_or(wait);
            let alarm_seconds = descriptor["delivery_alarm_seconds"]
                .as_i64()
                .context("delivery alarm")?;
            if (read_at - begin.with_timezone(&chrono::Utc)).num_seconds() >= alarm_seconds {
                crate::alarm::named_alarm(
                    "engine",
                    "provider_delivery_overdue",
                    id,
                    "Robot order is still unresolved; check the auction transactions",
                    &json!({"provider_account":account,"operation":id}),
                );
                evidence["delivery_alarm"] = json!(true);
            }
        }
        if certain_absence && fingerprint.is_none() {
            evidence["order_never_sent"] = json!(true);
        }
        let identity_alarm =
            (evidence["identity_alarm"] == true && previous["identity_alarm"] != true).then(|| {
                json!({"provider_account":account,"operation":id,
                "external_id":evidence["provider_identifiers"][0]})
            });
        let alarm_id = id;
        // The window of a delivered server starts when its transaction was first read as ready.
        let window_start = evidence["ready_seen_at"]
            .as_str()
            .filter(|_| evidence["direct_absence"] == true)
            .unwrap_or(wait_ended);
        let (id, tenant, account, window_start) = (
            id.to_owned(),
            tenant.to_owned(),
            account.to_owned(),
            window_start.to_owned(),
        );
        let matched = if absent {
            None
        } else {
            machine["external_id"].as_str().map(str::to_owned)
        };
        let resolution = absent.then(|| Resolution {
            id: id.clone(),
            tenant: tenant.clone(),
            verb: "absent".into(),
            resolver: "engine".into(),
            automatic: true,
            evidence: evidence.clone(),
            machine: Value::Null,
            earliest_date: None,
            observed_at: read_at,
        });
        self.transaction(component, move |tx| {
            let matched = matched.clone();
            let (id, tenant, account, window_start, evidence, resolution) = (
                id.clone(),
                tenant.clone(),
                account.clone(),
                window_start.clone(),
                evidence.clone(),
                resolution.clone(),
            );
            Box::pin(async move {
                if let Some(r) = resolution {
                    if certain_absence {
                        tx.resolve(&r).await?;
                        return Ok(());
                    }
                    if resolve_past_window(tx, &account, &read_at, &window_start, &r)
                        .await?
                        .is_some()
                    {
                        return Ok(());
                    }
                }
                record_search(tx, &id, &tenant, &evidence).await?;
                if let Some(server) = matched {
                    // Only provider visibility belongs in the existing visibility measurement.
                    tx.record_visibility(&id, &read_at).await?;
                    tx.begin_installation(&id, &server, corroborated_transaction)
                        .await?;
                }
                Ok(())
            })
        })
        .await?;
        if let Some(details) = identity_alarm {
            crate::alarm::named_alarm(
                "engine",
                "provider_delivery_identity_mismatch",
                alarm_id,
                "Robot delivery does not establish ownership of the server",
                &details,
            );
        }
        Ok(())
    }

    /// PRV-32/STO-54: a restored history can lose the fingerprint write. A uniquely named
    /// registration and one matching auction product supply the correlator.
    async fn recover_delivery_key(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        account: &str,
        row: &Value,
    ) -> Result<(Option<String>, bool)> {
        let id = row["id"].as_str().context("operation")?;
        let tenant = row["tenant_id"].as_str().context("tenant")?;
        let offer = &row["request_summary"]["offer"]["offer_id"];
        let Ok(list) = self
            .reconciliation_call(
                component,
                d,
                descriptor,
                "/keys/list",
                &json!({"account":account,"operation":id}),
            )
            .await?
        else {
            return Ok((None, false));
        };
        let Some(keys) = list["keys"].as_array().filter(|_| list["complete"] == true) else {
            return Ok((None, false));
        };
        let mut named = keys.iter().filter(|key| key["operation"] == id);
        let Some(fingerprint) = named
            .next()
            .and_then(|key| key["fingerprint"].as_str())
            .filter(|_| named.next().is_none())
            .map(str::to_owned)
        else {
            return Ok((None, false));
        };
        match self.reconciliation_call(component, d, descriptor, "/search",
            &json!({"account":account,"operation":id,"channel":"server_market","correlator":fingerprint,"resolution":true})).await? {
            Ok(found) if offer.is_string() && found["product_id"] == *offer => {}
            Err(error) if error.0["details"]["reason"] == "duplicate_delivery_fingerprint" => return Ok((None, true)),
            _ => return Ok((None, false)),
        }
        self.transaction(component, |tx| {
            let (id, tenant, fingerprint) = (id.to_owned(), tenant.to_owned(), fingerprint.clone());
            Box::pin(async move {
                crate::ledger::serialize(tx, &[&tenant]).await?;
                let rows = tx.rows("UPDATE provisiond.operations SET correlator_kind='ssh_key_fingerprint',
                     correlator_value=$3,request_summary=jsonb_set(request_summary,'{correlator}',
                         jsonb_build_object('kind','ssh_key_fingerprint','value',$3::text,'channel','server_market')),
                     updated_at=clock_timestamp(),revision=revision+1
                     WHERE id=$1::text::uuid AND tenant_id=$2 AND kind='create' AND status='needs_reconciliation'
                       AND resolution IS NULL AND about_to_order_at IS NOT NULL AND correlator_value IS NULL
                     RETURNING id", &[&id,&tenant,&fingerprint]).await?;
                Ok(((!rows.is_empty()).then_some(fingerprint), false))
            })
        }).await
    }

    async fn reconcile_create(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        row: &Value,
    ) -> Result<()> {
        let id = row["id"].as_str().context("operation")?;
        let tenant = row["tenant_id"].as_str().context("tenant")?;
        let account = row["provider_account"].as_str().context("account")?;
        let wait_ended = row["wait_ended"].as_str().context("wait end")?;
        let wait = chrono::DateTime::parse_from_rfc3339(wait_ended)?;
        let read_at = chrono::Utc::now();
        let age = (read_at - wait.with_timezone(&chrono::Utc)).num_milliseconds();
        let negative = descriptor["negative_seconds"].as_i64().unwrap_or(60) * 1000;
        let visibility = row["effective_visibility_ms"]
            .as_i64()
            .context("visibility window")?;
        // PRV-36: no resolution read before the effective window from wait end.
        if age < visibility {
            return Ok(());
        }
        let capped = crate::terms::caps(descriptor)?.is_some();
        let mut resources = BTreeSet::new();
        let mut complete_matches = BTreeSet::new();
        let details = &row["error"]["details"];
        let previous = &details["reconciliation"];
        // D-151 departs from OPS-27 where an account has caps: the machine that the order's reply named is
        // read directly before an empty search ends the order, and another one is never attached for it.
        let ordered = details["provider_identifiers"]["order_reply"][0].as_str();
        let ordered = ordered
            .or_else(|| super::dispatch::external_id(&details["order"]))
            .filter(|_| capped);
        let mut charges = previous["charges_by_resource"]
            .as_object()
            .cloned()
            .unwrap_or_default();
        // Older evidence stored unbound flags. Only a single retained identity
        // can attribute those flags without guessing which resource was charged.
        if previous["charges_by_resource"].is_null()
            && let Some([identity]) = previous["provider_identifiers"]
                .as_array()
                .map(Vec::as_slice)
            && let Some(external) = identity.as_str().filter(|s| safe_identity(s))
        {
            retain_charges(&mut charges, external, previous);
        }
        let mut authoritative = row["correlator_kind"] == "operation_uuid"
            && row["correlator_value"].is_string()
            && descriptor["correlator"] == "operation_id";
        let order_channel = row["request_summary"]["correlator"]["channel"].as_str();
        let mut searched_channels = BTreeSet::new();
        let mut progress_channels = BTreeSet::new();
        // OPS-13/27: retained safe identities are evidence, separate from this
        // pass's authority/cardinality verdict. Partial rereads cannot erase them.
        let mut identifiers = BTreeSet::new();
        for prior in [
            &details["provider_identifiers"]["reconciliation"],
            &previous["provider_identifiers"],
        ] {
            if let Some(prior) = prior.as_array() {
                identifiers.extend(
                    prior
                        .iter()
                        .filter_map(Value::as_str)
                        .filter(|id| safe_identity(id))
                        .map(str::to_owned),
                );
            }
        }
        if authoritative {
            let channels = descriptor["ordering_channels"]
                .as_array()
                .context("ordering channels")?;
            // CNF-281: isolate a driver that declares both channels but searches only the first.
            let channel_limit = if crate::store::test_defect("w6_one_channel") {
                1
            } else {
                channels.len()
            };
            for declared in channels.iter().take(channel_limit) {
                let channel = &declared["name"];
                let channel_name = channel.as_str().context("ordering channel")?;
                let found=self.reconciliation_call(component, d, descriptor,"/search",&json!({"account":account,"operation":id,"correlator":row["correlator_value"],"channel":channel,"resolution":true})).await?;
                match found {
                    Ok(found) => {
                        searched_channels.insert(channel_name);
                        // OPS-27: isolate a search that treats a partial reply as authoritative.
                        let mut channel_authoritative = (found["authoritative"] == true
                            || crate::store::test_defect("w6_incomplete_complete"))
                            && found["resources"].is_array();
                        let mut channel_matches = Vec::new();
                        if found["in_progress"] == true {
                            progress_channels.insert(channel_name);
                        }
                        if let Some(list) = found["resources"].as_array() {
                            for resource in list {
                                if let Some(external) = resource["external_id"].as_str() {
                                    if safe_identity(external) {
                                        identifiers.insert(external.to_owned());
                                    }
                                    // OPS-29: local equality is required even when a driver
                                    // mistakenly returns a heuristic candidate.
                                    if (resource["correlator"] == row["correlator_value"]
                                        || crate::store::test_defect("w6_non_exact"))
                                        && resource["account"] == account
                                        && resource["channel"] == *channel
                                        && safe_identity(external)
                                    {
                                        channel_matches.push(external.to_owned());
                                        retain_charges(&mut charges, external, resource);
                                        resources.insert(external.to_owned());
                                    } else {
                                        channel_authoritative = false;
                                    }
                                } else {
                                    channel_authoritative = false;
                                }
                            }
                        }
                        if channel_authoritative {
                            complete_matches.extend(channel_matches);
                        }
                        authoritative &= channel_authoritative;
                    }
                    // PRV-41: a search the engine did not send is no evidence and covers no channel.
                    // What the channels before it answered is kept, as an incomplete search.
                    Err(error) if was_not_sent(&error) => {
                        if searched_channels.is_empty() {
                            return Ok(());
                        }
                        authoritative = false;
                        break;
                    }
                    Err(error) => {
                        authoritative = false;
                        component.trace(json!({"event":"resolution_read_refused","operation":id,"channel":channel,"kind":error.0["kind"]}));
                    }
                }
            }
        }
        // Where no list shows the named machine, it is read by that name. Found, it is a match like any
        // other. Without an answer the order is not resolved absent, so it keeps its place under the caps.
        let mut named = None;
        if resources.is_empty()
            && let Some(ordered) = ordered
        {
            let get =
                json!({"account":account,"operation":id,"external_id":ordered,"resolution":true});
            let read = self
                .reconciliation_call(component, d, descriptor, "/get", &get)
                .await?;
            let ours = |v: &Value| v["external_id"] == ordered && v["account"] == account;
            named = Some(match read {
                Ok(v) if v.is_null() || v["present"] == false && ours(&v) => "absent",
                Ok(v)
                    if v["present"] == true
                        && ours(&v)
                        && v["correlator"] == row["correlator_value"] =>
                {
                    identifiers.insert(ordered.to_owned());
                    complete_matches.insert(ordered.to_owned());
                    resources.insert(ordered.to_owned());
                    "present"
                }
                _ => "unproven",
            });
        }
        // CNF-281/PRV-38: a complete current listing may still omit the licensed channel.
        // OPS-27/33: coverage gates settlement without discarding positive evidence.
        let covered_order_channel =
            order_channel.is_some_and(|name| searched_channels.contains(name));
        let can_resolve = authoritative && covered_order_channel;
        let confirmed_duplicate = complete_matches.len() > 1;
        // OPS-33: a duplicate on other channels cannot retract in-progress evidence.
        let confirms_delivery =
            (can_resolve && !resources.is_empty()) || (authoritative && confirmed_duplicate);
        let mut unknown_progress_channel = false;
        if previous["in_progress"] == true {
            if let Some(channels) = previous["in_progress_channels"]
                .as_array()
                .filter(|channels| !channels.is_empty())
            {
                progress_channels.extend(
                    channels
                        .iter()
                        .filter_map(Value::as_str)
                        .filter(|name| !confirms_delivery || !searched_channels.contains(name)),
                );
            } else {
                // Older evidence gives no source channel. Without proven order
                // channel coverage it still protects the commitment.
                unknown_progress_channel = !(can_resolve && !resources.is_empty());
            }
        }
        let in_progress = unknown_progress_channel || !progress_channels.is_empty();
        let progress_evidence = if unknown_progress_channel {
            Value::Null
        } else {
            json!(progress_channels)
        };
        // OPS-27/33: one exact resource from an authoritative reply protects its
        // commitment while another channel is unanswered. An incomplete reply
        // can still report a competing identity, so count all exact resources here.
        let single_match = if confirmed_duplicate {
            false
        } else if can_resolve || complete_matches.len() == 1 && resources.len() == 1 {
            resources.len() == 1
        } else {
            previous["single_match"] == true
                || previous["authoritative"] == true && previous["matches"] == 1
        };
        if !self.reconciliation_read_boundary(component, id).await? {
            return Ok(());
        }
        // LDG-39/67: only a direct absence of this resource can book its retained charges.
        let charged = |field: &str| {
            resources.len() == 1
                && resources
                    .first()
                    .and_then(|external| charges.get(external))
                    .is_some_and(|r| r[field] == true)
        };
        let mut evidence = json!({"source":"all_channel_search","authoritative":can_resolve,"matches":resources.len(),"provider_identifiers":identifiers,"in_progress":in_progress,"in_progress_channels":progress_evidence,"single_match":single_match,
            "setup_fee_charged":charged("setup_fee_charged"),"first_unit_charged":charged("first_unit_charged")});
        if let Some(read) = named {
            evidence["ordered_resource"] = json!({"external_id":ordered,"direct_read":read});
        }
        if !charges.is_empty() {
            evidence["charges_by_resource"] = Value::Object(charges);
        }
        component.trace(json!({"event":"resolution_search","operation":id,"evidence":evidence}));
        let mut resolution = None;
        let another = resources
            .first()
            .is_some_and(|found| ordered.is_some_and(|ordered| ordered != found));
        if another {
            component.trace(json!({"event":"resolution_found_another_resource","operation":id}));
        } else if can_resolve && resources.len() == 1 && !in_progress {
            let external = resources.first().context("matched resource")?;
            if let Ok(machine)=self.reconciliation_call(component, d, descriptor,"/get",&json!({"account":account,"operation":id,"external_id":external,"resolution":true})).await? {
                let observed_at=chrono::Utc::now();
                if machine["present"]==true && machine["external_id"]==*external && machine["account"]==account && (machine["correlator"]==row["correlator_value"] || crate::store::test_defect("w6_non_exact")) {
                    let date=self.reconciliation_call(component, d, descriptor,"/constraints",&json!({"account":account,"operation":id,"external_id":external,"resolution":true})).await?.ok().and_then(|v|v["earliest_cancellation_date"].as_str().map(str::to_owned));
                    resolution=Some(Resolution{id:id.into(),tenant:tenant.into(),verb:"observed".into(),resolver:"engine".into(),automatic:true,evidence:evidence.clone(),machine,earliest_date:date,observed_at});
                } else if machine.is_null() || machine["present"]==false && machine["external_id"]==*external && machine["account"]==account {
                    resolution=Some(Resolution{id:id.into(),tenant:tenant.into(),verb:"absent".into(),resolver:"engine".into(),automatic:true,evidence:json!({"search":evidence,"direct_absence":true,"setup_fee_charged":evidence["setup_fee_charged"],"first_unit_charged":evidence["first_unit_charged"]}),machine:Value::Null,earliest_date:None,observed_at});
                }
            }
        } else if can_resolve
            && resources.is_empty()
            && !in_progress
            && age >= negative
            && named.is_none_or(|read| read == "absent")
        {
            resolution = Some(Resolution {
                id: id.into(),
                tenant: tenant.into(),
                verb: "absent".into(),
                resolver: "engine".into(),
                automatic: true,
                evidence: evidence.clone(),
                machine: Value::Null,
                earliest_date: None,
                observed_at: chrono::Utc::now(),
            });
        }
        let id = id.to_owned();
        let tenant = tenant.to_owned();
        if let Some(resolution) = resolution {
            let operation = resolution.id.clone();
            let verb = resolution.verb.clone();
            let (account, wait_ended) = (account.to_owned(), wait_ended.to_owned());
            let kept = deferred_evidence(previous, &evidence);
            let affected = self
                .transaction(component, move |tx| {
                    let (r, account, wait_ended) =
                        (resolution.clone(), account.clone(), wait_ended.clone());
                    let (id, tenant, kept) = (id.clone(), tenant.clone(), kept.clone());
                    Box::pin(async move {
                        let affected =
                            resolve_past_window(tx, &account, &read_at, &wait_ended, &r).await?;
                        if affected.is_none() {
                            record_search(tx, &id, &tenant, &kept).await?;
                        }
                        Ok(affected)
                    })
                })
                .await?;
            component.trace(json!({"event":"resolution_recorded","operation":operation,"resolution":verb,"affected":affected.unwrap_or(false),"deferred":affected.is_none()}));
        } else {
            // Positive, in-progress evidence is never a negative timeout.
            self.transaction(component, move |tx| {
                let (id, tenant, evidence) = (id.clone(), tenant.clone(), evidence.clone());
                Box::pin(async move { record_search(tx, &id, &tenant, &evidence).await })
            })
            .await?;
        }
        Ok(())
    }
}
fn safe_identity(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-:".contains(&b))
}
