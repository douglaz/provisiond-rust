//! OPS-43 ordered first-refusal dispatch and OPS-27 independent verification.
use super::credentials::Credential;
use super::provider::{Client, Driver};
use super::*;
use crate::{
    pricing,
    wire::{self, Error, Reason},
};
use std::collections::BTreeSet;
pub struct Dispatcher {
    drivers: BTreeMap<String, Driver>,
    // PRV-41: one entry per account; accounts configured with one credential share its state.
    credentials: BTreeMap<String, Arc<Credential>>,
    pub(super) catalog: BTreeMap<String, Value>,
}
impl Dispatcher {
    pub async fn load(engine: &Arc<Engine>) -> Result<Self> {
        let v = engine.configuration().await?;
        if crate::entry::internal_test()? {
            let accounts = v.as_object().context("configured descriptors")?;
            crate::entry::internal_test_accounts(accounts.iter())?;
        }
        let mut catalog = BTreeMap::new();
        let mut drivers = BTreeMap::new();
        let mut shared: BTreeMap<String, Vec<String>> = BTreeMap::new();
        let component = engine.component();
        for (account, config) in v.as_object().context("configured descriptors")? {
            let (descriptor, driver) = Driver::configured(&component, account, config)?;
            if pricing::pay_first(&descriptor) {
                component.trace(json!({"event":"lnvps_descriptor","provider_account":account,
                    "capabilities":descriptor["capabilities"],"stop_cost":descriptor["stop_cost"],
                    "delete_shape":descriptor["delete_shape"],"delete_seconds":descriptor["delete_seconds"]}));
            }
            shared
                .entry(driver.credential_id(account, &descriptor))
                .or_default()
                .push(account.clone());
            drivers.insert(account.clone(), driver);
            catalog.insert(account.clone(), descriptor);
        }
        // D-151/152: a project has one account, because each account has caps of its own.
        let mut markers = BTreeSet::new();
        for accounts in shared.values() {
            for marker in accounts
                .iter()
                .filter_map(|account| catalog[account]["project_marker"].as_str())
            {
                ensure!(
                    accounts.len() == 1 && markers.insert(marker),
                    "two provider accounts have the same project"
                );
            }
        }
        let pay_first = catalog.iter().filter(|(_, d)| pricing::pay_first(d));
        engine.pay_first_accounts(pay_first.map(|(account, _)| account.clone()).collect())?;
        // LDG-59/64, OVR-19: the maximum tolerated outage is one duration for the deployment.
        let bounds: BTreeSet<_> = catalog
            .values()
            .filter(|descriptor| !pricing::pay_first(descriptor))
            .map(|descriptor| descriptor["max_rate_outage_seconds"].as_i64())
            .collect();
        ensure!(
            bounds.len() <= 1,
            "every provider account must state the same max_rate_outage_seconds"
        );
        let credentials = shared
            .into_values()
            .flat_map(|accounts| {
                let credential = Arc::new(Credential::new(accounts.clone()));
                accounts.into_iter().map(move |a| (a, credential.clone()))
            })
            .collect();
        Ok(Self {
            drivers,
            credentials,
            catalog,
        })
    }

    pub fn accounts(&self) -> impl Iterator<Item = &String> {
        self.catalog.keys()
    }

    pub(super) fn credential(&self, account: &str) -> Result<&Credential> {
        self.credentials
            .get(account)
            .map(Arc::as_ref)
            .context("missing configured credential")
    }

    pub(super) fn driver(&self, account: &str) -> Result<&Driver> {
        self.drivers
            .get(account)
            .context("missing configured driver")
    }
}
impl Engine {
    /// OPS-49: each preflight SELECT is a complete autocommit store unit.
    /// Release its session before backoff; never repeat any provider I/O here.
    /// OPS-21: cancelling a read is safe (unlike a sent COMMIT) and stops dispatch.
    pub(super) async fn preflight_value(
        &self,
        c: &Claim,
        component: &Component,
        e: &Execution,
        site: &str,
        sql: &str,
        params: &[crate::store::Param<'_>],
    ) -> Result<Value> {
        let mut tries = Tries::new(
            self,
            component,
            "preflight store retry exhausted; no worker classification",
        );
        let running = || match e.stopped.load(Ordering::Acquire) {
            true => Err(ExecutionStopped.into()),
            false => Ok(()),
        };
        loop {
            running()?;
            let started = Instant::now();
            let result = tokio::select! {
                biased;
                _ = async {while !e.stopped.load(Ordering::Acquire) {tokio::time::sleep(Duration::from_millis(1)).await;}} => return Err(ExecutionStopped.into()),
                result = component.value(sql, params) => result,
            };
            running()?;
            let error = match result {
                Ok(value) => return Ok(value),
                Err(error) => error,
            };
            if error.downcast_ref::<FatalEngine>().is_some() {
                return Err(error);
            }
            let Some(class) = error_class(&error) else {
                return Err(error);
            };
            tries.error = Some(error);
            let read = json!({"operation":c.id,"claim_number":c.number,"site":site,"external_call_repeated":false});
            let event = |name| {
                let mut event = read.clone();
                event["event"] = json!(name);
                event
            };
            let next = tries.next(
                class,
                started.elapsed(),
                Duration::ZERO,
                event("preflight_read_retry"),
                running,
            );
            if let Err(error) = next.await {
                if error.is::<FatalEngine>() {
                    let mut exhausted = event("preflight_read_exhausted");
                    exhausted["spent_ms"] = json!(tries.spent_ms());
                    exhausted["bound_ms"] = json!(self.retry_bound.as_millis());
                    component.trace(exhausted);
                }
                return Err(error);
            }
        }
    }
    pub async fn dispatch_next(self: &Arc<Self>, dispatcher: &Arc<Dispatcher>) -> Result<()> {
        if self.worker_slots.available_permits() == 0 {
            return Ok(());
        }
        if let Some(c) = self.claim().await? {
            if !matches!(c.kind.as_str(), "create" | "delete") {
                self.settle(
                    &c,
                    &Outcome::Settled {
                        status: "failed".into(),
                        result: Value::Null,
                        error: Error::new(
                            "unsupported",
                            "operation outside local dispatcher",
                            false,
                            json!({"provider_account":null,"capability":c.kind}),
                        )
                        .0,
                    },
                )
                .await?;
                return Ok(());
            }
            self.execute_order(&c.id, dispatcher.clone()).await?;
        }
        Ok(())
    }
    async fn execute_order(self: &Arc<Self>, id: &str, dispatcher: Arc<Dispatcher>) -> Result<()> {
        self.observe_lock().await?;
        self.database.ensure_new_work()?;
        let execution = Arc::new(Execution::default());
        let (claim, component, outcome, slot) = {
            let mut workers = self.workers.lock().expect("workers");
            let w = workers.get_mut(id).context("worker")?;
            ensure!(
                w.execution.is_none() && w.record.is_none(),
                "worker already executing"
            );
            w.execution = Some(execution.clone());
            (
                w.claim.clone(),
                w.component.clone(),
                w.outcome.clone(),
                w.slot.clone(),
            )
        };
        let engine = self.clone();
        self.process.submit(async move{
   let _execution_slot=slot;
   let returned=if claim.kind=="delete" {Box::pin(engine.run_delete(&claim,&component,&execution,&dispatcher)).await} else {Box::pin(engine.run_order(&claim,&component,&execution,&dispatcher)).await};
   match returned{
    Ok(Some(value))=>{*outcome.lock().expect("outcome")=Some(value);component.trace(json!({"event":"execute_returned","operation":claim.id,"claim_number":claim.number}));}
    Ok(None)=>{execution.done.store(true,Ordering::Release);engine.retire(&claim.id,claim.number);return;}
    Err(error) if error.downcast_ref::<ExecutionStopped>().is_some()=>{},
    Err(error) if error.downcast_ref::<FatalEngine>().is_some()=>{engine.database.fatal("dispatch store supervision failed");},
    Err(error)=>{
     let mut error=error.downcast_ref::<Error>().cloned().unwrap_or_else(||Error::new("internal","worker could not complete",true,json!({}))).0;
     // PRV-5/OPS-11: keep the driver's status and acceptance evidence through settlement. A
     // delete's position is its stored marker, which its settlement reads.
     let settled=if claim.kind=="delete" {Outcome::DeleteFailure{error}} else {
         let status=provider::settle_failure(&mut error,execution.dispatched.load(Ordering::Acquire),"create_machine");
         // OPS-21: interrupted verification also carries the order and key evidence.
         if status=="needs_reconciliation" && error["details"]["reason"]=="cut_off" {
             execution.evidence.lock().expect("mutation evidence").add_to(&mut error["details"]);
         }
         Outcome::Settled{status:status.into(),result:Value::Null,error}
     };
     *outcome.lock().expect("outcome")=Some(settled);
    }
   }
   execution.done.store(true,Ordering::Release);
   let should_settle={let workers=engine.workers.lock().expect("workers");workers.get(&claim.id).is_some_and(|w|w.claim.number==claim.number&&w.record.is_none()&&w.outcome.lock().expect("outcome").is_some())};
   if should_settle{let _=engine.start_settlement(&claim.id);}
  })?;
        Ok(())
    }
    pub(super) async fn order_step(
        &self,
        c: &Claim,
        component: &Component,
        e: &Execution,
        step: u8,
    ) -> Result<()> {
        if e.stopped.load(Ordering::Acquire) {
            return Err(ExecutionStopped.into());
        }
        component.trace(
            json!({"event":"dispatch_step","operation":c.id,"claim_number":c.number,"step":step}),
        );
        #[cfg(feature = "store-test-hooks")]
        if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
            let path = std::path::Path::new(&root).join(format!("hold-step-{step}"));
            if path.exists() {
                component.trace(json!({"event":"dispatch_step_held","operation":c.id,"step":step}));
                while path.exists() {
                    if e.stopped.load(Ordering::Acquire) {
                        return Err(ExecutionStopped.into());
                    }
                    tokio::time::sleep(Duration::from_millis(2)).await;
                }
            }
            if std::path::Path::new(&root)
                .join(format!("fail-step-{step}"))
                .exists()
            {
                return Err(Error::new(
                    "network",
                    "controlled worker failure",
                    true,
                    json!({"accepted":null}),
                )
                .into());
            }
        }
        Ok(())
    }
    async fn run_order(
        &self,
        c: &Claim,
        component: &Component,
        e: &Execution,
        d: &Dispatcher,
    ) -> Result<Option<Outcome>> {
        self.order_step(c, component, e, 1).await?;
        let data=self.preflight_value(c,component,e,"account","SELECT jsonb_build_object('request',o.request,'summary',o.request_summary,'account',o.provider_account,'status',s.status,'admitted_sats',o.admitted_sats)::text FROM provisiond.operations o LEFT JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account WHERE o.id::text=$1",&[&c.id]).await?;
        if data["status"] != "healthy" {
            return Err(Error::conflicting(
                if data["status"] == "terminated" {
                    Reason::AccountTerminated
                } else {
                    Reason::State
                },
                "provider account unavailable",
                data["status"] != "terminated",
            )
            .into());
        }
        let tenant_status=self.preflight_value(c,component,e,"tenant","SELECT COALESCE((SELECT to_jsonb(status) FROM provisiond.tenants WHERE id=$1),'null'::jsonb)::text",&[&c.tenant]).await?;
        if tenant_status == "suspended" {
            return Err(Error::conflict(Reason::TenantSuspended).into());
        }
        let account = data["account"].as_str().context("account")?;
        let descriptor = d.catalog.get(account).context("configured descriptor")?;
        self.order_step(c, component, e, 2).await?;
        let closure=self.preflight_value(c,component,e,"channel","SELECT COALESCE((SELECT greatest(0,ceil(extract(epoch FROM closed_until-clock_timestamp())*1000))::bigint FROM provisiond.channel_closures WHERE provider_account=$1 AND channel=$2),0)::text",&[&account,&descriptor["channel"].as_str()]).await?;
        if closure.as_i64().unwrap_or(0) > 0 {
            return Err(Error::new(
                "rate_limited",
                "ordering channel closed",
                true,
                json!({"retry_after_ms":closure}),
            )
            .into());
        }
        self.order_step(c, component, e, 3).await?;
        let r = &data["request"];
        let summary = &data["summary"];
        wire::validate_create(r, pricing::wind_seconds(descriptor)?)?;
        validate_admission_fields(summary, r, account, &data["admitted_sats"]).map_err(|_| {
            Error::conflicting(
                Reason::IncompleteRecord,
                "incomplete admission record",
                true,
            )
        })?;
        let accepted = &summary["offer"]["accepted_terms"]["offer"];
        crate::terms::validate_included_install(r, accepted)?;
        wire::least(if summary["offer"]["machine_kind"] == "bare_metal" {
            if wire::ready_by(r).is_some() && r["ready_by"] == summary["ready_by"] {
                vec![]
            } else {
                vec!["/ready_by".into()]
            }
        } else if r.get("ready_by").is_some() {
            vec!["/ready_by".into()]
        } else {
            vec![]
        })?;
        let kind = summary["offer"]["machine_kind"]
            .as_str()
            .filter(|s| matches!(*s, "virtual" | "bare_metal"));
        if kind.is_none()
            || !accepted.is_object()
            || !summary["setup_fee"]["native_minor"].is_i64()
            || !summary["offer"]["billing_unit_seconds"].is_i64()
            || !accepted["recurring_price"].is_string()
            || !accepted["setup_fee"].is_string()
            || !accepted["billing_unit"].is_object()
        {
            return Err(Error::conflicting(
                Reason::IncompleteRecord,
                "incomplete admission record",
                true,
            )
            .into());
        }
        let cap = pricing::capability(kind.expect("validated kind"));
        if !pricing::has(descriptor, cap) {
            return Err(Error::new(
                "unsupported",
                "ordering capability unavailable",
                false,
                json!({"provider_account":account,"capability":cap}),
            )
            .into());
        }
        self.order_step(c, component, e, 4).await?;
        if !pricing::has(descriptor, "list_offers") {
            return Err(Error::new(
                "unsupported",
                "listing unavailable",
                false,
                json!({"provider_account":account,"capability":"list_offers"}),
            )
            .into());
        }
        let robot = descriptor["kind"] == crate::terms::ROBOT;
        if robot && super::provider::robot::ssh::checked_keys(&r["ssh_public_keys"]).is_err() {
            wire::least(vec!["/ssh_public_keys".into()])?;
        }
        let offers = self
            .credential_read(
                component,
                d,
                descriptor,
                "/offers",
                &json!({"account":account,"operation":c.id,
                    "offer_id":robot.then_some(&r["offer"])}),
                e.into(),
            )
            .await??;
        self.order_step(c, component, e, 5).await?;
        let current = offers
            .as_array()
            .and_then(|a| a.iter().find(|o| o["id"] == r["offer"]));
        if !current.is_some_and(|o| {
            Some(o["kind"].as_str().unwrap_or("")) == kind && crate::terms::sellable(o, descriptor)
        }) {
            if robot || current.is_some_and(|offer| offer["sold_out"] == true) {
                return Err(Error::sold_out().into());
            }
            return Err(Error::new(
                "invalid_request",
                "offer not sellable",
                false,
                json!({"reason":"offer_not_sellable"}),
            )
            .into());
        }
        let mut current = current.context("current offer")?.clone();
        current["billing_unit"] = pricing::declared_billing_unit(&current, descriptor)
            .context("current billing unit")?
            .clone();
        let current = &current;
        self.order_step(c, component, e, 6).await?;
        let terms = &summary["offer"]["accepted_terms"];
        // OPS-43 / WIR-30: preserve the traffic bound disclosed at acceptance.
        if pricing::declared_traffic(current, descriptor)
            != pricing::declared_traffic(accepted, &terms["pricing_descriptor"])
        {
            return Err(Error::conflict(Reason::State).into());
        }
        let pay_first = pricing::pay_first(descriptor);
        if pay_first
            && current["id"]
                .as_str()
                .is_some_and(|id| id.starts_with("custom:"))
            && current["metadata"]["custom_spec"] != accepted["metadata"]["custom_spec"]
        {
            return Err(Error::conflict(Reason::State).into());
        }
        if let Some(error) = Client::price_moved(
            current,
            accepted,
            &terms["pricing_descriptor"],
            &terms["rate"],
            r["runway_seconds"].as_i64().context("accepted runway")?,
            data["admitted_sats"].as_i64().context("admitted reserve")?,
        )? {
            return Err(error.into());
        }
        // D-152: the caps count the accepted price, so nothing is ordered at a higher one.
        if pricing::dearer(current, accepted)? {
            return Err(Error::new(
                "conflict",
                "native price moved",
                true,
                json!({"reason":"price_moved","shortfall_native":0,"currency":current["currency"]}),
            )
            .into());
        }
        self.order_step(c, component, e, 7).await?;
        let driver = d.driver(account)?;
        driver.validate(r, descriptor, current, &c.id)?;
        let template = if pay_first {
            Some(super::pay_first::Terms::new(r, terms, current, descriptor)?)
        } else {
            None
        };
        self.order_step(c, component, e, 8).await?;
        let channel = descriptor["channel"].as_str().context("ordering channel")?;
        if !pay_first && crate::store::test_defect("w4_ack") {
            driver.call(component,descriptor,"/order",&json!({"account":account,"operation":c.id,"correlator":c.id,"channel":descriptor["channel"],"request":r})).await?;
            component.trace(json!({"event":"defect_ack_boundary_bypassed","operation":c.id}));
        }
        let claim = c.clone();
        let licensed_channel = channel.to_owned();
        let without_correlator = pay_first || robot;
        let licensed = self
            .transaction_stoppable(
                component,
                &mut move |tx| {
                    let claim = claim.clone();
                    let channel = licensed_channel.clone();
                    Box::pin(
                        async move { tx.license_order(&claim, &channel, without_correlator).await },
                    )
                },
                Some(&e.stopped),
                None,
            )
            .await?;
        if !licensed {
            component.trace(json!({"event":"dispatch_license_refused","operation":c.id,"claim_number":c.number}));
            return Ok(None);
        }
        component.trace(json!({"event":"dispatch_license_acknowledged","operation":c.id,"claim_number":c.number}));
        self.order_step(c, component, e, 9).await?;
        if let Some(terms) = template {
            return Box::pin(self.run_pay_first(c, component, e, d, account, terms))
                .await
                .map(Some);
        }
        // OPS-21: same arbitration as the W3 executor; position changes at invocation.
        let forwarded: serde_json::Map<String, Value> = [
            "offer",
            "acknowledge_purchase",
            "hostname",
            "region",
            "image",
            "ssh_public_keys",
            "user_data",
            "labels",
            "provider_options",
        ]
        .into_iter()
        .filter_map(|key| r.get(key).map(|value| (key.to_owned(), value.clone())))
        .collect();
        let mut command = json!({"account":account,"operation":c.id,"correlator":c.id,"channel":channel,"request":forwarded});
        if robot {
            // RSC-47: the ordering channel never needs the customer's install inputs.
            for key in [
                "hostname",
                "image",
                "ssh_public_keys",
                "user_data",
                "labels",
            ] {
                command["request"]
                    .as_object_mut()
                    .expect("forwarded request")
                    .remove(key);
            }
            command["ready_by"] = summary["ready_by"].clone();
            // PRV-26/32: Robot attributes the order through the fingerprint on
            // its transaction. The verifier can keep an accepted delivery open
            // independently of this worker and its short request deadline.
            let registration = self
                .credential_mutation(c, component, d, "/keys", &command, e)
                .await?;
            self.test_hold("hold-robot-key", &c.id).await?;
            let fingerprint = registration["fingerprint"]
                .as_str()
                .context("Robot fingerprint")?
                .to_owned();
            let (claim, licensed_channel, recorded) =
                (c.clone(), channel.to_owned(), fingerprint.clone());
            let bound = self
                .transaction_stoppable(
                    component,
                    &mut move |tx| {
                        let (claim, channel, fingerprint) =
                            (claim.clone(), licensed_channel.clone(), recorded.clone());
                        Box::pin(async move {
                            tx.record_order_fingerprint(
                                &claim.id,
                                claim.number,
                                &fingerprint,
                                &channel,
                            )
                            .await
                        })
                    },
                    Some(&e.stopped),
                    None,
                )
                .await?;
            if !bound {
                return Err(provider::not_sent("conflict", "state").into());
            }
            e.evidence.lock().expect("mutation evidence").fingerprint = Some(fingerprint.clone());
            let reply = match self
                .credential_mutation(c, component, d, "/order", &command, e)
                .await
            {
                Err(mut error) => {
                    if let Some(error) = error.downcast_mut::<Error>() {
                        error.0["details"]["key_fingerprint"] = json!(fingerprint);
                    }
                    if error
                        .downcast_ref::<Error>()
                        .is_some_and(|e| provider::order_refused(&e.0))
                    {
                        command["key_id"] = json!(fingerprint);
                        let _ = self
                            .credential_mutation(c, component, d, "/keys/delete", &command, e)
                            .await;
                    }
                    return Err(error);
                }
                Ok(reply) => reply,
            };
            self.test_hold("hold-robot-order", &c.id).await?;
            if reply["cancelled"] == true {
                return Ok(Some(Outcome::Settled {
                    status: "failed".into(),
                    result: Value::Null,
                    error: Error::new(
                        "provider",
                        "Robot cancelled the order",
                        false,
                        json!({"status":201,"accepted":true,"reason":"order_cancelled"}),
                    )
                    .0,
                }));
            }
            let matched = reply["delivery_pending"] == true;
            return Err(Error::new(
                "provider",
                "Robot is delivering the server",
                false,
                json!({"accepted":true,"key_fingerprint":fingerprint,"reconciliation":{"in_progress":matched,
                    "in_progress_channels":if matched { json!([channel]) } else { json!([]) }}}),
            )
            .into());
        }
        // PRV-9 temporary-key mode is a real branch; it is separately exercised.
        let owned_key = if descriptor["temporary_keys"] == true {
            let key = self
                .credential_mutation(c, component, d, "/keys", &command, e)
                .await?;
            // PRV-9 (ADR-0056): bind the registration to this operation by the identifier the
            // provider acknowledged as this operation's, before any order. A fingerprint-only
            // provider may acknowledge ownership for pre-acceptance cleanup but cannot bind.
            let has_registration_ids = driver.has_key_registration_ids(descriptor);
            let registration = super::keys::registration_id(&key["id"]);
            let owned = key["owned"] == true;
            if owned
                && has_registration_ids
                && let Some(registration) = &registration
            {
                let (claim, registration) = (c.clone(), registration.clone());
                let recorded = self
                    .transaction_stoppable(
                        component,
                        &mut move |tx| {
                            let (claim, registration) = (claim.clone(), registration.clone());
                            Box::pin(async move {
                                tx.record_temporary_key(&claim.id, claim.number, &registration)
                                    .await
                            })
                        },
                        Some(&e.stopped),
                        None,
                    )
                    .await?;
                if !recorded {
                    return Err(Error::conflict(Reason::State).into());
                }
            }
            // The order names the registration that is now bound to this operation.
            command["key_id"] = json!(registration);
            owned.then(|| {
                let mut delete = command.clone();
                delete["key_id"] =
                    json!(registration.or_else(|| key["fingerprint"].as_str().map(str::to_owned)));
                delete
            })
        } else {
            None
        };
        let reply = match self
            .credential_mutation(c, component, d, "/order", &command, e)
            .await
        {
            Ok(reply) => reply,
            Err(error) => {
                // OPS-12/49 sensitivity control: deliberately repeat an
                // uncertain mutation only in an isolated fixture build.
                #[cfg(feature = "store-test-hooks")]
                if crate::store::test_defect("w5_blind_retry")
                    || crate::store::test_defect("w6_blind_repeat")
                {
                    component.trace(json!({"event":"defect_provider_retry","operation":c.id}));
                    let _permit = component.external(crate::store::ExternalKind::Provider)?;
                    let _ = driver.call_entered(descriptor, "/order", &command).await;
                }
                // PRV-9/OPS-12: this create's one delete, which may name a fingerprint. Only the
                // sweep can repeat a deletion, and it names a store-bound registration identifier.
                if let Some(delete) = &owned_key
                    && error
                        .downcast_ref::<Error>()
                        .is_some_and(|error| provider::order_refused(&error.0))
                {
                    let _ = self
                        .credential_mutation(c, component, d, "/keys/delete", delete, e)
                        .await;
                }
                return Err(error);
            }
        };
        ensure!(reply["accepted"] == true, "order acceptance absent");
        // OPS-13/PRV-5: accepted reply and later reads are surviving evidence,
        // including when malformed data would otherwise become an untyped error
        // at execute_order's handoff. No identifier here authorizes settlement.
        let mut identifiers = ProviderIdentifiers::default();
        identifiers.remember("order_reply", &reply);
        let verification = async {
        let mut resources = BTreeMap::new();
        for declared in descriptor["ordering_channels"]
            .as_array()
            .context("reachable ordering channels")?
        {
            let channel = &declared["name"];
            let found=self.credential_read(component,d,descriptor,"/search",&json!({"account":account,"operation":c.id,"correlator":c.id,"channel":channel}),e.into()).await?.map_err(|mut error| {error.0["details"]["accepted"]=json!(true);error})?;
            if let Some(resources) = found["resources"].as_array() {
                for resource in resources {
                    identifiers.remember("search", resource);
                }
            }
            if found["authoritative"] != true {
                return Err(Error::new(
                    "provider",
                    "non-authoritative verification",
                    false,
                    json!({"accepted":true}),
                )
                .into());
            }
            for resource in found["resources"].as_array().context("search resources")? {
                if resource["correlator"]!=c.id || resource["account"]!=account || resource["channel"]!=*channel {
                    return Err(Error::new("provider","non-exact correlator evidence",false,json!({"accepted":true})).into());
                }
                resources.insert(
                    resource["external_id"]
                        .as_str()
                        .context("resource id")?
                        .to_owned(),
                    resource.clone(),
                );
            }
        }
        if resources.len() != 1 {
            return Err(Error::new(
                "provider",
                "verification did not find exactly one resource",
                false,
                json!({"accepted":true,"matches":resources.len()}),
            )
            .into());
        }
        let external = resources.keys().next().context("resource")?;
        // PRV-26: the order's reply named its machine. Another one with the same label is not it.
        if external_id(&reply).is_some_and(|ordered| ordered != external) {
            return Err(Error::new(
                "provider",
                "verification found another resource than the order's",
                false,
                json!({"accepted":true}),
            )
            .into());
        }
        identifiers.single_match = identifiers.by_source.get("search").is_some_and(|ids| ids.contains(external));
        let machine = self.credential_read(
            component, d, descriptor, "/get",
            &json!({"account":account,"operation":c.id,"external_id":external}), e.into(),
        ).await?.map_err(|mut error| {
            error.0["details"]["accepted"] = json!(true);
            error
        })?;
        identifiers.remember("get", &machine);
        // WIR-11/STO-48: this read establishes state. OPS-21/49 retain its
        // instant with the verified outcome across constraint I/O and settlement.
        let observed_at = chrono::Utc::now();
        if machine["present"] != true || machine["account"]!=account || machine["external_id"]!=*external || machine["correlator"]!=c.id {
            return Err(Error::new(
                "provider",
                "resource presence unconfirmed",
                false,
                json!({"accepted":true}),
            )
            .into());
        }
        // PRV-13c: one post-confirmation read. Failure leaves null, never reclassifies success.
        let constraints = self.credential_read(
            component, d, descriptor, "/constraints",
            &json!({"account":account,"operation":c.id,"external_id":external}), e.into(),
        ).await;
        let date = match constraints {
            Ok(result) => result.ok().and_then(|v| v["earliest_cancellation_date"].as_str().map(str::to_owned)),
            Err(error) if error.downcast_ref::<ExecutionStopped>().is_some() => None,
            Err(error) => return Err(error),
        };
        component.trace(json!({"event":"provider_verified","operation":c.id,"matches":1,"direct_read":true,"post_order_read":date.is_some(),"state_observed_at":observed_at.to_rfc3339()}));
        Ok(Some(Outcome::VerifiedCreateDetails {
            external_id: external.clone(),
            earliest_date: date,
            machine,
            observed_at,
        }))
        }.await;
        verification.map_err(|error| identifiers.failure(error))
    }
}

/// OPS-13, DOM-18, WIR-10b: only safe opaque identifiers, labeled by observation
/// source. Keep distinct observations rather than replacing the accepted reply.
#[derive(Default)]
struct ProviderIdentifiers {
    by_source: BTreeMap<&'static str, std::collections::BTreeSet<String>>,
    single_match: bool,
}
pub(super) fn external_id(value: &Value) -> Option<&str> {
    value["external_id"].as_str().filter(|id| {
        !id.is_empty()
            && id.len() <= 128
            && id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-:".contains(&b))
    })
}
impl ProviderIdentifiers {
    fn remember(&mut self, source: &'static str, value: &Value) {
        if let Some(id) = external_id(value) {
            self.by_source
                .entry(source)
                .or_default()
                .insert(id.to_owned());
        }
    }
    fn failure(self, error: anyhow::Error) -> anyhow::Error {
        if error.downcast_ref::<FatalEngine>().is_some() {
            return error;
        }
        let mut error = error.downcast_ref::<Error>().cloned().unwrap_or_else(|| {
            if error.downcast_ref::<ExecutionStopped>().is_some() {
                Error::conflicting(
                    Reason::CutOff,
                    "operation execution was cut off by a stop",
                    false,
                )
            } else {
                Error::new(
                    "internal",
                    "provider verification could not complete",
                    false,
                    json!({}),
                )
            }
        });
        error.0["details"]["accepted"] = json!(true);
        // OPS-27/33: retain the exact single match through failed reads and
        // survived cancellation, including an outer verification error.
        if self.single_match {
            error.0["details"]["reconciliation"] =
                json!({"authoritative":true,"matches":1,"single_match":true,"in_progress":false});
        }
        if !self.by_source.is_empty() {
            error.0["details"]["provider_identifiers"] = json!(self.by_source);
        }
        error.into()
    }
}

// OPS-23: validate every persisted admission field before the first driver read.
fn validate_admission_fields(
    s: &Value,
    r: &Value,
    account: &str,
    admitted_sats: &Value,
) -> Result<()> {
    let snapshot = &s["offer"];
    let accepted = &snapshot["accepted_terms"]["offer"];
    let pay_first = pricing::pay_first(&snapshot["accepted_terms"]["pricing_descriptor"]);
    let rate = &snapshot["accepted_terms"]["rate"];
    let admitted = admitted_sats
        .as_i64()
        .filter(|n| *n > 0)
        .context("admitted reserve")?;
    ensure!(
        rate["source"]
            .as_str()
            .is_some_and(|source| !source.is_empty()),
        "accepted rate source"
    );
    chrono::DateTime::parse_from_rfc3339(
        rate["observed_at"]
            .as_str()
            .context("accepted rate observation")?,
    )?;
    pricing::validate_descriptor(&snapshot["accepted_terms"]["pricing_descriptor"])?;
    ensure!(
        s["kind"] == "create"
            && s["provider_account"] == account
            && r["provider_account"] == account
            && snapshot["offer_id"] == r["offer"]
            && accepted["id"] == r["offer"],
        "admission identity"
    );
    ensure!(
        snapshot["machine_kind"] == accepted["kind"]
            && matches!(
                snapshot["machine_kind"].as_str(),
                Some("virtual" | "bare_metal")
            )
            && snapshot["install_strategies"].is_array()
            && snapshot["install_strategies"] == accepted["install_strategies"],
        "admitted product kind/strategies"
    );
    ensure!(
        snapshot["currency"].is_string()
            && snapshot["currency"] == accepted["currency"]
            && accepted["currency"] == rate["currency"]
            && snapshot["recurring_price"] == accepted["recurring_price"]
            && if pay_first {
                snapshot["recurring_period"] == "month"
                    && accepted["recurring_period"] == "month"
                    && accepted["period_seconds"] == accepted["billing_unit"]["seconds"]
                    && crate::terms::pay_first_rate(
                        accepted,
                        &snapshot["accepted_terms"]["pricing_descriptor"],
                    )
                    .is_some_and(|current| {
                        current == *rate
                            || (current["currency"] == "BTC" && pricing::btc_identity(rate))
                    })
            } else {
                snapshot["recurring_period"] == "hour" && accepted["period_seconds"] == 3600
            },
        "accepted native currency/price/period"
    );
    let seconds = accepted["billing_unit"]["seconds"]
        .as_i64()
        .filter(|n| *n >= 0)
        .context("billing duration")?;
    ensure!(
        snapshot["billing_unit_seconds"].as_i64() == Some(seconds),
        "copied duration"
    );
    ensure!(
        accepted["billing_unit"]["native_floor"].is_null()
            || accepted["billing_unit"]["native_floor"].is_string(),
        "accepted native floor"
    );
    let (setup, unit_native) = pricing::native_charges(accepted, rate)?;
    super::queue::validate_charge(&s["setup_fee"])?;
    ensure!(
        s["setup_fee"]["currency"] == accepted["currency"]
            && s["setup_fee"]["native_minor"].as_i64() == Some(setup),
        "accepted setup evidence"
    );
    ensure!(
        s.get("first_unit").is_some() == (unit_native > 0),
        "first-unit presence"
    );
    if unit_native > 0 {
        super::queue::validate_charge(&s["first_unit"])?;
        ensure!(
            s["first_unit"]["sats"].as_i64().is_some_and(|n| n > 0)
                && s["first_unit"]["native_minor"].as_i64() == Some(unit_native)
                && s["first_unit"]["seconds"].as_i64() == Some(seconds)
                && s["first_unit"]["currency"] == accepted["currency"],
            "first-unit evidence"
        );
    }
    for charge in [Some(&s["setup_fee"]), s.get("first_unit")]
        .into_iter()
        .flatten()
    {
        chrono::DateTime::parse_from_rfc3339(
            charge["rate_observed_at"]
                .as_str()
                .context("conversion observation")?,
        )?;
    }
    // OPS-23/43: accepted conversion and admitted authority are API-written
    // fields. Validate their coherent accepted basis before the first driver read;
    // step 6 alone compares the current offer with that already validated basis.
    let expected = pricing::calculate(
        accepted,
        &snapshot["accepted_terms"]["pricing_descriptor"],
        rate,
        r["runway_seconds"].as_i64().context("accepted runway")?,
    )?;
    ensure!(admitted == expected.reserve, "accepted reserve mismatch");
    ensure!(
        s["setup_fee"] == expected.setup,
        "accepted setup conversion mismatch"
    );
    ensure!(
        s.get("first_unit") == expected.unit.as_ref(),
        "accepted unit conversion mismatch"
    );
    let descriptor = &snapshot["accepted_terms"]["pricing_descriptor"];
    let declared = pricing::cancellation_bound_stamp(accepted, descriptor)?;
    // Earlier workers copied the offer date when both date sources were set.
    // Both had to pass the same v1 sale gate. Keep those admitted rows readable.
    let earlier_copy = accepted["cancellation_bound"]
        .as_str()
        .filter(|_| descriptor["cancellation_bound"].is_string())
        .map(|date| format!("{date}T00:00:00Z"));
    ensure!(
        snapshot.get("declared_cancellation_bound") == Some(&json!(declared))
            || earlier_copy.is_some_and(|date| snapshot["declared_cancellation_bound"] == date),
        "accepted cancellation-bound copy"
    );
    Ok(())
}

// OPS-21: cancel external I/O only. Licensing/sent-COMMIT ownership stays in its
// existing transaction future. A ready provider return wins over a concurrent stop.
pub(super) async fn provider_io<T>(
    execution: &Execution,
    call: impl std::future::Future<Output = std::result::Result<T, Error>>,
) -> Result<T> {
    tokio::select! {
        biased;
        result=call=>result.map_err(Into::into),
        _=async {while !execution.stopped.load(Ordering::Acquire) {tokio::time::sleep(Duration::from_millis(1)).await;}}=>Err(ExecutionStopped.into()),
    }
}
