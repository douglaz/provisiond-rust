//! LDG-72: the meter quarantines a program reports when it starts.
use super::{Store, Transaction};
use crate::alarm::alarm_meter_quarantines;
use anyhow::Result;

// LDG-72: explain quarantines using the checks in migration 0003. Retained
// alerts can outlive the evidence that originally caused the quarantine.
const METER_QUARANTINES: &str = "
    SELECT COALESCE(json_agg(json_build_array(a.machine_id, COALESCE(NULLIF(concat_ws('; ',
        CASE WHEN m.native_terms IS NULL OR NOT EXISTS (
            SELECT 1 FROM provisiond.meter_totals t WHERE t.subject_kind='machine' AND t.subject_id=m.id
        ) THEN 'missing meter or pricing evidence' END,
        CASE WHEN EXISTS (
            SELECT 1 FROM provisiond.meter_totals t WHERE t.subject_kind='machine' AND t.subject_id=m.id
              AND (t.credit_num<0 OR t.credit_num>=t.credit_den)
        ) THEN 'rounding credit out of range' END,
        CASE WHEN EXISTS (
            SELECT 1 FROM provisiond.ledger_entries l LEFT JOIN provisiond.meter_totals t
              ON t.subject_kind='machine' AND t.subject_id=l.machine_id
              AND t.billing_period=split_part(l.idempotency_key,':',4)
            WHERE l.machine_id=m.id AND l.kind='usage_debit'
              AND (t.high_water_mark IS NULL OR provisiond.usage_increment_end(l.idempotency_key) IS NULL
                OR t.high_water_mark<provisiond.usage_increment_end(l.idempotency_key))
        ) THEN 'high-water check failed for a usage debit' END
    ), ''), a.reason)) ORDER BY a.machine_id), '[]')::text
    FROM provisiond.meter_alerts a JOIN provisiond.machines m ON m.id = a.machine_id
    WHERE m.meter_quarantined";

const RETAINED_METER_QUARANTINES: &str = "
    SELECT COALESCE(json_agg(json_build_array(a.machine_id, a.reason) ORDER BY a.machine_id), '[]')::text
    FROM provisiond.meter_alerts a JOIN provisiond.machines m ON m.id = a.machine_id
    WHERE m.meter_quarantined";

pub(crate) async fn meter_quarantines(tx: &mut Transaction) -> Result<Vec<(String, String)>> {
    let rows = tx.rows(METER_QUARANTINES, &[]).await?;
    Ok(serde_json::from_str(rows[0].get(0))?)
}

/// LDG-72: remind the operator of outstanding meter quarantines.
pub async fn report_meter_quarantines(store: &Store, component: &str) -> Result<()> {
    let retained = serde_json::from_value::<Vec<(String, String)>>(
        store.value(RETAINED_METER_QUARANTINES, &[]).await?,
    )?;
    if retained.is_empty() {
        return Ok(());
    }
    // LDG-72: keep cancellation and deletion available even if the bounded
    // ledger read for a more specific reason fails during startup.
    let explained = store
        .value(METER_QUARANTINES, &[])
        .await
        .and_then(|value| serde_json::from_value(value).map_err(Into::into));
    alarm_meter_quarantines(component, explained.unwrap_or(retained));
    Ok(())
}
