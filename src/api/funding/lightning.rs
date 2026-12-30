//! SEC-48, LDG-46 to LDG-57 and STO-54. A shared LND exposes only four operational RPCs.
mod messages;

use self::messages::*;
use super::*;
use crate::{http::grpc, store::ExternalKind};
use bech32::{Bech32, Fe32, Fe32IterExt, primitives::decode::CheckedHrpstring};
use prost::Message;
use serde::Deserialize;
use std::sync::{
    Mutex,
    atomic::{AtomicU8, Ordering},
};

const ADD: &str = "/lnrpc.Lightning/AddInvoice";
const LOOKUP: &str = "/lnrpc.Lightning/LookupInvoice";
const INFO: &str = "/lnrpc.Lightning/GetInfo";
const BALANCE: &str = "/lnrpc.Lightning/ChannelBalance";
const OPEN: i32 = 0;
const SETTLED: i32 = 1;
const CANCELLED: i32 = 2;
const ACCEPTED: i32 = 3;
const UNKNOWN: u8 = 0;
const READY: u8 = 1;
const UNREACHABLE: u8 = 2;
const REFUSED: u8 = 3;
pub(in crate::api) const WATCH_LIMIT: i64 = 32;
const POLL: Duration = Duration::from_secs(3);
const HOLDINGS: Duration = Duration::from_secs(1);
const REFUSAL_RETRY: Duration = Duration::from_secs(60);
/// D-194: how long the node must say that it does not know an expired invoice before its slot is free.
const FORGOTTEN: Duration = Duration::from_secs(24 * 3600);
/// D-194: the longest time between two such answers that counts. A node that is away says nothing.
const FORGOTTEN_GAP: Duration = Duration::from_secs(60);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    network: String,
    address: String,
    tls_server_name: String,
    certificate_file: String,
    node_key: String,
    #[serde(default)]
    holdings_cap_sats: Option<i64>,
    #[serde(default = "default_expiry")]
    invoice_expiry_seconds: i64,
}

fn default_expiry() -> i64 {
    300
}

pub(in crate::api) struct Lightning {
    endpoint: grpc::Endpoint,
    network: String,
    key: String,
    macaroon: String,
    pub(in crate::api) expiry: i64,
    cap: i64,
    state: AtomicU8,
    next_refusal_retry: Mutex<Instant>,
}

impl Lightning {
    pub(super) fn load(path: &str) -> Result<Self> {
        let bytes = std::fs::read(path).context("PROVISIOND_RAIL_LIGHTNING cannot be read")?;
        let s: Settings = serde_json::from_slice(&bytes)
            .map_err(|_| anyhow::anyhow!("invalid PROVISIOND_RAIL_LIGHTNING settings"))?;
        ensure!(
            matches!(s.network.as_str(), "bitcoin" | "signet" | "regtest"),
            "invalid Lightning network"
        );
        ensure!(
            s.node_key.len() == 66
                && s.node_key.bytes().all(|c| c.is_ascii_hexdigit())
                && matches!(s.node_key.get(..2), Some("02" | "03")),
            "invalid Lightning node public key"
        );
        ensure!(
            (10..=3600).contains(&s.invoice_expiry_seconds),
            "invoice_expiry_seconds must be between 10 and 3600"
        );
        let cap = s.holdings_cap_sats.unwrap_or(crate::wire::SAFE_INTEGER);
        ensure!(
            s.network != "bitcoin" || s.holdings_cap_sats.is_some(),
            "bitcoin requires holdings_cap_sats"
        );
        ensure!(
            (0..=crate::wire::SAFE_INTEGER).contains(&cap),
            "invalid holdings_cap_sats"
        );
        let cert =
            std::fs::read(s.certificate_file).context("LND certificate_file cannot be read")?;
        let macaroon = crate::environment::secret("rail-lnd", "PROVISIOND_RAIL_LND")?;
        ensure!(
            !macaroon.is_empty()
                && macaroon.len() <= 8192
                && macaroon.len().is_multiple_of(2)
                && macaroon.bytes().all(|b| b.is_ascii_hexdigit()),
            "rail-lnd must be a hexadecimal macaroon"
        );
        Ok(Self {
            endpoint: grpc::Endpoint::pinned(&s.address, &s.tls_server_name, &cert)?,
            network: s.network,
            key: s.node_key.to_ascii_lowercase(),
            macaroon,
            expiry: s.invoice_expiry_seconds,
            cap,
            state: AtomicU8::new(UNKNOWN),
            next_refusal_retry: Mutex::new(Instant::now()),
        })
    }

    pub(in crate::api) fn real_money(&self) -> bool {
        self.network == "bitcoin"
    }

    async fn call<T: Message + Default>(
        &self,
        session: &grpc::Session,
        method: &str,
        request: impl Message,
    ) -> Result<T> {
        let bytes = session
            .unary(method, &self.macaroon, &request.encode_to_vec())
            .await
            .with_context(|| format!("LND {method}"))?;
        T::decode(bytes).map_err(|_| anyhow::anyhow!("LND {method} sent invalid protobuf"))
    }

    async fn identity(&self) -> Result<grpc::Session> {
        let session = self.endpoint.connect().await?;
        let info: Info = self.call(&session, INFO, Empty {}).await?;
        ensure!(
            info.key.eq_ignore_ascii_case(&self.key),
            "LND node public key differs from node_key"
        );
        let wanted = if self.real_money() {
            "mainnet"
        } else {
            &self.network
        };
        ensure!(
            matches!(info.chains.as_slice(), [chain] if chain.network == wanted),
            "LND network differs from configured {}",
            self.network
        );
        Ok(session)
    }

    // SEC-48: probe authorization without providing a request that can spend or list more
    // than one row. The operator bakes method URIs, and these probes catch broad credentials.
    async fn check(&self) -> Result<()> {
        let session = self.identity().await?;
        let random = auth::secret("")?;
        let probes = [
            (
                "/lnrpc.Lightning/SendCoins",
                CoinsProbe {
                    address: "invalid".into(),
                }
                .encode_to_vec(),
            ),
            (
                "/routerrpc.Router/SendPaymentV2",
                PaymentProbe {
                    invoice: "invalid".into(),
                }
                .encode_to_vec(),
            ),
            (
                "/lnrpc.Lightning/ListInvoices",
                ListProbe {
                    after: (i64::MAX - 1) as u64,
                    maximum: 1,
                }
                .encode_to_vec(),
            ),
            (
                "/invoicesrpc.Invoices/CancelInvoice",
                CancelProbe {
                    hash: decode_hash(&random)?,
                }
                .encode_to_vec(),
            ),
            (
                "/lnrpc.Lightning/NewAddress",
                AddressProbe {
                    address_type: i32::MAX,
                }
                .encode_to_vec(),
            ),
        ];
        for (method, message) in probes {
            let reply = session.unary(method, &self.macaroon, &message).await;
            if reply.as_ref().is_err_and(unavailable) {
                return reply.context("LND credential probe").map(|_| ());
            }
            ensure!(
                reply
                    .err()
                    .and_then(|error| error.downcast::<grpc::Status>().ok())
                    .is_some_and(|status| status.permission_denied()),
                "LND credential probe {method} must return permission denied"
            );
        }
        self.channel_sats(&session).await?;
        let (made, _) = self.add(&session, 1, 10).await?;
        let invoice: Invoice = self
            .call(
                &session,
                LOOKUP,
                Lookup {
                    hash: made.hash.clone(),
                },
            )
            .await?;
        ensure!(
            invoice.hash == made.hash && invoice.invoice == made.invoice,
            "LND LookupInvoice probe did not return its invoice"
        );
        Ok(())
    }

    pub(super) async fn verify(&self) -> Result<()> {
        match self.check().await {
            Ok(()) => {
                // `failed` changes the state and its alarm under the same lock.
                let _order = self.next_refusal_retry.lock().expect("LND refusal retry");
                if matches!(
                    self.state.swap(READY, Ordering::AcqRel),
                    UNREACHABLE | REFUSED
                ) {
                    eprintln!(
                        "{}",
                        json!({"event":"lightning_rail_restored","component":"api"})
                    );
                    provisiond::alarm::over("lightning_rail_unreachable", "");
                    provisiond::alarm::over("lightning_rail_refused", "");
                }
                Ok(())
            }
            Err(error) if unavailable(&error) => {
                self.failed(&error);
                Ok(())
            }
            Err(error) => Err(error),
        }
    }

    fn failed(&self, error: &anyhow::Error) {
        let state = if unavailable(error) {
            UNREACHABLE
        } else {
            REFUSED
        };
        // Only a complete successful recheck can lift an identity or authorization refusal.
        let mut next = self.next_refusal_retry.lock().expect("LND refusal retry");
        let previous = self
            .state
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |previous| {
                (previous != REFUSED).then_some(state)
            })
            .unwrap_or(REFUSED);
        if previous != state && previous != REFUSED {
            if state == REFUSED {
                *next = Instant::now() + REFUSAL_RETRY;
            }
            let name = if state == UNREACHABLE {
                "lightning_rail_unreachable"
            } else {
                "lightning_rail_refused"
            };
            provisiond::alarm::over("lightning_rail_unreachable", "");
            provisiond::alarm::open(name, "");
            provisiond::alarm::named_alarm("api", name, name, &format!("{error:#}"), &json!({}));
        }
    }

    pub(in crate::api) fn deposit_gate(&self) -> Result<()> {
        if self.state.load(Ordering::Acquire) != READY {
            return Err(Error::new(
                "network",
                "Lightning deposits are temporarily unavailable",
                true,
                json!({}),
            )
            .into());
        }
        Ok(())
    }

    async fn add(&self, session: &grpc::Session, value: i64, expiry: i64) -> Result<(Added, i64)> {
        let made: Added = self
            .call(
                session,
                ADD,
                Add {
                    memo: "provisiond deposit".into(),
                    value,
                    expiry,
                },
            )
            .await?;
        let prefix = match self.network.as_str() {
            "bitcoin" => "lnbc",
            "signet" => "lntbs",
            _ => "lnbcrt",
        };
        let expires = invoice_expiry(&made.invoice, prefix, value, &made.hash)
            .context("LND AddInvoice returned a mismatched network, hash, amount or expiry")?;
        Ok((made, expires))
    }

    pub(in crate::api) async fn mint(
        &self,
        amount: i64,
        latest: i64,
        index: i64,
    ) -> Result<nodes::Minted> {
        self.deposit_gate()?;
        let result = async {
            let session = self.identity().await.inspect_err(|e| self.failed(e))?;
            let seconds = latest - auth::now() - 2;
            ensure!(seconds > 0, "no time remains for a Lightning deposit");
            let (made, expires) = self.add(&session, amount, seconds).await?;
            ensure!(
                (latest - 4..=latest).contains(&expires) && expires > auth::now(),
                "LND invoice expiry outside the configured clock tolerance"
            );
            Ok(nodes::Minted {
                invoice: made.invoice,
                payment_hash: hex(&made.hash),
                address: None,
                expires,
                index,
            })
        }
        .await;
        if let Err(error) = &result {
            // Failure to mint an amount (or a signup with very little time left) is
            // local to this request. Verification and holdings calls own rail health.
            if unavailable(error)
                || error
                    .downcast_ref::<grpc::Status>()
                    .is_some_and(grpc::Status::permission_denied)
            {
                self.failed(error);
            }
        }
        result
    }

    async fn channel_sats(&self, session: &grpc::Session) -> Result<i64> {
        let balance: Balance = self.call(session, BALANCE, Empty {}).await?;
        let local = balance
            .local
            .context("LND ChannelBalance missing local balance")?
            .sat;
        Ok(local.min(self.cap as u64) as i64)
    }

    fn should_recheck(&self) -> bool {
        match self.state.load(Ordering::Acquire) {
            UNKNOWN | UNREACHABLE => true,
            REFUSED => {
                let mut next = self.next_refusal_retry.lock().expect("LND refusal retry");
                let now = Instant::now();
                if now < *next {
                    return false;
                }
                *next = now + REFUSAL_RETRY;
                true
            }
            _ => false,
        }
    }

    pub(super) async fn holdings(&self) -> Result<i64> {
        if self.should_recheck()
            && let Err(error) = self.verify().await
        {
            self.failed(&error);
        }
        self.deposit_gate()?;
        let result = async {
            let session = self.identity().await?;
            self.channel_sats(&session).await
        }
        .await;
        if let Err(error) = &result {
            self.failed(error);
        }
        result
    }
}

fn unavailable(error: &anyhow::Error) -> bool {
    error.is::<grpc::Unreachable>()
        || error
            .downcast_ref::<grpc::Status>()
            .is_some_and(grpc::Status::unavailable)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn decode_hash(text: &str) -> Result<Vec<u8>> {
    ensure!(
        text.len() == 64 && text.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid stored LND payment hash"
    );
    (0..64)
        .step_by(2)
        .map(|i| Ok(u8::from_str_radix(&text[i..i + 2], 16)?))
        .collect()
}

/// WIR-14: the BOLT11 amount and payment hash must match the minted deposit.
fn invoice_expiry(invoice: &str, prefix: &str, sats: i64, hash: &[u8]) -> Option<i64> {
    let checked = CheckedHrpstring::new::<Bech32>(invoice).ok()?;
    let hrp = checked.hrp();
    let suffix = hrp.as_str().strip_prefix(prefix)?;
    let (digits, pico_btc) = match suffix.as_bytes().last()? {
        b'0'..=b'9' => (suffix, 1_000_000_000_000),
        b'm' => (suffix.strip_suffix('m')?, 1_000_000_000),
        b'u' => (suffix.strip_suffix('u')?, 1_000_000),
        b'n' => (suffix.strip_suffix('n')?, 1_000),
        b'p' => (suffix.strip_suffix('p')?, 1),
        _ => return None,
    };
    if !digits.bytes().all(|b| b.is_ascii_digit())
        || digits.parse::<u128>().ok()?.checked_mul(pico_btc)?
            != u128::try_from(sats).ok()? * 10_000
        || hash.len() != 32
    {
        return None;
    }
    let mut data = checked.data_part_ascii_no_checksum();
    let number = |digits: &[u8]| -> Option<i64> {
        digits.iter().try_fold(0i64, |n, d| {
            n.checked_mul(32)?
                .checked_add(i64::from(Fe32::from_char((*d).into()).ok()?.to_u8()))
        })
    };
    let created = number(data.get(..7)?)?;
    data = data.get(7..data.len().checked_sub(104)?)?;
    let mut matched = false;
    let mut expiry = None;
    while let [tag, high, low, rest @ ..] = data {
        let (value, next) = rest.split_at_checked(number(&[*high, *low])? as usize)?;
        match tag {
            b'p' => {
                let words: Vec<_> = value
                    .iter()
                    .filter_map(|d| Fe32::from_char((*d).into()).ok())
                    .collect();
                if matched
                    || words.len() != 52
                    || words.last()?.to_u8() & 15 != 0
                    || !words.into_iter().fes_to_bytes().eq(hash.iter().copied())
                {
                    return None;
                }
                matched = true;
            }
            b'x' if expiry.is_none() => expiry = Some(number(value)?),
            b'x' => return None,
            _ => {}
        }
        data = next;
    }
    if !data.is_empty() || !matched {
        return None;
    }
    created.checked_add(expiry.unwrap_or(3600))
}

#[derive(Deserialize)]
struct Target {
    id: String,
    hash: String,
    invoice: String,
    expires: i64,
}

async fn targets(store: &Store, after: &str, replay: bool) -> Result<Vec<Target>> {
    let value = store.value(
        "SELECT COALESCE(jsonb_agg(jsonb_build_object('id',id,'hash',payment_hash,'invoice',invoice,
            'expires',extract(epoch FROM expires_at)::bigint) ORDER BY id),'[]')::text
         FROM (SELECT id,payment_hash,invoice,expires_at FROM provisiond.deposits
            WHERE lightning_only AND ($1 OR NOT lightning_final)
              AND id>COALESCE(NULLIF($2,'')::uuid,'00000000-0000-0000-0000-000000000000'::uuid)
            ORDER BY id LIMIT $3) batch",
        &[&replay, &after, &WATCH_LIMIT],
    ).await?;
    Ok(serde_json::from_value(value)?)
}

async fn ask(
    component: &Component,
    lnd: &Lightning,
    batch: &[Target],
) -> Result<Vec<Result<(Invoice, i64)>>> {
    let _call = component.external(ExternalKind::Rail)?;
    let session = lnd.identity().await?;
    Ok(futures_util::future::join_all(batch.iter().map(|target| {
        let session = &session;
        async move {
            let asked = auth::now();
            let hash = decode_hash(&target.hash)?;
            let invoice: Invoice = lnd
                .call(session, LOOKUP, Lookup { hash: hash.clone() })
                .await?;
            ensure!(
                invoice.hash == hash && invoice.invoice == target.invoice,
                "LND LookupInvoice returned another invoice"
            );
            Ok((invoice, asked))
        }
    }))
    .await)
}

async fn settle(
    component: &Component,
    store: &Arc<Store>,
    p: &Parameters,
    target: &Target,
    invoice: Invoice,
    asked: i64,
) -> Result<()> {
    match invoice.state {
        SETTLED => {
            ensure!(
                invoice.paid_msat > 0
                    && invoice.settled_at > 0
                    && chrono::DateTime::from_timestamp(invoice.settled_at, 0).is_some(),
                "LND returned an invalid settlement"
            );
            let sats = invoice.paid_msat / 1000;
            if sats > 0 {
                credit(
                    component,
                    store,
                    p,
                    &json!({"rail":"lightning","destination":target.invoice,
                    "payment_hash":target.hash,"amount_sats":sats,"settled":true,
                    "preimage_known":true,"settled_at":auth::time(invoice.settled_at)}),
                )
                .await?;
                return Ok(());
            }
        }
        CANCELLED => {}
        OPEN | ACCEPTED => return Ok(()),
        _ => anyhow::bail!("LND returned an unknown invoice state"),
    }
    let final_word = invoice.state == SETTLED || asked >= target.expires;
    ended(component, target, final_word, false).await
}

/// The rail's word on one invoice. `forgotten`: the node has none, so a person has to look (D-194).
async fn ended(
    component: &Component,
    target: &Target,
    final_word: bool,
    forgotten: bool,
) -> Result<()> {
    let mut tx = component.begin().await?;
    tx.rows(
        "UPDATE provisiond.deposits SET lightning_final=$2,
         lightning_cancelled=(lightning_cancelled OR NOT $2)
         WHERE id=$1::text::uuid AND lightning_only AND NOT lightning_final
           AND ($2 OR NOT lightning_cancelled) RETURNING id",
        &[&target.id, &final_word],
    )
    .await?;
    if forgotten {
        tx.rows(
            "INSERT INTO provisiond.alarm_episodes(name,subject,details,alerted_at)
             VALUES('lightning_invoice_released',$1,jsonb_build_object('deposit',$1::text),
                transaction_timestamp()) ON CONFLICT (name,subject) DO NOTHING",
            &[&target.id],
        )
        .await?;
    }
    ensure!(
        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "LND final state unacknowledged"
    );
    Ok(())
}

/// D-194: for how long the node has said of each expired invoice that it does not know it.
#[derive(Default)]
struct Forgotten(BTreeMap<String, (Option<Instant>, Duration)>);

impl Forgotten {
    /// One more such answer. Only the time between two of them after the expiry counts, if they are close together.
    fn unknown(&mut self, deposit: &str, expired: bool, now: Instant) -> Duration {
        let (last, held) = self.0.entry(deposit.to_owned()).or_default();
        let gap = last.map_or(Duration::ZERO, |last| now.saturating_duration_since(last));
        if gap <= FORGOTTEN_GAP {
            *held += gap;
        }
        *last = expired.then_some(now);
        *held
    }
    /// The node did not answer: the time around it does not count.
    fn silent(&mut self) {
        self.0.values_mut().for_each(|(last, _)| *last = None);
    }
}

fn forgotten_after() -> Duration {
    #[cfg(feature = "store-test-hooks")]
    if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL")
        && let Ok(text) =
            std::fs::read_to_string(std::path::Path::new(&root).join("forgotten-seconds"))
    {
        return Duration::from_secs(text.trim().parse().expect("fixture seconds"));
    }
    FORGOTTEN
}

fn not_found(error: &anyhow::Error) -> bool {
    error
        .downcast_ref::<grpc::Status>()
        .is_some_and(grpc::Status::not_found)
}

fn not_found_alarm(target: &Target) {
    provisiond::alarm::named_alarm(
        "api",
        "lightning_invoice_not_found",
        &target.id,
        "LND does not know the invoice of this deposit: check that the node runs with its own, current data",
        &json!({"deposit":target.id}),
    );
}

/// LDG-51, D-194: the slot of an invoice that the node does not know is freed in the end, and never
/// because the node was away, or had the wrong data for a while.
async fn unknown(component: &Component, target: &Target, forgotten: &mut Forgotten) -> Result<()> {
    if !forgotten.0.contains_key(&target.id) {
        not_found_alarm(target);
        provisiond::alarm::open("lightning_invoice_not_found", &target.id);
    }
    let expired = auth::now() >= target.expires;
    if forgotten.unknown(&target.id, expired, Instant::now()) < forgotten_after() {
        return Ok(());
    }
    ended(component, target, true, true).await?;
    forgotten.0.remove(&target.id);
    provisiond::alarm::over("lightning_invoice_not_found", &target.id);
    provisiond::alarm::named_alarm(
        "api",
        "lightning_invoice_released",
        &target.id,
        "the deposit's invoice is no longer watched, because LND has not known it for 24 hours after its \
         expiry: look for a payment in the node's own history",
        &json!({"deposit":target.id}),
    );
    Ok(())
}

pub(super) async fn watch(
    store: Arc<Store>,
    p: Parameters,
    rail: Arc<Rail>,
    lnd: &Lightning,
) -> Result<()> {
    let component = store.component();
    let mut tick = tokio::time::interval(HOLDINGS);
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut next = tokio::time::Instant::now();
    let mut watch_failed = false;
    let mut oversized = BTreeSet::<String>::new();
    let mut forgotten = Forgotten::default();
    loop {
        tick.tick().await;
        hold(&component).await;
        if refresh_holdings(&component, &rail, &p).await.is_err() {
            component.trace(json!({"event":"holdings_publication_pending"}));
        }
        if tokio::time::Instant::now() < next {
            continue;
        }
        next = tokio::time::Instant::now() + POLL;
        let result = async {
            let batch = targets(&store, "", false).await?;
            // A deposit that is over in another way has no condition left.
            let watched = |kind, deposit: &String| {
                let still = batch.iter().any(|target| target.id == *deposit);
                if !still {
                    provisiond::alarm::over(kind, deposit);
                }
                still
            };
            forgotten
                .0
                .retain(|id, _| watched("lightning_invoice_not_found", id));
            oversized.retain(|id| watched(OVERSIZED, id));
            if batch.is_empty() {
                return Ok(false);
            }
            let replies = ask(&component, lnd, &batch).await.inspect_err(|e| {
                forgotten.silent();
                lnd.failed(e);
            })?;
            let mut failed = false;
            for (target, reply) in batch.iter().zip(replies) {
                let silent = reply.as_ref().is_err_and(unavailable);
                if silent {
                    forgotten.silent();
                }
                let unknown_here = reply.as_ref().is_err_and(not_found);
                if !silent && !unknown_here && forgotten.0.remove(&target.id).is_some() {
                    provisiond::alarm::over("lightning_invoice_not_found", &target.id);
                }
                let too_large = reply.as_ref().is_err_and(|e| e.is::<grpc::ReplyTooLarge>());
                if !silent && !too_large && oversized.remove(&target.id) {
                    provisiond::alarm::over(OVERSIZED, &target.id);
                }
                let result = match reply {
                    Err(_) if unknown_here => unknown(&component, target, &mut forgotten).await,
                    Ok((invoice, asked)) => {
                        settle(&component, &store, &p, target, invoice, asked).await
                    }
                    Err(error) => {
                        if too_large && oversized.insert(target.id.clone()) {
                            oversized_alarm(target);
                            provisiond::alarm::open(OVERSIZED, &target.id);
                        }
                        if unavailable(&error)
                            || error
                                .downcast_ref::<grpc::Status>()
                                .is_some_and(grpc::Status::permission_denied)
                        {
                            lnd.failed(&error);
                        }
                        Err(error)
                    }
                };
                if result.is_err() {
                    failed = true;
                }
            }
            Ok::<_, anyhow::Error>(failed)
        }
        .await;
        let failed = result.unwrap_or(true);
        if failed && !watch_failed {
            provisiond::alarm::named_alarm(
                "api",
                "lightning_watch_pending",
                "lightning_watch_pending",
                "An LND invoice lookup or credit is unresolved and will be repeated",
                &json!({}),
            );
            provisiond::alarm::open("lightning_watch_pending", "");
        } else if !failed {
            provisiond::alarm::over("lightning_watch_pending", "");
        }
        watch_failed = failed;
    }
}

pub(super) async fn replay(
    component: &Component,
    store: &Arc<Store>,
    p: &Parameters,
    lnd: &Lightning,
) -> Result<()> {
    let mut after = String::new();
    loop {
        let batch = targets(store, &after, true).await?;
        let Some(last) = batch.last() else {
            return Ok(());
        };
        for (target, result) in batch.iter().zip(ask(component, lnd, &batch).await?) {
            let (invoice, asked) = match result {
                Err(error) if error.is::<grpc::ReplyTooLarge>() => {
                    oversized_alarm(target);
                    continue;
                }
                // D-194: nothing is inferred from it. An open deposit stays open, and its watcher goes on.
                Err(error) if not_found(&error) => {
                    not_found_alarm(target);
                    continue;
                }
                result => result?,
            };
            settle(component, store, p, target, invoice, asked).await?;
        }
        after.clone_from(&last.id);
        if batch.len() < WATCH_LIMIT as usize {
            return Ok(());
        }
        tokio::time::sleep(POLL).await;
    }
}

const OVERSIZED: &str = "lightning_invoice_reply_too_large";

fn oversized_alarm(target: &Target) {
    provisiond::alarm::named_alarm(
        "api",
        OVERSIZED,
        &target.id,
        "LND invoice reply exceeded the size limit. The invoice needs operator reconciliation",
        &json!({"deposit":target.id}),
    );
}

#[test]
fn only_uninterrupted_answers_after_the_expiry_count_as_forgotten() {
    let (mut forgotten, start) = (Forgotten::default(), Instant::now());
    let mut ask = |expired, seconds| {
        let held = forgotten.unknown("d", expired, start + Duration::from_secs(seconds));
        held.as_secs()
    };
    assert_eq!((ask(false, 0), ask(false, 30)), (0, 0));
    // The expiry is somewhere between these two answers, so the time between them does not count.
    assert_eq!((ask(true, 60), ask(true, 90)), (0, 30));
    // No question was asked for a day: the day does not count.
    assert_eq!((ask(true, 90 + 86_400), ask(true, 93 + 86_400)), (30, 33));
    // Nor does a moment in which the node was away.
    forgotten.silent();
    let mut ask = |seconds| forgotten.unknown("d", true, start + Duration::from_secs(seconds));
    assert_eq!(ask(103 + 86_400).as_secs(), 33);
    assert_eq!(ask(105 + 86_400).as_secs(), 35);
    // Any other answer removes the entry, and the time starts again.
    forgotten.0.remove("d");
    let later = start + Duration::from_secs(200_000);
    assert_eq!(forgotten.unknown("d", true, later), Duration::ZERO);
}

#[test]
fn wir14_regtest_invoice_binds_its_amount_and_payment_hash() {
    let invoice = "lnbcrt100u1p43a5qupp5kmyryry7auq72sns77gmpmnx34yv5tyzajqcndrelwk69493ckqqdpl2d6kyumrwf5hqarfdahzqur4wf3ksctnv5azq4jdxys8xatzwd3hy6tsw35k7mscqzzsxqzjcsp5e5qm6zkyekw05qn8a42dswzd4nta6c497m0jhmn5f5zh996qlyfs9qxpqysgqcdvykfhn42h0d7f7a5kp3xxqrm0pkz9stm9ucas7ehqxyvzxx388xw8s3a6wg9w0r0ehevv225sj43g3jw9eep3f47x07mqec5k9wyspjnufyp";
    let hash =
        decode_hash("b6c8320c9eef01e54270f791b0ee668d48ca2c82ec8189b479fbada2d4b1c580").unwrap();
    assert_eq!(
        invoice_expiry(invoice, "lnbcrt", 10_000, &hash),
        Some(1_797_182_068)
    );
    assert_eq!(invoice_expiry(invoice, "lnbcrt", 9_999, &hash), None);
    assert_eq!(invoice_expiry(invoice, "lnbcrt", 10_000, &[0; 32]), None);
}
