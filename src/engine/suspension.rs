//! API-58, SEC-45, OPS-39: the work of an operator's suspension. The admission wrote the tenant's status and the
//! parent operation; one pass here opens the deletions and looks again until nothing of the tenant is at work.
//!
//! The parent asks no provider anything, so it is no worker's work (D-201): each pass is one transaction, and a
//! crash at any point is followed by the same pass.
use super::*;

/// A deletion with an unknown outcome, for example because the engine died in it, and a later reading that proved
/// the server is still there. Nobody refused it, so the suspension sends it again (D-201).
const UNAPPLIED: &str = "COALESCE(o.resolution='not_applied' AND o.resolved_by='engine',false)";

/// What this suspension has not dealt with yet: the machines whose deletion it did not open or join, those whose
/// deletion was given up before it, and those of `UNAPPLIED`. An operator's later decision to keep a machine stands.
const LEFT: &str = "SELECT m.id::text,e.id::text,
        COALESCE(e.state='stalled',false) AND (COALESCE(o.created_at<p.created_at,true) OR {UNAPPLIED})
     FROM provisiond.machines m JOIN provisiond.operations p ON p.id=$2::text::uuid
     LEFT JOIN provisiond.episodes e ON e.machine_id=m.id AND e.key='delete' AND e.state<>'closed'
     LEFT JOIN provisiond.operations o ON o.id=e.current_operation_id
     WHERE m.tenant_id=$1 AND m.meter_stopped_at IS NULL
       AND CASE WHEN e.id IS NULL THEN NOT EXISTS(SELECT 1 FROM provisiond.episodes k WHERE k.machine_id=m.id
                AND k.close_reason IN ('kept','abandoned') AND k.closed_at>=p.created_at)
            ELSE NOT e.reasons ? 'tenant_suspended'
                OR e.state='stalled' AND (COALESCE(o.created_at<p.created_at,true) OR {UNAPPLIED}) END
     ORDER BY m.created_at,m.id";

impl Transaction {
    /// WIR-39: the parent operation, on the transaction that suspends the tenant.
    pub(in crate::engine) async fn admit_suspension(
        &mut self,
        tenant: &str,
        correlation: &str,
        body: &Value,
    ) -> Result<String> {
        let rows = self
            .rows(
                "INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,request,request_summary,
                    correlation_id,requested_by)
                 VALUES($1,gen_random_uuid()::text,'suspend_tenant','queued',$3::text::jsonb,
                    '{\"kind\":\"suspend_tenant\"}',$2,'operator') RETURNING id::text",
                &[&tenant, &correlation, &body.to_string()],
            )
            .await?;
        Ok(rows[0].get(0))
    }
    /// API-58 steps 3 to 5, in one transaction under the tenant's lock: a create that attaches later sees the
    /// suspended tenant under the same lock and cancels its own machine (OPS-27). Returns whether all is settled.
    async fn step_suspension(&mut self, id: &str, tenant: &str) -> Result<bool> {
        ensure!(
            self.engine_fenced,
            "a suspension requires a generation fence"
        );
        crate::ledger::serialize(self, &[tenant]).await?;
        // Only a suspended tenant loses its machines, whatever operation says so.
        let rows = self
            .rows(
                "SELECT o.request->>'reason' FROM provisiond.operations o JOIN provisiond.tenants t ON t.id=o.tenant_id
                 WHERE o.id=$1::text::uuid AND o.kind='suspend_tenant' AND t.status='suspended'",
                &[&id],
            )
            .await?;
        let Some(row) = rows.first() else {
            return Ok(false);
        };
        let reason = json!({"reason":row.get::<_, Option<&str>>(0).unwrap_or("tenant suspended")});
        for row in self
            .rows(&LEFT.replace("{UNAPPLIED}", UNAPPLIED), &[&tenant, &id])
            .await?
        {
            let machine: String = row.get(0);
            self.enqueue_cleanup(&machine, "tenant_suspended").await?;
            if let (Some(episode), true) = (row.get::<_, Option<&str>>(1), row.get(2)) {
                // D-201: one request deletes every machine, also one whose deletion had already failed.
                self.episode_action(&EpisodeAction {
                    episode,
                    tenant,
                    verb: "retry",
                    principal: "",
                    body: &reason,
                })
                .await?;
            }
        }
        // The rest is once. A parent that has settled comes back here for `UNAPPLIED` alone.
        let rows = self
            .rows(
                "UPDATE provisiond.operations o SET status='running',
                    claim_number=o.claim_number+(o.status='queued')::int,revision=o.revision+(o.status='queued')::int,
                    updated_at=CASE WHEN o.status='queued' THEN clock_timestamp() ELSE o.updated_at END
                 WHERE o.id=$1::text::uuid AND o.status IN ('queued','running') RETURNING o.claim_number",
                &[&id],
            )
            .await?;
        let Some(row) = rows.first() else {
            return Ok(false);
        };
        let claim = Claim {
            id: id.into(),
            tenant: tenant.into(),
            kind: "suspend_tenant".into(),
            number: row.get(0),
        };
        // Step 4, STO-3: the tenant's own work that nobody began. What began settles by its worker.
        let error = crate::wire::Error::conflict(crate::wire::Reason::TenantSuspended).0;
        let failed = self
            .rows(
                "UPDATE provisiond.operations SET status='failed',request=NULL,installation_request=NULL,error=$2::text::jsonb,
                    revision=revision+1,updated_at=clock_timestamp()
                 WHERE tenant_id=$1 AND status='queued' AND requested_by='caller' AND claim_number=0
                 RETURNING id::text,commitment_id::text,kind='create'",
                &[&tenant, &error.to_string()],
            )
            .await?;
        for row in failed.iter().filter(|row| row.get(2)) {
            self.release_create(row.get(0), row.get(1)).await?;
        }
        let rows = self
            .rows(
                "SELECT COALESCE(jsonb_agg(e.current_operation_id ORDER BY m.created_at,m.id)::text,'[]'),
                    EXISTS(SELECT 1 FROM provisiond.operations o WHERE o.tenant_id=$1
                        AND o.status IN ('queued','running') AND o.kind<>'suspend_tenant')
                 FROM provisiond.episodes e JOIN provisiond.machines m ON m.id=e.machine_id
                 JOIN provisiond.operations p ON p.id=$2::text::uuid
                 WHERE m.tenant_id=$1 AND e.reasons ? 'tenant_suspended' AND e.current_operation_id IS NOT NULL
                   AND (e.state<>'closed' OR e.closed_at>=p.created_at AND e.close_reason<>'funded')",
                &[&tenant, &id],
            )
            .await?;
        let cancellations: Value = serde_json::from_str(rows[0].get(0))?;
        let result = json!({"cancellations":cancellations});
        if !rows[0].get::<_, bool>(1) {
            // Step 5: a deletion that failed or is uncertain is settled too. It keeps its own alarm.
            return self
                .settle_inner(&claim, "succeeded", &result, &Value::Null)
                .await;
        }
        self.rows(
            "UPDATE provisiond.operations SET result=$2::text::jsonb,revision=revision+1,updated_at=clock_timestamp()
             WHERE id=$1::text::uuid AND result IS DISTINCT FROM $2::text::jsonb RETURNING id",
            &[&id, &result.to_string()],
        )
        .await?;
        Ok(false)
    }
}

impl Engine {
    /// One pass over the suspensions at work, and over the settled ones with a deletion to send again. STO-54: one that a restore holds waits for its operator.
    pub(super) async fn route_suspended_tenants(&self) -> Result<()> {
        self.database.ensure_new_work()?;
        let component = self.database.reconciliation_component();
        let open = self
            .transaction(&component, |tx| {
                Box::pin(async move {
                    let rows = tx
                        .rows(
                            &format!("SELECT p.id::text,p.tenant_id FROM provisiond.operations p
                             JOIN provisiond.tenants t ON t.id=p.tenant_id AND t.status='suspended'
                             WHERE p.kind='suspend_tenant' AND (p.status IN ('queued','running')
                                OR NOT EXISTS(SELECT 1 FROM provisiond.operations l WHERE l.tenant_id=p.tenant_id
                                        AND l.kind='suspend_tenant' AND (l.created_at,l.id)>(p.created_at,p.id))
                                    AND EXISTS(SELECT 1 FROM provisiond.machines m
                                        JOIN provisiond.episodes e ON e.machine_id=m.id AND e.key='delete' AND e.state='stalled'
                                        JOIN provisiond.operations o ON o.id=e.current_operation_id
                                        WHERE m.tenant_id=p.tenant_id AND m.meter_stopped_at IS NULL AND {UNAPPLIED}))
                               AND NOT EXISTS(SELECT 1 FROM provisiond.recovery_waiting_parents w
                                   JOIN provisiond.recovery_incidents r ON r.id=w.incident_id
                                   WHERE w.operation_id=p.id AND w.disposition IS NULL AND r.closed_at IS NULL)
                             ORDER BY p.created_at,p.id"),
                            &[],
                        )
                        .await?;
                    Ok(rows
                        .iter()
                        .map(|row| (row.get(0), row.get(1)))
                        .collect::<Vec<(String, String)>>())
                })
            })
            .await?;
        for (id, tenant) in &open {
            let (operation, owner) = (id.clone(), tenant.clone());
            let step = self.transaction(&component, move |tx| {
                let (id, tenant) = (operation.clone(), owner.clone());
                Box::pin(async move { tx.step_suspension(&id, &tenant).await })
            });
            let step = async { Ok((step.await?, true)) };
            if self.subject(&component, "suspension", id, step).await? == Some(true) {
                component.trace(json!({"event":"tenant_suspension_settled","operation":id}));
            }
        }
        self.subjects_left(&component, "suspension", |id| {
            open.iter().any(|(operation, _)| operation == id)
        })
        .await
    }
}
