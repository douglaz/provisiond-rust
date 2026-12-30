//! OVR-17, LDG-17/20/40/53, LDG-75: compare observed holdings with what they must
//! cover and keep one verdict, with the time of the check, for every gate that reads it.
use super::payables;
use crate::store::Transaction;
use anyhow::{Context, Result};
use serde_json::{Value, json};

/// The payables facts, as one SQL expression for the caller's statement.
pub(crate) use super::payables::FACTS;

/// One check. LDG-40: it counts if it used a pair of balances that no check before it used, and then its
/// time is that pair's: the store's clock before the first of the two was read, so before every row too.
/// A pair used before has the time already stored, so a check that keeps it moves nothing.
pub(crate) async fn check(tx: &mut Transaction, facts: &Value) -> Result<Option<Value>> {
    let Some(held) = facts["holdings"]["held_sats"].as_i64() else {
        // LDG-40: without both balances there is no counted check, and the stored verdict stays.
        return Ok(Some(
            json!({"name":"holdings_unavailable","subject":"deployment","details":{}}),
        ));
    };
    let (rows, costs) = payables::facts(facts)?;
    let pool = payables::pool(facts, Some(held))?;
    let check = payables::coverage(&payables::derive(&rows, &costs), &pool);
    // LDG-20/40: a shortfall is decisive even with omitted legs. Only a full
    // pass lifts the halt, and only while the same observation is current.
    let short = i128::from(held) < check.required_sats;
    // LDG-40/53: a payment is owed to its customer from its credit, and held only in a reading that
    // began after it. A shortfall that such payments explain is not computed yet: it starts nothing,
    // and the next reading, a second later, decides. A halt in force stays. A check that reached no
    // verdict does not count: it leaves the last one with its age.
    let credited = facts["credited_since"]
        .as_i64()
        .context("credits since the holdings were read")?;
    if short && !pool.halt && i128::from(held) + i128::from(credited) >= check.required_sats {
        return Ok(None);
    }
    // An incomplete check without a shortfall counts too. It only moves no verdict.
    let halt = short || (pool.halt && !check.complete);
    tx.rows(
        "UPDATE provisiond.funding_health SET solvency_halt=$1,
             solvency_checked_at=greatest(solvency_checked_at,$2::text::timestamptz)
         WHERE singleton AND ($1 OR NOT solvency_halt OR EXISTS (
             SELECT 1 FROM provisiond.current_holdings WHERE read_at=$2::text::timestamptz))",
        &[&halt, &facts["holdings"]["read_at"].as_str()],
    )
    .await?;
    if short {
        let shared: bool = tx
            .rows(
                "SELECT lightning_only FROM provisiond.holdings_observation WHERE singleton",
                &[],
            )
            .await?[0]
            .get(0);
        let mut details = json!({"required_sats":check.required_sats.to_string(),"omitted_currencies":check.omitted});
        if !shared {
            details["held_sats"] = json!(held);
        }
        return Ok(Some(
            json!({"name":"payables_headroom_shortfall","subject":"deployment","details":details}),
        ));
    }
    Ok(None)
}

/// LDG-40: the operator's sign that deposits and purchases are refused because no counted check is
/// within its greatest age. The halt itself is another condition.
pub(crate) async fn stale(tx: &mut Transaction, max_age_seconds: i64) -> Result<Option<Value>> {
    let rows = tx
        .rows(
            "SELECT provisiond.wire_time(f.solvency_checked_at)
             FROM provisiond.funding_health f, provisiond.solvency_verdict($1) v WHERE f.singleton AND v.stale",
            &[&max_age_seconds],
        )
        .await?;
    Ok(rows.first().map(|row| {
        json!({"name":"solvency_check_stale","subject":"deployment","details":{
            "checked_at":row.get::<_, Option<String>>(0),"max_age_seconds":max_age_seconds}})
    }))
}
