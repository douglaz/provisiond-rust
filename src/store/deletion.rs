//! OPS-11/41/42/45/48, LDG-35/38/65/74: cancellation and gone-write transactions.
use super::{Claim, Transaction};
use crate::{
    ledger::{self, meter::exit_boundary},
    pricing,
    wire::Error,
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use provisiond_guard_ffi::BigNat;
use serde_json::{Value, json};
use tokio_postgres::types::{
    FromSql, IsNull, ToSql, Type, accepts, private::BytesMut, to_sql_checked,
};

impl Transaction {
    /// OPS-48: a closed episode is permanent; only the current attempt drives it.
    pub(crate) async fn delete_episode_state(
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
    pub(crate) async fn delete_decision(&mut self, c: &Claim) -> Result<String> {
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
        let rows=self.rows("SELECT o.machine_id::text,o.episode_id::text,o.requested_by,m.state,m.destroy_committed::text,e.state,COALESCE(t.status,'active'),s.status IS NOT DISTINCT FROM 'terminated',m.meter_quarantined FROM provisiond.operations o JOIN provisiond.machines m ON m.id=o.machine_id LEFT JOIN provisiond.episodes e ON e.id=o.episode_id LEFT JOIN provisiond.tenants t ON t.id=o.tenant_id LEFT JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account WHERE o.id=$1::text::uuid AND o.status='running' AND o.claim_number=$2 FOR UPDATE OF o,m",&[&c.id,&c.number]).await?;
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
            return Err(crate::provider::not_sent("conflict", "account_terminated").into());
        }
        if let Some(episode) = episode {
            let retry = row.get::<_, String>(2) == "operator"
                && row.get::<_, Option<String>>(4).as_deref() == Some(&episode);
            let suspended = row.get::<_, String>(6) == "suspended";
            if !retry && !suspended {
                // OPS-41 steps 3 to 5. `None` is a machine the outage's bound cancels unfunded.
                let funded = match self.derive_runway(&machine).await? {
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
                let paused = if funded.is_none() {
                    Vec::new()
                } else {
                    self.rows("SELECT r.id FROM provisiond.recovery_incidents r JOIN provisiond.machines m ON m.id=$1::text::uuid WHERE r.closed_at IS NULL AND r.grace_ends_at<=transaction_timestamp() AND provisiond.recovery_rate_present(m.native_terms->'offer'->>'currency',r.grace_ends_at-r.rederivation_seconds*interval '1 second',transaction_timestamp())<r.rederivation_seconds", &[&machine]).await?
                };
                if !paused.is_empty() {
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
    /// re-check and fence decide what happens (OPS-41, OPS-42); this pass only enqueues.
    pub(crate) async fn route_exhausted(&mut self, machine: &str, tenant: &str) -> Result<bool> {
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
        let routed = match rows.first() {
            None => false,
            // LDG-33: attached while its currency had no rate.
            Some(row) if row.get(0) => self.derive_runway(machine).await? == Some(false),
            Some(_) => true,
        };
        if routed {
            self.enqueue_cleanup(machine, "exhausted").await?;
        }
        Ok(routed)
    }
    /// LDG-64/65: the bound's one cancellation for a machine, whether or not the meter opened a
    /// record. The worker decides again before it fences.
    pub(crate) async fn route_outage_bound(&mut self, machine: &str, tenant: &str) -> Result<bool> {
        ensure!(self.engine_fenced, "the sweep requires a generation fence");
        ledger::serialize(self, &[tenant]).await?;
        let routed = !self
            .rows(
                "SELECT machine_id FROM provisiond.outage_bound_machines WHERE machine_id=$1::text::uuid",
                &[&machine],
            )
            .await?
            .is_empty();
        if routed {
            self.enqueue_cleanup(machine, "rate_outage_bound").await?;
        }
        Ok(routed)
    }
    /// PRV-13e: the machines whose stored date is older than `oldest_ms`, or that have none, and
    /// that a derivation can answer for now. A pay-first or scheduled end is a date of its own.
    pub(crate) async fn due_runways(&mut self, oldest_ms: i64) -> Result<Vec<(String, String)>> {
        let rows = self
            .rows(
                "SELECT m.id::text,m.tenant_id FROM provisiond.machines m
                 JOIN provisiond.provider_accounts p ON p.account=m.provider_account
                 JOIN provisiond.current_rates r ON r.currency=m.native_terms->'offer'->>'currency' AND r.available
                 WHERE m.meter_stopped_at IS NULL AND NOT m.meter_quarantined
                   AND m.effective_cancellation_date IS NULL
                   AND p.descriptor->>'provider_payment' IS DISTINCT FROM 'pay_first'
                   AND COALESCE(m.runway_derived_at<=transaction_timestamp()-$1::bigint*interval '1 millisecond',true)
                 ORDER BY m.runway_derived_at NULLS FIRST,m.id",
                &[&oldest_ms],
            )
            .await?;
        Ok(rows.iter().map(|row| (row.get(0), row.get(1))).collect())
    }
    /// PRV-13e: one machine's date at the current rate, under the lock its other writers take.
    pub(crate) async fn rederive_runway(&mut self, machine: &str, tenant: &str) -> Result<()> {
        ensure!(
            self.engine_fenced,
            "re-derivation requires a generation fence"
        );
        ledger::serialize(self, &[tenant]).await?;
        // The list was read before the lock. An exit in between stopped the meter for good.
        if !self
            .rows(
                "SELECT id FROM provisiond.machines WHERE id=$1::text::uuid
                   AND meter_stopped_at IS NULL AND effective_cancellation_date IS NULL",
                &[&machine],
            )
            .await?
            .is_empty()
        {
            self.derive_runway(machine).await?;
        }
        Ok(())
    }
    /// LDG-33/65/72: quarantine or no rate leaves the stored date unchanged, never a stale reprice.
    pub(crate) async fn derive_runway(&mut self, machine: &str) -> Result<Option<bool>> {
        let rows=self.rows("SELECT m.native_terms::text,m.provider_account FROM provisiond.machines m JOIN provisiond.provider_accounts p ON p.account=m.provider_account WHERE m.id=$1::text::uuid AND m.native_terms IS NOT NULL AND NOT m.meter_quarantined",&[&machine]).await?;
        let Some(row) = rows.first() else {
            return Ok(None);
        };
        let terms: Value = serde_json::from_str(&row.get::<_, String>(0))?;
        let account: String = row.get(1);
        let descriptor = self.effective_descriptor(&account).await?;
        let currency = &terms["offer"]["currency"];
        // PRV-51 / D-109, LDG-4: retain the accepted conversion for the paid period. A BTC
        // leg never reads an exchange-rate observation.
        if pricing::pay_first(&descriptor) {
            return Ok(None);
        }
        let rates = self
            .rows(
                "SELECT value::text FROM provisiond.current_rates WHERE currency=$1 AND available",
                &[&currency.as_str()],
            )
            .await?;
        let Some(rate) = rates.first() else {
            return Ok(None);
        };
        let rate = serde_json::from_str(&rate.get::<_, String>(0))?;
        let price = pricing::runway_price(&terms["offer"], &descriptor, &rate)?;
        // LDG-33, LDG-16, OPS-41, ADR-0033: derive runway_until and abort_date via the compiled
        // Lean guard inside the advisory-locked transaction using exact transaction_timestamp().
        let runway_row = self
            .rows(
                "SELECT transaction_timestamp(),(SELECT max(high_water_mark) FROM provisiond.meter_totals WHERE subject_kind='machine' AND subject_id=m.id),COALESCE((SELECT reserved_sats FROM provisiond.commitments WHERE machine_id=m.id AND state='open'),0) FROM provisiond.machines m WHERE m.id=$1::text::uuid",
                &[&machine],
            )
            .await?
            .into_iter()
            .next()
            .context("machine missing during runway derivation")?;
        let (runway_until, funded) = derive_runway_guard(
            runway_row.get(0),
            runway_row.get(1),
            runway_row.get(2),
            price.wind_sats,
            price.per_second_num,
            price.per_second_den,
        )
        .await?;
        let updated = self
            .rows(
                "UPDATE provisiond.machines SET customer_rate_num=$2::bigint,customer_rate_den=$3::bigint,protected_sats=$4::bigint,runway_until=$5 WHERE id=$1::text::uuid RETURNING id",
                &[
                    &machine,
                    &price.per_second_num,
                    &price.per_second_den,
                    &price.wind_sats,
                    &runway_until,
                ],
            )
            .await?;
        ensure!(updated.len() == 1, "machine missing during runway update");
        Ok(Some(funded))
    }
    /// OPS-45: acknowledge this write-once marker before dispatch; no null guard.
    pub(crate) async fn license_delete(&mut self, c: &Claim) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "delete worker requires generation fence"
        );
        ensure!(c.kind == "delete", "delete outcome requires delete claim");
        let account=self.rows("SELECT s.status FROM provisiond.operations o JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account WHERE o.id=$1::text::uuid",&[&c.id]).await?;
        let status = account.first().map(|r| r.get::<_, String>(0));
        // PRV-41: the recorded stop answers with its own local error.
        if status.as_deref() == Some("credentials_rejected") {
            return Err(crate::provider::credential_stopped().into());
        }
        if status.as_deref() == Some("terminated") {
            return Err(crate::provider::not_sent("conflict", "account_terminated").into());
        }
        if status.as_deref() != Some("healthy") {
            return Err(Error::new(
                "conflict",
                "provider account unavailable",
                false,
                json!({"reason":"state"}),
            )
            .into());
        }
        Ok(!self.rows("UPDATE provisiond.operations SET write_started_at=COALESCE(write_started_at,transaction_timestamp()),request_summary=request_summary||jsonb_build_object('write_started_at',COALESCE(write_started_at,transaction_timestamp()),'rescue_exited_cleanly',rescue_exited_cleanly),revision=revision+CASE WHEN write_started_at IS NULL THEN 1 ELSE 0 END WHERE id=$1::text::uuid AND status='running' AND claim_number=$2 AND kind='delete' RETURNING id",&[&c.id,&c.number]).await?.is_empty())
    }
    pub(crate) async fn delete_failure(&mut self, c: &Claim, error: &Value) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "delete worker requires generation fence"
        );
        ensure!(c.kind == "delete", "delete outcome requires delete claim");
        ledger::serialize(self, &[&c.tenant]).await?;
        let row=self.rows("SELECT write_started_at IS NOT NULL,rescue_exited_cleanly IS NOT DISTINCT FROM false FROM provisiond.operations WHERE id=$1::text::uuid",&[&c.id]).await?;
        let row = row.first().context("delete attempt")?;
        let ambiguous = error["details"]["accepted"] == true
            || (row.get::<_, bool>(0) || row.get::<_, bool>(1))
                && (crate::provider::uncertain_failure(error)
                    || crate::provider::acceptance_unknown(error));
        let mut error = error.clone();
        if ambiguous {
            // OPS-13/21, WIR-9a/10a: include stops classified here from the stored markers.
            error["details"]["attempted"] = json!("delete_machine");
            error["retryable"] = json!(false);
        }
        self.settle_inner(
            c,
            if ambiguous {
                "needs_reconciliation"
            } else {
                "failed"
            },
            &Value::Null,
            &error,
        )
        .await
    }
    pub(crate) async fn settle_delete_gone(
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
    /// API-64/68: all effects and the caller's receipt share one transaction.
    pub(crate) async fn episode_action(
        &mut self,
        id: &str,
        tenant: &str,
        verb: &str,
        principal: &str,
        body: &Value,
    ) -> Result<()> {
        ledger::serialize(self, &[tenant]).await?;
        let request = body.to_string();
        let rows=self.rows("UPDATE provisiond.episodes SET state=CASE WHEN $2='retry' THEN 'attempting' ELSE 'closed' END,closed_at=CASE WHEN $2='keep' THEN transaction_timestamp() ELSE NULL END,close_reason=CASE WHEN $2='keep' THEN 'kept' ELSE NULL END,kept_by=CASE WHEN $2='keep' THEN $3 ELSE NULL END,keep_evidence=CASE WHEN $2='keep' THEN $4::text::jsonb ELSE NULL END WHERE id=$1::text::uuid AND state='stalled' RETURNING machine_id::text",&[&id,&verb,&principal,&request]).await?;
        let row = rows.first().ok_or_else(|| Error::conflict("state"))?;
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
    pub(crate) async fn record_gone(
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
        self.meter_increment(machine, &tenant, &stop, true).await?;
        self.rows("UPDATE provisiond.machines SET state='deleted',state_observed_at=$2::text::timestamptz,meter_stopped_at=$3::text::timestamptz,destroy_committed=NULL,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND meter_stopped_at IS NULL RETURNING id",&[&machine,&observed.to_rfc3339(),&stop.to_rfc3339()]).await?;
        self.rows("UPDATE provisiond.episodes SET state='closed',close_reason='resource_gone',closed_at=transaction_timestamp() WHERE machine_id=$1::text::uuid AND state<>'closed' RETURNING id",&[&machine]).await?;
        self.rows("UPDATE provisiond.commitments SET state='closed',reserved_sats=0,version=version+1,closed_at=clock_timestamp() WHERE machine_id=$1::text::uuid AND state='open' RETURNING id",&[&machine]).await?;
        Ok(())
    }
}

/// A `timestamptz` as PostgreSQL holds and sends it: signed microseconds from 2000-01-01 00:00:00
/// UTC. The finite range runs from 4714 BC to the end of year 294276, which neither RFC 3339 text
/// nor `chrono` covers. SQL's `extract(epoch FROM ...)` rounds away microseconds near its end.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct PgInstant(i64);

impl PgInstant {
    /// 294277-01-01 00:00:00 UTC, the first instant PostgreSQL refuses.
    const END: i64 = 9_223_371_331_200_000_000;
}

impl<'a> FromSql<'a> for PgInstant {
    fn from_sql(_: &Type, raw: &'a [u8]) -> Result<Self, Box<dyn std::error::Error + Sync + Send>> {
        i64::from_sql(&Type::INT8, raw).map(Self)
    }
    accepts!(TIMESTAMPTZ);
}

impl ToSql for PgInstant {
    fn to_sql(
        &self,
        _: &Type,
        out: &mut BytesMut,
    ) -> Result<IsNull, Box<dyn std::error::Error + Sync + Send>> {
        self.0.to_sql(&Type::INT8, out)
    }
    accepts!(TIMESTAMPTZ);
    to_sql_checked!();
}

/// LDG-33 / LDG-16 / OPS-41 / ADR-0033: compute `runway_until` and `abort_date` via the compiled
/// Lean `Provisiond.Runway` guard.
pub(super) async fn derive_runway_guard(
    now: PgInstant,
    mark: Option<PgInstant>,
    reserved_sats: i64,
    protected_sats: i64,
    rate_num: i64,
    rate_den: i64,
) -> Result<(PgInstant, bool)> {
    let reserved = u64::try_from(reserved_sats).context("negative commitment reserved_sats")?;
    let protected = u64::try_from(protected_sats).context("negative protected_sats")?;
    let rate_num = u64::try_from(rate_num).context("negative customer_rate_num")?;
    let rate_den = u64::try_from(rate_den).context("negative customer_rate_den")?;
    // The specification counts instants in `Nat`. Counting both from the earlier one keeps them
    // nonnegative and changes neither their order nor any difference between them.
    let origin = mark.map_or(now.0, |mark| mark.0.min(now.0));
    let req = provisiond_guard_ffi::RunwayDeriveRequest::new(
        now.0.abs_diff(origin),
        mark.map(|mark| mark.0.abs_diff(origin)),
        reserved,
        protected,
        BigNat::from_u64(rate_num),
        BigNat::from_u64(rate_den),
    );
    let resp = provisiond_guard_ffi::derive_runway_async(&req).await?;
    let runway_until = resp
        .runway_until_us
        .to_u128()
        .ok()
        .and_then(|us| i128::try_from(us).ok())
        .and_then(|us| us.checked_add(i128::from(origin)))
        .and_then(|us| i64::try_from(us).ok())
        .filter(|us| *us < PgInstant::END)
        .map(PgInstant)
        .context("derived runway_until outside timestamptz range")?;
    Ok((runway_until, resp.abort_date))
}

pub(crate) fn parse_pg_time(s: &str) -> Result<DateTime<Utc>> {
    let mut s = s.replace(' ', "T");
    if s.ends_with("+00") {
        s.push_str(":00");
    }
    Ok(DateTime::parse_from_rfc3339(&s)?.with_timezone(&Utc))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn ldg33_ops41_derive_runway_guard_handles_subsecond_mark_and_loop_boundary() {
        let now = PgInstant(753_315_200_000_000);
        let mark = PgInstant(now.0 + 500_000);
        let (until, abort) = derive_runway_guard(now, Some(mark), 100, 100, 2, 1)
            .await
            .unwrap();
        assert_eq!(until, mark);
        assert!(abort);

        // OPS-41 loop boundary: reserved=1, prot=0, rate=2/1 -> runway=0, abort=false.
        let (until, abort) = derive_runway_guard(now, None, 1, 0, 2, 1).await.unwrap();
        assert_eq!(until, now);
        assert!(!abort);
    }

    #[tokio::test]
    async fn ldg33_derive_runway_guard_covers_the_whole_timestamptz_range() {
        const NOW: i64 = 753_315_200_000_000;
        const BEFORE_UNIX_EPOCH: i64 = -946_684_800_000_001; // 1969-12-31 23:59:59.999999
        const FIRST: i64 = -211_813_488_000_000_000; // 4714-11-24 BC
        const YEAR_294276: i64 = 9_223_339_708_800_000_000; // past chrono's year 262142
        const LAST: i64 = PgInstant::END - 1; // 294276-12-31 23:59:59.999999
        // One satoshi per second, nothing protected.
        for (now, mark, reserved, until, funded) in [
            // A passed mark, however old, leaves the derivation counting from now.
            (NOW, BEFORE_UNIX_EPOCH, 0, NOW, false),
            (NOW, BEFORE_UNIX_EPOCH, 5, NOW + 5_000_000, true),
            (NOW, FIRST, 0, NOW, false),
            (NOW, FIRST, 5, NOW + 5_000_000, true),
            // Both instants before 2000, then the widest distance between two.
            (FIRST, BEFORE_UNIX_EPOCH, 0, BEFORE_UNIX_EPOCH, true),
            (FIRST, LAST, 0, LAST, true),
            (NOW, YEAR_294276, 5, YEAR_294276 + 5_000_000, true),
            (NOW, LAST - 1_000_000, 1, LAST, true),
        ] {
            let derived =
                derive_runway_guard(PgInstant(now), Some(PgInstant(mark)), reserved, 0, 1, 1)
                    .await
                    .unwrap();
            assert_eq!(derived, (PgInstant(until), funded), "{now} {mark}");
        }
        // The first instant PostgreSQL cannot store is refused, as is a runway beyond any integer.
        for (mark, reserved, den) in [
            (LAST - 999_999, 1, 1),
            (i64::MAX, 0, 1),
            (NOW, i64::MAX, i64::MAX),
        ] {
            let error =
                derive_runway_guard(PgInstant(NOW), Some(PgInstant(mark)), reserved, 0, 1, den)
                    .await
                    .unwrap_err();
            assert!(error.to_string().contains("outside timestamptz range"));
        }
    }
}
