//! LNVPS client for HTTPS and loopback HTTP.
mod adapter;
mod catalogue;
mod credential;
pub(in crate::engine) mod invoice;
#[cfg(feature = "store-test-hooks")]
pub(in crate::engine) mod journey;
use crate::{
    http,
    terms::{
        BillingUnit, CustomOffer, MONTH_BOUND, TrafficBound, custom_offers, decimal_id,
        order_template, pilot_limit_msat,
    },
    wire,
};
pub(in crate::engine) use adapter::{engine_offer, validate_create};
use base64::{Engine as _, engine::general_purpose::STANDARD};
#[cfg(feature = "store-test-hooks")]
use catalogue::read_public_catalogue;
use chrono::{DateTime, SubsecRound, Utc};
use k256::schnorr::SigningKey;
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fmt,
    io::ErrorKind,
    net::IpAddr,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{
    sync::Mutex as AsyncMutex,
    time::{Instant, timeout_at},
};
use uuid::Uuid;

type Result<T> = std::result::Result<T, wire::Error>;
type Credential = (String, [u8; 32]);
type FirstContact = Arc<AsyncMutex<Option<Contact>>>;

enum Contact {
    Accepted,
    Refused,
}

const SSH_KEYS_PATH: &str = "/api/v1/ssh-key";
const SAVED_PAYMENT_METHODS_PATH: &str = "/api/v1/payment-methods";
const CUSTOM_ORDER_PATH: &str = "/api/v1/vm/custom-template";
static FIRST_CONTACTS: Mutex<BTreeMap<Credential, FirstContact>> = Mutex::new(BTreeMap::new());

pub(in crate::engine) struct Client {
    endpoint: http::Endpoint,
    account: String,
    key: SigningKey,
    contact: FirstContact,
    bound: Duration,
    call_bound: Option<Duration>,
    allow_orders: bool,
    internal_pilot: bool,
    custom_offers: Vec<CustomOffer>,
    observer: Option<Box<dyn Fn(RequestEvidence) + Send + Sync>>,
}

impl fmt::Debug for Client {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Client")
            .field("key", &wire::REDACTED)
            .finish_non_exhaustive()
    }
}

impl Client {
    /// PRV-41: identify the endpoint and public key across account labels. Never stored.
    pub(in crate::engine) fn credential_id(&self) -> String {
        let mut digest = Sha256::new();
        digest.update(self.endpoint.origin());
        digest.update(self.key.verifying_key().to_bytes());
        format!("{:x}", digest.finalize())
    }

    pub(in crate::engine) fn new(base_url: &str, account: String, key: SigningKey) -> Result<Self> {
        let endpoint = endpoint(base_url)?;
        let credential = (endpoint.origin(), key.verifying_key().to_bytes().into());
        let contact = FIRST_CONTACTS
            .lock()
            .expect("first-contact registry")
            .entry(credential)
            .or_default()
            .clone();
        Ok(Self {
            endpoint,
            account,
            key,
            contact,
            bound: Duration::from_secs(10),
            call_bound: None,
            allow_orders: false,
            internal_pilot: false,
            custom_offers: Vec::new(),
            observer: None,
        })
    }

    pub(in crate::engine) fn configured(
        descriptor: &Value,
        observer: impl Fn(RequestEvidence) + Send + Sync + 'static,
    ) -> anyhow::Result<Self> {
        use anyhow::Context as _;

        let key = credential::signing_key(
            descriptor["credential_name"]
                .as_str()
                .context("LNVPS credential setting")?,
        )?;
        let mut client = Self::new(
            descriptor["base_url"].as_str().context("LNVPS base URL")?,
            descriptor["account"]
                .as_str()
                .context("LNVPS account")?
                .into(),
            key,
        )?
        .with_observer(observer);
        client.allow_orders = descriptor["allow_orders"] == true;
        client.internal_pilot = pilot_limit_msat(descriptor)?.is_some();
        client.custom_offers = custom_offers(descriptor)?;
        client.bound = Duration::from_secs(
            descriptor["read_seconds"]
                .as_u64()
                .context("LNVPS read bound")?,
        );
        client.call_bound = Some(Duration::from_secs(
            descriptor["call_seconds"]
                .as_u64()
                .context("LNVPS call bound")?,
        ));
        Ok(client)
    }

    pub(in crate::engine) fn with_observer(
        mut self,
        observer: impl Fn(RequestEvidence) + Send + Sync + 'static,
    ) -> Self {
        self.observer = Some(Box::new(observer));
        self
    }

    #[cfg(any(test, feature = "store-test-hooks"))]
    pub(in crate::engine) async fn list_images(&self) -> Result<Vec<Image>> {
        Ok(self.request("GET", "/api/v1/image", None).await?.data)
    }

    pub(in crate::engine) async fn list_machines(&self) -> Result<Vec<Machine<'_>>> {
        let reply = self.request::<Vec<Vm>>("GET", "/api/v1/vm", None).await?;
        reply.map(|vms| {
            vms.into_iter()
                .map(|vm| vm.machine(&self.account))
                .collect()
        })
    }

    /// PRV-3/12. Require a response for the machine requested on this account.
    pub(in crate::engine) async fn get_machine(&self, id: &str) -> Result<Machine<'_>> {
        let id = decimal_id(id)?;
        let reply = self
            .request::<Vm>("GET", &format!("/api/v1/vm/{id}"), None)
            .await?;
        reply.map(|vm| (vm.id == id).then_some(vm)?.machine(&self.account))
    }

    /// PRV-13/OPS-11: a queued delete or an already absent VM needs a direct read.
    pub(in crate::engine) async fn delete_machine_observing(
        &self,
        id: &str,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<bool> {
        let id = decimal_id(id)?;
        match self
            .request_observing::<()>("DELETE", &format!("/api/v1/vm/{id}"), None, on_accepted)
            .await
        {
            Ok(_) => Ok(false),
            Err(error) if error.0["kind"] == "not_found" => Ok(true),
            Err(error) => Err(error),
        }
    }

    /// PRV-51: read credit in provider minor units, including the opt-in setting.
    pub(in crate::engine) async fn account_credit(&self) -> Result<AccountCredit> {
        Ok(self
            .request("GET", "/api/v1/account/credit", None)
            .await?
            .data)
    }

    /// PRV-51: only the emptiness of the saved-method list is retained.
    pub(in crate::engine) async fn saved_payment_methods_empty(&self) -> Result<bool> {
        self.exchange::<Value>("GET", SAVED_PAYMENT_METHODS_PATH, None)
            .await?
            .map(|reply| {
                let Value::Array(items) = reply.as_object()?.get("data")? else {
                    return None;
                };
                Some(items.is_empty())
            })
    }

    #[cfg(any(test, feature = "store-test-hooks"))]
    pub(in crate::engine) async fn list_ssh_keys(&self) -> Result<Vec<SshKey>> {
        Ok(self.request("GET", SSH_KEYS_PATH, None).await?.data)
    }

    /// PRV-9: every registration, each with whether a VM may still use it. The provider refuses
    /// removal while a VM uses the registration; a reply without the usage list counts as in use.
    pub(in crate::engine) async fn ssh_key_usage(&self) -> Result<Vec<(SshKey, bool)>> {
        let reply = self
            .request::<Vec<SshKeyUsage>>("GET", SSH_KEYS_PATH, None)
            .await?;
        Ok(reply
            .data
            .into_iter()
            .map(|entry| {
                let in_use = !entry.vms.as_ref().is_some_and(Vec::is_empty);
                (entry.key, in_use)
            })
            .collect())
    }

    pub(in crate::engine) async fn delete_ssh_key(&self, id: u64) -> Result<()> {
        match self
            .request::<()>("DELETE", &format!("{SSH_KEYS_PATH}/{id}"), None)
            .await
        {
            Ok(_) => Ok(()),
            Err(error) if error.0["kind"] == "not_found" => Ok(()),
            Err(error) => Err(error),
        }
    }

    pub(in crate::engine) async fn get_subscription(&self, id: &str) -> Result<Subscription> {
        let id = decimal_id(id)?;
        self.request::<Subscription>("GET", &format!("/api/v1/subscriptions/{id}"), None)
            .await?
            .map(|subscription| (subscription.id == id).then_some(subscription))
    }

    /// One provider page, including its total. Payment credentials are discarded.
    pub(in crate::engine) async fn list_payments(&self, id: &str) -> Result<PaymentPage> {
        let id = decimal_id(id)?;
        let page = self
            .exchange("GET", &format!("/api/v1/subscriptions/{id}/payments"), None)
            .await?;
        page.map(|page: PaymentPage| {
            page.data
                .iter()
                .all(|p| p.subscription_id == id)
                .then_some(page)
        })
    }

    #[cfg(any(test, feature = "store-test-hooks"))]
    pub(in crate::engine) async fn register_ssh_key(
        &self,
        name: &str,
        public_key: &str,
    ) -> Result<SshKey> {
        self.register_ssh_key_observing(name, public_key, None)
            .await
    }

    pub(in crate::engine) async fn register_ssh_key_observing(
        &self,
        name: &str,
        public_key: &str,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<SshKey> {
        let mut fields = public_key.split_ascii_whitespace();
        if public_key.contains(['\r', '\n'])
            || !fields.next().is_some_and(|kind| {
                ["ssh-", "ecdsa-sha2-", "sk-"]
                    .iter()
                    .any(|prefix| kind.starts_with(prefix))
            })
            || fields.next().is_none()
        {
            return Err(invalid_request("expected an OpenSSH public key"));
        }
        let body = json!({"name": name, "key_data": public_key});
        Ok(self
            .request_observing("POST", SSH_KEYS_PATH, Some(body), on_accepted)
            .await?
            .data)
    }

    /// PRV-51 step 1. A successful response must describe an unpaid order for these inputs.
    #[cfg(any(test, feature = "store-test-hooks"))]
    pub(in crate::engine) async fn order_unpaid(
        &self,
        template_id: u64,
        image_id: u64,
        ssh_key_id: u64,
    ) -> Result<Machine<'_>> {
        self.order_unpaid_observing(template_id, image_id, ssh_key_id, None)
            .await
    }

    pub(in crate::engine) async fn order_unpaid_observing(
        &self,
        template_id: u64,
        image_id: u64,
        ssh_key_id: u64,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Machine<'_>> {
        let body =
            json!({"template_id": template_id, "image_id": image_id, "ssh_key_id": ssh_key_id});
        let reply = self
            .request_observing::<Vm>("POST", "/api/v1/vm", Some(body), on_accepted)
            .await?;
        reply.map(|vm| {
            let matches = vm.template.id == template_id
                && vm.image.id == image_id
                && vm.ssh_key.id == ssh_key_id;
            let machine = vm.machine(&self.account)?;
            (matches && machine.state == MachineState::Requested).then_some(machine)
        })
    }

    /// PRV-51 step 1, D-109: order the exact configuration used for the custom quote.
    pub(in crate::engine) async fn order_custom_unpaid_observing(
        &self,
        offer_id: &str,
        image_id: u64,
        ssh_key_id: u64,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Machine<'_>> {
        let mut body = self
            .custom_order_spec(offer_id)
            .filter(|_| self.allow_orders && self.internal_pilot)
            .ok_or_else(|| invalid_request("LNVPS custom order unavailable"))?;
        body["image_id"] = json!(image_id);
        body["ssh_key_id"] = json!(ssh_key_id);
        let reply = self
            .request_observing::<Vm>("POST", CUSTOM_ORDER_PATH, Some(body), on_accepted)
            .await?;
        reply.map(|vm| {
            // The generated VM template has its own ID, separate from the pricing ID.
            let matches = vm.image.id == image_id && vm.ssh_key.id == ssh_key_id;
            let machine = vm.machine(&self.account)?;
            (matches && machine.state == MachineState::Requested).then_some(machine)
        })
    }

    /// PRV-51 step 2 starts here. The caller reads back the subscription independently.
    pub(in crate::engine) async fn disable_renewal(&self, id: &str) -> Result<Subscription> {
        let id = decimal_id(id)?;
        self.request::<Subscription>(
            "PATCH",
            &format!("/api/v1/subscriptions/{id}"),
            Some(json!({"auto_renewal_enabled": false})),
        )
        .await?
        .map(|subscription| (subscription.id == id).then_some(subscription))
    }

    /// PRV-51 step 3. This GET creates an interactive Lightning invoice.
    pub(in crate::engine) async fn request_invoice(&self, id: &str) -> Result<InvoiceReply> {
        let id = decimal_id(id)?;
        let path = format!("/api/v1/vm/{id}/renew");
        let reply = self.request::<InvoiceReply>("GET", &path, None).await?;
        reply.map(|invoice| (invoice.vm_id == id).then_some(invoice))
    }

    async fn request<T: DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
    ) -> Result<Decoded<T>> {
        self.request_observing(method, path, body, None).await
    }

    async fn request_observing<T: DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Decoded<T>> {
        let reply = self
            .exchange_observing::<Envelope<T>>(method, path, body, on_accepted)
            .await?;
        Ok(reply.unpack())
    }

    async fn exchange<T: DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
    ) -> Result<Decoded<T>> {
        self.exchange_observing(method, path, body, None).await
    }

    async fn exchange_observing<T: DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Decoded<T>> {
        let write = method != "GET" || path.ends_with("/renew");
        let bound = if write {
            self.call_bound.unwrap_or(self.bound)
        } else {
            self.bound
        };
        self.exchange_until(
            method,
            path,
            body,
            write,
            Instant::now() + bound,
            on_accepted,
        )
        .await
    }

    async fn exchange_until<T: DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        write: bool,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Decoded<T>> {
        let mut contact = self.first_contact(deadline).await.map_err(|failure| {
            // PRV-5: the request itself waits for this one, so it was never written.
            if starts_operation(method, path) {
                never_sent(failure)
            } else {
                failure
            }
        })?;
        let result = self
            .send(method, path, body, write, deadline, on_accepted)
            .await;
        if matches!(&result, Err(failure) if failure.0["kind"] == "authentication") {
            *contact = Some(Contact::Refused);
        }
        result
    }

    async fn first_contact(
        &self,
        deadline: Instant,
    ) -> Result<tokio::sync::MutexGuard<'_, Option<Contact>>> {
        // PRV-41: serialize requests sharing a credential so a 401 prevents
        // the next send, even when another account label uses the same key.
        let mut contact = timeout_at(deadline, self.contact.lock())
            .await
            .map_err(|_| {
                error(
                    "timeout",
                    "LNVPS credential wait timed out",
                    None,
                    Some(false),
                )
            })?;
        if matches!(&*contact, Some(Contact::Refused)) {
            return Err(super::credential_stopped());
        }
        if contact.is_none() {
            // PRV-52: the first authenticated request is always a separate key list.
            let contact_deadline = deadline.min(Instant::now() + self.bound);
            let result = self
                .send::<Envelope<Vec<SshKey>>>(
                    "GET",
                    SSH_KEYS_PATH,
                    None,
                    false,
                    contact_deadline,
                    None,
                )
                .await
                .map(|_| ())
                .map_err(|mut failure| {
                    if failure.0["kind"] == "not_found" {
                        failure.0["kind"] = json!("provider");
                    }
                    failure.0["message"] = json!("LNVPS first contact failed");
                    failure
                });
            match &result {
                Ok(()) => *contact = Some(Contact::Accepted),
                Err(failure) if failure.0["kind"] == "authentication" => {
                    *contact = Some(Contact::Refused);
                }
                Err(_) => (),
            }
            result?;
        }
        Ok(contact)
    }

    async fn send<T: DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        write: bool,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Decoded<T>> {
        if !allowed_request(method, path) {
            return Err(error(
                "unsupported",
                "LNVPS request is outside the driver",
                None,
                Some(false),
            ));
        }
        let body = body.map(|value| value.to_string().into_bytes());
        let url = format!("{}{path}", self.endpoint.origin());
        let event = Event::sign(
            &self.key,
            chrono::Utc::now().timestamp(),
            Uuid::new_v4(),
            &url,
            method,
            body.as_deref(),
        )?;
        let event = serde_json::to_vec(&event).map_err(|_| {
            error(
                "internal",
                "authorization encoding failed",
                None,
                Some(false),
            )
        })?;
        let mut request = provider_request(&self.endpoint, method, path, body);
        request.headers.insert(
            "Authorization".into(),
            format!("Nostr {}", STANDARD.encode(event)),
        );
        let confirms_absence = matches!(method, "GET" | "DELETE")
            && path
                .strip_prefix("/api/v1/vm/")
                .is_some_and(|id| decimal_id(id).is_ok());
        send_request(
            &self.endpoint,
            &request,
            write,
            deadline,
            confirms_absence,
            self.observer.as_deref(),
            on_accepted,
        )
        .await
    }
}

fn provider_request(
    endpoint: &http::Endpoint,
    method: &str,
    path: &str,
    body: Option<Vec<u8>>,
) -> http::Request {
    let mut headers = BTreeMap::from([
        ("Host".into(), endpoint.authority()),
        ("Connection".into(), "close".into()),
    ]);
    if let Some(bytes) = &body {
        headers.insert("Content-Type".into(), "application/json".into());
        headers.insert("Content-Length".into(), bytes.len().to_string());
    }
    http::Request {
        method: method.into(),
        target: path.into(),
        headers,
        body: body.unwrap_or_default(),
    }
}

async fn send_request<T: DeserializeOwned>(
    endpoint: &http::Endpoint,
    request: &http::Request,
    write: bool,
    deadline: Instant,
    confirms_absence: bool,
    observer: Option<&(dyn Fn(RequestEvidence) + Send + Sync)>,
    on_accepted: http::StatusObserver<'_>,
) -> Result<Decoded<T>> {
    let reply = http::call_provider(
        endpoint,
        request,
        deadline,
        confirms_absence,
        on_accepted.filter(|_| write),
    )
    .await;
    // LDG-74: keep one receipt time for the observation and its trace, at store precision.
    let reply_observed_at = Utc::now().trunc_subsecs(6);
    if let Some(observer) = observer {
        observer(RequestEvidence::from_request(
            request,
            endpoint.is_https(),
            reply.status,
            reply_observed_at,
        ));
    }
    let accepted = match (write, reply.status) {
        (false, _) => Some(false),
        (true, Some(200..=299)) => Some(true),
        // PRV-5: a redirect can follow a completed mutation.
        (true, Some(400..=499)) => Some(false),
        (true, _) if reply.sent => None,
        (true, _) => Some(false),
    };
    if let Some(status @ 300..=599) = reply.status {
        let kind = match status {
            // PRV-41: only a signed request can report credential rejection.
            401 if request.headers.contains_key("Authorization") => "authentication",
            404 => "not_found",
            409 => "conflict",
            429 => "rate_limited",
            _ => "provider",
        };
        let mut failure = error(kind, "LNVPS returned an HTTP error", Some(status), accepted);
        if status == 404 && confirms_absence && request.method == "GET" {
            failure.0["details"]["reply_observed_at"] = json!(reply_observed_at);
        }
        return Err(failure);
    }
    let body = reply.body.map_err(|failure| {
        let kind = match failure.kind() {
            ErrorKind::TimedOut => "timeout",
            ErrorKind::InvalidData => "provider",
            _ => "network",
        };
        let failure = error(
            kind,
            "LNVPS request did not yield a complete response",
            reply.status,
            accepted,
        );
        if !reply.sent && starts_operation(&request.method, &request.target) {
            never_sent(failure)
        } else {
            failure
        }
    })?;
    let status = reply.status.expect("a complete HTTP response has a status");
    let data = serde_json::from_slice(&body).map_err(|_| bad_reply(status, write))?;
    Ok(Decoded {
        data,
        status,
        write,
    })
}

fn allowed_request(method: &str, path: &str) -> bool {
    let parts: Vec<_> = path.split('/').collect();
    match (method, parts.as_slice()) {
        ("GET", ["", "api", "v1", "ssh-key" | "image" | "vm"])
        | ("GET", ["", "api", "v1", "vm", "templates"])
        | ("GET", ["", "api", "v1", "account", "credit"])
        | ("POST", ["", "api", "v1", "ssh-key" | "vm"]) => true,
        ("GET", ["", "api", "v1", "vm" | "subscriptions", id])
        | ("DELETE", ["", "api", "v1", "vm" | "ssh-key", id])
        | ("GET", ["", "api", "v1", "vm", id, "renew"])
        | ("GET", ["", "api", "v1", "subscriptions", id, "payments"])
        | ("PATCH", ["", "api", "v1", "subscriptions", id]) => decimal_id(id).is_ok(),
        _ => {
            (method == "GET" && path == SAVED_PAYMENT_METHODS_PATH)
                || (method == "POST" && path == CUSTOM_ORDER_PATH)
        }
    }
}

fn endpoint(base_url: &str) -> Result<http::Endpoint> {
    http::Endpoint::parse(base_url)
        .map_err(|_| invalid_request("expected HTTPS or localhost HTTP with an explicit port"))
}

// PRV-5/7/41. Use a closed kind and fixed messages. Discard provider text and never retry.
fn error(kind: &str, message: &str, status: Option<u16>, accepted: Option<bool>) -> wire::Error {
    wire::Error::new(
        kind,
        message,
        false,
        json!({"status": status, "accepted": accepted}),
    )
}

/// PRV-5 (ADR-0065): the requests after which an operation may have changed something. The order
/// follows the key upload, so an upload that never left is an order that never left.
fn starts_operation(method: &str, path: &str) -> bool {
    matches!(
        (method, path),
        ("POST", SSH_KEYS_PATH | "/api/v1/vm" | CUSTOM_ORDER_PATH)
    ) || method == "DELETE" && path.starts_with("/api/v1/vm/")
}

/// Only a transport failure carries the statement: a refused credential is an answer.
fn never_sent(mut failure: wire::Error) -> wire::Error {
    if matches!(failure.0["kind"].as_str(), Some("network" | "timeout")) {
        failure.0["details"]["never_sent"] = json!(true);
    }
    failure
}

fn bad_reply(status: u16, write: bool) -> wire::Error {
    error(
        "provider",
        "invalid LNVPS response data",
        Some(status),
        Some(write),
    )
}

fn invalid_request(message: &str) -> wire::Error {
    error("invalid_request", message, None, Some(false))
}

#[derive(Deserialize)]
struct Envelope<T> {
    data: T,
}

struct Decoded<T> {
    data: T,
    status: u16,
    write: bool,
}

impl<T> Decoded<Envelope<T>> {
    fn unpack(self) -> Decoded<T> {
        Decoded {
            data: self.data.data,
            status: self.status,
            write: self.write,
        }
    }
}

impl<T> Decoded<T> {
    fn map<U>(self, f: impl FnOnce(T) -> Option<U>) -> Result<U> {
        f(self.data).ok_or_else(|| bad_reply(self.status, self.write))
    }
}

const HTTP_AUTH: u16 = 27235;

#[derive(Serialize, Deserialize)]
struct Event {
    id: String,
    pubkey: String,
    created_at: i64,
    kind: u16,
    tags: Vec<[String; 2]>,
    content: String,
    sig: String,
}

impl Event {
    fn id_digest(&self) -> [u8; 32] {
        let canonical = json!([
            0,
            self.pubkey,
            self.created_at,
            self.kind,
            self.tags,
            self.content
        ]);
        Sha256::digest(canonical.to_string().as_bytes()).into()
    }

    fn sign(
        key: &SigningKey,
        created_at: i64,
        nonce: Uuid,
        url: &str,
        method: &str,
        body: Option<&[u8]>,
    ) -> Result<Self> {
        let mut tags = vec![
            ["u".into(), url.into()],
            ["method".into(), method.into()],
            ["nonce".into(), nonce.to_string()],
        ];
        if let Some(body) = body {
            tags.push(["payload".into(), format!("{:x}", Sha256::digest(body))]);
        }
        let mut event = Self {
            pubkey: key
                .verifying_key()
                .to_bytes()
                .iter()
                .map(|byte| format!("{byte:02x}"))
                .collect(),
            created_at,
            kind: HTTP_AUTH,
            tags,
            content: String::new(),
            id: String::new(),
            sig: String::new(),
        };
        let digest = event.id_digest();
        let sig = key.sign_raw(&digest, &[0; 32]).map_err(|_| {
            error(
                "internal",
                "unable to sign LNVPS request",
                None,
                Some(false),
            )
        })?;
        event.id = format!("{:x}", sha2::digest::Output::<Sha256>::from(digest));
        event.sig = sig
            .to_bytes()
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect();
        Ok(event)
    }
}

/// Safe evidence decoded from the authorization header on the same request the transport uses.
#[derive(Serialize)]
pub(in crate::engine) struct RequestEvidence {
    pub(in crate::engine) method: String,
    pub(in crate::engine) url: String,
    pub(in crate::engine) status: Option<u16>,
    #[serde(skip)]
    pub(in crate::engine) reply_observed_at: DateTime<Utc>,
    pub(in crate::engine) event_id: Option<String>,
    pub(in crate::engine) kind: Option<u16>,
    pub(in crate::engine) tag_names: Vec<String>,
    pub(in crate::engine) payload_digest: Option<String>,
    pub(in crate::engine) binding_matches: bool,
}

impl RequestEvidence {
    fn from_request(
        request: &http::Request,
        https: bool,
        status: Option<u16>,
        reply_observed_at: DateTime<Utc>,
    ) -> Self {
        let method = request.method.clone();
        let scheme = if https { "https" } else { "http" };
        let url = format!("{scheme}://{}{}", request.headers["Host"], request.target);
        let event: Option<Event> = request.headers["Authorization"]
            .strip_prefix("Nostr ")
            .and_then(|header| STANDARD.decode(header).ok())
            .and_then(|bytes| serde_json::from_slice(&bytes).ok());
        let mut evidence = Self {
            method,
            url,
            status,
            reply_observed_at,
            event_id: None,
            kind: None,
            tag_names: Vec::new(),
            payload_digest: None,
            binding_matches: false,
        };
        if let Some(event) = event {
            let tag = |name| {
                event
                    .tags
                    .iter()
                    .find(|t| t[0] == name)
                    .map(|t| t[1].as_str())
            };
            let digest =
                (!request.body.is_empty()).then(|| format!("{:x}", Sha256::digest(&request.body)));
            evidence.binding_matches = tag("u") == Some(&evidence.url)
                && tag("method") == Some(&evidence.method)
                && tag("payload") == digest.as_deref()
                && event.content.is_empty()
                && event.id
                    == format!(
                        "{:x}",
                        sha2::digest::Output::<Sha256>::from(event.id_digest())
                    );
            evidence.payload_digest = tag("payload")
                .filter(|tag| Some(*tag) == digest.as_deref())
                .map(str::to_owned);
            evidence.tag_names = event.tags.into_iter().map(|[name, _]| name).collect();
            evidence.event_id = Some(event.id);
            evidence.kind = Some(event.kind);
        }
        evidence
    }
}

#[derive(Deserialize)]
struct CostPlan {
    currency: String,
    amount: u64,
    interval_amount: u64,
    interval_type: String,
}

#[derive(Deserialize)]
struct Template {
    id: u64,
    name: String,
    region: Id,
    cost_plan: CostPlan,
}

#[derive(Serialize)]
pub(in crate::engine) struct Offer {
    pub(in crate::engine) id: String,
    pub(in crate::engine) name: String,
    pub(in crate::engine) kind: &'static str,
    pub(in crate::engine) regions: [String; 1],
    pub(in crate::engine) currency: String,
    pub(in crate::engine) recurring_price: String,
    pub(in crate::engine) recurring_period: &'static str,
    pub(in crate::engine) setup_fee: &'static str,
    pub(in crate::engine) install_strategies: [&'static str; 0],
    pub(in crate::engine) max_image_bytes: Option<u64>,
    pub(in crate::engine) guest_requirements: Option<&'static str>,
    pub(in crate::engine) setup_fee_sats: u64,
    pub(in crate::engine) first_unit_sats: Option<u64>,
    pub(in crate::engine) min_runway_seconds: Option<u64>,
    pub(in crate::engine) max_rate_outage_seconds: Option<u64>,
    pub(in crate::engine) billing_unit: Option<BillingUnit>,
    pub(in crate::engine) billing_unit_seconds: Option<u64>,
    pub(in crate::engine) cancellation_bound: Option<String>,
    pub(in crate::engine) traffic_bound: Option<TrafficBound>,
    pub(in crate::engine) sellable: bool,
    pub(in crate::engine) metadata: Value,
}

fn decimal_price(amount: u64, scale: usize) -> String {
    let factor = 10_u64.pow(scale as u32);
    if amount.is_multiple_of(factor) {
        return (amount / factor).to_string();
    }
    format!("{}.{:0scale$}", amount / factor, amount % factor)
        .trim_end_matches('0')
        .to_string()
}

// DOM-9, PRV-13c/44/51: preserve exact native price and never approximate a calendar period.
fn offer(raw: Value) -> Option<Option<Offer>> {
    let template = Template::deserialize(&raw).ok()?;
    Some(catalogue_offer(
        template.id.to_string(),
        template.name,
        template.region.id,
        template.cost_plan,
        raw.get("transfer_gb")
            .is_some_and(Value::is_null)
            .then_some(TrafficBound::Unlimited),
        wire::redact(raw),
    ))
}

fn catalogue_offer(
    id: String,
    name: String,
    region: u64,
    cp: CostPlan,
    traffic_bound: Option<TrafficBound>,
    metadata: Value,
) -> Option<Offer> {
    let (period, seconds) = match (cp.interval_type.as_str(), cp.interval_amount) {
        ("hour", 1) => ("hour", Some(3600)),
        ("month", 1) => ("month", None),
        _ => return None,
    };
    let scale = match cp.currency.as_str() {
        "BTC" => 11,                                        // millisatoshis per BTC
        "EUR" | "USD" | "GBP" | "CAD" | "CHF" | "AUD" => 2, // cents
        _ => return None,
    };
    Some(Offer {
        id,
        name,
        kind: "virtual",
        regions: [region.to_string()],
        recurring_price: decimal_price(cp.amount, scale),
        currency: cp.currency,
        recurring_period: period,
        setup_fee: "0", // Upstream standard VM order writes a zero setup amount.
        install_strategies: [],
        max_image_bytes: None,
        guest_requirements: None,
        setup_fee_sats: 0,
        first_unit_sats: None,
        min_runway_seconds: None,
        max_rate_outage_seconds: None,
        billing_unit: seconds.map(|seconds| BillingUnit {
            seconds,
            native_floor: None,
        }),
        billing_unit_seconds: seconds,
        cancellation_bound: None,
        traffic_bound,
        sellable: false,
        metadata,
    })
}

#[derive(Deserialize)]
struct Id {
    id: u64,
}

#[derive(Deserialize, Serialize)]
pub(in crate::engine) struct AccountCredit {
    auto_apply: bool,
    balances: Vec<CreditBalance>,
}

#[derive(Deserialize, Serialize)]
struct CreditBalance {
    currency: String,
    balance: u64,
}

#[cfg(any(test, feature = "store-test-hooks"))]
#[derive(Serialize, Deserialize)]
pub(in crate::engine) struct Image {
    pub(in crate::engine) id: u64,
    pub(in crate::engine) distribution: String,
    pub(in crate::engine) flavour: String,
    pub(in crate::engine) version: String,
    pub(in crate::engine) cpu_arch: Option<String>,
}

#[derive(Serialize, Deserialize, PartialEq, Eq)]
pub(in crate::engine) struct SshKey {
    pub(in crate::engine) id: u64,
    pub(in crate::engine) name: String,
}

#[derive(Deserialize)]
struct SshKeyUsage {
    #[serde(flatten)]
    key: SshKey,
    vms: Option<Vec<u64>>,
}

#[derive(Serialize, Deserialize)]
pub(in crate::engine) struct Subscription {
    pub(in crate::engine) id: u64,
    #[serde(deserialize_with = "nullable")]
    pub(in crate::engine) expires: Option<String>,
    pub(in crate::engine) is_active: bool,
    pub(in crate::engine) auto_renewal_enabled: bool,
}

#[derive(Serialize, Deserialize)]
pub(in crate::engine) struct PaymentPage {
    pub(in crate::engine) data: Vec<Payment>,
    pub(in crate::engine) total: u64,
    pub(in crate::engine) limit: u64,
    pub(in crate::engine) offset: u64,
}

#[derive(Serialize, Deserialize)]
pub(in crate::engine) struct Payment {
    pub(in crate::engine) id: String,
    pub(in crate::engine) subscription_id: u64,
    pub(in crate::engine) expires: String,
    pub(in crate::engine) is_paid: bool,
    #[serde(default)]
    pub(in crate::engine) payment_type: Option<String>,
    #[serde(default, rename = "data", skip_serializing)]
    invoice: Value,
}

impl Payment {
    pub(in crate::engine) fn decoded_invoice(&self) -> Option<invoice::InvoiceFields> {
        let encoded = self.invoice["lightning"].as_str()?;
        let fields = if self.is_paid {
            invoice::paid_invoice_fields(encoded)?
        } else {
            invoice::decode(encoded)?.fields
        };
        (fields.payment_hash == self.id).then_some(fields)
    }
}

#[derive(Deserialize)]
pub(in crate::engine) struct InvoiceReply {
    pub(in crate::engine) id: String,
    vm_id: u64,
    #[serde(default)]
    pub(in crate::engine) data: Value,
}

#[derive(Serialize, Debug, Copy, Clone, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(in crate::engine) enum MachineState {
    Requested,
    Provisioning,
    Running,
    Stopped,
    Unknown,
}

#[derive(Serialize)]
pub(in crate::engine) struct Machine<'a> {
    pub(in crate::engine) provider_account: &'a str,
    pub(in crate::engine) external_id: String,
    pub(in crate::engine) kind: &'static str,
    pub(in crate::engine) name: Option<String>,
    pub(in crate::engine) region: String,
    pub(in crate::engine) state: MachineState,
    pub(in crate::engine) public_ips: Vec<IpAddr>,
    pub(in crate::engine) reverse_dns: BTreeMap<IpAddr, String>,
    pub(in crate::engine) created_at: String,
    pub(in crate::engine) metadata: Value,
    pub(in crate::engine) expires: Option<String>,
    pub(in crate::engine) subscription_id: Option<u64>,
    pub(in crate::engine) template_id: u64,
    pub(in crate::engine) image_id: u64,
    pub(in crate::engine) ssh_key_id: u64,
}

#[derive(Deserialize)]
struct Vm {
    id: u64,
    created: String,
    #[serde(deserialize_with = "nullable")]
    expires: Option<String>,
    #[serde(deserialize_with = "nullable")]
    subscription_id: Option<u64>,
    mac_address: String,
    template: VmTemplate,
    image: Id,
    ssh_key: Id,
    ip_assignments: Vec<Assignment>,
    status: VmStatus,
}

fn nullable<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    deserializer: D,
) -> std::result::Result<Option<T>, D::Error> {
    Option::deserialize(deserializer)
}

#[derive(Deserialize)]
struct VmTemplate {
    id: u64,
    region: Id,
}

#[derive(Deserialize)]
struct VmStatus {
    state: String,
}

#[derive(Deserialize)]
struct Assignment {
    ip: String,
    reverse_dns: Option<String>,
}

impl Vm {
    fn machine(self, account: &str) -> Option<Machine<'_>> {
        let mut public_ips = Vec::new();
        let mut reverse_dns = BTreeMap::new();
        for assigned in self.ip_assignments {
            let (ip, _) = assigned.ip.split_once('/')?;
            let ip = ip.parse().ok()?;
            public_ips.push(ip);
            if let Some(ptr) = assigned.reverse_dns {
                reverse_dns.insert(ip, ptr);
            }
        }
        // DOM-7: lack of an observation alone does not tell us an order is unpaid.
        let state = match self.status.state.as_str() {
            "running" => MachineState::Running,
            "stopped" => MachineState::Stopped,
            "creating" | "waitingforip" => MachineState::Provisioning,
            "unknown"
                if self.expires.is_none()
                    && self.subscription_id.is_some()
                    && self.mac_address == "ff:ff:ff:ff:ff:ff"
                    && public_ips.is_empty() =>
            {
                MachineState::Requested
            }
            _ => MachineState::Unknown,
        };
        Some(Machine {
            provider_account: account,
            external_id: self.id.to_string(),
            kind: "virtual",
            name: None,
            region: self.template.region.id.to_string(),
            state,
            public_ips,
            reverse_dns,
            created_at: self.created,
            metadata: json!({"mac_address": self.mac_address, "state": self.status.state}),
            expires: self.expires,
            subscription_id: self.subscription_id,
            template_id: self.template.id,
            image_id: self.image.id,
            ssh_key_id: self.ssh_key.id,
        })
    }
}

#[cfg(test)]
mod tests;
