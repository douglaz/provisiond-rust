//! Reconciliation alarms: one alarm line per condition episode, when the books and the
//! provider's record disagree. `docs/runbook.md` gives each name's meaning and first action.
use super::Engine;
use crate::ledger::solvency;
use anyhow::{Context, Result};
use serde_json::Value;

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
        "holdings_unavailable" => "a complete, current holdings observation is unavailable",
        "payables_headroom_shortfall" => {
            "held satoshis are below the payables check's right-hand side"
        }
        "solvency_check_stale" => {
            "no solvency check has counted within its stated greatest age: deposits, creates and \
             extensions are refused until one does"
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
        "cancellation_unfinished" => {
            "a system cancellation failed or its outcome is unknown, and no timer repeats it: the \
             machine may still run and cost money until an operator acts"
        }
        "traffic_counter_unread" => {
            "the provider's traffic counter of a machine with a traffic limit was not read for the \
             account's stated time: the machine can pass its limit unseen"
        }
        "runway_grace_not_off" => {
            "the server of a machine whose paid runway is over did not switch off in the stated time: nobody \
             pays for it now, it is asked again each minute, and it is deleted at the end of its grace"
        }
        "runway_grace_switched_on" => {
            "a server that was off in its runway grace was switched on from outside; it is switched off again"
        }
        "runway_revival_failed" => {
            "a machine whose customer extended it in its runway grace is not switched on in the stated time; the \
             customer is not charged, and gets the reservation back when the server is read as off"
        }
        "subject_skipped" => {
            "one account, machine, operation or currency is passed over because its data cannot be \
             processed; the others go on, and it is tried again on every pass"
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
    /// Headroom uses the billing read's derivation when the profile enables the holdings check.
    pub async fn reconciliation_alarms(
        &self,
        check_holdings: bool,
        check_age_seconds: i64,
    ) -> Result<()> {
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
                                          SELECT name,subject,details FROM provisiond.rate_conditions
                                          UNION ALL
                                          SELECT name,subject,details FROM provisiond.traffic_conditions
                                          UNION ALL
                                          SELECT name,subject,details FROM provisiond.runway_grace_conditions
                                          UNION ALL
                                          -- OPS-48: no timer repeats either. Each attempt alarms once.
                                          SELECT 'cancellation_unfinished',
                                                 COALESCE(e.current_operation_id,e.id)::text,jsonb_build_object(
                                                 'episode',e.id,'state',e.state,'machine',e.machine_id,
                                                 'operation',e.current_operation_id,'reasons',e.reasons,
                                                 'provider_account',m.provider_account)
                                          FROM provisiond.episodes e JOIN provisiond.machines m ON m.id=e.machine_id
                                          WHERE e.state IN ('stalled','uncertain')
                                          UNION ALL
                                          -- D-137: the loops keep these rows; see `subject`.
                                          SELECT name,subject,details FROM provisiond.alarm_episodes
                                          WHERE name='subject_skipped' AND NOT details ? 'ended') c),'facts',{})::text",
                                // The payables facts scan every cost record and tenant balance:
                                // read them only when the profile enables the holdings check.
                                if check_holdings { solvency::FACTS } else { "null" }
                            ),
                            &[],
                        )
                        .await?;
                    let value: Value = serde_json::from_str(&rows[0].get::<_, String>(0))?;
                    let mut current = value["conditions"]
                        .as_array()
                        .context("conditions")?
                        .clone();
                    if check_holdings {
                        current.extend(solvency::check(tx, &value["facts"]).await?);
                    }
                    // LDG-40: a deployment that runs no check sells nothing, and says so here.
                    current.extend(solvency::stale(tx, check_age_seconds).await?);
                    // Pending rows: this pass's new episodes and every stored episode whose line
                    // is unwritten, by its persisted id, even if its condition has since cleared.
                    // Only an episode whose line is written ends when its condition clears. A
                    // `subject_skipped` stored after the first read has not ended: the next pass has it.
                    let pending = tx
                        .rows(
                            "WITH current AS (SELECT DISTINCT ON (name,subject) name,subject,details
                                FROM jsonb_to_recordset($1::text::jsonb) AS c(name text,subject text,details jsonb)),
                             -- D-194: the API records a released invoice, and a person ends that alarm.
                             cleared AS (DELETE FROM provisiond.alarm_episodes e WHERE e.alerted_at IS NOT NULL
                                AND e.name<>'lightning_invoice_released'
                                AND (e.name<>'subject_skipped' OR e.details ? 'ended')
                                AND NOT EXISTS (SELECT 1 FROM current c WHERE c.name=e.name AND c.subject=e.subject)),
                             raised AS (INSERT INTO provisiond.alarm_episodes AS e(name,subject,details)
                                SELECT name,subject,details FROM current
                                ON CONFLICT (name,subject) DO UPDATE SET details=
                                    CASE WHEN e.name='subject_skipped' THEN e.details ELSE EXCLUDED.details END
                                WHERE e.alerted_at IS NULL RETURNING e.id,e.name,e.subject,e.details),
                             pending AS (SELECT id,name,subject,details,false AS clear FROM raised UNION ALL
                                SELECT id,name,subject,details,true FROM provisiond.alarm_episodes e
                                WHERE e.alerted_at IS NULL AND (e.name<>'subject_skipped' OR e.details ? 'ended') AND NOT EXISTS (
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
            crate::alarm::named_alarm("engine", name, id, message(name), &alarm["details"]);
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
                        WHERE id::text=ANY($2) AND alerted_at IS NULL
                          AND (name<>'subject_skipped' OR details ? 'ended') RETURNING id)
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
