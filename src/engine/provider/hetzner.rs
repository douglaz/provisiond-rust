//! D-151, PRV-44/47: the Hetzner Cloud client. It buys by the hour on the account's later invoice, finds
//! its machines by a label that carries the operation, and never keeps what the provider writes in an error.
pub(in crate::engine) mod check;
mod credential;
#[cfg(test)]
mod tests;
use crate::{
    http,
    terms::{
        HETZNER_CURRENCIES, HetznerOffer, MONTH_HOURS, decimal_id, hetzner_offers,
        traffic_headroom_percent,
    },
    wire,
};
use k256::elliptic_curve::zeroize::Zeroizing;
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fmt,
    io::ErrorKind,
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    sync::Mutex,
    time::Duration,
};
use tokio::time::{Instant, sleep};

type Result<T> = std::result::Result<T, wire::Error>;
type Observer = Box<dyn Fn(Value) + Send + Sync>;

/// The label that names the create on the server and on its key (PRV-26's exact correlator).
const LABEL: &str = "provisiond_operation";
/// The one host that is given the token (D-151).
const ORIGIN: &str = "https://api.hetzner.cloud";
/// Provider prices have more digits than money needs. They are added in 10^-8 of a euro or a dollar: with that, and an
/// hour of at most `DEAREST_HOUR`, each price keeps its runway within 64 bits at every rate that a venue can
/// give and at every margin and haircut (LDG-33).
const PRICE_SCALE: u32 = 8;
const DEAREST_HOUR: u64 = 100 * 10_u64.pow(PRICE_SCALE);
const PAGE: usize = 50;
const PAGES: u64 = 40;
/// Below this many requests left in the hour no create begins, so that reads and deletes can go on.
const RESERVED_REQUESTS: u64 = 300;

/// `CHANGES` says whether this client may send anything but a GET. It is a part of the type: a `Client<false>` has none
/// of the methods that change something, and `send` refuses every other request of it (D-205).
pub(in crate::engine) struct Client<const CHANGES: bool = true> {
    endpoint: http::Endpoint,
    token: Zeroizing<String>,
    /// The name of the key that marks the project, and whether the token's project has it. Unknown until asked.
    marker: String,
    marked: Mutex<Option<bool>>,
    offers: Vec<HetznerOffer>,
    /// What the account is billed in, as the operator states it.
    currency: String,
    gross: bool,
    headroom_percent: u64,
    allow_orders: bool,
    read_bound: Duration,
    call_bound: Duration,
    /// The provider's last statement of the requests left, and when it was made.
    budget: Mutex<Option<(u64, Instant)>>,
    observer: Observer,
    /// Called when the token turns out to belong to another project.
    foreign: Box<dyn Fn(bool) + Send + Sync>,
}

impl fmt::Debug for Client {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Client")
            .field("token", &wire::REDACTED)
            .finish_non_exhaustive()
    }
}

#[derive(Deserialize)]
struct Server {
    id: u64,
    name: String,
    status: String,
    public_net: PublicNet,
    location: Named,
    #[serde(default)]
    outgoing_traffic: Option<u64>,
    #[serde(default)]
    included_traffic: Option<u64>,
    #[serde(default)]
    labels: BTreeMap<String, String>,
}
#[derive(Deserialize)]
struct PublicNet {
    ipv4: Option<Address>,
    ipv6: Option<Address>,
}
#[derive(Deserialize)]
struct Address {
    ip: String,
    #[serde(default)]
    blocked: bool,
}
#[derive(Deserialize)]
struct Named {
    name: String,
}
#[derive(Deserialize)]
struct PrimaryIp {
    id: u64,
    ip: String,
    assignee_id: Option<u64>,
    location: Named,
}
#[derive(Deserialize)]
struct SshKey {
    id: u64,
    name: String,
}
#[derive(Deserialize)]
struct ServerType {
    name: String,
    #[serde(default)]
    architecture: String,
    #[serde(default)]
    cores: Option<u32>,
    #[serde(default)]
    cpu_type: Option<String>,
    #[serde(default)]
    memory: Option<serde_json::Number>,
    #[serde(default)]
    disk: Option<u32>,
    prices: Vec<LocationPrice>,
    locations: Vec<TypeLocation>,
}
#[derive(Deserialize)]
struct TypeLocation {
    name: String,
    available: bool,
    deprecation: Option<serde::de::IgnoredAny>,
}
#[derive(Deserialize)]
struct LocationPrice {
    location: String,
    price_hourly: Amount,
    price_monthly: Amount,
    #[serde(default)]
    included_traffic: u64,
}
#[derive(Deserialize)]
struct Amount {
    net: String,
    gross: String,
}
#[derive(Deserialize)]
struct Pricing {
    currency: String,
    primary_ips: Vec<IpPrice>,
}
#[derive(Deserialize)]
struct IpPrice {
    #[serde(rename = "type")]
    kind: String,
    prices: Vec<IpLocationPrice>,
}
#[derive(Deserialize)]
struct IpLocationPrice {
    location: String,
    price_hourly: Amount,
}

impl ServerType {
    /// D-208: the numbers of the provider's own list. What it does not state is null.
    fn size(&self) -> Value {
        let shared = match self.cpu_type.as_deref() {
            Some("shared") => Some(true),
            Some("dedicated") => Some(false),
            _ => None,
        };
        json!({"cpus": self.cores, "cpus_shared": shared, "memory_gb": self.memory, "disk_gb": self.disk})
    }
    /// The processor as systems and images name it, which the provider does not.
    fn processor(&self) -> Option<&'static str> {
        match self.architecture.as_str() {
            "x86" => Some("x86_64"),
            "arm" => Some("aarch64"),
            _ => None,
        }
    }
}

impl Server {
    fn labelled(&self) -> Option<&String> {
        self.labels.get(LABEL)
    }
    fn addresses(&self) -> impl Iterator<Item = &Address> {
        [&self.public_net.ipv4, &self.public_net.ipv6]
            .into_iter()
            .flatten()
    }
    /// PRV-3/12, OPS-34: the domain's view. The provider's own words for a state are closed here.
    fn resource(&self, account: &Value) -> Value {
        let state = match self.status.as_str() {
            "running" | "stopping" => "running",
            "initializing" | "starting" | "migrating" => "provisioning",
            "off" => "stopped",
            "deleting" => "deleting",
            "rebuilding" => "rebuilding",
            _ => "unknown",
        };
        let ips: Vec<_> = self
            .addresses()
            .filter_map(|address| public_ip(&address.ip))
            .collect();
        json!({
            "external_id": self.id.to_string(), "account": account, "channel": "api",
            "correlator": self.labelled(), "present": true, "state": state, "name": self.name,
            "region": self.location.name, "public_ips": ips,
            "provider_restricted": self.addresses().any(|address| address.blocked),
            "traffic_bytes": self.outgoing_traffic,
            // A new server says 0 for some seconds, before the provider knows its allowance.
            "traffic_allowance_bytes": self.included_traffic.filter(|bytes| *bytes > 0),
        })
    }
}

/// An IPv4 address, or the first address of the server's IPv6 network, which the image configures.
fn public_ip(text: &str) -> Option<IpAddr> {
    if let Ok(v4) = text.parse::<Ipv4Addr>() {
        return Some(v4.into());
    }
    let network: Ipv6Addr = text.split('/').next()?.parse().ok()?;
    let address = u128::from(network);
    let host = if address & u128::from(u64::MAX) == 0 {
        address | 1
    } else {
        address
    };
    Some(Ipv6Addr::from(host).into())
}

/// An amount in units of 10^-8, rounded up, so that a price is never understated.
fn units(text: &str) -> Option<u64> {
    let (whole, fraction) = text.split_once('.').unwrap_or((text, ""));
    let digits = |s: &str| s.bytes().all(|b| b.is_ascii_digit());
    if whole.is_empty() || !digits(whole) || !digits(fraction) {
        return None;
    }
    let scale = PRICE_SCALE as usize;
    let kept = &fraction[..fraction.len().min(scale)];
    let more = fraction[kept.len()..].bytes().any(|b| b != b'0');
    format!("{whole}{kept:0<scale$}")
        .parse::<u64>()
        .ok()?
        .checked_add(more.into())
}
fn amount(units: u64) -> String {
    let one = 10_u64.pow(PRICE_SCALE);
    let scale = PRICE_SCALE as usize;
    let text = format!("{}.{:0scale$}", units / one, units % one);
    text.trim_end_matches('0').trim_end_matches('.').to_owned()
}

/// PRV-5/7/41: a closed kind and a fixed message. The provider's text is discarded.
fn error(kind: &str, message: &str, status: Option<u16>, accepted: Option<bool>) -> wire::Error {
    wire::Error::new(
        kind,
        message,
        false,
        json!({"status":status,"accepted":accepted}),
    )
}
fn refused(kind: &str, message: &str, retryable: bool) -> wire::Error {
    let mut refused = error(kind, message, None, Some(false));
    refused.0["retryable"] = json!(retryable);
    refused
}
fn bad_reply(write: bool) -> wire::Error {
    error(
        "provider",
        "invalid Hetzner Cloud response data",
        Some(200),
        Some(write),
    )
}
fn is(error: &wire::Error, status: u16) -> bool {
    error.0["details"]["status"] == status
}
/// PRV-5: a request that was accepted stays accepted, whatever a later one says.
fn after_acceptance(mut error: wire::Error) -> wire::Error {
    error.0["details"]["accepted"] = json!(true);
    if let Some(details) = error.0["details"].as_object_mut() {
        details.remove("never_sent");
    }
    error
}

/// D-151: an ordinary build sends the token to the provider alone. A test build asks a stand-in on the
/// loopback interface, and never the provider.
fn origin(descriptor: &Value, test_build: bool) -> anyhow::Result<&str> {
    use anyhow::Context as _;
    let stated = &descriptor["base_url"];
    if !test_build {
        anyhow::ensure!(
            stated.is_null(),
            "a Hetzner account must not state base_url"
        );
        return Ok(ORIGIN);
    }
    let local = |origin: &&str| origin.starts_with("http://127.0.0.1:");
    let stated = stated.as_str().filter(local);
    stated.context("a test build asks only a stand-in on the loopback interface")
}

impl<const CHANGES: bool> Client<CHANGES> {
    pub(in crate::engine) fn configured(
        descriptor: &Value,
        observer: impl Fn(Value) + Send + Sync + 'static,
        foreign: impl Fn(bool) + Send + Sync + 'static,
    ) -> anyhow::Result<Self> {
        use anyhow::Context as _;
        let text = |name: &'static str| descriptor[name].as_str().context(name);
        let seconds = |name: &'static str| {
            let n = descriptor[name].as_u64().filter(|n| *n > 0).context(name)?;
            anyhow::Ok(Duration::from_secs(n))
        };
        Ok(Self {
            endpoint: http::Endpoint::parse(origin(
                descriptor,
                cfg!(feature = "store-test-hooks"),
            )?)?,
            token: credential::api_token(text("credential_name")?)?,
            marker: text("project_marker")?.to_owned(),
            marked: Mutex::new(None),
            offers: hetzner_offers(descriptor)?,
            currency: text("currency")?.to_owned(),
            gross: descriptor["price_basis"] == "gross",
            headroom_percent: traffic_headroom_percent(descriptor)?,
            allow_orders: descriptor["allow_orders"] == true,
            read_bound: seconds("read_seconds")?,
            call_bound: seconds("call_seconds")?,
            budget: Mutex::new(None),
            observer: Box::new(observer),
            foreign: Box::new(foreign),
        })
    }

    /// PRV-41: which accounts share this token. Never stored.
    pub(in crate::engine) fn credential_id(&self) -> String {
        let mut digest = Sha256::new();
        digest.update(self.endpoint.origin());
        digest.update(self.token.as_bytes());
        format!("{:x}", digest.finalize())
    }

    /// One request. It is never repeated here: only its caller knows whether that is safe.
    async fn send(
        &self,
        method: &str,
        path: &str,
        body: Option<&Value>,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Vec<u8>> {
        let write = method != "GET";
        if write && !CHANGES {
            return Err(refused("unsupported", "this client only reads", false));
        }
        let body = body.map(|body| body.to_string().into_bytes());
        let mut headers = BTreeMap::from([
            ("Host".into(), self.endpoint.authority()),
            ("Connection".into(), "close".into()),
            ("User-Agent".into(), "provisiond".into()),
            (
                "Authorization".into(),
                format!("Bearer {}", self.token.as_str()),
            ),
        ]);
        if let Some(body) = &body {
            headers.insert("Content-Type".into(), "application/json".into());
            headers.insert("Content-Length".into(), body.len().to_string());
        }
        let request = http::Request {
            method: method.into(),
            target: format!("/v1{path}"),
            headers,
            body: body.unwrap_or_default(),
        };
        // PRV-12: only the direct read or delete of one resource can say that it is gone.
        let one = !write || method == "DELETE";
        let one = one
            && path
                .rsplit('/')
                .next()
                .is_some_and(|s| decimal_id(s).is_ok());
        let reply = http::call_provider(&self.endpoint, &request, deadline, one, on_accepted).await;
        (self.observer)(json!({"method":method,"path":request.target,"status":reply.status}));
        let left = match reply.status {
            Some(429) => Some(0),
            _ => reply.remaining,
        };
        if let Some(left) = left {
            *self.budget.lock().expect("rate budget") = Some((left, Instant::now()));
        }
        let accepted = match (write, reply.status) {
            (false, _) => Some(false),
            (true, Some(200..=299)) => Some(true),
            (true, Some(400..=499)) => Some(false),
            // PRV-5: a server error or a lost reply can follow a completed change.
            (true, _) if reply.sent => None,
            (true, _) => Some(false),
        };
        if let Some(status @ 300..=599) = reply.status {
            let kind = match status {
                401 => "authentication",
                404 => "not_found",
                409 => "conflict",
                429 => "rate_limited",
                _ => "provider",
            };
            let mut failure = error(
                kind,
                "Hetzner Cloud returned an HTTP error",
                Some(status),
                accepted,
            );
            failure.0["retryable"] = json!(matches!(status, 409 | 423 | 429));
            if status == 409 {
                failure.0["details"]["reason"] = json!("state");
            }
            return Err(failure);
        }
        reply.body.map_err(|failure| {
            let kind = match failure.kind() {
                ErrorKind::TimedOut => "timeout",
                ErrorKind::InvalidData => "provider",
                _ => "network",
            };
            let mut failure = error(
                kind,
                "Hetzner Cloud did not give a complete response",
                reply.status,
                accepted,
            );
            // PRV-5 (ADR-0065): no byte of a change left, so nothing can have changed.
            if write && !reply.sent && kind != "provider" {
                failure.0["details"]["never_sent"] = json!(true);
            }
            failure
        })
    }

    async fn get<T: DeserializeOwned>(&self, path: &str, deadline: Instant) -> Result<T> {
        let body = self.send("GET", path, None, deadline, None).await?;
        serde_json::from_slice(&body).map_err(|_| bad_reply(false))
    }

    /// One object of the provider, in the field that names its kind; `None` when it does not exist.
    async fn one<T: DeserializeOwned>(
        &self,
        kind: &str,
        id: u64,
        deadline: Instant,
    ) -> Result<Option<T>> {
        let field = kind.trim_end_matches('s');
        match self.get::<Value>(&format!("/{kind}/{id}"), deadline).await {
            Ok(mut body) if body[field]["id"] == id => serde_json::from_value(body[field].take())
                .map(Some)
                .map_err(|_| bad_reply(false)),
            Ok(_) => Err(bad_reply(false)),
            Err(error) if is(&error, 404) => Ok(None),
            Err(error) => Err(error),
        }
    }

    /// PRV-38: every page, or an error. A list whose end the provider does not state proves nothing.
    async fn all<T: DeserializeOwned>(
        &self,
        kind: &str,
        filter: &str,
        deadline: Instant,
    ) -> Result<Vec<T>> {
        let mut found = Vec::new();
        for page in 1..=PAGES {
            let path = format!("/{kind}?page={page}&per_page={PAGE}{filter}");
            let mut body: Value = self.get(&path, deadline).await?;
            let items: Vec<T> =
                serde_json::from_value(body[kind].take()).map_err(|_| bad_reply(false))?;
            found.extend(items);
            match body["meta"]["pagination"].get("next_page") {
                Some(Value::Null) => return Ok(found),
                Some(next) if *next == page + 1 => (),
                _ => break,
            }
        }
        Err(bad_reply(false))
    }

    /// D-151: whether the token belongs to the project that the operator marked. In any other project each
    /// of our servers would be a 404, and be recorded as gone while it runs. An account pass always asks;
    /// another call asks only until there is an answer.
    async fn prove_project(&self, path: &str, deadline: Instant) -> Result<()> {
        let known = *self.marked.lock().expect("project marker");
        let marked = match known {
            Some(marked) if path != "/enumerate" => marked,
            _ => {
                let filter = format!("&name={}", self.marker);
                let keys: Result<Vec<SshKey>> = self.all("ssh_keys", &filter, deadline).await;
                let keys = keys.map_err(|error| {
                    // Nothing of a change has been sent, so its outcome is certain.
                    let read = super::READS.contains(&path) || error.0["kind"] == "authentication";
                    if read { error } else { unproven() }
                })?;
                let marked = keys.iter().any(|key| key.name == self.marker);
                let before = self.marked.lock().expect("project marker").replace(marked);
                if before != Some(marked) {
                    (self.foreign)(!marked);
                }
                marked
            }
        };
        if marked { Ok(()) } else { Err(unproven()) }
    }

    /// The types that the provider sells, and the prices of the addresses.
    async fn catalogue(&self, deadline: Instant) -> Result<(Vec<ServerType>, Pricing)> {
        let types: Vec<ServerType> = self.all("server_types", "", deadline).await?;
        let mut body: Value = self.get("/pricing", deadline).await?;
        let pricing: Pricing =
            serde_json::from_value(body["pricing"].take()).map_err(|_| bad_reply(false))?;
        // Another currency than the stated one would sell at the wrong rate and count the wrong cents.
        if pricing.currency != self.currency {
            let known = |code: &&str| *code == pricing.currency;
            let billed = HETZNER_CURRENCIES.into_iter().find(known);
            let message = format!(
                "the Hetzner Cloud account is billed in {}, and its descriptor states {}",
                billed.unwrap_or("another currency"),
                self.currency
            );
            return Err(refused("provider", &message, false));
        }
        Ok((types, pricing))
    }

    /// PRV-13, D-151: the operator's products with today's price and stock.
    async fn listing(&self, deadline: Instant) -> Result<Value> {
        let (types, pricing) = self.catalogue(deadline).await?;
        Ok(self
            .offers
            .iter()
            .map(|offer| {
                let mut row = json!({
                    "id": offer.id, "name": offer.name, "kind": "virtual", "regions": [offer.location],
                    "recurring_price": null, "recurring_period": "hour", "setup_fee": "0",
                    "currency": self.currency, "period_seconds": 3600,
                    "billing_unit": {"seconds": 3600, "native_floor": null},
                    "install_strategies": [], "cancellation_bound": null, "attachments": [],
                    "sellable": false, "sold_out": true,
                    "image": offer.image, "architecture": offer.kind(&types).and_then(ServerType::processor),
                    "size": offer.kind(&types).map(ServerType::size),
                });
                if let Some(terms) = self.terms(offer, &types, &pricing) {
                    for (key, value) in terms.as_object().into_iter().flatten() {
                        row[key] = value.clone();
                    }
                }
                row
            })
            .collect())
    }

    /// The price and the traffic bound of a product that is in stock.
    fn terms(
        &self,
        offer: &HetznerOffer,
        types: &[ServerType],
        pricing: &Pricing,
    ) -> Option<Value> {
        let kind = offer.kind(types)?;
        offer.in_stock(kind).then_some(())?;
        self.price(offer, kind, pricing)
    }

    fn price(&self, offer: &HetznerOffer, kind: &ServerType, pricing: &Pricing) -> Option<Value> {
        let price = kind.prices.iter().find(|p| p.location == offer.location)?;
        let units = |price: &Amount| units(if self.gross { &price.gross } else { &price.net });
        let address = |kind: &str| {
            pricing
                .primary_ips
                .iter()
                .filter(|ip| ip.kind == kind)
                .flat_map(|ip| &ip.prices)
                .find(|p| p.location == offer.location)
                .map(|p| units(&p.price_hourly))
        };
        // An IPv4 address always has a price. An IPv6 network has one only where the list says so.
        let addresses = address("ipv4")??.checked_add(address("ipv6").unwrap_or(Some(0))?)?;
        let hourly = units(&price.price_hourly)?
            .checked_add(addresses)
            .filter(|hour| units(&price.price_hourly) != Some(0) && *hour <= DEAREST_HOUR)?;
        let monthly =
            units(&price.price_monthly)?.checked_add(addresses.checked_mul(MONTH_HOURS.into())?)?;
        let allowance = price.included_traffic;
        let headroom = (u128::from(allowance) * u128::from(self.headroom_percent)).div_ceil(100);
        let headroom = u64::try_from(headroom).ok().filter(|n| *n > 0)?;
        Some(json!({
            "recurring_price": amount(hourly), "month_limit": amount(monthly),
            "traffic_bound": {"allowance_bytes": allowance, "headroom_bytes": headroom},
            "sellable": true, "sold_out": false,
        }))
    }
}

impl Client {
    /// PRV-9: register the create's key under the operation's name.
    async fn register_key(
        &self,
        body: &Value,
        operation: &str,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value> {
        let low = |(left, at): (u64, Instant)| {
            left.saturating_add(at.elapsed().as_secs()) < RESERVED_REQUESTS
        };
        if self.budget.lock().expect("rate budget").is_some_and(low) {
            return Err(refused(
                "rate_limited",
                "the provider's request limit is nearly used up",
                true,
            ));
        }
        let key = body["request"]["ssh_public_keys"][0]
            .as_str()
            .ok_or_else(internal)?;
        let request = json!({"name":operation,"public_key":key,"labels":{LABEL:operation}});
        let reply = self
            .send("POST", "/ssh_keys", Some(&request), deadline, on_accepted)
            .await
            .map_err(|mut error| {
                if is(&error, 409) {
                    // The key that is there may be another customer's or the operator's own. It is
                    // not looked up, used or deleted.
                    error.0["message"] = json!(
                        "this SSH public key is in use by another order; try again in some minutes or use another key"
                    );
                }
                error
            })?;
        let reply: Value = serde_json::from_slice(&reply).map_err(|_| bad_reply(true))?;
        let id = reply["ssh_key"]["id"]
            .as_u64()
            .ok_or_else(|| bad_reply(true))?;
        if reply["ssh_key"]["name"] != operation {
            return Err(bad_reply(true));
        }
        Ok(json!({"id":id,"owned":true}))
    }

    async fn order(
        &self,
        body: &Value,
        operation: &str,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value> {
        let request = &body["request"];
        let offer = self.offer(request).ok_or_else(internal)?;
        let key = key_id(&body["key_id"])?;
        let mut order = json!({
            "name": server_name(request["hostname"].as_str().unwrap_or(""), operation),
            "server_type": offer.server_type, "location": offer.location, "image": offer.image,
            "ssh_keys": [key], "labels": {LABEL: operation}, "start_after_create": true,
            "public_net": {"enable_ipv4": true, "enable_ipv6": true},
        });
        if request["user_data"].is_string() {
            order["user_data"] = request["user_data"].clone();
        }
        let reply = self
            .send("POST", "/servers", Some(&order), deadline, on_accepted)
            .await
            .map_err(|error| {
                if !is(&error, 412) {
                    return error;
                }
                let mut gone = wire::Error::sold_out();
                gone.0["details"]["accepted"] = json!(false);
                gone
            })?;
        // The reply also holds a root password. Only this one field of it is ever read.
        #[derive(Deserialize)]
        struct Created {
            server: Server,
        }
        let created: Created = serde_json::from_slice(&reply).map_err(|_| bad_reply(true))?;
        if created
            .server
            .labelled()
            .is_none_or(|label| label != operation)
        {
            return Err(bad_reply(true));
        }
        Ok(json!({"accepted":true,"external_id":created.server.id.to_string()}))
    }

    /// PRV-13/OPS-11: delete the server that this `create` made, then prove that it is gone. What is
    /// accepted and not proven in time is left to reconciliation, which only reads.
    async fn delete(
        &self,
        id: u64,
        create: Option<&str>,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value> {
        let server = self.one::<Server>("servers", id, deadline).await;
        let server = server.map_err(|mut error| {
            if matches!(error.0["kind"].as_str(), Some("network" | "timeout")) {
                error.0["details"]["never_sent"] = json!(true);
            }
            error
        })?;
        let Some(server) = server else {
            return Ok(json!({"gone":true}));
        };
        if create.is_none() || server.labelled().map(String::as_str) != create {
            return Err(refused(
                "unsupported",
                "the server does not carry the label of this machine's order",
                false,
            ));
        }
        let path = format!("/servers/{id}");
        loop {
            match self
                .send("DELETE", &path, None, deadline, on_accepted)
                .await
            {
                Ok(_) => break,
                Err(error) if is(&error, 404) => break,
                // Locked by a running action, or throttled: certainly not accepted, so asked again.
                Err(error)
                    if [409, 423, 429].iter().any(|status| is(&error, *status))
                        && self.pause(deadline).await => {}
                Err(error) => return Err(error),
            }
        }
        while !self.is_gone::<Server>("servers", id, deadline).await? {
            if !self.pause(deadline).await {
                return Ok(json!({"accepted":true}));
            }
        }
        // The customer pays until now. Its addresses go with it. One that stays is never deleted here, because
        // it may be the operator's: an account pass reports it, and nothing more is bought until it is gone.
        Ok(json!({"gone":true}))
    }

    /// D-181: read the server that this `create` made and, where it is not as wanted yet, ask for one change. The
    /// answer is the reading from before that request: only the next one proves what became of it.
    async fn power(
        &self,
        id: u64,
        create: Option<&str>,
        action: Option<&str>,
        deadline: Instant,
    ) -> Result<Option<Server>> {
        let Some(server) = self.one::<Server>("servers", id, deadline).await? else {
            return Ok(None);
        };
        if create.is_none() || server.labelled().map(String::as_str) != create {
            return Err(refused(
                "unsupported",
                "the server does not carry the label of this machine's order",
                false,
            ));
        }
        let wanted = match action {
            Some("poweron") => server.status == "off",
            Some("shutdown" | "poweroff") => server.status != "off",
            Some(_) => return Err(internal()),
            None => false,
        };
        if let Some(action) = action.filter(|_| wanted) {
            let path = format!("/servers/{id}/actions/{action}");
            match self.send("POST", &path, None, deadline, None).await {
                // Locked by a running action, or throttled: the next step asks again.
                Err(error) if ![409, 423, 429].iter().any(|status| is(&error, *status)) => {
                    return Err(error);
                }
                _ => (),
            }
        }
        Ok(Some(server))
    }

    /// A second between two questions, if the time allows one more.
    async fn pause(&self, deadline: Instant) -> bool {
        let second = Duration::from_secs(1);
        let time = Instant::now() + second < deadline;
        if time {
            sleep(second).await;
        }
        time
    }

    /// Whether the object is certainly gone. A read that fails says no, except for a refused token.
    async fn is_gone<T: DeserializeOwned>(
        &self,
        kind: &str,
        id: u64,
        deadline: Instant,
    ) -> Result<bool> {
        match self.one::<T>(kind, id, deadline).await {
            Ok(found) => Ok(found.is_none()),
            Err(error) if is(&error, 401) => Err(after_acceptance(error)),
            Err(_) => Ok(false),
        }
    }

    fn offer(&self, request: &Value) -> Option<&HetznerOffer> {
        self.offers
            .iter()
            .find(|offer| request["offer"] == offer.id)
    }

    pub(in crate::engine) async fn call(
        &self,
        descriptor: &Value,
        path: &str,
        body: &Value,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value> {
        let account = &descriptor["account"];
        let text = |key: &str| body[key].as_str().ok_or_else(internal);
        let bound = if super::READS.contains(&path) {
            self.read_bound
        } else {
            self.call_bound
        };
        let deadline = Instant::now() + bound;
        self.prove_project(path, deadline).await?;
        let resources = |servers: Vec<Server>| -> Vec<Value> {
            servers.iter().map(|s| s.resource(account)).collect()
        };
        match path {
            "/offers" => self.listing(deadline).await,
            "/get" => {
                let external = text("external_id")?;
                if let Some(address) = external.strip_prefix("primary_ip-") {
                    let address = self
                        .one::<PrimaryIp>("primary_ips", decimal_id(address)?, deadline)
                        .await?;
                    return Ok(address.map_or(Value::Null, |ip| stray(&ip, account)));
                }
                let server = self
                    .one::<Server>("servers", decimal_id(external)?, deadline)
                    .await?;
                Ok(server.map_or(Value::Null, |server| server.resource(account)))
            }
            "/search" => {
                let operation = text("correlator")?;
                uuid::Uuid::try_parse(operation).map_err(|_| internal())?;
                let filter = format!("&label_selector={LABEL}%3D{operation}");
                let found = self.all("servers", &filter, deadline).await?;
                Ok(json!({"authoritative":true,"resources":resources(found),"in_progress":false}))
            }
            // PRV-13c: an hourly server can be deleted at any time.
            "/constraints" => Ok(json!({"earliest_cancellation_date":null})),
            "/enumerate" => {
                let mut found = resources(self.all("servers", "", deadline).await?);
                // An address without a server is billed too. It is reported like a foreign machine.
                let addresses: Vec<PrimaryIp> = self.all("primary_ips", "", deadline).await?;
                found.extend(
                    addresses
                        .iter()
                        .filter(|ip| ip.assignee_id.is_none())
                        .map(|ip| stray(ip, account)),
                );
                Ok(json!({"resources":found,"next":null,"complete":true}))
            }
            "/keys/list" => {
                let keys: Vec<SshKey> = self.all("ssh_keys", "", deadline).await?;
                // The provider copies a key into the server, so no registration is ever in use.
                let keys: Vec<_> = keys
                    .iter()
                    .filter(|key| key.name != self.marker)
                    .map(|key| json!({"id":key.id,"operation":key.name,"in_use":false}))
                    .collect();
                Ok(json!({"keys":keys,"complete":true}))
            }
            "/keys/delete" => {
                let path = format!("/ssh_keys/{}", key_id(&body["key_id"])?);
                match self.send("DELETE", &path, None, deadline, None).await {
                    Err(error) if !is(&error, 404) => Err(error),
                    _ => Ok(json!({"gone":true})),
                }
            }
            "/delete" => {
                let id = decimal_id(text("external_id")?)?;
                self.delete(id, body["correlator"].as_str(), deadline, on_accepted)
                    .await
            }
            "/power" => {
                let id = decimal_id(text("external_id")?)?;
                let (create, action) = (body["correlator"].as_str(), body["action"].as_str());
                let server = self.power(id, create, action, deadline).await?;
                Ok(server.map_or(Value::Null, |server| server.resource(account)))
            }
            "/keys" | "/order" if self.allow_orders => {
                let operation = text("operation")?;
                uuid::Uuid::try_parse(operation).map_err(|_| internal())?;
                if path == "/keys" {
                    self.register_key(body, operation, deadline, on_accepted)
                        .await
                } else {
                    self.order(body, operation, deadline, on_accepted).await
                }
            }
            _ => Err(wire::Error::new(
                "unsupported",
                "provider operation unavailable",
                false,
                json!({"provider_account":account,"capability":path,"accepted":false}),
            )),
        }
    }

    /// PRV-47: the caller's values, before anything is sent.
    pub(in crate::engine) fn validate(&self, request: &Value, offer: &Value) -> Result<()> {
        let mut bad = Vec::new();
        let configured = self.offer(request);
        if configured.is_none() {
            bad.push("/offer".into());
        }
        let image = &request["image"];
        if !image.is_null() && configured.is_none_or(|offer| *image != offer.image) {
            bad.push("/image".into());
        }
        let region = &request["region"];
        if !region.is_null()
            && !offer["regions"]
                .as_array()
                .is_some_and(|list| list.contains(region))
        {
            bad.push("/region".into());
        }
        let label = |part: &str| {
            (1..=63).contains(&part.len())
                && part.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
                && !part.starts_with('-')
                && !part.ends_with('-')
        };
        if !request["hostname"]
            .as_str()
            .is_some_and(|name| name.split('.').all(label))
        {
            bad.push("/hostname".into());
        }
        // PRV-9: one registration is bound to an order, so an order carries one key.
        let keys = request["ssh_public_keys"].as_array();
        let first = keys.and_then(|keys| keys.first()).and_then(Value::as_str);
        if !first.is_some_and(super::is_ed25519) {
            bad.push("/ssh_public_keys/0".into());
        }
        if keys.is_some_and(|keys| keys.len() > 1) {
            bad.push("/ssh_public_keys/1".into());
        }
        for option in request["provider_options"]
            .as_object()
            .into_iter()
            .flatten()
        {
            bad.push(format!("/provider_options{}", wire::pointer(option.0)));
        }
        wire::least(bad).map_err(|mut error| {
            error.0["details"]["accepted"] = json!(false);
            error
        })
    }
}

impl HetznerOffer {
    fn kind<'a>(&self, types: &'a [ServerType]) -> Option<&'a ServerType> {
        types.iter().find(|kind| kind.name == self.server_type)
    }
    fn in_stock(&self, kind: &ServerType) -> bool {
        kind.locations.iter().any(|place| {
            place.name == self.location && place.available && place.deprecation.is_none()
        })
    }
}

/// The request was held back here, because the token's project is not the one that the operator marked.
fn unproven() -> wire::Error {
    let mut held = super::not_sent("conflict", "state");
    held.0["retryable"] = json!(true);
    held
}

fn internal() -> wire::Error {
    error(
        "internal",
        "missing Hetzner Cloud driver input",
        None,
        Some(false),
    )
}

/// The store keeps a registration as text and a reply gives a number.
fn key_id(value: &Value) -> Result<u64> {
    match value {
        Value::String(id) => decimal_id(id),
        value => value.as_u64().ok_or_else(internal),
    }
}

fn stray(ip: &PrimaryIp, account: &Value) -> Value {
    json!({
        "external_id": format!("primary_ip-{}", ip.id), "account": account, "channel": "api",
        "correlator": null, "present": true, "state": "unknown", "region": ip.location.name,
        "public_ips": public_ip(&ip.ip).into_iter().collect::<Vec<_>>(),
    })
}

/// A name must be unique in the project, so the customer's host name gets a part of the operation.
fn server_name(hostname: &str, operation: &str) -> String {
    let (first, rest) = hostname.split_once('.').unwrap_or((hostname, ""));
    let first = &first[..first.len().min(54)];
    let first = if first.is_empty() { "machine" } else { first };
    let name = format!("{}-{}", first, &operation[..8]);
    if rest.is_empty() || name.len() + 1 + rest.len() > 253 {
        name
    } else {
        format!("{name}.{rest}")
    }
}
