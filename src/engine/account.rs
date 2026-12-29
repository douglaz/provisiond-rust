//! API-63, SEC-46, STO-47: one account's recorded status, and what a termination releases.
use super::Engine;
use crate::{
    ledger,
    store::{Component, Transaction, parse_pg_time},
    wire::{Error, Reason},
};
use anyhow::{Context, Result};
use serde_json::{Value, json};

// WIR-50: the owners of any metered subject or open commitment in the account. Only machines are
// metered subjects here.
const AFFECTED: &str = "SELECT t.tenant_id FROM (
    SELECT tenant_id FROM provisiond.machines WHERE provider_account=$1 AND meter_stopped_at IS NULL
    UNION ALL SELECT c.tenant_id FROM provisiond.commitments c
        JOIN provisiond.operations o ON o.id=c.operation_id
        WHERE c.state='open' AND o.provider_account=$1) t
    GROUP BY t.tenant_id ORDER BY t.tenant_id COLLATE \"C\"";

impl Transaction {
    /// The account row is locked first, as admission and dispatch lock it, then every affected
    /// tenant in ascending order. `before` is the status this call found.
    pub(in crate::engine) async fn record_account_status(
        &mut self,
        account: &str,
        body: &Value,
        before: &mut Value,
    ) -> Result<Value> {
        let status = body["status"].as_str().context("validated status")?;
        let rows = self.rows("SELECT status,source FROM provisiond.provider_account_status WHERE provider_account=$1 FOR UPDATE", &[&account]).await?;
        let row = rows.first().context("configured account status")?;
        let (old, source): (String, String) = (row.get(0), row.get(1));
        *before = json!(old);
        // STO-47/WIR-50: termination and its recording instant are write-once. A status the driver
        // itself reported stands, except that PRV-41's stop observes a credential.
        if old == "terminated"
            || source == "driver_observation" && !matches!(status, "healthy" | "terminated")
        {
            return Err(Error::conflict(Reason::State).into());
        }
        self.rows("UPDATE provisiond.provider_account_status SET status=$2,source='operator_record',observed_at=$3::text::timestamptz,operator_ref=$4,updated_at=clock_timestamp() WHERE provider_account=$1 RETURNING provider_account", &[&account,&status,&body["observed_at"].as_str(),&body["operator_ref"].as_str()]).await?;
        let (affected, released) = if status == "terminated" {
            self.terminate_account(account).await?
        } else {
            self.carry_exposure(&[account.to_owned()]).await?;
            (Vec::new(), 0)
        };
        let assigned = self.tenants("SELECT tenant_id FROM provisiond.tenant_provider_accounts WHERE provider_account=$1 ORDER BY tenant_id COLLATE \"C\"", account).await?;
        Ok(
            json!({"provider_account":account,"status":status,"source":"operator_record",
            "observed_at":body["observed_at"],"affected_tenants":affected,
            "assigned_tenants":assigned,"commitments_released":released}),
        )
    }
    /// SEC-46, LDG-66: while an account is unreachable or refuses its credential, the operator carries what
    /// its open commitments cover, and each has one record of that. The amount is the reservation in the
    /// provider's currency, at the rate in force, or at the accepted one where there is none (D-149). The
    /// caller holds the status row, so no commitment opens on the account meanwhile. LDG-75 excludes the cause.
    pub(in crate::engine) async fn carry_exposure(&mut self, accounts: &[String]) -> Result<()> {
        self.rows("INSERT INTO provisiond.operator_deficiencies(provider_account,machine_id,subject_kind,subject_id,absorbed_seconds,operation_id,cause,native_minor,currency,rate_num,rate_den,idempotency_key)
            SELECT s.provider_account,m.id,CASE WHEN m.id IS NULL THEN 'operation' ELSE 'machine' END,COALESCE(m.id,o.id),0,c.operation_id,'account_loss',
                ceil(c.reserved_sats*COALESCE(r.den,(t.terms#>>'{rate,rate_den}')::numeric)/COALESCE(r.num,(t.terms#>>'{rate,rate_num}')::numeric)),
                t.terms#>>'{offer,currency}',r.num,r.den,'account_loss:'||c.id
            FROM provisiond.commitments c LEFT JOIN provisiond.machines m ON m.id=c.machine_id LEFT JOIN provisiond.operations o ON o.id=c.operation_id
            JOIN provisiond.provider_account_status s ON s.provider_account=COALESCE(m.provider_account,o.provider_account)
            CROSS JOIN LATERAL (SELECT COALESCE(m.native_terms,o.request_summary#>'{offer,accepted_terms}') AS terms) t
            LEFT JOIN LATERAL (SELECT (v->>'rate_num')::bigint AS num,(v->>'rate_den')::bigint AS den FROM (
                SELECT value AS v FROM provisiond.current_rates WHERE currency=t.terms#>>'{offer,currency}' AND available
                UNION ALL SELECT t.terms->'rate' WHERE t.terms#>>'{offer,currency}'='BTC') v LIMIT 1) r ON true
            WHERE c.state='open' AND s.provider_account=ANY($1) AND s.status IN ('account_unreachable','credentials_rejected')
              AND t.terms#>>'{offer,currency}' IS NOT NULL AND t.terms#>>'{rate,rate_num}' IS NOT NULL
            ON CONFLICT(idempotency_key) DO NOTHING RETURNING id", &[&accounts]).await?;
        Ok(())
    }
    async fn tenants(&mut self, sql: &str, account: &str) -> Result<Vec<String>> {
        let rows = self.rows(sql, &[&account]).await?;
        Ok(rows.iter().map(|row| row.get(0)).collect())
    }
    async fn terminate_account(&mut self, account: &str) -> Result<(Vec<String>, i64)> {
        // The locked account row admits no further commitment, so this set can only shrink while
        // the tenant locks are taken. A machine being attached is either read below or, once these
        // locks are released, attached to an account that reads `terminated`.
        // A create that may have reached the provider attaches under its tenant's lock, whether or not
        // its commitment is open. One statement reads both kinds of owner, so an attachment committed
        // meanwhile leaves its tenant in one of them.
        let locking = format!(
            "SELECT tenant_id FROM ({AFFECTED}) affected UNION SELECT tenant_id FROM provisiond.operations
             WHERE provider_account=$1 AND kind='create' AND status IN ('running','needs_reconciliation')"
        );
        let locked = self.tenants(&locking, account).await?;
        let refs: Vec<&str> = locked.iter().map(String::as_str).collect();
        ledger::serialize(self, &refs).await?;
        // API-63, LDG-38: the recording instant is read under the locks. A tick that won one of them
        // first may have charged past the instant at which this transaction began.
        let at = self
            .rows("SELECT clock_timestamp()::text", &[])
            .await?
            .remove(0);
        let at = parse_pg_time(at.get(0))?;
        let affected = self.tenants(AFFECTED, account).await?;
        // Nothing else opens or closes these tenants' commitments while their locks are held. The
        // commitments name their operations, but retention may have pruned those.
        let open =
            "SELECT count(*) FROM provisiond.commitments WHERE state='open' AND tenant_id=ANY($1)";
        let before: i64 = self.rows(open, &[&affected]).await?[0].get(0);
        // LDG-38/74, OPS-48: each machine's closing increment, then its release and episode close.
        for row in self.rows("SELECT id::text FROM provisiond.machines WHERE provider_account=$1 AND meter_stopped_at IS NULL ORDER BY id", &[&account]).await? {
            self.record_gone(row.get(0), &at).await?;
        }
        // Creates and cancellations never claimed have touched no provider.
        let error = Error::conflicting(
            Reason::AccountTerminated,
            "provider account terminated",
            false,
        )
        .0
        .to_string();
        for row in self.rows("UPDATE provisiond.operations SET status='failed',error=$2::text::jsonb,request=NULL,revision=revision+1,updated_at=clock_timestamp() WHERE provider_account=$1 AND status='queued' AND claim_number=0 AND (kind='create' OR kind='delete' AND (requested_by='system' OR requested_by='operator' AND episode_id IS NOT NULL)) RETURNING id::text,commitment_id::text,kind", &[&account,&error]).await? {
            if row.get::<_, String>(2) == "create" {
                self.release_create(row.get(0), row.get(1)).await?;
            }
        }
        let after: i64 = self.rows(open, &[&affected]).await?[0].get(0);
        Ok((affected, before - after))
    }
}
impl Engine {
    /// API-57: a tenant that is active without a healthy account gets one as soon as there is one. Every
    /// resolution pass looks at the stored state, so neither a crash nor a missed event leaves a tenant without.
    pub(in crate::engine) async fn assign_tenants(&self, component: &Component) -> Result<()> {
        let assigned = self
            .transaction(component, |tx| {
                Box::pin(async move {
                    let waiting = tx.tenants("SELECT t.id FROM provisiond.tenants t WHERE t.status='active'
                        AND EXISTS(SELECT 1 FROM provisiond.provider_accounts a JOIN provisiond.provider_account_status s ON s.provider_account=a.account
                            WHERE a.assignable AND s.status=$1)
                        AND NOT EXISTS(SELECT 1 FROM provisiond.tenant_provider_accounts p JOIN provisiond.provider_account_status s USING(provider_account)
                            WHERE p.tenant_id=t.id AND s.status=$1)
                        ORDER BY t.activated_at,t.id LIMIT 32", "healthy").await?;
                    let mut assigned = Vec::new();
                    for tenant in waiting {
                        let account = tx.assign_account(&tenant).await?;
                        assigned.push((tenant, account));
                    }
                    Ok(assigned)
                })
            })
            .await?;
        for (tenant, account) in assigned {
            component.trace(
                json!({"event":"tenant_assigned","tenant":tenant,"provider_account":account}),
            );
        }
        Ok(())
    }
}
