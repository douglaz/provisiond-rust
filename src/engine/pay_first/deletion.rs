//! PRV-13/51, OPS-11/27: a queued delete needs independent absence evidence.
use super::*;

impl Engine {
    pub(in crate::engine) async fn run_pay_first_delete(
        &self,
        c: &Claim,
        component: &Component,
        e: &Execution,
        d: &Dispatcher,
        target: &Value,
    ) -> Result<Outcome> {
        let account = target["account"].as_str().context("delete account")?;
        let steps = OperationSteps {
            engine: self,
            id: &c.id,
            component,
            worker: Some((c, e)),
            dispatcher: d,
            account,
        };
        let bound = d.catalog[account]["delete_seconds"]
            .as_u64()
            .context("LNVPS delete bound")?;
        run_delete(
            &steps,
            target["external_id"]
                .as_str()
                .context("delete external id")?,
            Duration::from_secs(bound),
            Duration::from_secs(1),
        )
        .await
    }

    pub(in crate::engine) async fn read_pay_first_delete_resolution(
        &self,
        component: &Component,
        d: &Dispatcher,
        row: &Value,
    ) -> Result<Option<DateTime<Utc>>> {
        let id = row["id"].as_str().context("delete operation")?;
        let steps = OperationSteps {
            engine: self,
            id,
            component,
            worker: None,
            dispatcher: d,
            account: row["provider_account"].as_str().context("delete account")?,
        };
        let external = row["request_summary"]["external_id"]
            .as_str()
            .context("delete external id")?;
        let read_id = id.to_owned();
        let history = self
            .transaction(component, move |tx| {
                let id = read_id.clone();
                Box::pin(async move { tx.pay_first_history(&id).await })
            })
            .await?;
        match pending_delete(&steps, external, &history).await {
            // An operator can win resolution while the provider is answering.
            Err(error)
                if error.downcast_ref::<Error>().is_some_and(|e| {
                    e.0["kind"] == "conflict" && e.0["details"]["reason"] == "state"
                }) =>
            {
                Ok(None)
            }
            result => result,
        }
    }
}

pub(super) async fn run_delete(
    steps: &impl Steps,
    external: &str,
    bound: Duration,
    interval: Duration,
) -> Result<Outcome> {
    let target = json!({"external_id":external});
    let reply = record_call(steps, "delete_request", "/delete", target, |v| {
        (v["accepted"] == true || v["already_absent"] == true).then(|| v.clone())
    })
    .await?;

    // PRV-5/51: both reply shapes require verification. Its failure preserves
    // the acceptance fact and the adapter's already-absent result.
    verify_delete(steps, external, bound, interval)
        .await
        .map_err(|error| {
            retain_acceptance(
                error,
                reply.get("accepted").cloned(),
                reply["already_absent"] == true,
            )
        })
}

async fn verify_delete(
    steps: &impl Steps,
    external: &str,
    bound: Duration,
    interval: Duration,
) -> Result<Outcome> {
    let deadline = tokio::time::Instant::now() + bound;
    loop {
        let read = read_delete(steps, external, Some(deadline)).await?;
        if let Some(observed_at) = record_delete_gone(steps, &read, &Value::Null).await? {
            return Ok(Outcome::DeleteGone { observed_at });
        }
        if read["status"] == "not_sent"
            || matches!(
                read["error"]["kind"].as_str(),
                Some("authentication" | "conflict" | "rate_limited")
            )
        {
            break;
        }
        steps
            .pause((tokio::time::Instant::now() + interval).min(deadline))
            .await?;
        if tokio::time::Instant::now() >= deadline {
            break;
        }
    }
    Err(Error::new(
        "provider",
        "delete outcome requires non-mutating evidence",
        false,
        json!({"attempted":"delete_machine"}),
    )
    .into())
}

pub(super) async fn pending_delete(
    steps: &impl Steps,
    external: &str,
    history: &Value,
) -> Result<Option<DateTime<Utc>>> {
    let read = if history["delete_gone"]["external_id"] == external {
        history["delete_gone"].clone()
    } else if history["resolution_read"]["external_id"] == external
        && history["resolution_read"]["status"] == "absent"
        && history["resolution_read"]["http_status"] == 404
    {
        // OPS-27: the 404 was committed before the worker could mark it gone.
        history["resolution_read"].clone()
    } else {
        read_delete(steps, external, None).await?
    };
    // OPS-27: presence cannot disprove a queued mutation. Only absence resolves applied.
    record_delete_gone(steps, &read, history).await
}

async fn read_delete(
    steps: &impl Steps,
    external: &str,
    deadline: Option<tokio::time::Instant>,
) -> Result<Value> {
    let result = steps
        .call("/get", json!({"external_id":external}), deadline)
        .await;
    let at = steps.now();
    let read = match result {
        Ok(v) if v.is_null() => json!({"status":"absent","http_status":404}),
        Ok(v) if v["present"] == true && v["external_id"] == external => {
            json!({"status":"present","state":v["state"],"expires":v["expires"]})
        }
        Ok(_) => json!({"status":"failed","error":"invalid VM read"}),
        // PRV-41: a read the engine did not send is no evidence and records nothing.
        Err(error) if not_sent(&error) => return Ok(json!({"status":"not_sent"})),
        Err(error) if unrecorded(&error) => return Err(error),
        Err(error) => json!({"status":"failed","error":driver_failure(&error).0}),
    };
    let mut read = read;
    read["external_id"] = json!(external);
    read["read_at"] = json!(at);
    steps.record("resolution_read", read.clone()).await?;
    Ok(read)
}

async fn record_delete_gone(
    steps: &impl Steps,
    read: &Value,
    history: &Value,
) -> Result<Option<DateTime<Utc>>> {
    if read["status"] != "absent" {
        return Ok(None);
    }
    let observed_at = instant(&read["read_at"]).context("delete absence timestamp")?;
    if history["delete_gone"].is_null() {
        steps.record("delete_gone", read.clone()).await?;
    }
    if history["provider_credit"].is_null() {
        let mut outcome = if history["provider_credit_requested"].is_null() {
            steps
                .record(
                    "provider_credit_requested",
                    json!({"request_id":uuid::Uuid::new_v4().to_string(),"requested_at":steps.now()}),
                )
                .await?;
            match credit_read(steps, "failed").await {
                // The absence above stands without its credit evidence.
                Err(error) if not_sent(&error) => {
                    json!({"status":"failed","read_at":null,"error":"credit read not sent"})
                }
                credit => credit?,
            }
        } else {
            // A restart cannot tell whether the read already reached the provider.
            json!({"status":"failed","read_at":null,"error":"credit read interrupted"})
        };
        outcome["refund"] = json!(false);
        steps.record("provider_credit", outcome).await?;
    }
    Ok(Some(observed_at))
}
