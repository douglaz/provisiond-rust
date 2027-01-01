//! OPS-43 step 8, API-63, OPS-27: the order licence, and the details of a verified machine.
use super::Claim;
use crate::{ledger, store::Transaction};
use anyhow::{Context, Result};
use serde_json::{Value, json};

impl Transaction {
    /// OPS-43 step 8, API-63: both contending rows precede the operation claim guard.
    /// CNF-281: retain the dispatch channel atomically with the correlator and licence.
    pub(in crate::engine) async fn license_order(
        &mut self,
        c: &Claim,
        channel: &str,
        without_correlator: bool,
    ) -> Result<bool> {
        anyhow::ensure!(
            self.engine_fenced,
            "engine-only transaction requires generation fence"
        );
        let account: String = self
            .rows(
                "SELECT provider_account FROM provisiond.operations WHERE id=$1::text::uuid",
                &[&c.id],
            )
            .await?
            .first()
            .context("operation missing")?
            .get(0);
        let rows=self.rows("SELECT status FROM provisiond.provider_account_status WHERE provider_account=$1 FOR UPDATE",&[&account]).await?;
        let status = rows
            .first()
            .map(|r| r.get::<_, String>(0))
            .unwrap_or_else(|| "account_unreachable".into());
        if self.rows("UPDATE provisiond.provider_account_status SET status=status WHERE provider_account=$1 AND status='healthy' RETURNING provider_account",&[&account]).await?.is_empty(){return Err(crate::wire::Error::conflicting(if status=="terminated"{crate::wire::Reason::AccountTerminated}else{crate::wire::Reason::State},"provider account unavailable",status!="terminated").into());}
        if self.rows("UPDATE provisiond.tenants SET status=status WHERE id=$1 AND status<>'suspended' RETURNING id",&[&c.tenant]).await?.is_empty(){return Err(crate::wire::Error::conflict(crate::wire::Reason::TenantSuspended).into());}
        // D-152: the caps are read again under the row lock that this licence holds, so the create that
        // leaves is counted before another one can be.
        let offer = self
            .rows(
                "SELECT (request_summary#>'{offer,accepted_terms,offer}')::text
                 FROM provisiond.operations WHERE id=$1::text::uuid",
                &[&c.id],
            )
            .await?[0]
            .get::<_, Option<String>>(0);
        let offer = serde_json::from_str(offer.as_deref().unwrap_or("null"))?;
        // OPS-53: use the accepted minimum and the database clock in the licence transaction.
        let ready = self.rows(
            "SELECT CASE WHEN request_summary#>>'{offer,machine_kind}'='bare_metal' THEN COALESCE(
                 (request_summary->>'ready_by')::timestamptz >= clock_timestamp() +
                 (request_summary#>>'{offer,accepted_terms,offer,min_ready_seconds}')::bigint * interval '1 second',false)
                 ELSE true END FROM provisiond.operations WHERE id=$1::text::uuid FOR UPDATE",
            &[&c.id],
        ).await?[0].get::<_, bool>(0);
        if !ready {
            return Err(crate::wire::not_ready_in_time().into());
        }
        self.room_for(&account, Some(&c.id), &offer).await?;
        if without_correlator {
            // PRV-26/32/33: a pay-first create has no correlator. For a per-order key,
            // this licence reserves capacity before upload, and the fingerprint is written separately.
            return Ok(!self.rows(
                "UPDATE provisiond.operations SET
                   about_to_order_at=COALESCE(about_to_order_at,transaction_timestamp()),
                   revision=revision+CASE WHEN about_to_order_at IS NULL THEN 1 ELSE 0 END,
                   updated_at=CASE WHEN about_to_order_at IS NULL THEN clock_timestamp() ELSE updated_at END
                 WHERE id=$1::text::uuid AND status='running' AND kind='create' AND claim_number=$2
                 RETURNING id",
                &[&c.id, &c.number],
            ).await?.is_empty());
        }
        let rows = self
            .rows(
                "UPDATE provisiond.operations SET
                   correlator_kind=COALESCE(correlator_kind,'operation_uuid'),
                   correlator_value=COALESCE(correlator_value,id::text),
                   request_summary=jsonb_set(request_summary,'{correlator}',jsonb_build_object(
                     'kind',COALESCE(correlator_kind,'operation_uuid'),
                     'value',COALESCE(correlator_value,id::text),'channel',$3::text)),
                   about_to_order_at=COALESCE(about_to_order_at,transaction_timestamp()),
                   revision=revision+CASE WHEN about_to_order_at IS NULL THEN 1 ELSE 0 END,
                   updated_at=CASE WHEN about_to_order_at IS NULL THEN clock_timestamp() ELSE updated_at END
                 WHERE id=$1::text::uuid AND status='running' AND kind='create' AND claim_number=$2
                   AND (about_to_order_at IS NULL OR request_summary #>> '{correlator,channel}' = $3)
                 RETURNING id",
                &[&c.id, &c.number, &channel],
            )
            .await?;
        Ok(!rows.is_empty())
    }
}
impl Transaction {
    /// OPS-27/WIR-11/STO-48: persist the read's instant with the verified state.
    /// LDG-38/39/72: the first seed separately uses this billable creation's instant.
    pub(in crate::engine) async fn attach_details(
        &mut self,
        c: &Claim,
        machine: &Value,
        observed_at: &chrono::DateTime<chrono::Utc>,
    ) -> Result<()> {
        let rows=self.rows("SELECT o.machine_id::text,o.request_summary::text,m.first_unit_debit_id IS NOT NULL,m.state_observed_at IS NOT NULL,COALESCE(t.status,'active'),s.status IS NOT DISTINCT FROM 'terminated' FROM provisiond.operations o JOIN provisiond.machines m ON m.id=o.machine_id LEFT JOIN provisiond.tenants t ON t.id=o.tenant_id LEFT JOIN provisiond.provider_account_status s ON s.provider_account=o.provider_account WHERE o.id=$1::text::uuid AND o.status='succeeded'",&[&c.id]).await?;
        let Some(row) = rows.first() else {
            return Ok(());
        };
        if row.get::<_, bool>(3) {
            return Ok(());
        }
        let id: String = row.get(0);
        let summary: Value = serde_json::from_str(&row.get::<_, String>(1))?;
        let terms = &summary["offer"]["accepted_terms"];
        self.rows("UPDATE provisiond.machines SET native_terms=$2::text::jsonb WHERE id=$1::text::uuid AND native_terms IS NULL RETURNING id",&[&id,&terms.to_string()]).await?;
        let offer = &terms["offer"];
        let rate: Value = serde_json::from_str(
            &self
                .rows(
                    "SELECT COALESCE((SELECT jsonb_build_object('value',value,'available',available) FROM provisiond.current_rates WHERE currency=$1),'null'::jsonb)::text",
                    &[&offer["currency"].as_str()],
                )
                .await?[0]
                .get::<_, String>(0),
        )?;
        let descriptor = self
            .effective_descriptor(summary["provider_account"].as_str().context("account")?)
            .await?;
        let pay_first = crate::pricing::pay_first(&descriptor);
        let (rate, paid_expiry) = if pay_first {
            let expiry = machine["expires"]
                .as_str()
                .context("provider paid expiry")?;
            chrono::DateTime::parse_from_rfc3339(expiry)?;
            (
                json!({"available":true,"value":terms["rate"]}),
                Some(expiry),
            )
        } else {
            (rate, None)
        };
        // LDG-33/40: settle the accepted effect even without a current rate,
        // but halt re-derivation rather than publishing a stale-rate runway.
        let price = if rate["available"] == true {
            Some(
                self.protected_runway_price(&id, offer, &descriptor, &rate["value"])
                    .await?,
            )
        } else {
            None
        };
        let customer_num = price.as_ref().map(|p| p.per_second_num);
        let customer_den = price.as_ref().map(|p| p.per_second_den);
        let protected = price.as_ref().map(|p| p.wind_sats);
        let seconds = summary["offer"]["billing_unit_seconds"]
            .as_i64()
            .context("unit seconds")?;
        let seed_seconds = if row.get::<_, bool>(2) { seconds } else { 0 };
        let observed_at = observed_at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true);
        let state = if pay_first {
            "cancellation_scheduled"
        } else {
            machine["state"].as_str().unwrap_or("unknown")
        };
        // PRV-26/32: a provider read attests the exact transaction match. A
        // manual observation has no such match and cannot license a Robot write.
        let robot = descriptor["kind"] == crate::terms::ROBOT;
        let restriction = robot
            .then(|| machine["provider_restricted"].as_bool())
            .flatten();
        let (correlator_kind, correlator) = if robot {
            ("ssh_key_fingerprint", machine["correlator"].as_str())
        } else {
            ("operation_uuid", (!pay_first).then_some(c.id.as_str()))
        };
        self.rows("UPDATE provisiond.machines SET name=$2,region=$3,public_ips=$4::text::jsonb,state=$5,state_observed_at=$11::text::timestamptz,
            provider_restricted=COALESCE($14,provider_restricted),provider_observed_at=CASE
                WHEN $14::boolean IS NOT NULL THEN $11::text::timestamptz ELSE provider_observed_at END,
            correlator_kind=CASE WHEN $6::text IS NOT NULL THEN $13::text END,correlator_value=$6,customer_rate_num=$7,customer_rate_den=$8,protected_sats=$9,meter_seed_at=transaction_timestamp()+$10::bigint*interval '1 second',effective_cancellation_date=COALESCE($12::text::timestamptz,effective_cancellation_date) WHERE id=$1::text::uuid AND state_observed_at IS NULL RETURNING id",&[&id,&machine["name"].as_str(),&machine["region"].as_str(),&machine["public_ips"].to_string(),&state,&correlator,&customer_num,&customer_den,&protected,&seed_seconds,&observed_at,&paid_expiry,&correlator_kind,&restriction]).await?;
        self.rows("INSERT INTO provisiond.meter_totals(subject_kind,subject_id,billing_period,high_water_mark) SELECT 'machine',id,to_char(transaction_timestamp() AT TIME ZONE 'UTC','YYYY-MM'),meter_seed_at FROM provisiond.machines WHERE id=$1::text::uuid ON CONFLICT DO NOTHING RETURNING subject_id",&[&id]).await?;
        if price.is_some() {
            // LDG-33, ADR-0033: derive initial runway_until via the compiled Lean guard inside
            // this transaction using Postgres's exact transaction_timestamp().
            let runway_rows = self
                .rows(
                    "SELECT transaction_timestamp(),m.meter_seed_at,c.reserved_sats,m.customer_rate_num,m.customer_rate_den,m.protected_sats FROM provisiond.machines m JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open' WHERE m.id=$1::text::uuid",
                    &[&id],
                )
                .await?;
            if let Some(runway_row) = runway_rows.first()
                && let (Some(rate_num), Some(rate_den), Some(protected)) = (
                    runway_row.get::<_, Option<i64>>(3),
                    runway_row.get::<_, Option<i64>>(4),
                    runway_row.get::<_, Option<i64>>(5),
                )
            {
                let (runway_until, _) = ledger::runway::derive_runway_guard(
                    runway_row.get(0),
                    runway_row.get(1),
                    runway_row.get(2),
                    protected,
                    rate_num,
                    rate_den,
                )
                .await?;
                self.rows(
                        "UPDATE provisiond.machines SET runway_until=$2 WHERE id=$1::text::uuid RETURNING id",
                        &[&id, &runway_until],
                    )
                    .await?;
            }
        }
        // OPS-27/API-58/SEC-45: an earlier suspension must also cancel a paid delivery.
        if row.get::<_, String>(4) == "suspended" {
            self.enqueue_cleanup(&id, "tenant_suspended").await?;
        }
        // API-63/OPS-36: the termination released this create's account before the machine was known.
        if row.get::<_, bool>(5) {
            self.enqueue_cleanup(&id, "late_attach_cleanup").await?;
        }
        Ok(())
    }
}
