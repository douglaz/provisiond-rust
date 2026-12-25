//! Reconciliation alarms: one alarm line per condition episode, when the books and the
//! provider's record disagree. `docs/runbook.md` gives each name's meaning and first action.
use super::Engine;
use crate::payables;
use anyhow::{Context, Result};
use serde_json::{Value, json};

/// The operator-facing message for each condition name.
fn message(name: &str) -> &'static str {
    match name {
        "provider_payment_unrecorded" => {
            "provider payment evidence matches no payable record for this order"
        }
        "provider_credit_or_saved_method" => {
            "a saved payment method or provider credit set to apply was observed"
        }
        "paid_undelivered_past_expiry" => {
            "a confirmed payment has no delivered machine and its paid expiry has passed"
        }
        "payables_headroom_shortfall" => {
            "held satoshis are below the payables check's right-hand side"
        }
        "ledger_audit_mismatch" => {
            "the ledger audit latched a mismatch; new spending admission is blocked, but a create \
             admitted earlier can still reach the provider: stop the engine and follow the runbook"
        }
        "meter_late" => {
            "the meter is more than one stated cadence behind for this provider account"
        }
        "rate_outage" => {
            "there is no exchange rate for this currency: sales have stopped and use is not charged"
        }
        "rate_source_excluded" => "an exchange-rate source was left out of three passes in a row",
        "spend_window_ceiling" => "a pay-first invoice was refused at a UTC spend ceiling",
        "unowned_provider_key" => {
            "a temporary key the store binds to no operation was kept; the sweep never deletes it"
        }
        "unrecorded_provider_resource" => {
            "a billable resource no machines row records was kept; it is never auto-attached"
        }
        _ => "reconciliation condition",
    }
}

impl Engine {
    /// Evaluate every condition in one transaction and keep one `alarm_episodes` row per
    /// condition that holds, with its payload. A condition that clears loses its row once its
    /// line is written, so a recurrence alarms again. After that commit, write each episode whose
    /// line is not yet written, whether or not its condition still holds, and then mark it
    /// written, so a stop between the two repeats the line with the same episode id rather than
    /// losing it. An episode this pass saw clear is retired instead of marked once its line is
    /// written, so its condition recurring before the next pass is a new episode. The ledger
    /// audit is not repeated: its latched `spending_health.ledger_valid` is the condition.
    /// Headroom uses the billing read's derivation and runs only when the profile states held
    /// satoshis.
    pub async fn reconciliation_alarms(&self, held_sats: Option<i64>) -> Result<()> {
        self.database.ensure_new_work()?;
        let component = self.database.reconciliation_component();
        let raised = self
            .transaction(&component, move |tx| {
                Box::pin(async move {
                    let rows = tx
                        .rows(
                            &format!(
                                // PRV-9/OPS-32: each resource the latest complete account
                                // pass kept and reported is its own condition.
                                "SELECT jsonb_build_object('conditions',(SELECT COALESCE(jsonb_agg(
                                    jsonb_build_object('name',name,'subject',subject,'details',details)),'[]')
                                    FROM (SELECT name,subject,details FROM provisiond.reconciliation_conditions
                                          UNION ALL
                                          SELECT CASE resource_kind WHEN 'key' THEN 'unowned_provider_key'
                                                 ELSE 'unrecorded_provider_resource' END,
                                                 provider_account||'/'||resource_kind||'/'||resource_id,details
                                          FROM provisiond.cleanup_reports
                                          UNION ALL
                                          -- LDG-37: one episode for each late account.
                                          SELECT 'meter_late',provider_account,details
                                          FROM provisiond.meter_lateness
                                          UNION ALL
                                          SELECT name,subject,details FROM provisiond.rate_conditions) c),'facts',{})::text",
                                // The payables facts scan every cost record and tenant balance:
                                // read them only when there is a stated holding to compare.
                                if held_sats.is_some() { payables::FACTS } else { "null" }
                            ),
                            &[],
                        )
                        .await?;
                    let value: Value = serde_json::from_str(&rows[0].get::<_, String>(0))?;
                    let mut current = value["conditions"]
                        .as_array()
                        .context("conditions")?
                        .clone();
                    if let Some(held) = held_sats {
                        let facts = &value["facts"];
                        let (rows, costs) = payables::facts(facts)?;
                        let pool = payables::pool(facts, held_sats)?;
                        let check = payables::coverage(&payables::derive(&rows, &costs), &pool);
                        // LDG-20/40: one verdict for all API gates. A shortfall is
                        // decisive even with omitted legs. Only a full pass lifts it.
                        let short = i128::from(held) < check.required_sats;
                        if (short || check.complete) && pool.halt != short {
                            tx.rows(
                                "UPDATE provisiond.funding_health SET solvency_halt=$1
                                 WHERE singleton RETURNING singleton",
                                &[&short],
                            ).await?;
                        }
                        if short {
                            current.push(json!({"name":"payables_headroom_shortfall",
                                "subject":"deployment","details":{"held_sats":held,
                                "required_sats":check.required_sats.to_string(),
                                "omitted_currencies":check.omitted}}));
                        }
                    }
                    // Pending rows: this pass's new episodes and every stored episode whose line
                    // is unwritten, by its persisted id, even if its condition has since cleared.
                    // Only an episode whose line is written ends when its condition clears.
                    let pending = tx
                        .rows(
                            "WITH current AS (SELECT DISTINCT ON (name,subject) name,subject,details
                                FROM jsonb_to_recordset($1::text::jsonb) AS c(name text,subject text,details jsonb)),
                             cleared AS (DELETE FROM provisiond.alarm_episodes e WHERE e.alerted_at IS NOT NULL
                                AND NOT EXISTS (SELECT 1 FROM current c WHERE c.name=e.name AND c.subject=e.subject)),
                             raised AS (INSERT INTO provisiond.alarm_episodes AS e(name,subject,details)
                                SELECT name,subject,details FROM current
                                ON CONFLICT (name,subject) DO UPDATE SET details=EXCLUDED.details
                                WHERE e.alerted_at IS NULL RETURNING e.id,e.name,e.subject,e.details),
                             pending AS (SELECT id,name,subject,details,false AS clear FROM raised UNION ALL
                                SELECT id,name,subject,details,true FROM provisiond.alarm_episodes e
                                WHERE e.alerted_at IS NULL AND NOT EXISTS (
                                    SELECT 1 FROM current c WHERE c.name=e.name AND c.subject=e.subject))
                             SELECT COALESCE(jsonb_agg(jsonb_build_object('id',id,'name',name,'details',details,
                                'clear',clear) ORDER BY name,subject),'[]')::text FROM pending",
                            &[&Value::Array(current).to_string()],
                        )
                        .await?;
                    Ok(serde_json::from_str::<Value>(&pending[0].get::<_, String>(0))?)
                })
            })
            .await?;
        let (mut written, mut retired) = (Vec::new(), Vec::new());
        for alarm in raised.as_array().context("raised alarms")? {
            let name = alarm["name"].as_str().context("alarm name")?;
            let id = alarm["id"].as_str().context("episode id")?;
            crate::entry::named_alarm("engine", name, id, message(name), &alarm["details"]);
            if alarm["clear"] == true {
                retired.push(id.to_owned());
            } else {
                written.push(id.to_owned());
            }
        }
        if written.is_empty() && retired.is_empty() {
            return Ok(());
        }
        self.transaction(&component, move |tx| {
            let (written, retired) = (written.clone(), retired.clone());
            Box::pin(async move {
                tx.rows(
                    "WITH retired AS (DELETE FROM provisiond.alarm_episodes
                        WHERE id::text=ANY($2) AND alerted_at IS NULL RETURNING id)
                     UPDATE provisiond.alarm_episodes SET alerted_at=transaction_timestamp()
                     WHERE id::text=ANY($1) AND alerted_at IS NULL",
                    &[&written, &retired],
                )
                .await?;
                Ok(())
            })
        })
        .await
    }
}
