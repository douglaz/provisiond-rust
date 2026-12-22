//! PRV-51/OPS-43: pay-first steps after the worker's order licence.
mod deletion;
mod resolution;

use super::credentials::ReadTiming;
use super::*;
use crate::{
    lnvps::{self, OrderTemplate, invoice},
    pricing,
    wire::Error,
};
use chrono::{DateTime, Utc};
use std::collections::BTreeMap;
use std::future::Future;

pub(super) struct Terms<'a> {
    template: OrderTemplate<'a>,
    public_key: &'a str,
    limit_msat: u64,
    basis: Value,
}

impl<'a> Terms<'a> {
    /// PRV-51 step 3, OPS-43: `current` is the offer the claim re-check accepted.
    pub(super) fn new(
        request: &'a Value,
        accepted: &Value,
        current: &Value,
        descriptor: &Value,
    ) -> Result<Self> {
        let offer = request["offer"].as_str().context("LNVPS template")?;
        let admitted = &accepted["pricing_descriptor"];
        let refuse = || {
            Error::new(
                "invalid_request",
                "offer not sellable",
                false,
                json!({"reason":"offer_not_sellable"}),
            )
        };
        // D-109: a change in account configuration cannot raise a queued limit.
        let caps = [
            lnvps::pilot_limit_msat(admitted)?,
            lnvps::pilot_limit_msat(descriptor)?,
        ];
        let mut basis =
            pricing::invoice_basis(current, &accepted["rate"], caps).map_err(|_| refuse())?;
        if accepted["rate"]["currency"] != "BTC" {
            // OVR-20: the basis stays approved for this offer at admission and dispatch.
            let approval = lnvps::eur_basis(admitted, offer)
                .filter(|_| lnvps::eur_basis(descriptor, offer).is_some())
                .ok_or_else(refuse)?;
            basis["approval"] = json!(approval.approval);
        }
        Ok(Self {
            template: lnvps::order_template(offer, descriptor)?,
            public_key: request["ssh_public_keys"][0]
                .as_str()
                .context("LNVPS key")?,
            limit_msat: basis["limit_msat"].as_u64().context("invoice limit")?,
            basis,
        })
    }
}

trait Steps: Sync {
    fn call(
        &self,
        path: &str,
        fields: Value,
        deadline: Option<tokio::time::Instant>,
    ) -> impl Future<Output = Result<Value>> + Send;
    fn record(&self, step: &str, outcome: Value) -> impl Future<Output = Result<()>> + Send;
    fn decide_invoice(&self, outcome: Value) -> impl Future<Output = Result<()>> + Send;
    fn now(&self) -> DateTime<Utc> {
        Utc::now()
    }
    fn pause(&self, until: tokio::time::Instant) -> impl Future<Output = Result<()>> + Send;
}

struct OperationSteps<'a> {
    engine: &'a Engine,
    id: &'a str,
    component: &'a Component,
    worker: Option<(&'a Claim, &'a Execution)>,
    dispatcher: &'a Dispatcher,
    account: &'a str,
}

impl Steps for OperationSteps<'_> {
    async fn pause(&self, until: tokio::time::Instant) -> Result<()> {
        let (_, execution) = self.worker.context("pay-first worker")?;
        super::dispatch::provider_io(execution, async {
            tokio::time::sleep_until(until).await;
            Ok(())
        })
        .await
    }

    async fn call(
        &self,
        path: &str,
        mut fields: Value,
        deadline: Option<tokio::time::Instant>,
    ) -> Result<Value> {
        fields["account"] = json!(self.account);
        fields["operation"] = json!(self.id);
        if mutation_path(path) {
            let (claim, execution) = self.worker.context("pay-first mutation worker")?;
            let result = self
                .engine
                .credential_mutation(
                    claim,
                    self.component,
                    self.dispatcher,
                    path,
                    &fields,
                    execution,
                )
                .await;
            let acceptance = match (path, &result) {
                ("/order", Ok(reply)) => Some(
                    order_reply(reply)
                        .map_or(PayFirstAcceptance::Accepted, PayFirstAcceptance::Order),
                ),
                ("/delete", Ok(reply)) if reply["accepted"] == true => {
                    Some(PayFirstAcceptance::Accepted)
                }
                ("/order" | "/delete", Err(error))
                    if error
                        .downcast_ref::<Error>()
                        .is_some_and(|error| error.0["details"]["accepted"] == true) =>
                {
                    Some(PayFirstAcceptance::Accepted)
                }
                _ => None,
            };
            if let Some(acceptance) = acceptance {
                *execution
                    .pay_first_acceptance
                    .lock()
                    .expect("pay-first acceptance") = Some(acceptance);
            }
            result
        } else {
            Ok(self
                .engine
                .credential_read(
                    self.component,
                    self.dispatcher,
                    &self.dispatcher.catalog[self.account],
                    path,
                    &fields,
                    ReadTiming {
                        execution: self.worker.map(|(_, execution)| execution),
                        deadline,
                    },
                )
                .await??)
        }
    }

    async fn decide_invoice(&self, outcome: Value) -> Result<()> {
        self.record("invoice", outcome).await
    }

    async fn record(&self, step: &str, outcome: Value) -> Result<()> {
        let id = self.id.to_owned();
        let claim_number = self.worker.map(|(claim, _)| claim.number);
        let invoice_decision = step == "invoice" && outcome["status"] != "unavailable";
        let step = step.to_owned();
        let recorded = self
            .engine
            .transaction_stoppable(
                self.component,
                &mut move |tx| {
                    let (id, step, outcome) = (id.clone(), step.clone(), outcome.clone());
                    Box::pin(
                        async move { tx.pay_first_step(&id, claim_number, &step, &outcome).await },
                    )
                },
                self.worker.map(|(_, execution)| &execution.stopped),
                None,
            )
            .await?;
        if !recorded {
            return Err(if invoice_decision {
                failure("provider", "LNVPS invoice refused")
            } else {
                Error::conflict("state")
            }
            .into());
        }
        Ok(())
    }
}

impl Engine {
    pub(super) async fn run_pay_first(
        &self,
        claim: &Claim,
        component: &Component,
        execution: &Execution,
        dispatcher: &Dispatcher,
        account: &str,
        terms: Terms<'_>,
    ) -> Result<Outcome> {
        let worker = OperationSteps {
            engine: self,
            id: &claim.id,
            component,
            worker: Some((claim, execution)),
            dispatcher,
            account,
        };
        let descriptor = &dispatcher.catalog[account];
        let network = descriptor["network"].as_str().context("LNVPS network")?;
        let delivery = Duration::from_secs(
            descriptor["delivery_seconds"]
                .as_u64()
                .context("LNVPS delivery bound")?,
        );
        run(&worker, terms, network, delivery, Duration::from_secs(1)).await
    }
}

fn mutation_path(path: &str) -> bool {
    matches!(
        path,
        "/keys" | "/order" | "/renewal_off" | "/invoice" | "/delete"
    )
}

async fn record_call(
    steps: &impl Steps,
    step: &str,
    path: &str,
    args: Value,
    project: impl FnOnce(&Value) -> Option<Value> + Send,
) -> Result<Value> {
    match steps.call(path, args, None).await {
        Ok(value) => {
            // PRV-5: an already-absent DELETE reply carries a separate acceptance fact.
            let accepted =
                mutation_path(path).then(|| json!(value["accepted"].as_bool().unwrap_or(true)));
            let already_absent = value["already_absent"] == true;
            let outcome = project(&value).ok_or_else(|| {
                retain_acceptance(
                    Error::new("provider", "incomplete pay-first reply", false, json!({})).into(),
                    accepted.clone(),
                    already_absent,
                )
            })?;
            steps.record(step, outcome.clone()).await.map_err(|error| {
                let mut error = retain_acceptance(error, accepted, already_absent);
                // OPS-13: settle with the projected identifiers if the step could not land.
                if step == "order"
                    && let Some(error) = error.downcast_mut::<Error>()
                {
                    error.0["details"]["order"] = outcome.clone();
                }
                error
            })?;
            Ok(outcome)
        }
        Err(error) if unrecorded(&error) || !error.is::<Error>() => Err(error),
        Err(error) => {
            let error = driver_failure(&error);
            let recorded = steps
                .record(
                    step,
                    json!({"accepted":error.0["details"]["accepted"],"error":error.0}),
                )
                .await;
            match recorded {
                Err(local) if local.is::<ExecutionStopped>() || local.is::<FatalEngine>() => {
                    Err(local)
                }
                // PRV-5: unknown acceptance keeps the original mutation failure.
                Err(local) if !crate::provider::acceptance_unknown(&error.0) => Err(
                    retain_acceptance(local, error.0["details"].get("accepted").cloned(), false),
                ),
                _ => Err(error.into()),
            }
        }
    }
}

fn order_reply(value: &Value) -> Option<Value> {
    Some(
        json!({"accepted":true, "vm_id":value["external_id"].as_str()?,
               "subscription_id":value["subscription_id"].as_u64()?.to_string()}),
    )
}

async fn run(
    steps: &impl Steps,
    terms: Terms<'_>,
    network: &str,
    delivery: Duration,
    interval: Duration,
) -> Result<Outcome> {
    let key = match record_call(
        steps,
        "ssh_key",
        "/keys",
        json!({"public_key":terms.public_key}),
        |v| Some(json!({"id":v["id"].as_u64()?,"provider_account":v["provider_account"]})),
    )
    .await
    {
        Ok(key) => key,
        Err(error) => return key_upload_failure(error),
    };
    let args = match terms.template {
        OrderTemplate::Standard(id) => json!({"template_id":id,"ssh_key_id":key["id"]}),
        OrderTemplate::Custom(id) => json!({"custom_offer_id":id,"ssh_key_id":key["id"]}),
    };
    let order = match record_call(steps, "order", "/order", args, order_reply).await {
        Ok(order) => order,
        Err(error) => return disposition(error, None),
    };
    let vm = order["vm_id"].as_str().context("LNVPS VM")?;
    let subscription = order["subscription_id"]
        .as_str()
        .context("LNVPS subscription")?;
    match after_order(steps, vm, subscription, &terms, network, delivery, interval).await {
        Ok(outcome) => Ok(outcome),
        Err(error) => disposition(error, Some(true)),
    }
}

async fn after_order(
    steps: &impl Steps,
    vm: &str,
    subscription: &str,
    terms: &Terms<'_>,
    network: &str,
    delivery: Duration,
    interval: Duration,
) -> Result<Outcome> {
    let sub = json!({"subscription":subscription});
    record_call(steps, "renewal_change", "/renewal_off", sub.clone(), |v| {
        Some(json!({"auto_renewal_enabled":v["auto_renewal_enabled"].as_bool()?}))
    })
    .await?;
    let readback = record_call(steps, "renewal_read", "/subscription", sub.clone(), |v| {
        Some(json!({"auto_renewal_enabled":v["auto_renewal_enabled"].as_bool()?}))
    })
    .await?;
    if readback["auto_renewal_enabled"] != false {
        return Err(failure("conflict", "LNVPS renewal did not read back off").into());
    }
    // PRV-51: refuse saved methods before the last credit check and invoice request.
    let methods = record_call(
        steps,
        "saved_payment_methods",
        "/saved_payment_methods",
        json!({}),
        |v| Some(json!({"empty":v["empty"].as_bool()?})),
    )
    .await?;
    if methods["empty"] != true {
        return Err(failure("conflict", "LNVPS account has saved payment methods").into());
    }
    // PRV-51 step 2, D-105: account credit must read back opted out before invoicing.
    let mut credit = credit_read(steps, "refused").await?;
    let may_invoice = credit["auto_apply"] == false;
    if !may_invoice {
        credit["status"] = json!("refused");
    }
    steps.record("credit_setting", credit).await?;
    if !may_invoice {
        return Err(failure("conflict", "LNVPS credit auto-apply did not read back off").into());
    }
    // STO-61: retain the payable basis with the request marker.
    steps
        .record(
            "invoice_requested",
            json!({"request_id":uuid::Uuid::new_v4().to_string(),"basis":terms.basis}),
        )
        .await?;
    let reply = match steps
        .call("/invoice", json!({"external_id":vm}), None)
        .await
    {
        Ok(reply) => reply,
        Err(error) if unrecorded(&error) => return Err(error),
        Err(error) => {
            let error = driver_failure(&error);
            steps
                .record("invoice", json!({"status":"unavailable","error":error.0}))
                .await?;
            return Err(error.into());
        }
    };
    let encoded = reply["invoice"].as_str();
    let decoded = encoded.and_then(invoice::decode);
    let refusal = invoice_refusal(
        decoded.as_ref(),
        &reply["payment_id"],
        terms.limit_msat,
        network,
        steps.now(),
    );
    steps
        .decide_invoice(json!({
            "status": if refusal.is_some() {"refused"} else {"recorded"},
            "reason":refusal, "provider_payment_id":reply["payment_id"],
            "decoded":decoded, "encoded_invoice":encoded,
        }))
        .await?;
    let decoded = decoded.context("decoded pay-first invoice")?.fields;

    let mut listed_expiries =
        BTreeMap::from([(decoded.payment_hash.clone(), Some(decoded.expires_at))]);
    let mut listed_unlinked = json!([]);
    loop {
        let read_started = steps.now();
        let page = match steps.call("/payments", sub.clone(), None).await {
            Ok(page) => page,
            Err(error) if unrecorded(&error) => return Err(error),
            Err(error) => {
                let error = driver_failure(&error);
                if read_started <= decoded.expires_at && can_poll(&error) {
                    steps.pause(tokio::time::Instant::now() + interval).await?;
                    continue;
                }
                steps
                    .record("payment", json!({"status":"unavailable","error":error.0}))
                    .await?;
                return Err(error.into());
            }
        };
        let payment = page["payments"]
            .as_array()
            .and_then(|list| list.iter().find(|p| p["id"] == decoded.payment_hash));
        let mut evidence = unpaid_expiry_evidence(
            &page,
            Some(&decoded.payment_hash),
            Some(decoded.expires_at),
            true,
            read_started,
        );
        if payment.is_some_and(|p| p["paid"] == true) {
            // PRV-51: other paid hashes on this page stay as evidence of an unlinked payment.
            steps
                .record(
                    "payment",
                    json!({"status":"paid","payment_hash":decoded.payment_hash,
                "amount_msat":decoded.amount_msat,"currency":decoded.currency,
                "read_at":steps.now(),"unlinked_paid":evidence["unlinked_paid"],
                "provider_complete":evidence["provider_complete"]}),
                )
                .await?;
            break;
        }
        if read_started > decoded.expires_at {
            let status = if payment.is_some_and(|p| p["paid"] == false) {
                "unpaid_expired"
            } else {
                "unconfirmed_after_expiry"
            };
            evidence["status"] = json!(status);
            evidence["payment_hash"] = json!(decoded.payment_hash);
            steps.record("payment", evidence).await?;
            return Err(
                failure("provider", "LNVPS payment unconfirmed after invoice expiry").into(),
            );
        }
        // PRV-51 step 6: a later page can omit a previously listed invoice.
        let mut added_expiry = false;
        for (hash, expiry) in evidence["invoice_expiries"]
            .as_object()
            .into_iter()
            .flatten()
        {
            let expiry = instant(expiry);
            if listed_expiries
                .get(hash)
                .is_none_or(|known| expiry > *known)
            {
                listed_expiries.insert(hash.clone(), expiry);
                added_expiry = true;
            }
        }
        // PRV-51: a decisive change in unlinked paid hashes is retained as it is seen: a new
        // one on any page, or none left on a complete page. Only a decisive page moves the
        // comparison, since an incomplete page without one decides nothing.
        let unlinked = &evidence["unlinked_paid"];
        let decisive = evidence["provider_complete"] == true || unlinked != &json!([]);
        let unlinked_changed = decisive && *unlinked != listed_unlinked;
        if unlinked_changed {
            listed_unlinked = unlinked.clone();
        }
        if added_expiry || unlinked_changed {
            steps.record("payment_listing", evidence).await?;
        }
        steps.pause(tokio::time::Instant::now() + interval).await?;
    }

    // PRV-51 step 7: bound provider I/O without cancelling a store transaction.
    let deadline = tokio::time::Instant::now() + delivery;
    let mut matched_in_progress = false;
    let mut paid_expiry = Value::Null;
    let delivery_error = loop {
        match steps
            .call("/get", json!({"external_id":vm}), Some(deadline))
            .await
        {
            Ok(machine) => {
                let observed_at = steps.now();
                // PRV-51 step 7: retain each new paid expiry as it is observed, so a stop
                // before the final outcome cannot lose it. Only an instant the delivery check
                // parses is an expiry.
                let expiry = instant(&machine["expires"])
                    .filter(|_| matches_machine(&machine, vm, subscription))
                    .map(|expiry| json!(expiry));
                let new_expiry = expiry.as_ref().is_some_and(|expiry| *expiry != paid_expiry);
                if let Some(expiry) = expiry.filter(|_| new_expiry) {
                    paid_expiry = expiry;
                }
                if tokio::time::Instant::now() < deadline
                    && delivered(&machine, vm, subscription, observed_at)
                {
                    steps
                        .record(
                            "delivery",
                            json!({"status":"delivered","machine":machine,"read_at":observed_at}),
                        )
                        .await?;
                    return Ok(Outcome::PayFirstCreate {
                        machine,
                        observed_at,
                    });
                }
                let in_progress =
                    provisioning_match(&machine, vm, subscription).unwrap_or(matched_in_progress);
                if in_progress != matched_in_progress || new_expiry {
                    steps
                        .record(
                            "delivery_in_progress",
                            json!({"matched_in_progress":in_progress,
                                "machine":machine,"paid_expiry":paid_expiry,"read_at":observed_at}),
                        )
                        .await?;
                    matched_in_progress = in_progress;
                }
            }
            Err(error) if unrecorded(&error) => return Err(error),
            Err(error) => {
                let error = driver_failure(&error);
                if !can_poll(&error) {
                    break error;
                }
            }
        }
        steps
            .pause((tokio::time::Instant::now() + interval).min(deadline))
            .await?;
        if tokio::time::Instant::now() >= deadline {
            break failure("timeout", "LNVPS delivery bound elapsed");
        }
    };
    steps
        .record(
            "delivery",
            json!({"status":"unconfirmed","error":delivery_error.0}),
        )
        .await?;
    Err(delivery_error.into())
}

fn invoice_refusal(
    invoice: Option<&invoice::Invoice>,
    provider_id: &Value,
    limit_msat: u64,
    network: &str,
    now: DateTime<Utc>,
) -> Option<&'static str> {
    let Some(invoice) = invoice else {
        return Some("undecodable");
    };
    let invoice = &invoice.fields;
    if invoice.network != network {
        Some("network")
    } else if *provider_id != invoice.payment_hash {
        Some("hash")
    } else if invoice.amount_msat.is_none_or(|amount| amount > limit_msat) {
        Some("amount")
    } else if invoice.timestamp - now > chrono::TimeDelta::seconds(300) {
        Some("future_timestamp")
    } else if invoice.expires_at - invoice.timestamp > chrono::TimeDelta::hours(24) {
        Some("excessive_expiry")
    } else if invoice.expires_at <= now {
        Some("expired")
    } else {
        None
    }
}

pub(super) fn instant(value: &Value) -> Option<DateTime<Utc>> {
    DateTime::parse_from_rfc3339(value.as_str()?)
        .ok()
        .map(|t| t.with_timezone(&Utc))
}

// PRV-51 step 6: both polling paths retain the actual list and expiry bounds.
fn unpaid_expiry_evidence(
    page: &Value,
    invoice_id: Option<&str>,
    invoice_expiry: Option<DateTime<Utc>>,
    requested: bool,
    started: DateTime<Utc>,
) -> Value {
    let mut expiries = BTreeMap::new();
    let mut all_unpaid_expired = page["complete"] == true;
    for payment in page["payments"].as_array().into_iter().flatten() {
        let provider_expiry = instant(&payment["expires"]);
        let expiry = provider_expiry.max(instant(&payment["decoded"]["expires_at"]));
        all_unpaid_expired &= payment["paid"] == false
            && provider_expiry.is_some()
            && expiry.is_some_and(|at| started > at);
        if let Some(hash) = payment["id"].as_str() {
            let known = expiries.entry(hash).or_insert(None);
            *known = (*known).max(expiry);
        } else {
            all_unpaid_expired = false;
        }
    }
    // PRV-51 step 6: with no invoice requested, a complete list of none leaves nothing to settle.
    // Once one was requested its reply may be lost, so an empty list then proves nothing.
    all_unpaid_expired &= (!requested || !expiries.is_empty())
        && invoice_id.is_none_or(|hash| expiries.contains_key(hash))
        && invoice_expiry.is_none_or(|at| started > at);
    if let Some(bound) = invoice_id.and_then(|hash| expiries.get_mut(hash)) {
        *bound = (*bound).max(invoice_expiry);
    }
    // PRV-51: paid hashes other than the invoice's are positive evidence of an unlinked payment.
    let unlinked: Vec<_> = page["payments"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|payment| {
            payment["paid"] == true && invoice_id.is_none_or(|id| payment["id"] != id)
        })
        .map(|payment| payment["id"].clone())
        .collect();
    json!({"provider_complete":page["complete"] == true,
        "payment_hashes":expiries.keys().collect::<Vec<_>>(), "invoice_expiries":expiries,
        "all_unpaid_expired":all_unpaid_expired, "invoice_requested":requested,
        "unlinked_paid":unlinked, "read_at":started})
}

fn matches_machine(machine: &Value, vm: &str, subscription: &str) -> bool {
    machine["external_id"] == vm
        && machine["subscription_id"]
            .as_u64()
            .is_some_and(|id| id.to_string() == subscription)
}

// OPS-33: unavailable or indeterminate reads leave a positive match in force.
fn provisioning_match(machine: &Value, vm: &str, subscription: &str) -> Option<bool> {
    if machine.is_null() {
        return Some(false);
    }
    if !matches_machine(machine, vm, subscription) {
        return None;
    }
    match machine["state"].as_str() {
        Some("provisioning") => Some(true),
        Some("stopped") => Some(false),
        // A running match still needs a usable expiry to settle. An incomplete
        // read cannot end an already observed paid provisioning match.
        _ => None,
    }
}

async fn credit_read(steps: &impl Steps, failure_status: &str) -> Result<Value> {
    let result = steps.call("/credit", json!({}), None).await;
    let at = steps.now();
    match result {
        Ok(value) if value["auto_apply"].is_boolean() && value["balances"].is_array() => {
            Ok(json!({"status":"observed","auto_apply":value["auto_apply"],
                "balances":value["balances"],"read_at":at}))
        }
        Ok(_) => {
            Ok(json!({"status":failure_status,"read_at":at,"error":"incomplete credit reply"}))
        }
        Err(error) if unrecorded(&error) => Err(error),
        Err(error) => {
            Ok(json!({"status":failure_status,"read_at":at,"error":driver_failure(&error).0}))
        }
    }
}

fn delivered(machine: &Value, vm: &str, subscription: &str, when: DateTime<Utc>) -> bool {
    matches_machine(machine, vm, subscription)
        && machine["state"] == "running"
        && machine["public_ips"]
            .as_array()
            .is_some_and(|ips| !ips.is_empty())
        && instant(&machine["expires"]).is_some_and(|expires| expires > when)
}

fn failure(kind: &str, message: &str) -> Error {
    Error::new(kind, message, false, json!({"accepted":null,"status":null}))
}

fn can_poll(error: &Error) -> bool {
    matches!(
        error.0["kind"].as_str(),
        Some("network" | "timeout" | "rate_limited" | "provider")
    )
}

/// PRV-41: a request never sent is no evidence, so no step records one. A stop or a lost engine
/// records none either.
fn unrecorded(error: &anyhow::Error) -> bool {
    error.is::<ExecutionStopped>() || error.is::<FatalEngine>() || not_sent(error)
}

fn not_sent(error: &anyhow::Error) -> bool {
    error
        .downcast_ref::<Error>()
        .is_some_and(crate::provider::was_not_sent)
}

fn driver_failure(error: &anyhow::Error) -> Error {
    error
        .downcast_ref::<Error>()
        .cloned()
        .unwrap_or_else(|| failure("internal", "pay-first step failed"))
}

fn retain_acceptance(
    error: anyhow::Error,
    accepted: Option<Value>,
    already_absent: bool,
) -> anyhow::Error {
    if let Some(accepted) = accepted
        && !error.is::<ExecutionStopped>()
        && !error.is::<FatalEngine>()
    {
        let mut error = driver_failure(&error);
        error.0["details"]["accepted"] = accepted;
        if already_absent {
            error.0["details"]["already_absent"] = json!(true);
        }
        return error.into();
    }
    error
}

fn key_upload_failure(error: anyhow::Error) -> Result<Outcome> {
    if error.is::<ExecutionStopped>() || error.is::<FatalEngine>() {
        return Err(error);
    }
    let mut error = driver_failure(&error);
    // OPS-11/PRV-5/9: a key may remain registered after step 9. No unpaid order
    // was attempted. Classify from the upload and record the two facts separately.
    let upload = error.0["details"]["accepted"].clone();
    let ambiguous = upload != false;
    error.0["details"]["key_upload_accepted"] = upload;
    error.0["details"]["accepted"] = json!(false);
    Ok(create_failure(error, ambiguous))
}

fn disposition(error: anyhow::Error, accepted: Option<bool>) -> Result<Outcome> {
    if error.is::<ExecutionStopped>() || error.is::<FatalEngine>() {
        return Err(error);
    }
    let mut error = driver_failure(&error);
    if let Some(accepted) = accepted {
        error.0["details"]["accepted"] = json!(accepted);
    }
    let ambiguous = error.0["details"]["accepted"] != false;
    Ok(create_failure(error, ambiguous))
}

fn create_failure(mut error: Error, ambiguous: bool) -> Outcome {
    if ambiguous {
        error.0["details"]["attempted"] = json!("create_machine");
        error.0["retryable"] = json!(false);
    }
    Outcome::Settled {
        status: if ambiguous {
            "needs_reconciliation"
        } else {
            "failed"
        }
        .into(),
        result: Value::Null,
        error: error.0,
    }
}

#[cfg(test)]
mod tests;
