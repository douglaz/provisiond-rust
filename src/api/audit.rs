//! SEC-32/33/34 (pvr-jehj, D-83): one audit record per changing customer request.
//!
//! The record is printed from one place only, `connection` in `src/api/mod.rs` with its `reply`, which every
//! customer request passes through and which also prints the generic `http_response` line. The
//! handler never prints it: it only fills this per-request context as it learns who asked and how
//! far the write went, so a route added later reaches the same emission point. The context holds
//! identifiers and progress only, never a token, credential, idempotency key, body, invoice or
//! address (SEC-3, DOM-6).
use super::State;
use crate::store::{CommitOutcome, CommitReceipt, Component, Transaction};
use anyhow::{Context as _, Result, ensure};
use serde_json::{Value, json};
use std::{sync::Mutex, time::Duration};

/// The record's event name; the operator routes' record is `operator_decision`.
pub(super) const EVENT: &str = "customer_audit";
/// SEC-32/33 (D-131): the line written before the COMMIT is sent. It carries the fields of the
/// record it announces, named by `record`, so a crash before the reply still leaves who asked and
/// for what.
const COMMITTING: &str = "audit_before_commit";
/// How long a change waits for that line to be written, inside its transaction. The store ends a
/// transaction left idle for one second.
const COMMITTING_BOUND: Duration = Duration::from_millis(500);

/// How far a request's write went. Each later mark replaces the earlier one.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(super) enum Stage {
    /// Nothing was written yet.
    #[default]
    Started,
    /// A record under the request's key already existed. The reply is the stored one, or a refusal
    /// because that record is gone or belongs to another request; nothing new is written.
    Replay,
    /// The COMMIT was handed to the store, so it may have been sent, and neither its
    /// acknowledgement nor a refusal that proves nothing was written was observed.
    CommitSent,
    /// The write's COMMIT was acknowledged.
    Acknowledged,
}

#[derive(Default)]
struct Context {
    principal: Option<String>,
    credential: Option<&'static str>,
    generation: Option<i64>,
    tenant: Option<String>,
    machine: Option<String>,
    operation: Option<String>,
    stage: Stage,
}

/// The per-request audit context. `connection` makes one per request and reads it once.
pub(super) struct Audit {
    write: bool,
    verb: Option<&'static str>,
    context: Mutex<Context>,
}

/// The changing customer routes the first slice serves, by the name the record gives them.
/// Any other method and path an identified caller sends is recorded with no verb.
pub(super) fn verb(method: &str, path: &str) -> Option<&'static str> {
    if method != "POST" {
        return None;
    }
    match path {
        "/v1/enrol" => Some("signup"),
        "/v1/recovery/revoke" => Some("revoke"),
        "/v1/deposits" => Some("deposit"),
        "/v1/machines" => Some("create"),
        _ if path
            .strip_prefix("/v1/machines/")
            .and_then(|s| s.strip_suffix("/actions/delete"))
            .is_some() =>
        {
            Some("delete")
        }
        _ if path
            .strip_prefix("/v1/machines/")
            .and_then(|s| s.strip_suffix("/actions/extend-runway"))
            .is_some() =>
        {
            Some("extend_runway")
        }
        _ => None,
    }
}

/// The outcome word. `status` is the reply's status, or `None` when the handler was cancelled
/// before it answered.
pub(super) fn outcome(stage: Stage, verb: Option<&str>, status: Option<u16>) -> &'static str {
    match stage {
        Stage::Replay => "replayed",
        Stage::Acknowledged if matches!(verb, Some("create" | "delete")) => "accepted",
        Stage::Acknowledged => "succeeded",
        Stage::CommitSent => "uncertain",
        Stage::Started => match status {
            Some(status) if status >= 400 => "refused",
            None => "cancelled",
            // A changing request that answered without reaching a write: claim nothing.
            Some(_) => "uncertain",
        },
    }
}

impl Audit {
    pub(super) fn new(method: &str, path: &str) -> Self {
        Self {
            // The handler's own notion of a changing request: every method but GET.
            write: method != "GET",
            verb: verb(method, path),
            context: Mutex::new(Context::default()),
        }
    }
    fn with(&self, f: impl FnOnce(&mut Context)) {
        f(&mut self.context.lock().expect("audit context"));
    }
    /// A caller identified by its spending token or its recovery credential.
    pub(super) fn identify(&self, tenant: &str, credential: &'static str, generation: Option<i64>) {
        self.with(|c| {
            c.principal = Some(tenant.into());
            c.tenant = Some(tenant.into());
            c.credential = Some(credential);
            c.generation = generation;
        });
    }
    /// The tenant a signup is about to create. It has no caller identity.
    pub(super) fn signup(&self, tenant: &str) {
        self.with(|c| c.tenant = Some(tenant.into()));
    }
    /// The machine a delete names, once it is known to be the caller's, or the one a replayed
    /// create's operation reached.
    pub(super) fn machine(&self, machine: &str) {
        self.with(|c| c.machine = Some(machine.into()));
    }
    /// The operation a create or delete writes, known before its COMMIT is sent, or the one its
    /// matching replay names.
    pub(super) fn operation(&self, operation: &str) {
        self.with(|c| c.operation = Some(operation.into()));
    }
    pub(super) fn stage(&self, stage: Stage) {
        self.with(|c| c.stage = stage);
    }
    /// The observed result of the COMMIT handed to the store: acknowledged; nothing written (never
    /// dispatched, or rolled back or refused by the server); or still unknown.
    pub(super) fn committed(&self, outcome: &CommitOutcome) {
        self.with(|c| match outcome {
            CommitOutcome::Acknowledged => c.stage = Stage::Acknowledged,
            // Nothing was written, so the operation this write would have made does not exist.
            CommitOutcome::NotDispatched { .. } | CommitOutcome::Rejected { .. } => {
                c.stage = Stage::Started;
                c.operation = None;
                if c.principal.is_none() {
                    c.tenant = None;
                }
            }
            CommitOutcome::Unresolved { .. } => c.stage = Stage::CommitSent,
        });
    }
    pub(super) fn is_operation(&self) -> bool {
        matches!(self.verb, Some("create" | "delete"))
    }
    /// The record for this request, or `None` when it stays on the generic access line: a read, or
    /// a request whose caller was never identified (a wrong or missing token, a recovery credential
    /// that names no tenant, a refused signup). `body` is the reply; only a refusal's error kind
    /// and, on a create or delete reply, the operation id and machine id are read from it. A
    /// replayed operation view's own `error` is the operation's, not this request's.
    pub(super) fn event(
        &self,
        correlation: &str,
        status: Option<u16>,
        body: &Value,
    ) -> Option<Value> {
        let c = self.context.lock().expect("audit context");
        if !self.write {
            return None;
        }
        let tenant = c.tenant.clone()?;
        let answered = status.is_some_and(|s| s < 400);
        let from_body = |key: &str| {
            if answered && self.is_operation() {
                body[key].as_str().map(str::to_owned)
            } else {
                None
            }
        };
        let operation = c.operation.clone().or_else(|| from_body("id"));
        let machine = c.machine.clone().or_else(|| from_body("machine_id"));
        let error_kind = if answered {
            None
        } else {
            body["error"]["kind"].as_str().map(str::to_owned)
        };
        Some(json!({
            "event": EVENT,
            "correlation_id": correlation,
            "principal": c.principal,
            "credential": c.credential,
            "credential_generation": c.generation,
            "tenant": tenant,
            // The customer listener has no admin override (SEC-32's override fields are the
            // operator listener's).
            "admin_override": null,
            "verb": self.verb,
            "operation_id": operation,
            "operation_kind": match self.verb {
                Some(kind @ ("create" | "delete")) => Some(kind),
                _ => None,
            },
            "machine_id": machine,
            "outcome": outcome(c.stage, self.verb, status),
            "status": status,
            "error_kind": error_kind,
        }))
    }
}

impl State {
    /// SEC-32/33 (D-131): sends a changing request's COMMIT only after its record is written. A
    /// record that cannot be confirmed in time rolls the change back.
    pub(super) async fn commit_recorded(
        &self,
        component: &Component,
        tx: Transaction,
        mut record: Value,
    ) -> Result<CommitReceipt> {
        record["record"] = record["event"].take();
        record["event"] = json!(COMMITTING);
        record["outcome"] = json!("commit_sent");
        (self.trace)(record);
        let deadline = tokio::time::Instant::now() + COMMITTING_BOUND;
        if !self.store.flush_trace_until(deadline).await {
            tx.rollback().await?;
            anyhow::bail!("audit record not confirmed; nothing was written");
        }
        component.commit(tx)
    }
    /// A customer request's one COMMIT, with its record before it and its observed result after.
    pub(super) async fn commit_request(
        &self,
        component: &Component,
        tx: Transaction,
        audit: &Audit,
        correlation: &str,
    ) -> Result<()> {
        let record = audit
            .event(correlation, None, &Value::Null)
            .context("changing request without an audit record")?;
        let receipt = match self.commit_recorded(component, tx, record).await {
            Ok(receipt) => receipt,
            Err(error) => {
                let reason = "not sent".into();
                audit.committed(&CommitOutcome::NotDispatched { reason });
                return Err(error);
            }
        };
        audit.stage(Stage::CommitSent);
        let committed = receipt.wait().await?;
        audit.committed(&committed);
        ensure!(
            committed == CommitOutcome::Acknowledged,
            "write unacknowledged"
        );
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn verbs_name_the_changing_customer_routes_only() {
        assert_eq!(verb("POST", "/v1/enrol"), Some("signup"));
        assert_eq!(verb("POST", "/v1/recovery/revoke"), Some("revoke"));
        assert_eq!(verb("POST", "/v1/deposits"), Some("deposit"));
        assert_eq!(verb("POST", "/v1/machines"), Some("create"));
        assert_eq!(
            verb("POST", "/v1/machines/m/actions/delete"),
            Some("delete")
        );
        assert_eq!(
            verb("POST", "/v1/machines/m/actions/extend-runway"),
            Some("extend_runway")
        );
        assert_eq!(verb("POST", "/v1/enrol/token"), None);
        assert_eq!(verb("GET", "/v1/machines"), None);
        assert_eq!(verb("PUT", "/v1/machines"), None);
    }

    #[test]
    fn a_replay_is_never_succeeded_and_an_unacknowledged_write_claims_nothing() {
        for status in [Some(200), Some(202), Some(409), Some(410), None] {
            assert_eq!(outcome(Stage::Replay, Some("create"), status), "replayed");
            assert_eq!(
                outcome(Stage::CommitSent, Some("deposit"), status),
                "uncertain"
            );
        }
        assert_eq!(
            outcome(Stage::Acknowledged, Some("create"), Some(202)),
            "accepted"
        );
        assert_eq!(
            outcome(Stage::Acknowledged, Some("delete"), Some(202)),
            "accepted"
        );
        assert_eq!(
            outcome(Stage::Acknowledged, Some("deposit"), Some(200)),
            "succeeded"
        );
        assert_eq!(
            outcome(Stage::Acknowledged, Some("deposit"), Some(500)),
            "succeeded"
        );
        assert_eq!(
            outcome(Stage::Started, Some("create"), Some(503)),
            "refused"
        );
        assert_eq!(outcome(Stage::Started, Some("create"), None), "cancelled");
        assert_eq!(outcome(Stage::Started, None, Some(200)), "uncertain");
    }

    #[test]
    fn a_commit_known_to_write_nothing_is_refused_and_a_replay_carries_no_stored_error() {
        let commit = |outcome: CommitOutcome| {
            let audit = Audit::new("POST", "/v1/machines");
            audit.identify("t", "spending", Some(1));
            audit.operation("op");
            audit.stage(Stage::CommitSent);
            audit.committed(&outcome);
            let body = json!({"error": {"kind": "internal"}});
            let event = audit.event("c", Some(500), &body).expect("record");
            // An operation that was never written is not named: the field is present and null.
            let expected = if event["outcome"] == "refused" {
                Value::Null
            } else {
                json!("op")
            };
            assert_eq!(event.get("operation_id"), Some(&expected), "{event}");
            event["outcome"].clone()
        };
        let reason = || "r".to_owned();
        assert_eq!(
            commit(CommitOutcome::NotDispatched { reason: reason() }),
            "refused"
        );
        assert_eq!(
            commit(CommitOutcome::Rejected { reason: reason() }),
            "refused"
        );
        assert_eq!(
            commit(CommitOutcome::Unresolved { reason: reason() }),
            "uncertain"
        );
        assert_eq!(commit(CommitOutcome::Acknowledged), "accepted");
        // A replay answered from a failed operation's view: the view's error is the operation's.
        let replay = Audit::new("POST", "/v1/machines");
        replay.identify("t", "spending", Some(1));
        replay.stage(Stage::Replay);
        let view = json!({"id": "op", "machine_id": null, "error": {"kind": "conflict"}});
        let event = replay.event("c", Some(202), &view).expect("record");
        assert_eq!(event["outcome"], "replayed");
        assert_eq!(event["error_kind"], Value::Null);
        assert_eq!(event["operation_id"], "op");
    }

    #[test]
    fn only_identified_changing_requests_get_a_record() {
        let error = json!({"error": {"kind": "authentication"}});
        assert_eq!(
            Audit::new("POST", "/v1/machines").event("c", Some(401), &error),
            None
        );
        let read = Audit::new("GET", "/v1/balance");
        read.identify("t", "spending", Some(1));
        assert_eq!(read.event("c", Some(200), &json!({})), None);
        // A refused signup names no tenant, so it stays on the access line.
        let refused = Audit::new("POST", "/v1/enrol");
        assert_eq!(
            refused.event(
                "c",
                Some(400),
                &json!({"error": {"kind": "invalid_request"}})
            ),
            None
        );
    }

    #[test]
    fn the_record_holds_sec_32_fields_and_nothing_from_the_body_but_ids_and_kind() {
        let signup = Audit::new("POST", "/v1/enrol");
        signup.signup("t1");
        signup.stage(Stage::Acknowledged);
        let body = json!({"tenant_id": "t1", "spending_token": "pvd_s_secret", "recovery_credential": "pvd_r_secret"});
        let event = signup.event("c1", Some(200), &body).expect("signup record");
        assert_eq!(event["tenant"], "t1");
        assert_eq!(event["principal"], Value::Null);
        assert_eq!(event["credential"], Value::Null);
        assert_eq!(event["outcome"], "succeeded");
        assert!(!event.to_string().contains("secret"));
        let create = Audit::new("POST", "/v1/machines");
        create.identify("t2", "spending", Some(3));
        create.stage(Stage::Acknowledged);
        let event = create
            .event("c2", Some(202), &json!({"id": "op", "machine_id": null}))
            .expect("create record");
        let keys: Vec<_> = event.as_object().expect("object").keys().cloned().collect();
        assert_eq!(
            keys,
            [
                "admin_override",
                "correlation_id",
                "credential",
                "credential_generation",
                "error_kind",
                "event",
                "machine_id",
                "operation_id",
                "operation_kind",
                "outcome",
                "principal",
                "status",
                "tenant",
                "verb"
            ]
        );
        assert_eq!(event["operation_id"], "op");
        assert_eq!(event["operation_kind"], "create");
        assert_eq!(event["outcome"], "accepted");
        assert_eq!(event["principal"], "t2");
        assert_eq!(event["credential_generation"], 3);
    }
}
