//! PRV-9/OPS-32 (ADR-0056): the store's side of temporary-key cleanup. Ownership comes from the
//! store and never from a key's name: a listed key is bound only where its tag's operation row is
//! present, belongs to the swept provider account and records that registration's identifier in
//! `request_summary.temporary_key_ids`.
use crate::store::Transaction;
use anyhow::{Result, ensure};
use serde_json::{Value, json};

/// A provider registration identifier as the store records it. A fingerprint is not one: only an
/// `id` the provider gave the registration names it (`PRV-9`: "a fingerprint binds nothing").
pub(in crate::engine) fn registration_id(value: &Value) -> Option<String> {
    match value {
        Value::String(id) if !id.is_empty() && id.len() <= 200 => Some(id.clone()),
        Value::Number(id) if id.is_u64() => Some(id.to_string()),
        _ => None,
    }
}

impl Transaction {
    /// PRV-9/STO-50: record the identifier the provider gave this create's key registration,
    /// under its running claim, before any order is sent. False when the claim is gone.
    pub(in crate::engine) async fn record_temporary_key(
        &mut self,
        id: &str,
        claim_number: i64,
        registration: &str,
    ) -> Result<bool> {
        Ok(!self
            .rows(
                "UPDATE provisiond.operations SET request_summary=jsonb_set(request_summary,
                    '{temporary_key_ids}',COALESCE(request_summary->'temporary_key_ids','[]')
                    ||CASE WHEN request_summary->'temporary_key_ids' ? $3 THEN '[]'::jsonb
                           ELSE jsonb_build_array($3::text) END)
                 WHERE id=$1::text::uuid AND status='running' AND kind='create' AND claim_number=$2
                 RETURNING id",
                &[&id, &claim_number, &registration],
            )
            .await?
            .is_empty())
    }

    /// PRV-26/32: an acknowledged fingerprint is durably bound to this order
    /// before its only POST. Without it, even after a lost key reply, no order left.
    pub(super) async fn record_order_fingerprint(
        &mut self,
        id: &str,
        claim: i64,
        fingerprint: &str,
        channel: &str,
    ) -> Result<bool> {
        Ok(!self.rows(
            "UPDATE provisiond.operations SET correlator_kind='ssh_key_fingerprint',correlator_value=$3,
                request_summary=jsonb_set(request_summary,'{correlator}',
                    jsonb_build_object('kind','ssh_key_fingerprint','value',$3::text,'channel',$4::text))
             WHERE id=$1::text::uuid AND claim_number=$2 AND status='running' AND kind='create'
               AND about_to_order_at IS NOT NULL
               AND (correlator_kind IS NULL OR (correlator_kind='ssh_key_fingerprint'
                   AND correlator_value=$3 AND request_summary#>>'{correlator,channel}'=$4))
             RETURNING id", &[&id,&claim,&fingerprint,&channel],
        ).await?.is_empty())
    }

    /// PRV-9: each listed key's binding, in listing order. `keys` holds objects with `operation`
    /// (the tag, a UUID or null) and `registration` (the identifier, or null). The reply gives,
    /// for each, `bound` (the store binds that registration to that operation on this account),
    /// `settled` (that operation succeeded or failed) and `provisioning` (a machine it produced
    /// reads `provisioning` in the store, or in this pass's `listing` of external states).
    pub(in crate::engine) async fn key_bindings(
        &mut self,
        account: &str,
        keys: &Value,
        listing: &Value,
    ) -> Result<Vec<Value>> {
        let rows = self
            .rows(
                "SELECT COALESCE(jsonb_agg(jsonb_build_object(
                    'bound',o.id IS NOT NULL,
                    'settled',COALESCE(o.status IN ('succeeded','failed'),false),
                    'provisioning',COALESCE(p.provisioning,false)) ORDER BY k.n),'[]')::text
                 FROM jsonb_array_elements($2::text::jsonb) WITH ORDINALITY AS k(key,n)
                 LEFT JOIN provisiond.operations o
                   ON k.key->>'operation' IS NOT NULL AND k.key->>'registration' IS NOT NULL
                  AND o.id::text=k.key->>'operation' AND o.provider_account=$1
                  AND jsonb_typeof(o.request_summary->'temporary_key_ids')='array'
                  AND o.request_summary->'temporary_key_ids' ? (k.key->>'registration')
                 LEFT JOIN LATERAL (
                    SELECT bool_or(m.state='provisioning'
                                   OR $3::text::jsonb->>m.external_id='provisioning') AS provisioning
                    FROM provisiond.machines m
                    WHERE o.id IS NOT NULL AND m.provider_account=$1
                      AND (m.id=o.machine_id
                           OR (m.correlator_kind='operation_uuid' AND m.correlator_value=o.id::text))
                 ) p ON true",
                &[&account, &keys.to_string(), &listing.to_string()],
            )
            .await?;
        let verdicts: Vec<Value> = serde_json::from_str(&rows[0].get::<_, String>(0))?;
        ensure!(
            verdicts.len() == keys.as_array().map_or(0, Vec::len),
            "key bindings"
        );
        Ok(verdicts)
    }

    /// PRV-9/OPS-32: a complete pass replaces its account's reports of the given kinds with what
    /// it kept and reported. A report already present keeps its first observation.
    pub(in crate::engine) async fn replace_cleanup_reports(
        &mut self,
        account: &str,
        kinds: &[&str],
        reports: &[Value],
    ) -> Result<()> {
        let kinds: Vec<String> = kinds.iter().map(|k| (*k).to_owned()).collect();
        let reports = json!(reports).to_string();
        self.rows(
            "WITH current AS (SELECT DISTINCT ON (r->>'kind',r->>'resource') r->>'kind' AS kind,
                    r->>'resource' AS resource,r->'details' AS details
                FROM jsonb_array_elements($3::text::jsonb) r
                WHERE NOT (r->>'kind'='machine' AND EXISTS(
                    SELECT 1 FROM provisiond.operations o WHERE o.provider_account=$1 AND o.kind='create'
                        AND o.status='needs_reconciliation' AND o.installation_step IS NOT NULL
                        AND o.correlator_kind='ssh_key_fingerprint'
                        AND o.request_summary->>'external_id'=r->>'resource'
                        AND o.error#>>'{details,reconciliation,ready_ipv4}'=r#>>'{details,address}'))),
             gone AS (DELETE FROM provisiond.cleanup_reports c WHERE c.provider_account=$1
                AND c.resource_kind=ANY($2) AND NOT EXISTS (SELECT 1 FROM current
                    WHERE current.kind=c.resource_kind AND current.resource=c.resource_id))
             INSERT INTO provisiond.cleanup_reports(provider_account,resource_kind,resource_id,details)
             SELECT $1,kind,resource,details FROM current
             ON CONFLICT DO NOTHING",
            &[&account, &kinds, &reports],
        )
        .await?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::registration_id;
    use serde_json::json;

    #[test]
    fn only_a_provider_registration_identifier_binds() {
        // PRV-9: a registration identifier binds; an absent, empty or non-scalar one does not.
        assert_eq!(registration_id(&json!("KEY-7")).as_deref(), Some("KEY-7"));
        assert_eq!(registration_id(&json!(42)).as_deref(), Some("42"));
        for value in [
            json!(null),
            json!(""),
            json!(-1),
            json!(1.5),
            json!(["KEY-7"]),
        ] {
            assert_eq!(registration_id(&value), None, "{value}");
        }
    }
}
