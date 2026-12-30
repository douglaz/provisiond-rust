//! OVR-10b/17, STO-30/31/46: the funding side. One credit path, fed by the regtest nodes or by the
//! simulated rail.
mod descriptor;
pub(super) mod lightning;
pub(super) mod nodes;
use super::auth;
use crate::{
    http,
    ledger::{Payment, PaymentConflict},
    local::Parameters,
    store::{CommitOutcome, Component, Store},
    wire::Error,
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::{mpsc, oneshot};

/// SEC-48, OVR-10b: where payments arrive. The configuration names one, and the driver of the
/// nodes accepts regtest only.
pub(super) enum Rail {
    Simulator(std::net::SocketAddr),
    Nodes(Box<nodes::Nodes>),
    Lightning(Box<lightning::Lightning>),
}

impl Rail {
    pub(super) fn load() -> Result<Self> {
        const SIMULATOR: &str = "PROVISIOND_RAIL_SIMULATOR";
        const NODES: &str = "PROVISIOND_RAIL_NODES";
        const LIGHTNING: &str = "PROVISIOND_RAIL_LIGHTNING";
        ensure!(
            [SIMULATOR, NODES, LIGHTNING]
                .iter()
                .filter(|&&name| std::env::var_os(name).is_some())
                .count()
                == 1,
            "name one rail with {SIMULATOR}, {NODES}, or {LIGHTNING}"
        );
        if std::env::var_os(LIGHTNING).is_some() {
            return Ok(Self::Lightning(Box::new(lightning::Lightning::load(
                &crate::environment::var(LIGHTNING)?,
            )?)));
        }
        if std::env::var_os(NODES).is_some() {
            return Ok(Self::Nodes(Box::new(nodes::Nodes::load(
                &crate::environment::var(NODES)?,
            )?)));
        }
        let address =
            crate::environment::var(SIMULATOR).context("missing PROVISIOND_RAIL_SIMULATOR")?;
        let address = crate::address::loopback(&address).context(
            "PROVISIOND_RAIL_SIMULATOR must be a loopback socket address with a positive port",
        )?;
        Ok(Self::Simulator(address))
    }

    pub(super) fn real_money(&self) -> bool {
        matches!(self, Self::Lightning(lnd) if lnd.real_money())
    }

    pub(super) async fn verify(&self, component: &Component, p: &Parameters) -> Result<()> {
        let _call = component.external(crate::store::ExternalKind::Rail)?;
        match self {
            Self::Simulator(_) => Ok(()),
            Self::Nodes(nodes) => nodes.verify(p.n("confirmation_depth")).await,
            Self::Lightning(lnd) => {
                ensure!(
                    p.channel_balance_treatment().is_some(),
                    "Lightning requires channel_balance_treatment"
                );
                lnd.verify().await
            }
        }
    }

    async fn cancel(&self, invoice: &Value) -> Result<Value> {
        match self {
            Self::Simulator(address) => {
                let body = json!({"invoice":invoice["invoice"]});
                http::call(*address, "POST", "/cancel", &body, Duration::from_secs(2)).await
            }
            Self::Lightning(_) => {
                anyhow::bail!("invoice cancellation is unavailable on the shared rail")
            }
            Self::Nodes(nodes) => {
                let text = |key: &str| invoice[key].as_str().context("invoice");
                nodes.cancel(text("invoice")?, text("payment_hash")?).await
            }
        }
    }

    async fn holdings(&self, depth: i64) -> (Result<Value>, Result<Value>) {
        match self {
            Self::Simulator(address) => {
                let read = |path| async move {
                    http::call(*address, "GET", path, &Value::Null, Duration::from_secs(2)).await
                };
                tokio::join!(read("/channel-balance"), read("/watch-only-outputs"))
            }
            Self::Nodes(nodes) => nodes.holdings(depth).await,
            Self::Lightning(lnd) => (
                lnd.holdings()
                    .await
                    .map(|sats| json!({"local_sats":sats,"encumbered_sats":0})),
                Ok(json!([])),
            ),
        }
    }

    /// STO-54(3): every payment the rail knows, whatever the active watch set.
    async fn replay(&self, depth: i64) -> Result<Value> {
        match self {
            Self::Simulator(address) => {
                let all = json!({});
                http::call(
                    *address,
                    "GET",
                    "/settlements",
                    &all,
                    Duration::from_secs(2),
                )
                .await
            }
            Self::Nodes(nodes) => nodes.replay(depth).await,
            Self::Lightning(_) => {
                anyhow::bail!("shared rail recovery requires stored invoice hashes")
            }
        }
    }
}

/// The simulated destinations of one deposit. The invoice states what a real one encodes.
pub(super) fn simulated(id: &str, index: i64, amount: i64, expires: i64) -> nodes::Minted {
    nodes::Minted {
        invoice: format!(
            "TEST/SIMULATOR/NONPAYABLE/LIGHTNING/{id}/SATS/{amount}/EXPIRES/{expires}"
        ),
        payment_hash: crate::wire::digest(id.as_bytes()),
        address: Some(format!("TEST/SIMULATOR/NONPAYABLE/ONCHAIN/INDEX/{index}")),
        index,
        expires,
    }
}

pub(super) fn deposit_body(
    id: &str,
    to: &nodes::Minted,
    amount: i64,
    rail: &Rail,
    p: &Parameters,
) -> Value {
    let expires = auth::time(to.expires);
    let test_only = match rail {
        Rail::Simulator(_) => {
            Some("NONPAYABLE TEST/SIMULATOR destinations. Never send real funds.")
        }
        Rail::Nodes(_) => {
            Some("REGTEST destinations, whose coins have no value. Never send real funds.")
        }
        Rail::Lightning(_) if !rail.real_money() => {
            Some("Test-network destinations. Never send real funds.")
        }
        _ => None,
    };
    let mut disclosures = Vec::new();
    if let Some(text) = test_only {
        disclosures.push(json!({"code":"test_only","text":text}));
    }
    let onchain = to.address.as_ref().map(|address| {
        disclosures.extend([
            json!({"code":"onchain_expiry_unwatched","text":"After expires_at the on-chain address stays payable but is no longer watched; a late payment may be lost. During a solvency halt it stays payable and observed payments are credited as unsecured claims."}),
            json!({"code":"double_pay_no_refund","text":"Paying both destinations credits both. Nothing is refundable."}),
        ]);
        json!({"address":address,"floor_sats":p.n("onchain_floor_sats"),"enforced":false})
    });
    disclosures.extend([
        json!({"code":"below_activation_minimum","text":"Credits below the cumulative activation minimum leave the tenant pending and do not extend signup expiry."}),
        json!({"code":"orphan_recovery_is_operator_only","text":"Expired signup credits are retained. Recovery requires contacting the operator with this deposit id; there is no self-serve recovery."}),
    ]);
    json!({"id":id,"requested_sats":amount,"activation_minimum_sats":p.n("activation_sats"),"expires_at":expires,
        "lightning":{"invoice":to.invoice,"floor_sats":p.n("lightning_floor_sats"),"enforced":true},
        "onchain":onchain,"disclosures":disclosures})
}
#[derive(Debug)]
struct InvalidSettlement;

impl std::fmt::Display for InvalidSettlement {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("invalid rail settlement")
    }
}

fn payment_reference(rail: &str, v: &Value) -> Result<String> {
    if rail == "lightning" {
        return Ok(v["payment_hash"]
            .as_str()
            .context("payment hash")?
            .to_owned());
    }
    let hash = v["txid"].as_str().context("txid")?;
    ensure!(
        hash.len() == 64 && hash.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid transaction identity"
    );
    Ok(format!(
        "{}:{}",
        hash.to_ascii_lowercase(),
        u32::try_from(v["vout"].as_u64().context("outpoint index")?)?
    ))
}

/// Trusted adapter observations only. No customer route calls this boundary.
pub(super) async fn credit(
    component: &Component,
    store: &Arc<Store>,
    p: &Parameters,
    v: &Value,
) -> Result<bool> {
    let rail = v["rail"]
        .as_str()
        .context("rail")
        .context(InvalidSettlement)?;
    let final_settlement = match rail {
        "lightning" => v["settled"] == true && v["preimage_known"] == true,
        "onchain" => v["confirmations"].as_i64().unwrap_or(0) >= p.n("confirmation_depth"),
        _ => false,
    };
    if !final_settlement {
        return Ok(false);
    }
    let destination = v["destination"]
        .as_str()
        .context("destination")
        .context(InvalidSettlement)?;
    let reference = payment_reference(rail, v).context(InvalidSettlement)?;
    let amount = v["amount_sats"]
        .as_i64()
        .filter(|n| *n > 0 && *n <= crate::wire::SAFE_INTEGER)
        .context("settled amount")
        .context(InvalidSettlement)?;
    let settled_at = v["settled_at"]
        .as_str()
        .context("settled instant")
        .context(InvalidSettlement)?;
    let binding=store.value("SELECT COALESCE((SELECT jsonb_build_object('id',id,'payment_hash',payment_hash) FROM provisiond.deposits WHERE ($1='lightning' AND invoice=$2) OR ($1='onchain' AND address=$2)),'null'::jsonb)::text",&[&rail,&destination]).await?;
    if binding.is_null() {
        return Err(anyhow::anyhow!("unbound rail destination").context(InvalidSettlement));
    }
    if rail == "lightning" && reference != binding["payment_hash"] {
        return Err(anyhow::anyhow!("wrong invoice settlement identity").context(InvalidSettlement));
    }
    // LDG-47, CNF-116/117: both rails credit the trusted received value,
    // including under/overpayment. The deposit's intent is never credit authority.
    let payment = Payment {
        deposit: binding["id"].as_str().context("deposit")?.to_owned(),
        rail: rail.into(),
        reference,
        amount_sats: amount,
        observed_at: auth::time(auth::now()),
        settled_at: settled_at.into(),
    };
    let mut tx = component.begin().await?;
    tx.credit_payment(&payment).await?;
    let tenant:String=tx.rows("SELECT COALESCE(attributed_tenant_id,tenant_id) FROM provisiond.deposits WHERE id=$1::text::uuid",&[&payment.deposit]).await?[0].get(0);
    // API-35/57: serialize the same tenant, credit, activate and distribute atomically.
    let activated=tx.rows("UPDATE provisiond.tenants SET status='active',activated_at=transaction_timestamp() WHERE id=$1 AND status='pending' AND (SELECT COALESCE(sum(amount_sats),0) FROM provisiond.ledger_entries WHERE tenant_id=$1 AND kind IN ('topup','correction')) >= $2::bigint RETURNING id",&[&tenant,&p.n("activation_sats")]).await?;
    if !activated.is_empty() {
        super::invitations::activate(&mut tx, &tenant).await?;
        if tx.assign_account(&tenant).await?.is_none() {
            component
                .trace(json!({"event":"activation_without_healthy_assignment","tenant":tenant}));
        }
    }
    if rail == "lightning" {
        tx.rows(
            "UPDATE provisiond.deposits SET lightning_final=true WHERE id=$1::text::uuid
                 AND lightning_only AND NOT lightning_final RETURNING id",
            &[&payment.deposit],
        )
        .await?;
    }
    ensure!(
        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "credit unacknowledged; replay observation"
    );
    component.trace(json!({"event":"rail_credit_acknowledged","rail":rail,"deposit":payment.deposit,"activated":!activated.is_empty()}));
    Ok(true)
}

fn invalid_settlement(error: &anyhow::Error) -> bool {
    error.is::<InvalidSettlement>()
        // 22007 and 22008: a settlement instant PostgreSQL cannot read or hold.
        || matches!(crate::store::sqlstate(error), Some("22007" | "22008"))
}

// LDG-48/51, STO-31: persist an admitted reference before attempting credit.
async fn remember(
    component: &Component,
    read_store: Option<&Store>,
    observation: &Value,
    reference: &str,
    finality_seconds: i64,
) -> Result<()> {
    let rail = observation["rail"].as_str().context(InvalidSettlement)?;
    let destination = observation["destination"]
        .as_str()
        .context(InvalidSettlement)?;
    let amount = observation["amount_sats"]
        .as_i64()
        .filter(|n| *n > 0 && *n <= crate::wire::SAFE_INTEGER)
        .context(InvalidSettlement)?;
    let settled_at = (rail == "lightning")
        .then(|| {
            observation["settled_at"]
                .as_str()
                .context(InvalidSettlement)
        })
        .transpose()?;
    let binding_sql = "SELECT COALESCE((SELECT jsonb_build_object(
            'deposit', d.id,
            'seen', EXISTS (SELECT 1 FROM provisiond.pending_settlements s
                            WHERE s.payment_ref=$3 AND s.deposit_id=d.id
                              AND s.rail=$1 AND s.amount_sats=$4)
                    OR EXISTS (SELECT 1 FROM provisiond.payments p
                               WHERE p.payment_ref=$3 AND p.deposit_id=d.id
                                 AND p.rail=$1 AND p.amount_sats=$4)
         ) FROM provisiond.deposits d
         WHERE (($1='lightning' AND d.invoice=$2 AND d.payment_hash=$3)
            OR ($1='onchain' AND d.address=$2))
           AND d.expires_at+$5::bigint*interval '1 second' > statement_timestamp()
           AND ($6::text IS NULL OR $6::text::timestamptz IS NOT NULL)), 'null'::jsonb)::text";
    let args: &[crate::store::Param<'_>] = &[
        &rail,
        &destination,
        &reference,
        &amount,
        &finality_seconds,
        &settled_at,
    ];
    let mut retry_tx = None;
    let binding: Value = if let Some(store) = read_store {
        store.value(binding_sql, args).await?
    } else {
        // Retries must leave the read pool available to derive active watches.
        let mut tx = component.begin().await?;
        let rows = tx.rows(binding_sql, args).await?;
        let text: &str = rows.first().context("missing binding result")?.get(0);
        let binding = serde_json::from_str(text)?;
        retry_tx = Some(tx);
        binding
    };
    if binding["seen"] == true {
        if let Some(tx) = retry_tx {
            tx.rollback().await?;
        }
        return Ok(());
    }
    let deposit = binding["deposit"].as_str().context(InvalidSettlement)?;
    // A settled invoice cannot become unsettled. Record just the data the
    // credit path needs. An on-chain retry instead fetches current depth.
    let lightning = settled_at.map(|settled_at| {
        json!({"rail":rail, "destination":destination, "payment_hash":reference,
                "amount_sats":amount, "settled":true, "preimage_known":true,
                "settled_at":settled_at})
        .to_string()
    });
    let mut tx = match retry_tx {
        Some(tx) => tx,
        None => component.begin().await?,
    };
    let inserted = tx.rows(
        "INSERT INTO provisiond.pending_settlements(payment_ref,deposit_id,rail,amount_sats,lightning_observation)
         VALUES($1,$2::text::uuid,$3,$4,$5::text::jsonb)
         ON CONFLICT (payment_ref) DO NOTHING RETURNING payment_ref",
        &[&reference, &deposit, &rail, &amount, &lightning],
    ).await?;
    if inserted.is_empty() {
        // The only ordinary caller is the watcher. A repeated receipt must
        // have the same binding and amount before it can be credited.
        let same = tx
            .rows(
                "SELECT payment_ref FROM provisiond.pending_settlements
             WHERE payment_ref=$1 AND deposit_id=$2::text::uuid AND rail=$3 AND amount_sats=$4",
                &[&reference, &deposit, &rail, &amount],
            )
            .await?;
        if same.is_empty() {
            return Err(
                anyhow::anyhow!("conflicting pending settlement").context(InvalidSettlement)
            );
        }
    }
    ensure!(
        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "settlement sighting unacknowledged"
    );
    Ok(())
}

type WaitingSightings = BTreeMap<String, (Value, Instant)>;

pub(super) struct SightingBatch {
    waiting: WaitingSightings,
    complete: oneshot::Sender<WaitingSightings>,
}

struct Sightings {
    finality_seconds: i64,
    waiting: WaitingSightings,
    retrying: BTreeSet<String>,
    batches: mpsc::Sender<SightingBatch>,
    result: Option<oneshot::Receiver<WaitingSightings>>,
}

impl Sightings {
    fn new(p: &Parameters, batches: mpsc::Sender<SightingBatch>) -> Self {
        Self {
            finality_seconds: p.n("finality_seconds"),
            waiting: BTreeMap::new(),
            retrying: BTreeSet::new(),
            batches,
            result: None,
        }
    }

    async fn capture(
        &mut self,
        component: &Component,
        store: &Store,
        observation: &Value,
    ) -> Result<bool> {
        let rail = observation["rail"].as_str().context(InvalidSettlement)?;
        let admitted = match rail {
            "onchain" => observation["confirmations"].as_i64().unwrap_or(0) >= 1,
            "lightning" => observation["settled"] == true && observation["preimage_known"] == true,
            _ => false,
        };
        if !admitted {
            return Ok(true);
        }
        let reference = payment_reference(rail, observation).context(InvalidSettlement)?;
        if self.retrying.contains(&reference) || self.waiting.contains_key(&reference) {
            return Ok(false);
        }
        let result = remember(
            component,
            Some(store),
            observation,
            &reference,
            self.finality_seconds,
        )
        .await;
        if result
            .as_ref()
            .is_err_and(|error| !invalid_settlement(error))
        {
            self.waiting
                .entry(reference)
                .or_insert_with(|| (observation.clone(), Instant::now()));
        }
        result.map(|()| true)
    }

    fn schedule_retry(&mut self) -> Result<()> {
        if let Some(result) = &mut self.result {
            match result.try_recv() {
                Ok(failed) => self.waiting.extend(failed),
                Err(oneshot::error::TryRecvError::Empty) => return Ok(()),
                Err(error) => return Err(error).context("settlement retry worker"),
            }
            self.result = None;
            self.retrying.clear();
        }
        if self.waiting.is_empty() {
            return Ok(());
        }
        let waiting = std::mem::take(&mut self.waiting);
        self.retrying = waiting.keys().cloned().collect();
        let (complete, result) = oneshot::channel();
        self.batches
            .try_send(SightingBatch { waiting, complete })
            .map_err(|_| anyhow::anyhow!("settlement retry batch unavailable"))?;
        self.result = Some(result);
        Ok(())
    }
}

// STO-55: one reserved write checkout for this component, with no rail calls.
// An old receipt registers its identity. On-chain credit still requires current depth.
pub(super) async fn retry_sightings(
    store: Arc<Store>,
    p: Parameters,
    mut batches: mpsc::Receiver<SightingBatch>,
) -> Result<()> {
    let component = store.component();
    let finality_seconds = p.n("finality_seconds");
    let max_wait = Duration::from_secs((p.n("deposit_seconds") + finality_seconds) as u64);
    while let Some(batch) = batches.recv().await {
        let mut failed = BTreeMap::new();
        for (reference, (observation, since)) in batch.waiting {
            if since.elapsed() >= max_wait {
                continue;
            }
            let result =
                remember(&component, None, &observation, &reference, finality_seconds).await;
            if result.is_err_and(|error| !invalid_settlement(&error)) {
                failed.insert(reference, (observation, since));
            }
        }
        let _ = batch.complete.send(failed);
    }
    Ok(())
}

/// True when the observation needs no other attempt: it is credited, or no attempt can credit it.
async fn observe(
    component: &Component,
    store: &Arc<Store>,
    p: &Parameters,
    observation: &Value,
    sightings: Option<&mut Sightings>,
) -> bool {
    let digest = crate::wire::digest(observation.to_string().as_bytes());
    let result = async {
        if let Some(sightings) = sightings
            && !sightings.capture(component, store, observation).await?
        {
            return Ok(false);
        }
        credit(component, store, p, observation).await
    }
    .await;
    match result {
        Ok(credited) => {
            component.trace(json!({"event":"rail_observation_processed","observation_digest":digest,"credit_path":credited}));
            credited
        }
        Err(e) => {
            let invalid = invalid_settlement(&e);
            let event = if invalid {
                "rail_observation_rejected"
            } else {
                "rail_credit_retry_pending"
            };
            component.trace(json!({"event":event,"observation_digest":digest,
                "store_refusal":e.downcast_ref::<Error>().is_some(),
                "error_contexts":e.chain().take(2).map(ToString::to_string).collect::<Vec<_>>()}));
            invalid
        }
    }
}

struct WatchSet {
    lightning: BTreeSet<String>,
    onchain: BTreeSet<String>,
    follow_onchain: BTreeMap<String, (String, i64)>,
    lightning_retries: Vec<Value>,
    retire: bool,
}

impl WatchSet {
    async fn query(store: &Store, finality_seconds: i64) -> Result<Self> {
        // LDG-54/55/57, STO-32: startup and later polls use the same query.
        // API-34/42: an outstanding sighting lives inside the same finality
        // window that prevents reaping the pending tenant.
        let mut value = store.value(
            "WITH pending AS (
                SELECT s.*, d.address,
                       EXISTS (SELECT 1 FROM provisiond.payments p WHERE p.payment_ref=s.payment_ref)
                       OR d.expires_at+$1::bigint*interval '1 second' <= statement_timestamp() AS retire
                FROM provisiond.pending_settlements s
                JOIN provisiond.deposits d ON d.id=s.deposit_id
             )
             SELECT jsonb_build_object(
                'lightning', COALESCE(jsonb_agg(invoice) FILTER (WHERE invoice IS NOT NULL),'[]'::jsonb),
                'onchain', COALESCE(jsonb_agg(address),'[]'::jsonb),
                'follow_onchain', COALESCE((SELECT jsonb_object_agg(payment_ref,
                    jsonb_build_array(address,amount_sats)) FROM pending WHERE rail='onchain' AND NOT retire),'{}'::jsonb),
                'lightning_retries', COALESCE((SELECT jsonb_agg(lightning_observation ORDER BY first_seen,payment_ref)
                    FROM pending WHERE rail='lightning' AND NOT retire),'[]'::jsonb),
                'retire', EXISTS (SELECT 1 FROM pending WHERE retire)
             )::text FROM provisiond.deposits WHERE expires_at>statement_timestamp()",
            &[&finality_seconds],
        ).await?;
        Ok(Self {
            lightning: serde_json::from_value(value["lightning"].take())?,
            onchain: serde_json::from_value(value["onchain"].take())?,
            follow_onchain: serde_json::from_value(value["follow_onchain"].take())?,
            lightning_retries: serde_json::from_value(value["lightning_retries"].take())?,
            retire: value["retire"] == true,
        })
    }

    fn contains(&self, observation: &Value) -> bool {
        match (
            observation["rail"].as_str(),
            observation["destination"].as_str(),
        ) {
            (Some("lightning"), Some(destination)) => self.lightning.contains(destination),
            (Some("onchain"), Some(destination)) => self.onchain.contains(destination),
            _ => false,
        }
    }

    fn follows(&self, observation: &Value) -> bool {
        if observation["rail"] != "onchain" {
            return false;
        }
        payment_reference("onchain", observation)
            .ok()
            .and_then(|reference| self.follow_onchain.get(&reference))
            .is_some_and(|(destination, amount)| {
                destination == &observation["destination"]
                    && observation["amount_sats"].as_i64() == Some(*amount)
            })
    }
}

async fn retire_sightings(component: &Component, finality_seconds: i64) -> Result<()> {
    let mut tx = component.begin().await?;
    tx.rows(
        "DELETE FROM provisiond.pending_settlements s USING provisiond.deposits d
         WHERE d.id=s.deposit_id
           AND (d.expires_at+$1::bigint*interval '1 second' <= statement_timestamp()
             OR EXISTS (SELECT 1 FROM provisiond.payments p WHERE p.payment_ref=s.payment_ref))
         RETURNING s.payment_ref",
        &[&finality_seconds],
    )
    .await?;
    ensure!(
        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "settlement retirement unacknowledged"
    );
    Ok(())
}

/// Test-hook builds only: no payment is credited while the test's file exists.
async fn hold(component: &Component) {
    #[cfg(feature = "store-test-hooks")]
    if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
        let path = std::path::Path::new(&root).join("hold-funding");
        if path.exists() {
            component.trace(json!({"event":"funding_held"}));
            while path.exists() {
                tokio::time::sleep(Duration::from_millis(2)).await;
            }
        }
    }
    #[cfg(not(feature = "store-test-hooks"))]
    let _ = component;
}

/// Test-hook builds only: one answer of the node about the payment that the test names is lost.
fn lost(_payment_hash: &str) -> bool {
    #[cfg(feature = "store-test-hooks")]
    if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
        let name = format!("lose-{_payment_hash}");
        return std::fs::remove_file(std::path::Path::new(&root).join(name)).is_ok();
    }
    false
}

pub(super) async fn watch(
    store: Arc<Store>,
    p: Parameters,
    rail: Arc<Rail>,
    batches: mpsc::Sender<SightingBatch>,
) -> Result<()> {
    let address = match &*rail {
        Rail::Simulator(address) => *address,
        Rail::Nodes(nodes) => return nodes::watch(store, p, rail.clone(), nodes).await,
        Rail::Lightning(lnd) => return lightning::watch(store, p, rail.clone(), lnd).await,
    };
    let component = store.component();
    let mut sightings = Sightings::new(&p, batches);
    let mut next_holdings = tokio::time::Instant::now() + Duration::from_secs(1);
    let mut asked = BTreeSet::new();
    let mut uncancelled = Uncancelled::new();
    loop {
        hold(&component).await;
        sightings.schedule_retry()?;
        if p.channel_balance_treatment().is_some() && tokio::time::Instant::now() >= next_holdings {
            next_holdings = tokio::time::Instant::now() + Duration::from_secs(1);
            if refresh_holdings(&component, &rail, &p).await.is_err() {
                component.trace(json!({"event":"holdings_publication_pending"}));
            }
        }
        let sighted = Some(&mut sightings);
        if cancel_halted_invoices(&store, &component, &rail, &p, sighted, &mut uncancelled)
            .await
            .is_err()
        {
            component.trace(json!({"event":"invoice_cancellation_pending"}));
        }
        let finality_seconds = p.n("finality_seconds");
        let mut watch = match WatchSet::query(&store, finality_seconds).await {
            Ok(watch) => watch,
            Err(_) => {
                component.trace(json!({"event":"funding_watch_set_unavailable"}));
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            }
        };
        // LDG-51/57 (D-138): an invoice can be paid until it expires, so one read that starts after
        // the expiry sees a payment that came after the last one. A read that failed is repeated.
        let unexpired = watch.lightning.clone();
        watch.lightning.append(&mut asked);
        let follow: Vec<_> = watch.follow_onchain.keys().collect();
        let observations = {
            let _call = component.external(crate::store::ExternalKind::Rail)?;
            http::call(
                address,
                "GET",
                "/settlements",
                &json!({"watch":{"lightning":watch.lightning,"onchain":watch.onchain},"follow_onchain":follow}),
                Duration::from_secs(2),
            )
            .await
        };
        asked = if observations.is_ok() {
            unexpired
        } else {
            watch.lightning.clone()
        };
        match observations {
            Ok(v) => {
                for v in v.as_array().context("rail observation array")? {
                    let from_address_watch = watch.contains(v);
                    if from_address_watch || watch.follows(v) {
                        observe(
                            &component,
                            &store,
                            &p,
                            v,
                            from_address_watch.then_some(&mut sightings),
                        )
                        .await;
                    }
                }
            }
            Err(_) => component.trace(json!({"event":"rail_observation_unavailable"})),
        }
        if watch.retire
            && retire_sightings(&component, finality_seconds)
                .await
                .is_err()
        {
            component.trace(json!({"event":"settlement_retirement_pending"}));
        }
        for observation in &watch.lightning_retries {
            observe(&component, &store, &p, observation, None).await;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// STO-54(3), STO-31/32, SEC-39: listener remains down until the replay and
/// forward-only credential/index writes have an acknowledged durable step mark.
pub(super) async fn recover(store: Arc<Store>, p: &Parameters, rail: &Rail) -> Result<()> {
    let incident = crate::store::incident::current(&store).await?;
    if incident.is_null() || incident["steps_completed"] == 3 {
        return Ok(());
    }
    ensure!(
        incident["legacy"] == false && incident["steps_completed"] == 2,
        "recovery phase 2 must precede API recovery"
    );
    let id = incident["id"].as_str().context("incident ID")?;
    let component = store.component();
    let watches=store.value("SELECT COALESCE(jsonb_agg(jsonb_build_object('id',id,'invoice',invoice,'address',address) ORDER BY expires_at,id),'[]'::jsonb)::text FROM provisiond.deposits WHERE expires_at>statement_timestamp()", &[]).await?;
    component.trace(json!({"event":"recovery_watch_set_derived","incident":id,"deposits":watches.as_array().context("watch set")?.iter().map(|v|v["id"].clone()).collect::<Vec<_>>(),"query_bound":"unexpired deposits"}));
    if let Rail::Lightning(lnd) = rail {
        lightning::replay(&component, &store, p, lnd).await?;
    } else {
        recover_rails(&store, p, rail, &component, id).await?;
    }
    let mut tx = component.begin().await?;
    crate::store::incident::lock(&mut tx).await?;
    let rows=tx.rows("SELECT steps_completed,rederivation_seconds,derivation_gap FROM provisiond.recovery_incidents WHERE id=$1::text::uuid AND closed_at IS NULL FOR UPDATE", &[&id]).await?;
    ensure!(rows.len() == 1, "incident changed during rail replay");
    if rows[0].get::<_, i32>(0) == 2 {
        // Re-derive surviving usage rather than clear counters. Lost admissions
        // are not reconstructed entitlement; surviving larger counters remain.
        let interval = p.n("ceiling_seconds");
        tx.rows("WITH boundary AS (SELECT floor(extract(epoch FROM transaction_timestamp())/$1::bigint)::bigint*$1::bigint AS start), counts AS (SELECT tenant_id AS principal,'machines_created'::text AS ceiling,count(*)::bigint AS used FROM provisiond.operations,boundary WHERE kind='create' AND created_at>=to_timestamp(start) GROUP BY tenant_id UNION ALL SELECT tenant_id,'machines_destroyed',count(*)::bigint FROM provisiond.operations,boundary WHERE kind='delete' AND requested_by='caller' AND created_at>=to_timestamp(start) GROUP BY tenant_id UNION ALL SELECT tenant_id,'spend',sum(COALESCE(admitted_sats,0))::bigint FROM provisiond.operations,boundary WHERE kind='create' AND created_at>=to_timestamp(start) GROUP BY tenant_id UNION ALL SELECT 'operator:'||scope_id,'operator_resolutions',count(DISTINCT resource_id)::bigint FROM provisiond.idempotency_records,boundary WHERE scope_kind='operator' AND resource_kind='operation' AND created_at>=to_timestamp(start) GROUP BY scope_id UNION ALL SELECT 'operator:'||scope_id,'operator_retries',count(DISTINCT response_body->>'current_operation_id')::bigint FROM provisiond.idempotency_records,boundary WHERE scope_kind='operator' AND resource_kind='episode' AND response_body->>'state'='attempting' AND created_at>=to_timestamp(start) GROUP BY scope_id) INSERT INTO provisiond.ceiling_counters(principal,ceiling,interval_start,used) SELECT principal,ceiling,start,used FROM counts,boundary ON CONFLICT(principal,ceiling,interval_start) DO UPDATE SET used=greatest(provisiond.ceiling_counters.used,EXCLUDED.used) RETURNING principal", &[&interval]).await?;
        tx.rows("UPDATE provisiond.tenants SET credential_generation=credential_generation+1 RETURNING id", &[]).await?;
        // Sequence allocation is nontransactional and only moves forward on an
        // interrupted unmarked repeat. Never reset it to max(restored rows).
        tx.rows("SELECT setval('provisiond.deposit_derivation_index',greatest((SELECT last_value FROM provisiond.deposit_derivation_index),(SELECT COALESCE(max(derivation_index),0) FROM provisiond.deposits))+$1::bigint,true)", &[&rows[0].get::<_,i64>(2)]).await?;
        tx.rows("UPDATE provisiond.recovery_incidents SET steps_completed=3,grace_ends_at=transaction_timestamp()+rederivation_seconds*interval '1 second' WHERE id=$1::text::uuid AND steps_completed=2 RETURNING id", &[&id]).await?;
    }
    ensure!(
        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "API recovery phase 3 unacknowledged; listener remains closed"
    );
    component.trace(json!({"event":"recovery_step_acknowledged","incident":id,"step":3}));
    Ok(())
}

async fn recover_rails(
    store: &Arc<Store>,
    p: &Parameters,
    rail: &Rail,
    component: &Component,
    id: &str,
) -> Result<()> {
    let observations = {
        let _permit = component.external(crate::store::ExternalKind::Rail)?;
        rail.replay(p.n("confirmation_depth")).await?
    };
    for observation in observations.as_array().context("rail replay array")? {
        // STO-54(3)/29/31: historical settlements resolve through every
        // retained binding. STO-32's expiry bound applies only to active watches.
        // History loss can remove a binding; keep that observation unresolved
        // rather than mint a destination or entitlement from rail evidence.
        let (rail, destination) = (
            observation["rail"].as_str(),
            observation["destination"].as_str(),
        );
        // An output without an address, for example, names no destination and so no deposit.
        let deposit=store.value("SELECT COALESCE((SELECT to_json(id) FROM provisiond.deposits WHERE ($1='lightning' AND invoice=$2) OR ($1='onchain' AND address=$2)),'null'::json)::text", &[&rail,&destination]).await?;
        if !deposit.is_null() {
            match credit(component, store, p, observation).await {
                Ok(true) => (),
                // Not settled, or not deep enough yet: it is no payment, and the watcher goes on with it.
                Ok(false) => component.trace(
                    json!({"event":"recovery_observation_not_final","incident":id,"deposit":deposit}),
                ),
                Err(error) if invalid_settlement(&error) || error.is::<PaymentConflict>() => {
                    passed_over(component, id, &deposit, observation, &error)
                }
                Err(error) => return Err(error),
            }
        } else {
            component.trace(json!({"event":"recovery_unbound_rail_observation","incident":id,"observation_digest":crate::wire::digest(observation.to_string().as_bytes())}));
        }
    }
    Ok(())
}

/// When each invoice that could not be cancelled last failed, by its deposit.
type Uncancelled = BTreeMap<String, Instant>;

/// After a failure a pass begins no further cancellation later than this. The watcher has other work.
const CANCELLING: Duration = Duration::from_secs(2);

/// STO-54(3), D-142: tell a person about a payment to a deposit that no attempt can ever credit.
fn passed_over(
    component: &Component,
    incident: &str,
    deposit: &Value,
    observation: &Value,
    error: &anyhow::Error,
) {
    let digest = crate::wire::digest(observation.to_string().as_bytes());
    component.trace(
        json!({"event":"subject_skipped","pass":"recovery_replay","subject":deposit,
        "observation_digest":digest,"error":format!("{error:#}")}),
    );
    // The server's own message can repeat a value of the rail, so its code stands for it.
    let reason = match crate::store::sqlstate(error) {
        Some(code) => format!("SQLSTATE {code}"),
        None => error
            .chain()
            .map(ToString::to_string)
            .collect::<Vec<_>>()
            .join(": "),
    };
    provisiond::alarm::open("subject_skipped", &digest);
    provisiond::alarm::named_alarm(
        "api",
        "subject_skipped",
        &uuid::Uuid::new_v4().to_string(),
        "the recovery passed over one payment that can never be credited, and goes on with the others",
        &json!({"pass":"recovery_replay","subject":deposit,"incident":incident,
            "rail":observation["rail"],"observation_digest":digest,"error":reason}),
    );
}

// LDG-20/54/55: closing the invoice cannot close an on-chain address.
/// One invoice that cannot be cancelled keeps no other one payable (D-142). The pass goes on, and
/// the ones that failed go last in the next, so a rail that is slow to refuse one delays no other
/// for longer than that. The pass still returns the first failure.
async fn cancel_halted_invoices(
    store: &Arc<Store>,
    component: &Component,
    rail: &Rail,
    p: &Parameters,
    mut sightings: Option<&mut Sightings>,
    failed: &mut Uncancelled,
) -> Result<()> {
    let invoices=store.value("SELECT COALESCE(jsonb_agg(jsonb_build_object('id',d.id,'invoice',d.invoice,'payment_hash',d.payment_hash) ORDER BY d.created_at,d.id),'[]'::jsonb)::text FROM provisiond.deposits d CROSS JOIN provisiond.funding_health h WHERE h.solvency_halt AND d.expires_at>clock_timestamp() AND NOT d.lightning_cancelled AND d.invoice IS NOT NULL AND NOT EXISTS(SELECT 1 FROM provisiond.payments p WHERE p.deposit_id=d.id AND p.rail='lightning')",&[]).await?;
    let id = |invoice: &Value| invoice["id"].as_str().unwrap_or_default().to_owned();
    let mut invoices: Vec<_> = invoices
        .as_array()
        .context("cancellable invoices")?
        .iter()
        .collect();
    failed.retain(|deposit, _| invoices.iter().any(|invoice| id(invoice) == *deposit));
    invoices.sort_by_key(|invoice| failed.get(&id(invoice)).copied());
    let started = Instant::now();
    let mut first = None;
    for invoice in invoices {
        if first.is_some() && started.elapsed() >= CANCELLING {
            break;
        }
        let sightings = sightings.as_deref_mut();
        let cancelled = cancel_halted_invoice(store, component, rail, p, sightings, invoice).await;
        let Err(error) = cancelled else {
            failed.remove(&id(invoice));
            continue;
        };
        component.trace(
            json!({"event":"invoice_cancellation_failed","deposit":invoice["id"],
            "error_contexts":error.chain().take(3).map(ToString::to_string).collect::<Vec<_>>()}),
        );
        failed.insert(id(invoice), Instant::now());
        first.get_or_insert(error);
    }
    first.map_or(Ok(()), Err)
}

async fn cancel_halted_invoice(
    store: &Arc<Store>,
    component: &Component,
    rail: &Rail,
    p: &Parameters,
    sightings: Option<&mut Sightings>,
    invoice: &Value,
) -> Result<()> {
    // OPS-12 (ADR-0059): a lost reply leaves the flag unset, so the next pass or the next
    // process repeats this same request, naming the same invoice. A cancelled invoice stays
    // cancelled and a settled one answers with its payment, so the repeat changes nothing.
    let reply = {
        let _call = component.external(crate::store::ExternalKind::Rail)?;
        rail.cancel(invoice).await?
    };
    if reply["cancelled"] != true {
        // LDG-20: a settlement that won the cancel race is already known
        // to the rail. Handle it even if expiry passed during cancellation.
        if let Some(observation) = reply.get("settlement") {
            ensure!(
                observation["rail"] == "lightning"
                    && observation["destination"] == invoice["invoice"]
                    && observation["settled"] == true
                    && observation["preimage_known"] == true,
                "cancel returned a settlement for the wrong invoice or without finality"
            );
            observe(component, store, p, observation, sightings).await;
        } else {
            component
                .trace(json!({"event":"invoice_cancellation_pending","deposit":invoice["id"]}));
        }
        return Ok(());
    }
    let mut tx = component.begin().await?;
    tx.rows("UPDATE provisiond.deposits SET lightning_cancelled=true WHERE id=$1::text::uuid AND NOT lightning_cancelled RETURNING id",&[&invoice["id"].as_str()]).await?;
    ensure!(
        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "invoice cancellation flag unacknowledged"
    );
    component.trace(json!({"event":"invoice_cancellation_acknowledged","deposit":invoice["id"]}));
    Ok(())
}

/// LDG-53, SEC-48 and OVR-17: only the funding side sees the two read endpoints.
/// A failed leg invalidates the pair. The store receives totals and its own clock
/// from before the two reads, with neither output identifiers nor any capability of
/// the rail. LDG-40: that time is the time of the solvency check that uses the pair.
pub(super) async fn refresh_holdings(
    component: &Component,
    rail: &Rail,
    p: &Parameters,
) -> Result<()> {
    use crate::local::ChannelBalanceTreatment;

    let Some(treatment) = p.channel_balance_treatment() else {
        return Ok(());
    };
    let mut tx = component.begin().await?;
    let clock = tx.rows("SELECT clock_timestamp()::text", &[]).await?;
    let started: String = clock[0].get(0);
    tx.rollback().await?;
    let (channels, outputs) = {
        let _call = component.external(crate::store::ExternalKind::Rail)?;
        rail.holdings(p.n("confirmation_depth")).await
    };
    let sats = |v: &Value| {
        v.as_i64()
            .filter(|s| (0..=crate::wire::SAFE_INTEGER).contains(s))
    };
    let totals = (|| {
        let channels = channels.ok()?;
        let local = sats(&channels["local_sats"])?;
        let encumbered = sats(&channels["encumbered_sats"])?;
        let available = local.checked_sub(encumbered).filter(|s| *s >= 0)?;
        let counted = match treatment {
            ChannelBalanceTreatment::FaceValue => local,
            ChannelBalanceTreatment::ExcludeEncumbered => available,
        };
        let outputs = outputs.ok()?;
        let confirmed = outputs.as_array()?.iter().try_fold(0i64, |total, output| {
            let amount = sats(&output["amount_sats"])?;
            let depth = output["confirmations"]
                .as_i64()
                .filter(|depth| *depth >= 0)?;
            total.checked_add(if depth >= p.n("confirmation_depth") {
                amount
            } else {
                0
            })
        })?;
        (counted.checked_add(confirmed)? <= crate::wire::SAFE_INTEGER)
            .then_some((counted, confirmed))
    })();
    let mut tx = component.begin().await?;
    tx.rows(
        "UPDATE provisiond.holdings_observation SET
         read_at=$1::text::timestamptz,channel_sats=$2,onchain_sats=$3,lightning_only=$4
         WHERE singleton",
        &[
            &totals.map(|_| started.as_str()),
            &totals.map(|(c, _)| c),
            &totals.map(|(_, o)| o),
            &matches!(rail, Rail::Lightning(_)),
        ],
    )
    .await?;
    ensure!(
        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "holdings observation unacknowledged"
    );
    Ok(())
}
