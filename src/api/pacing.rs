//! API-49, CNF-153: the pace of every response that describes an unfinished operation.
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::collections::BTreeMap;

/// API-50: the shortest pace, and the pace of a list with nothing unfinished in it.
const FLOOR_MS: i64 = 1000;
const CEILING_SECONDS: i64 = 60;

/// The next useful check of one operation, in whole seconds so that the header and the body say the
/// same. It follows the operation's kind, its state and what its provider account declares. It is
/// not an estimate of when the operation ends.
fn seconds(kind: &str, status: &str, account: &Value) -> i64 {
    let stated = |name: &str| account[name].as_i64().filter(|n| *n > 0);
    let call = stated("call_seconds").unwrap_or(1);
    // A create buys and delivers, a delete is one request.
    let (step, bound) = match kind {
        "delete_machine" => (1, stated("delete_seconds").unwrap_or(call)),
        _ => (2, stated("delivery_seconds").unwrap_or(call)),
    };
    let pace = match status {
        // Waiting for a worker.
        "queued" => step,
        "running" => 2 * step + bound / 30,
        // The engine reads the provider again after the visibility window and the resolution cadence.
        _ => {
            3 * step
                + stated("visibility_seconds").unwrap_or(0)
                + stated("resolution_seconds").unwrap_or(0)
        }
    };
    pace.min(CEILING_SECONDS)
}

/// Paces the operation `body` describes, or each operation of a list and the list by its earliest.
/// STO-10, CNF-58: every operation a caller is shown passes here, and a stored status that is not one
/// of the five is an error, not an answer.
pub(super) fn pace(body: &mut Value, accounts: &BTreeMap<String, Value>) -> Result<()> {
    let one = |operation: &mut Value| -> Result<Option<i64>> {
        let Some(terminal) = operation["terminal"].as_bool() else {
            return Ok(None);
        };
        let status = operation["status"].as_str().unwrap_or("");
        ensure!(
            super::STATUSES.contains(&status),
            "unrecognized status of operation {}",
            operation["id"]
        );
        if terminal {
            return Ok(None);
        }
        let account = operation["provider_account"].as_str().unwrap_or("");
        let account = accounts.get(account).unwrap_or(&Value::Null);
        let kind = operation["kind"].as_str().unwrap_or("");
        let ms = seconds(kind, status, account) * 1000;
        operation["poll_after_ms"] = json!(ms);
        Ok(Some(ms))
    };
    if let Some(operations) = body.get_mut("operations").and_then(Value::as_array_mut) {
        let paces = operations.iter_mut().map(one);
        let earliest = paces
            .collect::<Result<Vec<_>>>()?
            .into_iter()
            .flatten()
            .min();
        body["poll_after_ms"] = json!(earliest.unwrap_or(FLOOR_MS));
    } else if body.is_object() {
        one(body)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// CNF-153: with one account's declaration, no two kinds share a pace in one state and no two
    /// states share one for a kind.
    #[test]
    fn the_pace_follows_the_kind_the_state_and_the_account() {
        let quick = json!({"call_seconds":1,"visibility_seconds":1,"resolution_seconds":1});
        let slow = json!({"call_seconds":5,"visibility_seconds":5,"resolution_seconds":5,
            "delivery_seconds":600,"delete_seconds":90});
        let paces = |account: &Value| {
            ["create_machine", "delete_machine"].map(|kind| {
                ["queued", "running", "needs_reconciliation"]
                    .map(|status| seconds(kind, status, account))
            })
        };
        assert_eq!(paces(&quick), [[2, 4, 8], [1, 2, 5]]);
        assert_eq!(paces(&slow), [[2, 24, 16], [1, 5, 13]]);
        let vast = json!({"delivery_seconds":1_000_000});
        assert_eq!(seconds("create_machine", "running", &vast), CEILING_SECONDS);
    }

    /// API-49: a list is paced by its earliest operation; a finished one and an error have no pace.
    #[test]
    fn a_response_without_an_unfinished_operation_is_not_paced() {
        let view = |kind: &str, status: &str, terminal: bool| json!({"kind":kind,"status":status,"terminal":terminal});
        let paced = |mut body: Value| pace(&mut body, &BTreeMap::new()).map(|()| body);
        let done = view("create_machine", "succeeded", true);
        assert_eq!(paced(done.clone()).unwrap(), done);
        for body in [
            json!({"error":{"kind":"conflict"}}),
            json!({"status":"pending"}),
            json!([1]),
        ] {
            assert_eq!(paced(body.clone()).unwrap(), body);
        }
        let open = view("create_machine", "queued", false);
        let list =
            paced(json!({"operations":[done, open, view("delete_machine", "running", false)]}))
                .unwrap();
        assert_eq!(list["poll_after_ms"], 2000);
        assert_eq!(list["operations"][1]["poll_after_ms"], 2000);
        assert_eq!(list["operations"][0].get("poll_after_ms"), None);
        let empty = paced(json!({"operations":[]})).unwrap();
        assert_eq!(empty["poll_after_ms"], FLOOR_MS);
        // STO-10, CNF-58: whatever the view says about its end.
        for terminal in [true, false] {
            let odd = view("create_machine", "paused", terminal);
            assert!(paced(json!({"operations":[odd]})).is_err() && paced(odd).is_err());
        }
    }
}
