//! API-63, WIR-50, STO-47: the operator records a provider account's status.
use super::*;

const STATUSES: [&str; 4] = [
    "healthy",
    "account_unreachable",
    "credentials_rejected",
    "terminated",
];

fn validate(body: &Value) -> Result<(), Error> {
    let fields = ["status", "observed_at", "operator_ref"];
    let mut bad = wire::unknown(body, &fields);
    if body.is_object() {
        if !body["status"]
            .as_str()
            .is_some_and(|status| STATUSES.contains(&status))
        {
            bad.push("/status".into());
        }
        if super::billing::wire_instant(&body["observed_at"]).is_none() {
            bad.push("/observed_at".into());
        }
        if !super::billing::reference(&body["operator_ref"]) {
            bad.push("/operator_ref".into());
        }
    }
    wire::least(bad)
}

impl State {
    /// API-63: synchronous, with no operation and no provider call. SEC-32/39: every use is
    /// audited with the status before and after.
    pub(super) async fn record_status(
        &self,
        r: &Request,
        correlation: &str,
        principal: &str,
        account: &str,
    ) -> Result<(u16, Value)> {
        let body = wire::parse(&r.body).ok();
        let field = |name: &str| body.as_ref().map_or(Value::Null, |b| b[name].clone());
        let mut event = json!({"event":"operator_decision","correlation_id":correlation,
            "principal":principal,"tenant":null,"admin_override":null,"target":account,
            "target_kind":"provider_account","verb":"record-status",
            "reason":field("operator_ref").as_str().filter(|r| super::operator::opaque(r)),
            "status_before":null,
            "status_after":field("status").as_str().filter(|s| STATUSES.contains(s)),
            "outcome":"intent"});
        (self.trace)(event.clone());
        let (mut before, mut outcome) = (Value::Null, "refused");
        let result = async {
            let key = super::operator::idempotency_key(r)?;
            self.configured_account(account).await?;
            let body = wire::parse(&r.body)?;
            validate(&body)?;
            let fingerprint = wire::fingerprint(&r.method, &r.target, &body);
            let component = self.store.component();
            let mut tx = component.begin().await?;
            if let Some(response) =
                super::operator::receipt(&mut tx, principal, key, &fingerprint).await?
            {
                tx.rollback().await?;
                outcome = "replayed";
                return Ok(response);
            }
            let response = self.queue.account_status(&mut tx, account, &body, &mut before).await?;
            // WIR-24/STO-35: the status and the exact result receipt commit together.
            tx.rows("INSERT INTO provisiond.idempotency_records(scope_kind,scope_id,key,fingerprint,resource_kind,resource_id,status,response_body,expires_at) VALUES('operator',$1,$2,$3,'provider_account_status',gen_random_uuid(),200,$4::text::jsonb,transaction_timestamp()+$5::bigint*interval '1 second') RETURNING resource_id",&[&principal,&key,&fingerprint,&response.to_string(),&self.p.n("receipt_seconds")]).await?;
            outcome = "uncertain";
            ensure!(
                component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
                "account status record unacknowledged; resend same key"
            );
            outcome = "acknowledged";
            Ok((200, response))
        }
        .await;
        // The status after is the requested one only once the update is acknowledged. A refusal leaves
        // the status it found, or null where it read none. A replay reads none, and an unacknowledged
        // commit may have landed or not.
        if outcome != "acknowledged" {
            event["status_after"] = match outcome {
                "refused" => before.clone(),
                _ => Value::Null,
            };
        }
        event["status_before"] = before;
        event["outcome"] = json!(outcome);
        event["error_kind"] = json!(
            result
                .as_ref()
                .err()
                .and_then(|error: &anyhow::Error| error.downcast_ref::<Error>())
                .map(|error| error.0["kind"].clone())
        );
        (self.trace)(event);
        result
    }
}
