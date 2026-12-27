//! OPS-15/16/21/47/49/50: prototype startup, claims and bounded shielded records.
//! Independent create/delete dispatch and non-mutating evidence reconciliation.
// Each wrapper copies an unboxed future, and a debug pay-first dispatch overflows its thread that way.
#![warn(clippy::large_futures)]
mod account;
mod alarms;
mod attach;
mod credentials;
mod deletion;
mod dispatch;
mod enqueue;
mod episodes;
mod keys;
mod listing;
mod metering;
mod pay_first;
mod provider;
mod queue;
mod rates;
mod reconciliation;
pub mod recovery;
mod resolution;
mod settings;
mod startup;
mod subjects;
use crate::store::{CommitOutcome, Component, EngineDatabase, FatalEngine, Store, Transaction};
use anyhow::{Context, Result, ensure};
use futures_util::future::BoxFuture;
pub use queue::{Claim, CreateRequest};
#[cfg(feature = "store-test-hooks")]
pub use queue::{test_claim, test_step};
pub use resolution::Resolution;
use serde_json::{Value, json};
pub use settings::{EngineSettings, local_engine_settings};
use std::{
    collections::BTreeMap,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

#[derive(Clone, Debug)]
pub enum Outcome {
    DeleteGone {
        observed_at: chrono::DateTime<chrono::Utc>,
    },
    DeleteFailure {
        error: Value,
    },
    VerifiedCreateDetails {
        external_id: String,
        earliest_date: Option<String>,
        machine: Value,
        observed_at: chrono::DateTime<chrono::Utc>,
    },
    VerifiedCreate {
        external_id: String,
        earliest_date: Option<String>,
    },
    PayFirstCreate {
        machine: Value,
        observed_at: chrono::DateTime<chrono::Utc>,
    },
    Settled {
        status: String,
        result: Value,
        error: Value,
    },
}
impl Outcome {
    /// The machine that the provider made, if this outcome holds one that is safe to show.
    fn external_id(&self) -> Option<&str> {
        match self {
            Self::VerifiedCreateDetails { machine, .. } | Self::PayFirstCreate { machine, .. } => {
                dispatch::external_id(machine)
            }
            _ => None,
        }
    }
}
struct RecordState {
    deadline: Option<Instant>,
    result: Option<std::result::Result<bool, String>>,
    slot: Option<Arc<tokio::sync::OwnedSemaphorePermit>>,
}
struct Record {
    state: Mutex<RecordState>,
}
#[derive(Default)]
struct Execution {
    stopped: AtomicBool,
    done: AtomicBool,
    dispatched: AtomicBool,
    evidence: Mutex<MutationEvidence>,
    /// LDG-74: a delete's own reading. The worker keeps this execution until its settlement commits.
    exit_read: std::sync::OnceLock<Arc<metering::ExitRead>>,
}

/// OPS-13/21, WIR-9a. This copy belongs to one execution and survives a
/// cancelled body read or an interrupted write of the corresponding step.
#[derive(Clone, Default)]
struct MutationEvidence {
    accepted: bool,
    order: Option<Value>,
    key: Option<String>,
    fingerprint: Option<String>,
}

impl MutationEvidence {
    fn add_to(&self, details: &mut Value) {
        if self.accepted {
            details["accepted"] = json!(true);
        }
        if let Some(order) = &self.order {
            details["order"] = order.clone();
        }
        if let Some(key) = &self.key {
            details["temporary_key_ids"] = json!([key]);
        }
        if let Some(fingerprint) = &self.fingerprint {
            details["key_fingerprint"] = json!(fingerprint);
        }
    }
}
#[derive(Debug)]
struct ExecutionStopped;
impl std::fmt::Display for ExecutionStopped {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("execution stopped before continuation")
    }
}
impl std::error::Error for ExecutionStopped {}
struct Worker {
    slot: Arc<tokio::sync::OwnedSemaphorePermit>,
    claim: Claim,
    component: Component,
    // OPS-6/21: execution and record retain this claim's result across replacement.
    outcome: Arc<Mutex<Option<Outcome>>>,
    record: Option<Arc<Record>>,
    execution: Option<Arc<Execution>>,
}
pub struct Engine {
    database: EngineDatabase,
    process: Arc<crate::store::Process>,
    workers: Mutex<BTreeMap<String, Worker>>,
    startup: Arc<Mutex<startup::Startup>>,
    // OPS-21: active observation belongs to a claim, independently of the
    // current operation-id worker. Entries end with their terminal result.
    records: Mutex<BTreeMap<(String, i64), Arc<Record>>>,
    worker_slots: Arc<tokio::sync::Semaphore>,
    /// LDG-38/74: the reads the meter must not charge past.
    exit_reads: Mutex<Vec<std::sync::Weak<metering::ExitRead>>>,
    lock_observation: tokio::sync::Mutex<()>,
    /// D-137: the subjects that a loop passed over and that have not worked since.
    skipped: Mutex<std::collections::BTreeSet<String>>,
    #[cfg(feature = "store-test-hooks")]
    test_hold: AtomicBool,
    retry_bound: Duration,
    stop_bound: Duration,
}
impl Engine {
    pub async fn start(
        store: Store,
        process: Arc<crate::store::Process>,
        wait_ms: u32,
        retry_bound: Duration,
        stop_bound: Duration,
    ) -> Result<Arc<Self>> {
        ensure!(
            !retry_bound.is_zero() && !stop_bound.is_zero(),
            "retry and stop bounds must be positive"
        );
        let database = EngineDatabase::start_with_retry_bound(store, wait_ms, retry_bound).await?;
        let worker_slots = Arc::new(tokio::sync::Semaphore::new(database.worker_limit()));
        let engine = Arc::new(Self {
            database,
            process,
            workers: Mutex::new(BTreeMap::new()),
            startup: Arc::default(),
            records: Mutex::new(BTreeMap::new()),
            worker_slots,
            exit_reads: Mutex::default(),
            lock_observation: tokio::sync::Mutex::new(()),
            skipped: Mutex::default(),
            #[cfg(feature = "store-test-hooks")]
            test_hold: AtomicBool::new(true),
            retry_bound,
            stop_bound,
        });
        engine.restart_pass().await?;
        engine.recovery_quarantine().await?;
        engine.load_skipped().await?;
        Ok(engine)
    }
    // Concrete acceptance windows only; absent from default builds.
    async fn test_boundary(&self, name: &str) {
        #[cfg(feature = "store-test-hooks")]
        if std::env::var("STORE_TEST_BOUNDARY").as_deref() == Ok(name) {
            self.component()
                .trace(json!({"event":"execution_boundary_held","boundary":name}));
            while self.test_hold.load(Ordering::Acquire) {
                tokio::time::sleep(Duration::from_millis(1)).await;
            }
        }
        let _ = name;
    }
    /// STO-52 fixture: contend through the same enqueue transaction as attachments.
    #[cfg(feature = "store-test-hooks")]
    pub async fn test_join_cleanup(&self, machine: &str, reason: &str) -> Result<String> {
        let machine = machine.to_owned();
        let reason = reason.to_owned();
        self.transaction(&self.component(), move |tx| {
            let machine = machine.clone();
            let reason = reason.clone();
            Box::pin(async move {
                let tenant: String = tx
                    .rows(
                        "SELECT tenant_id FROM provisiond.machines WHERE id=$1::text::uuid",
                        &[&machine],
                    )
                    .await?
                    .first()
                    .context("cleanup fixture machine")?
                    .get(0);
                crate::ledger::serialize(tx, &[&tenant]).await?;
                tx.enqueue_cleanup(&machine, &reason).await
            })
        })
        .await
    }
    /// LDG-33 fixture: re-derive one machine's runway as OPS-41's worker does.
    #[cfg(feature = "store-test-hooks")]
    pub async fn test_derive_runway(&self, machine: &str) -> Result<Option<bool>> {
        let machine = machine.to_owned();
        self.transaction(&self.component(), move |tx| {
            let machine = machine.clone();
            Box::pin(async move { tx.derive_runway(&machine).await })
        })
        .await
    }
    #[cfg(feature = "store-test-hooks")]
    pub fn test_owners(&self) -> Value {
        json!({"workers":self.workers.lock().expect("workers").len(),"available_slots":self.worker_slots.available_permits()})
    }
    /// D-94: the engine's reserved periodic write checkouts that no periodic component holds now.
    #[cfg(feature = "store-test-hooks")]
    pub fn test_periodic_free(&self) -> usize {
        self.database.test_periodic_free()
    }
    #[cfg(feature = "store-test-hooks")]
    pub fn test_record(&self, id: &str) -> Value {
        let workers = self.workers.lock().expect("workers");
        let record = workers.get(id).and_then(|w| w.record.as_ref());
        record.map_or(Value::Null, |record| {
            let state = record.state.lock().expect("record");
            json!({"identity":format!("{:p}", Arc::as_ptr(record)),"deadline":state.deadline.map(|d|format!("{d:?}")),"result":state.result.as_ref().map(|r| match r { Ok(affected) => json!({"affected":affected}), Err(error) => json!({"error":error}) })})
        })
    }
    #[cfg(feature = "store-test-hooks")]
    pub fn test_new_work(&self) -> Result<()> {
        self.database.ensure_new_work()
    }
    #[cfg(feature = "store-test-hooks")]
    pub fn test_release(&self) {
        self.test_hold.store(false, Ordering::Release);
    }
    pub fn component(&self) -> Component {
        self.database.component()
    }
    pub fn generation(&self) -> &str {
        self.database.generation()
    }
    pub fn lock_pid(&self) -> i32 {
        self.database.lock_pid()
    }
    fn fatal<T>(&self, reason: &'static str) -> Result<T> {
        self.fatal_with_error(reason, None)
    }
    // STO-55: retry exhaustion must retain the last database refusal in the journal.
    fn fatal_with_error<T>(
        &self,
        reason: &'static str,
        error: Option<&anyhow::Error>,
    ) -> Result<T> {
        let diagnostic = match error {
            Some(error) => format!("{reason}: {error:#}"),
            None => reason.to_owned(),
        };
        crate::alarm::alarm(
            "engine",
            &diagnostic,
            if reason.contains("retry exhausted") {
                self.retry_bound.as_millis() as u64
            } else {
                0
            },
        );
        self.database.fatal(&diagnostic);
        Err(anyhow::Error::new(FatalEngine(reason)).context(diagnostic))
    }
    pub fn is_fatal(&self) -> bool {
        self.database.is_fatal()
    }
    pub fn later_stop(&self) -> Result<()> {
        self.fatal("later stop: exit without repeating pending records")
    }
    /// OPS-49/STO-55: post-admission startup checkout/check failures use the
    /// existing budget. A failed begin has sent no business statement or COMMIT.
    async fn begin_startup(&self, component: &Component) -> Result<Transaction> {
        let started = Instant::now();
        loop {
            match component.begin().await {
                Ok(tx) => return Ok(tx),
                Err(error) => {
                    if error.downcast_ref::<FatalEngine>().is_some() {
                        return Err(error);
                    }
                    if started.elapsed() >= self.retry_bound {
                        return self.fatal_with_error(
                            "startup store retry exhausted before business transaction",
                            Some(&error),
                        );
                    }
                    component.trace(json!({"event":"startup_checkout_retry","spent_ms":started.elapsed().as_millis()}));
                    tokio::time::sleep(Duration::from_millis(10)).await;
                    if started.elapsed() >= self.retry_bound {
                        return self.fatal_with_error(
                            "startup store retry exhausted before business transaction",
                            Some(&error),
                        );
                    }
                }
            }
        }
    }
    /// OPS-49: a complete read-only transaction, no external I/O to repeat.
    pub(super) async fn configuration(&self) -> Result<Value> {
        self.transaction(&self.component(), |tx| Box::pin(async move {
            let rows = tx.rows("SELECT COALESCE(jsonb_object_agg(account,descriptor),'{}'::jsonb)::text FROM provisiond.provider_accounts", &[]).await?;
            Ok(serde_json::from_str(&rows[0].get::<_,String>(0))?)
        })).await
    }
    /// OPS-49 excludes COMMIT's standby wait; elapsed precommit work is charged
    /// separately. Constraint errors return to the caller, serialization retries
    /// immediately, lock/connection/check errors consume one monotonic budget.
    async fn transaction<T: Send>(
        &self,
        component: &Component,
        mut operation: impl for<'a> FnMut(&'a mut Transaction) -> BoxFuture<'a, Result<T>> + Send,
    ) -> Result<T> {
        self.transaction_stoppable(component, &mut operation, None, None)
            .await
    }
    async fn transaction_record<T: Send>(
        &self,
        component: &Component,
        record: &Record,
        mut operation: impl for<'a> FnMut(&'a mut Transaction) -> BoxFuture<'a, Result<T>> + Send,
    ) -> Result<T> {
        self.transaction_stoppable(component, &mut operation, None, Some(record))
            .await
    }
    async fn transaction_stoppable<T: Send>(
        &self,
        component: &Component,
        operation: &mut (impl for<'a> FnMut(&'a mut Transaction) -> BoxFuture<'a, Result<T>> + Send),
        stop: Option<&AtomicBool>,
        record: Option<&Record>,
    ) -> Result<T> {
        let check_stop = || -> Result<()> {
            let expired = record.is_some_and(|r| {
                r.state
                    .lock()
                    .expect("record")
                    .deadline
                    .is_some_and(|d| Instant::now() >= d)
            });
            if expired && !crate::store::test_defect("deadline") {
                self.exit_unlanded();
            }
            if stop.is_some_and(|s| s.load(Ordering::Acquire))
                && !crate::store::test_defect("licensing_stop")
            {
                return Err(ExecutionStopped.into());
            }
            Ok(())
        };
        // Outside the retry budget, which measures the store and not the other loops.
        let _turn = component.turn().await;
        let mut spent = Duration::ZERO;
        let mut last_error = None;
        loop {
            check_stop()?;
            if spent >= self.retry_bound {
                return self.fatal_with_error(
                    "store retry exhausted; outcome retained until process exit",
                    last_error.as_ref(),
                );
            }
            let started = Instant::now();
            let mut transaction_id = None;
            // Only the operation can meet a subject's data. Everything before it is the store.
            let mut operating = false;
            let attempt = async {
                let mut tx = component.begin().await?;
                transaction_id = Some(tx.identity());
                check_stop()?;
                operating = true;
                let value = match operation(&mut tx).await {
                    Ok(value) => value,
                    Err(error) => {
                        // OPS-49: end the failed transaction and release its
                        // checkout/component before deciding any backoff.
                        let _ = tx.rollback().await;
                        return Err(error);
                    }
                };
                anyhow::Ok((value, tx))
            }
            .await;
            let mut serialization = false;
            match attempt {
                Ok((value, tx)) => {
                    check_stop()?;
                    // OPS-49: without its outcome a COMMIT may have landed. No caller may go on.
                    let unknown =
                        FatalEngine("commit outcome unknown; exit without classification");
                    let (outcome, standby_wait) =
                        async { component.commit(tx)?.wait_accounted().await }
                            .await
                            .context(unknown)?;
                    if !matches!(&outcome,CommitOutcome::Rejected{reason} if reason.contains("40001"))
                    {
                        spent += started.elapsed().saturating_sub(standby_wait);
                    }
                    check_stop()?;
                    match outcome {
                        CommitOutcome::Acknowledged => return Ok(value),
                        CommitOutcome::Rejected { reason } if reason.contains("40001") => {
                            serialization = true
                        }
                        CommitOutcome::Rejected { reason } if reason.contains("23") => {
                            anyhow::bail!("constraint rejected: {reason}")
                        }
                        _ => {}
                    }
                }
                Err(error) => {
                    if error.downcast_ref::<FatalEngine>().is_some()
                        || error.downcast_ref::<crate::wire::Error>().is_some()
                    {
                        return Err(error);
                    }
                    // A repeat would meet the same data. The caller decides what it means.
                    if operating && !subjects::store_fault(&error) {
                        return Err(error);
                    }
                    serialization = crate::store::sqlstate(&error) == Some("40001");
                    if !serialization {
                        spent += started.elapsed();
                    }
                    last_error = Some(error);
                }
            }
            check_stop()?;
            if spent >= self.retry_bound {
                return self.fatal_with_error(
                    "store retry exhausted; outcome retained until process exit",
                    last_error.as_ref(),
                );
            }
            component.trace(json!({"event":"whole_transaction_retry","transaction":transaction_id,"spent_ms":spent.as_millis(),"serialization":serialization,"external_call_repeated":false}));
            if stop.is_some() {
                self.test_boundary("licensing_retry").await;
            }
            if !serialization {
                let backoff = Instant::now();
                tokio::time::sleep(Duration::from_millis(10)).await;
                spent += backoff.elapsed();
            }
        }
    }
    /// OPS-15/16: bounded discovery batches commit before per-row serialized writes.
    async fn restart_pass(&self) -> Result<()> {
        let component = self.component();
        let mut count = 0;
        // STO-10, CNF-58: no loop below reads such a row as any of the five, so the start says it.
        let mut tx = self.begin_startup(&component).await?;
        let odd=tx.rows("SELECT id::text FROM provisiond.operations WHERE status NOT IN ('queued','running','succeeded','failed','needs_reconciliation') LIMIT 1",&[]).await?;
        tx.rollback().await?;
        if let Some(row) = odd.first() {
            anyhow::bail!(
                "unrecognized status of operation {}",
                row.get::<_, String>(0)
            );
        }
        loop {
            let mut tx = self.begin_startup(&component).await?;
            let recovering = !tx
                .rows(
                    "SELECT id FROM provisiond.recovery_incidents WHERE closed_at IS NULL",
                    &[],
                )
                .await?
                .is_empty();
            let rows=tx.rows("SELECT id::text,tenant_id FROM provisiond.operations WHERE status='running' ORDER BY id LIMIT 32",&[]).await?;
            if crate::store::test_defect("w6_skip_startup") && !tx.rows("SELECT id FROM provisiond.recovery_incidents WHERE closed_at IS NOT NULL LIMIT 1",&[]).await?.is_empty() {
                tx.rollback().await?;
                component.trace(json!({"event":"defect_running_pass_skipped","closed_marker":true}));
                component.trace(json!({"event":"restart_pass_complete","running_found":0}));
                return Ok(());
            }
            ensure!(
                component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
                "startup discovery unacknowledged"
            );
            if rows.is_empty() {
                break;
            }
            for row in rows {
                let id: String = row.get(0);
                let tenant: String = row.get(1);
                let mut tx = self.begin_startup(&component).await?;
                crate::ledger::serialize(&mut tx, &[&tenant]).await?;
                // OPS-15: the about-to-order predicate is inside the guarded write.
                // WIR-9/10b: generated errors carry the complete inner object;
                // OPS-16 preserves an existing error and its evidence verbatim.
                // OPS-15/STO-54: a parent mutates no provider. Keep its queue
                // state and durable operator hold separate from uncertainty.
                let mut rows=tx.rows("UPDATE provisiond.operations SET status='queued',yielded_at=NULL,revision=revision+1,updated_at=transaction_timestamp() WHERE id=$1::text::uuid AND status='running' AND kind='suspend_tenant' RETURNING kind,status,commitment_id::text", &[&id]).await?;
                if !rows.is_empty() && recovering {
                    tx.rows("INSERT INTO provisiond.recovery_waiting_parents(incident_id,operation_id) SELECT r.id,$1::text::uuid FROM provisiond.recovery_incidents r WHERE r.closed_at IS NULL AND (r.grace_ends_at IS NULL OR r.grace_ends_at>transaction_timestamp() OR EXISTS(SELECT 1 FROM provisiond.recovery_waiting_parents p WHERE p.incident_id=r.id AND p.disposition IS NULL)) ON CONFLICT DO NOTHING RETURNING operation_id", &[&id]).await?;
                }
                if rows.is_empty() {
                    rows=tx.rows("UPDATE provisiond.operations SET status='failed',error=COALESCE(error,jsonb_build_object('kind','internal','message','interrupted by ordinary restart','retryable',true,'details','{}'::jsonb)),request=NULL,revision=revision+1,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND status='running' AND kind='create' AND about_to_order_at IS NULL AND NOT $2 RETURNING kind,status,commitment_id::text",&[&id,&recovering]).await?;
                }
                if rows.is_empty() {
                    // WIR-9b/API-51: unresolved mutations cannot safely be repeated;
                    // the read-only refresh exception retains retryable advice.
                    // OPS-33: startup is a conservative upper bound on when the
                    // interrupted wait ended. Persist it once, before evidence
                    // writes can move updated_at or a later restart can renew it.
                    rows=tx.rows("UPDATE provisiond.operations SET status=CASE WHEN kind='refresh' THEN 'failed' ELSE 'needs_reconciliation' END,error=COALESCE(error,jsonb_build_object('kind','internal','message','interrupted by ordinary restart','retryable',kind='refresh','details','{}'::jsonb)),mutation_wait_ended_at=COALESCE(mutation_wait_ended_at,clock_timestamp()),request=NULL,revision=revision+1,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND status='running' RETURNING kind,status,commitment_id::text",&[&id]).await?;
                }
                if let Some(row) = rows.first() {
                    if row.get::<_, String>(0) == "create" && row.get::<_, String>(1) == "failed" {
                        tx.release_create(&id, row.get::<_, Option<String>>(2).as_deref())
                            .await?;
                    }
                    if row.get::<_, String>(0) == "delete" {
                        // OPS-48: classification and current open episode state
                        // commit together; the actual fence remains unchanged.
                        tx.delete_episode_state(&id, &row.get::<_, String>(1), None)
                            .await?;
                    }
                    count += 1;
                }
                ensure!(
                    component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
                    "startup row unacknowledged"
                );
            }
        }
        component.trace(json!({"event":"restart_pass_complete","running_found":count}));
        Ok(())
    }
    /// STO-54(2), STO-3: marked quarantine never reclassifies newly admitted
    /// queued work. The ordinary running pass above still runs on every startup.
    async fn recovery_quarantine(&self) -> Result<()> {
        let component = self.component();
        let mut tx = self.begin_startup(&component).await?;
        crate::store::incident::lock(&mut tx).await?;
        let incident = tx.rows("SELECT id::text,steps_completed FROM provisiond.recovery_incidents WHERE closed_at IS NULL FOR UPDATE", &[]).await?;
        if let Some(row) = incident.first() {
            let id: String = row.get(0);
            if row.get::<_, i32>(1) < 2 {
                // No money is released: surviving rows may already have acted.
                let quarantined = tx.rows("UPDATE provisiond.operations SET status='needs_reconciliation',request=NULL,error=COALESCE(error,jsonb_build_object('kind','internal','message','quarantined by recovery incident','retryable',false,'details',jsonb_build_object('incident_id',$1::text))),mutation_wait_ended_at=COALESCE(mutation_wait_ended_at,transaction_timestamp()),revision=revision+1,updated_at=transaction_timestamp() WHERE status='queued' AND kind IN ('create','install','rescue_inventory') RETURNING id", &[&id]).await?;
                tx.rows("INSERT INTO provisiond.recovery_waiting_parents(incident_id,operation_id) SELECT $1::text::uuid,id FROM provisiond.operations WHERE kind='suspend_tenant' AND status IN ('queued','running','needs_reconciliation') ON CONFLICT DO NOTHING RETURNING operation_id", &[&id]).await?;
                tx.rows("UPDATE provisiond.recovery_incidents SET steps_completed=2 WHERE id=$1::text::uuid AND steps_completed=1 RETURNING id", &[&id]).await?;
                component.trace(json!({"event":"recovery_quarantine_prepared","incident":id,"queued_found":quarantined.len()}));
            }
        }
        ensure!(
            component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
            "recovery quarantine unacknowledged; no claims"
        );
        // STO-54(2): preparation and a visible primary row do not establish
        // synchronous acknowledgment. Publish this boundary only after COMMIT.
        if let Some(row) = incident.first() {
            component.trace(json!({"event":"recovery_step_acknowledged","incident":row.get::<_,String>(0),"step":2}));
        }
        Ok(())
    }
    pub async fn claim(self: &Arc<Self>) -> Result<Option<Claim>> {
        ensure!(
            self.database.lock_loss_state().is_none(),
            "engine stopping: no claims or periodic passes"
        );
        self.observe_lock().await?;
        // STO-55: claim callers reserve capacity before any await on a checkout.
        // Retain it through execution and recording, including sent COMMIT waits.
        let slot = self
            .worker_slots
            .clone()
            .try_acquire_owned()
            .context("all configured workers occupied")?;
        self.database.ensure_new_work()?;
        let component = self.component();
        if crate::store::test_defect("claim_cancel") {
            return self.claim_owned(component, slot).await;
        }
        let engine = self.clone();
        let (sender, receiver) = tokio::sync::oneshot::channel();
        self.process.submit(async move {
            let result = engine.claim_owned(component, slot).await;
            // A missing caller leaves the registered worker and its capacity owned.
            if sender.send(result).is_err() && engine.is_fatal() {
                engine.process.exit(71);
            }
        })?;
        receiver.await.context("claim owner disappeared")?
    }
    async fn claim_owned(
        self: &Arc<Self>,
        component: Component,
        slot: tokio::sync::OwnedSemaphorePermit,
    ) -> Result<Option<Claim>> {
        // Ordinary pre-COMMIT failures consume OPS-49's whole-transaction budget.
        // Once a claim might have committed, a lost reply is fatal, never retried.
        let mut spent = Duration::ZERO;
        let mut last_error = None;
        let claim = loop {
            if spent >= self.retry_bound {
                return self.fatal_with_error(
                    "claim store retry exhausted before dispatch",
                    last_error.as_ref(),
                );
            }
            self.test_boundary("claim_attempt").await;
            self.database.ensure_new_work()?;
            #[cfg(feature = "store-test-hooks")]
            {
                // OPS-47: order the attempt trace against startup lock loss.
                let loss = self.database.lock_loss_state();
                ensure!(
                    loss.is_none(),
                    "engine stopping: no claims or periodic passes"
                );
                component.trace(json!({"event":"claim_attempt_started"}));
            }
            let started = Instant::now();
            // OPS-15: a create waits for its account's first complete pass; nothing waits behind it.
            let creates = self.claimable_creates();
            let attempt = async {
                let mut tx = component.begin_new_work().await?;
                let claim = tx.claim(creates.as_deref()).await?;
                anyhow::Ok((tx, claim))
            }
            .await;
            match attempt {
                Ok((tx, claim)) => {
                    match component.commit(tx)?.wait().await? {
                        CommitOutcome::Acknowledged => break claim,
                        CommitOutcome::Rejected { reason } if reason.contains("40001") => continue,
                        // No COMMIT was sent, so none of this interval is a
                        // standby wait. Include owner queueing and delivery too.
                        CommitOutcome::NotDispatched { .. } => spent += started.elapsed(),
                        _ => {
                            return self.fatal(
                                "claim acknowledgment lost or rejected; no blind claim retry",
                            );
                        }
                    }
                }
                Err(error) => {
                    if self.database.lock_loss_state().is_some()
                        || error.downcast_ref::<FatalEngine>().is_some()
                    {
                        return Err(error);
                    }
                    let code = crate::store::sqlstate(&error);
                    if code == Some("40001") {
                        continue;
                    }
                    if code.is_some_and(|c| c.starts_with("23")) {
                        return Err(error);
                    }
                    spent += started.elapsed();
                    last_error = Some(error);
                }
            }
            if spent >= self.retry_bound {
                return self.fatal_with_error(
                    "claim store retry exhausted before dispatch",
                    last_error.as_ref(),
                );
            }
            component.trace(json!({"event":"claim_precommit_retry","spent_ms":spent.as_millis()}));
            let backoff = Instant::now();
            tokio::time::sleep(Duration::from_millis(10)).await;
            spent += backoff.elapsed();
        };
        self.test_boundary("claim_registration").await;
        if let Some(c) = &claim {
            self.workers.lock().expect("workers").insert(
                c.id.clone(),
                Worker {
                    slot: Arc::new(slot),
                    claim: c.clone(),
                    component: component.clone(),
                    outcome: Arc::new(Mutex::new(None)),
                    record: None,
                    execution: None,
                },
            );
        }
        if let Some(c) = &claim {
            component.trace(json!({"event":"claim_registered","operation":c.id,"number":c.number}));
            // OPS-47/21: a transaction dispatched before loss may finish after
            // fan-out took its snapshot. Give its worker the original loss bound.
            let loss = *self.database.lock_loss_state();
            if let Some(stopped_at) = loss {
                self.register_stop(&c.id, true, stopped_at)?;
            }
        }
        Ok(claim)
    }
    /// Cancellable simulator entry using the worker's own component ownership.
    pub async fn execute_simulator(
        self: &Arc<Self>,
        id: &str,
        outcome: Option<Outcome>,
    ) -> Result<()> {
        self.observe_lock().await?;
        self.database.ensure_new_work()?;
        let execution = Arc::new(Execution::default());
        let (claim, component, returned_outcome) = {
            let mut workers = self.workers.lock().expect("workers");
            let w = workers.get_mut(id).context("worker not found")?;
            ensure!(
                w.execution.is_none() && w.record.is_none(),
                "worker already executing or recording"
            );
            ensure!(
                w.claim.kind == "create",
                "provider execution for this operation kind is not implemented; only create simulator execution is supported"
            );
            w.execution = Some(execution.clone());
            (w.claim.clone(), w.component.clone(), w.outcome.clone())
        };
        let engine = self.clone();
        let id = id.to_owned();
        self.process.submit(async move {
            let result = async {
                let c = claim.clone();
                engine
                    .transaction_stoppable(
                        &component,
                        &mut move |tx| {
                            let c = c.clone();
                            Box::pin(async move {
                                ensure!(
                                    tx.license_create(&c).await?,
                                    "create dispatch guard refused"
                                );
                                Ok(())
                            })
                        },
                        Some(&execution.stopped),
                        None,
                    )
                    .await?;
                engine.test_boundary("licensed_entry").await;
                // OPS-21: stop registration and actual step-9 entry arbitrate on
                // the same lock. A timestamp is not a live worker's position.
                let call = {
                    let workers = engine.workers.lock().expect("workers");
                    let worker = workers.get(&id).context("worker not found")?;
                    if execution.stopped.load(Ordering::Acquire)
                        && !crate::store::test_defect("licensing_stop")
                    {
                        return Err(ExecutionStopped.into());
                    }
                    ensure!(
                        worker.claim.number == claim.number
                            && worker.execution.as_ref().is_some_and(|e| Arc::ptr_eq(e, &execution)),
                        "execution replaced before provider entry"
                    );
                    let call = component.external(crate::store::ExternalKind::Provider)?;
                    execution.dispatched.store(true, Ordering::Release);
                    component.trace(
                        json!({"event":"simulator_accepted","operation":id,"claim_number":claim.number,"simulator":true}),
                    );
                    call
                };
                let returned = if let Some(outcome) = outcome {
                    // The simulated verified result is already in hand. Stops
                    // after this boundary cannot replace it with a cut-off.
                    engine.test_boundary("outcome_publication").await;
                    Some(outcome)
                } else {
                    while !execution.stopped.load(Ordering::Acquire) {
                        tokio::time::sleep(Duration::from_millis(1)).await;
                    }
                    None
                };
                drop(call);
                anyhow::Ok(returned)
            }
            .await;
            match result {
                Ok(Some(outcome)) => {
                    if crate::store::test_defect("replacement_outcome") {
                        // Restore the operation-only publication defect for the control.
                        if let Some(w) = engine.workers.lock().expect("workers").get(&id) {
                            *w.outcome.lock().expect("outcome") = Some(outcome);
                        }
                    } else {
                        *returned_outcome.lock().expect("outcome") = Some(outcome);
                    }
                    component.trace(json!({"event":"execute_returned","operation":id,"claim_number":claim.number}));
                }
                Err(error) if error.downcast_ref::<ExecutionStopped>().is_none() => {
                    engine.database.fatal(&format!(
                        "execution failed without an outcome for {id}: {error:#}"
                    ));
                }
                _ => {}
            }
            execution.done.store(true, Ordering::Release);
        })?;
        Ok(())
    }
    pub fn outcome(&self, claim: &Claim, outcome: Outcome) -> Result<()> {
        let workers = self.workers.lock().expect("workers");
        let worker = workers.get(&claim.id).context("worker not found")?;
        ensure!(worker.claim.number == claim.number, "worker claim replaced");
        ensure!(worker.record.is_none(), "execute already stopped");
        ensure!(worker.execution.is_none(), "worker already executing");
        *worker.outcome.lock().expect("outcome") = Some(outcome);
        Ok(())
    }
    pub async fn settle(self: &Arc<Self>, c: &Claim, outcome: &Outcome) -> Result<bool> {
        if self
            .workers
            .lock()
            .expect("workers")
            .get(&c.id)
            .is_some_and(|w| w.claim.number == c.number)
        {
            self.outcome(c, outcome.clone())?;
            let record = self.begin_settlement(&c.id, Some(c.number))?;
            loop {
                let result = record.state.lock().expect("record").result.clone();
                if let Some(result) = result {
                    return result.map_err(anyhow::Error::msg);
                }
                tokio::time::sleep(Duration::from_millis(2)).await;
            }
        }

        let component = self
            .workers
            .lock()
            .expect("workers")
            .get(&c.id)
            .filter(|w| w.claim.number == c.number)
            .map(|w| w.component.clone())
            .unwrap_or_else(|| self.component());
        let operation_id = c.id.clone();
        let number = c.number;
        let c = c.clone();
        let outcome = outcome.clone();
        let affected = self
            .transaction(&component, move |tx| {
                let c = c.clone();
                let outcome = outcome.clone();
                Box::pin(async move { apply_outcome(tx, &c, &outcome).await })
            })
            .await?;
        if !affected {
            component.trace(json!({"event":"worker_zero_row","operation":operation_id,"observed":"guard did not match; worker ends"}));
        }
        self.retire(&operation_id, number);
        Ok(affected)
    }
    fn retire(&self, id: &str, number: i64) {
        let mut workers = self.workers.lock().expect("workers");
        if workers.get(id).is_some_and(|w| w.claim.number == number) {
            workers.remove(id);
        }
    }
    /// OPS-8/49, STO-7/55: the process owns the transaction and retirement;
    /// cancelling its result waiter is not an OPS-21 user stop.
    pub async fn defer(self: &Arc<Self>, c: &Claim) -> Result<bool> {
        let (component, slot) = self
            .workers
            .lock()
            .expect("workers")
            .get(&c.id)
            .filter(|w| w.claim.number == c.number)
            .map(|w| (w.component.clone(), Some(w.slot.clone())))
            .unwrap_or_else(|| (self.component(), None));
        if crate::store::test_defect("defer_cancel") {
            return self.defer_owned(c.clone(), component, None).await;
        }
        let engine = self.clone();
        let c = c.clone();
        let (sender, receiver) = tokio::sync::oneshot::channel();
        self.process.submit(async move {
            let result = engine.defer_owned(c, component, slot).await;
            let _ = sender.send(result);
            // OPS-49/50: delivery is not observation; even a successful send
            // can race cancellation before the waiter polls its fatal result.
            if engine.is_fatal() {
                engine.process.exit(71);
            }
        })?;
        receiver.await.context("defer owner disappeared")?
    }
    async fn defer_owned(
        &self,
        c: Claim,
        component: Component,
        slot: Option<Arc<tokio::sync::OwnedSemaphorePermit>>,
    ) -> Result<bool> {
        let id = c.id.clone();
        let number = c.number;
        let affected = self
            .transaction(&component, move |tx| {
                let c = c.clone();
                Box::pin(async move { tx.defer(&c).await })
            })
            .await?;
        self.retire(&id, number);
        // OPS-6/STO-55: replacement of the registry entry cannot release this
        // execution's permit before acknowledgment, or retire the newer claim.
        drop(slot);
        component.trace(json!({"event":"defer_finished","operation":id,"claim_number":number,"affected":affected}));
        Ok(affected)
    }
    /// Retain the after-return outcome and its entire settlement loop even if a
    /// stop drops the caller. A first stop adds its bound to this same task.
    fn begin_settlement(self: &Arc<Self>, id: &str, number: Option<i64>) -> Result<Arc<Record>> {
        let (claim, component, outcome, record) = {
            let mut workers = self.workers.lock().expect("workers");
            let worker = workers.get_mut(id).context("worker not found")?;
            ensure!(
                number.is_none_or(|n| worker.claim.number == n),
                "worker claim replaced"
            );
            ensure!(worker.record.is_none(), "settlement already registered");
            let outcome = worker
                .outcome
                .lock()
                .expect("outcome")
                .clone()
                .context("execute has not returned")?;
            let record = Arc::new(Record {
                state: Mutex::new(RecordState {
                    deadline: None,
                    result: None,
                    slot: Some(worker.slot.clone()),
                }),
            });
            worker.record = Some(record.clone());
            self.records.lock().expect("records").insert(
                (worker.claim.id.clone(), worker.claim.number),
                record.clone(),
            );
            (
                worker.claim.clone(),
                worker.component.clone(),
                outcome,
                record,
            )
        };
        let engine = self.clone();
        let pending = record.clone();
        self.process.submit(async move {
            let id = claim.id.clone();
            let number = claim.number;
            let owned = claim.clone();
            let external = outcome.external_id().map(str::to_owned);
            let mut result = engine
                .transaction_record(&component, &pending, move |tx| {
                    let claim = owned.clone();
                    let outcome = outcome.clone();
                    Box::pin(async move { apply_outcome(tx, &claim, &outcome).await })
                })
                .await;
            // OPS-11, STO-19 (D-137): the store refuses what this outcome holds, for example another
            // create's external id. Nothing of it was written, so the operation waits for evidence or
            // for the operator, with its reservation, and the engine works on for the others.
            if let Err(error) = &result
                && subjects::data_error(error)
            {
                component.trace(json!({"event":"settlement_refused","operation":id,"error":format!("{error:#}")}));
                result = engine
                    .transaction_record(&component, &pending, move |tx| {
                        let claim = claim.clone();
                        let error = unrecorded(&claim, external.as_deref());
                        Box::pin(async move {
                            if claim.kind == "delete" {
                                return tx.delete_failure(&claim, &error).await;
                            }
                            tx.settle(&claim, "needs_reconciliation", &Value::Null, &error).await
                        })
                    })
                    .await;
            }
            let result = result.map_err(|e| format!("{e:#}"));
            engine.finish_record(&pending, result.clone(), &id, number);
            component.trace(
                json!({"event":"settlement_finished","operation":id,"landed":matches!(result,Ok(true)),"affected":result.as_ref().ok()}),
            );
            if let Err(error)=&result {engine.database.fatal(&format!("atomic settlement failed for {id}: {error}"));}
        })?;
        Ok(record)
    }
    pub fn start_settlement(self: &Arc<Self>, id: &str) -> Result<()> {
        self.begin_settlement(id, None)?;
        Ok(())
    }
    /// OPS-21: the absolute deadline is owned by the supervisor, independent of
    /// the presence or polling of a caller's wait_records future.
    fn watch_record(self: &Arc<Self>, record: Arc<Record>) -> Result<()> {
        if crate::store::test_defect("deadline") {
            return Ok(());
        }
        let engine = self.clone();
        self.process.submit(async move {
            loop {
                {
                    let state = record.state.lock().expect("record");
                    if matches!(state.result, Some(Ok(_))) {
                        return;
                    }
                    if state.deadline.is_some_and(|d| Instant::now() >= d) {
                        drop(state);
                        engine.exit_unlanded();
                    }
                }
                tokio::time::sleep(Duration::from_millis(1)).await;
            }
        })
    }
    fn pending_records(&self) -> Vec<((String, i64), Arc<Record>)> {
        if crate::store::test_defect("displaced_record") {
            return self
                .workers
                .lock()
                .expect("workers")
                .iter()
                .filter_map(|(id, w)| {
                    w.record
                        .as_ref()
                        .map(|r| ((id.clone(), w.claim.number), r.clone()))
                })
                .collect();
        }
        self.records
            .lock()
            .expect("records")
            .iter()
            .map(|(key, r)| (key.clone(), r.clone()))
            .collect()
    }
    fn exit_unlanded(&self) -> ! {
        let ids: Vec<_> = self
            .pending_records()
            .into_iter()
            .filter_map(|((id, number), r)| {
                r.state
                    .lock()
                    .expect("record")
                    .result
                    .as_ref()
                    .is_none_or(|result| result.is_err())
                    .then(|| format!("{id} (claim={number})"))
            })
            .collect();
        self.database.fatal(&format!(
            "stop bound expired; records not observed landed: {}",
            ids.join(",")
        ));
        // STO-7: process exit, never dropping a sent COMMIT in a surviving process.
        self.process.exit(71)
    }
    fn finish_record(
        &self,
        record: &Record,
        result: std::result::Result<bool, String>,
        id: &str,
        number: i64,
    ) {
        let mut workers = self.workers.lock().expect("workers");
        let mut records = self.records.lock().expect("records");
        let mut state = record.state.lock().expect("record");
        if state.deadline.is_some_and(|d| Instant::now() >= d)
            && !crate::store::test_defect("deadline")
        {
            drop(state);
            drop(records);
            drop(workers);
            self.exit_unlanded();
        }
        // OPS-22: a terminal guard refusal ends only this execution. Publish the
        // result for existing record owners, and retire under the same locks so
        // waiters cannot see completion while its capacity is still retained.
        if matches!(result, Ok(false)) && !crate::store::test_defect("terminal_zero") {
            self.component().trace(json!({"event":"worker_zero_row","operation":id,"claim_number":number,"observed":"guard did not match; worker ends"}));
        }
        if result.is_ok() && !crate::store::test_defect("terminal_capacity") {
            if workers.get(id).is_some_and(|w| w.claim.number == number) {
                workers.remove(id);
            }
            // Retain the original permit while pending even if a newer claim
            // replaces this worker in the registry. Never release its permit.
            state.slot.take();
        }
        if result.is_ok() {
            records.remove(&(id.to_owned(), number));
        }
        state.result = Some(result);
    }
    pub fn record_stop(self: &Arc<Self>, id: &str) -> Result<()> {
        self.register_stop(id, false, Instant::now())
    }
    fn register_stop(
        self: &Arc<Self>,
        id: &str,
        lock_loss: bool,
        stopped_at: Instant,
    ) -> Result<()> {
        let (claim, component, record, execution, returned_outcome) = {
            let mut workers = self.workers.lock().expect("workers");
            let loss = self.database.lock_loss_state();
            let Some(worker) = workers.get_mut(id) else {
                if lock_loss {
                    return Ok(());
                }
                anyhow::bail!("worker not found");
            };
            if let Some(record) = &worker.record {
                let mut state = record.state.lock().expect("record");
                if state.result.is_some() {
                    return Ok(());
                }
                if !lock_loss && loss.is_some() && !crate::store::test_defect("loss_stop") {
                    return self.fatal("later stop: exit without repeating pending record");
                }
                if state.deadline.is_some() {
                    if lock_loss {
                        return Ok(());
                    }
                    if crate::store::test_defect("w5_stop_reset") {
                        state.deadline = Some(stopped_at + self.stop_bound);
                        return Ok(());
                    }
                    return self.fatal("later stop: exit without repeating pending record");
                }
                state.deadline = Some(stopped_at + self.stop_bound);
                worker.component.trace(json!({"event":"stop_record_started","operation":worker.claim.id,"bound_ms":self.stop_bound.as_millis(),"existing_settlement":true}));
                return self.watch_record(record.clone());
            }
            if !lock_loss && loss.is_some() && !crate::store::test_defect("loss_stop") {
                return self.fatal("later stop: exit without repeating pending record");
            }
            let record = Arc::new(Record {
                state: Mutex::new(RecordState {
                    deadline: Some(stopped_at + self.stop_bound),
                    result: None,
                    slot: Some(worker.slot.clone()),
                }),
            });
            worker.record = Some(record.clone());
            self.records.lock().expect("records").insert(
                (worker.claim.id.clone(), worker.claim.number),
                record.clone(),
            );
            if let Some(execution) = &worker.execution {
                execution.stopped.store(true, Ordering::Release);
            }
            (
                worker.claim.clone(),
                worker.component.clone(),
                record,
                worker.execution.clone(),
                worker.outcome.clone(),
            )
        };
        self.watch_record(record.clone())?;
        component.trace(json!({"event":"stop_record_started","operation":claim.id,"bound_ms":self.stop_bound.as_millis()}));
        let operation_id = claim.id.clone();
        let number = claim.number;
        let stale_outcome = if crate::store::test_defect("outcome_stop") {
            returned_outcome.lock().expect("outcome").clone()
        } else {
            None
        };
        let engine = self.clone();
        self.process.submit(async move {
            if let Some(execution) = &execution {
                while !execution.done.load(Ordering::Acquire) {tokio::time::sleep(Duration::from_millis(1)).await;}
            }
            // OPS-21: acknowledge execution termination before reading the final
            // outcome. An earlier None snapshot proves nothing about its return.
            let outcome = if crate::store::test_defect("outcome_stop") {stale_outcome} else {returned_outcome.lock().expect("outcome").clone()};
            #[cfg(feature = "store-test-hooks")]
            component.trace(json!({"event":"stop_record_outcome","operation":operation_id,"claim_number":number,"external_id":match &outcome {Some(Outcome::VerifiedCreate{external_id,..})=>Some(external_id),_=>None}}));
            let dispatched = execution.as_ref().is_some_and(|e| e.dispatched.load(Ordering::Acquire));
            let evidence = execution.as_ref().map(|e| {
                e.evidence.lock().expect("mutation evidence").clone()
            });
            let result=engine.transaction_record(&component,&record,move |tx| {
                let claim=claim.clone();let outcome=outcome.clone();
                let evidence=evidence.clone();
                Box::pin(async move {
                    if let Some(outcome)=outcome {return apply_outcome(tx,&claim,&outcome).await;}
                    crate::ledger::serialize(tx,&[&claim.tenant]).await?;
                    let rows=tx.rows("SELECT kind,write_started_at IS NOT NULL FROM provisiond.operations WHERE id=$1::text::uuid",&[&claim.id]).await?;
                    let row=rows.first().context("stopped operation missing")?;
                    let kind:String=row.get(0);
                    let ambiguous=match kind.as_str() {"create"=> {
                        if crate::store::test_defect("predispatch") {
                            tx.rows("SELECT about_to_order_at IS NOT NULL FROM provisiond.operations WHERE id=$1::text::uuid", &[&claim.id]).await?[0].get::<_,bool>(0)
                        } else {dispatched}
                    },"refresh"=>false,"power"|"delete"=>row.get::<_,bool>(1),_=>anyhow::bail!("unsupported stop kind")};
                    // OPS-21, WIR-9a/10a: the delete classifier reads both markers
                    // and supplies its own attempted action only on ambiguity.
                    let mut details = json!({"reason":"cut_off"});
                    if ambiguous {
                        if kind != "delete" {
                            details["attempted"] = json!(if kind == "create" { "create_machine" } else { &kind });
                        }
                        if let Some(evidence) = evidence {
                            evidence.add_to(&mut details);
                        }
                    }
                    let error=crate::wire::Error::new("conflict","operation execution was cut off by a stop",!ambiguous,details);
                    if kind=="delete" {return tx.delete_failure(&claim,&error.0).await;}
                    tx.settle(&claim,if ambiguous {"needs_reconciliation"}else{"failed"},&Value::Null,&error.0).await
                })
            }).await.map_err(|e|format!("{e:#}"));
            engine.finish_record(&record, result.clone(), &operation_id, number);
            component.trace(json!({"event":"stop_record_finished","operation":operation_id,"landed":matches!(result,Ok(true)) || (result.is_ok() && crate::store::test_defect("terminal_zero")),"affected":result.as_ref().ok(),"detail":result.as_ref().err()}));
        })?;
        Ok(())
    }
    pub async fn wait_records(&self) -> Result<()> {
        let mut pending: Vec<(String, Arc<Record>)> = Vec::new();
        loop {
            // An observer that captured A keeps its result even if worker B
            // later occupies the same operation ID in the registry.
            for ((id, number), record) in self.pending_records() {
                if !pending.iter().any(|(_, r)| Arc::ptr_eq(r, &record)) {
                    pending.push((format!("{id} (claim={number})"), record));
                }
            }
            let mut unfinished = false;
            for (id, record) in &pending {
                let state = record.state.lock().expect("record");
                match &state.result {
                    Some(Ok(_)) => {}
                    Some(Err(error)) => {
                        self.database
                            .fatal(&format!("stop record failed for {id}: {error}"));
                        return Err(
                            FatalEngine("stop record failed; exit without classification").into(),
                        );
                    }
                    None => {
                        unfinished = true;
                    }
                }
            }
            if !unfinished {
                return Ok(());
            }
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    }
    /// Lock loss is the first stop only for workers without a pending record.
    pub async fn observe_lock(self: &Arc<Self>) -> Result<()> {
        let _observation = if crate::store::test_defect("lock_observers") {
            None
        } else {
            Some(self.lock_observation.lock().await)
        };
        if self.is_fatal() {
            return Err(FatalEngine("engine fatal; process must exit").into());
        }
        if !self.database.detect_lock_loss() {
            return Ok(());
        }
        let stopped_at = self.database.lock_loss_state().expect("detected lock loss");
        let ids: Vec<_> = self
            .workers
            .lock()
            .expect("workers")
            .iter()
            .filter(|(_, w)| {
                w.record
                    .as_ref()
                    .is_none_or(|r| r.state.lock().expect("record").deadline.is_none())
            })
            .map(|(id, _)| id.clone())
            .collect();
        self.test_boundary("lock_registration").await;
        for id in ids {
            self.register_stop(
                &id,
                !crate::store::test_defect("lock_observers"),
                stopped_at,
            )?;
        }
        #[cfg(feature = "store-test-hooks")]
        {
            if crate::store::test_defect("lock_record_reset") {
                for worker in self.workers.lock().expect("workers").values() {
                    if let Some(record) = &worker.record {
                        record.state.lock().expect("record").deadline =
                            Some(Instant::now() + self.stop_bound);
                    }
                }
            }
            self.component()
                .trace(json!({"event":"lock_registration_complete"}));
        }
        self.wait_records().await?;
        self.fatal("startup lock lost; bounded records completed; exit nonzero")
    }
}
/// OPS-11/13: the error of an operation whose outcome the store refused to record.
fn unrecorded(claim: &Claim, external: Option<&str>) -> Value {
    let attempted = if claim.kind == "delete" {
        "delete_machine"
    } else {
        "create_machine"
    };
    let mut details = json!({"attempted":attempted});
    if let Some(external) = external {
        details["provider_identifiers"] = json!({"get":[external]});
    }
    let message = "the outcome could not be recorded";
    crate::wire::Error::new("internal", message, false, details).0
}
async fn apply_outcome(tx: &mut Transaction, c: &Claim, outcome: &Outcome) -> Result<bool> {
    match outcome {
        Outcome::DeleteGone { observed_at } => tx.settle_delete_gone(c, observed_at).await,
        Outcome::DeleteFailure { error } => tx.delete_failure(c, error).await,
        Outcome::VerifiedCreateDetails {
            external_id,
            earliest_date,
            machine,
            observed_at,
        } => {
            if !tx
                .settle_verified_create(c, external_id, earliest_date.as_deref())
                .await?
            {
                return Ok(false);
            }
            tx.attach_details(c, machine, observed_at).await?;
            tx.record_visibility(&c.id, observed_at).await?;
            Ok(true)
        }
        Outcome::VerifiedCreate {
            external_id,
            earliest_date,
        } => {
            tx.settle_verified_create(c, external_id, earliest_date.as_deref())
                .await
        }
        Outcome::PayFirstCreate {
            machine,
            observed_at,
        } => {
            let external = machine["external_id"]
                .as_str()
                .context("paid machine identity")?;
            if !tx.settle_verified_create(c, external, None).await? {
                return Ok(false);
            }
            tx.attach_details(c, machine, observed_at).await?;
            Ok(true)
        }
        Outcome::Settled {
            status,
            result,
            error,
        } => tx.settle(c, status, result, error).await,
    }
}

pub use dispatch::Dispatcher;
pub use enqueue::{DeleteRequest, Enqueue, EpisodeAction, Queue};
pub use listing::{ListingRefresh, ListingSchedule};
pub use rates::RateFeed;

/// Test tooling only; no customer route or production cancellation workflow.
#[cfg(feature = "store-test-hooks")]
pub async fn test_simulator_stop_cost(store: Store, account: &str, external: &str) -> Result<bool> {
    let component = Arc::new(store).component();
    let descriptor = component
        .value(
            "SELECT descriptor::text FROM provisiond.provider_accounts WHERE account=$1",
            &[&account],
        )
        .await?;
    ensure!(
        crate::pricing::has(&descriptor, "delete_machine"),
        "stop-cost capability absent"
    );
    let response = provider::Client::configured()?
        .call(
            &component,
            &descriptor,
            "/delete",
            &json!({"account":account,"external_id":external,"operation":"stop-cost-fixture"}),
        )
        .await?;
    if response["gone"] == true {
        return Ok(true);
    }
    // The opt-in adapter probe also measures a separate read after an
    // acceptance-only response. Production execution reconciles that outcome.
    if response["accepted"] == true {
        let observed = provider::Client::configured()?
            .call(
                &component,
                &descriptor,
                "/get",
                &json!({"account":account,"external_id":external,"operation":"stop-cost-fixture"}),
            )
            .await
            .map_err(|_| {
                crate::wire::Error::new(
                    "network",
                    "stop-cost read unavailable",
                    false,
                    json!({"accepted":true}),
                )
            })?;
        return Ok(observed.is_null() || observed["present"] == false);
    }
    Ok(false)
}

/// The `lnvps-probe` tool. Its arguments and its error carry no credential.
#[cfg(feature = "store-test-hooks")]
pub async fn test_lnvps_journey(args: Vec<String>) -> Result<()> {
    provider::lnvps::journey::run(args).await
}
