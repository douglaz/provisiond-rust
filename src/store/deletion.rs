//! OPS-11/41/42/45/48, LDG-35/38/65/74: cancellation and gone-write transactions.
use super::{Claim, Transaction};
use crate::{
    ledger::{self, Entry},
    pricing,
    wire::Error,
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Datelike, Utc};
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
            self.defer(c).await?;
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
                // LDG-72, OPS-41: a queued exhaustion check cannot decide from a
                // quarantined meter. Caller deletion and step 2 need no funding test.
                if row.get::<_, bool>(8) {
                    self.defer(c).await?;
                    return Ok("deferred".into());
                }
                let Some(funded) = self.derive_runway(&machine).await? else {
                    return Ok("no_rate".into());
                };
                if funded {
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
                let paused=self.rows("SELECT r.id FROM provisiond.recovery_incidents r JOIN provisiond.machines m ON m.id=$1::text::uuid WHERE r.closed_at IS NULL AND r.grace_ends_at<=transaction_timestamp() AND provisiond.recovery_rate_present(m.native_terms->'offer'->>'currency',r.grace_ends_at-r.rederivation_seconds*interval '1 second',transaction_timestamp())<r.rederivation_seconds", &[&machine]).await?;
                if !paused.is_empty() {
                    self.defer(c).await?;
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
        let price = pricing::calculate(
            &terms["offer"],
            &descriptor,
            &rate,
            pricing::wind_seconds(&descriptor)?,
        )?;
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
        let rows=self.rows("UPDATE provisiond.episodes SET state=CASE WHEN $2='retry' THEN 'attempting' ELSE 'closed' END,closed_at=CASE WHEN $2='keep' THEN transaction_timestamp() ELSE NULL END,close_reason=CASE WHEN $2='keep' THEN 'kept' ELSE NULL END,kept_by=CASE WHEN $2='keep' THEN $3 ELSE NULL END,keep_evidence=CASE WHEN $2='keep' THEN $4::text::jsonb ELSE NULL END WHERE id=$1::text::uuid AND state='stalled' RETURNING machine_id::text",&[&id,&verb,&principal,&body.to_string()]).await?;
        let row = rows.first().ok_or_else(|| Error::conflict("state"))?;
        let machine: String = row.get(0);
        if verb == "keep" {
            self.rows("UPDATE provisiond.machines SET destroy_committed=NULL WHERE id=$1::text::uuid AND destroy_committed=$2::text::uuid RETURNING id",&[&machine,&id]).await?;
            self.derive_runway(&machine).await?;
        } else {
            let op:String=self.rows("INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,provider_account,request,request_summary,correlation_id,requested_by,episode_id) SELECT tenant_id,gen_random_uuid()::text,'delete','queued',id,provider_account,'{}',jsonb_build_object('kind','delete','machine_id',id,'provider_account',provider_account,'external_id',external_id),gen_random_uuid()::text,'operator',$2::text::uuid FROM provisiond.machines WHERE id=$1::text::uuid RETURNING id::text",&[&machine,&id]).await?[0].get(0);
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
        self.exit_increment(machine, &tenant, &stop).await?;
        self.rows("UPDATE provisiond.machines SET state='deleted',state_observed_at=$2::text::timestamptz,meter_stopped_at=$3::text::timestamptz,destroy_committed=NULL,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND meter_stopped_at IS NULL RETURNING id",&[&machine,&observed.to_rfc3339(),&stop.to_rfc3339()]).await?;
        self.rows("UPDATE provisiond.episodes SET state='closed',close_reason='resource_gone',closed_at=transaction_timestamp() WHERE machine_id=$1::text::uuid AND state<>'closed' RETURNING id",&[&machine]).await?;
        self.rows("UPDATE provisiond.commitments SET state='closed',reserved_sats=0,version=version+1,closed_at=clock_timestamp() WHERE machine_id=$1::text::uuid AND state='open' RETURNING id",&[&machine]).await?;
        Ok(())
    }
    async fn exit_increment(
        &mut self,
        machine: &str,
        tenant: &str,
        stop: &DateTime<Utc>,
    ) -> Result<()> {
        let row=self.rows("SELECT native_terms::text,meter_quarantined FROM provisiond.machines WHERE id=$1::text::uuid",&[&machine]).await?.remove(0);
        let terms: Value = row
            .get::<_, Option<String>>(0)
            .map(|v| serde_json::from_str(&v))
            .transpose()?
            .unwrap_or(Value::Null);
        if row.get::<_, bool>(1) {
            // LDG-72: preserve meter evidence; only an already-open outage may close.
            let outages=self.rows("SELECT id::text,absorbed_from::text FROM provisiond.operator_deficiencies WHERE subject_kind='machine' AND subject_id=$1::text::uuid AND cause='rate_outage' AND absorbed_until IS NULL",&[&machine]).await?;
            for outage in outages {
                let from = parse_pg_time(&outage.get::<_, String>(1))?;
                let currency = terms["offer"]["currency"]
                    .as_str()
                    .context("quarantined outage currency")?;
                let returned=self.rows("SELECT min(t)::text FROM provisiond.fixture_rate_boundaries($1) b WHERE t>$2::text::timestamptz AND EXISTS(SELECT 1 FROM provisiond.fixture_rate_at($1,b.t) r WHERE r.available)",&[&currency,&from.to_rfc3339()]).await?[0].get::<_,Option<String>>(0).map(|v|parse_pg_time(&v)).transpose()?;
                let end = (*stop).min(returned.unwrap_or(*stop));
                let native = pricing::outage_close_minor(&terms, from, end)?;
                self.rows("UPDATE provisiond.operator_deficiencies SET absorbed_until=$2::text::timestamptz,absorbed_seconds=ceil(extract(epoch FROM $2::text::timestamptz-absorbed_from))::bigint,native_minor=$3 WHERE id=$1::text::uuid AND absorbed_until IS NULL RETURNING id",&[&outage.get::<_,String>(0),&end.to_rfc3339(),&native]).await?;
            }
            return Ok(());
        }
        let offer = &terms["offer"];
        let currency = offer["currency"].as_str().context("currency")?;
        let mark=self.rows("SELECT max(high_water_mark)::text FROM provisiond.meter_totals WHERE subject_kind='machine' AND subject_id=$1::text::uuid",&[&machine]).await?[0].get::<_,Option<String>>(0).context("billable machine must have a seed")?;
        let mut start = parse_pg_time(&mark)?;
        if *stop <= start {
            return Ok(());
        }
        let descriptor:Value=serde_json::from_str(&self.rows("SELECT p.descriptor::text FROM provisiond.provider_accounts p JOIN provisiond.machines m ON m.provider_account=p.account WHERE m.id=$1::text::uuid",&[&machine]).await?[0].get::<_,String>(0))?;
        let mut outage_window = None;
        while start < *stop {
            let (year, month) = if start.month() == 12 {
                (start.year() + 1, 1)
            } else {
                (start.year(), start.month() + 1)
            };
            let month_end = chrono::NaiveDate::from_ymd_opt(year, month, 1)
                .context("month boundary")?
                .and_hms_opt(0, 0, 0)
                .context("month start")?
                .and_utc();
            // LDG-4: a BTC leg prices at its accepted unit identity. It reads no
            // exchange-rate observation and opens no rate outage.
            let (rate, next) = if currency == "BTC" && pricing::btc_identity(&terms["rate"]) {
                (Some(terms["rate"].clone()), None)
            } else {
                let history=self.rows("SELECT value::text,available FROM provisiond.fixture_rate_at($1,$2::text::timestamptz)",&[&currency,&start.to_rfc3339()]).await?;
                let next=self.rows("SELECT min(t)::text FROM provisiond.fixture_rate_boundaries($1) WHERE t>$2::text::timestamptz",&[&currency,&start.to_rfc3339()]).await?[0].get::<_,Option<String>>(0).map(|s|parse_pg_time(&s)).transpose()?;
                let rate = history.first().filter(|r| r.get::<_, bool>(1));
                (
                    rate.map(|r| serde_json::from_str::<Value>(&r.get::<_, String>(0)))
                        .transpose()?,
                    next,
                )
            };
            let available = rate.is_some();
            if !available && outage_window.is_none() {
                let returned=self.rows("SELECT min(t)::text FROM provisiond.fixture_rate_boundaries($1) b WHERE t>$2::text::timestamptz AND EXISTS(SELECT 1 FROM provisiond.fixture_rate_at($1,b.t) r WHERE r.available)",&[&currency,&start.to_rfc3339()]).await?[0].get::<_,Option<String>>(0).map(|v|parse_pg_time(&v)).transpose()?;
                outage_window = Some((start, (*stop).min(returned.unwrap_or(*stop))));
            } else if available {
                outage_window = None;
            }
            let rate_end = outage_window.map(|v| v.1).or(next).unwrap_or(*stop);
            let end = (*stop).min(month_end).min(rate_end);
            let period = start.format("%Y-%m").to_string();
            let micros = (end - start).num_microseconds().context("elapsed range")?;
            let native = pricing::minor(
                offer["recurring_price"].as_str().context("native price")?,
                terms["rate"]["minor_scale"]
                    .as_u64()
                    .context("native precision")? as u32,
            )?;
            let native_cost = i64::try_from(
                (i128::from(native) * i128::from(micros)
                    + i128::from(offer["period_seconds"].as_i64().context("period")?) * 1_000_000
                    - 1)
                    / (i128::from(offer["period_seconds"].as_i64().context("period")?) * 1_000_000),
            )?;
            if let Some(rate) = rate {
                // Elapsed usage needs the rate alone. A reservation at this rate can leave the wire's
                // monetary range; the debit cannot, because LDG-31 clamps it below.
                let (rate_num, rate_den) = pricing::customer_rate(offer, &descriptor, &rate)?;
                // LDG-38: evaluate posted_debit and reduced rounding credit in [0, 1) via the
                // compiled Lean guard inside the advisory-locked transaction.
                let credit_row = self
                    .rows(
                        "SELECT COALESCE((SELECT credit_num::text FROM provisiond.meter_totals WHERE subject_kind='machine' AND subject_id=$1::text::uuid AND billing_period=$2),'0'),COALESCE((SELECT credit_den::text FROM provisiond.meter_totals WHERE subject_kind='machine' AND subject_id=$1::text::uuid AND billing_period=$2),'1')",
                        &[&machine, &period],
                    )
                    .await?
                    .remove(0);
                let credit_num_text: String = credit_row.get(0);
                let credit_den_text: String = credit_row.get(1);
                let (computed, next_credit_num, next_credit_den) = meter_step_guard(
                    micros,
                    &rate_num,
                    &rate_den,
                    &credit_num_text,
                    &credit_den_text,
                )
                .await?;
                let commitment=self.rows("SELECT id::text,reserved_sats,version FROM provisiond.commitments WHERE machine_id=$1::text::uuid AND state='open'",&[&machine]).await?;
                let reserved = commitment.first().map(|r| r.get::<_, i64>(1)).unwrap_or(0);
                // LDG-31: the reservation bounds the debit; the exact excess is the operator's.
                let (debit, excess) = clamp_debit(computed, reserved)?;
                let key = format!(
                    "usage:machine:{machine}:{period}:{}",
                    end.to_rfc3339_opts(chrono::SecondsFormat::Micros, true)
                );
                let customer_native = (u128::try_from(native_cost)? * u128::try_from(debit)?)
                    .checked_div(computed)
                    .map_or(Ok(0), i64::try_from)?;
                if debit > 0 {
                    let commitment = commitment.first().context("open commitment")?;
                    let id: String = commitment.get(0);
                    let version: i64 = commitment.get(2);
                    let conversion = json!({"native_minor":customer_native,"currency":currency,"rate_num":rate["rate_num"],"rate_den":rate["rate_den"],"rate_source":rate["source"],"rate_observed_at":rate["observed_at"],"haircut_bps":rate["haircut_bps"],"rounding_rule_version":"ceil-credit-v1","billing_period":period,"increment_end":end.to_rfc3339()});
                    ledger::append(
                        self,
                        Entry {
                            tenant,
                            key: &key,
                            kind: "usage_debit",
                            amount: -debit,
                            deposit: None,
                            operation: None,
                            machine: Some(machine),
                            commitment: Some(&id),
                            conversion: Some(&conversion),
                        },
                    )
                    .await?;
                    ensure!(self.rows("UPDATE provisiond.commitments SET reserved_sats=reserved_sats-$2,version=version+1 WHERE id=$1::text::uuid AND version=$3 RETURNING id",&[&id,&debit,&version]).await?.len()==1,"commitment version changed");
                }
                if excess > 0 {
                    self.exit_deficiency(
                        machine,
                        "clamp_overflow",
                        (native_cost - customer_native, excess),
                        &key,
                        None,
                    )
                    .await?;
                }
                self.rows("INSERT INTO provisiond.meter_totals(subject_kind,subject_id,billing_period,high_water_mark,credit_num,credit_den) VALUES('machine',$1::text::uuid,$2,$3::text::timestamptz,$4::text::numeric,$5::text::numeric) ON CONFLICT(subject_kind,subject_id,billing_period) DO UPDATE SET high_water_mark=EXCLUDED.high_water_mark,credit_num=EXCLUDED.credit_num,credit_den=EXCLUDED.credit_den RETURNING subject_id",&[&machine,&period,&end.to_rfc3339(),&next_credit_num,&next_credit_den]).await?;
            } else {
                let window = outage_window.context("retained maximal outage")?;
                let key = format!("rate_outage:{machine}:{}", window.0.to_rfc3339());
                self.exit_deficiency(
                    machine,
                    "rate_outage",
                    (pricing::outage_close_minor(&terms, window.0, window.1)?, 0),
                    &key,
                    Some(window),
                )
                .await?;
                self.rows("INSERT INTO provisiond.meter_totals(subject_kind,subject_id,billing_period,high_water_mark) VALUES('machine',$1::text::uuid,$2,$3::text::timestamptz) ON CONFLICT(subject_kind,subject_id,billing_period) DO UPDATE SET high_water_mark=EXCLUDED.high_water_mark RETURNING subject_id",&[&machine,&period,&end.to_rfc3339()]).await?;
            }
            start = end;
        }
        Ok(())
    }
    async fn exit_deficiency(
        &mut self,
        machine: &str,
        cause: &str,
        valuation: (i64, u128),
        key: &str,
        window: Option<(DateTime<Utc>, DateTime<Utc>)>,
    ) -> Result<()> {
        let (native, clamped) = valuation;
        // STO-37: a no-rate native cost has no satoshi-origin clamp.
        let clamped = (cause == "clamp_overflow").then(|| clamped.to_string());
        // LDG-66/STO-37: opening evidence comes from the current rate in the
        // producing statement, independently of LDG-38 historical usage pricing.
        // Outage rows always carry null; ON CONFLICT never backfills a null.
        let from = window.map(|v| v.0);
        let until = window.map(|v| v.1);
        self.rows("INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,subject_kind,subject_id,operation_id,cause,native_minor,currency,clamped_sats,rate_num,rate_den,idempotency_key,absorbed_seconds,absorbed_from,absorbed_until) SELECT m.provider_account,m.id,'machine',m.id,COALESCE((SELECT id FROM provisiond.operations WHERE machine_id=m.id ORDER BY created_at DESC LIMIT 1),m.id),$2,$3,m.native_terms->'offer'->>'currency',$4::text::numeric,CASE WHEN $2<>'rate_outage' AND r.available THEN (r.value->>'rate_num')::bigint END,CASE WHEN $2<>'rate_outage' AND r.available THEN (r.value->>'rate_den')::bigint END,$5,CASE WHEN $6::text IS NULL THEN 0 ELSE ceil(extract(epoch FROM $7::text::timestamptz-$6::text::timestamptz))::bigint END,$6::text::timestamptz,$7::text::timestamptz FROM provisiond.machines m LEFT JOIN provisiond.current_rates r ON r.currency=m.native_terms->'offer'->>'currency' WHERE m.id=$1::text::uuid ON CONFLICT(idempotency_key) DO NOTHING RETURNING id",&[&machine,&cause,&native,&clamped,&key,&from.map(|v|v.to_rfc3339()),&until.map(|v|v.to_rfc3339())]).await?;
        Ok(())
    }
}

// LDG-38/74: the scheduled stop can precede the gone-write that closes the increment.
fn exit_boundary(
    state: &str,
    effective_date: Option<DateTime<Utc>>,
    observed_gone: DateTime<Utc>,
) -> DateTime<Utc> {
    if state == "cancellation_scheduled" {
        observed_gone.min(effective_date.unwrap_or(observed_gone))
    } else {
        observed_gone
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

/// LDG-31: split a computed debit into what the reservation covers and the exact remainder.
fn clamp_debit(computed: u128, reserved: i64) -> Result<(i64, u128)> {
    let reserved = u128::try_from(reserved).context("negative commitment reserved_sats")?;
    let debit = computed.min(reserved);
    Ok((i64::try_from(debit)?, computed - debit))
}

/// LDG-72: a rounding-credit component from its `numeric` text. `numeric` keeps the scale it was
/// stored with, so a whole number may carry a zero fraction, as in `1.00`. Anything else that is not
/// a nonnegative whole number is refused.
fn whole_numeric(text: &str) -> Result<BigNat> {
    let whole = match text.split_once('.') {
        Some((whole, zeros)) if !zeros.is_empty() && zeros.bytes().all(|b| b == b'0') => whole,
        _ => text,
    };
    BigNat::from_decimal(whole).map_err(|_| anyhow::anyhow!("meter rounding credit out of range"))
}

/// LDG-38: compute `(posted_debit, next_credit_num, next_credit_den)` via the compiled Lean
/// `Provisiond.Meter` guard with exact reduced rational credit in `[0, 1)`. The debit is unclamped
/// and unbounded by the wire. It fits a `u128` for every increment whose native cost fits a
/// `bigint`, which the caller has checked: margin and haircut each at most double that cost, and
/// the rate multiplies it by less than 2^63, so the debit is below 2^128.
async fn meter_step_guard(
    micros: i64,
    rate_num: &BigNat,
    rate_den: &BigNat,
    credit_num_text: &str,
    credit_den_text: &str,
) -> Result<(u128, String, String)> {
    let micros = u64::try_from(micros).context("negative elapsed microseconds")?;
    let exact_num = rate_num.mul(&BigNat::from_u64(micros));
    let exact_den = rate_den.mul(&BigNat::from_u64(1_000_000));
    let credit_num = whole_numeric(credit_num_text)?;
    let credit_den = whole_numeric(credit_den_text)?;
    let req = provisiond_guard_ffi::MeterStepRequest {
        exact_num,
        exact_den,
        credit_num,
        credit_den,
    };
    let resp = provisiond_guard_ffi::meter_step_async(&req)
        .await
        .map_err(|err| match err {
            provisiond_guard_ffi::Error::Domain => {
                anyhow::anyhow!("meter rounding credit out of range")
            }
            other => anyhow::Error::new(other),
        })?;
    Ok((
        resp.posted_debit
            .to_u128()
            .context("posted usage debit range")?,
        resp.next_credit_num.to_decimal(),
        resp.next_credit_den.to_decimal(),
    ))
}

pub(super) fn parse_pg_time(s: &str) -> Result<DateTime<Utc>> {
    let mut s = s.replace(' ', "T");
    if s.ends_with("+00") {
        s.push_str(":00");
    }
    Ok(DateTime::parse_from_rfc3339(&s)?.with_timezone(&Utc))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ldg38_scheduled_meter_boundary_clips_gone_even_behind_the_first_unit_mark() {
        let instant = |seconds| DateTime::from_timestamp(seconds, 0).unwrap();
        let (expiry, mark, after_grace) = (instant(100), instant(110), instant(120));
        let stop = exit_boundary("cancellation_scheduled", Some(expiry), after_grace);
        assert_eq!(stop, expiry);
        assert!(stop <= mark);
        assert_eq!(
            exit_boundary("cancellation_scheduled", Some(expiry), instant(90)),
            instant(90)
        );
        assert_eq!(
            exit_boundary("cancellation_scheduled", None, after_grace),
            after_grace
        );
        assert_eq!(
            exit_boundary("running", Some(expiry), after_grace),
            after_grace
        );
    }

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

    async fn meter_step(
        micros: i64,
        rate_num: i64,
        rate_den: i64,
        credit_num: &str,
        credit_den: &str,
    ) -> Result<(u128, String, String)> {
        let nat = |v| BigNat::from_u64(u64::try_from(v).unwrap());
        meter_step_guard(
            micros,
            &nat(rate_num),
            &nat(rate_den),
            credit_num,
            credit_den,
        )
        .await
    }

    /// Meter `micros` of an offer at `price` every `period` seconds, from no credit.
    async fn meter_offer(
        price: &str,
        period: i64,
        [margin, haircut]: [i64; 2],
        [num, den]: [i64; 2],
        micros: i64,
    ) -> (u128, String, String) {
        let offer = json!({"currency":"USD","recurring_price":price,"period_seconds":period});
        let rate = json!({"currency":"USD","minor_scale":2,"margin_bps":margin,
            "haircut_bps":haircut,"rate_num":num,"rate_den":den});
        let (rate_num, rate_den) = pricing::customer_rate(&offer, &json!({}), &rate).unwrap();
        meter_step_guard(micros, &rate_num, &rate_den, "0", "1")
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn ldg31_ldg38_meters_a_bigint_rate_whose_customer_rate_passes_bigint() {
        const THREE_HOURS: i64 = 3 * 3600 * 1_000_000;
        // One cent an hour and 10% margin: 98_999_999_999_999_999_989/36_000 satoshis per second.
        let rate = [8_999_999_999_999_999_999, 1];
        let (posted, num, den) = meter_offer("0.01", 3600, [1000, 0], rate, THREE_HOURS).await;
        assert_eq!(posted, 29_699_999_999_999_999_997);
        assert_eq!((&*num, &*den), ("3", "10"));
        assert_eq!(
            clamp_debit(posted, 12).unwrap(),
            (12, 29_699_999_999_999_999_985)
        );
        // The mirror image: 11/323_999_999_999_999_999_964_000 satoshis per second.
        let (posted, num, den) =
            meter_offer("0.01", 3600, [1000, 0], [1, rate[0]], THREE_HOURS).await;
        assert_eq!(posted, 1);
        assert_eq!(
            (&*num, &*den),
            ("89999999999999999957", "89999999999999999990")
        );
        // The highest price, surcharges and rate for one whole period: past i128, within u128.
        let (posted, ..) = meter_offer(
            "92233720368547758.07",
            2_678_400,
            [10_000, 10_000],
            [i64::MAX, 1],
            2_678_400_000_000,
        )
        .await;
        assert_eq!(posted, 4 * (i64::MAX as u128).pow(2));
        assert!(posted > i128::MAX as u128);
    }

    #[tokio::test]
    async fn ldg31_clamps_usage_beyond_the_wire_and_bigint_ranges() {
        const THREE_HOURS: i64 = 3 * 3600 * 1_000_000;
        for (rate, computed) in [
            (1_000_000_000_000, 10_800_000_000_000_000_u128),
            (2_750_000_000_000_000, 29_700_000_000_000_000_000),
            (i64::MAX, 10_800 * i64::MAX as u128),
        ] {
            let (posted, num, den) = meter_step(THREE_HOURS, rate, 1, "0", "1").await.unwrap();
            assert_eq!((posted, &*num, &*den), (computed, "0", "1"));
            assert!(posted > crate::wire::SAFE_INTEGER as u128);
            assert_eq!(clamp_debit(posted, 12).unwrap(), (12, computed - 12));
        }
        assert_eq!(clamp_debit(11, 12).unwrap(), (11, 0));
        assert_eq!(clamp_debit(12, 12).unwrap(), (12, 0));
        assert!(clamp_debit(1, -1).is_err());
    }

    #[tokio::test]
    async fn ldg72_whole_valued_numeric_credit_is_spent_exactly() {
        for (text, value) in [
            ("0", 0),
            ("0.00", 0),
            ("0.000", 0),
            ("1", 1),
            ("1.00", 1),
            ("2.00", 2),
            ("001.00", 1),
            ("120.0", 120),
        ] {
            assert_eq!(whole_numeric(text).unwrap(), BigNat::from_u64(value));
        }
        for text in [
            "",
            " ",
            " 1",
            "1 ",
            "1.00 ",
            ".",
            "1.",
            ".0",
            ".00",
            "1.5",
            "1.50",
            "0.01",
            "1.0.0",
            "-1",
            "-1.00",
            "-0",
            "-0.0",
            "+1",
            "1e2",
            "NaN",
            "Infinity",
            "-Infinity",
        ] {
            let error = whole_numeric(text).unwrap_err().to_string();
            assert!(error.contains("rounding credit out of range"), "{text:?}");
        }
        // Half a satoshi of usage spends the stored 1.00/2.00 and posts nothing.
        let spent = meter_step(500_000, 1, 1, "1.00", "2.00").await.unwrap();
        assert_eq!(spent, (0, "0".to_owned(), "1".to_owned()));
        for (num, den) in [("0.5", "1"), ("1.00", "1.00"), ("0.00", "0.00")] {
            assert!(meter_step(500_000, 1, 1, num, den).await.is_err());
        }
    }

    #[tokio::test]
    async fn ldg38_meter_step_guard_reduces_credit_and_rejects_out_of_range_credit() {
        let (posted, cn, cd) = meter_step(500_000, 1, 1, "0", "1").await.unwrap();
        assert_eq!(posted, 1);
        assert_eq!(cn, "1");
        assert_eq!(cd, "2");

        // Second 0.5s consumes the 1/2 credit cleanly -> posted 0, credit 0/1.
        let (posted, cn, cd) = meter_step(500_000, 1, 1, &cn, &cd).await.unwrap();
        assert_eq!(posted, 0);
        assert_eq!(cn, "0");
        assert_eq!(cd, "1");

        // Out-of-range credit is rejected fail-closed.
        let err = meter_step(500_000, 1, 1, "1", "1").await.unwrap_err();
        assert!(
            err.to_string()
                .contains("meter rounding credit out of range")
        );
        let err = meter_step(500_000, 1, 1, "-1", "2").await.unwrap_err();
        assert!(
            err.to_string()
                .contains("meter rounding credit out of range")
        );
    }
}
