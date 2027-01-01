//! D-152 (OVR-21): the hard caps of one provider account, read from durable rows alone.
use super::Transaction;
use crate::{pricing, terms, wire};
use anyhow::{Context, Result};
use serde_json::Value;

/// What counts against the caps of account $1, with the begun hours of this UTC month that each one can
/// cost. A machine counts from its order until its deletion is confirmed, and one that ended in this
/// month still counts for its cost. A create counts until it has a machine or is known to have none. With
/// an operation $2, the creates that have no licence to order yet do not count, and neither does $2.
const HELD: &str = "WITH month AS (
        SELECT m AT TIME ZONE 'UTC' AS starts,(m+interval '1 month') AT TIME ZONE 'UTC' AS ends
        FROM date_trunc('month',transaction_timestamp() AT TIME ZONE 'UTC') m),
     held AS (
        SELECT COALESCE(m.native_terms->'offer',o.offer) AS offer,
               LEAST(m.created_at,o.ordered) AS since,
               CASE WHEN m.meter_stopped_at IS NOT NULL
                    THEN GREATEST(m.meter_stopped_at,m.state_observed_at) END AS until
        FROM provisiond.machines m
        LEFT JOIN LATERAL (
            SELECT c.request_summary#>'{offer,accepted_terms,offer}' AS offer,c.about_to_order_at AS ordered
            FROM provisiond.operations c WHERE c.machine_id=m.id AND c.kind='create'
            ORDER BY c.created_at LIMIT 1) o ON true
        WHERE m.provider_account=$1
        UNION ALL
        SELECT c.request_summary#>'{offer,accepted_terms,offer}',
               COALESCE(c.about_to_order_at,transaction_timestamp()),NULL
        FROM provisiond.operations c
        WHERE c.provider_account=$1 AND c.kind='create' AND c.machine_id IS NULL
          AND c.status IN ('queued','running','needs_reconciliation')
          AND ($2::text IS NULL OR c.id::text<>$2 AND c.about_to_order_at IS NOT NULL)
        UNION ALL
        SELECT c.request_summary#>'{offer,accepted_terms,offer}',c.about_to_order_at,c.resolved_at
        FROM provisiond.operations c
        WHERE c.provider_account=$1 AND c.kind='create' AND c.machine_id IS NULL
          AND c.status='failed' AND c.resolution='absent' AND c.installation_step='cancelling'
          AND c.resolution_evidence->>'first_unit_charged'='true'
        UNION ALL
        SELECT $3::text::jsonb,transaction_timestamp(),NULL)
     SELECT h.offer->>'recurring_price',h.offer->>'month_limit',h.until IS NULL,
            GREATEST(1,ceil(extract(epoch FROM COALESCE(h.until,month.ends))/3600)
                -floor(extract(epoch FROM GREATEST(h.since,month.starts))/3600))::bigint
     FROM held h,month WHERE h.until IS NULL OR h.until>month.starts";

/// The machines and addresses that the last complete account pass found in the project of account $1 and
/// that nothing here owns, also one that was recorded gone and is there again. An order still at work
/// owns the machine that the provider named for it, or else the only one with its label.
const UNKNOWN: &str = "SELECT 1 FROM provisiond.cleanup_reports r
     WHERE r.provider_account=$1 AND r.resource_kind='machine'
       AND NOT EXISTS (SELECT 1 FROM provisiond.machines m
           JOIN provisiond.provider_accounts p ON p.account=m.provider_account
           WHERE m.provider_account=$1 AND m.external_id=r.resource_id
             AND (m.meter_stopped_at IS NULL OR r.observed_at<=m.meter_stopped_at
                 +(p.descriptor->>'visibility_seconds')::bigint*interval '1 second'))
       AND NOT EXISTS (SELECT 1 FROM provisiond.operations o
           WHERE o.provider_account=$1 AND o.kind='create' AND o.id::text=r.details->>'correlator'
             AND o.status IN ('queued','running','needs_reconciliation')
             AND COALESCE(o.error#>>'{details,provider_identifiers,order_reply,0}',
                 o.error#>>'{details,order,external_id}',
                 (SELECT CASE WHEN count(*)=1 THEN min(c.resource_id) END FROM provisiond.cleanup_reports c
                  WHERE c.provider_account=$1 AND c.resource_kind='machine'
                    AND c.details->>'correlator'=o.id::text))=r.resource_id)
       AND NOT EXISTS (SELECT 1 FROM provisiond.operations o
           WHERE o.provider_account=$1 AND o.kind='create' AND o.status='needs_reconciliation'
             AND o.installation_step IS NOT NULL AND o.correlator_kind='ssh_key_fingerprint'
             AND o.request_summary->>'external_id'=r.resource_id
             AND o.error#>>'{details,reconciliation,ready_ipv4}'=r.details->>'address')
     LIMIT 1";

impl Transaction {
    /// Refuse one more machine of `offer` where it would pass a cap, in this month or in the next, or
    /// while the project holds something unknown: that costs money which no cap counts. The caller holds
    /// the row lock of the account's status until its own row is committed, so two creates never take the
    /// same last place.
    /// The caps are read here, so lowering one works at once and touches no machine.
    pub async fn room_for(
        &mut self,
        account: &str,
        operation: Option<&str>,
        offer: &Value,
    ) -> Result<()> {
        let rows = self
            .rows(
                "SELECT descriptor::text FROM provisiond.provider_accounts WHERE account=$1",
                &[&account],
            )
            .await?;
        let config = rows.first().context("provider account")?.get::<_, &str>(0);
        let Some(caps) = terms::caps(&serde_json::from_str(config)?)? else {
            return Ok(());
        };
        let rows = self
            .rows(HELD, &[&account, &operation, &offer.to_string()])
            .await?;
        let (mut servers, mut cents, mut next_month) = (0_i64, 0_i64, 0_i64);
        for row in &rows {
            let price = row.get::<_, Option<&str>>(0).context("accepted price")?;
            let cost = |hours| pricing::begun_cost(price, row.get(1), hours, 2);
            cents = cents.checked_add(cost(row.get(3))?).context("cost")?;
            if row.get(2) {
                servers += 1;
                let whole = cost(terms::MONTH_HOURS.into())?;
                next_month = next_month.checked_add(whole).context("cost")?;
            }
        }
        let unknown = !self.rows(UNKNOWN, &[&account]).await?.is_empty();
        if unknown || servers > caps.servers || cents.max(next_month) > caps.month_cents {
            return Err(wire::Error::sold_out().into());
        }
        Ok(())
    }
}
