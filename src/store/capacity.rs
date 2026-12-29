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
        SELECT $3::text::jsonb,transaction_timestamp(),NULL)
     SELECT h.offer->>'recurring_price',h.offer->>'month_limit',h.until IS NULL,
            GREATEST(1,ceil(extract(epoch FROM COALESCE(h.until,month.ends))/3600)
                -floor(extract(epoch FROM GREATEST(h.since,month.starts))/3600))::bigint
     FROM held h,month WHERE h.until IS NULL OR h.until>month.starts";

impl Transaction {
    /// Refuse one more machine of `offer` where it would pass a cap. The caller holds the row lock of the
    /// account's status until its own row is committed, so two creates never take the same last place.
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
        let (mut servers, mut cents) = (0_i64, 0_i64);
        for row in &rows {
            servers += i64::from(row.get::<_, bool>(2));
            let price = row.get::<_, Option<&str>>(0).context("accepted price")?;
            cents = pricing::begun_cost(price, row.get(1), row.get(3), 2)?
                .checked_add(cents)
                .context("month's cost")?;
        }
        if servers > caps.servers || cents > caps.month_cents {
            return Err(wire::Error::sold_out().into());
        }
        Ok(())
    }
}
