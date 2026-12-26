//! OVR-17, LDG-17/20/40/53, LDG-75: compare observed holdings with what they must
//! cover and keep one verdict for every gate that reads it.
use super::payables;
use crate::store::Transaction;
use anyhow::Result;
use serde_json::{Value, json};

/// The payables facts, as one SQL expression for the caller's statement.
pub(crate) use super::payables::FACTS;

pub(crate) async fn check(tx: &mut Transaction, facts: &Value) -> Result<Option<Value>> {
    let Some(held) = facts["holdings"]["held_sats"].as_i64() else {
        if facts["halt"] == false {
            tx.rows(
                "UPDATE provisiond.funding_health SET solvency_halt=true WHERE singleton",
                &[],
            )
            .await?;
        }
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
    if (short || check.complete) && pool.halt != short {
        tx.rows(
            "UPDATE provisiond.funding_health SET solvency_halt=$1 WHERE singleton
             AND ($1 OR EXISTS (SELECT 1 FROM provisiond.current_holdings
                                WHERE read_at=$2::text::timestamptz))",
            &[&short, &facts["holdings"]["read_at"].as_str()],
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
