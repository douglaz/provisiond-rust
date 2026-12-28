//! PRV-33/51: collect provider evidence for OPS-31 without resolving the operation.
use super::*;

impl Engine {
    pub(in crate::engine) async fn read_pay_first_resolution(
        &self,
        component: &Component,
        dispatcher: &Dispatcher,
        account: &str,
        id: &str,
        pending: bool,
    ) -> Result<()> {
        let descriptor = &dispatcher.catalog[account];
        let read_id = id.to_owned();
        let history = self
            .transaction(component, move |tx| {
                let id = read_id.clone();
                Box::pin(async move { tx.pay_first_history(&id).await })
            })
            .await?;
        if history["order_identifier_conflict"] == true {
            component.trace(json!({"event":"pay_first_order_identifier_conflict","operation":id}));
            return Ok(());
        }
        let order = &history["order"];
        let (Some(vm), Some(subscription)) =
            (order["vm_id"].as_str(), order["subscription_id"].as_str())
        else {
            return Ok(());
        };
        let started = Utc::now();
        let read = self
            .credential_read(
                component,
                dispatcher,
                descriptor,
                "/payments",
                &json!({"account":account,"operation":id,"subscription":subscription}),
                ReadTiming::default(),
            )
            .await?;
        if read
            .as_ref()
            .is_err_and(crate::engine::provider::was_not_sent)
        {
            return Ok(());
        }
        // STO-61: a payment the page confirms is confirmed when the provider's reply arrives.
        let replied = Utc::now();
        let gone = match &read {
            Ok(page) => {
                page["complete"] == true && page["payments"].as_array().is_some_and(Vec::is_empty)
            }
            Err(error) => error.0["kind"] == "not_found",
        };
        let listed = read
            .as_ref()
            .is_ok_and(|page| page["payments"].as_array().is_some_and(|p| !p.is_empty()));
        let page = read.unwrap_or(Value::Null);
        let mut evidence = payment_evidence(&history, &page, started, replied);
        // PRV-51: an unpaid order that the provider's record no longer lists. The store keeps this
        // evidence only for a create without an outcome, and no pass resolves on it (OPS-27).
        let expired = instant(&history["invoice"]["decoded"]["expires_at"])
            .is_some_and(|end| started - end > CLOCK_MARGIN);
        evidence["order_removed"] = if listed || evidence["paid_seen"] == true {
            Value::Null
        } else if gone && expired && pending {
            let read = self.order_machine(component, dispatcher, account, id, vm, subscription);
            match read.await? {
                Some(true) => Value::Null,
                Some(false) => json!({"read_at":started,"observed_at":Utc::now()}),
                None => history["resolution_read"]["order_removed"].clone(),
            }
        } else {
            history["resolution_read"]["order_removed"].clone()
        };
        let worker_progress = &history["delivery_in_progress"];
        let mut matched_in_progress = history["resolution_read"]["matched_in_progress"]
            .as_bool()
            .or_else(|| worker_progress["matched_in_progress"].as_bool())
            .unwrap_or_else(|| worker_progress.is_object());
        if evidence["paid_seen"] == true {
            let read = self
                .credential_read(
                    component,
                    dispatcher,
                    descriptor,
                    "/get",
                    &json!({"account":account,"operation":id,"external_id":vm}),
                    ReadTiming::default(),
                )
                .await?;
            let observed_at = Utc::now();
            if let Ok(machine) = read {
                let same_machine = matches_machine(&machine, vm, subscription);
                // PRV-51 step 7: the provider's paid expiry, retained whether or not delivery
                // qualified, so a paid create left undelivered past it can be detected. Only an
                // instant the delivery check itself parses is an expiry.
                if let Some(expiry) = instant(&machine["expires"]).filter(|_| same_machine) {
                    evidence["paid_expiry"] = json!(expiry);
                }
                match provisioning_match(&machine, vm, subscription) {
                    Some(false) => matched_in_progress = false,
                    Some(true) if evidence["recorded_payment_seen"] == true => {
                        matched_in_progress = true;
                    }
                    _ => (),
                }
                let no_delivery = machine.is_null()
                    || (same_machine
                        && machine["state"] != "unknown"
                        && (machine["state"] != "running"
                            || machine["public_ips"].as_array().is_some_and(Vec::is_empty)));
                let bound = descriptor["delivery_seconds"]
                    .as_i64()
                    .context("LNVPS delivery bound")?;
                evidence["delivery_bound_elapsed"] = json!(
                    no_delivery
                        && instant(&evidence["paid_since"])
                            .is_some_and(
                                |t| started.signed_duration_since(t).num_seconds() >= bound
                            )
                );
                if delivered(&machine, vm, subscription, observed_at) {
                    // PRV-51 step 7: a delivery observed before the paid expiry, whatever the
                    // payable verdict, for the paid-undelivered alarm.
                    evidence["timely_delivery"] = json!({"observed_at":observed_at,
                        "expires":instant(&machine["expires"])});
                    // Customer settlement uses the machine only for a payable invoice's payment.
                    if evidence["recorded_payment_seen"] == true {
                        evidence["machine"] = machine;
                    }
                }
            }
            evidence["observed_at"] = json!(observed_at);
        } else {
            evidence["observed_at"] = json!(Utc::now());
        }
        evidence["matched_in_progress"] = json!(matched_in_progress);
        let id = id.to_owned();
        self.transaction(component, move |tx| {
            let (id, evidence) = (id.clone(), evidence.clone());
            Box::pin(async move { tx.record_pay_first_resolution_read(&id, &evidence).await })
        })
        .await
    }

    /// PRV-51: whether the provider shows a machine for the order, by its own read or on any ordering
    /// channel. `None` where a read failed or was not whole.
    async fn order_machine(
        &self,
        component: &Component,
        dispatcher: &Dispatcher,
        account: &str,
        id: &str,
        vm: &str,
        subscription: &str,
    ) -> Result<Option<bool>> {
        let descriptor = &dispatcher.catalog[account];
        let direct =
            json!({"account":account,"operation":id,"external_id":vm,"observe_absence":true});
        let read = self
            .credential_read(
                component,
                dispatcher,
                descriptor,
                "/get",
                &direct,
                ReadTiming::default(),
            )
            .await?;
        match read {
            Ok(machine) if machine["present"] == false => (),
            Ok(_) => return Ok(Some(true)),
            Err(_) => return Ok(None),
        }
        for channel in descriptor["channels"]
            .as_array()
            .context("account channels")?
        {
            let listing =
                json!({"account":account,"channel":channel,"cursor":null,"resolution":true});
            let read = self
                .credential_read(
                    component,
                    dispatcher,
                    descriptor,
                    "/enumerate",
                    &listing,
                    ReadTiming::default(),
                )
                .await?;
            let Ok(page) = read else {
                return Ok(None);
            };
            let Some(machines) = page["resources"].as_array() else {
                return Ok(None);
            };
            if machines.iter().any(|machine| {
                machine["external_id"] == vm
                    || machine["subscription_id"]
                        .as_u64()
                        .is_some_and(|id| id.to_string() == subscription)
            }) {
                return Ok(Some(true));
            }
            if page["complete"] != true || !page["next"].is_null() {
                return Ok(None);
            }
        }
        Ok(Some(false))
    }
}

fn payment_evidence(
    history: &Value,
    page: &Value,
    read_started: DateTime<Utc>,
    replied: DateTime<Utc>,
) -> Value {
    let prior = &history["resolution_read"];
    let invoice = &history["invoice"];
    let invoice_hash = invoice["decoded"]["payment_hash"].as_str();
    // PRV-51: only a payable invoice's payment supports customer settlement.
    let known_hash = invoice_hash.filter(|_| history["payable"]["status"] == "payable");
    let payments = page["payments"]
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default();
    let paid: Vec<_> = payments.iter().filter(|row| row["paid"] == true).collect();
    let matched = known_hash.is_some_and(|hash| paid.iter().any(|row| row["id"] == hash));
    let known_paid = prior["paid_seen"] == true || history["payment"]["status"] == "paid";
    let paid_seen = known_paid || !paid.is_empty();
    let paid_since = instant(&prior["paid_since"])
        .or_else(|| {
            (history["payment"]["status"] == "paid")
                .then(|| instant(&history["payment"]["read_at"]))
                .flatten()
        })
        .or_else(|| paid_seen.then_some(read_started));
    let amount = paid
        .iter()
        .try_fold(0_i64, |sum, row| {
            let amount = row["decoded"]["amount_msat"].as_i64().or_else(|| {
                (row["id"] == invoice["decoded"]["payment_hash"])
                    .then(|| invoice["decoded"]["amount_msat"].as_i64())
                    .flatten()
            })?;
            sum.checked_add(amount)
        })
        .filter(|amount| *amount > 0);
    let recorded_amount = (history["payment"]["status"] == "paid")
        .then(|| history["payment"]["amount_msat"].as_i64())
        .flatten();
    let amount_unconfirmed = (prior["paid_amount_unconfirmed"] == true && paid.is_empty())
        || (!paid.is_empty() && (page["complete"] != true || amount.is_none()));
    let paid_msat = [amount, recorded_amount, prior["paid_msat"].as_i64()]
        .into_iter()
        .flatten()
        .max()
        .filter(|_| !amount_unconfirmed);
    let mut evidence = unpaid_expiry_evidence(
        page,
        invoice["provider_payment_id"].as_str(),
        instant(&invoice["decoded"]["expires_at"]),
        !history["invoice_requested"].is_null(),
        read_started,
    );
    if paid_seen {
        evidence["all_unpaid_expired"] = json!(false);
    }
    evidence["paid_seen"] = json!(paid_seen);
    evidence["paid_msat"] = json!(paid_msat);
    evidence["paid_since"] = json!(paid_since);
    evidence["paid_amount_unconfirmed"] = json!(amount_unconfirmed);
    evidence["recorded_invoice_paid"] = json!(matched);
    // STO-61/WIR-54: the invoice's own hash shown paid is its confirmed payment whatever the
    // payable verdict. Confirmation and amount are kept apart: the first confirmation instant
    // stays, and an amount unknown so far is taken from the first read that supplies one.
    let own = paid
        .iter()
        .find(|row| invoice_hash.is_some_and(|hash| row["id"] == hash));
    let own_amount = own.and_then(|row| {
        row["decoded"]["amount_msat"]
            .as_i64()
            .or_else(|| invoice["decoded"]["amount_msat"].as_i64())
    });
    evidence["invoice_payment"] = if prior["invoice_payment"].is_object() {
        let mut first = prior["invoice_payment"].clone();
        if first["amount_msat"].is_null() {
            first["amount_msat"] = json!(own_amount);
        }
        first
    } else {
        own.map_or(Value::Null, |_| {
            json!({"payment_hash":invoice_hash,"amount_msat":own_amount,"confirmed_at":replied})
        })
    };
    // PRV-51: paid hashes other than the invoice's are positive evidence of an unlinked payment,
    // kept apart from the historical total above; `provider_complete` says whether a page
    // without one is affirmative.
    evidence["unlinked_paid"] = json!(
        paid.iter()
            .filter(|row| invoice_hash.is_none_or(|hash| row["id"] != hash))
            .map(|row| row["id"].clone())
            .collect::<Vec<_>>()
    );
    evidence["recorded_payment_seen"] = json!(
        matched
            || prior["recorded_invoice_paid"] == true
            || prior["recorded_payment_seen"] == true
            || history["payment"]["status"] == "paid"
    );
    evidence
}
