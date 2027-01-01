//! OPS-27/29/30/33/36, STO-3/19: evidence transitions, never worker claims.
use super::Claim;
use super::pay_first::record::{PayFirstResolution, check_payer_evidence, check_resolution};
use crate::{ledger, pricing, store::Transaction};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};

#[derive(Clone)]
pub struct Resolution {
    pub id: String,
    pub tenant: String,
    pub verb: String,
    pub resolver: String,
    pub automatic: bool,
    pub evidence: Value,
    pub machine: Value,
    pub earliest_date: Option<String>,
    pub observed_at: chrono::DateTime<chrono::Utc>,
}
impl Transaction {
    /// STO-52/OPS-39: insert/index arbitration is the dedup; joining adds a set member.
    pub(in crate::engine) async fn enqueue_cleanup(
        &mut self,
        machine: &str,
        reason: &str,
    ) -> Result<String> {
        let rows=self.rows("INSERT INTO provisiond.episodes(machine_id,key,reasons,state) VALUES($1::text::uuid,'delete',jsonb_build_array($2::text),'attempting') ON CONFLICT(machine_id,key) WHERE state<>'closed' DO NOTHING RETURNING id::text",&[&machine,&reason]).await?;
        let Some(row) = rows.first() else {
            return Ok(self.rows("UPDATE provisiond.episodes SET reasons=CASE WHEN reasons ? $2 THEN reasons ELSE reasons||jsonb_build_array($2::text) END WHERE machine_id=$1::text::uuid AND key='delete' AND state<>'closed' RETURNING id::text",&[&machine,&reason]).await?.first().context("open cleanup episode")?.get(0));
        };
        let episode: String = row.get(0);
        let id: String = self.rows("INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,provider_account,request,request_summary,correlation_id,requested_by,system_reason,episode_id) SELECT tenant_id,$2,'delete','queued',id,provider_account,'{}',jsonb_build_object('kind','delete','machine_id',id,'provider_account',provider_account,'external_id',external_id),gen_random_uuid()::text,'system',$3,$4::text::uuid FROM provisiond.machines WHERE id=$1::text::uuid RETURNING id::text",&[&machine,&format!("cleanup:{episode}"),&reason,&episode]).await?[0].get(0);
        self.rows("UPDATE provisiond.episodes SET current_operation_id=$2::text::uuid WHERE id=$1::text::uuid RETURNING id",&[&episode,&id]).await?;
        Ok(episode)
    }
    /// OPS-53: release money even when the order or installation is in progress.
    pub(super) async fn release_ready_by(&mut self, id: &str, tenant: &str) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "engine resolution requires generation fence"
        );
        ledger::serialize(self, &[tenant]).await?;
        let error = crate::wire::not_ready_in_time().0.to_string();
        let rows = self.rows(
            "UPDATE provisiond.operations o SET installation_request=NULL,
                status=CASE WHEN status='queued' AND about_to_order_at IS NULL THEN 'failed' ELSE status END,
                request=CASE WHEN status='queued' AND about_to_order_at IS NULL THEN NULL ELSE request END,
                error=$3::text::jsonb || jsonb_build_object('details', COALESCE(o.error->'details','{}') || ($3::text::jsonb->'details')),
                revision=revision+1,updated_at=clock_timestamp()
             WHERE id=$1::text::uuid AND tenant_id=$2 AND kind='create' AND resolution IS NULL
                AND status IN ('queued','running','needs_reconciliation')
                AND clock_timestamp()>=(request_summary->>'ready_by')::timestamptz
                AND COALESCE(error#>>'{details,reason}','')<>'not_ready_in_time'
             RETURNING commitment_id::text,status",
            &[&id, &tenant, &error],
        ).await?;
        let Some(row) = rows.first() else {
            return Ok(false);
        };
        let commitment: Option<String> = row.get(0);
        if row.get::<_, &str>(1) == "failed" {
            self.release_create(id, commitment.as_deref()).await?;
            return Ok(true);
        }
        self.release_open_create(commitment).await
    }

    /// OPS-33: release money only. STO-58's exclusion survives an unresolved outcome.
    pub(in crate::engine) async fn release_negative(
        &mut self,
        id: &str,
        tenant: &str,
    ) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "engine resolution requires generation fence"
        );
        ledger::serialize(self, &[tenant]).await?;
        // OPS-33/PRV-51: protect a matched payment during its delivery wait
        // and keep protecting a known in-progress or delivered machine.
        let rows=self.rows("UPDATE provisiond.operations SET resolution_attempted_at=clock_timestamp(),installation_request=NULL WHERE id=$1::text::uuid AND tenant_id=$2 AND status='needs_reconciliation' AND kind='create' AND resolution IS NULL AND COALESCE(error->'details'->'reconciliation'->>'in_progress','false')<>'true' AND COALESCE(error->'details'->'reconciliation'->>'single_match','false')<>'true' AND NOT (COALESCE(error->'details'->'reconciliation'->>'authoritative','false')='true' AND COALESCE(error->'details'->'reconciliation'->>'matches','0')='1')
             AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_steps s WHERE s.operation_id=$1::text::uuid AND (
                (s.step='delivery' AND s.outcome->>'status'='delivered') OR
                (s.step='resolution_read' AND (s.outcome->>'recorded_invoice_paid'='true'
                    OR s.outcome->>'recorded_payment_seen'='true')
                    AND jsonb_typeof(s.outcome->'machine')='object')))
             AND NOT COALESCE((SELECT COALESCE((s.outcome->>'matched_in_progress')::boolean,
                                               s.step='delivery_in_progress')
                FROM provisiond.pay_first_steps s
                WHERE s.operation_id=$1::text::uuid AND s.step IN ('resolution_read','delivery_in_progress')
                ORDER BY s.sequence DESC LIMIT 1),false)
             AND NOT EXISTS (SELECT 1 FROM provisiond.provider_accounts a
                WHERE a.account=operations.provider_account AND CASE WHEN a.descriptor->>'kind'='lnvps' THEN
                clock_timestamp() < (SELECT min(s.recorded_at) FROM provisiond.pay_first_steps s
                    WHERE s.operation_id=$1::text::uuid AND
                        ((s.step='payment' AND s.outcome->>'status'='paid') OR
                         (s.step='resolution_read' AND s.outcome->>'recorded_invoice_paid'='true')))
                    + (a.descriptor->>'delivery_seconds')::bigint*interval '1 second'
                ELSE false END)
             RETURNING commitment_id::text",&[&id,&tenant]).await?;
        self.release_open_create(rows.first().map(|r| r.get(0)))
            .await
    }

    async fn release_open_create(&mut self, commitment: Option<String>) -> Result<bool> {
        let Some(commitment) = commitment else {
            return Ok(false);
        };
        let closed = self.rows("UPDATE provisiond.commitments SET state='closed',reserved_sats=0,closed_at=clock_timestamp(),version=version+1 WHERE id=$1::text::uuid AND state='open' RETURNING id",&[&commitment]).await?;
        Ok(!closed.is_empty())
    }
    /// OPS-27/STO-19: caller already owns an engine fence or API receipt transaction.
    /// A lost-reply repeat short-circuits before money; no claim-number predicate.
    pub(in crate::engine) async fn resolve(&mut self, r: &Resolution) -> Result<bool> {
        let result = self.resolve_inner(r).await;
        self.spoil(result.is_err());
        result
    }
    async fn resolve_inner(&mut self, r: &Resolution) -> Result<bool> {
        ledger::serialize(self, &[&r.tenant]).await?;
        let status = match r.verb.as_str() {
            "observed" | "applied" => "succeeded",
            "absent" | "not_applied" | "abandoned" => "failed",
            _ => anyhow::bail!("unsupported resolution"),
        };
        let result = if r.verb == "observed" {
            json!({"external_id":r.machine["external_id"]})
        } else if r.verb == "applied" && r.automatic && r.evidence["scheduled"].is_object() {
            json!({})
        } else {
            Value::Null
        };
        let rows = self
            .rows(
                "SELECT kind,provider_account,commitment_id::text,request_summary::text,error::text,
                    installation_step,installation_attempt,
                    EXISTS(SELECT 1 FROM provisiond.commitments c WHERE c.id=operations.commitment_id AND c.state='open')
                        AS reserve_open,
                    restore_markers_untrusted
             FROM provisiond.operations WHERE id=$1::text::uuid AND tenant_id=$2
               AND status='needs_reconciliation' AND resolution IS NULL
               AND ((kind='create' AND $3 IN ('observed','absent','abandoned'))
                    OR (kind='delete' AND $3 IN ('applied','not_applied','abandoned'))) FOR UPDATE",
                &[&r.id, &r.tenant, &r.verb],
            )
            .await?;
        let Some(row) = rows.first() else {
            return Ok(false);
        };
        let kind: String = row.get(0);
        let summary: Value = if kind == "create" {
            serde_json::from_str(row.get(3))?
        } else {
            Value::Null
        };
        // OPS-52/53: only the witnessed start of the recorded attempt may attach an
        // included installation, and release and settlement serialize on this row.
        let included = summary["offer"]["accepted_terms"]["offer"]["included_install"].is_string();
        let old_error: Value = row
            .get::<_, Option<&str>>(4)
            .map(serde_json::from_str)
            .transpose()?
            .unwrap_or_default();
        let expired = old_error["details"]["reason"] == "not_ready_in_time";
        // OPS-52: the start decides about the deadline; the read of the server came later.
        let ready_at = r.evidence["started_at"]
            .as_str()
            .filter(|_| included && r.automatic)
            .and_then(|at| chrono::DateTime::parse_from_rfc3339(at).ok())
            .map_or(r.observed_at, |at| at.to_utc());
        if kind == "create"
            && r.verb == "observed"
            && (included || summary["ready_by"].is_string())
            && (expired
                || !row.get::<_, bool>(7)
                || row.get::<_, bool>(8)
                || crate::wire::ready_by(&summary).is_none_or(|instant| {
                    chrono::DateTime::parse_from_rfc3339(instant)
                        .is_ok_and(|deadline| ready_at >= deadline)
                })
                || included
                    && (row.get::<_, Option<&str>>(5) != Some("restarting")
                        || r.evidence["installation_attempt"].as_i64()
                            != row.get::<_, Option<i32>>(6).map(i64::from)
                        || r.machine["external_id"] != summary["external_id"]
                        || !r.automatic))
        {
            return Ok(false);
        }
        let pay_first =
            pricing::pay_first(&summary["offer"]["accepted_terms"]["pricing_descriptor"]);
        // OPS-27, PRV-51: no pass resolves a pay-first create, whatever its account's descriptor says now.
        if pay_first && r.automatic {
            return Ok(false);
        }
        let payer = Some(&r.evidence["payer_evidence"]).filter(|payer| !payer.is_null());
        let history = if pay_first {
            let mut history = self.pay_first_history(&r.id).await?;
            if r.verb != "observed" {
                history["unpaid_expiry_read"] = self.pay_first_expiry_proof(&r.id).await?;
            }
            history
        } else {
            Value::Null
        };
        let mut evidence = r.evidence.clone();
        let proof = if pay_first {
            let proof = match payer {
                Some(payer) => {
                    let reads = self.pay_first_payment_reads(&r.id).await?;
                    check_payer_evidence(&history, &reads, payer, r.observed_at)?
                }
                None => check_resolution(&history, &r.verb, &r.machine["external_id"])?,
            };
            match &proof {
                PayFirstResolution::Observed { read, .. } => {
                    evidence["provider_read"] = read.clone()
                }
                PayFirstResolution::Released(msat, read) => {
                    evidence["provider_read"] = (*read).clone();
                    evidence["operator_deficiency_msat"] = json!(msat);
                }
            }
            Some(proof)
        } else {
            None
        };
        // OPS-13: keep the original delivery evidence while replacing the
        // waiting message with the auction's terminal outcome.
        let auction = r.automatic && r.evidence["source"] == "auction_transactions";
        let final_error = if auction {
            evidence["initial_error"] = old_error.clone();
            if r.verb == "observed" {
                None
            } else {
                let (message, accepted) = if evidence["order_cancelled"] == true {
                    ("the provider cancelled the order", Some(true))
                } else if evidence["order_never_sent"] == true {
                    ("the order request never left", Some(false))
                } else if evidence["direct_absence"] == true {
                    ("the delivered server is absent", Some(true))
                } else {
                    ("the auction order is absent", None)
                };
                Some(if expired {
                    old_error.to_string()
                } else {
                    crate::wire::Error::new(
                        "provider",
                        message,
                        false,
                        json!({"accepted":accepted}),
                    )
                    .0
                    .to_string()
                })
            }
        } else {
            None
        };
        // STO-19: include the provider proof in the original write-once resolution.
        self.rows(
            "UPDATE provisiond.operations SET status=$3,resolution=$4,resolved_by=$5,
             resolution_evidence=$6::text::jsonb,resolved_at=transaction_timestamp(),
             result=$7::text::jsonb,installation_request=NULL,installation_pins=NULL,error=CASE WHEN $8 THEN $9::text::jsonb ELSE error END,
             revision=revision+1,updated_at=clock_timestamp()
             WHERE id=$1::text::uuid AND tenant_id=$2 RETURNING id",
            &[
                &r.id,
                &r.tenant,
                &status,
                &r.verb,
                &r.resolver,
                &evidence.to_string(),
                &result.to_string(),
                &auction,
                &final_error,
            ],
        )
        .await?;
        if kind == "delete" {
            if r.verb == "applied" {
                let machine:String=self.rows("SELECT machine_id::text FROM provisiond.operations WHERE id=$1::text::uuid",&[&r.id]).await?[0].get(0);
                if r.automatic && r.evidence["scheduled"].is_object() {
                    self.record_cancellation(
                        &r.id,
                        &r.evidence["scheduled"],
                        &r.observed_at,
                        false,
                    )
                    .await?;
                } else {
                    self.record_gone(&machine, &r.observed_at).await?;
                }
                if r.automatic && r.evidence["scheduled"].is_null() {
                    self.record_visibility(&r.id, &r.observed_at).await?;
                }
            } else {
                self.delete_episode_state(
                    &r.id,
                    "failed",
                    if r.verb == "abandoned" {
                        Some("abandoned")
                    } else {
                        None
                    },
                )
                .await?;
            }
            return Ok(true);
        }
        let commitment: Option<String> = row.get(2);
        let account: String = row.get(1);
        if r.verb == "observed" {
            let (machine, observed_at) = match &proof {
                Some(PayFirstResolution::Observed { read, observed_at }) => {
                    (&read["machine"], *observed_at)
                }
                _ => (&r.machine, r.observed_at),
            };
            let external = machine["external_id"]
                .as_str()
                .context("observed identity")?;
            let c = Claim {
                id: r.id.clone(),
                tenant: r.tenant.clone(),
                kind,
                number: 0,
            };
            self.land_create(&c, external, r.earliest_date.as_deref())
                .await?;
            self.attach_details(&c, machine, &observed_at).await?;
            let released = self
                .rows(
                    "SELECT state FROM provisiond.commitments WHERE id=$1::text::uuid",
                    &[&commitment],
                )
                .await?[0]
                .get::<_, String>(0)
                != "open";
            if released && !pay_first {
                self.late_attach(&r.id, &r.tenant, &summary).await?;
            }
        } else {
            self.release_create(&r.id, commitment.as_deref()).await?;
            if let Some(payer) = payer.filter(|_| pay_first) {
                let reference = &r.evidence["operator_ref"];
                self.record_payer_evidence(&r.id, payer, &r.resolver, reference, &r.observed_at)
                    .await?;
            }
            if let Some(PayFirstResolution::Released(msat, _)) = proof {
                return self
                    .pay_first_deficiency(&r.id, &account, msat, None)
                    .await
                    .map(|()| true);
            }
            // LDG-39/67: abandonment absorbs both obligations. Absence requires
            // independent charged-fee/unit evidence, each considered separately.
            for (field, cause) in [
                ("setup_fee", "unrecoverable_setup_fee"),
                ("first_unit", "unrecoverable_first_unit"),
            ] {
                if r.verb == "abandoned" || r.evidence[format!("{field}_charged")] == true {
                    let charge = &summary[field];
                    if charge["native_minor"].as_i64().unwrap_or(0) > 0 {
                        self.order_deficiency(r, &account, cause, charge).await?;
                    }
                }
            }
        }
        if r.verb == "observed" && r.automatic {
            self.record_visibility(&r.id, &r.observed_at).await?;
        }
        Ok(true)
    }
    pub(in crate::engine) async fn record_visibility(
        &mut self,
        id: &str,
        observed: &chrono::DateTime<chrono::Utc>,
    ) -> Result<()> {
        self.rows("INSERT INTO provisiond.provider_observations(provider_account,operation_id,dispatched_at,observed_at) SELECT provider_account,id,COALESCE(about_to_order_at,write_started_at),$2::text::timestamptz FROM provisiond.operations WHERE id=$1::text::uuid AND COALESCE(about_to_order_at,write_started_at) IS NOT NULL AND COALESCE(about_to_order_at,write_started_at)<=$2::text::timestamptz ON CONFLICT DO NOTHING RETURNING operation_id",&[&id,&observed.to_rfc3339()]).await?;
        // PRV-36: a declaration breach widens sizing and remains visible to operators.
        let breach=self.rows("SELECT p.provider_account,extract(epoch FROM p.observed_at-p.dispatched_at)::text FROM provisiond.provider_observations p JOIN provisiond.provider_accounts a ON a.account=p.provider_account WHERE p.operation_id=$1::text::uuid AND extract(epoch FROM p.observed_at-p.dispatched_at)>(a.descriptor->>'visibility_seconds')::numeric",&[&id]).await?;
        if let Some(row) = breach.first() {
            self.trace(
                json!({"event":"provider_visibility_declaration_breached","operation":id,"provider_account":row.get::<_,String>(0),"observed_seconds":row.get::<_,String>(1)}),
            );
        }
        Ok(())
    }
    async fn order_deficiency(
        &mut self,
        r: &Resolution,
        account: &str,
        cause: &str,
        charge: &Value,
    ) -> Result<()> {
        // An absent order has no machine. Keep its operation as the subject.
        self.rows("INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,subject_kind,subject_id,absorbed_seconds,operation_id,cause,native_minor,currency,clamped_sats,rate_num,rate_den,idempotency_key) SELECT $1,NULL,'operation',$2::text::uuid,0,$2::text::uuid,$3,$4::bigint,$5,NULL,(value->>'rate_num')::bigint,(value->>'rate_den')::bigint,$6 FROM (VALUES(1)) one(n) LEFT JOIN provisiond.current_rates ON currency=$5 AND available ON CONFLICT(idempotency_key) DO NOTHING RETURNING id",&[&account,&r.id,&cause,&charge["native_minor"].as_i64(),&charge["currency"].as_str(),&format!("{cause}:{}",r.id)]).await?;
        Ok(())
    }
    async fn late_attach(&mut self, id: &str, tenant: &str, summary: &Value) -> Result<()> {
        let machine: String = self
            .rows(
                "SELECT machine_id::text FROM provisiond.operations WHERE id=$1::text::uuid",
                &[&id],
            )
            .await?[0]
            .get(0);
        let account = summary["provider_account"]
            .as_str()
            .context("provider account")?;
        let offer = &summary["offer"]["accepted_terms"]["offer"];
        let descriptor = self.effective_descriptor(account).await?;
        let rate = self
            .rows(
                "SELECT value::text FROM provisiond.current_rates WHERE currency=$1 AND available",
                &[&offer["currency"].as_str()],
            )
            .await?;
        let (_, available) = ledger::balance(self, tenant).await?;
        let floor = rate
            .first()
            .map(|row| -> Result<_> {
                let rate = serde_json::from_str(&row.get::<_, String>(0))?;
                pricing::wind_down_sats(offer, &descriptor, &rate)
            })
            .transpose()?;
        if let Some(floor) = floor.filter(|&sats| sats <= available) {
            self.rows("INSERT INTO provisiond.commitments(tenant_id,machine_id,operation_id,reserved_sats,state) VALUES($1,$2::text::uuid,$3::text::uuid,$4,'open') RETURNING id",&[&tenant,&machine,&id,&floor]).await?;
        } else {
            let basis = &summary["offer"]["accepted_terms"]["rate"];
            let cost = pricing::wind_down_native(offer, &descriptor, basis)?;
            self.rows("INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,subject_kind,subject_id,absorbed_seconds,operation_id,cause,native_minor,currency,clamped_sats,rate_num,rate_den,idempotency_key) SELECT $1,$2::text::uuid,'machine',$2::text::uuid,0,$3::text::uuid,'late_attach_cleanup',$4::bigint,$5,NULL,(value->>'rate_num')::bigint,(value->>'rate_den')::bigint,$6 FROM (VALUES(1)) one(n) LEFT JOIN provisiond.current_rates ON currency=$5 AND available ON CONFLICT(idempotency_key) DO NOTHING RETURNING id",&[&account,&machine,&id,&cost,&offer["currency"].as_str(),&format!("late_attach_cleanup:{id}")]).await?;
        }
        self.enqueue_cleanup(&machine, "late_attach_cleanup")
            .await?;
        ledger::balance(self, tenant).await?;
        Ok(())
    }
}
