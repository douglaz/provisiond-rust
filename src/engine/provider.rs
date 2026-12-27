//! PRV-44/47/50: independent local simulator driver, private to engine.
pub(in crate::engine) mod lnvps;
use crate::{
    http, pricing,
    store::{Component, ExternalKind, Transaction},
    wire::{self, Error},
};
use serde_json::{Value, json};
use std::{borrow::Cow, net::SocketAddr, time::Duration};

pub(in crate::engine) enum Driver {
    Simulator(Client),
    Lnvps(Box<lnvps::Client>),
}

/// The driver calls that change nothing at the provider.
const READS: [&str; 6] = [
    "/offers",
    "/search",
    "/get",
    "/constraints",
    "/enumerate",
    "/keys/list",
];
const NOT_SENT: &str = "provider request not sent";

/// PRV-41: a local error for a request the engine decided not to send. The provider never saw it,
/// so it is no refusal and no evidence about the operation that wanted it.
pub(in crate::engine) fn not_sent(kind: &str, reason: &str) -> Error {
    Error::new(
        kind,
        NOT_SENT,
        false,
        json!({"reason":reason,"accepted":false}),
    )
}
pub(in crate::engine) fn credential_stopped() -> Error {
    not_sent("authentication", "token")
}
pub(in crate::engine) fn was_not_sent(error: &Error) -> bool {
    error.0["message"] == NOT_SENT
}

const UNREADABLE: &str = "the provider's reply contains a control character";

/// STO-60, PRV-9 (D-137): what a provider writes in an offer, a key or a machine is one line of text.
/// PostgreSQL cannot hold U+0000, and no name has any other control character. Only the
/// replies of reads: a change that was made is not undone by its reply.
fn readable(path: &str, reply: Value) -> Result<Value, Error> {
    fn plain(value: &Value) -> bool {
        match value {
            Value::String(text) => !text.contains(char::is_control),
            Value::Array(items) => items.iter().all(plain),
            Value::Object(fields) => fields
                .iter()
                .all(|(name, value)| !name.contains(char::is_control) && plain(value)),
            _ => true,
        }
    }
    let read = READS.contains(&path);
    if read && !plain(&reply) {
        return Err(Error::new("provider", UNREADABLE, false, json!({})));
    }
    Ok(reply)
}
pub(in crate::engine) fn was_unreadable(error: &Error) -> bool {
    error.0["message"] == UNREADABLE
}

/// PRV-5: distinguish reported unknown acceptance from errors without an acceptance fact.
pub(in crate::engine) fn acceptance_unknown(error: &Value) -> bool {
    error["details"].get("accepted").is_some_and(Value::is_null)
}

/// OPS-11: failure kinds that can hide an effect after dispatch.
pub(in crate::engine) fn uncertain_failure(error: &Value) -> bool {
    matches!(
        error["kind"].as_str(),
        Some("network" | "timeout" | "internal")
    ) || error["kind"] == "provider"
        && error["details"]["status"]
            .as_u64()
            .is_none_or(|status| status >= 500)
        || error["kind"] == "conflict" && error["details"]["reason"] == "cut_off"
}

/// PRV-41, STO-47: the account's recorded status.
pub(in crate::engine) async fn account_status(
    tx: &mut Transaction,
    account: &str,
    path: &str,
) -> anyhow::Result<Option<String>> {
    let query = "SELECT status FROM provisiond.provider_account_status WHERE provider_account=$1";
    // Identify mutation admission transactions in PostgreSQL traces.
    let query = match path {
        "/keys" | "/order" | "/delete" => {
            Cow::Owned(format!("{query} /* mutation admission {path} */"))
        }
        _ => Cow::Borrowed(query),
    };
    let rows = tx.rows(&query, &[&account]).await?;
    Ok(rows.first().map(|row| row.get(0)))
}

/// PRV-41: record the stop on every account configured with the refused credential. The rows lock
/// in account order, a `terminated` one is left alone, and nothing about the credential is stored.
pub(in crate::engine) async fn record_stop(
    tx: &mut Transaction,
    accounts: &[String],
    refused_at: &chrono::DateTime<chrono::Utc>,
) -> anyhow::Result<()> {
    tx.rows(
        "WITH stopped AS (SELECT provider_account FROM provisiond.provider_account_status
            WHERE provider_account=ANY($1) ORDER BY provider_account COLLATE \"C\" FOR UPDATE)
         UPDATE provisiond.provider_account_status s SET status='credentials_rejected',
            source='driver_observation',operator_ref=NULL,observed_at=$2::text::timestamptz,
            updated_at=clock_timestamp()
         FROM stopped WHERE s.provider_account=stopped.provider_account AND s.status<>'terminated'
         RETURNING s.provider_account",
        &[&accounts, &refused_at.to_rfc3339()],
    )
    .await?;
    Ok(())
}

pub(in crate::engine) fn refusal_alarm(component: &str, account: &str) {
    crate::alarm::named_alarm(
        component,
        "provider_credential_refused",
        &uuid::Uuid::new_v4().to_string(),
        "the provider refused this account's credential; nothing more is sent on it until the \
         credential is replaced, the engine is restarted and the account is recorded healthy",
        &json!({"provider_account":account}),
    );
}

impl Driver {
    /// PRV-44/STO-54: ordinary dispatch and recovery use the same account configuration.
    pub(in crate::engine) fn configured(
        component: &Component,
        account: &str,
        config: &Value,
    ) -> anyhow::Result<(Value, Self)> {
        let descriptor = crate::terms::engine_descriptor(account, config)?;
        let driver = if pricing::pay_first(&descriptor) {
            let component = component.clone();
            let account = account.to_owned();
            Self::Lnvps(Box::new(lnvps::Client::configured(
                &descriptor,
                move |evidence| {
                    component.trace(
                        json!({"event":"lnvps_request","account":account,"request":evidence,
                            "reply_observed_at":evidence.reply_observed_at}),
                    );
                },
            )?))
        } else {
            Self::Simulator(Client::configured()?)
        };
        Ok((descriptor, driver))
    }

    /// PRV-9: fingerprint-only providers cannot identify an individual registration.
    pub(in crate::engine) fn has_key_registration_ids(&self, descriptor: &Value) -> bool {
        match self {
            Self::Lnvps(_) => true,
            Self::Simulator(_) => descriptor["key_identity"] != "fingerprint",
        }
    }

    /// PRV-41: which accounts share a credential, compared only in this process's memory. The
    /// simulator has no credential, so a descriptor label stands for one.
    pub(in crate::engine) fn credential_id(&self, account: &str, descriptor: &Value) -> String {
        match self {
            Self::Lnvps(client) => format!("lnvps:{}", client.credential_id()),
            Self::Simulator(_) => format!(
                "simulator:{}",
                descriptor["simulator_credential"]
                    .as_str()
                    .unwrap_or(account)
            ),
        }
    }

    pub(in crate::engine) async fn call(
        &self,
        component: &Component,
        descriptor: &Value,
        path: &str,
        body: &Value,
    ) -> Result<Value, Error> {
        match self {
            Self::Simulator(client) => client
                .call(component, descriptor, path, body)
                .await
                .and_then(|reply| readable(path, reply)),
            Self::Lnvps(_) => {
                let _permit = component.external(ExternalKind::Provider).map_err(|_| {
                    Error::new(
                        "internal",
                        "external ownership refused",
                        false,
                        json!({"accepted":false}),
                    )
                })?;
                self.call_entered(descriptor, path, body).await
            }
        }
    }

    pub(in crate::engine) async fn call_entered(
        &self,
        descriptor: &Value,
        path: &str,
        body: &Value,
    ) -> Result<Value, Error> {
        self.call_entered_observing(descriptor, path, body, None)
            .await
    }

    pub(in crate::engine) async fn call_entered_observing(
        &self,
        descriptor: &Value,
        path: &str,
        body: &Value,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value, Error> {
        let reply = match self {
            Self::Simulator(client) => {
                client
                    .bounded(descriptor, path, body, None, on_accepted)
                    .await
            }
            Self::Lnvps(client) => lnvps_call(client, descriptor, path, body, on_accepted).await,
        };
        readable(path, reply?)
    }

    pub(in crate::engine) fn validate(
        &self,
        request: &Value,
        descriptor: &Value,
        offer: &Value,
        operation: &str,
    ) -> Result<(), Error> {
        match self {
            Self::Simulator(client) => client.validate(request, descriptor, offer, operation),
            Self::Lnvps(_) => lnvps::validate_create(request, descriptor, offer),
        }
    }
}

async fn lnvps_call(
    client: &lnvps::Client,
    descriptor: &Value,
    path: &str,
    body: &Value,
    on_accepted: http::StatusObserver<'_>,
) -> Result<Value, Error> {
    let account = &descriptor["account"];
    let internal = || {
        Error::new(
            "internal",
            "missing LNVPS driver input",
            false,
            json!({"accepted":false}),
        )
    };
    let field = |key: &str| body[key].as_str().ok_or_else(internal);
    let unsupported = || {
        Error::new(
            "unsupported",
            "provider operation unavailable",
            false,
            json!({"provider_account":account,"capability":path,"accepted":false}),
        )
    };
    let machine = |m: lnvps::Machine<'_>| {
        let mut result = json!(m);
        result["account"] = account.clone();
        result["present"] = json!(true);
        result
    };
    match path {
        "/offers" => Ok(Value::Array(
            client
                .list_offers()
                .await?
                .into_iter()
                .map(|offer| lnvps::engine_offer(offer, descriptor))
                .collect(),
        )),
        "/get" => match client.get_machine(field("external_id")?).await {
            Ok(vm) => Ok(machine(vm)),
            Err(error) if error.0["kind"] == "not_found" && body["observe_absence"] == true => Ok(
                json!({"present":false,"account":account,"external_id":body["external_id"],
                    "reply_observed_at":error.0["details"]["reply_observed_at"]}),
            ),
            Err(error) if error.0["kind"] == "not_found" => Ok(Value::Null),
            Err(error) => Err(error),
        },
        "/delete" => {
            let already_absent = client
                .delete_machine_observing(field("external_id")?, on_accepted)
                .await?;
            Ok(json!({"accepted":!already_absent,"already_absent":already_absent}))
        }
        "/credit" => Ok(json!(client.account_credit().await?)),
        "/saved_payment_methods" => {
            Ok(json!({"empty":client.saved_payment_methods_empty().await?}))
        }
        "/enumerate" => {
            let resources: Vec<_> = client
                .list_machines()
                .await?
                .into_iter()
                .map(machine)
                .collect();
            Ok(json!({"resources":resources,"next":null,"complete":true}))
        }
        "/keys/list" => {
            let keys: Vec<_> = client
                .ssh_key_usage()
                .await?
                .into_iter()
                .map(|(key, in_use)| json!({"id":key.id,"operation":key.name,"in_use":in_use}))
                .collect();
            Ok(json!({"keys":keys,"complete":true}))
        }
        // OPS-11: a 404 is the goal state, so the delete succeeds whether or not it was present.
        "/keys/delete" => {
            client
                .delete_ssh_key(body["key_id"].as_u64().ok_or_else(internal)?)
                .await?;
            Ok(json!({"gone":true}))
        }
        "/keys" if descriptor["allow_orders"] == true => {
            let key = client
                .register_ssh_key_observing(field("operation")?, field("public_key")?, on_accepted)
                .await?;
            Ok(json!({"id":key.id,"name":key.name,"provider_account":account}))
        }
        "/order" if descriptor["allow_orders"] == true => {
            let image = descriptor["image_id"].as_u64().ok_or_else(internal)?;
            let key = body["ssh_key_id"].as_u64().ok_or_else(internal)?;
            let vm = if let Some(custom) = body.get("custom_offer_id") {
                client
                    .order_custom_unpaid_observing(
                        custom.as_str().ok_or_else(internal)?,
                        image,
                        key,
                        on_accepted,
                    )
                    .await?
            } else {
                client
                    .order_unpaid_observing(
                        body["template_id"].as_u64().ok_or_else(internal)?,
                        image,
                        key,
                        on_accepted,
                    )
                    .await?
            };
            Ok(machine(vm))
        }
        "/renewal_off" if descriptor["allow_orders"] == true => {
            Ok(json!(client.disable_renewal(field("subscription")?).await?))
        }
        "/subscription" => Ok(json!(
            client.get_subscription(field("subscription")?).await?
        )),
        "/invoice" if descriptor["allow_orders"] == true => {
            let reply = client.request_invoice(field("external_id")?).await?;
            Ok(json!({"payment_id": reply.id, "invoice": reply.data["lightning"].as_str()}))
        }
        "/payments" => {
            let page = client.list_payments(field("subscription")?).await?;
            let complete = page.offset == 0 && page.total == page.data.len() as u64;
            let entries: Vec<_> = page
                .data
                .into_iter()
                // PRV-51: after a deletion the provider lists the unused time it credits as one more
                // paid entry. That is no refund and no payment, so it is no evidence of either.
                .filter(|payment| payment.payment_type.as_deref() != Some("Refund"))
                .map(|payment| {
                    json!({
                        "id": payment.id, "expires": payment.expires, "paid": payment.is_paid,
                        "decoded": payment.decoded_invoice(),
                    })
                })
                .collect();
            Ok(json!({"complete":complete,"payments":entries}))
        }
        _ => Err(unsupported()),
    }
}

#[derive(Clone)]
pub(in crate::engine) struct Client {
    address: SocketAddr,
}
impl Client {
    pub(in crate::engine) fn configured() -> anyhow::Result<Self> {
        Ok(Self {
            address: crate::address::loopback(&std::env::var("PROVISIOND_PROVIDER_SIMULATOR")?)?,
        })
    }
    pub(in crate::engine) async fn call(
        &self,
        component: &Component,
        d: &Value,
        path: &str,
        v: &Value,
    ) -> Result<Value, Error> {
        let _permit = component.external(ExternalKind::Provider).map_err(|_| {
            Error::new(
                "internal",
                "external ownership refused",
                true,
                json!({"accepted":null}),
            )
        })?;
        self.bounded(d, path, v, Some(component), None).await
    }
    async fn bounded(
        &self,
        d: &Value,
        path: &str,
        v: &Value,
        component: Option<&Component>,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value, Error> {
        // PRV-13b/OVR-19: the mutation and its confirming read are separate
        // sequential waits, each bounded by its own priced descriptor term.
        let read = READS.contains(&path);
        let read_bound = Duration::from_secs(d["read_seconds"].as_u64().unwrap_or(1));
        let bound = if read {
            read_bound
        } else {
            Duration::from_secs(d["call_seconds"].as_u64().unwrap_or(1))
        };

        let sent = std::time::SystemTime::now();
        let started = std::time::Instant::now();
        let request = v;
        let (status, v) = http::call_with_status(
            self.address,
            if read { "GET" } else { "POST" },
            path,
            v,
            bound,
            on_accepted,
        )
        .await
        .map_err(|e| {
            let kind = if format!("{e:#}").contains("deadline") {
                "timeout"
            } else {
                "network"
            };
            // OVR-19 diagnostics only: when a read misses its bound or its transport
            // fails, record when it was sent, when the engine gave up and the client's
            // own error kind. Identifiers only; never a request body or credential.
            if let Some(component) = component.filter(|_| read) {
                let gave_up = std::time::SystemTime::now();
                component.trace(json!({"event":"provider_read_failed","path":path,
                    "operation":request["operation"],"provider_account":request["account"],
                    "channel":request["channel"],"resolution":request["resolution"] == true,
                    "kind":kind,"client_error":client_error(&e),
                    "bound_ms":bound.as_millis() as u64,"sent_unix_us":unix_us(sent),
                    "gave_up_unix_us":unix_us(gave_up),
                    "elapsed_us":started.elapsed().as_micros() as u64}));
            }
            Error::new(
                kind,
                "simulator response unavailable",
                true,
                json!({"accepted":null}),
            )
        })?;
        // PRV-39: the transaction-listing 404 carries an authoritative empty result.
        // A different 404 or the same words from a different endpoint is still an error.
        if path == "/search"
            && status == 404
            && v["error"]["code"] == "NOT_FOUND"
            && v["error"]["message"] == "no transactions found"
        {
            return Ok(json!({"authoritative":true,"resources":[],"in_progress":false}));
        }
        if v["error"].is_object() {
            let mut error = wire::redact(v["error"].clone());
            if !matches!(
                error["kind"].as_str(),
                Some(
                    "invalid_request"
                        | "not_found"
                        | "conflict"
                        | "unsupported"
                        | "authentication"
                        | "rate_limited"
                        | "provider"
                        | "network"
                        | "timeout"
                        | "integrity"
                        | "internal"
                )
            ) || !error["retryable"].is_boolean()
                || !error["details"].is_object()
            {
                return Err(Error::new(
                    "internal",
                    "invalid simulator error response",
                    true,
                    json!({"accepted":null}),
                ));
            }
            // Provider prose is never a customer-safe message, even on a failed read.
            if error["kind"] == "authentication" && error["details"]["reason"].is_null() {
                error["details"]["reason"] = json!("token");
            }
            if error["details"].get("accepted").is_none() {
                error["details"]["accepted"] = Value::Null;
            }
            return Err(Error::new(
                error["kind"].as_str().expect("validated kind"),
                "simulator request refused",
                error["retryable"]
                    .as_bool()
                    .expect("validated retryability"),
                error["details"].clone(),
            ));
        }
        // PRV-29/36: a gone report from the mutation endpoint is strongest.
        // Acceptance without that report remains unresolved; do not hide it
        // behind a confirming GET or let a weaker stale read reverse it.
        if path == "/delete" && v["gone"] == true {
            return Ok(json!({"gone":true,"confirmed":true,"accepted":true}));
        }
        Ok(v)
    }
    /// PRV-47 category selection precedes least caller pointer selection.
    pub(in crate::engine) fn validate(
        &self,
        r: &Value,
        d: &Value,
        offer: &Value,
        correlator: &str,
    ) -> Result<(), Error> {
        let mut bad = Vec::new();
        if !r["hostname"].as_str().is_some_and(|s| {
            s.bytes()
                .all(|c| c.is_ascii_alphanumeric() || b".-".contains(&c))
        }) {
            bad.push("/hostname".into());
        }
        if let Some(region) = r["region"].as_str()
            && !offer["regions"]
                .as_array()
                .is_some_and(|a| a.iter().any(|v| v == region))
        {
            bad.push("/region".into());
        }
        if !r["image"].is_null() && r["image"] != "test-image" {
            bad.push("/image".into());
        }
        if let Some(keys) = r["ssh_public_keys"].as_array() {
            for (index, key) in keys.iter().enumerate() {
                if !key.as_str().is_some_and(is_ed25519) {
                    bad.push(format!("/ssh_public_keys/{index}"));
                }
            }
        }
        if let Some(labels) = r["labels"].as_object() {
            for (key, value) in labels {
                if key.is_empty()
                    || key.len() > 63
                    || !key
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
                    || !value.as_str().is_some_and(|s| s.len() <= 256)
                {
                    bad.push(format!("/labels{}", wire::pointer(key)));
                }
            }
        }
        if let Some(options) = r["provider_options"].as_object() {
            for (k, v) in options {
                if k != "placement" || v != "test" {
                    bad.push(format!("/provider_options{}", wire::pointer(k)));
                }
            }
        }
        // The local driver forwards no generated key bytes; only this opaque name/tag.
        let system_invalid =
            correlator.len() > d["max_correlator_bytes"].as_u64().unwrap_or(128) as usize;
        if !bad.is_empty() {
            return wire::least(bad).map_err(|mut e| {
                e.0["details"]["accepted"] = Value::Null;
                e
            });
        }
        if system_invalid {
            return Err(Error::new(
                "internal",
                "generated provider value rejected",
                true,
                json!({"accepted":null}),
            ));
        }
        Ok(())
    }
    pub(in crate::engine) fn price_moved(
        current: &Value,
        accepted: &Value,
        descriptor: &Value,
        rate: &Value,
        runway: i64,
        admitted_sats: i64,
    ) -> anyhow::Result<Option<Error>> {
        if current["currency"] != accepted["currency"]
            || current["period_seconds"] != accepted["period_seconds"]
        {
            return Ok(Some(Error::new(
                "unsupported",
                "native price terms changed",
                false,
                json!({"provider_account":null,"capability":"native_price_terms"}),
            )));
        }
        // OPS-43: the current offer carries the billing unit resolved by the
        // current descriptor. The accepted descriptor still supplies the priced waits and margin.
        let mut costs = descriptor.clone();
        costs["billing_unit"] = Value::Null;
        let shortfall =
            pricing::native_coverage_shortfall(current, &costs, rate, runway, admitted_sats)?;
        Ok((shortfall > 0).then(|| Error::new(
            "conflict", "native price moved", true,
            json!({"reason":"price_moved","shortfall_native":shortfall,"currency":current["currency"]}),
        )))
    }
}
pub(in crate::engine) fn is_ed25519(text: &str) -> bool {
    use base64::{
        Engine as _,
        engine::general_purpose::{STANDARD, STANDARD_NO_PAD},
    };

    let mut words = text.split_whitespace();
    words.next() == Some("ssh-ed25519")
        && !text.contains(['\r', '\n'])
        && words
            .next()
            .and_then(|v| {
                STANDARD
                    .decode(v)
                    .or_else(|_| STANDARD_NO_PAD.decode(v))
                    .ok()
            })
            .is_some_and(|blob| {
                blob.len() == 51 && blob.starts_with(b"\0\0\0\x0bssh-ed25519\0\0\0\x20")
            })
}

fn unix_us(t: std::time::SystemTime) -> u64 {
    t.duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_micros() as u64)
}
/// The transport's own failure, for the read-failure trace: the deadline, a refused
/// connection, a reset or early end of the stream, other I/O, or an unusable reply.
fn client_error(e: &anyhow::Error) -> &'static str {
    use std::io::ErrorKind::*;
    if e.chain().any(|c| c.is::<tokio::time::error::Elapsed>()) {
        return "timeout";
    }
    match e
        .chain()
        .find_map(|c| c.downcast_ref::<std::io::Error>())
        .map(std::io::Error::kind)
    {
        Some(ConnectionRefused) => "connect_refused",
        Some(ConnectionReset | ConnectionAborted | BrokenPipe) => "reset",
        Some(UnexpectedEof) => "eof",
        Some(_) => "io",
        None => "invalid_reply",
    }
}
