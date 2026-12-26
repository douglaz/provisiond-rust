//! OVR-17, LDG-17/20/40, LDG-75: the solvency check. It compares the held satoshis with what they must
//! cover and keeps one verdict for every gate that reads it.
use super::payables;
use crate::store::Transaction;
use anyhow::Result;
use serde_json::{Value, json};

/// The payables facts, as one SQL expression for the caller's statement.
pub(crate) use super::payables::FACTS;

/// The shortfall's alarm condition, if `held` does not cover the requirement.
pub(crate) async fn check(tx: &mut Transaction, held: i64, facts: &Value) -> Result<Option<Value>> {
    let (rows, costs) = payables::facts(facts)?;
    let pool = payables::pool(facts, Some(held))?;
    let check = payables::coverage(&payables::derive(&rows, &costs), &pool);
    // LDG-20/40: one verdict for all API gates. A shortfall is
    // decisive even with omitted legs. Only a full pass lifts it.
    let short = i128::from(held) < check.required_sats;
    if (short || check.complete) && pool.halt != short {
        tx.rows(
            "UPDATE provisiond.funding_health SET solvency_halt=$1
                                 WHERE singleton RETURNING singleton",
            &[&short],
        )
        .await?;
    }
    if short {
        return Ok(Some(json!({"name":"payables_headroom_shortfall",
                                "subject":"deployment","details":{"held_sats":held,
                                "required_sats":check.required_sats.to_string(),
                                "omitted_currencies":check.omitted}})));
    }
    Ok(None)
}
