//! PRV-51: operation step evidence and the write-once invoice request licence.
use super::CLOCK_MARGIN;
use crate::store::Transaction;
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};
use std::collections::BTreeMap;

pub(in crate::engine) enum PayFirstResolution<'a> {
    Observed {
        read: Value,
        observed_at: DateTime<Utc>,
    },
    Released(i64, &'a Value),
}

/// PRV-51 steps 6 and 7: only the operator chooses the outcome. The payer's
/// record remains the operator's external check and is referenced by operator_ref.
/// OPS-33: a retained provisioning match bars paid absence even past the delivery bound.
pub(in crate::engine) fn check_resolution<'a>(
    history: &'a Value,
    verb: &str,
    external: &Value,
) -> Result<PayFirstResolution<'a>> {
    use PayFirstResolution::*;
    let evidence = &history["resolution_read"];
    let refuse = || crate::wire::Error::conflict(crate::wire::Reason::State);
    if history["order_identifier_conflict"] == true {
        return Err(refuse().into());
    }
    let paid = evidence["paid_seen"] == true || history["payment"]["status"] == "paid";
    let paid_msat = paid_msat(history);
    let delivery = paid_delivery(history);
    let expiry = &history["unpaid_expiry_read"];
    let unpaid_expired = expiry["all_unpaid_expired"] == true;
    match verb {
        "observed" => {
            let (read, observed_at) = delivery
                .filter(|(read, _)| *external == read["machine"]["external_id"])
                .ok_or_else(refuse)?;
            Ok(Observed { read, observed_at })
        }
        "absent" if !paid && delivery.is_none() && unpaid_expired => Ok(Released(0, expiry)),
        "absent"
            if paid
                && delivery.is_none()
                && evidence["delivery_bound_elapsed"] == true
                && evidence["matched_in_progress"] != true =>
        {
            Ok(Released(paid_msat.ok_or_else(refuse)?, evidence))
        }
        "abandoned" if delivery.is_none() => {
            if paid {
                return Ok(Released(paid_msat.ok_or_else(refuse)?, evidence));
            }
            // LDG-39/67: only a confirmed payment is an operator cost. An invoice whose
            // settlement is unknown stays an exposure until later evidence values it.
            Ok(Released(0, if unpaid_expired { expiry } else { evidence }))
        }
        _ => Err(refuse().into()),
    }
}

/// PRV-51: the last recorded expiry of the order's own invoice, over the invoice itself and every
/// provider read. `None` where no invoice was recorded, or where a read lists another one.
fn sole_invoice_end(history: &Value, reads: &[Value]) -> Option<DateTime<Utc>> {
    let invoice = &history["invoice"];
    let hash = invoice["decoded"]["payment_hash"].as_str()?;
    let mut end = instant(&invoice["decoded"]["expires_at"])?;
    if !invoice["provider_payment_id"].is_null() && invoice["provider_payment_id"] != hash {
        return None;
    }
    for (listed, expiry) in reads.iter().flat_map(listed_expiries) {
        if listed != hash {
            return None;
        }
        end = end.max(expiry.unwrap_or(end));
    }
    Some(end)
}

/// PRV-51, an unpaid order the provider removed: the operator's reading of the paying node takes the
/// place of the provider's. Every condition is needed, and one that is not met refuses (WIR-35).
pub(in crate::engine) fn check_payer_evidence<'a>(
    history: &'a Value,
    reads: &[Value],
    payer: &Value,
    now: DateTime<Utc>,
) -> Result<PayFirstResolution<'a>> {
    let read = &history["resolution_read"];
    let unpaid = read["paid_seen"] != true
        && history["payment"]["status"] != "paid"
        && !reads
            .iter()
            .any(|read| read["paid_seen"] == true || read["status"] == "paid")
        && paid_delivery(history).is_none();
    let met = || {
        let past = sole_invoice_end(history, reads)? + CLOCK_MARGIN;
        let read_at = instant(&payer["read_at"])?;
        Some(
            history["order_identifier_conflict"] != true
                && unpaid
                && payer["payment_hash"] == history["invoice"]["decoded"]["payment_hash"]
                && read_at > past
                && read_at <= now
                && instant(&payer["no_authorization_since"])? <= read_at
                && matches!(payer["payment"].as_str(), Some("none" | "failed"))
                && instant(&read["order_removed"]["read_at"])? > past,
        )
    };
    if met() != Some(true) {
        return Err(crate::wire::Error::conflict(crate::wire::Reason::State).into());
    }
    Ok(PayFirstResolution::Released(0, read))
}

/// PRV-51/LDG-39: the confirmed paid amount. A partial page can prove payment of
/// the recorded invoice by its hash even when it cannot establish the page total.
pub(in crate::engine) fn paid_msat(history: &Value) -> Option<i64> {
    let evidence = &history["resolution_read"];
    evidence["paid_msat"]
        .as_i64()
        .or_else(|| {
            (history["payment"]["status"] == "paid")
                .then(|| history["payment"]["amount_msat"].as_i64())
                .flatten()
        })
        .or_else(|| {
            (evidence["recorded_invoice_paid"] == true || evidence["recorded_payment_seen"] == true)
                .then(|| history["invoice"]["decoded"]["amount_msat"].as_i64())
                .flatten()
        })
}

fn instant(value: &Value) -> Option<DateTime<Utc>> {
    Some(
        DateTime::parse_from_rfc3339(value.as_str()?)
            .ok()?
            .with_timezone(&Utc),
    )
}

fn order_identifiers(order: &Value) -> Option<(&str, &str)> {
    Some((order["vm_id"].as_str()?, order["subscription_id"].as_str()?))
}

// PRV-51: use the original observation and expiry even after a failed refresh or restart.
fn paid_delivery(history: &Value) -> Option<(Value, DateTime<Utc>)> {
    let (vm, subscription) = order_identifiers(&history["order"])?;
    let delivered_at = |machine: &Value, read_at: &Value| {
        let at = instant(read_at)?;
        (machine["external_id"] == vm
            && machine["subscription_id"].as_u64()?.to_string() == subscription
            && instant(&machine["expires"])? > at)
            .then_some(at)
    };
    let read = &history["delivery_read"];
    if let Some(at) = delivered_at(&read["machine"], &read["observed_at"])
        .filter(|_| read["recorded_invoice_paid"] == true || read["recorded_payment_seen"] == true)
    {
        return Some((read.clone(), at));
    }
    let payment = &history["payment"];
    let hash = history["invoice"]["decoded"]["payment_hash"].as_str()?;
    let delivery = &history["delivery"];
    if payment["status"] != "paid"
        || payment["payment_hash"] != hash
        || delivery["status"] != "delivered"
    {
        return None;
    }
    let at = delivered_at(&delivery["machine"], &delivery["read_at"])?;
    Some((
        json!({"recorded_invoice_paid":true,"payment":payment,
        "machine":delivery["machine"],"observed_at":at}),
        at,
    ))
}

fn listed_expiries(read: &Value) -> impl Iterator<Item = (&str, Option<DateTime<Utc>>)> {
    read["payment_hashes"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|id| {
            let hash = id.as_str()?;
            Some((hash, instant(&read["invoice_expiries"][hash])))
        })
}

// PRV-51 step 6: a visible new hash or expiry survives later missing reads.
fn unpaid_expiry_proof(reads: &[Value]) -> Option<&Value> {
    let mut observed = BTreeMap::new();
    let mut proof: Option<&Value> = None;
    for read in reads {
        if read["paid_seen"] == true || read["status"] == "paid" {
            return None;
        }
        for (hash, expiry) in listed_expiries(read) {
            let bound = observed.entry(hash).or_insert(None);
            *bound = (*bound).max(expiry);
        }
        let covers = |candidate: &Value| {
            let Some(started) = instant(&candidate["read_at"]) else {
                return false;
            };
            let listed: BTreeMap<_, _> = listed_expiries(candidate).collect();
            (!listed.is_empty() || candidate["invoice_requested"] == false)
                && observed.iter().all(|(hash, bound)| {
                    listed.contains_key(hash) && bound.is_some_and(|end| started > end)
                })
        };
        if proof.is_some_and(|prior| !covers(prior)) {
            proof = None;
        }
        if read["all_unpaid_expired"] == true && covers(read) {
            proof = Some(read);
        }
    }
    proof
}

/// LDG-39: the orders whose payment the passes still look for. An order that an operator ended on the
/// paying node's record is no open exposure, but a payment that the provider shows after all is still
/// the operator's cost. It is read for as long as its operation row is retained.
const TRACKED: &str = "SELECT operation_id,provider_account FROM provisiond.pay_first_open_exposures
    UNION SELECT p.operation_id,p.provider_account FROM provisiond.pay_first_orders p
        JOIN provisiond.operations o ON o.id=p.operation_id
        JOIN provisiond.pay_first_steps s ON s.operation_id=p.operation_id AND s.step='payer_evidence'
        WHERE o.status='failed'
          AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_order_costs c WHERE c.operation_id=p.operation_id)";

impl Transaction {
    /// OPS-32/DOM-19/PRV-51: cache the reading under tenant serialization.
    pub(in crate::engine) async fn record_pay_first_observation(
        &mut self,
        machine: &str,
        evidence: &Value,
        at: &DateTime<Utc>,
    ) -> Result<()> {
        self.rows(
            "UPDATE provisiond.machines SET
                metadata=metadata||jsonb_build_object('provider_observation',$2::text::jsonb),
                state_observed_at=$3::text::timestamptz
             WHERE id=$1::text::uuid AND state='cancellation_scheduled' AND meter_stopped_at IS NULL
               AND (state_observed_at IS NULL OR state_observed_at<=$3::text::timestamptz)
             RETURNING id",
            &[&machine, &evidence.to_string(), &at.to_rfc3339()],
        )
        .await?;
        Ok(())
    }

    pub(in crate::engine) async fn pay_first_step(
        &mut self,
        id: &str,
        claim_number: Option<i64>,
        step: &str,
        outcome: &Value,
    ) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "pay-first step requires generation fence"
        );
        let running = self
            .rows(
                "SELECT id FROM provisiond.operations WHERE id=$1::text::uuid AND (
                    (status='running' AND claim_number=$2::bigint AND
                         ((kind='create' AND about_to_order_at IS NOT NULL) OR
                          (kind='delete' AND write_started_at IS NOT NULL)))
                    OR ($2::bigint IS NULL AND kind='delete' AND status='needs_reconciliation'
                         AND resolution IS NULL)
                 ) FOR UPDATE",
                &[&id, &claim_number],
            )
            .await?;
        if running.is_empty() {
            return Ok(false);
        }
        // STO-61/STO-37: the order's attribution outlives its operation row.
        self.rows(
            "INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
             SELECT id,tenant_id,provider_account,
                    request_summary->'offer'->'accepted_terms'->'offer'->>'currency'
             FROM provisiond.operations
             WHERE id=$1::text::uuid AND kind='create' AND provider_account IS NOT NULL
             ON CONFLICT DO NOTHING RETURNING operation_id",
            &[&id],
        )
        .await?;
        let content = outcome.to_string();
        self.rows(
            "INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
             SELECT $1::text::uuid,$2,$3::text::jsonb
             WHERE ($2 NOT IN ('payment_listing','delivery_in_progress','resolution_read') OR $3::text::jsonb IS DISTINCT FROM
                    (SELECT outcome FROM provisiond.pay_first_steps WHERE operation_id=$1::text::uuid
                     AND step=$2 ORDER BY sequence DESC LIMIT 1))
             ON CONFLICT DO NOTHING RETURNING sequence",
            &[&id, &step, &content],
        )
        .await?;
        // OPS-49 transaction repeats retain the same content, including the unique
        // invocation ID on the request mark. A second invocation cannot reuse it.
        let recorded = self
            .rows(
                "SELECT outcome=$3::text::jsonb FROM provisiond.pay_first_steps
             WHERE operation_id=$1::text::uuid AND step=$2 ORDER BY sequence DESC LIMIT 1",
                &[&id, &step, &content],
            )
            .await?
            .first()
            .is_some_and(|row| row.get(0));
        // PRV-9 (ADR-0056): the create's row binds its key registration by the provider's
        // identifier; the step record outlives the row and binds nothing once it is pruned.
        if recorded
            && step == "ssh_key"
            && let (Some(claim), Some(registration)) = (
                claim_number,
                crate::engine::keys::registration_id(&outcome["id"]),
            )
        {
            ensure!(
                self.record_temporary_key(id, claim, &registration).await?,
                "pay-first key binding requires the running create claim"
            );
        }
        if recorded && step == "invoice" && outcome["status"] != "unavailable" {
            // PRV-51/OVR-21: commit the decoded invoice and its serialized
            // payable verdict together, including a durable refusal.
            let rows = self
                .rows(
                    "SELECT provisiond.record_pay_first_decision($1::text::uuid)",
                    &[&id],
                )
                .await?;
            return Ok(rows[0].get(0));
        }
        Ok(recorded)
    }

    pub(in crate::engine) async fn pay_first_history(&mut self, id: &str) -> Result<Value> {
        // OPS-13: a failed order step write can leave its projected reply in the operation error.
        let rows = self
            .rows(
                "SELECT COALESCE(jsonb_object_agg(evidence_key,outcome-'encoded_invoice'),'{}')::text,
                       (SELECT (error#>'{details,order}')::text FROM provisiond.operations
                        WHERE id=$1::text::uuid AND kind='create')
             FROM (SELECT DISTINCT ON(evidence_key) evidence_key,outcome
                   FROM provisiond.pay_first_steps s
                   CROSS JOIN LATERAL (VALUES (s.step),
                       (CASE WHEN s.step='resolution_read' AND jsonb_typeof(s.outcome->'machine')='object'
                              AND (s.outcome->>'recorded_invoice_paid'='true'
                                   OR s.outcome->>'recorded_payment_seen'='true')
                             THEN 'delivery_read' END)
                   ) AS evidence(evidence_key)
                   WHERE operation_id=$1::text::uuid AND evidence_key IS NOT NULL
                   ORDER BY evidence_key,
                       CASE WHEN evidence_key='delivery_read' AND s.outcome->>'recorded_invoice_paid'='true'
                            THEN 1 ELSE 0 END DESC,
                       sequence DESC) latest",
                &[&id],
            )
            .await?;
        let mut history: Value = serde_json::from_str(&rows[0].get::<_, String>(0))?;
        if let Some(reply) = rows[0].get::<_, Option<String>>(1) {
            let reply = serde_json::from_str(&reply)?;
            match (
                order_identifiers(&history["order"]),
                order_identifiers(&reply),
            ) {
                (None, Some(_)) => history["order"] = reply,
                (Some(stored), Some(returned)) if stored != returned => {
                    // OPS-13/PRV-51: retain both records in the store and use neither as proof.
                    history["order"] = Value::Null;
                    history["order_identifier_conflict"] = Value::Bool(true);
                }
                _ => {}
            }
        }
        Ok(history)
    }

    pub(in crate::engine) async fn pay_first_expiry_proof(&mut self, id: &str) -> Result<Value> {
        let reads = self.pay_first_payment_reads(id).await?;
        Ok(unpaid_expiry_proof(&reads).cloned().unwrap_or(Value::Null))
    }

    pub(in crate::engine) async fn pay_first_payment_reads(
        &mut self,
        id: &str,
    ) -> Result<Vec<Value>> {
        let reads = self
            .rows(
                "SELECT outcome::text FROM provisiond.pay_first_steps
             WHERE operation_id=$1::text::uuid AND step IN ('payment_listing','payment','resolution_read')
               AND outcome ? 'payment_hashes' ORDER BY sequence",
                &[&id],
            )
            .await?
            .iter()
            .map(|row| serde_json::from_str(&row.get::<_, String>(0)))
            .collect::<serde_json::Result<Vec<Value>>>()?;
        Ok(reads)
    }

    pub(in crate::engine) async fn record_pay_first_resolution_read(
        &mut self,
        id: &str,
        outcome: &Value,
    ) -> Result<()> {
        ensure!(
            self.engine_fenced,
            "pay-first read requires generation fence"
        );
        let pending = self
            .rows(
                "SELECT id FROM provisiond.operations WHERE id=$1::text::uuid
             AND status='needs_reconciliation' AND resolution IS NULL FOR UPDATE",
                &[&id],
            )
            .await?;
        // LDG-39: a settled or retired order keeps taking payment evidence while exposed.
        let exposed = if pending.is_empty() {
            self.rows(
                &format!(
                    "SELECT provider_account FROM ({TRACKED}) e WHERE operation_id=$1::text::uuid"
                ),
                &[&id],
            )
            .await?
            .first()
            .map(|row| row.get::<_, String>(0))
        } else {
            None
        };
        if !pending.is_empty() || exposed.is_some() {
            let mut outcome = outcome.clone();
            // PRV-51: persist the transition when an otherwise identical list is first
            // read after a previously known expiry, even if the displayed expiry shrank.
            if outcome["all_unpaid_expired"] == true {
                let mut reads = self.pay_first_payment_reads(id).await?;
                reads.push(outcome.clone());
                outcome["all_unpaid_expired"] = json!(unpaid_expiry_proof(&reads) == reads.last());
            }
            if outcome["order_removed"].is_object() {
                outcome["order_removed"] = self.kept_order_removal(id, &outcome).await?;
            }
            self.rows(
                "INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                 SELECT $1::text::uuid,'resolution_read',$2::text::jsonb
                 WHERE ($2::text::jsonb-'observed_at'-'read_at') IS DISTINCT FROM
                   (SELECT outcome-'observed_at'-'read_at' FROM provisiond.pay_first_steps
                    WHERE operation_id=$1::text::uuid AND step='resolution_read'
                    ORDER BY sequence DESC LIMIT 1) RETURNING sequence",
                &[&id, &outcome.to_string()],
            )
            .await?;
        }
        if let Some(account) = exposed {
            self.settle_pay_first_exposure(id, &account).await?;
        }
        Ok(())
    }

    /// PRV-51: the first reads that qualify stand, so a repeat adds no row. A read made inside the
    /// clock margin or inside PRV-36's window is no evidence of absence.
    async fn kept_order_removal(&mut self, id: &str, outcome: &Value) -> Result<Value> {
        let history = self.pay_first_history(id).await?;
        let kept = &history["resolution_read"]["order_removed"];
        if kept.is_object() {
            return Ok(kept.clone());
        }
        let candidate = &outcome["order_removed"];
        let reads = self.pay_first_payment_reads(id).await?;
        let late = instant(&candidate["read_at"])
            .zip(sole_invoice_end(&history, &reads))
            .is_some_and(|(read, end)| read - end > CLOCK_MARGIN);
        let past = late
            && self
                .create_past_window(id, candidate["read_at"].as_str().context("read time")?)
                .await?;
        Ok(if past { candidate.clone() } else { Value::Null })
    }

    /// PRV-51: the restricted record of the operator's evidence, with who decided and when. The
    /// invoice can no longer be paid, so its exposure ends without a cost (LDG-39).
    pub(in crate::engine) async fn record_payer_evidence(
        &mut self,
        id: &str,
        payer: &Value,
        operator: &str,
        operator_ref: &Value,
        decided_at: &DateTime<Utc>,
    ) -> Result<()> {
        let decision = json!({"evidence":payer,"operator":operator,"operator_ref":operator_ref,
            "decided_at":decided_at});
        let closed = json!({"reason":"payer_evidence"});
        for (step, outcome) in [("payer_evidence", decision), ("exposure_closed", closed)] {
            self.rows(
                "INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                 VALUES($1::text::uuid,$2,$3::text::jsonb) RETURNING sequence",
                &[&id, &step, &outcome.to_string()],
            )
            .await?;
        }
        Ok(())
    }

    /// LDG-39: close the exposures retained evidence already settles. List the rest
    /// with whether their account can be read.
    pub(in crate::engine) async fn pay_first_exposures(
        &mut self,
    ) -> Result<Vec<(String, String, bool)>> {
        let rows = self
            .rows(
                &format!("SELECT e.operation_id::text,e.provider_account,COALESCE(s.status NOT IN ('credentials_rejected','terminated'),false)
                 FROM ({TRACKED}) e
                 LEFT JOIN provisiond.provider_account_status s ON s.provider_account=e.provider_account
                 ORDER BY e.operation_id"),
                &[],
            )
            .await?;
        let mut open = Vec::new();
        for row in rows {
            let (id, account): (String, String) = (row.get(0), row.get(1));
            if !self.settle_pay_first_exposure(&id, &account).await? {
                open.push((id, account, row.get(2)));
            }
        }
        Ok(open)
    }

    /// LDG-39/75: payment evidence after resolution records this order's cost once.
    /// Unpaid expiry ends the exposure with none.
    async fn settle_pay_first_exposure(&mut self, id: &str, account: &str) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "pay-first exposure requires generation fence"
        );
        let history = self.pay_first_history(id).await?;
        if history["order_identifier_conflict"] == true {
            return Ok(false);
        }
        let reason = if let Some(msat) = paid_msat(&history) {
            let booked = "SELECT 1 FROM provisiond.pay_first_order_costs
                          WHERE operation_id=$1::text::uuid LIMIT 1";
            if self.rows(booked, &[&id]).await?.is_empty() {
                self.pay_first_deficiency(id, account, msat, None).await?;
                // LDG-39: a missing native valuation leaves the paid exposure open.
                if self.rows(booked, &[&id]).await?.is_empty() {
                    return Ok(false);
                }
            }
            "paid"
        } else if !self.pay_first_expiry_proof(id).await?.is_null() {
            "unpaid_expired"
        } else {
            return Ok(false);
        };
        self.rows(
            "INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
             VALUES($1::text::uuid,'exposure_closed',jsonb_build_object('reason',$2::text))
             ON CONFLICT DO NOTHING RETURNING sequence",
            &[&id, &reason],
        )
        .await?;
        Ok(true)
    }

    /// LDG-39/66: record a pay-first loss in the offer's native unit from the STO-61
    /// basis, each component once per provider account and invoice hash.
    pub(in crate::engine) async fn pay_first_deficiency(
        &mut self,
        id: &str,
        account: &str,
        msat: i64,
        machine: Option<&str>,
    ) -> Result<()> {
        if msat <= 0 {
            return Ok(());
        }
        let history = self.pay_first_history(id).await?;
        let mut basis = history["invoice_requested"]["basis"].clone();
        if basis.is_null() {
            // A create recorded before the STO-61 basis keeps the BTC unit identity.
            let currency = self
                .rows(
                    "SELECT native_currency FROM provisiond.pay_first_orders
                     WHERE operation_id=$1::text::uuid",
                    &[&id],
                )
                .await?
                .first()
                .and_then(|row| row.get::<_, Option<String>>(0));
            if currency.as_deref() == Some("BTC") {
                basis = json!({"currency":"BTC","period_minor":0,"setup_minor":0,
                    "rate_num":100,"rate_den":1});
            }
        }
        // A lost invoice reply leaves no recorded hash; the operation then names the loss.
        let hash = history["invoice"]["decoded"]["payment_hash"]
            .as_str()
            .unwrap_or(id);
        // Without the accepted rational the resolution evidence keeps the payment.
        let Some(components) = crate::pricing::pay_first_loss(msat, &basis) else {
            return Ok(());
        };
        // LDG-39: the first positive split for this account and invoice stands through
        // every later replay, whatever that evidence would now apportion.
        let key = |cause: &str| format!("{cause}:{account}:{hash}");
        let recorded = self
            .rows(
                "SELECT 1 FROM provisiond.operator_deficiencies
                 WHERE provider_account=$1 AND idempotency_key IN ($2,$3) LIMIT 1",
                &[
                    &account,
                    &key("unrecoverable_setup_fee"),
                    &key("unrecoverable_first_unit"),
                ],
            )
            .await?;
        if !recorded.is_empty() {
            return Ok(());
        }
        let (rate_num, rate_den) = if basis["currency"] == "BTC" {
            (1, 1000)
        } else {
            (
                basis["rate_num"].as_i64().context("rate")?,
                basis["rate_den"].as_i64().context("rate")?,
            )
        };
        for (cause, native) in [
            ("unrecoverable_setup_fee", components[0]),
            ("unrecoverable_first_unit", components[1]),
        ] {
            if native > 0 {
                self.rows(
                    "INSERT INTO provisiond.operator_deficiencies
                        (provider_account,machine_id,subject_kind,subject_id,operation_id,cause,
                         absorbed_seconds,native_minor,currency,rate_num,rate_den,idempotency_key)
                     VALUES($1,$2::text::uuid,CASE WHEN $2 IS NULL THEN 'operation' ELSE 'machine' END,
                            COALESCE($2,$3)::uuid,$3::text::uuid,$4,0,$5::bigint,$6,$7,$8,$9)
                     ON CONFLICT(idempotency_key) DO NOTHING RETURNING id",
                    &[&account, &machine, &id, &cause, &native,
                      &basis["currency"].as_str(), &rate_num, &rate_den,
                      &key(cause)],
                )
                .await?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    // PayFirst.unsettleable: a read at the expiry is still too early.
    #[test]
    fn pay_first_mirror_requires_a_read_strictly_after_expiry() {
        for (read_at, admitted) in [
            ("2027-01-01T00:00:00Z", false),
            ("2027-01-01T00:00:01Z", true),
        ] {
            let reads = [
                json!({"all_unpaid_expired":true,"read_at":read_at,"payment_hashes":["a"],
                "invoice_expiries":{"a":"2027-01-01T00:00:00Z"}}),
            ];
            let proof = unpaid_expiry_proof(&reads).cloned();
            let history = json!({"unpaid_expiry_read":proof});
            assert_eq!(
                check_resolution(&history, "absent", &Value::Null).is_ok(),
                admitted
            );
        }
    }

    #[test]
    fn prv51_resolution_requires_the_paid_record_or_post_expiry_absence() {
        let mut history = json!({
            "invoice":{"decoded":{"amount_msat":99123}},
            "payable":{"status":"payable"},
            "resolution_read":{"recorded_invoice_paid":false,"all_unpaid_expired":false,
                "observed_at":"2026-12-13T17:00:00Z"}
        });
        assert!(check_resolution(&history, "observed", &json!("7")).is_err());
        assert!(check_resolution(&history, "absent", &Value::Null).is_err());
        assert!(
            matches!(
                check_resolution(&history, "abandoned", &Value::Null),
                Ok(PayFirstResolution::Released(0, read)) if read == &history["resolution_read"]
            ),
            "LDG-39/67: an unpaid abandonment is no operator cost, even while still payable"
        );
        history["unpaid_expiry_read"] = json!({"all_unpaid_expired":true});
        for verb in ["absent", "abandoned"] {
            assert!(
                matches!(
                    check_resolution(&history, verb, &Value::Null),
                    Ok(PayFirstResolution::Released(0, read)) if read == &history["unpaid_expiry_read"]
                ),
                "retained unpaid expiry licenses {verb} after the listing disappears"
            );
        }
        history["unpaid_expiry_read"] = Value::Null;
        history["resolution_read"]["paid_seen"] = json!(true);
        history["resolution_read"]["paid_msat"] = json!(99123);
        history["resolution_read"]["machine"] = Value::Null;
        assert!(check_resolution(&history, "absent", &Value::Null).is_err());
        assert!(matches!(
            check_resolution(&history, "abandoned", &Value::Null).unwrap(),
            PayFirstResolution::Released(99123, _)
        ));
        history["resolution_read"]["delivery_bound_elapsed"] = json!(true);
        history["resolution_read"]["matched_in_progress"] = json!(true);
        assert!(
            check_resolution(&history, "absent", &Value::Null).is_err(),
            "OPS-33 protects a provisioning match past the delivery bound"
        );
        history["resolution_read"]["matched_in_progress"] = json!(false);
        assert!(matches!(
            check_resolution(&history, "absent", &Value::Null).unwrap(),
            PayFirstResolution::Released(99123, _)
        ));
        assert!(check_resolution(&history, "observed", &json!("7")).is_err());
        history["order"] = json!({"vm_id":"7","subscription_id":"3"});
        history["delivery_read"] = json!({"recorded_invoice_paid":true,
            "observed_at":"2026-12-13T17:00:00Z", "machine":{
                "external_id":"7","subscription_id":3,"expires":"2999-01-01T00:00:00Z"}});
        assert!(check_resolution(&history, "observed", &json!("8")).is_err());
        assert!(matches!(
            check_resolution(&history, "observed", &json!("7")).unwrap(),
            PayFirstResolution::Observed { .. }
        ));
    }

    /// PRV-51, an unpaid order the provider removed: each condition alone refuses.
    #[test]
    fn prv51_payer_evidence_needs_every_condition() {
        let history = json!({
            "invoice":{"provider_payment_id":"a","decoded":{"payment_hash":"a","expires_at":"2027-01-01T00:00:00Z"}},
            "resolution_read":{"order_removed":{"read_at":"2027-01-01T01:05:01Z"}}
        });
        let listed = |hash: &str, paid: bool| json!({"paid_seen":paid,"payment_hashes":[hash],"invoice_expiries":{hash:"2027-01-01T01:00:00Z"}});
        let payer = json!({"payment_hash":"a","payment":"none",
            "no_authorization_since":"2027-01-01T01:05:01Z","read_at":"2027-01-01T01:05:01Z"});
        let now = instant(&json!("2027-01-01T01:05:01Z")).unwrap();
        let met = |history: &Value, reads: &[Value], payer: &Value, now| {
            check_payer_evidence(history, reads, payer, now).is_ok()
        };
        let reads = [listed("a", false)];
        assert!(met(&history, &reads, &payer, now));
        assert!(!met(&history, &[listed("a", true)], &payer, now));
        assert!(!met(
            &history,
            &[reads[0].clone(), listed("b", false)],
            &payer,
            now
        ));
        assert!(!met(
            &history,
            &reads,
            &payer,
            now - chrono::TimeDelta::seconds(1)
        ));
        for (member, value) in [
            ("payment_hash", "b"),
            ("payment", "succeeded"),
            ("payment", "in_flight"),
            ("payment", "unknown"),
            // The provider moved the invoice's end by an hour, and this reading is at the margin.
            ("read_at", "2027-01-01T01:05:00Z"),
            ("no_authorization_since", "2027-01-01T01:05:02Z"),
        ] {
            let mut payer = payer.clone();
            payer[member] = json!(value);
            assert!(!met(&history, &reads, &payer, now), "{member} {value}");
        }
        for (pointer, value) in [
            (
                "/resolution_read/order_removed/read_at",
                json!("2027-01-01T01:05:00Z"),
            ),
            ("/resolution_read/order_removed", Value::Null),
            ("/invoice/provider_payment_id", json!("b")),
            ("/invoice/decoded", Value::Null),
        ] {
            let mut history = history.clone();
            *history.pointer_mut(pointer).unwrap() = value;
            assert!(!met(&history, &reads, &payer, now), "{pointer}");
        }
    }

    #[test]
    fn prv51_recorded_delivery_resolves_observed_after_expiry() {
        let mut history = json!({
            "order":{"vm_id":"7","subscription_id":"3"},
            "invoice":{"decoded":{"payment_hash":"paid-hash"}},
            "payment":{"status":"paid","payment_hash":"paid-hash","amount_msat":99123},
            "delivery":{"status":"delivered","read_at":"2025-01-01T00:00:00Z",
                "machine":{"external_id":"7","subscription_id":3,"expires":"2025-02-01T00:00:00Z"}}
        });
        for after_refresh in [false, true] {
            if after_refresh {
                history["delivery_read"] = json!({"recorded_payment_seen":true,
                    "machine":history["delivery"]["machine"],"observed_at":history["delivery"]["read_at"]});
                history["delivery"] = Value::Null;
                history["resolution_read"] =
                    json!({"paid_seen":true,"delivery_bound_elapsed":true});
            }
            let PayFirstResolution::Observed { read, observed_at } =
                check_resolution(&history, "observed", &json!("7"))
                    .expect("retained delivery should settle observed after expiry")
            else {
                panic!("expected observed");
            };
            assert_eq!(read["machine"]["expires"], "2025-02-01T00:00:00Z");
            assert_eq!(json!(observed_at), "2025-01-01T00:00:00Z");
            for verb in ["abandoned", "absent"] {
                assert!(check_resolution(&history, verb, &Value::Null).is_err());
            }
        }
        history["delivery_read"]["machine"]["subscription_id"] = json!(99);
        assert!(check_resolution(&history, "observed", &json!("7")).is_err());
    }

    #[test]
    fn prv51_new_invoice_evidence_supersedes_an_unpaid_expiry_proof() {
        let payment = json!({"status":"unpaid_expired","all_unpaid_expired":true,
            "read_at":"2025-01-01T00:00:01Z",
            "payment_hashes":["a"],"invoice_expiries":{"a":"2025-01-01T00:00:00Z"}});
        let purge = json!({"provider_complete":true,"payment_hashes":[]});
        let unavailable = json!({"provider_complete":false,"payment_hashes":[]});
        let mut reads = vec![payment, purge, unavailable.clone()];
        assert_eq!(unpaid_expiry_proof(&reads), reads.first());

        reads.push(json!({"provider_complete":false,"payment_hashes":["a"],
            "invoice_expiries":{"a":"2025-02-01T00:00:00Z"}}));
        reads.push(unavailable.clone());
        assert!(
            unpaid_expiry_proof(&reads).is_none(),
            "a later expiry invalidates the old proof"
        );
        reads.push(json!({"all_unpaid_expired":true,"payment_hashes":["a"],
            "read_at":"2025-02-01T00:00:01Z",
            "invoice_expiries":{"a":"2025-02-01T00:00:00Z"}}));
        assert_eq!(unpaid_expiry_proof(&reads), reads.last());

        reads.push(json!({"provider_complete":false,"payment_hashes":["b"],
            "invoice_expiries":{"b":"2025-03-01T00:00:00Z"}}));
        reads.push(unavailable);
        assert!(
            unpaid_expiry_proof(&reads).is_none(),
            "a new invoice invalidates the old proof"
        );
        reads.push(json!({"all_unpaid_expired":true,"payment_hashes":["a","b"],
            "read_at":"2025-03-01T00:00:01Z",
            "invoice_expiries":{"a":"2025-02-01T00:00:00Z","b":"2025-03-01T00:00:00Z"}}));
        assert_eq!(unpaid_expiry_proof(&reads), reads.last());
    }

    #[test]
    fn prv51_complete_read_after_the_prior_expiry_can_confirm_absence() {
        let mut reads = vec![
            json!({"payment_hashes":["b"],
            "invoice_expiries":{"b":"2025-02-03T00:00:00Z"}}),
            json!({"all_unpaid_expired":true,"read_at":"2025-02-03T00:00:00Z",
                "payment_hashes":["b"],"invoice_expiries":{"b":"2025-02-01T00:00:00Z"}}),
        ];
        assert!(unpaid_expiry_proof(&reads).is_none());
        reads[1]["read_at"] = json!("2025-02-03T00:00:01Z");
        assert_eq!(unpaid_expiry_proof(&reads), reads.last());
        reads.push(json!({"payment_hashes":["b"],
            "invoice_expiries":{"b":"2025-02-04T00:00:00Z"}}));
        assert!(unpaid_expiry_proof(&reads).is_none());
    }

    #[test]
    fn prv51_partial_read_keeps_an_unpaid_proof_covering_its_new_bound() {
        let expiry = |at| format!("2026-12-14T{at}:00Z");
        let partial = |hash: &str, at| {
            json!({"provider_complete":false,
            "payment_hashes":[hash],"invoice_expiries":{hash:expiry(at)}})
        };
        let proof = json!({"all_unpaid_expired":true,"read_at":expiry("12:30"),
            "payment_hashes":["b"],"invoice_expiries":{"b":expiry("11:50")}});
        let mut reads = vec![partial("b", "12:00"), proof.clone(), partial("b", "12:15")];
        assert_eq!(unpaid_expiry_proof(&reads), Some(&proof));
        for uncovered in [
            partial("new", "11:00"),
            partial("b", "12:30"),
            partial("b", "12:45"),
            json!({"paid_seen":true,"payment_hashes":["b"]}),
        ] {
            reads.push(uncovered);
            assert!(unpaid_expiry_proof(&reads).is_none());
            reads.pop();
        }
    }
}
