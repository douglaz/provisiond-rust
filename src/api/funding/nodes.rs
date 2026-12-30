//! SEC-48, LDG-46 to LDG-57: deposits at the operator's LND and at a bitcoind wallet that only
//! watches. It speaks to regtest nodes and to no others; there is no setting for another network.
use super::{super::auth, Component, Parameters, Rail, Store, descriptor::Descriptor, observe};
use crate::{
    http::{Endpoint, Lines, call_node},
    store::{CommitOutcome, ExternalKind, Param},
};
use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD as BASE64};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};
use tokio::time::{Instant, MissedTickBehavior};

const NETWORK: &str = "regtest";
/// BOLT11's prefix for regtest. No other network's prefix starts with it.
const INVOICE_PREFIX: &str = "lnbcrt";
/// The payer and the node read this text. It says nothing about the customer.
const MEMO: &str = "provisiond deposit";
/// LND's largest invoice, 100,000 BTC.
pub(in crate::api) const LARGEST_SATS: i64 = 10_000_000_000_000;
const CALL: Duration = Duration::from_secs(2);
const TICK: Duration = Duration::from_secs(1);
/// A stream that says nothing for this long is opened again: a dead one looks the same.
const QUIET: Duration = Duration::from_secs(30);
/// An invoice is asked for with this much less time than the deposit may have, for the call itself.
const SLACK_SECONDS: i64 = 2;
const PAGE: usize = 100;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    network: String,
    lnd_url: String,
    lnd_certificate: String,
    bitcoind_url: String,
    wallet: String,
    descriptor: String,
    #[serde(default = "default_watch_range")]
    watch_range_end: i64,
}

fn default_watch_range() -> i64 {
    9999
}

pub(in crate::api) struct Nodes {
    lnd: Endpoint,
    macaroon: [(String, String); 1],
    bitcoind: Endpoint,
    login: [(String, String); 1],
    wallet: String,
    descriptor: Descriptor,
    watch_range_end: i64,
    range_alarm: AtomicBool,
}

/// The two destinations of one deposit, before the store or the customer knows them.
pub(in crate::api) struct Minted {
    pub invoice: String,
    pub payment_hash: String,
    pub address: Option<String>,
    pub index: i64,
    pub expires: i64,
}

fn whole(value: &Value) -> Result<i64> {
    let text = value.as_str().context("a number of the Lightning node")?;
    Ok(text.parse()?)
}

/// LDG-1: Bitcoin Core writes an amount as a decimal with eight places. Its digits are the satoshis.
fn satoshis(value: &Value) -> Result<i64> {
    let text = value.as_str().context("an amount of bitcoind")?;
    let (whole, places) = text.split_once('.').context("an amount of bitcoind")?;
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    ensure!(
        digits(whole) && digits(places) && places.len() == 8,
        "an amount of bitcoind"
    );
    let sats = format!("{whole}{places}").parse()?;
    ensure!(sats <= 2_100_000_000_000_000, "an amount out of range");
    Ok(sats)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn payment_hash(invoice: &Value) -> Result<String> {
    let bytes = BASE64.decode(invoice["r_hash"].as_str().context("payment hash")?)?;
    ensure!(bytes.len() == 32, "payment hash length");
    Ok(hex(&bytes))
}

/// The instant inside a regtest invoice, from which its expiry counts.
fn invoice_time(invoice: &str) -> Option<i64> {
    let (_, data) = invoice.strip_prefix(INVOICE_PREFIX)?.rsplit_once('1')?;
    data.get(..7)?.chars().try_fold(0, |time, c| {
        Some(time * 32 + i64::from(bech32::Fe32::from_char(c).ok()?.to_u8()))
    })
}

/// LDG-47/48: a settled invoice as the credit path reads it, with its place in the node's order of
/// settlements. LND calls an invoice settled only once it has the preimage and the money. A part
/// of a satoshi is not credited. The preimage stays here (LDG-21). An AMP invoice has no such
/// place, and no deposit has one.
fn settlement(invoice: &Value) -> Result<Option<(i64, Value)>> {
    if invoice["state"] != "SETTLED" || invoice["is_amp"] == true {
        return Ok(None);
    }
    let observation = json!({"rail":"lightning", "destination":invoice["payment_request"],
        "payment_hash":payment_hash(invoice)?, "amount_sats":whole(&invoice["amt_paid_sat"])?,
        "settled":true, "preimage_known":true, "settled_at":auth::time(whole(&invoice["settle_date"])?)});
    Ok(Some((whole(&invoice["settle_index"])?, observation)))
}

impl Nodes {
    pub(super) fn load(path: &str) -> Result<Self> {
        let bytes = std::fs::read(path).context("PROVISIOND_RAIL_NODES cannot be read")?;
        // SEC-52: a parser's own error can repeat a value.
        let s: Settings = serde_json::from_slice(&bytes).map_err(|_| {
            anyhow::anyhow!("PROVISIOND_RAIL_NODES does not hold exactly the settings of the nodes")
        })?;
        ensure!(
            s.network == NETWORK,
            "payment nodes of another network than regtest are not supported"
        );
        ensure!(
            (1..=i64::from(i32::MAX)).contains(&s.watch_range_end),
            "invalid watch_range_end"
        );
        let bitcoind = Endpoint::parse(&s.bitcoind_url).context("bitcoind_url")?;
        ensure!(
            matches!(bitcoind, Endpoint::Loopback(_)),
            "bitcoind_url must be a loopback address: its login has no encryption"
        );
        let plain = |s: &str| {
            !s.is_empty()
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b))
        };
        ensure!(plain(&s.wallet), "the wallet's name");
        let macaroon = crate::environment::secret("rail-lnd", "PROVISIOND_RAIL_LND")?;
        ensure!(
            plain(&macaroon),
            "credential rail-lnd is not a macaroon in hexadecimal"
        );
        let login = crate::environment::secret("rail-bitcoind", "PROVISIOND_RAIL_BITCOIND")?;
        Ok(Self {
            lnd: Endpoint::pinned(&s.lnd_url, &s.lnd_certificate).context("lnd_url")?,
            macaroon: [("Grpc-Metadata-macaroon".into(), macaroon)],
            bitcoind,
            login: [(
                "Authorization".into(),
                format!("Basic {}", BASE64.encode(login)),
            )],
            wallet: s.wallet,
            descriptor: Descriptor::parse(&s.descriptor)?,
            watch_range_end: s.watch_range_end,
            range_alarm: AtomicBool::new(false),
        })
    }

    /// The answer, or `None` when the node refused. LND answers almost every refusal alike.
    async fn lnd(&self, method: &str, target: &str, body: Option<Value>) -> Result<Option<Value>> {
        let reply = call_node(
            &self.lnd,
            method,
            target,
            &self.macaroon,
            body.as_ref(),
            CALL,
        );
        let (status, value) = reply.await.context("the Lightning node")?;
        Ok((status == Some(200)).then_some(value))
    }

    /// The answer, or bitcoind's error code.
    async fn bitcoind(
        &self,
        method: &str,
        params: Value,
    ) -> Result<std::result::Result<Value, i64>> {
        let body = json!({"jsonrpc":"2.0", "id":1, "method":method, "params":params});
        let target = format!("/wallet/{}", self.wallet);
        let reply = call_node(
            &self.bitcoind,
            "POST",
            &target,
            &self.login,
            Some(&body),
            CALL,
        );
        let (status, mut value) = reply.await.context("bitcoind")?;
        ensure!(status == Some(200), "bitcoind refused {method}");
        Ok(match value["error"]["code"].as_i64() {
            Some(code) => Err(code),
            None => Ok(value["result"].take()),
        })
    }

    async fn read(&self, method: &str, params: Value) -> Result<Value> {
        let answer = self.bitcoind(method, params).await?;
        answer.map_err(|code| anyhow::anyhow!("bitcoind answered {method} with error {code}"))
    }

    /// The invoice with this hash, or `None` when the node has none. Any other refusal, as from a
    /// node that is still starting, is an error and says nothing about the invoice.
    async fn lookup(&self, hash: &str) -> Result<Option<Value>> {
        let target = format!("/v1/invoice/{hash}");
        let reply = call_node(&self.lnd, "GET", &target, &self.macaroon, None, CALL);
        match reply.await.context("the Lightning node")? {
            (Some(200), invoice) => Ok(Some(invoice)),
            (None | Some(404), _) => Ok(None),
            _ => anyhow::bail!("the Lightning node refused a lookup"),
        }
    }

    /// Before the first request: both nodes are regtest nodes, each permitted call works, and the
    /// wallet watches the configured descriptor without a private key.
    pub(super) async fn verify(&self, depth: i64) -> Result<()> {
        let chain = self.read("getblockchaininfo", json!([])).await?;
        ensure!(chain["chain"] == NETWORK, "bitcoind is not a regtest node");
        let wallet = self.read("getwalletinfo", json!([])).await?;
        ensure!(
            wallet["private_keys_enabled"] == false,
            "the wallet of the deposits can hold private keys"
        );
        self.address(0).await?;
        let listed = self.lnd("GET", "/v1/invoices?num_max_invoices=1", None);
        ensure!(
            listed.await?.is_some(),
            "the Lightning node refused its invoices"
        );
        // SEC-48: whoever can read the node's identity holds more than this service may have.
        ensure!(
            self.lnd("GET", "/v1/getinfo", None).await?.is_none(),
            "the Lightning credential permits more than SEC-48 does"
        );
        // The first write to LND, after everything that a read can show.
        let invoice = self.invoice(1, 60).await?;
        ensure!(
            self.cancel(&invoice.text, &invoice.hash).await?["cancelled"] == true,
            "the Lightning node cannot cancel an invoice"
        );
        let (channels, outputs) = self.holdings(depth).await;
        channels.and(outputs).context("reading the balances")?;
        Ok(())
    }

    async fn invoice(&self, sats: i64, seconds: i64) -> Result<Invoice> {
        let body = json!({"value":sats.to_string(), "expiry":seconds.to_string(), "memo":MEMO});
        let reply = self.lnd("POST", "/v1/invoices", Some(body)).await?;
        let reply = reply.context("the Lightning node refused to make an invoice")?;
        let text = reply["payment_request"].as_str().context("invoice")?;
        let made = invoice_time(text).context("the Lightning node is not a regtest node")?;
        Ok(Invoice {
            text: text.into(),
            hash: payment_hash(&reply)?,
            expires: made + seconds,
        })
    }

    /// LDG-50, SEC-48: derived here, and shown to a customer only if the wallet derives it too.
    async fn address(&self, index: i64) -> Result<String> {
        let address = self.descriptor.address(u32::try_from(index)?)?;
        let info = self.read("getaddressinfo", json!([address])).await?;
        ensure!(
            info["ismine"] == true && info["parent_desc"] == self.descriptor.text(),
            "the wallet does not watch the deposit address at index {index}"
        );
        Ok(address)
    }

    /// WIR-14: the deposit ends when its invoice does. The node's clock writes that instant, so a
    /// clock that is off by more than the slack refuses the deposit.
    pub(in crate::api) async fn mint(&self, sats: i64, latest: i64, index: i64) -> Result<Minted> {
        if index * 10 >= (self.watch_range_end + 1) * 7
            && !self.range_alarm.swap(true, Ordering::Relaxed)
        {
            provisiond::alarm::open("deposit_address_range_low", "");
            provisiond::alarm::named_alarm(
                "api",
                "deposit_address_range_low",
                "deposit_address_range_low",
                "At least 70% of the configured watched deposit address range has been used",
                &json!({"index":index,"watch_range_end":self.watch_range_end}),
            );
        }
        ensure!(
            index <= self.watch_range_end,
            "the configured watched address range is exhausted"
        );
        let seconds = latest - auth::now() - SLACK_SECONDS;
        ensure!(seconds > 0, "no time is left for an invoice");
        let (invoice, address) =
            tokio::try_join!(self.invoice(sats, seconds), self.address(index))?;
        ensure!(
            (latest - 2 * SLACK_SECONDS..=latest).contains(&invoice.expires),
            "the Lightning node's clock differs from this one"
        );
        Ok(Minted {
            invoice: invoice.text,
            payment_hash: invoice.hash,
            address: Some(address),
            index,
            expires: invoice.expires,
        })
    }

    /// LDG-20: the node's own record decides, because LND refuses to cancel a settled invoice with
    /// the same status as any other refusal, and because the reply can be lost.
    pub(super) async fn cancel(&self, invoice: &str, hash: &str) -> Result<Value> {
        let bytes: Vec<_> = (0..hash.len() / 2)
            .map(|i| u8::from_str_radix(&hash[2 * i..2 * i + 2], 16))
            .collect::<std::result::Result<_, _>>()?;
        let body = json!({"payment_hash":BASE64.encode(bytes)});
        let asked = self.lnd("POST", "/v2/invoices/cancel", Some(body)).await;
        let asked = if super::lost(hash) {
            Err(anyhow::anyhow!("the reply is lost"))
        } else {
            asked
        };
        // A node that lost the invoice refuses its payment, but it is not on record as cancelled.
        let Some(stored) = self.lookup(hash).await? else {
            return Ok(json!({"cancelled":false}));
        };
        ensure!(
            stored["payment_request"] == invoice,
            "another invoice has this payment hash"
        );
        match settlement(&stored)? {
            Some((_, observation)) => Ok(json!({"cancelled":false, "settlement":observation})),
            None => {
                if stored["state"] != "CANCELED" {
                    asked?;
                    anyhow::bail!("the invoice is still open");
                }
                Ok(json!({"cancelled":true}))
            }
        }
    }

    /// LDG-53: three totals, each a read. What the node holds in outgoing payments that are still
    /// open is its encumbered part: LND has taken it from the local balance and reports it as the
    /// other side's unsettled balance. Its own unsettled balance is incoming payments that can
    /// still fail, so nothing of that is held. The node's own on-chain wallet is held as well (SEC-48).
    pub(super) async fn holdings(&self, depth: i64) -> (Result<Value>, Result<Value>) {
        let channels = async {
            let reply = self.lnd("GET", "/v1/balance/channels", None).await?;
            let reply = reply.context("the Lightning node refused the channel balance")?;
            let outgoing = whole(&reply["unsettled_remote_balance"]["msat"])?;
            let local = whole(&reply["local_balance"]["msat"])?;
            let total = local.checked_add(outgoing).context("balance")? / 1000;
            Ok(json!({"local_sats":total, "encumbered_sats":total - local / 1000}))
        };
        let wallet = async {
            let target = format!("/v1/balance/blockchain?min_confs={depth}");
            let reply = self.lnd("GET", &target, None).await?;
            let reply = reply.context("the Lightning node refused the wallet balance")?;
            whole(&reply["confirmed_balance"])
        };
        let deposits = async { satoshis(&self.read("getbalance", json!(["*", depth])).await?) };
        let (channels, wallet, deposits) = tokio::join!(channels, wallet, deposits);
        let outputs = wallet.and_then(|wallet| {
            let output = |sats| json!({"amount_sats":sats, "confirmations":depth});
            Ok(json!([output(wallet), output(deposits?)]))
        });
        (channels, outputs)
    }

    /// Every settlement the node knows, in pages.
    async fn settlements(&self) -> Result<Vec<(i64, Value)>> {
        let (mut offset, mut found) = (0, Vec::new());
        loop {
            let target = format!("/v1/invoices?num_max_invoices={PAGE}&index_offset={offset}");
            let page = self.lnd("GET", &target, None).await?;
            let page = page.context("the Lightning node refused its invoices")?;
            let invoices = page["invoices"].as_array().context("invoices")?;
            for invoice in invoices {
                found.extend(settlement(invoice)?);
            }
            if invoices.len() < PAGE {
                return Ok(found);
            }
            offset = whole(&page["last_index_offset"])?;
        }
    }

    /// LDG-48: the payments to the wallet in blocks after `block` that have the stated depth, and
    /// the last block of that depth. `None` when bitcoind does not know `block`.
    async fn payments(&self, block: &str, depth: i64) -> Result<Option<(Vec<Value>, Value)>> {
        let mut reply = match self
            .bitcoind("listsinceblock", json!([block, depth]))
            .await?
        {
            Ok(reply) => reply,
            Err(-5) => return Ok(None),
            Err(code) => anyhow::bail!("bitcoind answered listsinceblock with error {code}"),
        };
        let mut last = reply["lastblock"].take();
        let mut found = Vec::new();
        for payment in reply["transactions"].as_array().context("transactions")? {
            // A miner's own output becomes a payment long after its block: ask for it again.
            if payment["category"] == "immature" {
                last = block.into();
            }
            if payment["category"] != "receive" && payment["category"] != "generate" {
                continue;
            }
            let confirmations = payment["confirmations"].as_i64().context("depth")?;
            if confirmations >= depth {
                let mined = payment["blocktime"].as_i64().context("block time")?;
                found.push(json!({"rail":"onchain", "destination":payment["address"],
                    "txid":payment["txid"], "vout":payment["vout"], "confirmations":confirmations,
                    "amount_sats":satoshis(&payment["amount"])?, "settled_at":auth::time(mined)}));
            }
        }
        Ok(Some((found, last)))
    }

    /// STO-54(3): both rails from their first payment.
    pub(super) async fn replay(&self, depth: i64) -> Result<Value> {
        let mut found: Vec<_> = self.settlements().await?.into_iter().map(|s| s.1).collect();
        let (payments, _) = self.payments("", depth).await?.context("chain history")?;
        found.extend(payments);
        Ok(found.into())
    }
}

struct Invoice {
    text: String,
    hash: String,
    expires: i64,
}

/// One pass of the watcher, with the state it keeps between passes. Everything that must outlive
/// the process is in `rail_cursors`.
struct Watcher<'a> {
    store: &'a Arc<Store>,
    component: &'a Component,
    p: &'a Parameters,
    nodes: &'a Nodes,
    stream: Option<Lines>,
    /// The settlement index of the last event of this stream.
    seen: i64,
    /// A settlement of this stream waits for its credit, so the stored position stays before it.
    waiting: bool,
    /// Every index missing before this one has been asked for again.
    gap: i64,
    reopen: Instant,
}

impl Watcher<'_> {
    async fn observe(&self, observation: &Value) -> bool {
        observe(self.component, self.store, self.p, observation, None).await
    }

    async fn save(&self, sql: &str, args: &[Param<'_>]) -> Result<()> {
        let mut tx = self.component.begin().await?;
        tx.rows(sql, args).await?;
        ensure!(
            self.component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
            "rail position unacknowledged"
        );
        Ok(())
    }

    async fn save_settlement(&self, index: i64, observation: &Value) -> Result<()> {
        let hash = observation["payment_hash"].as_str();
        let sql = "UPDATE provisiond.rail_cursors SET settle_index=$1,settle_hash=$2 WHERE singleton RETURNING settle_index";
        self.save(sql, &[&index, &hash]).await
    }

    /// STO-31: subscribes after the last settlement that is credited. The node first repeats what
    /// followed it, so a restart of either side misses nothing.
    async fn open(&mut self) -> Result<()> {
        let stored = self.store.value("SELECT jsonb_build_object('index',settle_index,'hash',settle_hash)::text FROM provisiond.rail_cursors WHERE singleton", &[]).await?;
        let mut index = stored["index"].as_i64().context("settlement position")?;
        if let Some(hash) = stored["hash"].as_str() {
            let _call = self.component.external(ExternalKind::Rail)?;
            let known = self.nodes.lookup(hash).await?;
            if !known.is_some_and(|i| whole(&i["settle_index"]).ok() == Some(index)) {
                self.component
                    .trace(json!({"event":"settlement_history_replaced"}));
                index = 0;
            }
        }
        if index == 0 {
            self.gap = 0;
            index = self.catch_up().await?;
        }
        let _call = self.component.external(ExternalKind::Rail)?;
        let target = format!("/v1/invoices/subscribe?settle_index={index}");
        self.stream =
            Some(Lines::open(&self.nodes.lnd, &target, &self.nodes.macaroon, CALL).await?);
        self.seen = index;
        self.waiting = false;
        Ok(())
    }

    /// Without a position there is nothing to subscribe after: LND repeats nothing for index 0.
    /// An invoice that the second listing shows unsettled settles after every index that the first
    /// one shows, so the last of those is a position that misses nothing.
    async fn catch_up(&self) -> Result<i64> {
        let list = async || {
            let _call = self.component.external(ExternalKind::Rail)?;
            self.nodes.settlements().await
        };
        let Some((index, last)) = list().await?.into_iter().max_by_key(|s| s.0) else {
            return Ok(0);
        };
        let mut all = true;
        for (_, observation) in list().await? {
            all &= self.observe(&observation).await;
        }
        ensure!(all, "a settlement waits for its credit");
        self.save_settlement(index, &last).await?;
        Ok(index)
    }

    async fn next(&mut self) -> Result<Value> {
        let Some(stream) = &mut self.stream else {
            return std::future::pending().await;
        };
        let _call = self.component.external(ExternalKind::Rail)?;
        stream.next().await
    }

    async fn settled(&mut self, event: Result<Value>) -> Result<()> {
        // STO-31: what waits for its credit is asked for again on time, whatever else arrives. So is
        // a payment that settled just before a subscription from index 0.
        if self.seen > 0 && !self.waiting {
            self.reopen = Instant::now() + QUIET;
        }
        let event = event?;
        ensure!(
            event["result"].is_object(),
            "the Lightning node ended the stream"
        );
        // The stream also tells of each new invoice.
        let Some((index, observation)) = settlement(&event["result"])? else {
            return Ok(());
        };
        if super::lost(observation["payment_hash"].as_str().unwrap_or_default()) {
            return Ok(());
        }
        // From index 0 the node tells only what settles after it accepts the subscription.
        ensure!(
            self.seen > 0 || index == 1,
            "a settlement came before the subscription"
        );
        // STO-31: LND numbers the settlements without a gap and can fail to tell of one. Asked again
        // from the stored position, it repeats that one. An index still missing then is of no invoice
        // that can be a deposit: the payment of an AMP invoice has one, and LND does not show it.
        if self.seen > 0 && index > self.seen + 1 {
            let asked = index <= self.gap;
            self.gap = self.gap.max(index);
            ensure!(asked, "a settlement before index {index} is missing");
            self.component
                .trace(json!({"event":"settlement_index_unused","before":index}));
        }
        self.seen = index;
        if !self.observe(&observation).await && !self.waiting {
            self.waiting = true;
            self.reopen = Instant::now() + TICK;
        }
        if self.waiting {
            return Ok(());
        }
        self.save_settlement(index, &observation).await
    }

    /// LDG-47/48/51: every payment of the stated depth to a deposit address, late ones included.
    async fn chain(&self) -> Result<()> {
        let depth = self.p.n("confirmation_depth");
        let stored = self.store.value("SELECT to_json(COALESCE(block_hash,''))::text FROM provisiond.rail_cursors WHERE singleton", &[]).await?;
        let block = stored.as_str().context("chain position")?;
        let found = {
            let _call = self.component.external(ExternalKind::Rail)?;
            match self.nodes.payments(block, depth).await? {
                Some(found) => found,
                None => {
                    self.component
                        .trace(json!({"event":"chain_history_replaced"}));
                    let all = self.nodes.payments("", depth).await?;
                    all.context("chain history")?
                }
            }
        };
        let mut all = true;
        for payment in &found.0 {
            all &= self.observe(payment).await;
        }
        if all && found.1 != block {
            let sql = "UPDATE provisiond.rail_cursors SET block_hash=$1 WHERE singleton RETURNING block_hash";
            self.save(sql, &[&found.1.as_str()]).await?;
        }
        Ok(())
    }
}

/// OVR-17, STO-31/32, LDG-20: settlements as the node tells them; once a second the halt's
/// cancellations, the holdings and the chain. One request a call, whatever the number of deposits.
pub(super) async fn watch(
    store: Arc<Store>,
    p: Parameters,
    rail: Arc<Rail>,
    nodes: &Nodes,
) -> Result<()> {
    let component = store.component();
    let mut tick = tokio::time::interval(TICK);
    tick.set_missed_tick_behavior(MissedTickBehavior::Delay);
    let mut watcher = Watcher {
        store: &store,
        component: &component,
        p: &p,
        nodes,
        stream: None,
        seen: 0,
        waiting: false,
        gap: 0,
        reopen: Instant::now(),
    };
    let mut uncancelled = super::Uncancelled::new();
    let pending = |event: &str, error: anyhow::Error| {
        component.trace(json!({"event":event,
            "error_contexts":error.chain().take(3).map(ToString::to_string).collect::<Vec<_>>()}));
    };
    loop {
        super::hold(&component).await;
        tokio::select! {
            event = watcher.next() => {
                if let Err(error) = watcher.settled(event).await {
                    pending("rail_observation_unavailable", error);
                    watcher.stream = None;
                }
            }
            _ = tick.tick() => {
                if p.channel_balance_treatment().is_some()
                    && let Err(error) = super::refresh_holdings(&component, &rail, &p).await
                {
                    pending("holdings_publication_pending", error);
                }
                if let Err(error) = super::cancel_halted_invoices(&store, &component, &rail, &p, None, &mut uncancelled).await {
                    pending("invoice_cancellation_pending", error);
                }
                if let Err(error) = watcher.chain().await {
                    pending("rail_observation_unavailable", error);
                }
                if watcher.stream.is_none() || Instant::now() >= watcher.reopen {
                    watcher.reopen = Instant::now() + QUIET;
                    if let Err(error) = watcher.open().await {
                        pending("rail_observation_unavailable", error);
                        watcher.stream = None;
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::http::exact;

    /// WIR-14, SEC-48: the instant is read from a regtest invoice only.
    #[test]
    fn an_invoice_of_another_network_has_no_time() {
        let regtest = "lnbcrt10u1p4nqlsypp5lp5lwwhfxujd3ddal298nd57keunu323xp2aedlhy4q5g69u2n7q";
        assert_eq!(invoice_time(regtest), Some(1_798_340_100));
        for other in ["lnbc", "lntb", "lntbs", "lnsb", ""] {
            assert_eq!(invoice_time(&regtest.replacen("lnbcrt", other, 1)), None);
        }
        assert_eq!(invoice_time("lnbcrt10u1p4nqls"), None);
    }

    /// LDG-47: every amount that bitcoind can write becomes the exact satoshis.
    #[test]
    fn an_amount_is_the_exact_satoshis() {
        for sats in [
            0,
            1,
            12_345,
            99_999_999,
            100_000_001,
            2_099_999_999_999_999,
            2_100_000_000_000_000,
        ] {
            let text = format!("{}.{:08}", sats / 100_000_000, sats % 100_000_000);
            let reply = format!(r#"{{"result":[{{"amount": {text}, "vout": 7}}]}}"#);
            let reply = exact(reply.as_bytes()).unwrap();
            assert_eq!(reply, json!({"result":[{"amount":text, "vout":7}]}));
            assert_eq!(satoshis(&reply["result"][0]["amount"]).unwrap(), sats);
        }
        for text in [
            "-0.10000000",
            "1",
            "0.1",
            "1e-8",
            ".00000001",
            "21000000.00000001",
        ] {
            assert!(satoshis(&json!(text)).is_err(), "{text}");
        }
        let nested = |depth| exact(["[".repeat(depth), "]".repeat(depth)].concat().as_bytes());
        assert!(nested(100).is_ok() && nested(200).is_err());
    }

    /// LDG-21/48: only a settled invoice is a payment, and its preimage goes no further.
    #[test]
    fn a_settlement_is_a_settled_invoice_without_its_preimage() {
        let mut invoice = json!({"state":"SETTLED", "payment_request":"lnbcrt1", "r_hash":BASE64.encode([7; 32]),
            "r_preimage":"c2VjcmV0", "value":"1000", "amt_paid_sat":"1500", "settle_index":"4", "settle_date":"1798340102"});
        let (index, observation) = settlement(&invoice).unwrap().unwrap();
        assert_eq!((index, &observation["amount_sats"]), (4, &json!(1500)));
        assert!(!observation.to_string().contains("c2VjcmV0"));
        for state in ["OPEN", "ACCEPTED", "CANCELED"] {
            invoice["state"] = state.into();
            assert!(settlement(&invoice).unwrap().is_none());
        }
        invoice["state"] = "SETTLED".into();
        invoice["is_amp"] = true.into();
        assert!(settlement(&invoice).unwrap().is_none());
    }
}
