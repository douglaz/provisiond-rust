//! OPS-27/28/29/30/32/33: read-only provider evidence, retained across store retries.
use super::dispatch::provider_io;
use super::*;
use crate::provider::{self, Driver};
use crate::store::Resolution;

#[derive(Default)]
pub(super) struct ReadTiming<'a> {
    pub execution: Option<&'a Execution>,
    pub deadline: Option<tokio::time::Instant>,
}

impl<'a> From<&'a Execution> for ReadTiming<'a> {
    fn from(execution: &'a Execution) -> Self {
        Self {
            execution: Some(execution),
            deadline: None,
        }
    }
}

// PRV-51: limit the provider read itself. The store checks around it have their own bounds.
pub(super) async fn read_before<T>(
    deadline: Option<tokio::time::Instant>,
    read: impl std::future::Future<Output = std::result::Result<T, crate::wire::Error>>,
) -> std::result::Result<T, crate::wire::Error> {
    let Some(deadline) = deadline else {
        return read.await;
    };
    let expired = || {
        crate::wire::Error::new(
            "timeout",
            "LNVPS read bound elapsed",
            false,
            json!({"accepted":false}),
        )
    };
    if tokio::time::Instant::now() >= deadline {
        return Err(expired());
    }
    tokio::time::timeout_at(deadline, read)
        .await
        .unwrap_or_else(|_| Err(expired()))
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
    /// PRV-41/OPS-21: ordinary verification and periodic reads share the durable
    /// credential stop; only external I/O is subject to worker cancellation.
    pub(super) async fn credential_read(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        path: &str,
        body: &Value,
        timing: ReadTiming<'_>,
    ) -> Result<std::result::Result<Value, crate::wire::Error>> {
        let account = body["account"].as_str().context("provider account")?;
        let driver = d.driver(account)?;
        if !self
            .credential_healthy(component, account, driver, timing.execution)
            .await?
        {
            return Ok(Err(crate::wire::Error::conflict("state")));
        }
        let read = read_before(
            timing.deadline,
            driver.call(component, descriptor, path, body),
        );
        let result = if let Some(execution) = timing.execution {
            provider_io(execution, async { Ok(read.await) }).await?
        } else {
            read.await
        };
        self.credential_result(component, account, driver, path, result)
            .await
    }
    /// PRV-41/OPS-12: store checks and rejection records surround one external
    /// permit. Neither a store retry nor a stop ever repeats provider I/O.
    pub(super) async fn credential_mutation(
        &self,
        c: &Claim,
        component: &Component,
        d: &Dispatcher,
        path: &str,
        body: &Value,
        execution: &Execution,
    ) -> Result<Value> {
        let account = body["account"].as_str().context("provider account")?;
        let descriptor = d.catalog.get(account).context("provider descriptor")?;
        let driver = d.driver(account)?;
        if !self
            .credential_healthy(component, account, driver, Some(execution))
            .await?
        {
            return Err(crate::wire::Error::conflict("state").into());
        }
        let permit = {
            let workers = self.workers.lock().expect("workers");
            let w = workers.get(&c.id).context("mutation worker")?;
            if execution.stopped.load(Ordering::Acquire) {
                return Err(ExecutionStopped.into());
            }
            ensure!(
                w.claim.number == c.number
                    && w.execution
                        .as_ref()
                        .is_some_and(|x| std::ptr::eq(x.as_ref(), execution)),
                "mutation execution replaced"
            );
            let permit = component.external(crate::store::ExternalKind::Provider)?;
            execution.dispatched.store(true, Ordering::Release);
            permit
        };
        let result = provider_io(execution, async {
            Ok(driver.call_entered(descriptor, path, body).await)
        })
        .await;
        drop(permit);
        Ok(self
            .credential_result(component, account, driver, path, result?)
            .await??)
    }
    async fn credential_healthy(
        &self,
        component: &Component,
        account: &str,
        driver: &Driver,
        execution: Option<&Execution>,
    ) -> Result<bool> {
        if self
            .rejected_credentials
            .lock()
            .expect("credential state")
            .contains(account)
        {
            return Ok(false);
        }
        let query_account = account.to_owned();
        let credential = driver.credential_id();
        // OPS-21/49: this worker read may finish a sent attempt, but a stop
        // forbids beginning or repeating another transaction before dispatch.
        let healthy = self
            .transaction_stoppable(
                component,
                &mut move |tx| {
                    let account = query_account.clone();
                    let credential = credential.clone();
                    Box::pin(async move {
                        let rows = tx
                            .rows(provider::ACCOUNT_STATUS, &[&account, &credential])
                            .await?;
                        Ok(serde_json::from_str::<Value>(rows[0].get::<_, &str>(0))? == "healthy")
                    })
                },
                execution.map(|e| &e.stopped),
                None,
            )
            .await?;
        Ok(healthy
            && !self
                .rejected_credentials
                .lock()
                .expect("credential state")
                .contains(account))
    }
    pub(super) async fn credential_result(
        &self,
        component: &Component,
        account: &str,
        driver: &Driver,
        path: &str,
        result: std::result::Result<Value, crate::wire::Error>,
    ) -> Result<std::result::Result<Value, crate::wire::Error>> {
        let account = account.to_owned();
        if result
            .as_ref()
            .is_err_and(|error| error.0["kind"] == "authentication")
        {
            self.rejected_credentials
                .lock()
                .expect("credential state")
                .insert(account.clone());
            component.trace(json!({"event":"provider_credentials_rejected","provider_account":account,"path":path,"scheduled_retry":false}));
            let credential = driver.credential_id();
            self.transaction(component, move |tx| {
                let account = account.clone();
                let credential = credential.clone();
                Box::pin(async move {
                    provider::reject_credential(tx, &account, credential.as_deref()).await
                })
            })
            .await?;
        }
        Ok(result)
    }
    // OPS-49 fixture: retain completed read-only evidence without a store owner.
    // Ordinary binaries never read this file or pause their reconciliation.
    async fn reconciliation_read_boundary(
        &self,
        component: &Component,
        subject: &str,
    ) -> Result<()> {
        #[cfg(feature = "store-test-hooks")]
        if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
            let hold = std::path::Path::new(&root).join("hold-reconciliation-record");
            if hold.exists() {
                component.trace(json!({"event":"reconciliation_evidence_held","subject":subject,"checkout_held":false}));
                while hold.exists() {
                    self.database.ensure_new_work()?;
                    tokio::time::sleep(Duration::from_millis(2)).await;
                }
            }
        }
        let _ = (component, subject);
        Ok(())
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
        let wait = chrono::DateTime::parse_from_rfc3339(
            row["wait_ended"].as_str().context("delete wait end")?,
        )?;
        if ((chrono::Utc::now() - wait.with_timezone(&chrono::Utc)).num_milliseconds() as f64)
            < row["effective_visibility"]
                .as_f64()
                .context("effective window")?
                * 1000.0
        {
            return Ok(());
        }
        let external = row["request_summary"]["external_id"]
            .as_str()
            .context("retained delete identity")?;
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
                    &json!({"account":account,"operation":id,"external_id":external,"resolution":true}),
                )
                .await?;
            let verb = match result {
                Ok(v) if v.is_null() => Some("applied"),
                Ok(v) if v["external_id"] == external && v["account"] == account => {
                    match v["present"].as_bool() {
                        Some(false) => Some("applied"),
                        Some(true) => Some("not_applied"),
                        None => None,
                    }
                }
                _ => None,
            };
            (verb, chrono::Utc::now())
        };
        self.reconciliation_read_boundary(component, id).await?;
        component.trace(json!({"event":"delete_resolution_read","operation":id,"resolution":verb}));
        if let Some(verb) = verb {
            let r = Resolution {
                id: id.into(),
                tenant: tenant.into(),
                verb: verb.into(),
                resolver: "engine".into(),
                automatic: true,
                evidence: json!({"source":"direct_read","external_id":external,"past_effective_window":true}),
                machine: Value::Null,
                earliest_date: None,
                observed_at,
            };
            self.transaction(component, move |tx| {
                let r = r.clone();
                Box::pin(async move { tx.resolve(&r).await })
            })
            .await?;
        } else {
            let id = id.to_owned();
            self.transaction(component,move|tx|{let id=id.clone();Box::pin(async move{tx.rows("UPDATE provisiond.operations SET resolution_attempted_at=clock_timestamp() WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL RETURNING id",&[&id]).await?;Ok(())})}).await?;
        }
        Ok(())
    }
    /// OPS-47/50/49: supervised periodic work uses generation-first transactions
    /// and refuses a new pass after detected lifetime-lock loss.
    pub async fn reconcile(&self, d: &Dispatcher) -> Result<()> {
        self.reconcile_operations(d).await?;
        self.sweep_accounts(d).await
    }

    pub async fn reconcile_operations(&self, d: &Dispatcher) -> Result<()> {
        self.database.ensure_new_work()?;
        // OPS-32/LDG-69: no worker permit or machine hold is acquired, and no
        // pool checkout is retained across the provider reads below. STO-55: this
        // periodic component checks out from the write checkout set aside for it.
        let component = self.database.periodic_component();
        let pending=self.transaction(&component,|tx|Box::pin(async move {
            // OPS-33: normalize older unresolved rows once, before any mutable
            // evidence write. New startup classifications already have an origin.
            let legacy=tx.rows("SELECT id::text,tenant_id FROM provisiond.operations WHERE status='needs_reconciliation' AND mutation_wait_ended_at IS NULL ORDER BY tenant_id,id",&[]).await?;
            for row in legacy {
                let id:String=row.get(0);let tenant:String=row.get(1);
                crate::ledger::serialize(tx,&[&tenant]).await?;
                tx.rows("UPDATE provisiond.operations SET mutation_wait_ended_at=updated_at WHERE id=$1::text::uuid AND tenant_id=$2 AND status='needs_reconciliation' AND mutation_wait_ended_at IS NULL RETURNING id",&[&id,&tenant]).await?;
            }
            // OPS-27: a durable LNVPS absence is usable even after credential rejection.
            let rows=tx.rows("SELECT COALESCE(jsonb_agg(to_jsonb(o)||jsonb_build_object('wait_ended',COALESCE(o.mutation_wait_ended_at,o.updated_at),'effective_visibility',greatest(COALESCE((a.descriptor->>'visibility_seconds')::numeric,1),COALESCE((SELECT max(extract(epoch FROM p.observed_at-p.dispatched_at)) FROM provisiond.provider_observations p WHERE p.provider_account=o.provider_account),0)))),'[]')::text
             FROM provisiond.operations o JOIN provisiond.provider_accounts a ON a.account=o.provider_account
             WHERE o.status='needs_reconciliation' AND o.resolution IS NULL AND (
                EXISTS(SELECT 1 FROM provisiond.provider_account_status s WHERE s.provider_account=o.provider_account AND s.status='healthy')
                OR (o.kind='delete' AND a.descriptor->>'kind'='lnvps' AND EXISTS(
                    SELECT 1 FROM provisiond.pay_first_steps s WHERE s.operation_id=o.id
                       AND s.step IN ('resolution_read','delete_gone') AND s.outcome->>'status'='absent'
                       AND s.outcome->>'http_status'='404'
                       AND s.outcome->>'external_id'=o.request_summary->>'external_id'))
             )",&[]).await?;
            Ok(serde_json::from_str::<Value>(&rows[0].get::<_,String>(0))?)
        })).await?;
        for row in pending.as_array().context("pending operations")? {
            self.database.ensure_new_work()?;
            let Some(account) = row["provider_account"].as_str() else {
                continue;
            };
            let Some(descriptor) = d.catalog.get(account) else {
                continue;
            };
            if row["kind"] == "create" {
                if crate::pricing::pay_first(descriptor) {
                    let id = row["id"].as_str().context("pay-first operation")?;
                    self.read_pay_first_resolution(&component, d, account, id)
                        .await?;
                } else {
                    self.reconcile_create(&component, d, descriptor, row)
                        .await?;
                }
            } else if row["kind"] == "delete" {
                self.reconcile_delete(&component, d, descriptor, row)
                    .await?;
            }
        }
        // OPS-33 is local money bookkeeping, independent of PRV-36 read
        // eligibility and credential health. Run after the pending-operation reads
        // so a newly observed in-progress match is retained before this check.
        self.transaction(&component,|tx|Box::pin(async move {
            let expired=tx.rows("SELECT o.id::text,o.tenant_id FROM provisiond.operations o JOIN provisiond.provider_accounts a ON a.account=o.provider_account JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account WHERE o.kind='create' AND o.status='needs_reconciliation' AND o.resolution IS NULL AND COALESCE(o.error->'details'->'reconciliation'->>'in_progress','false')<>'true' AND COALESCE(o.error->'details'->'reconciliation'->>'single_match','false')<>'true' AND NOT (COALESCE(o.error->'details'->'reconciliation'->>'authoritative','false')='true' AND COALESCE(o.error->'details'->'reconciliation'->>'matches','0')='1') AND clock_timestamp()>=COALESCE(o.mutation_wait_ended_at,o.updated_at)+(a.descriptor->>'negative_seconds')::bigint*interval '1 second' AND EXISTS(SELECT 1 FROM provisiond.commitments c WHERE c.id=o.commitment_id AND c.state='open') ORDER BY o.tenant_id,o.id",&[]).await?;
            for row in expired {
                let id:String=row.get(0);let tenant:String=row.get(1);
                tx.release_negative(&id,&tenant).await?;
            }
            Ok(())
        })).await?;
        // LDG-39: reads for resolved or retired orders track payer exposure after
        // OPS-33 has released eligible customer commitments.
        let exposures = self
            .transaction(&component, |tx| {
                Box::pin(async move { tx.pay_first_exposures().await })
            })
            .await?;
        for (id, account, healthy) in exposures {
            self.database.ensure_new_work()?;
            if healthy
                && d.catalog
                    .get(&account)
                    .is_some_and(crate::pricing::pay_first)
            {
                self.read_pay_first_resolution(&component, d, &account, &id)
                    .await?;
            }
        }
        Ok(())
    }

    /// OPS-32/47: run the scheduled account pass in the shared periodic reservation.
    pub async fn sweep_accounts(&self, d: &Dispatcher) -> Result<()> {
        self.database.ensure_new_work()?;
        let component = self.database.periodic_component();
        for (account, descriptor) in &d.catalog {
            self.database.ensure_new_work()?;
            let account_owned = account.clone();
            let healthy=self.transaction(&component,move|tx|{let account=account_owned.clone();Box::pin(async move{Ok(tx.rows("SELECT status='healthy' FROM provisiond.provider_account_status WHERE provider_account=$1",&[&account]).await?.first().is_some_and(|r|r.get::<_,bool>(0)))})}).await?;
            if healthy {
                self.account_pass(&component, d, account, descriptor)
                    .await?;
            }
        }
        Ok(())
    }
    async fn account_pass(
        &self,
        component: &Component,
        d: &Dispatcher,
        account: &str,
        descriptor: &Value,
    ) -> Result<()> {
        // STO-54/OPS-32: first complete post-event pass cannot record absence;
        // only a later pass separated by the current effective window may do so.
        let recovery_account = account.to_owned();
        let recovery_absence=self.transaction(component,move|tx|{let account=recovery_account.clone();Box::pin(async move {
            Ok(tx.rows("SELECT NOT EXISTS(SELECT 1 FROM provisiond.recovery_incidents r WHERE r.closed_at IS NULL AND NOT EXISTS(SELECT 1 FROM provisiond.recovery_account_passes p WHERE p.incident_id=r.id AND p.provider_account=$1 AND p.first_completed_at+greatest(COALESCE((SELECT (descriptor->>'visibility_seconds')::numeric FROM provisiond.provider_accounts WHERE account=$1),1),COALESCE((SELECT max(extract(epoch FROM observed_at-dispatched_at)) FROM provisiond.provider_observations WHERE provider_account=$1),0))*interval '1 second'<=transaction_timestamp()))", &[&account]).await?[0].get::<_,bool>(0))
        })}).await?;
        let mut resources = BTreeMap::new();
        let mut complete = true;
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
        // OPS-32/PRV-9 (ADR-0056): list the account's temporary keys with its machines, before any
        // direct read can yield to a throttle, so what a pass saw before it yielded decides nothing.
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
            let keys = listing.ok().and_then(|mut listing| {
                (listing["complete"] == true).then(|| listing["keys"].take())
            });
            let Some(Value::Array(keys)) = keys else {
                component.trace(
                    json!({"event":"account_pass_complete","provider_account":account,
                    "complete":false,"resources":resources.len()}),
                );
                return Ok(());
            };
            Some(keys)
        } else {
            None
        };
        let observed_at = chrono::Utc::now();
        self.reconciliation_read_boundary(component, account)
            .await?;
        let owned = account.to_owned();
        let managed=self.transaction(component,move|tx|{let account=owned.clone();Box::pin(async move{
            let rows=tx.rows("SELECT COALESCE(jsonb_agg(to_jsonb(m)||jsonb_build_object('wait_end',(SELECT COALESCE(o.mutation_wait_ended_at,o.updated_at) FROM provisiond.operations o WHERE o.machine_id=m.id AND o.kind='create' ORDER BY o.created_at LIMIT 1),'visibility',greatest(COALESCE((SELECT (descriptor->>'visibility_seconds')::numeric FROM provisiond.provider_accounts WHERE account=$1),1),COALESCE((SELECT max(extract(epoch FROM observed_at-dispatched_at)) FROM provisiond.provider_observations WHERE provider_account=$1),0)))),'[]')::text FROM provisiond.machines m WHERE provider_account=$1",&[&account]).await?;
            Ok(serde_json::from_str::<Value>(&rows[0].get::<_,String>(0))?)
        })}).await?;
        let mut known = std::collections::BTreeSet::new();
        let pay_first = crate::pricing::pay_first(descriptor);
        let mut throttled = false;
        let mut observations = Vec::new();
        for machine in managed.as_array().context("managed account machines")? {
            let external = machine["external_id"]
                .as_str()
                .context("managed identity")?;
            known.insert(external.to_owned());
            if !machine["meter_stopped_at"].is_null() {
                continue;
            }
            let observation = if let Some(resource) = resources.get(external) {
                Some((false, resource.clone(), observed_at, "account_list"))
            } else if complete && recovery_absence && !throttled {
                let eligible = machine["wait_end"]
                    .as_str()
                    .map(|s| {
                        chrono::DateTime::parse_from_rfc3339(s).map(|t| {
                            (observed_at - t.with_timezone(&chrono::Utc)).num_milliseconds() as f64
                                >= machine["visibility"].as_f64().unwrap_or(f64::INFINITY) * 1000.0
                        })
                    })
                    .transpose()?
                    .unwrap_or(true);
                if !eligible {
                    continue;
                }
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
                    // OPS-32: yield to the throttle; this pass is incomplete from here on.
                    Err(error) if error.0["kind"] == "rate_limited" => {
                        throttled = true;
                        None
                    }
                    _ => None,
                }
            } else {
                None
            };
            if let Some(observation) = observation {
                observations.push((machine, observation));
            }
        }
        // OPS-32: a later read can interrupt the pass. Previously observed present states
        // remain usable, but none of this pass's absences may be recorded on a throttle.
        complete &= !throttled;
        for (machine, (gone, resource, at, source)) in observations {
            if gone && !complete {
                continue;
            }
            let id = machine["id"].as_str().context("machine id")?.to_owned();
            let tenant = machine["tenant_id"]
                .as_str()
                .context("machine tenant")?
                .to_owned();
            self.transaction(component,move|tx|{let id=id.clone();let tenant=tenant.clone();let resource=resource.clone();Box::pin(async move{
                    crate::ledger::serialize(tx,&[&tenant]).await?;
                    if pay_first && (gone || resource["present"]==true) {
                        let evidence = json!({"source":source,"present":!gone,"observed_at":at,
                            "state":resource["state"],"expires":resource["expires"],
                            "http_status":if gone {Some(404)} else {None}});
                        tx.record_pay_first_observation(&id,&evidence,&at).await?;
                    }
                    if gone {tx.record_gone(&id,&at).await?;} else if !pay_first && resource["present"]==true {
                        tx.rows("UPDATE provisiond.machines SET state=$2,state_observed_at=$3::text::timestamptz WHERE id=$1::text::uuid AND meter_stopped_at IS NULL AND (state_observed_at IS NULL OR state_observed_at<=$3::text::timestamptz) RETURNING id",&[&id,&resource["state"].as_str().unwrap_or("unknown"),&at.to_rfc3339()]).await?;
                    }
                    Ok(())
                })}).await?;
        }
        for external in resources.keys().filter(|id| !known.contains(*id)) {
            component.trace(json!({"event":"unrecorded_provider_resource","provider_account":account,"external_id":external,"auto_attached":false}));
        }
        if complete {
            let account = account.to_owned();
            self.transaction(component,move|tx|{let account=account.clone();Box::pin(async move {
                tx.rows("INSERT INTO provisiond.recovery_account_passes(incident_id,provider_account,first_completed_at) SELECT id,$1,transaction_timestamp() FROM provisiond.recovery_incidents WHERE closed_at IS NULL ON CONFLICT(incident_id,provider_account) DO UPDATE SET second_completed_at=CASE WHEN $2 THEN COALESCE(provisiond.recovery_account_passes.second_completed_at,EXCLUDED.first_completed_at) ELSE provisiond.recovery_account_passes.second_completed_at END RETURNING incident_id", &[&account,&recovery_absence]).await?;
                Ok(())
            })}).await?;
        }
        // OPS-32 (ADR-0056): "Only a complete account pass deletes a key." A pass that yielded to
        // `rate_limited`, or whose listing was incomplete, reports and deletes nothing and leaves
        // every key to the next complete pass.
        if complete {
            self.sweep_cleanup(
                component,
                d,
                descriptor,
                account,
                &resources,
                &known,
                keys.as_deref(),
            )
            .await?;
        }
        component.trace(json!({"event":"account_pass_complete","provider_account":account,"complete":complete,"resources":resources.len()}));
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    async fn sweep_cleanup(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        account: &str,
        resources: &BTreeMap<String, Value>,
        known: &std::collections::BTreeSet<String>,
        keys: Option<&[Value]>,
    ) -> Result<()> {
        let has_registration_ids = d.driver(account)?.has_key_registration_ids(descriptor);
        let (reports, deletions) = self
            .cleanup_verdicts(
                component,
                account,
                resources,
                known,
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
        for command in deletions {
            let reply = self
                .reconciliation_call(component, d, descriptor, "/keys/delete", &command)
                .await?;
            component.trace(json!({"event":"temporary_key_delete","provider_account":account,
                "operation":command["operation"],"key_id":command["key_id"],
                "outcome":match &reply {Ok(_) => json!("gone"), Err(error) => error.0["kind"].clone()}}));
            // OPS-32: a delete into the throttle stops this pass's deletions; the next complete
            // pass lists and decides again. A delete answered already-gone is a success (OPS-11).
            if reply.is_err_and(|error| error.0["kind"] == "rate_limited") {
                break;
            }
        }
        Ok(())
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
    ) -> Result<(Vec<Value>, Vec<Value>)> {
        let mut reports: Vec<Value> = resources
            .iter()
            .filter(|(id, _)| !known.contains(*id))
            .map(|(id, resource)| {
                json!({"kind":"machine","resource":id,"details":{"provider_account":account,
                    "resource_kind":"machine","external_id":id,"channel":resource["channel"]}})
            })
            .collect();
        let mut deletions = Vec::new();
        let Some(keys) = keys else {
            return Ok((reports, deletions));
        };
        let tag = |key: &Value| {
            key["operation"]
                .as_str()
                .and_then(|s| uuid::Uuid::parse_str(s).ok())
                .map(|id| id.to_string())
        };
        let registration_id = |key: &Value| {
            has_registration_ids
                .then(|| crate::store::registration_id(&key["id"]))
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
        Ok((reports, deletions))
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
        let wait =
            chrono::DateTime::parse_from_rfc3339(row["wait_ended"].as_str().context("wait end")?)?;
        let age = (chrono::Utc::now() - wait.with_timezone(&chrono::Utc)).num_milliseconds();
        let negative = descriptor["negative_seconds"].as_i64().unwrap_or(60) * 1000;
        let visibility = row["effective_visibility"]
            .as_f64()
            .context("visibility window")?
            * 1000.0;
        // PRV-36: no resolution read before the effective window from wait end.
        if (age as f64) < visibility {
            return Ok(());
        }
        let mut resources = BTreeMap::new();
        let mut complete_matches = std::collections::BTreeSet::new();
        let mut authoritative = row["correlator_kind"] == "operation_uuid"
            && row["correlator_value"].is_string()
            && descriptor["correlator"] == "operation_id";
        let order_channel = row["request_summary"]["correlator"]["channel"].as_str();
        let mut searched_channels = std::collections::BTreeSet::new();
        let mut progress_channels = std::collections::BTreeSet::new();
        // OPS-13/27: retained safe identities are evidence, separate from this
        // pass's authority/cardinality verdict. Partial rereads cannot erase them.
        let mut identifiers = std::collections::BTreeSet::new();
        for prior in [
            &row["error"]["details"]["provider_identifiers"]["reconciliation"],
            &row["error"]["details"]["reconciliation"]["provider_identifiers"],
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
            let channels = descriptor["channels"].as_array().context("channels")?;
            // CNF-281: isolate a driver that declares both channels but searches only the first.
            let channel_limit = if crate::store::test_defect("w6_one_channel") {
                1
            } else {
                channels.len()
            };
            for channel in channels.iter().take(channel_limit) {
                let channel_name = channel.as_str().context("ordering channel")?;
                searched_channels.insert(channel_name);
                let found=self.reconciliation_call(component, d, descriptor,"/search",&json!({"account":account,"operation":id,"correlator":row["correlator_value"],"channel":channel,"resolution":true})).await?;
                match found {
                    Ok(found) => {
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
                                        resources.insert(external.to_owned(), resource.clone());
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
                    Err(error) => {
                        authoritative = false;
                        component.trace(json!({"event":"resolution_read_refused","operation":id,"channel":channel,"kind":error.0["kind"]}));
                    }
                }
            }
        }
        // CNF-281/PRV-38: a complete current listing may still omit the licensed channel.
        // OPS-27/33: coverage gates settlement without discarding positive evidence.
        let covered_order_channel =
            order_channel.is_some_and(|name| searched_channels.contains(name));
        let can_resolve = authoritative && covered_order_channel;
        let confirmed_duplicate = complete_matches.len() > 1;
        let previous = &row["error"]["details"]["reconciliation"];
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
        // OPS-27: two distinct exact matches from authoritative replies disprove
        // a single match even if a different channel is incomplete or unavailable.
        let single_match = if confirmed_duplicate {
            false
        } else if authoritative && (covered_order_channel || !resources.is_empty()) {
            resources.len() == 1
        } else {
            previous["single_match"] == true
                || previous["authoritative"] == true && previous["matches"] == 1
        };
        self.reconciliation_read_boundary(component, id).await?;
        let evidence = json!({"source":"all_channel_search","authoritative":can_resolve,"matches":resources.len(),"provider_identifiers":identifiers,"in_progress":in_progress,"in_progress_channels":progress_evidence,"single_match":single_match});
        component.trace(json!({"event":"resolution_search","operation":id,"evidence":evidence}));
        let mut resolution = None;
        if can_resolve && resources.len() == 1 && !in_progress {
            let external = resources.keys().next().context("matched resource")?;
            if let Ok(machine)=self.reconciliation_call(component, d, descriptor,"/get",&json!({"account":account,"operation":id,"external_id":external,"resolution":true})).await? {
                let observed_at=chrono::Utc::now();
                if machine["present"]==true && machine["external_id"]==*external && machine["account"]==account && (machine["correlator"]==row["correlator_value"] || crate::store::test_defect("w6_non_exact")) {
                    let date=self.reconciliation_call(component, d, descriptor,"/constraints",&json!({"account":account,"operation":id,"external_id":external,"resolution":true})).await?.ok().and_then(|v|v["earliest_cancellation_date"].as_str().map(str::to_owned));
                    resolution=Some(Resolution{id:id.into(),tenant:tenant.into(),verb:"observed".into(),resolver:"engine".into(),automatic:true,evidence:evidence.clone(),machine,earliest_date:date,observed_at});
                } else if machine.is_null() || machine["present"]==false && machine["external_id"]==*external && machine["account"]==account {
                    resolution=Some(Resolution{id:id.into(),tenant:tenant.into(),verb:"absent".into(),resolver:"engine".into(),automatic:true,evidence:json!({"search":evidence,"direct_absence":true,"setup_fee_charged":resources[external]["setup_fee_charged"],"first_unit_charged":resources[external]["first_unit_charged"]}),machine:Value::Null,earliest_date:None,observed_at});
                }
            }
        } else if can_resolve && resources.is_empty() && !in_progress && age >= negative {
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
        if let Some(resolution) = resolution {
            let operation = resolution.id.clone();
            let verb = resolution.verb.clone();
            let affected = self
                .transaction(component, move |tx| {
                    let r = resolution.clone();
                    Box::pin(async move { tx.resolve(&r).await })
                })
                .await?;
            component.trace(json!({"event":"resolution_recorded","operation":operation,"resolution":verb,"affected":affected}));
        } else {
            // Positive, in-progress evidence is never a negative timeout.
            let id = id.to_owned();
            let tenant = tenant.to_owned();
            self.transaction(component,move |tx|{let id=id.clone();let tenant=tenant.clone();let evidence=evidence.clone();Box::pin(async move{
                crate::ledger::serialize(tx,&[&tenant]).await?;
                let ids=evidence["provider_identifiers"].to_string();
                tx.rows("UPDATE provisiond.operations SET resolution_attempted_at=clock_timestamp(),error=jsonb_set(error,'{details}',COALESCE(error->'details','{}')||jsonb_build_object('reconciliation', $2::text::jsonb,'provider_identifiers',COALESCE(error->'details'->'provider_identifiers','{}')||jsonb_build_object('reconciliation',$3::text::jsonb))),updated_at=CASE WHEN error->'details'->'reconciliation' IS DISTINCT FROM $2::text::jsonb THEN clock_timestamp() ELSE updated_at END,revision=revision+CASE WHEN error->'details'->'reconciliation' IS DISTINCT FROM $2::text::jsonb THEN 1 ELSE 0 END WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL RETURNING id",&[&id,&evidence.to_string(),&ids]).await?;
                Ok(())
            })}).await?;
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
