//! PRV-5/7/9/13/26/32/40/41/42/43: the dedicated auction driver.
mod offers;
pub(in crate::engine) mod ssh;
use super::{MutationAuthority, not_sent};
use crate::{http, terms::decimal_id, wire::Error};
use base64::{
    Engine as _,
    engine::general_purpose::{STANDARD, STANDARD_NO_PAD},
};
use chrono::{DateTime, NaiveDate, Utc};
use k256::elliptic_curve::zeroize::Zeroizing;
use md5::Md5;
use ring::{
    rand::{SecureRandom, SystemRandom},
    signature::{Ed25519KeyPair, KeyPair},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, VecDeque},
    io::ErrorKind,
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    sync::atomic::{AtomicBool, AtomicI64, Ordering},
    time::Duration,
};
use tokio::{sync::Mutex, time::Instant};

const ORIGIN: &str = "https://robot-ws.your-server.de";
const MARKET: &str = "/order/server_market/product";
const TRANSACTIONS: &str = "/order/server_market/transaction";
const WINDOW: Duration = Duration::from_secs(3600);
const TEST: bool = cfg!(feature = "store-test-hooks");
type Result<T> = std::result::Result<T, Error>;

pub(in crate::engine) struct Client {
    endpoint: http::Endpoint,
    credential: Login,
    credential_id: String,
    account: String,
    marker: String,
    read_bound: Duration,
    call_bound: Duration,
    refused: AtomicBool,
    order_closed_until: AtomicI64,
    state: Mutex<State>,
    observe: Box<dyn Fn(Value) + Send + Sync>,
}

#[derive(Default)]
struct State {
    proven: bool,
    server_calls: VecDeque<Instant>,
    boot_calls: VecDeque<Instant>,
    reset_calls: VecDeque<Instant>,
    direct_reads: BTreeMap<u64, Instant>,
    transactions: Option<(Instant, Vec<Value>)>,
    uploaded: BTreeMap<String, (String, Instant)>,
}

/// Codes that affect a decision. All other upstream text, including messages,
/// URLs and unexpected codes, stays inside the transport.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Code {
    Missing,
    ServerMissing,
    Conflict,
    Precondition,
    Throttled,
    Other,
}

#[derive(Debug)]
struct Failure {
    error: Error,
    code: Code,
}

impl From<Failure> for Error {
    fn from(failure: Failure) -> Self {
        failure.error
    }
}

fn failure(kind: &str, message: &str, status: Option<u16>, accepted: Option<bool>) -> Error {
    Error::new(
        kind,
        message,
        false,
        json!({"status":status,"accepted":accepted}),
    )
}

fn bad_reply() -> Error {
    failure("provider", "invalid Robot response", Some(200), Some(false))
}

fn internal() -> Error {
    not_sent("conflict", "state")
}

fn before_mutation(mut error: Error) -> Error {
    error.0["details"]["accepted"] = json!(false);
    error.0["details"]["never_sent"] = json!(true);
    error
}

fn sold(status: Option<u16>) -> Error {
    let mut error = Error::sold_out();
    error.0["details"]["accepted"] = json!(false);
    if let Some(status) = status {
        error.0["details"]["status"] = json!(status);
    } else {
        error.0["details"]["never_sent"] = json!(true);
    }
    error
}

fn fingerprint(text: &str) -> bool {
    text.len() == 47
        && text.bytes().enumerate().all(|(i, b)| {
            if i % 3 == 2 {
                b == b':'
            } else {
                b.is_ascii_digit() || (b'a'..=b'f').contains(&b)
            }
        })
}

fn ssh_key() -> Result<(String, String)> {
    let mut seed = Zeroizing::new([0_u8; 32]);
    SystemRandom::new()
        .fill(&mut *seed)
        .map_err(|_| internal())?;
    let mut blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20".to_vec();
    {
        let key = Ed25519KeyPair::from_seed_unchecked(&*seed).map_err(|_| internal())?;
        blob.extend_from_slice(key.public_key().as_ref());
    }
    let fingerprint = <Md5 as md5::Digest>::digest(&blob)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<Vec<_>>()
        .join(":");
    Ok((
        format!("ssh-ed25519 {}", STANDARD.encode(blob)),
        fingerprint,
    ))
}

struct Login {
    authorization: Zeroizing<String>,
    user: Zeroizing<String>,
    password: Zeroizing<String>,
}

impl Login {
    fn safe_text(&self, value: &str) -> bool {
        !value.contains(self.user.as_str())
            && !value.contains(self.password.as_str())
            && !value.contains(self.authorization.trim_start_matches("Basic "))
            && !value.contains(char::is_control)
    }

    fn safe_pin(&self, value: &str) -> bool {
        let digest = value.strip_prefix("SHA256:").unwrap_or(value);
        self.safe_text(value)
            && STANDARD_NO_PAD.decode(digest).is_ok_and(|decoded| {
                [self.user.as_bytes(), self.password.as_bytes()]
                    .iter()
                    .all(|secret| !decoded.windows(secret.len()).any(|part| part == *secret))
            })
    }
}

fn basic(name: &str, origin: &str) -> anyhow::Result<(Login, String)> {
    use anyhow::{Context, ensure};
    ensure!(
        !name.is_empty()
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b)),
        "invalid Robot credential name"
    );
    ensure!(
        std::env::var_os(name).is_none(),
        "Robot credentials must be supplied in the credentials directory"
    );
    let directory = crate::environment::credentials_directory()
        .context("missing absolute credentials directory")?;
    let contents = Zeroizing::new(
        std::fs::read(directory.join(name))
            .map_err(|_| anyhow::anyhow!("cannot read Robot credential"))?,
    );
    let contents = contents.strip_suffix(b"\n").unwrap_or(&contents);
    let split = contents
        .iter()
        .position(|b| *b == b'\n')
        .context("invalid Robot credential")?;
    let (user, rest) = contents.split_at(split);
    let password = &rest[1..];
    let valid = |s: &[u8]| (1..=512).contains(&s.len()) && s.iter().all(u8::is_ascii_graphic);
    ensure!(
        valid(user) && !user.contains(&b':') && valid(password),
        "invalid Robot credential"
    );
    // Compare webservice users in process only. A changed password must not make
    // a second configuration of the same user eligible for its own caps.
    let mut digest = Sha256::new();
    digest.update(origin.as_bytes());
    digest.update([0]);
    digest.update(user);
    let mut bytes = Zeroizing::new(user.to_vec());
    bytes.push(b':');
    bytes.extend_from_slice(password);
    let mut header = Zeroizing::new(String::from("Basic "));
    STANDARD.encode_string(&*bytes, &mut header);
    let credential = Login {
        authorization: header,
        user: Zeroizing::new(std::str::from_utf8(user)?.to_owned()),
        password: Zeroizing::new(std::str::from_utf8(password)?.to_owned()),
    };
    Ok((credential, format!("{:x}", digest.finalize())))
}

fn form(fields: &[(&str, &str)]) -> Vec<u8> {
    fn encode(value: &str) -> String {
        let mut output = String::new();
        for b in value.bytes() {
            if b.is_ascii_alphanumeric() || b"-_.~".contains(&b) {
                output.push(char::from(b));
            } else {
                use std::fmt::Write;
                write!(output, "%{b:02X}").expect("string");
            }
        }
        output
    }
    fields
        .iter()
        .map(|(key, value)| format!("{}={}", encode(key), encode(value)))
        .collect::<Vec<_>>()
        .join("&")
        .into_bytes()
}

/// PRV-13/13c: dated provider replies name a civil day in Berlin. PostgreSQL
/// converts the explicit zone to an instant at the machine write.
fn date(value: &Value, end: bool) -> Option<String> {
    let value = value.as_str()?;
    if let Ok(instant) = DateTime::parse_from_rfc3339(value) {
        return Some(instant.with_timezone(&Utc).to_rfc3339());
    }
    let day = NaiveDate::parse_from_str(value, "%Y-%m-%d").ok()?;
    let time = if end { "23:59:59.999999" } else { "00:00:00" };
    Some(format!("{day} {time} Europe/Berlin"))
}

impl Client {
    pub(super) fn configured(
        descriptor: &Value,
        observe: impl Fn(Value) + Send + Sync + 'static,
    ) -> anyhow::Result<Self> {
        use anyhow::{Context, ensure};
        let endpoint = if TEST {
            let url = descriptor["base_url"]
                .as_str()
                .context("Robot tests require a loopback URL")?;
            let endpoint = http::Endpoint::parse(url)?;
            ensure!(
                matches!(endpoint, http::Endpoint::Loopback(_)),
                "Robot tests require a loopback URL"
            );
            endpoint
        } else {
            ensure!(
                descriptor["base_url"].is_null(),
                "Robot does not support base_url"
            );
            http::Endpoint::parse(ORIGIN)?
        };
        let text = |key: &str| descriptor[key].as_str().context("missing Robot setting");
        let (credential, credential_id) = basic(text("credential_name")?, &endpoint.origin())?;
        let bound = |key: &str| {
            descriptor[key]
                .as_u64()
                .filter(|n| *n > 0)
                .map(Duration::from_secs)
                .context("missing Robot request bound")
        };
        Ok(Self {
            endpoint,
            credential,
            credential_id,
            account: text("account")?.into(),
            marker: text("project_marker")?.into(),
            read_bound: bound("read_seconds")?,
            call_bound: bound("call_seconds")?,
            refused: AtomicBool::new(false),
            order_closed_until: AtomicI64::new(0),
            state: Mutex::default(),
            observe: Box::new(observe),
        })
    }

    pub(super) fn credential_id(&self) -> &str {
        &self.credential_id
    }
    pub(super) fn refused(&self) -> bool {
        self.refused.load(Ordering::Acquire)
    }
    pub(super) fn order_closed_until(&self) -> i64 {
        self.order_closed_until.load(Ordering::Acquire)
    }

    fn alarm(&self, kind: &str, message: &str, details: Value) {
        crate::alarm::named_alarm(
            "engine",
            kind,
            &uuid::Uuid::new_v4().to_string(),
            message,
            &details,
        );
    }

    /// Every numbered server write is checked here, including fallback cancellation.
    /// Only the engine's store read can supply the matching write authority.
    async fn send(
        &self,
        state: &mut State,
        request: Request<'_>,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> std::result::Result<Value, Failure> {
        let (method, path, form) = match request {
            Request::Get(path) => ("GET", path.to_owned(), vec![]),
            Request::Register(fields) => ("POST", "/key".into(), form(fields)),
            Request::DropKey(key) => (
                "DELETE",
                format!("/key/{}", key.replace(':', "%3A")),
                vec![],
            ),
            Request::Order(fields) => ("POST", TRANSACTIONS.into(), form(fields)),
            Request::Rescue {
                server,
                action,
                authority,
            } => {
                let step = match action {
                    RescueWrite::Activate(_) | RescueWrite::Enter | RescueWrite::Clear => {
                        "installing"
                    }
                    RescueWrite::End | RescueWrite::Restart => "restarting",
                };
                if !install_proof(authority, &self.account, server, step) {
                    return Err(Failure {
                        error: internal(),
                        code: Code::Other,
                    });
                }
                match action {
                    RescueWrite::Activate(key) => (
                        "POST",
                        format!("/boot/{server}/rescue"),
                        form(&[("os", "linux"), ("authorized_key[]", key)]),
                    ),
                    RescueWrite::Clear | RescueWrite::End => {
                        ("DELETE", format!("/boot/{server}/rescue"), vec![])
                    }
                    RescueWrite::Enter | RescueWrite::Restart => {
                        ("POST", format!("/reset/{server}"), form(&[("type", "hw")]))
                    }
                }
            }
            Request::Cancel {
                server,
                authority,
                day,
            } => {
                if !authority.is_some_and(|proof| proof.delete == Some(server))
                    && !install_proof(authority, &self.account, server, "cancelling")
                {
                    return Err(Failure {
                        error: not_sent("conflict", "state"),
                        code: Code::Other,
                    });
                }
                (
                    "POST",
                    format!("/server/{server}/cancellation"),
                    form(&[("cancellation_date", day), ("reserve_location", "false")]),
                )
            }
        };
        let held = |error| Failure {
            error,
            code: Code::Other,
        };
        if self.refused() {
            return Err(held(super::credential_stopped()));
        }
        if !TEST {
            let budget = if path == "/server" || path.starts_with("/server/") {
                Some((
                    &mut state.server_calls,
                    if method == "GET" { 95 } else { 100 },
                    "server_read_budget",
                ))
            } else if path.starts_with("/boot/") {
                Some((&mut state.boot_calls, 500, "boot_budget"))
            } else if path.starts_with("/reset/") {
                Some((&mut state.reset_calls, 50, "reset_budget"))
            } else {
                None
            };
            if let Some((calls, limit, reason)) = budget {
                let now = Instant::now();
                calls.retain(|at| now.duration_since(*at) < WINDOW);
                if calls.len() >= limit {
                    return Err(held(not_sent("rate_limited", reason)));
                }
                calls.push_back(now);
            }
        }
        let change = matches!(
            request,
            Request::Order(_) | Request::Cancel { .. } | Request::Rescue { .. }
        );
        let activation = matches!(
            request,
            Request::Rescue {
                action: RescueWrite::Activate(_),
                ..
            }
        );
        let body = form;
        let mut headers = BTreeMap::from([
            ("Host".into(), self.endpoint.authority()),
            ("Connection".into(), "close".into()),
            (
                "Authorization".into(),
                self.credential.authorization.to_string(),
            ),
        ]);
        if method == "POST" {
            headers.insert(
                "Content-Type".into(),
                "application/x-www-form-urlencoded".into(),
            );
            headers.insert("Content-Length".into(), body.len().to_string());
        }
        let request = http::Request {
            method: method.into(),
            target: path.clone(),
            body,
            headers,
        };
        let reply =
            http::call_provider_json_errors(&self.endpoint, &request, deadline, on_accepted).await;
        (self.observe)(json!({"method":method,"path":path,"status":reply.status}));
        let accepted = match (change, reply.status, reply.sent) {
            (true, Some(200..=299), _) => Some(true),
            (true, Some(500..=599) | None, true) => None,
            _ => Some(false),
        };
        // A login refusal is known from the status line alone.
        if reply.status == Some(401) {
            let kind = if path.starts_with("/order/") {
                // Ordering can be disabled independently. Reprove the login
                // outside that namespace before any further request so a
                // revoked login cannot keep failing on ordering paths alone.
                state.proven = false;
                "provider"
            } else {
                self.refused.store(true, Ordering::Release);
                "authentication"
            };
            return Err(held(failure(
                kind,
                if kind == "provider" {
                    "Robot ordering is not activated"
                } else {
                    "Robot refused the webservice login"
                },
                reply.status,
                accepted,
            )));
        }
        // PRV-7/RSC-11: a successful activation contains a password. Drop the
        // entire body without decoding or surfacing any of its fields.
        if activation && matches!(reply.status, Some(200..=299)) {
            if let Ok(body) = reply.body {
                let _body = Zeroizing::new(body);
                return Ok(Value::Null);
            }
            return Err(held(failure(
                "provider",
                "Robot activation reply was incomplete",
                reply.status,
                Some(true),
            )));
        }
        let error_code = reply
            .body
            .as_ref()
            .ok()
            .and_then(|body| serde_json::from_slice::<Value>(body).ok())
            .map(|v| v["error"].clone())
            .unwrap_or_default();
        let code = match (reply.status, error_code["code"].as_str()) {
            (Some(404), Some("NOT_FOUND")) => Code::Missing,
            (Some(404), Some("SERVER_NOT_FOUND")) => Code::ServerMissing,
            (Some(409), Some("CONFLICT")) => Code::Conflict,
            (Some(412), Some("PRECONDITION_FAILED")) => Code::Precondition,
            (Some(403), Some("RATE_LIMIT_EXCEEDED")) => Code::Throttled,
            _ => Code::Other,
        };
        if code == Code::Throttled {
            let seconds = error_code["interval"]
                .as_i64()
                .filter(|n| (1..=i64::from(i32::MAX)).contains(n))
                .unwrap_or(if path.starts_with("/order/") {
                    86_400
                } else {
                    3600
                });
            let until = Utc::now().timestamp_millis().saturating_add(seconds * 1000);
            if path.starts_with("/order/")
                || path == "/server"
                || path.starts_with("/server/")
                || path.starts_with("/key")
            {
                self.order_closed_until.fetch_max(until, Ordering::AcqRel);
            }
            self.alarm(
                "provider_rate_limited",
                "Robot request limit reached",
                json!({"provider_account":self.account,"path":path,"interval":seconds}),
            );
            let mut error = failure(
                "rate_limited",
                "Robot request limit reached",
                reply.status,
                accepted,
            );
            error.0["retryable"] = json!(true);
            error.0["details"]["retry_after_ms"] = json!(seconds * 1000);
            return Err(Failure { error, code });
        }
        if let Some(status @ 300..=599) = reply.status {
            let kind = match status {
                404 => "not_found",
                409 => "conflict",
                _ => "provider",
            };
            let mut error = failure(kind, "Robot returned an HTTP error", Some(status), accepted);
            if kind == "conflict" {
                error.0["details"]["reason"] = json!("state");
            }
            return Err(Failure { error, code });
        }
        let bytes = reply.body.map_err(|error| {
            let kind = match error.kind() {
                ErrorKind::TimedOut => "timeout",
                ErrorKind::InvalidData => "provider",
                _ => "network",
            };
            let mut error = failure(
                kind,
                "Robot did not give a complete response",
                reply.status,
                accepted,
            );
            if !reply.sent
                || !change && matches!(request.target.as_str(), "/key") && method == "POST"
            {
                error.0["details"]["never_sent"] = json!(true);
            }
            held(error)
        })?;
        if matches!(request.method.as_str(), "DELETE" | "POST") && bytes.is_empty() {
            return Ok(Value::Null);
        }
        serde_json::from_slice(&bytes).map_err(|_| {
            held(failure(
                "provider",
                "invalid Robot response",
                reply.status,
                accepted,
            ))
        })
    }

    async fn get(
        &self,
        state: &mut State,
        path: &str,
        deadline: Instant,
    ) -> std::result::Result<Value, Failure> {
        self.send(state, Request::Get(path), deadline, None).await
    }

    async fn list(
        &self,
        state: &mut State,
        path: &str,
        empty: Code,
        deadline: Instant,
    ) -> Result<Vec<Value>> {
        match self.get(state, path, deadline).await {
            Ok(Value::Array(list)) => Ok(list),
            Ok(_) => Err(bad_reply()),
            Err(failure) if failure.code == empty => Ok(Vec::new()),
            Err(failure) => Err(failure.into()),
        }
    }

    async fn keys(&self, state: &mut State, deadline: Instant) -> Result<Vec<Value>> {
        let keys = self.list(state, "/key", Code::Missing, deadline).await?;
        if keys.iter().any(|row| !row["key"]["name"].is_string()) {
            return Err(bad_reply());
        }
        state.proven = keys.iter().any(|row| row["key"]["name"] == self.marker);
        super::project_alarm(&self.account, !state.proven);
        if !state.proven {
            return Err(not_sent("conflict", "state"));
        }
        Ok(keys)
    }

    async fn servers(&self, state: &mut State, deadline: Instant) -> Result<BTreeMap<u64, Value>> {
        self.list(state, "/server", Code::ServerMissing, deadline)
            .await?
            .into_iter()
            .try_fold(BTreeMap::new(), |mut servers, mut row| {
                let id = number(&row["server"])?;
                if servers.insert(id, row["server"].take()).is_some() {
                    return Err(bad_reply());
                }
                Ok(servers)
            })
    }

    async fn enumerate(&self, state: &mut State, deadline: Instant) -> Result<Value> {
        let servers = self.servers(state, deadline).await?;
        let mut resources = servers
            .iter()
            .map(|(id, s)| Ok((*id, self.server(s, &Value::Null)?)))
            .collect::<Result<BTreeMap<_, _>>>()?;
        let mut attachments = Vec::new();
        for (path, kind) in [("/ip", "ip"), ("/subnet", "subnet")] {
            let entries = self.list(state, path, Code::Missing, deadline).await?;
            for entry in entries {
                let ip = &entry[kind];
                let address = ip["ip"]
                    .as_str()
                    .and_then(|ip| ip.parse::<IpAddr>().ok())
                    .ok_or_else(bad_reply)?;
                let id = ip["server_number"].as_u64();
                if let Some(server) = id.and_then(|n| resources.get_mut(&n)) {
                    if let Some(locked) = ip["locked"].as_bool() {
                        server["provider_restricted"] =
                            json!(locked || server["provider_restricted"] == true);
                    }
                } else {
                    if !self.credential.safe_text(&address.to_string()) {
                        return Err(bad_reply());
                    }
                    let key = match address {
                        IpAddr::V4(ip) => format!("{kind}-v4-{:08x}", u32::from(ip)),
                        IpAddr::V6(ip) => format!("{kind}-v6-{:032x}", u128::from(ip)),
                    };
                    attachments.push(json!({"account":self.account,"external_id":key,
                        "address":address,"attachment":true,"present":true}));
                }
            }
        }
        let resources: Vec<_> = resources.into_values().chain(attachments).collect();
        Ok(json!({"complete":true,"resources":resources,"next":null}))
    }

    fn server(&self, s: &Value, correlator: &Value) -> Result<Value> {
        let id = number(s)?;
        let name = s["server_name"]
            .as_str()
            .map(|name| {
                if self.credential.safe_text(name) {
                    name
                } else {
                    crate::wire::REDACTED
                }
            })
            .ok_or_else(bad_reply)?;
        let region = s["dc"]
            .as_str()
            .and_then(offers::region)
            .filter(|region| self.credential.safe_text(region))
            .ok_or_else(bad_reply)?;
        let cancelled = s["cancelled"].as_bool().ok_or_else(bad_reply)?;
        let state = if cancelled {
            "cancellation_scheduled"
        } else {
            match s["status"].as_str() {
                Some("ready") => "running",
                Some("in process") => "provisioning",
                _ => "unknown",
            }
        };
        let mut ips = Vec::new();
        if let Some(v4) = s["server_ip"]
            .as_str()
            .and_then(|s| s.parse::<Ipv4Addr>().ok())
            .filter(|ip| self.credential.safe_text(&ip.to_string()))
        {
            ips.push(IpAddr::V4(v4));
        }
        if let Some(v6) = s["server_ipv6_net"]
            .as_str()
            .and_then(|s| s.parse::<Ipv6Addr>().ok())
            .filter(|ip| self.credential.safe_text(&ip.to_string()))
        {
            ips.push(IpAddr::V6(v6));
        }
        Ok(
            json!({"present":true,"account":self.account,"external_id":id.to_string(),"channel":"server_market",
            "state":state,"name":name,"region":region,"public_ips":ips,"cancelled":cancelled,
            "provider_restricted":s["locked"].as_bool(),"correlator":correlator}),
        )
    }

    async fn server_read(
        &self,
        state: &mut State,
        server: u64,
        deadline: Instant,
    ) -> Result<Option<Value>> {
        match self
            .get(state, &format!("/server/{server}"), deadline)
            .await
        {
            Ok(mut value) if number(&value["server"]).ok() == Some(server) => {
                Ok(Some(value["server"].take()))
            }
            Ok(_) => {
                let mut error = bad_reply();
                error.0["details"]["reason"] = json!("server_number_mismatch");
                Err(error)
            }
            Err(failure) if failure.code == Code::ServerMissing => Ok(None),
            Err(failure) => Err(failure.into()),
        }
    }

    async fn constraints(
        &self,
        state: &mut State,
        server: u64,
        deadline: Instant,
    ) -> std::result::Result<Value, Failure> {
        let path = format!("/server/{server}/cancellation");
        let mut row = self.get(state, &path, deadline).await?;
        if row["cancellation"]["server_number"] != server {
            return Err(Failure {
                error: bad_reply(),
                code: Code::Other,
            });
        }
        Ok(row["cancellation"].take())
    }

    async fn delete(
        &self,
        state: &mut State,
        id: u64,
        authority: Option<&MutationAuthority>,
        today: &str,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value> {
        let request = |day| Request::Cancel {
            server: id,
            authority,
            day,
        };
        let first = self
            .send(state, request("now"), deadline, on_accepted)
            .await;
        let response = match first {
            Ok(value) => Some(value["cancellation"].clone()),
            Err(error) if error.code == Code::ServerMissing => return Ok(json!({"gone":true})),
            Err(original)
                if original.error.0["details"]["status"] == 409
                    || original.error.0["details"]["status"] == 400 =>
            {
                let delayed = || {
                    self.alarm(
                        "provider_cancellation_delayed",
                        "Robot refused immediate cancellation",
                        json!({"provider_account":self.account,"external_id":id.to_string()}),
                    );
                };
                let row = match self.constraints(state, id, deadline).await {
                    Ok(row) => row,
                    Err(refusal) if refusal.code == Code::ServerMissing => {
                        return Ok(json!({"gone":true}));
                    }
                    Err(_) => {
                        delayed();
                        return Err(original.into());
                    }
                };
                if row["cancelled"] == true {
                    Some(row)
                } else {
                    let Some(day) = row["earliest_cancellation_date"]
                        .as_str()
                        .filter(|_| date(&row["earliest_cancellation_date"], false).is_some())
                    else {
                        delayed();
                        return Err(original.into());
                    };
                    if NaiveDate::parse_from_str(day, "%Y-%m-%d").is_err() || day <= today {
                        delayed();
                        return Err(original.into());
                    }
                    match self.send(state, request(day), deadline, on_accepted).await {
                        Ok(value) => Some(value["cancellation"].clone()),
                        Err(error) if error.code == Code::ServerMissing => {
                            return Ok(json!({"gone":true}));
                        }
                        Err(error) => {
                            delayed();
                            return Err(error.into());
                        }
                    }
                }
            }
            Err(error) => return Err(error.into()),
        };
        let row = response.expect("accepted or observed cancellation");
        let scheduled = self.scheduled(id, &row);
        if matches!(self.server_read(state, id, deadline).await, Ok(None)) {
            let mut outcome = scheduled.unwrap_or_else(|| json!({}));
            outcome["gone"] = json!(true);
            return Ok(outcome);
        }
        scheduled.ok_or_else(|| {
            failure(
                "provider",
                "Robot cancellation has no effective date",
                Some(200),
                Some(true),
            )
        })
    }

    fn scheduled(&self, id: u64, row: &Value) -> Option<Value> {
        if row["server_number"] != id || row["cancelled"] != true {
            return None;
        }
        Some(json!({"accepted":true,
            "effective_cancellation_date":date(&row["cancellation_date"], true)?,
            "earliest_cancellation_date":date(&row["earliest_cancellation_date"], false)}))
    }

    async fn search(
        &self,
        state: &mut State,
        correlator: &str,
        deadline: Instant,
    ) -> Result<Value> {
        if !fingerprint(correlator) {
            return Err(internal());
        }
        if state
            .transactions
            .as_ref()
            .is_none_or(|(at, _)| TEST || at.elapsed() >= Duration::from_secs(15))
        {
            let rows = self
                .list(state, TRANSACTIONS, Code::Missing, deadline)
                .await?;
            state.transactions = Some((Instant::now(), rows));
        }
        let (_, rows) = state
            .transactions
            .as_ref()
            .expect("filled transaction listing");
        let mut matches = Vec::new();
        let mut complete = true;
        for row in rows {
            let t = &row["transaction"];
            let keys = t["authorized_key"]
                .as_array()
                .map_or(&[][..], Vec::as_slice);
            if t["status"] != "cancelled"
                && !keys
                    .iter()
                    .any(|key| key["key"]["fingerprint"].as_str().is_some_and(fingerprint))
            {
                complete = false;
            }
            if keys
                .iter()
                .any(|key| key["key"]["fingerprint"] == correlator)
            {
                matches.push(t);
            }
        }
        let mut result = json!({"authoritative":complete,"resources":[],"in_progress":false});
        let [transaction] = matches.as_slice() else {
            if !matches.is_empty() {
                let mut error = failure(
                    "provider",
                    "multiple Robot transactions match an order",
                    Some(200),
                    Some(false),
                );
                error.0["details"]["reason"] = json!("duplicate_delivery_fingerprint");
                return Err(error);
            }
            return Ok(result);
        };
        result["product_id"] = json!(
            transaction["product"]["id"]
                .as_u64()
                .map(|id| id.to_string())
        );
        result["transaction_at"] = json!(
            transaction["date"]
                .as_str()
                .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
                .map(|t| t.with_timezone(&Utc))
        );
        match transaction["status"].as_str() {
            Some("cancelled") => result["cancelled"] = json!(true),
            Some("in process") => result["in_progress"] = json!(true),
            Some("ready") => {
                let ip = transaction["server_ip"]
                    .as_str()
                    .filter(|ip| self.credential.safe_text(ip))
                    .and_then(|ip| ip.parse::<Ipv4Addr>().ok());
                let Some(ip) = ip else {
                    result["in_progress"] = json!(true);
                    return Ok(result);
                };
                let id = transaction["server_number"]
                    .as_u64()
                    .filter(|id| *id > 0)
                    .ok_or_else(bad_reply)?;
                result["resources"] = json!([{"account":self.account,"channel":"server_market",
                    "correlator":correlator,"external_id":id.to_string(),
                    "server_ip":ip}]);
            }
            _ => return Err(bad_reply()),
        }
        Ok(result)
    }

    pub(super) async fn call(
        &self,
        settings: &Value,
        path: &str,
        body: &Value,
        authority: Option<&MutationAuthority>,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value> {
        let deadline = Instant::now()
            + if super::READS.contains(&path) {
                self.read_bound
            } else {
                self.call_bound
            };
        let mut state = tokio::time::timeout_at(deadline, self.state.lock())
            .await
            .map_err(|_| not_sent("rate_limited", "provider_busy"))?;
        let state = &mut *state;
        if self.refused() {
            return Err(super::credential_stopped());
        }
        if !state.proven || path == "/enumerate" {
            self.keys(state, deadline).await.map_err(|mut error| {
                error.0["details"]["never_sent"] = json!(true);
                error
            })?;
        }
        let text = |key: &str| body[key].as_str().ok_or_else(internal);
        let external = || decimal_id(text("external_id")?);
        match path {
            "/offers" => {
                self.currency(state, deadline).await?;
                let products = self.list(state, MARKET, Code::Missing, deadline).await?;
                let today = text("offer_day")?;
                if let Some(id) = body["offer_id"].as_str() {
                    let id = decimal_id(id)?;
                    let row = products.iter().find(|row| row["product"]["id"] == id);
                    let offer = row.and_then(|row| self.offer(&row["product"], settings, today));
                    return Ok(json!(offer.map(|o| o.view).into_iter().collect::<Vec<_>>()));
                }
                let mut offers: Vec<_> = products
                    .iter()
                    .filter_map(|row| self.offer(&row["product"], settings, today))
                    .collect();
                offers.sort_unstable_by_key(|o| (o.monthly, o.hourly, o.id));
                offers.truncate(settings["max_offers"].as_u64().expect("max offers") as usize);
                Ok(json!(
                    offers.into_iter().map(|o| o.view).collect::<Vec<_>>()
                ))
            }
            "/enumerate" => self.enumerate(state, deadline).await,
            "/keys/list" => {
                let keys = self.keys(state, deadline).await?;
                Ok(json!({"complete":true,"keys":keys.iter().filter_map(|row| {
                    let key = &row["key"];
                    let f = key["fingerprint"].as_str().filter(|s| fingerprint(s))?;
                    let name = key["name"].as_str()?;
                    let operation = self.credential.safe_text(name).then_some(name);
                    (name != self.marker && self.credential.safe_text(f))
                        .then(|| json!({"fingerprint":f,"operation":operation}))
                }).collect::<Vec<_>>()}))
            }
            "/keys" => {
                check_ready_by(body["ready_by"].as_str())?;
                let op = text("operation")?;
                uuid::Uuid::parse_str(op).map_err(|_| internal())?;
                let (public_key, expected) = ssh_key()?;
                let reply = self
                    .send(
                        state,
                        Request::Register(&[("name", op), ("data", &public_key)]),
                        deadline,
                        None,
                    )
                    .await
                    .map_err(|mut failure| {
                        failure.error.0["details"]["never_sent"] = json!(true);
                        failure.error
                    })?;
                if reply["key"]["fingerprint"] != expected || reply["key"]["name"] != op {
                    return Err(not_sent("provider", "invalid_key_registration"));
                }
                state.uploaded.retain(|_, (_, at)| at.elapsed() < WINDOW);
                state
                    .uploaded
                    .insert(op.to_owned(), (expected.clone(), Instant::now()));
                Ok(json!({"fingerprint":expected,"owned":true}))
            }
            "/keys/delete" => {
                let key = text("key_id")?;
                let op = text("operation")?;
                if !fingerprint(key)
                    || !state.uploaded.remove(op).is_some_and(|(fingerprint, at)| {
                        fingerprint == key && at.elapsed() < WINDOW
                    })
                {
                    return Err(internal());
                }
                match self
                    .send(state, Request::DropKey(key), deadline, None)
                    .await
                {
                    Ok(_)
                    | Err(Failure {
                        code: Code::Missing,
                        ..
                    }) => Ok(json!({"gone":true})),
                    Err(error) => Err(error.into()),
                }
            }
            "/order" => {
                self.order(state, settings, body, authority, deadline, on_accepted)
                    .await
            }
            "/install/last" | "/install/active" => {
                let id = external()?;
                let ip = text("delivery_ipv4")?.parse().map_err(|_| internal())?;
                self.rescue_read(state, deadline, id, ip, path == "/install/last")
                    .await
            }
            "/install/key" | "/install/activate" | "/install/clear" | "/install/reset"
            | "/install/end" | "/install/reboot" | "/install/cancel" => {
                let id = external()?;
                let step = match path {
                    "/install/end" | "/install/reboot" => "restarting",
                    "/install/cancel" => "cancelling",
                    _ => "installing",
                };
                let proof = authority
                    .and_then(|a| a.installation.as_ref())
                    .ok_or_else(internal)?;
                if !install_proof(authority, &self.account, id, step) || untouchable(settings, id) {
                    return Err(internal());
                }
                if path == "/install/cancel" {
                    let Some(current) = self.server_read(state, id, deadline).await? else {
                        return Ok(Value::Null);
                    };
                    if current["server_ip"].as_str().and_then(|ip| ip.parse().ok())
                        != Some(proof.ipv4)
                    {
                        return Err(not_sent("conflict", "delivery_identity"));
                    }
                    if current["cancelled"] == true {
                        return Ok(Value::Null);
                    }
                    let day = text("offer_day")?;
                    if day != "now" && date(&json!(day), false).is_none() {
                        return Err(internal());
                    }
                    let reply = self
                        .send(
                            state,
                            Request::Cancel {
                                server: id,
                                authority,
                                day,
                            },
                            deadline,
                            None,
                        )
                        .await?;
                    return Ok(self
                        .scheduled(id, &reply["cancellation"])
                        .unwrap_or(Value::Null));
                }
                if path == "/install/key" {
                    check_ready_by(body["ready_by"].as_str())?;
                    let name = text("key_name")?;
                    let public = text("public_key")?;
                    let key = text("key_fingerprint")?;
                    if !fingerprint(key) || !name.starts_with("rescue-") {
                        return Err(internal());
                    }
                    let reply = self
                        .send(
                            state,
                            Request::Register(&[("name", name), ("data", public)]),
                            deadline,
                            None,
                        )
                        .await?;
                    if reply["key"]["fingerprint"] != key || reply["key"]["name"] != name {
                        return Err(bad_reply());
                    }
                    return Ok(Value::Null);
                }
                let current = self
                    .rescue_read(state, deadline, id, proof.ipv4, false)
                    .await?;
                let action = match path {
                    "/install/clear" | "/install/end" if current["active"] == false => {
                        return Ok(Value::Null);
                    }
                    "/install/clear" => RescueWrite::Clear,
                    "/install/end" => RescueWrite::End,
                    "/install/activate" if current["active"] == false => {
                        let key = text("key_fingerprint")?;
                        if !fingerprint(key) {
                            return Err(internal());
                        }
                        RescueWrite::Activate(key)
                    }
                    "/install/reset"
                        if current["active"] == true
                            && current["keys"] == json!([body["key_fingerprint"]]) =>
                    {
                        RescueWrite::Enter
                    }
                    "/install/reboot" if current["active"] == false => RescueWrite::Restart,
                    _ => return Err(internal()),
                };
                check_ready_by(body["ready_by"].as_str())?;
                self.send(
                    state,
                    Request::Rescue {
                        server: id,
                        action,
                        authority,
                    },
                    deadline,
                    None,
                )
                .await?;
                Ok(Value::Null)
            }
            "/search" => self.search(state, text("correlator")?, deadline).await,
            "/get" => {
                let id = external()?;
                let delivery = body.get("delivery_ipv4");
                let expected = delivery
                    .and_then(Value::as_str)
                    .and_then(|ip| ip.parse::<Ipv4Addr>().ok());
                let mismatch = || not_sent("conflict", "delivery_identity");
                if delivery.is_some() && (expected.is_none() || untouchable(settings, id)) {
                    return Err(mismatch());
                }
                if body["resolution"] == true && !TEST {
                    let interval = Duration::from_secs(120);
                    state.direct_reads.retain(|_, at| at.elapsed() < interval);
                    if state.direct_reads.contains_key(&id) {
                        return Err(not_sent("rate_limited", "server_read_pacing"));
                    }
                    state.direct_reads.insert(id, Instant::now());
                }
                let Some(server) =
                    self.server_read(state, id, deadline)
                        .await
                        .map_err(|error| {
                            if delivery.is_some()
                                && error.0["details"]["reason"] == "server_number_mismatch"
                            {
                                mismatch()
                            } else {
                                error
                            }
                        })?
                else {
                    return Ok(Value::Null);
                };
                if let Some(expected) = expected
                    && server["server_ip"]
                        .as_str()
                        .and_then(|ip| ip.parse::<Ipv4Addr>().ok())
                        != Some(expected)
                {
                    return Err(mismatch());
                }
                let mut result = self.server(&server, &body["correlator"])?;
                if TEST
                    && expected.is_some_and(|ip| ip.is_loopback())
                    && let Some(port) = server["fixture_ssh_port"]
                        .as_u64()
                        .filter(|p| *p > 1024 && *p <= 65535)
                {
                    result["fixture_ssh_port"] = json!(port);
                }
                if body["delete_resolution"] == true && result["cancelled"] == true {
                    let row = self.constraints(state, id, deadline).await?;
                    if let Some(scheduled) = self.scheduled(id, &row) {
                        result["scheduled"] = scheduled;
                    }
                }
                Ok(result)
            }
            "/constraints" => {
                let row = self.constraints(state, external()?, deadline).await?;
                Ok(
                    json!({"earliest_cancellation_date":date(&row["earliest_cancellation_date"],false),
                        "earliest_cancellation_day": row["earliest_cancellation_date"].as_str()
                            .filter(|day| NaiveDate::parse_from_str(day,"%Y-%m-%d").is_ok())}),
                )
            }
            "/delete" => {
                let server = external()?;
                if untouchable(settings, server) {
                    return Err(not_sent("conflict", "state"));
                }
                self.delete(
                    state,
                    server,
                    authority,
                    text("offer_day")?,
                    deadline,
                    on_accepted,
                )
                .await
            }
            _ => Err(not_sent("unsupported", "capability")),
        }
    }

    /// PRV-15/19/20: boot records are scoped by both the purchased number and IP.
    async fn rescue_read(
        &self,
        state: &mut State,
        deadline: Instant,
        id: u64,
        ip: Ipv4Addr,
        last: bool,
    ) -> Result<Value> {
        let suffix = if last { "/last" } else { "" };
        let path = format!("/boot/{id}/rescue{suffix}");
        let reply = match self.get(state, &path, deadline).await {
            Ok(reply) => reply,
            Err(failure) if last && failure.error.0["details"]["status"] == 404 => {
                return Ok(Value::Null);
            }
            Err(failure) => return Err(failure.into()),
        };
        let record = &reply["rescue"];
        if number(record)? != id
            || record["server_ip"].as_str().and_then(|s| s.parse().ok()) != Some(ip)
        {
            return Err(not_sent("conflict", "delivery_identity"));
        }
        if !last {
            let keys: Vec<_> = record["authorized_key"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|item| {
                    item["key"]["fingerprint"]
                        .as_str()
                        .filter(|key| fingerprint(key) && self.credential.safe_text(key))
                })
                .collect();
            return Ok(
                json!({"active":record["active"].as_bool().ok_or_else(bad_reply)?,"keys":keys}),
            );
        }
        let time = record["boot_time"]
            .as_str()
            .filter(|s| !s.is_empty() && s.len() <= 64 && self.credential.safe_text(s));
        let pins: Vec<_> = record["host_key"]
            .as_array()
            .into_iter()
            .flatten()
            .take(32)
            .filter(|row| {
                row["key"]["fingerprint"]
                    .as_str()
                    .is_some_and(|pin| self.credential.safe_pin(pin))
            })
            .filter_map(|row| ssh::Pin::provider(&row["key"]))
            .collect();
        Ok(json!({"boot_time":time,"pins":pins}))
    }

    fn offer(&self, product: &Value, settings: &Value, today: &str) -> Option<offers::Offer> {
        let offer = offers::read(product, settings, today)?;
        self.credential
            .safe_text(offer.view["name"].as_str()?)
            .then_some(())?;
        self.credential
            .safe_text(offer.view["metadata"]["processor"].as_str()?)
            .then_some(offer)
    }

    async fn currency(&self, state: &mut State, deadline: Instant) -> Result<()> {
        if self.get(state, "/order/currency", deadline).await?["currency"] != "EUR" {
            return Err(not_sent("provider", "currency_mismatch"));
        }
        Ok(())
    }

    async fn order(
        &self,
        state: &mut State,
        settings: &Value,
        body: &Value,
        authority: Option<&MutationAuthority>,
        deadline: Instant,
        on_accepted: http::StatusObserver<'_>,
    ) -> Result<Value> {
        let authority = authority.ok_or_else(internal)?;
        let fingerprint = authority
            .fingerprint
            .as_deref()
            .filter(|s| fingerprint(s))
            .ok_or_else(internal)?;
        let remaining = self.order_closed_until() - Utc::now().timestamp_millis();
        if remaining > 0 {
            return Err(Error::new(
                "rate_limited",
                "ordering channel closed",
                true,
                json!({"accepted":false,"never_sent":true,"retry_after_ms":remaining}),
            ));
        }
        let request = &body["request"];
        let id = request["offer"].as_str().ok_or_else(internal)?;
        let number = decimal_id(id)?;
        let servers = self
            .servers(state, deadline)
            .await
            .map_err(before_mutation)?;
        for (id, server) in &servers {
            let address = server["server_ip"]
                .as_str()
                .and_then(|ip| ip.parse::<Ipv4Addr>().ok());
            let delivered = address.is_some_and(|ip| authority.deliveries.contains(&(*id, ip)));
            if !authority.servers.contains(id) && !delivered && !untouchable(settings, *id) {
                self.alarm(
                    "unrecorded_provider_resource",
                    "Robot account contains a server outside the store",
                    json!({"provider_account":self.account,"external_id":id.to_string()}),
                );
                return Err(sold(None));
            }
        }
        self.currency(state, deadline)
            .await
            .map_err(before_mutation)?;
        let day = body["offer_day"].as_str().ok_or_else(internal)?;
        let mut fresh = match self
            .get(state, &format!("{MARKET}/{number}"), deadline)
            .await
        {
            Ok(v) => v,
            Err(failure) if failure.code == Code::Missing => return Err(sold(Some(404))),
            Err(failure) => return Err(before_mutation(failure.into())),
        };
        let Some(offer) = self
            .offer(&fresh["product"].take(), settings, day)
            .filter(|o| o.id == number)
        else {
            return Err(sold(None));
        };
        let accepted = &authority.offer;
        if crate::pricing::dearer(&offer.view, accepted).map_err(|_| internal())? {
            return Err(Error::new(
                "conflict",
                "native price moved",
                true,
                json!({"reason":"price_moved","shortfall_native":0,"currency":"EUR","accepted":false}),
            ));
        }
        if [
            "architecture",
            "size",
            "regions",
            "image",
            "traffic_bound",
            "metadata",
        ]
        .into_iter()
        .any(|key| offer.view[key] != accepted[key])
        {
            return Err(sold(None));
        }
        self.validate(request, &offer.view)?;
        // PRV-30/32/34: the order carries only the provider's correlator key.
        let test = if TEST && settings["allow_orders"] == true {
            "false"
        } else {
            "true"
        };
        let fields = [
            ("product_id", id),
            ("authorized_key[]", fingerprint),
            ("addon[]", "primary_ipv4"),
            ("test", test),
        ];
        check_ready_by(authority.ready_by.as_deref())?;
        let reply = self
            .send(state, Request::Order(&fields), deadline, on_accepted)
            .await;
        if reply
            .as_ref()
            .err()
            .is_none_or(|err| !super::order_refused(&err.error.0))
            && let Some(op) = body["operation"].as_str()
        {
            state.uploaded.remove(op);
        }
        let reply = match reply {
            Ok(reply) => reply,
            Err(failure) if failure.code == Code::Missing => return Err(sold(Some(404))),
            Err(failure) if failure.code == Code::Precondition => {
                if self
                    .get(state, &format!("{MARKET}/{number}"), deadline)
                    .await
                    .is_err_and(|error| error.code == Code::Missing)
                {
                    return Err(sold(Some(412)));
                }
                return Err(failure.into());
            }
            Err(failure) => return Err(failure.into()),
        };
        state.transactions = None;
        let order = &reply["transaction"];
        let matched = order["authorized_key"].as_array().is_some_and(|keys| {
            keys.iter()
                .any(|row| row["key"]["fingerprint"] == fingerprint)
        });
        if matched && order["status"] == "cancelled" {
            return Ok(json!({"accepted":true,"cancelled":true}));
        }
        Ok(json!({"accepted":true,"delivery_pending":matched}))
    }

    pub(super) fn validate(&self, request: &Value, offer: &Value) -> Result<()> {
        let mut bad = Vec::new();
        if request["acknowledge_purchase"] != true {
            bad.push("/acknowledge_purchase".into());
        }
        if !request["image"].is_null() && request["image"] != offer["image"] {
            bad.push("/image".into());
        }
        if !request["region"].is_null()
            && !offer["regions"]
                .as_array()
                .is_some_and(|a| a.contains(&request["region"]))
        {
            bad.push("/region".into());
        }
        for option in request["provider_options"]
            .as_object()
            .into_iter()
            .flatten()
        {
            bad.push(format!(
                "/provider_options{}",
                crate::wire::pointer(option.0)
            ));
        }
        crate::wire::least(bad)
    }
}

fn check_ready_by(instant: Option<&str>) -> Result<()> {
    if instant.is_some_and(|instant| {
        DateTime::parse_from_rfc3339(instant).map_or(true, |deadline| Utc::now() >= deadline)
    }) {
        return Err(before_mutation(crate::wire::not_ready_in_time()));
    }
    Ok(())
}

fn install_proof(
    authority: Option<&MutationAuthority>,
    account: &str,
    server: u64,
    step: &str,
) -> bool {
    authority
        .and_then(|a| a.installation.as_ref())
        .is_some_and(|proof| {
            proof.account == account && proof.server == server && proof.step == step
        })
}

#[derive(Clone, Copy)]
enum RescueWrite<'a> {
    Activate(&'a str),
    Clear,
    Enter,
    End,
    Restart,
}

#[derive(Clone, Copy)]
enum Request<'a> {
    Get(&'a str),
    Register(&'a [(&'a str, &'a str)]),
    DropKey(&'a str),
    Order(&'a [(&'a str, &'a str)]),
    Rescue {
        server: u64,
        action: RescueWrite<'a>,
        authority: Option<&'a MutationAuthority>,
    },
    Cancel {
        server: u64,
        authority: Option<&'a MutationAuthority>,
        day: &'a str,
    },
}

fn number(server: &Value) -> Result<u64> {
    server["server_number"]
        .as_u64()
        .filter(|id| *id > 0)
        .ok_or_else(bad_reply)
}

pub(super) fn untouchable(settings: &Value, id: u64) -> bool {
    settings["untouchable"]
        .as_array()
        .is_some_and(|a| a.contains(&json!(id)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prv7_robot_rejects_bare_basic_payload_in_provider_text() {
        let payload = STANDARD.encode("fixture-user:fixture-password");
        let login = Login {
            authorization: Zeroizing::new(format!("Basic {payload}")),
            user: Zeroizing::new("fixture-user".into()),
            password: Zeroizing::new("fixture-password".into()),
        };
        assert!(!login.safe_text(&format!("provider echoed {payload}")));
        assert!(login.safe_text("ordinary provider text"));
    }
}
