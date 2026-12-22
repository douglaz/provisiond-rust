//! STO-54/56: operator incident entry, persisted progress and possible-loss reports.
//! This actor never takes the engine startup lock or advances its generation.
use crate::store::{CommitOutcome, Store, Transaction};
use crate::{provider, wire};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::borrow::Cow;

pub(crate) const INCIDENT_LOCK: i64 = 0x5052_4f56_5245_434f;

pub struct Establish {
    pub id: String,
    pub predecessor: Option<String>,
    pub expected_instant: Option<String>,
    pub evidence: Value,
    pub rederivation_seconds: i64,
    pub derivation_gap: i64,
}

/// STO-54: unknown clock/prefix provenance is retained, never guessed from an LSN
/// or event timestamp. This profile accepts no finite certificates yet: its local
/// fixture has no independently certified source/event clock error bounds.
///
/// SEC-3/4, DOM-6 (D-90): this is the one place the report's evidence is built, and the
/// operator's values it keeps are redacted here, before the incident row, the recovery
/// tool's output, any trace or any error message can hold them: the two unknown-reason
/// strings by `wire::redact_text`, the `reporting_input` JSON by `wire::redact_operator_input`,
/// and a reference holding a credential form is not a safe reference. The other operator
/// fields (`lower`, `upper`, `incident_id`) only decide `invalid_certificate_input` and are
/// not kept.
fn reporting_evidence(id: &str, evidence: &Value) -> Value {
    // Missing or invalid reporting inputs cannot add a recovery blockade. The
    // incident itself retains the unknown reasons under its own safe reference.
    let fallback = format!("unknown/{id}");
    let reference = evidence["reference"]
        .as_str()
        .filter(|reference| {
            !reference.is_empty()
                && reference.len() <= 256
                && reference
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_/.:".contains(&b))
                && matches!(wire::redact_text(reference), Cow::Borrowed(_))
        })
        .unwrap_or(&fallback);
    let lower = evidence["lower_unknown_reason"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("no certified source clock error and recovered continuous-prefix inclusion proof supplied");
    let upper = evidence["upper_unknown_reason"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("no certified event clock error and stopping/fencing certificate supplied");
    // STO-54: absent reporting input is an unknown, not an invalid certificate.
    let absent = evidence == &json!({"reporting_input":"absent"});
    let mut report = json!({"incident_id":id,"reference":reference,"lower_unknown_reason":wire::redact_text(lower),
        "upper_unknown_reason":wire::redact_text(upper),"finite_duration_established":false,
        "invalid_certificate_input":!absent && (!evidence["lower"].is_null() || !evidence["upper"].is_null() || evidence["incident_id"]!=id),
        "certificate_support":"not run: source/event clock and continuous-prefix certificates unavailable"});
    if let Some(input) = evidence.get("reporting_input") {
        report["reporting_input"] = wire::redact_operator_input(input.clone());
    }
    report
}

pub(crate) async fn lock(tx: &mut Transaction) -> Result<()> {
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

/// STO-56: the retained event ID and predecessor identify one operator event.
/// Every successful call includes an acknowledged COMMIT, including no-op retry.
pub async fn establish(store: &Store, request: Establish) -> Result<Value> {
    uuid::Uuid::parse_str(&request.id)?;
    if let Some(id) = &request.predecessor {
        uuid::Uuid::parse_str(id)?;
    }
    ensure!(
        request.rederivation_seconds > 0
            && request.rederivation_seconds <= i32::MAX as i64
            && request.derivation_gap > 0
            && request.derivation_gap <= crate::wire::SAFE_INTEGER,
        "OVR-19 recovery interval and derivation gap must be positive and bounded"
    );
    let mut tx = store.begin().await?;
    lock(&mut tx).await?;
    if crate::store::test_defect("w7_lossless_restart") {
        ensure!(
            store.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
            "control no-op unacknowledged"
        );
        return Ok(Value::Null);
    }
    let existing = tx.rows("SELECT to_jsonb(r)::text FROM provisiond.recovery_incidents r WHERE id=$1::text::uuid FOR UPDATE", &[&request.id]).await?;
    let report = if let Some(row) = existing.first() {
        let retained: Value = serde_json::from_str(row.get::<_, &str>(0))?;
        ensure!(
            retained["legacy"] == false,
            "unsupported legacy incident lacks establishment prerequisites"
        );
        ensure!(
            retained["supersedes_incident_id"].as_str() == request.predecessor.as_deref(),
            "STO-56 predecessor mismatch; keep components stopped"
        );
        if let Some(instant) = &request.expected_instant {
            let same = tx.rows("SELECT restore_instant=$2::text::timestamptz FROM provisiond.recovery_incidents WHERE id=$1::text::uuid", &[&request.id, instant]).await?[0].get::<_, bool>(0);
            ensure!(
                same,
                "STO-56 restore instant mismatch; keep components stopped"
            );
        }
        // The evidence is deliberately not recomputed on a matching continuation.
        if crate::store::test_defect("w7_retry_reset") {
            tx.rows("UPDATE provisiond.recovery_incidents SET steps_completed=0,grace_ends_at=NULL WHERE id=$1::text::uuid RETURNING id", &[&request.id]).await?;
        }
        retained
    } else {
        ensure!(
            request.expected_instant.is_none(),
            "uncommitted event must use the new inserting transaction's instant"
        );
        let evidence = reporting_evidence(&request.id, &request.evidence);
        let predecessor = tx.rows("SELECT id::text FROM provisiond.recovery_incidents WHERE closed_at IS NULL FOR UPDATE", &[]).await?;
        let predecessor = predecessor.first().map(|r| r.get::<_, String>(0));
        ensure!(
            predecessor == request.predecessor,
            "STO-56 current predecessor mismatch; keep components stopped"
        );
        tx.rows("UPDATE provisiond.recovery_incidents SET closed_at=transaction_timestamp() WHERE closed_at IS NULL RETURNING id", &[]).await?;
        // STO-56: snapshot retained terminations in the same write that establishes the incident.
        let rows = tx.rows("INSERT INTO provisiond.recovery_incidents(id,restore_instant,history_evidence_ref,history_evidence,supersedes_incident_id,rederivation_seconds,derivation_gap)
            VALUES($1::text::uuid,transaction_timestamp(),$2,$3::text::jsonb || jsonb_build_object(
                'terminated_at_establishment', (SELECT COALESCE(jsonb_agg(provider_account ORDER BY provider_account),'[]'::jsonb)
                FROM provisiond.provider_account_status WHERE status='terminated' AND source='operator_record')),
                $4::text::uuid,$5,$6) RETURNING to_jsonb(recovery_incidents)::text",
            &[&request.id,&evidence["reference"].as_str(),&evidence.to_string(),&request.predecessor,&request.rederivation_seconds,&request.derivation_gap]).await?;
        tx.rows("UPDATE provisiond.operations SET restore_markers_untrusted=true WHERE kind IN ('install','rescue_inventory') AND status IN ('queued','running','needs_reconciliation') RETURNING id", &[]).await?;
        if crate::store::test_defect("w7_supersession_inherits") && request.predecessor.is_some() {
            tx.rows("UPDATE provisiond.recovery_incidents r SET steps_completed=p.steps_completed,grace_ends_at=p.grace_ends_at FROM provisiond.recovery_incidents p WHERE r.id=$1::text::uuid AND p.id=r.supersedes_incident_id RETURNING r.id", &[&request.id]).await?;
        }
        if crate::store::test_defect("w7_finite_guess") {
            tx.rows("UPDATE provisiond.recovery_incidents SET lost_window_starts_at=restore_instant,loss_end_at=restore_instant,history_evidence=jsonb_set(history_evidence,'{finite_duration_established}','true') WHERE id=$1::text::uuid RETURNING id", &[&request.id]).await?;
        }
        serde_json::from_str::<Value>(rows[0].get::<_, &str>(0))?
    };
    ensure!(
        store.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "incident establishment unacknowledged; keep components stopped and retry the retained event ID"
    );
    Ok(report)
}

/// STO-54: the five actors use a live read; an open record cannot prolong the
/// wall-clock freeze. Unsupported legacy history stays unavailable.
pub async fn frozen(store: &Store) -> Result<bool> {
    let r = store.value("SELECT jsonb_build_object('legacy',EXISTS(SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL AND legacy),'frozen',EXISTS(SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL AND (grace_ends_at IS NULL OR grace_ends_at>statement_timestamp())))::text", &[]).await?;
    ensure!(r["legacy"] == false, "unsupported legacy recovery incident");
    Ok(r["frozen"] == true)
}

/// STO-54(1): a separate operator recovery actor re-establishes account status
/// before an engine can take its startup lock. No engine-generation write occurs.
pub async fn prepare(store: std::sync::Arc<Store>) -> Result<()> {
    let incident = current(&store).await?;
    ensure!(
        !incident.is_null() && incident["legacy"] == false,
        "missing established incident"
    );
    let component = store.component();
    component.trace(json!({"event":"recovery_loss_report","incident":incident}));
    if incident["steps_completed"].as_i64().context("step marks")? >= 1 {
        // LDG-72: the audit may have committed before its reply was lost.
        return crate::entry::report_meter_quarantines(&store, "recovery").await;
    }
    let id = incident["id"].as_str().context("incident ID")?;
    let accounts = store.value("SELECT COALESCE(jsonb_agg(jsonb_build_object('account',p.account,'descriptor',p.descriptor,'status',s.status) ORDER BY p.account),'[]'::jsonb)::text FROM provisiond.provider_accounts p JOIN provisiond.provider_account_status s ON s.provider_account=p.account", &[]).await?;
    let mut statuses = Vec::new();
    let mut probes = Vec::new();
    for account in accounts.as_array().context("configured accounts")? {
        let name = account["account"].as_str().context("account name")?;
        let old = account["status"].as_str().context("account status")?;
        if matches!(old, "terminated" | "credentials_rejected") {
            statuses.push((name.to_owned(), old));
            continue;
        }
        let (descriptor, driver) =
            provider::Driver::configured(&component, name, &account["descriptor"])?;
        let credential = driver.credential_id(name, &descriptor);
        probes.push((name.to_owned(), descriptor, driver, credential));
    }
    // PRV-41: one refusal stops the credential on every account configured with it.
    let mut refused = std::collections::BTreeSet::new();
    for (name, descriptor, driver, credential) in &probes {
        if refused.contains(credential) {
            statuses.push((name.clone(), "credentials_rejected"));
            continue;
        }
        let probe = json!({"account":name,"recovery":true});
        let reply = driver.call(&component, descriptor, "/offers", &probe).await;
        let status = match reply {
            Ok(v) if v.is_array() => "healthy",
            Err(error) if error.0["kind"] == "authentication" => {
                let refused_at = chrono::Utc::now();
                refused.insert(credential);
                let affected: Vec<String> = probes
                    .iter()
                    .filter(|(_, _, _, other)| other == credential)
                    .map(|(name, ..)| name.clone())
                    .collect();
                for account in &affected {
                    provider::refusal_alarm("recovery", account);
                }
                // Record before another account or the recovery audit can fail. The step mark is
                // separate.
                let mut tx = component.begin().await?;
                provider::record_stop(&mut tx, &affected, &refused_at).await?;
                ensure!(
                    component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
                    "provider credential stop unacknowledged"
                );
                "credentials_rejected"
            }
            _ => "account_unreachable",
        };
        statuses.push((name.clone(), status));
    }
    let mut tx = component.begin().await?;
    lock(&mut tx).await?;
    let row = tx.rows("SELECT steps_completed FROM provisiond.recovery_incidents WHERE id=$1::text::uuid AND closed_at IS NULL FOR UPDATE", &[&id]).await?;
    ensure!(row.len() == 1, "incident changed during pre-lock recovery");
    if row[0].get::<_, i32>(0) == 0 {
        // LDG-72: before serving restored subjects, reuse the offline audit.
        // Consistent restored marks/entries can pass while history is missing.
        tx.rows("SELECT provisiond.audit_machine_meters()", &[])
            .await?;
        // STO-47: the operator runs this step. `driver_observation` belongs to PRV-41's stop alone.
        for (name, status) in statuses {
            tx.rows("UPDATE provisiond.provider_account_status SET status=$2,source='operator_record',observed_at=transaction_timestamp(),updated_at=transaction_timestamp() WHERE provider_account=$1 AND status NOT IN ('terminated','credentials_rejected') RETURNING provider_account", &[&name,&status]).await?;
        }
        tx.rows("UPDATE provisiond.recovery_incidents SET steps_completed=1 WHERE id=$1::text::uuid AND steps_completed=0 RETURNING id", &[&id]).await?;
    }
    let quarantines = crate::entry::meter_quarantines(&mut tx).await?;
    ensure!(
        component.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "pre-lock recovery unacknowledged"
    );
    crate::entry::alarm_meter_quarantines("recovery", quarantines);
    component.trace(json!({"event":"recovery_step_acknowledged","incident":id,"step":1,"actor":"operator-recovery"}));
    Ok(())
}

/// STO-56: close reads current disposition while a table lock orders every
/// concurrent machine attach/fence-clear before or after this transaction.
pub async fn close(store: &Store, id: &str) -> Result<()> {
    uuid::Uuid::parse_str(id)?;
    let mut tx = store.begin().await?;
    lock(&mut tx).await?;
    tx.rows("LOCK TABLE provisiond.machines IN SHARE MODE", &[])
        .await?;
    let rows = tx.rows("SELECT steps_completed=3 AND grace_ends_at<=transaction_timestamp(),legacy FROM provisiond.recovery_incidents WHERE id=$1::text::uuid AND closed_at IS NULL FOR UPDATE", &[&id]).await?;
    ensure!(
        rows.len() == 1 && !rows[0].get::<_, bool>(1),
        "missing supported open incident"
    );
    ensure!(
        rows[0].get::<_, bool>(0),
        "step 3 and wall-clock grace must complete before close"
    );
    // STO-56 (D-117): a prior terminal account with no work needs no second
    // inspection. Recovery can quarantine a create whose dispatch marker was
    // lost, and OPS-33 can release its commitment before resolution.
    let accounts = tx
        .rows(
            "WITH missing_pass AS (
            SELECT a.account, s.status, s.source,
                   CASE
                       WHEN r.history_evidence ? 'terminated_at_establishment'
                           THEN (r.history_evidence->'terminated_at_establishment') ? a.account
                       WHEN jsonb_typeof(r.history_evidence->'legacy_termination_evidence'->a.account)='string'
                            AND btrim(r.history_evidence->'legacy_termination_evidence'->>a.account)<>''
                           THEN true
                   END AS recorded_before,
                   EXISTS(SELECT 1 FROM provisiond.machines m
                          WHERE m.provider_account=a.account AND m.state<>'deleted')
                   OR EXISTS(SELECT 1 FROM provisiond.commitments c
                             JOIN provisiond.machines m ON m.id=c.machine_id
                             WHERE m.provider_account=a.account AND c.state='open')
                   OR EXISTS(SELECT 1 FROM provisiond.operations o
                             LEFT JOIN provisiond.commitments c ON c.id=o.commitment_id
                             WHERE o.provider_account=a.account
                               AND (c.state='open' OR (o.kind='create'
                                    AND o.status IN ('queued','running','needs_reconciliation')
                                    AND o.resolution IS NULL))) AS outstanding
            FROM provisiond.provider_accounts a
            CROSS JOIN provisiond.recovery_incidents r
            LEFT JOIN provisiond.provider_account_status s ON s.provider_account=a.account
            WHERE r.id=$1::text::uuid AND NOT EXISTS(
                SELECT 1 FROM provisiond.recovery_account_passes p
                WHERE p.incident_id=r.id AND p.provider_account=a.account
                  AND p.second_completed_at IS NOT NULL)
        )
        SELECT account, CASE
            WHEN status IS DISTINCT FROM 'terminated' THEN 'second account pass missing'
            WHEN source IS DISTINCT FROM 'operator_record' THEN 'current termination lacks operator provenance'
            WHEN recorded_before IS NULL THEN 'incident has no establishment termination snapshot or qualifying legacy attestation'
            WHEN NOT recorded_before THEN 'termination was absent from the establishment snapshot'
            ELSE 'terminated account has outstanding recovery work'
        END
        FROM missing_pass
        WHERE status IS DISTINCT FROM 'terminated' OR source IS DISTINCT FROM 'operator_record'
           OR recorded_before IS NOT TRUE OR outstanding
        ORDER BY account",
            &[&id],
        )
        .await?;
    ensure!(
        accounts.is_empty(),
        "STO-56 account obligations remain unsatisfied: {}",
        accounts
            .iter()
            .map(|row| format!("{}: {}", row.get::<_, String>(0), row.get::<_, String>(1)))
            .collect::<Vec<_>>()
            .join(", ")
    );
    let unmet = tx.rows("SELECT EXISTS(SELECT 1 FROM provisiond.recovery_waiting_parents WHERE incident_id=$1::text::uuid AND disposition IS NULL) OR EXISTS(SELECT 1 FROM provisiond.machines m CROSS JOIN provisiond.recovery_incidents r WHERE r.id=$1::text::uuid AND m.state<>'deleted' AND m.destroy_committed IS NULL AND provisiond.recovery_rate_present(m.native_terms->'offer'->>'currency',r.grace_ends_at-r.rederivation_seconds*interval '1 second',transaction_timestamp())<r.rederivation_seconds)", &[&id]).await?[0].get::<_,bool>(0);
    ensure!(
        !unmet,
        "STO-56 waiting parents or per-currency grace remains unsatisfied"
    );
    tx.rows("UPDATE provisiond.recovery_incidents SET closed_at=transaction_timestamp() WHERE id=$1::text::uuid AND closed_at IS NULL RETURNING id", &[&id]).await?;
    ensure!(
        store.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "incident close unacknowledged; inspect retained record"
    );
    Ok(())
}

/// STO-54/56: a local database operator explicitly disposes a held parent. This
/// adds no suspension enqueuer or fan-out worker to the simulator profile.
pub async fn parent(
    store: &Store,
    incident: &str,
    operation: &str,
    disposition: &str,
) -> Result<()> {
    ensure!(
        matches!(disposition, "confirmed" | "cancelled"),
        "invalid parent disposition"
    );
    uuid::Uuid::parse_str(incident)?;
    uuid::Uuid::parse_str(operation)?;
    let mut tx = store.begin().await?;
    lock(&mut tx).await?;
    let rows=tx.rows("SELECT o.tenant_id FROM provisiond.recovery_waiting_parents p JOIN provisiond.operations o ON o.id=p.operation_id JOIN provisiond.recovery_incidents r ON r.id=p.incident_id WHERE r.id=$1::text::uuid AND r.closed_at IS NULL AND o.id=$2::text::uuid AND o.kind='suspend_tenant'", &[&incident,&operation]).await?;
    let tenant: String = rows
        .first()
        .context("no waiting parent in current incident")?
        .get(0);
    tx.serialize_tenants(&[&tenant]).await?;
    let changed=tx.rows("UPDATE provisiond.recovery_waiting_parents SET disposition=$3 WHERE incident_id=$1::text::uuid AND operation_id=$2::text::uuid AND (disposition IS NULL OR disposition=$3) RETURNING operation_id", &[&incident,&operation,&disposition]).await?;
    ensure!(
        changed.len() == 1,
        "waiting parent already received a different operator disposition"
    );
    if disposition == "cancelled" {
        tx.rows("UPDATE provisiond.operations SET status='failed',request=NULL,error=COALESCE(error,jsonb_build_object('kind','internal','message','recovery parent cancelled by operator','retryable',false,'details','{}'::jsonb)),revision=revision+1,updated_at=transaction_timestamp() WHERE id=$1::text::uuid AND status IN ('queued','running','needs_reconciliation') RETURNING id", &[&operation]).await?;
    }
    ensure!(
        store.commit(tx)?.wait().await? == CommitOutcome::Acknowledged,
        "parent decision unacknowledged"
    );
    Ok(())
}

/// SEC-3/4, DOM-6 (D-90): the evidence builder redacts what the operator supplies before
/// anything keeps it. Every secret here is made up for the run (`auth::secret`).
#[cfg(test)]
mod tests {
    use super::reporting_evidence;
    use serde_json::{Value, json};

    const ID: &str = "8d0f6c1e-2f0a-4c8e-9d61-3b7f2a5c9e10";
    const MARK: &str = "[redacted]";

    fn made_up(prefix: &str) -> String {
        crate::auth::secret(prefix).expect("random bytes")
    }

    /// The evidence an operator's file gives, with the default reasons and reference.
    fn build(extra: Value) -> Value {
        let mut evidence = json!({"incident_id": ID, "reference": "local-history/x"});
        for (key, value) in extra.as_object().expect("object") {
            evidence[key] = value.clone();
        }
        reporting_evidence(ID, &evidence)
    }

    fn clear(report: &Value, secrets: &[&str]) {
        let text = report.to_string();
        for (position, secret) in secrets.iter().enumerate() {
            assert!(
                !text.contains(secret),
                "secret {position} kept in the clear"
            );
        }
    }

    #[test]
    fn a_credential_keyed_value_at_the_top_level_is_redacted() {
        let (token, password) = (made_up("t-"), made_up("p-"));
        let report = build(
            json!({"reporting_input": {"token": token, "password": password, "tool": "pg_waldump"}}),
        );
        assert_eq!(
            report["reporting_input"],
            json!({"token": MARK, "password": MARK, "tool": "pg_waldump"})
        );
        clear(&report, &[&token, &password]);
    }

    #[test]
    fn a_credential_keyed_value_nested_in_an_object_is_redacted() {
        let (secret, key) = (made_up("s-"), made_up("k-"));
        let report = build(
            json!({"reporting_input": {"source": {"connection": {"db_password": secret, "user": "operator"},
            "api_key": key, "host": "standby-2"}}}),
        );
        assert_eq!(
            report["reporting_input"],
            json!({"source": {"connection": {"db_password": MARK, "user": "operator"}, "api_key": MARK, "host": "standby-2"}})
        );
        clear(&report, &[&secret, &key]);
    }

    #[test]
    fn a_credential_keyed_value_inside_an_array_is_redacted() {
        let (credential, private_key) = (made_up("c-"), made_up("k-"));
        let report = build(
            json!({"reporting_input": {"observations": [{"lsn": "0/1234", "credential": credential},
            [{"ssh_private_key": private_key}], "plain"]}}),
        );
        assert_eq!(
            report["reporting_input"],
            json!({"observations": [{"lsn": "0/1234", "credential": MARK}, [{"ssh_private_key": MARK}], "plain"]})
        );
        clear(&report, &[&credential, &private_key]);
    }

    #[test]
    fn a_key_in_another_letter_case_is_redacted() {
        let (bearer, secret, token) = (made_up("Bearer "), made_up("x-"), made_up("y-"));
        let report = build(
            json!({"reporting_input": {"Authorization": bearer, "Client_SECRET": secret, "TOKEN": token}}),
        );
        assert_eq!(
            report["reporting_input"],
            json!({"Authorization": MARK, "Client_SECRET": MARK, "TOKEN": MARK})
        );
        clear(&report, &[&bearer, &secret, &token]);
    }

    #[test]
    fn a_credential_form_inside_a_string_value_is_redacted() {
        let (recovery, spending) = (made_up("pvd_r_"), made_up("PVD_S_"));
        let admission = format!("pvd_a_1764900000.{}.{}", made_up(""), made_up(""));
        // A spending token cut short after 24 of its hex digits.
        let cut = made_up("pvd_s_")[..30].to_owned();
        let report = build(
            json!({"reporting_input": {"note": format!("pasted {recovery} by mistake."),
            "lines": [format!("bearer={spending};"), format!("({admission}).checkpoint"),
                format!("{recovery}.checkpoint and {cut}_tail"), format!("{spending}failed")], "count": 3}}),
        );
        // Only the credential's own bytes are replaced: what follows it is kept, hex letters
        // after a whole credential's 64 digits included.
        assert_eq!(
            report["reporting_input"],
            json!({"note": "pasted [redacted] by mistake.", "lines": ["bearer=[redacted];", "([redacted]).checkpoint",
                "[redacted].checkpoint and [redacted]_tail", "[redacted]failed"], "count": 3})
        );
        clear(&report, &[&recovery, &spending, &admission, &cut]);
    }

    #[test]
    fn a_credential_form_inside_each_reason_string_is_redacted() {
        let (lower_token, upper_token) = (made_up("pvd_s_"), made_up("pvd_s_"));
        let report = build(
            json!({"lower_unknown_reason": format!("no source clock bound; token {lower_token} was pasted"),
            "upper_unknown_reason": format!("{upper_token}: no event clock bound")}),
        );
        assert_eq!(
            report["lower_unknown_reason"],
            "no source clock bound; token [redacted] was pasted"
        );
        assert_eq!(
            report["upper_unknown_reason"],
            "[redacted]: no event clock bound"
        );
        clear(&report, &[&lower_token, &upper_token]);
    }

    #[test]
    fn a_key_holding_a_credential_form_is_redacted_without_losing_a_value() {
        let (one, two) = (made_up("pvd_s_"), made_up("pvd_r_"));
        let report =
            build(json!({"reporting_input": {one.clone(): 1, two.clone(): 2, "[redacted]": 3}}));
        // Renamed keys take their suffixes in the order of their original text (`pvd_r_` first).
        assert_eq!(
            report["reporting_input"],
            json!({"[redacted]": 3, "[redacted] (2)": 2, "[redacted] (3)": 1})
        );
        clear(&report, &[&one, &two]);
    }

    #[test]
    fn a_reference_holding_a_credential_form_is_not_kept() {
        let token = made_up("pvd_s_");
        let report = build(json!({"reference": format!("local-history/{token}")}));
        assert_eq!(report["reference"], format!("unknown/{ID}"));
        clear(&report, &[&token]);
    }

    #[test]
    fn an_input_without_credentials_is_kept_byte_for_byte() {
        // `pvd_` that starts no issued form is ordinary text, in a reason, a value, a key and the
        // reference alike: an issued prefix followed by fewer than 16 hex digits included.
        let input = json!({"incident_id": ID, "reference": "local-history/pvd_s_backup.wal:2026-12-06",
            "lower_unknown_reason": "no certified source clock error; pvd_backups, pvd-backup, pvd.s_, pvd_s_ and PVD_A_x are no credentials",
            "upper_unknown_reason": "restore from pvd_s_backup and pvd_r_eplica; pvd_a_2026 rollout",
            "reporting_input": {"tool": "pg_waldump", "tokens_seen": 0, "owner": "ops", "nested": [{"lsn": "0/16B3748", "x": null},
                true, 1.5, "Bearer-less text", "pvd_r_ prefix, pvd_a_.ff, pvd_a_1764900000.cafe"], "": "", "pvd_backups": "kept"}});
        // What the code before D-90 built from this input: the operator's values verbatim.
        let expected = r#"{"certificate_support":"not run: source/event clock and continuous-prefix certificates unavailable","finite_duration_established":false,"incident_id":"8d0f6c1e-2f0a-4c8e-9d61-3b7f2a5c9e10","invalid_certificate_input":false,"lower_unknown_reason":"no certified source clock error; pvd_backups, pvd-backup, pvd.s_, pvd_s_ and PVD_A_x are no credentials","reference":"local-history/pvd_s_backup.wal:2026-12-06","reporting_input":{"":"","nested":[{"lsn":"0/16B3748","x":null},true,1.5,"Bearer-less text","pvd_r_ prefix, pvd_a_.ff, pvd_a_1764900000.cafe"],"owner":"ops","pvd_backups":"kept","tokens_seen":0,"tool":"pg_waldump"},"upper_unknown_reason":"restore from pvd_s_backup and pvd_r_eplica; pvd_a_2026 rollout"}"#;
        assert_eq!(reporting_evidence(ID, &input).to_string(), expected);
    }
}
