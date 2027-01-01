//! STO-1/3/23/27, OPS-6/8/22, LDG-11/31/39: the operation queue's narrow atomic writes.
use super::DeleteRequest;
use crate::{
    ledger::{self, Entry},
    store::{self, CommitOutcome, Component, Transaction},
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};

#[derive(Clone, Debug)]
pub struct Claim {
    pub id: String,
    pub tenant: String,
    pub kind: String,
    pub number: i64,
}
#[derive(Clone)]
pub struct CreateRequest {
    pub tenant: String,
    pub scope_kind: String,
    pub scope_id: String,
    pub key: String,
    pub fingerprint: String,
    /// STO-33/35: admission-origin replay/readability duration, never renewed.
    pub receipt_seconds: i64,
    pub provider_account: String,
    pub channel: String,
    pub offer: String,
    pub offer_is_resource: bool,
    pub reserved_sats: i64,
    pub setup: Value,
    pub first_unit: Option<Value>,
    pub offer_snapshot: Value,
}
impl Component {
    /// LDG-70: a measured mismatch latches spending closed in the acknowledged
    /// audit transaction. Repair/re-enable is an offline operator responsibility.
    pub async fn audit_ledger(&self, tenant: &str) -> Result<()> {
        let mut tx = self.begin().await?;
        let valid = ledger::audit(&mut tx, tenant).await?;
        if !valid {
            tx.rows("UPDATE provisiond.spending_health SET ledger_valid=false WHERE singleton RETURNING singleton",&[]).await?;
        }
        ensure!(
            self.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
            "audit result unacknowledged"
        );
        ensure!(valid, "ledger audit mismatch; spending stopped");
        Ok(())
    }
    #[cfg(feature = "store-test-hooks")]
    pub async fn admit_create(&self, request: &CreateRequest) -> Result<String> {
        let mut tx = self.begin().await?;
        let id = tx.admit_create(request).await?;
        ensure!(
            self.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
            "admission not acknowledged"
        );
        Ok(id)
    }
    #[cfg(feature = "store-test-hooks")]
    pub async fn credit_payment(&self, payment: &ledger::Payment) -> Result<String> {
        let mut tx = self.begin().await?;
        let id = tx.credit_payment(payment).await?;
        if store::test_defect("payment_atomic") {
            // Isolated negative: omit payment persistence, durably commit the
            // credit alone, then simulate failure before payment persistence.
            ensure!(
                self.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
                "negative intermediate commit"
            );
            self.trace(
                json!({"event":"defect_payment_split_durable","reference":payment.reference}),
            );
            anyhow::bail!("simulated failure between durable credit and payment");
        }
        ensure!(
            self.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
            "payment not acknowledged; rail must replay"
        );
        Ok(id)
    }
}
impl Transaction {
    /// STO-51/OPS-8: a refused re-acquire cannot steal another running hold.
    #[cfg(feature = "store-test-hooks")]
    pub(in crate::engine) async fn reacquire(&mut self, c: &Claim) -> Result<bool> {
        self.engine_only()?;
        let result = self.reacquire_inner(c).await;
        self.spoil(result.is_err());
        result
    }
    #[cfg(feature = "store-test-hooks")]
    async fn reacquire_inner(&mut self, c: &Claim) -> Result<bool> {
        self.batch("SAVEPOINT machine_reacquire").await?;
        let result=self.rows("UPDATE provisiond.operations SET yielded_at=NULL,revision=revision+1,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND status='running' AND claim_number=$2 AND yielded_at IS NOT NULL RETURNING id",&[&c.id,&c.number]).await;
        match result {
            Ok(rows) => {
                self.batch("RELEASE SAVEPOINT machine_reacquire").await?;
                Ok(!rows.is_empty())
            }
            Err(error) if store::sqlstate(&error) == Some("23505") => {
                self.undo_to("machine_reacquire").await?;
                self.defer_inner(c).await?;
                Ok(false)
            }
            Err(error) => Err(error),
        }
    }
    pub(in crate::engine) async fn admit_create(&mut self, r: &CreateRequest) -> Result<String> {
        let result = self.admit_create_inner(r).await;
        self.spoil(result.is_err());
        result
    }
    // OPS-50: the runtime proof is installed only by Component::begin after its
    // first-statement generation check. API admission/payment remain unfenced.
    fn engine_only(&mut self) -> Result<()> {
        if !self.engine_fenced && !store::test_defect("surface") {
            self.spoil(true);
            anyhow::bail!("engine-only transaction requires generation fence");
        }
        Ok(())
    }
    /// OPS-15, D-142: `creates` names the accounts whose creates may be claimed; `None` names all.
    /// The claim comes with its operation's account.
    pub(in crate::engine) async fn claim(
        &mut self,
        creates: Option<&[String]>,
    ) -> Result<Option<(Claim, String)>> {
        self.engine_only()?;
        let result = self.claim_inner(creates).await;
        self.spoil(result.is_err());
        result
    }
    pub(in crate::engine) async fn defer(&mut self, c: &Claim) -> Result<bool> {
        self.engine_only()?;
        let result = self.defer_inner(c).await;
        self.spoil(result.is_err());
        result
    }
    pub(in crate::engine) async fn settle(
        &mut self,
        c: &Claim,
        target: &str,
        result: &Value,
        error: &Value,
    ) -> Result<bool> {
        self.engine_only()?;
        let result = async {
            ensure!(
                c.kind != "create" || target != "succeeded",
                "create success requires verified atomic settlement"
            );
            self.settle_inner(c, target, result, error).await
        }
        .await;
        self.spoil(result.is_err());
        result
    }
    #[cfg(feature = "store-test-hooks")]
    pub(in crate::engine) async fn license_create(&mut self, c: &Claim) -> Result<bool> {
        self.engine_only()?;
        let result = self.license_create_inner(c).await;
        self.spoil(result.is_err());
        result
    }
    pub(in crate::engine) async fn settle_verified_create(
        &mut self,
        c: &Claim,
        external_id: &str,
        earliest_date: Option<&str>,
    ) -> Result<bool> {
        self.engine_only()?;
        let result = self
            .settle_verified_create_inner(c, external_id, earliest_date)
            .await;
        self.spoil(result.is_err());
        result
    }
    pub(in crate::engine) async fn admit_delete(
        &mut self,
        r: &DeleteRequest<'_>,
    ) -> Result<String> {
        let rows = self.rows("INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,provider_account,request,request_summary,correlation_id) VALUES($1,$2,'delete','queued',$3::text::uuid,$4,$7::text::jsonb,jsonb_build_object('kind','delete','machine_id',$3::text,'provider_account',$4::text,'external_id',$5::text),$6) RETURNING id::text",&[&r.tenant,&r.key,&r.machine,&r.account,&r.external,&r.correlation,&r.body.to_string()]).await?;
        Ok(rows[0].get(0))
    }
    async fn admit_create_inner(&mut self, r: &CreateRequest) -> Result<String> {
        ensure!(r.receipt_seconds > 0, "invalid receipt horizon");
        ensure!(
            r.reserved_sats > 0 && matches!(r.scope_kind.as_str(), "tenant" | "operator"),
            "invalid admitting request"
        );
        ensure!(
            r.scope_kind != "tenant" || r.scope_id == r.tenant,
            "tenant principal mismatch"
        );
        let offer = r
            .offer_snapshot
            .as_object()
            .context("accepted offer must be an object")?;
        ensure!(
            offer.keys().all(|k| matches!(
                k.as_str(),
                "offer_id"
                    | "billing_unit_seconds"
                    | "accepted_terms"
                    | "machine_kind"
                    | "install_strategies"
                    | "recurring_price"
                    | "currency"
                    | "recurring_period"
                    | "declared_cancellation_bound"
            )),
            "unrecognized retained offer field"
        );
        ensure!(
            r.offer_snapshot["offer_id"].as_str() == Some(&r.offer)
                && matches!(
                    r.offer_snapshot["machine_kind"].as_str(),
                    Some("virtual" | "bare_metal")
                )
                && r.offer_snapshot["install_strategies"]
                    .as_array()
                    .is_some_and(|s| s.is_empty())
                && r.offer_snapshot["recurring_price"].is_string()
                && r.offer_snapshot["currency"].is_string()
                && matches!(
                    r.offer_snapshot["recurring_period"].as_str(),
                    Some("hour" | "month")
                ),
            "unsupported or incomplete accepted simulator offer"
        );
        validate_charge(&r.setup)?;
        if let Some(unit) = &r.first_unit {
            validate_charge(unit)?;
            ensure!(
                unit["sats"].as_i64().unwrap_or(0) > 0,
                "zero first unit has no obligation"
            );
        }
        ledger::serialize(self, &[&r.tenant]).await?;
        let prior=self.rows("SELECT resource_id::text,fingerprint FROM provisiond.idempotency_records WHERE scope_kind=$1 AND scope_id=$2 AND key=$3",&[&r.scope_kind,&r.scope_id,&r.key]).await?;
        if let Some(row) = prior.first() {
            ensure!(
                row.get::<_, String>(1) == r.fingerprint,
                "idempotency fingerprint conflict"
            );
            return Ok(row.get(0));
        }
        ensure!(
            self.rows(
                "SELECT ledger_valid FROM provisiond.spending_health WHERE singleton",
                &[]
            )
            .await?
            .first()
            .is_some_and(|r| r.get::<_, bool>(0)),
            "ledger audit halted spending"
        );
        let (_, available) = ledger::balance(self, &r.tenant).await?;
        ensure!(
            available >= r.reserved_sats,
            "insufficient available balance"
        );
        let id: String = self.rows("SELECT gen_random_uuid()::text", &[]).await?[0].get(0);
        if r.offer_is_resource {
            let rows=self.rows("INSERT INTO provisiond.resource_exclusions(provider_account,ordering_channel,offer_id,operation_id) VALUES($1,$2,$3,$4::text::uuid) ON CONFLICT DO NOTHING RETURNING operation_id",&[&r.provider_account,&r.channel,&r.offer,&id]).await?;
            ensure!(
                rows.len() == 1,
                "resource offer already has unresolved create; conflict/state"
            );
        }
        let commitment:String=self.rows("INSERT INTO provisiond.commitments(tenant_id,operation_id,reserved_sats,state) VALUES($1,$2::text::uuid,$3,'open') RETURNING id::text",&[&r.tenant,&id,&r.reserved_sats]).await?[0].get(0);
        let mut summary = json!({"kind":"create","provider_account":r.provider_account,"offer":r.offer_snapshot,"setup_fee":r.setup});
        if let Some(unit) = &r.first_unit {
            summary["first_unit"] = unit.clone();
        }
        let summary = summary.to_string();
        self.rows("INSERT INTO provisiond.operations(id,tenant_id,idempotency_key,kind,status,provider_account,request,request_summary,correlation_id,commitment_id) VALUES($1::text::uuid,$2,$3,'create','queued',$4,'{}',$5::text::jsonb,$1,$6::text::uuid) RETURNING id",&[&id,&r.tenant,&r.key,&r.provider_account,&summary,&commitment]).await?;
        let receipt = json!({"operation_id":id}).to_string();
        self.rows("INSERT INTO provisiond.idempotency_records(scope_kind,scope_id,key,fingerprint,resource_kind,resource_id,status,response_body,expires_at) VALUES($1,$2,$3,$4,'operation',$5::text::uuid,202,$6::text::jsonb,transaction_timestamp()+$7::bigint*interval '1 second') RETURNING resource_id",&[&r.scope_kind,&r.scope_id,&r.key,&r.fingerprint,&id,&receipt,&r.receipt_seconds]).await?;
        Ok(id)
    }
    /// STO-1/OPS-6: savepoint confines a per-machine unique refusal; the number
    /// increment is rolled back before the short queued defer, in this transaction.
    /// SEC-31, OPS-24: the one ready for longest goes first, so an attempt that is deferred again and
    /// again takes its turn and cannot keep the workers from a later operation.
    pub(in crate::engine) async fn claim_inner(
        &mut self,
        creates: Option<&[String]>,
    ) -> Result<Option<(Claim, String)>> {
        // LDG-35, OPS-41: one tenant's cancellations are decided in turn. Each decision takes the tenant's
        // lock, and a waiting one is asked again every second, so together they would time out on it. A
        // fence ends the turn: from there on the attempt only waits for the provider.
        let rows=self.rows("SELECT o.id::text FROM provisiond.operations o WHERE status='queued' AND kind NOT IN ('install','rescue_inventory','suspend_tenant') AND available_at<=clock_timestamp() AND (kind<>'create' OR $1::text[] IS NULL OR provider_account=ANY($1)) AND NOT EXISTS(SELECT 1 FROM provisiond.recovery_waiting_parents p JOIN provisiond.recovery_incidents r ON r.id=p.incident_id WHERE p.operation_id=o.id AND p.disposition IS NULL AND r.closed_at IS NULL) AND (kind<>'delete' OR episode_id IS NULL OR NOT EXISTS(SELECT 1 FROM provisiond.operations d JOIN provisiond.machines m ON m.id=d.machine_id WHERE d.status='running' AND d.kind='delete' AND d.episode_id IS NOT NULL AND d.tenant_id=o.tenant_id AND m.destroy_committed IS DISTINCT FROM d.episode_id)) ORDER BY available_at,created_at,id FOR UPDATE OF o SKIP LOCKED LIMIT 1",&[&creates]).await?;
        let Some(row) = rows.first() else {
            return Ok(None);
        };
        let id: String = row.get(0);
        self.batch("SAVEPOINT machine_claim").await?;
        let result=self.rows("UPDATE provisiond.operations SET status='running',claim_number=claim_number+1,revision=revision+1,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND status='queued' RETURNING tenant_id,kind,claim_number,COALESCE(provider_account,'')",&[&id]).await;
        match result {
            Ok(rows) => {
                self.batch("RELEASE SAVEPOINT machine_claim").await?;
                let row = &rows[0];
                let claim = Claim {
                    id,
                    tenant: row.get(0),
                    kind: row.get(1),
                    number: row.get(2),
                };
                Ok(Some((claim, row.get(3))))
            }
            Err(error) if store::sqlstate(&error) == Some("23505") => {
                self.undo_to("machine_claim").await?;
                self.rows("UPDATE provisiond.operations SET available_at=clock_timestamp()+interval '50 milliseconds',revision=revision+1,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND status='queued' RETURNING id",&[&id]).await?;
                Ok(None)
            }
            Err(error) => Err(error),
        }
    }
    async fn defer_inner(&mut self, c: &Claim) -> Result<bool> {
        let guard = c.number;
        ensure!(guard > 0, "invalid claim number");
        let bypass = store::test_defect("claim_guard");
        let rows=self.rows("UPDATE provisiond.operations SET status='queued',available_at=clock_timestamp()+interval '50 milliseconds',yielded_at=NULL,revision=revision+1,updated_at=clock_timestamp() WHERE id=$1::text::uuid AND status='running' AND (claim_number=$2 OR $3) AND tenant_id=$4 AND kind=$5 RETURNING id",&[&c.id,&guard,&bypass,&c.tenant,&c.kind]).await?;
        Ok(!rows.is_empty())
    }
    /// STO-3: exact repeats preserve revision and timestamp. Status guard always
    /// precedes money. A zero row prevents every related effect.
    pub(in crate::engine) async fn settle_inner(
        &mut self,
        c: &Claim,
        target: &str,
        result: &Value,
        error: &Value,
    ) -> Result<bool> {
        ensure!(
            matches!(target, "succeeded" | "failed" | "needs_reconciliation"),
            "unknown operation status"
        );
        ledger::serialize(self, &[&c.tenant]).await?;
        let guard = c.number;
        ensure!(guard > 0, "invalid claim number");
        let bypass = store::test_defect("claim_guard");
        let result = if result.is_null() {
            None
        } else {
            Some(crate::wire::redact(result.clone()).to_string())
        };
        let error = if error.is_null() {
            None
        } else {
            Some(crate::wire::redact(error.clone()).to_string())
        };
        let rows=self.rows("UPDATE provisiond.operations SET status=$3,result=$4::text::jsonb,error=CASE WHEN error#>>'{details,reason}'='not_ready_in_time' THEN error ELSE $5::text::jsonb END,
             installation_request=CASE WHEN status='running' AND $3='needs_reconciliation'
                 AND EXISTS(SELECT 1 FROM provisiond.commitments WHERE id=operations.commitment_id AND state='open')
                 THEN provisiond.installation_input(request,request_summary)
                 WHEN status='needs_reconciliation' AND $3='needs_reconciliation' THEN installation_request ELSE NULL END,
             request=NULL,mutation_wait_ended_at=CASE WHEN $3='needs_reconciliation' THEN COALESCE(mutation_wait_ended_at,clock_timestamp()) ELSE mutation_wait_ended_at END,revision=CASE WHEN status='running' THEN revision+1 ELSE revision END,updated_at=CASE WHEN status='running' THEN clock_timestamp() ELSE updated_at END WHERE id=$1::text::uuid AND tenant_id=$7 AND kind=$8 AND (claim_number=$2 OR $6) AND (status='running' OR (status=$3 AND result IS NOT DISTINCT FROM $4::text::jsonb AND error IS NOT DISTINCT FROM $5::text::jsonb AND request IS NULL)) RETURNING kind,commitment_id::text",&[&c.id,&guard,&target,&result,&error,&bypass,&c.tenant,&c.kind]).await?;
        let Some(row) = rows.first() else {
            return Ok(false);
        };
        if row.get::<_, String>(0) == "create" && target == "failed" {
            self.release_create(&c.id, row.get::<_, Option<String>>(1).as_deref())
                .await?;
        }
        if c.kind == "delete" {
            self.delete_episode_state(&c.id, target, None).await?;
        }
        if c.kind == "create"
            && target == "needs_reconciliation"
            && store::test_defect("w6_release_timeout")
        {
            self.release_create(&c.id, row.get::<_, Option<String>>(1).as_deref())
                .await?;
        }
        Ok(true)
    }
    pub(in crate::engine) async fn release_create(
        &mut self,
        id: &str,
        commitment: Option<&str>,
    ) -> Result<()> {
        self.rows("UPDATE provisiond.commitments SET state='closed',reserved_sats=0,closed_at=clock_timestamp(),version=version+1 WHERE id=$1::text::uuid AND state='open' RETURNING id",&[&commitment]).await?;
        self.rows("DELETE FROM provisiond.resource_exclusions WHERE operation_id=$1::text::uuid RETURNING operation_id",&[&id]).await?;
        Ok(())
    }
    /// OPS-43 step 8 repeat: preserve timestamps and revision after a lost reply.
    #[cfg(feature = "store-test-hooks")]
    async fn license_create_inner(&mut self, c: &Claim) -> Result<bool> {
        let rows=self.rows("UPDATE provisiond.operations SET about_to_order_at=COALESCE(about_to_order_at,transaction_timestamp()),revision=revision+CASE WHEN about_to_order_at IS NULL THEN 1 ELSE 0 END,updated_at=CASE WHEN about_to_order_at IS NULL THEN clock_timestamp() ELSE updated_at END WHERE id=$1::text::uuid AND status='running' AND kind='create' AND claim_number=$2 RETURNING id",&[&c.id,&c.number]).await?;
        Ok(!rows.is_empty())
    }
    /// OPS-27/LDG-31/39: independently verified simulator result, still-open
    /// original commitment only. No late attach, resolution or metering API.
    async fn settle_verified_create_inner(
        &mut self,
        c: &Claim,
        external_id: &str,
        earliest_date: Option<&str>,
    ) -> Result<bool> {
        ensure!(
            c.kind == "create",
            "verified create outcome on another kind"
        );
        let result = json!({"external_id":external_id});
        if !self
            .settle_inner(c, "succeeded", &result, &Value::Null)
            .await?
        {
            return Ok(false);
        }
        self.land_create(c, external_id, earliest_date).await?;
        Ok(true)
    }
    /// OPS-27: shared effects after the caller has won its own status guard.
    pub(in crate::engine) async fn land_create(
        &mut self,
        c: &Claim,
        external_id: &str,
        earliest_date: Option<&str>,
    ) -> Result<()> {
        let row=self.rows("SELECT provider_account,commitment_id::text,request_summary::text FROM provisiond.operations WHERE id=$1::text::uuid",&[&c.id]).await?.remove(0);
        let account: String = row.get(0);
        let commitment: String = row.get(1);
        let summary: Value = serde_json::from_str(&row.get::<_, String>(2))?;
        let offer = &summary["offer"];
        let machine_kind = offer["machine_kind"]
            .as_str()
            .context("missing machine kind")?;
        let offer_id = offer["offer_id"]
            .as_str()
            .context("missing accepted offer")?;
        let seconds = offer["billing_unit_seconds"]
            .as_i64()
            .or_else(|| summary["first_unit"]["seconds"].as_i64())
            .unwrap_or(0);
        let declared = offer["declared_cancellation_bound"].as_str();
        let strategies = offer["install_strategies"].to_string();
        let rows=self.rows("INSERT INTO provisiond.machines(tenant_id,provider_account,external_id,offer_id,kind,state,install_strategies,billing_unit_seconds,declared_cancellation_bound,earliest_cancellation_date) VALUES($1,$2,$3,$4,$5,'running',$6::text::jsonb,$7,$8::text::timestamptz,$9::text::timestamptz) ON CONFLICT(provider_account,external_id) DO NOTHING RETURNING id::text",&[&c.tenant,&account,&external_id,&offer_id,&machine_kind,&strategies,&seconds,&declared,&earliest_date]).await?;
        // OPS-27/LDG-32: an account/external identity belongs to one create,
        // including within the same tenant. Resolve before posting any money.
        // WIR-9a: the refusal carries the listed generic conflict reason
        // "state" (D-81); the message says what happened in plain words.
        let machine: String = if let Some(row) = rows.first() {
            row.get(0)
        } else {
            let owned = self.rows("SELECT m.id::text FROM provisiond.machines m JOIN provisiond.operations o ON o.machine_id=m.id WHERE m.provider_account=$1 AND m.external_id=$2 AND o.id=$3::text::uuid AND o.kind='create' AND o.tenant_id=$4", &[&account,&external_id,&c.id,&c.tenant]).await?;
            owned
                .first()
                .ok_or_else(|| {
                    crate::wire::Error::conflicting(
                        crate::wire::Reason::State,
                        "external id is already attached to another operation",
                        false,
                    )
                })?
                .get(0)
        };
        self.rows("UPDATE provisiond.operations SET machine_id=$2::text::uuid WHERE id=$1::text::uuid AND machine_id IS DISTINCT FROM $2::text::uuid RETURNING id",&[&c.id,&machine]).await?;
        self.rows("UPDATE provisiond.commitments SET machine_id=$2::text::uuid WHERE id=$1::text::uuid AND machine_id IS NULL RETURNING id",&[&commitment,&machine]).await?;
        let pay_first =
            crate::pricing::pay_first(&summary["offer"]["accepted_terms"]["pricing_descriptor"]);
        let released = self
            .rows(
                "SELECT state<>'open' FROM provisiond.commitments WHERE id=$1::text::uuid",
                &[&commitment],
            )
            .await?[0]
            .get::<_, bool>(0);
        if pay_first && released {
            // LDG-39: no customer debit after release; value the confirmed payment. Observed
            // delivery needs this order's paid evidence, so the recorded invoice bounds it.
            let history = self.pay_first_history(&c.id).await?;
            let paid = super::pay_first::record::paid_msat(&history)
                .or_else(|| history["invoice"]["decoded"]["amount_msat"].as_i64());
            if let Some(msat) = paid {
                self.pay_first_deficiency(&c.id, &account, msat, Some(&machine))
                    .await?;
            }
        }
        for (field, kind) in [
            ("setup_fee", "setup_fee_debit"),
            ("first_unit", "first_unit_debit"),
        ]
        .into_iter()
        .filter(|_| !(pay_first && released))
        {
            let charge = &summary[field];
            let requested = charge["sats"].as_i64().unwrap_or(0);
            if requested == 0 {
                continue;
            }
            validate_charge(charge)?;
            let key = format!("{kind}:{}", c.id);
            if !self.rows("SELECT id FROM provisiond.ledger_entries WHERE tenant_id=$1 AND idempotency_key=$2",&[&c.tenant,&key]).await?.is_empty() {continue;}
            let row=self.rows("SELECT reserved_sats,version,state FROM provisiond.commitments WHERE id=$1::text::uuid",&[&commitment]).await?.remove(0);
            let released = row.get::<_, String>(2) != "open";
            let remaining: i64 = if released { 0 } else { row.get(0) };
            let version: i64 = row.get(1);
            let debit = requested.min(remaining);
            let native = charge["native_minor"]
                .as_i64()
                .context("missing native amount")?;
            let customer_native =
                (i128::from(native) * i128::from(debit) / i128::from(requested)) as i64;
            let mut conversion = charge.clone();
            conversion["native_minor"] = json!(customer_native);
            if debit > 0 {
                let (entry, _) = ledger::append(
                    self,
                    Entry {
                        tenant: &c.tenant,
                        key: &key,
                        kind,
                        amount: -debit,
                        deposit: None,
                        operation: Some(&c.id),
                        machine: Some(&machine),
                        commitment: Some(&commitment),
                        conversion: Some(&conversion),
                    },
                )
                .await?;
                let rows=self.rows("UPDATE provisiond.commitments SET reserved_sats=reserved_sats-$2,version=version+1 WHERE id=$1::text::uuid AND version=$3 RETURNING id",&[&commitment,&debit,&version]).await?;
                ensure!(rows.len() == 1, "commitment version changed");
                if kind == "first_unit_debit" {
                    self.rows("UPDATE provisiond.machines SET first_unit_debit_id=$2::text::uuid WHERE id=$1::text::uuid AND first_unit_debit_id IS NULL RETURNING id",&[&machine,&entry]).await?;
                }
            }
            if debit < requested {
                // LDG-66: opening evidence is independent of the debit's accepted
                // conversion. An unavailable opening rate remains null on repeats.
                let cause = if released {
                    if field == "setup_fee" {
                        "unrecoverable_setup_fee"
                    } else {
                        "unrecoverable_first_unit"
                    }
                } else {
                    "clamp_overflow"
                };
                // LDG-4/39/66: BTC pay-first losses use the provider's millisatoshi unit.
                let deficit = native - customer_native;
                let (deficit, rate_num, rate_den) = if pay_first && charge["currency"] == "BTC" {
                    (
                        crate::pricing::btc_msat(deficit, charge)
                            .context("BTC deficiency amount")?,
                        Some(1_i64),
                        Some(1_000_i64),
                    )
                } else if pay_first {
                    (
                        deficit,
                        charge["rate_num"].as_i64(),
                        charge["rate_den"].as_i64(),
                    )
                } else {
                    (deficit, None, None)
                };
                self.rows("INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,subject_kind,subject_id,absorbed_seconds,operation_id,cause,native_minor,currency,clamped_sats,rate_num,rate_den,idempotency_key) SELECT $1,$2::text::uuid,'machine',$2::text::uuid,0,$3::text::uuid,$8,$4::bigint,$5,$6::bigint,COALESCE($9::bigint,(r.value->>'rate_num')::bigint),COALESCE($10::bigint,(r.value->>'rate_den')::bigint),$7 FROM (VALUES(1)) AS one(n) LEFT JOIN provisiond.current_rates r ON r.currency=$5 AND r.available ON CONFLICT(idempotency_key) DO NOTHING RETURNING id",&[&account,&machine,&c.id,&deficit,&charge["currency"].as_str(),&(!released).then_some(requested-debit),&key,&cause,&rate_num,&rate_den]).await?;
            }
        }
        self.rows("DELETE FROM provisiond.resource_exclusions WHERE operation_id=$1::text::uuid RETURNING operation_id",&[&c.id]).await?;
        ledger::balance(self, &c.tenant).await?;
        Ok(())
    }
}
pub(in crate::engine) fn validate_charge(c: &Value) -> Result<()> {
    ensure!(
        c.as_object().is_some_and(|o| o.keys().all(|k| matches!(
            k.as_str(),
            "sats"
                | "native_minor"
                | "currency"
                | "rate_num"
                | "rate_den"
                | "rate_source"
                | "rate_observed_at"
                | "haircut_bps"
                | "rounding_rule_version"
                | "seconds"
        ))),
        "unrecognized retained charge field"
    );

    ensure!(
        c["sats"].as_i64().is_some_and(|v| v >= 0)
            && c["native_minor"].as_i64().is_some_and(|v| v >= 0)
            && c["currency"].as_str().is_some(),
        "invalid exact charge"
    );
    ensure!(
        c["rate_num"].as_i64().is_some_and(|v| v > 0)
            && c["rate_den"].as_i64().is_some_and(|v| v > 0)
            && c["rate_source"].is_string()
            && c["rate_observed_at"].is_string()
            && c["haircut_bps"].as_i64().is_some()
            && c["rounding_rule_version"].is_string(),
        "missing conversion evidence"
    );
    Ok(())
}

/// The queue's own steps on a caller's transaction, for the store cases that show the fence
/// (`OPS-50`) and the claim guard. Production code reaches the queue only through `Enqueue`.
#[cfg(feature = "store-test-hooks")]
pub async fn test_step(tx: &mut Transaction, step: &str, claim: &Claim) -> Result<bool> {
    match step {
        "claim" => Ok(tx.claim(None).await?.is_some()),
        "defer" => tx.defer(claim).await,
        "license" => tx.license_create(claim).await,
        "verified" => tx.settle_verified_create(claim, "unfenced", None).await,
        "reacquire" => tx.reacquire(claim).await,
        "settle" => tx.settle(claim, "failed", &Value::Null, &Value::Null).await,
        _ => anyhow::bail!("unknown queue step"),
    }
}
/// Claims in a transaction that holds the generation row without the fence.
#[cfg(feature = "store-test-hooks")]
pub async fn test_claim(tx: &mut Transaction) -> Result<Option<Claim>> {
    Ok(tx.claim_inner(None).await?.map(|(claim, _)| claim))
}
