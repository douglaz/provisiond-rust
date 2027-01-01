//! OPS-11/41/42/45/48, LDG-35/38/65/74: cancellation and gone-write transactions.
use super::{Claim, EpisodeAction, provider};
use crate::{
    ledger::{self, meter::exit_boundary},
    store::{Transaction, parse_pg_time},
    wire::{Error, Reason},
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};

impl Transaction {
    /// OPS-48: a closed episode is permanent; only the current attempt drives it.
    pub(in crate::engine) async fn delete_episode_state(
        &mut self,
        id: &str,
        status: &str,
        close: Option<&str>,
    ) -> Result<()> {
        if let Some(reason) = close {
            self.rows("WITH closed AS (UPDATE provisiond.episodes e SET state='closed',closed_at=transaction_timestamp(),close_reason=$2 FROM provisiond.operations o WHERE o.id=$1::text::uuid AND e.id=o.episode_id AND e.state<>'closed' RETURNING e.id,e.machine_id) UPDATE provisiond.machines m SET destroy_committed=NULL FROM closed c WHERE m.id=c.machine_id AND m.destroy_committed=c.id RETURNING m.id",&[&id,&reason]).await?;
        } else {
            self.rows("UPDATE provisiond.episodes e SET state=CASE WHEN $2='needs_reconciliation' THEN 'uncertain' ELSE 'stalled' END FROM provisiond.operations o WHERE o.id=$1::text::uuid AND e.id=o.episode_id AND e.current_operation_id=o.id AND e.state<>'closed' AND $2 IN ('failed','needs_reconciliation') RETURNING e.id",&[&id,&status]).await?;
        }
        Ok(())
    }
    /// OPS-41's order is decided on this transaction's reads before capability.
    /// `counter` is the traffic that a cancellation for traffic read just before.
    pub(in crate::engine) async fn delete_decision(
        &mut self,
        c: &Claim,
        counter: Option<(i64, DateTime<Utc>)>,
    ) -> Result<String> {
        ensure!(
            self.engine_fenced,
            "delete worker requires generation fence"
        );
        ensure!(c.kind == "delete", "delete outcome requires delete claim");
        // OPS-39/41: the dynamic gate covers system exposure-reducing episodes,
        // including operator retries and suspended tenants. Ordinary caller
        // deletion remains usable throughout the selective restore freeze.
        let incident=self.rows("SELECT r.id::text,r.grace_ends_at::text FROM provisiond.recovery_incidents r WHERE r.closed_at IS NULL AND (r.grace_ends_at IS NULL OR r.grace_ends_at>transaction_timestamp()) AND EXISTS(SELECT 1 FROM provisiond.operations o WHERE o.id=$1::text::uuid AND o.status='running' AND o.claim_number=$2 AND o.episode_id IS NOT NULL)", &[&c.id,&c.number]).await?;
        if let Some(row) = incident.first() {
            self.defer_briefly(c).await?;
            let end: Option<String> = row.get(1);
            if let Some(end) = end {
                self.rows("UPDATE provisiond.operations SET available_at=$3::text::timestamptz WHERE id=$1::text::uuid AND status='queued' AND claim_number=$2 RETURNING id", &[&c.id,&c.number,&end]).await?;
            }
            return Ok("deferred".into());
        }
        ledger::serialize(self, &[&c.tenant]).await?;
        let rows=self.rows("SELECT o.machine_id::text,o.episode_id::text,o.requested_by,m.state,m.destroy_committed::text,e.state,COALESCE(t.status,'active'),s.status IS NOT DISTINCT FROM 'terminated',m.meter_quarantined,COALESCE(e.reasons ? 'traffic_allowance',false),COALESCE(jsonb_array_length(e.reasons)=1,false) FROM provisiond.operations o JOIN provisiond.machines m ON m.id=o.machine_id LEFT JOIN provisiond.episodes e ON e.id=o.episode_id LEFT JOIN provisiond.tenants t ON t.id=o.tenant_id LEFT JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account WHERE o.id=$1::text::uuid AND o.status='running' AND o.claim_number=$2 FOR UPDATE OF o,m",&[&c.id,&c.number]).await?;
        let Some(row) = rows.first() else {
            return Ok("finished".into());
        };
        let machine: String = row.get(0);
        let episode: Option<String> = row.get(1);
        let gone = row.get::<_, String>(3) == "deleted";
        if gone || row.get::<_, Option<String>>(5).as_deref() == Some("closed") {
            self.settle_inner(
                c,
                "succeeded",
                &json!({"no_mutation_required":true}),
                &Value::Null,
            )
            .await?;
            return Ok("finished".into());
        }
        // API-63/OPS-48: no cancellation reaches a terminated account. The attempt fails before the
        // funding test, which would close the episode as funded or stop without a rate, and the
        // episode waits as `stalled` for an operator.
        if row.get::<_, bool>(7) {
            return Err(provider::not_sent("conflict", "account_terminated").into());
        }
        if let Some(episode) = episode {
            let retry = row.get::<_, String>(2) == "operator"
                && row.get::<_, Option<String>>(4).as_deref() == Some(&episode);
            let suspended = row.get::<_, String>(6) == "suspended";
            // D-153: money does not lift the traffic bound, so there is no funding to test. Below the
            // bound, or with no reading, a cancellation for traffic alone ends here: a later reading
            // opens another.
            let bound: bool = row.get(9);
            let traffic = bound && self.traffic_reached(&machine, counter).await?;
            let lifted = bound && row.get(10);
            if !retry && !suspended && !traffic {
                // D-182: a machine in a runway grace is funded only by the extension that revives it, and
                // neither a rate nor the lack of one changes that. A deletion that is not due, because the
                // service was down after it was queued, ends here too, and a later pass opens another. Once
                // the fence is written the server can be gone, so the time is not asked again.
                let fenced = row.get::<_, Option<String>>(4).as_deref() == Some(&episode);
                let grace = self.open_grace(&machine).await?;
                let derived = match &grace {
                    Some(grace) => Some(
                        grace.revive_at.is_some() || !(fenced || self.grace_over(&machine).await?),
                    ),
                    None => self.derive_runway(&machine).await?,
                };
                // OPS-41 steps 3 to 5. `None` is a machine the outage's bound cancels unfunded.
                let funded = match derived {
                    _ if lifted => Some(true),
                    Some(funded) => Some(funded),
                    None if self.outage_bound_reached(&machine).await? => {
                        // Step 5: contend with the accepting write that closes this machine's row.
                        // It writes nothing new and opens no row. The rate read after it is no older
                        // than a closure that came first (LDG-64).
                        self.rows("UPDATE provisiond.operator_deficiencies SET absorbed_until=absorbed_until WHERE subject_kind='machine' AND subject_id=$1::text::uuid AND cause='rate_outage' AND absorbed_until IS NULL RETURNING id /* OPS-41 step 5 */",&[&machine]).await?;
                        match self.derive_runway(&machine).await? {
                            Some(funded) => Some(funded),
                            None if self.outage_bound_reached(&machine).await? => None,
                            None => return self.undecided(c, row.get(8)).await,
                        }
                    }
                    None => return self.undecided(c, row.get(8)).await,
                };
                if funded == Some(true) {
                    self.settle_inner(
                        c,
                        "succeeded",
                        &json!({"no_mutation_required":true}),
                        &Value::Null,
                    )
                    .await?;
                    self.delete_episode_state(&c.id, "succeeded", Some("funded"))
                        .await?;
                    return Ok("finished".into());
                }
                // OPS-41 step 3: only an otherwise unfunded rate-present
                // decision spends the historical paused-grace measure.
                if funded.is_some() && self.restore_pause(&machine).await? {
                    self.defer_briefly(c).await?;
                    return Ok("deferred".into());
                }
            }
            let fence=self.rows("UPDATE provisiond.machines m SET destroy_committed=$2::text::uuid WHERE id=$1::text::uuid AND (destroy_committed IS NULL OR destroy_committed=$2::text::uuid) AND EXISTS(SELECT 1 FROM provisiond.episodes WHERE id=$2::text::uuid AND state<>'closed') RETURNING id",&[&machine,&episode]).await?;
            if fence.is_empty() {
                self.settle_inner(
                    c,
                    "succeeded",
                    &json!({"no_mutation_required":true}),
                    &Value::Null,
                )
                .await?;
                self.delete_episode_state(&c.id, "succeeded", Some("funded"))
                    .await?;
                return Ok("finished".into());
            }
        }
        Ok("dispatch".into())
    }
    /// OPS-41, STO-56: whether a restore's grace still counts for this machine, in time with a rate.
    pub(in crate::engine) async fn restore_pause(&mut self, machine: &str) -> Result<bool> {
        Ok(!self.rows("SELECT r.id FROM provisiond.recovery_incidents r JOIN provisiond.machines m ON m.id=$1::text::uuid WHERE r.closed_at IS NULL AND r.grace_ends_at<=transaction_timestamp() AND provisiond.recovery_rate_present(m.native_terms->'offer'->>'currency',r.grace_ends_at-r.rederivation_seconds*interval '1 second',transaction_timestamp())<r.rederivation_seconds", &[&machine]).await?.is_empty())
    }
    /// D-153: store the counter that was just read, unless a newer reading is there already, and say
    /// whether the stored one is past the machine's bound.
    async fn traffic_reached(
        &mut self,
        machine: &str,
        counter: Option<(i64, DateTime<Utc>)>,
    ) -> Result<bool> {
        let Some((bytes, at)) = counter else {
            return Ok(false);
        };
        let rows = self
            .rows(
                "UPDATE provisiond.machines
                 SET traffic_bytes=CASE WHEN traffic_observed_at>$3::text::timestamptz THEN traffic_bytes ELSE $2 END,
                     traffic_observed_at=GREATEST(traffic_observed_at,$3::text::timestamptz)
                 WHERE id=$1::text::uuid
                 RETURNING provisiond.traffic_reached(traffic_bytes,traffic_observed_at,native_terms)",
                &[&machine, &bytes, &at.to_rfc3339()],
            )
            .await?;
        Ok(rows.first().is_some_and(|row| row.get(0)))
    }
    /// OPS-41 step 4, LDG-65/72: with no rate, or with a meter that cannot be trusted, the funding
    /// test has no answer. The attempt waits, writes no fence and calls no provider.
    async fn undecided(&mut self, c: &Claim, quarantined: bool) -> Result<String> {
        self.defer_briefly(c).await?;
        Ok(if quarantined { "deferred" } else { "no_rate" }.into())
    }
    /// LDG-64: whether the outage of this machine's currency has reached the stated maximum.
    async fn outage_bound_reached(&mut self, machine: &str) -> Result<bool> {
        Ok(!self
            .rows(
                "SELECT machine_id FROM provisiond.outage_deadlines
                 WHERE machine_id=$1::text::uuid AND deadline<=statement_timestamp()",
                &[&machine],
            )
            .await?
            .is_empty())
    }
    /// OPS-8/41: requeue an attempt that has to wait. A second between its claims, and the
    /// claim's order by readiness, leave the workers time for the other operations.
    async fn defer_briefly(&mut self, c: &Claim) -> Result<()> {
        self.defer(c).await?;
        self.rows("UPDATE provisiond.operations SET available_at=updated_at+interval '1 second' WHERE id=$1::text::uuid AND status='queued' AND claim_number=$2 RETURNING id", &[&c.id,&c.number]).await?;
        Ok(())
    }
    /// LDG-13/14/16, STO-54, OPS-39: open one cancellation for each machine whose stored runway has
    /// passed while its currency has a rate. An open episode is the deduplication. The worker's
    /// re-check and fence decide what happens (OPS-41, OPS-42); this pass only enqueues. Where the
    /// account states one, a runway grace begins instead (D-181). Returns what was done, for the trace.
    pub(in crate::engine) async fn route_exhausted(
        &mut self,
        machine: &str,
        tenant: &str,
    ) -> Result<Option<&'static str>> {
        ensure!(self.engine_fenced, "the sweep requires a generation fence");
        ledger::serialize(self, &[tenant]).await?;
        // The caller's list was read before this lock: an extension or an exit may have won it.
        let rows = self
            .rows(
                "SELECT runway_until IS NULL FROM provisiond.exhausted_machines
                 WHERE machine_id=$1::text::uuid",
                &[&machine],
            )
            .await?;
        let Some(row) = rows.first() else {
            return Ok(None);
        };
        // D-181: it tests the funding itself.
        if let Some(begun) = self.begin_grace(machine).await? {
            return Ok(begun.then_some("runway_grace_begun"));
        }
        // LDG-33: without a date it was attached while its currency had no rate.
        let routed = !row.get::<_, bool>(0) || self.derive_runway(machine).await? == Some(false);
        if routed {
            self.enqueue_cleanup(machine, "exhausted").await?;
        }
        Ok(routed.then_some("exhausted_machine_routed"))
    }
    /// LDG-64/65, D-153: the one cancellation for a machine at a bound: the outage's, whether or not the
    /// meter opened a record, or the traffic that its customer accepted. The worker decides again before
    /// it fences.
    pub(in crate::engine) async fn route_bound(
        &mut self,
        machine: &str,
        tenant: &str,
        bound: &str,
        reason: &str,
    ) -> Result<bool> {
        ensure!(self.engine_fenced, "the sweep requires a generation fence");
        ledger::serialize(self, &[tenant]).await?;
        let sql = format!(
            "SELECT machine_id FROM provisiond.{bound}_machines WHERE machine_id=$1::text::uuid"
        );
        let routed = !self.rows(&sql, &[&machine]).await?.is_empty();
        if routed {
            self.enqueue_cleanup(machine, reason).await?;
        }
        Ok(routed)
    }
    /// OPS-45: acknowledge this write-once marker before dispatch; no null guard.
    pub(in crate::engine) async fn license_delete(&mut self, c: &Claim) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "delete worker requires generation fence"
        );
        ensure!(c.kind == "delete", "delete outcome requires delete claim");
        let account=self.rows("SELECT s.status FROM provisiond.operations o JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account WHERE o.id=$1::text::uuid",&[&c.id]).await?;
        let status = account.first().map(|r| r.get::<_, String>(0));
        // PRV-41: the recorded stop answers with its own local error.
        if status.as_deref() == Some("credentials_rejected") {
            return Err(provider::credential_stopped().into());
        }
        if status.as_deref() == Some("terminated") {
            return Err(provider::not_sent("conflict", "account_terminated").into());
        }
        if status.as_deref() != Some("healthy") {
            return Err(
                Error::conflicting(Reason::State, "provider account unavailable", false).into(),
            );
        }
        // D-154: the machine keeps why this deletion was sent; the operation is purged after a while.
        // Traffic is the reason only where it is past the bound now, or where there is no other.
        self.rows("UPDATE provisiond.machines m SET end_reason=CASE
                WHEN o.requested_by='caller' THEN 'customer'
                WHEN EXISTS(SELECT 1 FROM provisiond.runway_graces g
                    WHERE g.machine_id=m.id AND g.closed_at IS NULL AND g.revive_at IS NULL) THEN 'runway_over'
                WHEN e.reasons ? 'traffic_allowance' AND (jsonb_array_length(e.reasons)=1
                    OR provisiond.traffic_reached(m.traffic_bytes,m.traffic_observed_at,m.native_terms)) THEN 'traffic_limit'
                WHEN e.reasons ? 'rate_outage_bound' THEN 'rate_outage'
                WHEN e.reasons ? 'exhausted' THEN 'runway_over' ELSE 'other' END
             FROM provisiond.operations o LEFT JOIN provisiond.episodes e ON e.id=o.episode_id
             WHERE o.id=$1::text::uuid AND o.status='running' AND o.claim_number=$2 AND m.id=o.machine_id
             RETURNING m.id",&[&c.id,&c.number]).await?;
        Ok(!self.rows("UPDATE provisiond.operations SET write_started_at=COALESCE(write_started_at,transaction_timestamp()),request_summary=request_summary||jsonb_build_object('write_started_at',COALESCE(write_started_at,transaction_timestamp()),'rescue_exited_cleanly',rescue_exited_cleanly),revision=revision+CASE WHEN write_started_at IS NULL THEN 1 ELSE 0 END WHERE id=$1::text::uuid AND status='running' AND claim_number=$2 AND kind='delete' RETURNING id",&[&c.id,&c.number]).await?.is_empty())
    }
    pub(in crate::engine) async fn delete_failure(
        &mut self,
        c: &Claim,
        error: &Value,
    ) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "delete worker requires generation fence"
        );
        ensure!(c.kind == "delete", "delete outcome requires delete claim");
        ledger::serialize(self, &[&c.tenant]).await?;
        let row=self.rows("SELECT write_started_at IS NOT NULL,rescue_exited_cleanly IS NOT DISTINCT FROM false FROM provisiond.operations WHERE id=$1::text::uuid",&[&c.id]).await?;
        let row = row.first().context("delete attempt")?;
        let mut error = error.clone();
        let begun = row.get(0) || row.get(1);
        let status = provider::settle_failure(&mut error, begun, "delete_machine");
        self.settle_inner(c, status, &Value::Null, &error).await
    }
    pub(in crate::engine) async fn settle_delete_gone(
        &mut self,
        c: &Claim,
        observed: &DateTime<Utc>,
    ) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "delete worker requires generation fence"
        );
        ensure!(c.kind == "delete", "delete outcome requires delete claim");
        // WIR-10b: a succeeded delete_machine's result is `{}` (pvr-t5jj, D-84). The provider's
        // gone reply decided this outcome; it is not repeated in the stored result.
        if !self
            .settle_inner(c, "succeeded", &json!({}), &Value::Null)
            .await?
        {
            return Ok(false);
        }
        let machine: String = self
            .rows(
                "SELECT machine_id::text FROM provisiond.operations WHERE id=$1::text::uuid",
                &[&c.id],
            )
            .await?[0]
            .get(0);
        self.record_gone(&machine, observed).await?;
        self.record_visibility(&c.id, observed).await?;
        Ok(true)
    }
    /// PRV-13/13c: the accepted date and the outcome commit together. Only a
    /// complete direct absence proof runs the gone-write.
    pub(super) async fn settle_scheduled_delete(
        &mut self,
        c: &Claim,
        dates: &Value,
        gone: bool,
        observed: &DateTime<Utc>,
    ) -> Result<bool> {
        ensure!(
            self.engine_fenced && c.kind == "delete",
            "scheduled deletion requires delete claim"
        );
        if !self
            .settle_inner(c, "succeeded", &json!({}), &Value::Null)
            .await?
        {
            return Ok(false);
        }
        let machine = self
            .record_cancellation(&c.id, dates, observed, gone)
            .await?;
        if gone {
            self.record_gone(&machine, observed).await?;
            self.record_visibility(&c.id, observed).await?;
        }
        Ok(true)
    }

    pub(super) async fn record_cancellation(
        &mut self,
        operation: &str,
        dates: &Value,
        observed: &DateTime<Utc>,
        gone: bool,
    ) -> Result<String> {
        let effective = dates["effective_cancellation_date"]
            .as_str()
            .context("cancellation date")?;
        let rows = self.rows("UPDATE provisiond.machines m SET
                effective_cancellation_date=COALESCE(m.effective_cancellation_date,$2::text::timestamptz),
                earliest_cancellation_date=COALESCE($3::text::timestamptz,m.earliest_cancellation_date),
                state=CASE WHEN meter_stopped_at IS NULL THEN 'cancellation_scheduled' ELSE state END,
                state_observed_at=GREATEST(state_observed_at,$4::text::timestamptz)
             FROM provisiond.operations o WHERE o.id=$1::text::uuid AND m.id=o.machine_id
             RETURNING m.provider_account,m.external_id,m.meter_stopped_at IS NULL
                 AND (m.effective_cancellation_date AT TIME ZONE 'Europe/Berlin')::date
                     > ($4::text::timestamptz AT TIME ZONE 'Europe/Berlin')::date,m.id::text",
             &[&operation,&effective,&dates["earliest_cancellation_date"].as_str(),&observed.to_rfc3339()]).await?;
        let row = rows.first().context("scheduled cancellation machine")?;
        let machine: String = row.get(3);
        if !gone {
            self.derive_runway(&machine).await?;
        }
        if !gone && row.get::<_, bool>(2) {
            crate::alarm::named_alarm(
                "engine",
                "provider_cancellation_delayed",
                operation,
                "provider cancellation is dated in the future and the server still costs money",
                &json!({"provider_account":row.get::<_,&str>(0),"external_id":row.get::<_,&str>(1),"effective_cancellation_date":effective}),
            );
        }
        Ok(machine)
    }

    /// API-64/68: all effects and the caller's receipt share one transaction.
    pub(in crate::engine) async fn episode_action(
        &mut self,
        action: &EpisodeAction<'_>,
    ) -> Result<()> {
        let EpisodeAction {
            episode: id,
            tenant,
            verb,
            principal,
            body,
        } = *action;
        ledger::serialize(self, &[tenant]).await?;
        let request = body.to_string();
        let rows=self.rows("UPDATE provisiond.episodes SET state=CASE WHEN $2='retry' THEN 'attempting' ELSE 'closed' END,closed_at=CASE WHEN $2='keep' THEN transaction_timestamp() ELSE NULL END,close_reason=CASE WHEN $2='keep' THEN 'kept' ELSE NULL END,kept_by=CASE WHEN $2='keep' THEN $3 ELSE NULL END,keep_evidence=CASE WHEN $2='keep' THEN $4::text::jsonb ELSE NULL END WHERE id=$1::text::uuid AND state='stalled' RETURNING machine_id::text",&[&id,&verb,&principal,&request]).await?;
        let row = rows.first().ok_or_else(|| Error::conflict(Reason::State))?;
        let machine: String = row.get(0);
        if verb == "keep" {
            self.rows("UPDATE provisiond.machines SET destroy_committed=NULL WHERE id=$1::text::uuid AND destroy_committed=$2::text::uuid RETURNING id",&[&machine,&id]).await?;
            self.derive_runway(&machine).await?;
        } else {
            // CNF-110: the new attempt carries the reason in the live request (ADR-0005).
            let op:String=self.rows("INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,provider_account,request,request_summary,correlation_id,requested_by,episode_id) SELECT tenant_id,gen_random_uuid()::text,'delete','queued',id,provider_account,$3::text::jsonb,jsonb_build_object('kind','delete','machine_id',id,'provider_account',provider_account,'external_id',external_id),gen_random_uuid()::text,'operator',$2::text::uuid FROM provisiond.machines WHERE id=$1::text::uuid RETURNING id::text",&[&machine,&id,&request]).await?[0].get(0);
            self.rows("UPDATE provisiond.episodes SET current_operation_id=$2::text::uuid WHERE id=$1::text::uuid RETURNING id",&[&id,&op]).await?;
        }
        Ok(())
    }
    /// LDG-38/74, OPS-48: every gone writer closes its elapsed tail BEFORE release.
    pub(in crate::engine) async fn record_gone(
        &mut self,
        machine: &str,
        observed: &DateTime<Utc>,
    ) -> Result<()> {
        let rows = self
            .rows(
                "SELECT tenant_id FROM provisiond.machines WHERE id=$1::text::uuid",
                &[&machine],
            )
            .await?;
        let row = rows.first().context("gone machine")?;
        let tenant: String = row.get(0);
        ledger::serialize(self, &[&tenant]).await?;
        let rows = self
            .rows(
                "SELECT state,effective_cancellation_date::text,meter_stopped_at IS NOT NULL
             FROM provisiond.machines WHERE id=$1::text::uuid",
                &[&machine],
            )
            .await?;
        let row = rows.first().context("gone machine")?;
        if row.get::<_, bool>(2) {
            return Ok(());
        }
        let paid_end = row
            .get::<_, Option<&str>>(1)
            .map(parse_pg_time)
            .transpose()?;
        let stop = exit_boundary(row.get(0), paid_end, *observed);
        let grace = self.open_grace(machine).await?;
        // D-181: the customer pays up to the charge's own end, and the operator from there.
        let charged = grace
            .as_ref()
            .map_or(stop, |grace| stop.min(grace.charge_until));
        self.meter_close(machine, &tenant, &charged).await?;
        // LDG-66/74: the final meter supersedes the cancellation's forward exposure.
        self.rows("UPDATE provisiond.operator_deficiencies SET native_minor=0
            WHERE machine_id=$1::text::uuid AND cause='exception_branch' AND native_minor<>0 RETURNING id",
            &[&machine]).await?;
        if let Some(grace) = &grace {
            self.close_grace(grace, machine, stop).await?;
        }
        let reason = match grace {
            Some(grace) if grace.revive_at.is_none() => "runway_over",
            _ => "other",
        };
        self.rows(&format!("UPDATE provisiond.machines SET state='deleted',state_observed_at=$2::text::timestamptz,end_reason=COALESCE(end_reason,'{reason}'),meter_stopped_at=$3::text::timestamptz,destroy_committed=NULL,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND meter_stopped_at IS NULL RETURNING id"),&[&machine,&observed.to_rfc3339(),&stop.to_rfc3339()]).await?;
        self.rows("UPDATE provisiond.episodes SET state='closed',close_reason='resource_gone',closed_at=transaction_timestamp() WHERE machine_id=$1::text::uuid AND state<>'closed' RETURNING id",&[&machine]).await?;
        self.rows("UPDATE provisiond.commitments SET state='closed',reserved_sats=0,version=version+1,closed_at=clock_timestamp() WHERE machine_id=$1::text::uuid AND state='open' RETURNING id",&[&machine]).await?;
        Ok(())
    }
}
