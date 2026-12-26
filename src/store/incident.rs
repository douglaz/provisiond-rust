//! STO-54/56: the recorded recovery incident, as every component reads it.
use super::{Store, Transaction};
use anyhow::{Result, ensure};
use serde_json::Value;

const INCIDENT_LOCK: i64 = 0x5052_4f56_5245_434f;

pub async fn lock(tx: &mut Transaction) -> Result<()> {
    tx.rows("SELECT pg_advisory_xact_lock($1)", &[&INCIDENT_LOCK])
        .await?;
    Ok(())
}

pub async fn current(store: &Store) -> Result<Value> {
    store.value("SELECT COALESCE((SELECT to_jsonb(r) FROM provisiond.recovery_incidents r WHERE closed_at IS NULL),'null'::jsonb)::text", &[]).await
}

/// STO-56: report the retained incident, including after operator close.
pub async fn incident(store: &Store, id: &str) -> Result<Value> {
    store.value("SELECT COALESCE((SELECT to_jsonb(r) FROM provisiond.recovery_incidents r WHERE id=$1::text::uuid),'null'::jsonb)::text", &[&id]).await
}

/// STO-54: the five actors use a live read; an open record cannot prolong the
/// wall-clock freeze. Unsupported legacy history stays unavailable.
pub async fn frozen(store: &Store) -> Result<bool> {
    let r = store.value("SELECT jsonb_build_object('legacy',EXISTS(SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL AND legacy),'frozen',EXISTS(SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL AND (grace_ends_at IS NULL OR grace_ends_at>statement_timestamp())))::text", &[]).await?;
    ensure!(r["legacy"] == false, "unsupported legacy recovery incident");
    Ok(r["frozen"] == true)
}
