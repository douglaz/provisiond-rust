//! OVR-17, API-66/67, LDG-75, STO-57: what a provider billed, recorded and derived. Local rows and
//! reads; no provider call and no payment.
use super::payables;
use crate::{
    store::{Store, Transaction},
    wire::{Error, Reason},
};
use anyhow::{Context, Result};
use serde_json::Value;

/// A recorded row as the wire shows it, with an invoice's true-up.
pub struct Recorded {
    pub id: String,
    pub row: Value,
    pub true_up: Option<i64>,
}

/// API-66: records one validated invoice, payment or void on the caller's transaction.
pub async fn record(
    tx: &mut Transaction,
    account: &str,
    body: &Value,
    check_holdings: bool,
) -> Result<Recorded> {
    // API-66: serialize recording per account, so concurrent invoices newly cover one month
    // once in their reported true-ups and a reference or void target is checked once.
    tx.rows(
        "SELECT pg_advisory_xact_lock(1347572821,hashtext($1))",
        &[&account],
    )
    .await?;
    let kind = body["kind"].as_str().context("validated kind")?;
    let currency = body["currency"].as_str().context("validated currency")?;
    // The target's canonical lowercase id, as the facts carry it: a request may spell the
    // UUID in either case, and the simulation and the insert must name the same row.
    let mut target = None;
    if kind == "void" {
            let requested = body["voids_row_id"].as_str().context("validated target")?;
            let found=tx.rows("SELECT kind,provider_account=$2 AND currency=$3,EXISTS(SELECT 1 FROM provisiond.provider_billing v WHERE v.voids_row_id=t.id),t.id::text FROM provisiond.provider_billing t WHERE id=$1::text::uuid",&[&requested,&account,&currency]).await?;
            let Some(found) = found.first() else {
                return Err(Error::field("/voids_row_id").into());
            };
            target = Some(found.get::<_, String>(3));
            // STO-57: a void of a void or of another account/currency is invalid; a second void
            // of one target is a state conflict with no second removal.
            if found.get::<_, String>(0) == "void" || !found.get::<_, bool>(1) {
                return Err(Error::field("/voids_row_id").into());
            }
            if found.get::<_, bool>(2) {
                return Err(Error::conflict(Reason::State).into());
            }
        } else if !tx.rows("SELECT 1 FROM provisiond.provider_billing WHERE provider_account=$1 AND kind=$2 AND provider_ref=$3",&[&account,&kind,&body["provider_ref"].as_str()]).await?.is_empty() {
            // STO-57: references are reserved permanently, even after a void.
            return Err(Error::conflict(Reason::State).into());
        }
    let facts = tx
        .rows(&format!("SELECT {}::text", payables::FACTS), &[])
        .await?;
    let facts: Value = serde_json::from_str(&facts[0].get::<_, String>(0))?;
    let (mut rows, costs) = payables::facts(&facts)?;
    // WIR-1a: a row whose true-up, or whose effect on this account's derived amounts or the
    // deployment check, leaves the wire's integer range is refused, never stored.
    let refused = || {
        Error::field(if kind == "void" {
            "/voids_row_id"
        } else {
            "/amount_minor"
        })
    };
    let true_up = if kind == "invoice" {
        let now = chrono::DateTime::parse_from_rfc3339(facts["now"].as_str().context("now")?)?
            .with_timezone(&chrono::Utc);
        payables::true_up(
            &rows,
            &costs,
            &(account.to_owned(), currency.to_owned()),
            body["billing_period"]
                .as_str()
                .context("validated period")?,
            body["amount_minor"].as_i64().context("validated amount")?,
            now,
        )
        .map_err(|_| refused())?
    } else {
        None
    };
    let held = check_holdings
        .then(|| facts["holdings"]["held_sats"].as_i64())
        .flatten();
    let pool = payables::pool(&facts, held)?;
    let before = payables::derive(&rows, &costs);
    rows.push(payables::Row {
        id: String::new(),
        account: account.to_owned(),
        currency: currency.to_owned(),
        kind: kind.to_owned(),
        amount: body["amount_minor"].as_i64(),
        period: body["billing_period"].as_str().map(str::to_owned),
        voids: target.clone(),
    });
    if payables::leaves_wire_range(account, &before, &payables::derive(&rows, &costs), &pool) {
        return Err(refused().into());
    }
    let row = tx.rows("INSERT INTO provisiond.provider_billing AS b(provider_account,currency,kind,amount_minor,provider_ref,billing_period,occurred_at,voids_row_id,operator_ref) VALUES($1,$2,$3,$4,$5,$6,$7::text::timestamptz,$8::text::uuid,$9) RETURNING b.id::text,provisiond.provider_billing_row(b)::text",&[&account,&currency,&kind,&body["amount_minor"].as_i64(),&body["provider_ref"].as_str(),&body["billing_period"].as_str(),&body["occurred_at"].as_str(),&target,&body["operator_ref"].as_str()]).await?;
    let id: String = row[0].get(0);
    Ok(Recorded {
        id,
        row: serde_json::from_str(&row[0].get::<_, String>(1))?,
        true_up,
    })
}

pub struct Read {
    pub currencies: Value,
    pub coverage: Value,
    /// The facts, with the `page` and `orders` the statement read beside them.
    pub facts: Value,
}

/// API-67: one read-only statement, so one snapshot. The derivation covers every row, and `rows`
/// limits only the page.
pub async fn read(
    store: &Store,
    account: &str,
    time: Option<&str>,
    id: Option<&str>,
    rows: i64,
    check_holdings: bool,
) -> Result<Read> {
    let sql = format!(
            "SELECT ({facts} || jsonb_build_object(
                'page',(SELECT COALESCE(jsonb_agg(jsonb_build_object('row',provisiond.provider_billing_row(b),
                        'time',b.created_at::text,'id',b.id) ORDER BY b.created_at DESC,b.id),'[]')
                    FROM (SELECT * FROM provisiond.provider_billing b WHERE provider_account=$1
                          AND ($2::text IS NULL OR created_at<$2::text::timestamptz
                               OR (created_at=$2::text::timestamptz AND id::text>$3))
                          ORDER BY created_at DESC,id LIMIT $4) b),
                'orders',(SELECT COALESCE(jsonb_agg(body ORDER BY operation_id::text COLLATE \"C\"),'[]')
                    FROM provisiond.pay_first_billing_orders WHERE provider_account=$1)))::text",
            facts = payables::FACTS
        );
    let facts = store.value(&sql, &[&account, &time, &id, &rows]).await?;
    let (recorded, costs) = payables::facts(&facts)?;
    let held = check_holdings
        .then(|| facts["holdings"]["held_sats"].as_i64())
        .flatten();
    let pool = payables::pool(&facts, held)?;
    let legs = payables::derive(&recorded, &costs);
    let (currencies, coverage) = payables::read(account, &legs, &pool)?;
    Ok(Read {
        currencies,
        coverage,
        facts,
    })
}
