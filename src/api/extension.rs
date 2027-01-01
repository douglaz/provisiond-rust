//! LDG-62, WIR-24, API-7: extend-runway, a synchronous purchase that calls no provider.
use super::*;

/// WIR-24: the request's own fields, checked before the replay read.
pub(super) fn validate(v: &Value) -> Result<(), Error> {
    let mut bad = wire::unknown(v, &["additional_seconds", "max_commitment_sats"]);
    if !v["additional_seconds"].as_i64().is_some_and(|n| n > 0) {
        bad.push("/additional_seconds".into());
    }
    if v.get("max_commitment_sats")
        .is_some_and(|v| !v.as_i64().is_some_and(|n| n >= 0))
    {
        bad.push("/max_commitment_sats".into());
    }
    wire::least(bad)
}

impl State {
    /// The caller holds LDG-35's tenant serialization, which the cancellation worker's re-check and
    /// fence write also take. The two are totally ordered: a fence already written refuses this
    /// request, and a commitment grown here is what the worker reads (OPS-41, OPS-42).
    ///
    /// D-183: in a runway grace the same purchase, at the price of a new commitment, revives the machine. The row of
    /// the grace says so, the engine switches the server on, and the charge starts when it is seen running.
    pub(super) async fn extend(
        &self,
        tx: &mut Transaction,
        tenant: &str,
        machine: &str,
        key: &str,
        fingerprint: &str,
        v: &Value,
    ) -> Result<(u16, Value)> {
        let limit = self.p.n("spend_limit");
        self.ceiling(tx, tenant, "spend", 0, limit, false).await?;
        // LDG-40: this one statement, after the lock, supplies the solvency verdict, its age and the rate.
        let rows = tx
            .rows(
                "SELECT m.native_terms::text,m.provider_account,
                    m.destroy_committed IS NOT NULL OR (m.state='cancellation_scheduled' AND m.effective_cancellation_date IS NOT NULL),
                    m.meter_stopped_at IS NOT NULL OR m.meter_quarantined,
                    c.id::text,f.halted OR NOT s.ledger_valid,
                    (SELECT value::text FROM provisiond.current_rates r
                     WHERE r.currency=m.native_terms->'offer'->>'currency' AND r.available),
                    f.stale,g.id::text,g.revive_at IS NOT NULL
                 FROM provisiond.machines m CROSS JOIN provisiond.solvency_verdict($3) f
                 CROSS JOIN provisiond.spending_health s
                 LEFT JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open'
                 LEFT JOIN provisiond.runway_graces g ON g.machine_id=m.id AND g.closed_at IS NULL
                 WHERE m.id::text=$1 AND m.tenant_id=$2",
                &[&machine, &tenant, &self.p.n("solvency_check_age_seconds")],
            )
            .await?;
        let row = rows.first().ok_or_else(Error::missing)?;
        let account: String = row.get(1);
        let descriptor = tx.effective_descriptor(&account).await?;
        // PRV-51: a pay-first machine ends at its paid expiry. No satoshi amount moves that date.
        if pricing::pay_first(&descriptor) {
            return Err(unsupported().into());
        }
        // A stopped meter has no runway left to extend, and a quarantined one has no trustworthy
        // mark to count it from (LDG-33, LDG-72). Neither may take the customer's reservation.
        let terms = row.get::<_, Option<&str>>(0);
        let (Some(terms), false) = (terms, row.get::<_, bool>(3)) else {
            return Err(Error::conflict(Reason::State).into());
        };
        let terms: Value = serde_json::from_str(terms)?;
        let commitment = row.get::<_, Option<String>>(4);
        let grace = row.get::<_, Option<String>>(8);
        let revives = grace.is_some() && !row.get::<_, bool>(9);
        let mut refusals = Vec::new();
        if row.get::<_, bool>(2) {
            refusals.push(Error::conflict(Reason::CancellationCommitted));
        }
        if row.get::<_, bool>(5) {
            refusals.push(gate("solvency"));
        }
        if row.get::<_, bool>(7) {
            refusals.push(gate("solvency_check_stale"));
        }
        let cap = v["max_commitment_sats"].as_i64();
        let seconds = v["additional_seconds"].as_i64().context("seconds")?;
        let mut unchecked = Vec::new();
        let mut reserve = 0;
        if let Some(rate) = row.get::<_, Option<&str>>(6) {
            let price = tx
                .protected_runway_price(
                    machine,
                    &terms["offer"],
                    &descriptor,
                    &serde_json::from_str(rate)?,
                )
                .await?;
            // LDG-62: the added time at the current rate, rounded up; a commitment this opens also
            // covers what the wind-down needs, or that would be sold as runnable time.
            reserve = price
                .extension_sats(seconds, commitment.is_none() || revives)
                .ok_or_else(|| {
                    Error::new(
                        "invalid_request",
                        "extension beyond the monetary range",
                        false,
                        json!({"field":"/additional_seconds"}),
                    )
                })?;
            // D-209: a cap of 0 only asks for the amount, so it buys nothing even where that is 0.
            if let Some(cap) = cap.filter(|cap| *cap < reserve || *cap == 0) {
                refusals.push(over_cap(cap, reserve));
            }
            let (_, available) = crate::ledger::balance(tx, tenant).await?;
            if available < reserve {
                refusals.push(short_balance(available, reserve));
            }
        } else {
            refusals.push(gate("rate_unavailable"));
            unchecked.extend(
                cap.map(|_| "commitment_cap")
                    .into_iter()
                    .chain(["balance"])
                    .map(|check| json!({"check":check,"because":"rate_unavailable"})),
            );
        }
        if !refusals.is_empty() {
            return Err(tail_error(refusals, unchecked).into());
        }
        self.ceiling(tx, tenant, "spend", reserve, limit, true)
            .await?;
        // LDG-62, OPS-42: the guarded write that contends with the cancellation's fence.
        let admitted = tx
            .rows(
                "UPDATE provisiond.machines SET updated_at=clock_timestamp()
                 WHERE id=$1::text::uuid AND destroy_committed IS NULL AND meter_stopped_at IS NULL
                 RETURNING id",
                &[&machine],
            )
            .await?;
        if admitted.is_empty() {
            return Err(
                tail_error(vec![Error::conflict(Reason::CancellationCommitted)], vec![]).into(),
            );
        }
        if let Some(commitment) = commitment {
            tx.rows("UPDATE provisiond.commitments SET reserved_sats=reserved_sats+$2,version=version+1 WHERE id=$1::text::uuid AND state='open' RETURNING id",&[&commitment,&reserve]).await?;
        } else {
            tx.rows("INSERT INTO provisiond.commitments(tenant_id,machine_id,reserved_sats,state) VALUES($1,$2::text::uuid,$3,'open') RETURNING id",&[&tenant,&machine,&reserve]).await?;
        }
        if let Some(grace) = &grace {
            // A second extension before the server is on adds to the first one's reservation.
            tx.rows("UPDATE provisiond.runway_graces SET revive_at=COALESCE(revive_at,transaction_timestamp()),revive_sats=COALESCE(revive_sats,0)+$2,step_at=transaction_timestamp() WHERE id=$1::text::uuid RETURNING id",&[grace,&reserve]).await?;
        }
        // LDG-33/62: the exhaustion sweep reads the stored date, so it moves with the money.
        if tx.derive_runway(machine).await?.is_none() {
            return Err(tail_error(vec![gate("rate_unavailable")], vec![]).into());
        }
        let body: Value = serde_json::from_str(
            tx.rows(
                "SELECT body::text FROM provisiond.machine_views WHERE id=$1::text::uuid",
                &[&machine],
            )
            .await?[0]
                .get(0),
        )?;
        tx.rows("INSERT INTO provisiond.idempotency_records(scope_kind,scope_id,key,fingerprint,resource_kind,resource_id,status,response_body,expires_at) VALUES('tenant',$1,$2,$3,'machine',$4::text::uuid,200,$5::text::jsonb,transaction_timestamp()+$6::bigint*interval '1 second') RETURNING key",&[&tenant,&key,&fingerprint,&machine,&body.to_string(),&self.p.n("receipt_seconds")]).await?;
        Ok((200, body))
    }
}
