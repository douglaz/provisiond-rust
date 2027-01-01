//! API-4/5/27/48/64/68, WIR-34/35/51/55: isolated operator authority.
use super::*;
use crate::wire::opaque;
use std::{ffi::OsString, os::unix::ffi::OsStrExt, path::Path};

pub(super) struct Authority {
    pub address: SocketAddr,
    principals: Vec<(String, String, bool)>,
}
impl Authority {
    pub fn names(&self, principal: &str) -> bool {
        self.principals.iter().any(|(id, _, _)| id == principal)
    }
    pub async fn exclude_customer_credentials(&self, store: &Store) -> Result<()> {
        let digests: Vec<String> = self
            .principals
            .iter()
            .map(|(_, digest, _)| digest.clone())
            .collect();
        let collision=store.value("SELECT to_json(EXISTS(SELECT 1 FROM provisiond.tenants WHERE credential_digest=ANY($1::text[]) OR recovery_digest=ANY($1::text[])))::text",&[&digests]).await?;
        ensure!(
            collision != true,
            "operator authority must not contain a customer credential"
        );
        Ok(())
    }
    pub fn load() -> Result<Option<Self>> {
        let Some(address) = std::env::var("PROVISIOND_OPERATOR_LISTEN").ok() else {
            return Ok(None);
        };
        let address = crate::address::loopback(&address)?;
        let path = crate::environment::var("PROVISIOND_OPERATOR_AUTHORITY")?;
        let config: Value = serde_json::from_slice(&std::fs::read(path)?)?;
        // D-80 (pvr-qe54): the rule `entry::database_url` follows, also for the unnamed-file check.
        let directory = crate::environment::credentials_directory();
        let principals = principals(&config, directory.as_deref(), &|name: &str| {
            std::env::var_os(name)
        })?;
        Ok(Some(Self {
            address,
            principals,
        }))
    }
    fn authenticate(&self, r: &Request) -> Option<(&str, bool)> {
        let token = r.headers.get("authorization")?.strip_prefix("Bearer ")?;
        let digest = wire::digest(token.as_bytes());
        self.principals
            .iter()
            .find(|(_, expected, _)| bool::from(expected.as_bytes().ct_eq(digest.as_bytes())))
            .map(|(id, _, admin)| (id.as_str(), *admin))
    }
}
/// The prefix of each credential the shipped API unit's
/// `LoadCredential=operator-tokens:<directory>/` delivers: systemd names every file of the token
/// directory `operator-tokens_<file name>`, and the file name is the entry's `token_env` (D-79).
const TOKEN_CREDENTIAL: &str = "operator-tokens_";
/// API-4: "A minimum length MUST be enforced at startup (24 bytes is a reasonable floor)".
const TOKEN_FLOOR: usize = 24;

/// One process environment read, by name.
type Environment<'a> = &'a dyn Fn(&str) -> Option<OsString>;

/// API-4 (amended 2026-12-01), SEC-2, SEC-3, D-79: the operator principals and their token digests.
/// Each token comes from exactly one source, the environment or a credential file in `directory`,
/// named by the entry's `token_env`. The floor and the duplicate check apply whichever source each
/// token came from. Every refusal names the setting, never any part of a token.
fn principals(
    config: &Value,
    directory: Option<&Path>,
    environment: Environment,
) -> Result<Vec<(String, String, bool)>> {
    let mut principals = Vec::new();
    let mut names = std::collections::BTreeSet::new();
    let mut digests = BTreeMap::new();
    for entry in config
        .as_array()
        .context("operator authority must be a list")?
    {
        ensure!(
            entry.as_object().is_some_and(|o| o.len() == 3),
            "operator authority fields"
        );
        let principal = entry["principal"]
            .as_str()
            .filter(|s| opaque(s))
            .context("opaque operator principal required")?;
        let setting = entry["token_env"]
            .as_str()
            .context("token environment name")?;
        let token = token(setting, directory, environment)?;
        ensure!(
            token.len() >= TOKEN_FLOOR,
            "operator token {setting} is shorter than {TOKEN_FLOOR} bytes"
        );
        let digest = wire::digest(token.as_bytes());
        drop(token);
        ensure!(
            names.insert(principal.to_owned()),
            "duplicate operator principal {principal}"
        );
        if let Some(earlier) = digests.insert(digest.clone(), setting) {
            if earlier == setting {
                anyhow::bail!("operator token {setting} is named by more than one authority entry");
            }
            anyhow::bail!("operator tokens {earlier} and {setting} are the same token");
        }
        principals.push((
            principal.into(),
            digest,
            entry["admin"].as_bool().context("operator admin flag")?,
        ));
    }
    ensure!(!principals.is_empty(), "empty operator authority");
    if let Some(directory) = directory {
        // Only a setting name is looked up as a file, so only it can name one.
        unnamed_token_credentials(directory, |name| {
            setting_name(name) && digests.values().any(|setting| *setting == name)
        })?;
    }
    Ok(principals)
}

/// API-4: one token, from the credential file `operator-tokens_<setting>` when the supervisor
/// delivered it, otherwise from the environment setting. A name present in both refuses startup
/// before the file's content is judged. One trailing newline in a file is not part of the token;
/// a file token that still holds a line break anywhere refuses startup (D-79, D-80).
fn token(setting: &str, directory: Option<&Path>, environment: Environment) -> Result<String> {
    // D-79: the name becomes part of a path only when it is a plain setting name, which rules out
    // `/`, `.`, `..` and every other path component. Any other name cannot name a credential file
    // and is read from the environment, as before.
    let Some(directory) = directory.filter(|_| setting_name(setting)) else {
        return environment_token(setting, environment);
    };
    let credential = format!("{TOKEN_CREDENTIAL}{setting}");
    let content = match std::fs::read(directory.join(&credential)) {
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return environment_token(setting, environment);
        }
        content => content,
    };
    ensure!(
        environment(setting).is_none(),
        "{setting} is set in the environment and as credential {credential}; \
         remove it from the environment file"
    );
    let bytes = content.map_err(|error| {
        anyhow::anyhow!(
            "credential {credential} ({setting}) cannot be read: {}",
            error.kind()
        )
    })?;
    let mut token = String::from_utf8(bytes).map_err(|_| {
        anyhow::anyhow!("credential {credential} ({setting}) is not valid UTF-8 text")
    })?;
    if token.ends_with('\n') {
        token.pop();
    }
    // D-79: the HTTP parser trims white space from the end of a header value (`http::read`), so a
    // token that ends with any (a second newline or a carriage return included) could never
    // authenticate; refuse it by name instead. White space at the start survives after `Bearer `.
    ensure!(
        token.trim_end() == token,
        "credential {credential} ({setting}) ends with white space, which no request can carry"
    );
    // D-80 (pvr-yy3j): a header line ends at CR LF (`http::read`), and a header value may hold
    // neither CR nor LF, so a token with either at its start or inside it could never authenticate
    // either. The message names the setting and the credential only (SEC-3).
    ensure!(
        !token.contains(['\r', '\n']),
        "credential {credential} ({setting}) holds a line break, which no request can carry"
    );
    Ok(token)
}

/// SEC-3: as `entry::var`, a value that is not valid UTF-8 becomes the fixed error naming the
/// setting, and the value is dropped unread.
fn environment_token(setting: &str, environment: Environment) -> Result<String> {
    environment(setting)
        .with_context(|| format!("missing operator token {setting}"))?
        .into_string()
        .map_err(|_| crate::environment::not_unicode(setting))
}

fn setting_name(name: &str) -> bool {
    name.bytes()
        .next()
        .is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

/// D-79: a token credential that no authority entry names refuses startup, so a misspelt file name
/// is not silently left unused. Other credentials in the directory are not ours to judge.
fn unnamed_token_credentials(directory: &Path, named: impl Fn(&str) -> bool) -> Result<()> {
    let entries = match std::fs::read_dir(directory) {
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        entries => entries.map_err(|error| {
            anyhow::anyhow!("credentials directory cannot be listed: {}", error.kind())
        })?,
    };
    for entry in entries {
        let entry = entry.map_err(|error| {
            anyhow::anyhow!("credentials directory cannot be listed: {}", error.kind())
        })?;
        let file = entry.file_name();
        let Some(setting) = file.as_bytes().strip_prefix(TOKEN_CREDENTIAL.as_bytes()) else {
            continue;
        };
        ensure!(
            std::str::from_utf8(setting).is_ok_and(&named),
            "credential {} matches no operator authority entry's setting name; name it in the \
             authority or remove its file",
            file.to_string_lossy()
        );
    }
    Ok(())
}

fn invalid(field: &str) -> Error {
    Error::new(
        "invalid_request",
        "invalid resolution field",
        false,
        json!({"field":field}),
    )
}
pub(super) fn idempotency_key(r: &Request) -> Result<&str, Error> {
    r.headers
        .get("idempotency-key")
        .map(String::as_str)
        .filter(|key| {
            (8..=200).contains(&key.len())
                && key
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
        })
        .ok_or_else(|| invalid("/idempotency_key"))
}
/// API-10/11, WIR-3: one principal owns a key across all routes. An exact repeat gets its stored
/// result; the same key on another request is refused.
pub(super) async fn receipt(
    tx: &mut crate::store::Transaction,
    principal: &str,
    key: &str,
    fingerprint: &str,
) -> Result<Option<(u16, Value)>> {
    tx.rows(
        "SELECT pg_advisory_xact_lock(1347572817,hashtext($1))",
        &[&principal],
    )
    .await?;
    let prior=tx.rows("SELECT fingerprint,status,response_body::text,expires_at<=transaction_timestamp(),provisiond.wire_time(expires_at) FROM provisiond.idempotency_records WHERE scope_kind='operator' AND scope_id=$1 AND key=$2",&[&principal,&key]).await?;
    let Some(prior) = prior.first() else {
        return Ok(None);
    };
    if prior.get::<_, String>(0) != fingerprint {
        return Err(Error::conflict(Reason::IdempotencyMismatch).into());
    }
    if prior.get::<_, bool>(3) {
        return Err(Error::new(
            "gone",
            "receipt retention ended",
            false,
            json!({"retained_until":prior.get::<_, String>(4)}),
        )
        .into());
    }
    Ok(Some((
        prior.get::<_, i32>(1) as u16,
        serde_json::from_str(&prior.get::<_, String>(2))?,
    )))
}
/// WIR-35: the shape of `payer_evidence`. What its values must show is PRV-51's, and a value that does
/// not show it is a conflict and no field error.
fn payer_evidence_errors(payer: &Value) -> Vec<String> {
    let members = [
        "payment_hash",
        "payment",
        "no_authorization_since",
        "read_at",
    ];
    let mut bad = wire::unknown(payer, &members);
    let hash = payer["payment_hash"].as_str().is_some_and(|hash| {
        hash.len() == 64 && hash.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    });
    let payment = matches!(
        payer["payment"].as_str(),
        Some("none" | "failed" | "in_flight" | "succeeded" | "unknown")
    );
    let instant = |member: &str| billing::wire_instant(&payer[member]).is_some();
    let valid = [hash, payment, instant(members[2]), instant(members[3])];
    if payer.is_object() {
        bad.extend(
            members
                .iter()
                .zip(valid)
                .filter(|(_, ok)| !ok)
                .map(|(m, _)| wire::pointer(m)),
        );
    }
    bad.iter()
        .map(|field| format!("/payer_evidence{field}"))
        .collect()
}

/// WIR-35: the forms that settle an operation of this stored kind.
pub(super) fn resolutions(kind: &str) -> &'static [&'static str] {
    match kind {
        "create" => &["observed", "absent", "abandoned"],
        "delete" => &["applied", "not_applied", "abandoned"],
        _ => &[],
    }
}

/// What an operator's changing request decides about, and its verb.
fn decision(act: Act) -> Option<(&'static str, &'static str)> {
    Some(match act {
        Act::Resolve => ("operation", "resolve"),
        Act::Keep => ("episode", "keep"),
        Act::Retry => ("episode", "retry"),
        Act::Suspend => ("tenant", "suspend"),
        Act::Resume => ("tenant", "resume"),
        Act::RecordStatus => ("provider_account", "record-status"),
        Act::RecordBilling => ("provider_account", "record-billing"),
        Act::InvitationCreate => ("invitation", "create"),
        Act::InvitationWithdraw => ("invitation", "withdraw"),
        _ => return None,
    })
}

/// SEC-39, OVR-19: each operator verb that writes, the ceiling it spends and the parameter that
/// states the limit. None has a default. `keep` spends its own, not the retries' (API-68).
const CEILINGS: [(&str, &str, &str); 7] = [
    (
        "resolve",
        "operator_resolutions",
        "operator_resolution_limit",
    ),
    ("retry", "operator_retries", "operator_retry_limit"),
    ("keep", "operator_keeps", "operator_keep_limit"),
    (
        "suspend",
        "operator_suspensions",
        "operator_suspension_limit",
    ),
    (
        "resume",
        "operator_suspensions",
        "operator_suspension_limit",
    ),
    (
        "record-status",
        "operator_account_statuses",
        "operator_account_status_limit",
    ),
    (
        "record-billing",
        "operator_billing_records",
        "operator_billing_limit",
    ),
];

/// SEC-32/39: the event of a decision about a provider account. It has no tenant, no operation and
/// no machine, and says so.
pub(super) fn account_decision(
    correlation: &str,
    principal: &str,
    account: &str,
    verb: &str,
    reference: &Value,
) -> Value {
    json!({"event":"operator_decision","correlation_id":correlation,"principal":principal,
        "tenant":null,"admin_override":null,"target":account,"target_kind":"provider_account",
        "verb":verb,"reason":reference.as_str().filter(|r| opaque(r)),
        "operation_id":null,"operation_kind":null,"machine_id":null})
}

impl State {
    /// API-7 step 5c: one use of `verb`, after replay and before any write. The principal's key
    /// lock is held. Under a stated override the use is still counted, and `event` records that
    /// it passed the limit.
    pub(super) async fn operator_ceiling(
        &self,
        tx: &mut Transaction,
        principal: &str,
        verb: &str,
        event: &mut Value,
    ) -> Result<()> {
        let (_, ceiling, limit) = CEILINGS
            .iter()
            .find(|(v, _, _)| *v == verb)
            .context("operator verb without a ceiling")?;
        let (scope, limit) = (format!("operator:{principal}"), self.p.n(limit));
        let incident = self.p.ceiling_override(principal);
        let bound = incident.map_or(limit, |_| wire::SAFE_INTEGER);
        let used = self.ceiling(tx, &scope, ceiling, 1, bound, true).await?;
        if used > limit {
            event["ceiling_override"] =
                json!({"incident":incident,"ceiling":ceiling,"limit":limit,"used":used});
        }
        Ok(())
    }
    /// SEC-32/33 (D-131): an operator decision's one COMMIT, after its record is written.
    pub(super) async fn commit_decision(
        &self,
        component: &crate::store::Component,
        tx: Transaction,
        event: &Value,
        outcome: &mut &'static str,
    ) -> Result<()> {
        let receipt = self.commit_recorded(component, tx, event.clone()).await?;
        *outcome = "uncertain";
        ensure!(
            receipt.wait().await? == CommitOutcome::Acknowledged,
            "operator decision unacknowledged; resend same key"
        );
        *outcome = "acknowledged";
        Ok(())
    }
    /// SEC-39: the one event of an operator verb, with its observed outcome.
    pub(super) fn decided(&self, mut event: Value, outcome: &str, result: &Result<(u16, Value)>) {
        event["outcome"] = json!(outcome);
        event["error_kind"] = json!(
            result
                .as_ref()
                .err()
                .and_then(|error| error.downcast_ref::<Error>())
                .map(|error| error.0["kind"].clone())
        );
        (self.trace)(event);
    }
    pub(super) async fn operator_handle(
        &self,
        r: &Request,
        correlation: &str,
        admission: Result<()>,
    ) -> Result<(u16, Value)> {
        let authority = self
            .operators
            .as_ref()
            .context("operator listener authority")?;
        let Some((principal, admin)) = authority.authenticate(r) else {
            admission?;
            if self.authenticate(r).await.is_ok() {
                return Err(Error::missing().into());
            }
            return Err(Error::new(
                "authentication",
                "operator authentication required",
                false,
                json!({"reason":"token"}),
            )
            .into());
        };
        // SEC-32/39: authentication is known here, before rate, override,
        // target, key or body validation can refuse a supported mutating verb.
        let path = r.target.split('?').next().unwrap_or(&r.target);
        let served = routes::act(&r.method, path, Listener::Operator);
        let supported = served.and_then(|(act, id, _)| Some((decision(act)?, id)));
        // A changing request on any other route is refused, and still leaves its record.
        let mut early_audit = (r.method != "GET").then(|| {
            let (entity, id, verb) = match supported {
                Some(((entity, verb), id)) => (Some(entity), id, Some(verb)),
                None => (None, "", None),
            };
            let target = (entity == Some("provider_account") || uuid::Uuid::parse_str(id).is_ok())
                .then_some(id);
            let tenant_override = if admin {
                r.headers.get("x-provisiond-tenant").filter(|value| uuid::Uuid::parse_str(value).is_ok())
            } else { None };
            json!({"event":"operator_decision","correlation_id":correlation,
                "principal":principal,"tenant":null,"admin_override":tenant_override,
                "target":target,"target_kind":entity,"verb":verb,"reason":null,
                "outcome":"refused","operation_id":if entity==Some("operation") {json!(target)} else {Value::Null},
                "operation_kind":if entity==Some("episode") {json!("delete")} else {Value::Null},
                "machine_id":null,"prior_operation_id":null,"resolution":null})
        });
        let mut decision_started = false;
        // SEC-32/39: a source-limited operator still has a local identity for the
        // audit. Return the refusal before any customer or decision database read.
        let result = match admission {
            Ok(()) => {
                self.operator_authenticated(
                    r,
                    correlation,
                    principal,
                    admin,
                    &mut decision_started,
                    &mut early_audit,
                )
                .await
            }
            Err(error) => Err(error),
        };
        if !decision_started && let (Some(mut audit), Err(error)) = (early_audit, &result) {
            let reason = match error
                .downcast_ref::<Error>()
                .and_then(|error| error.0["kind"].as_str())
            {
                Some("invalid_request") => "invalid_request",
                Some("not_found") => "not_found",
                Some("rate_limited") => "rate_limited",
                Some("overloaded") => "overloaded",
                Some("unsupported") => "unsupported",
                _ => "request_refused",
            };
            audit["reason"] = json!(reason);
            (self.trace)(audit);
        }
        result
    }
    async fn operator_authenticated(
        &self,
        r: &Request,
        correlation: &str,
        principal: &str,
        admin: bool,
        decision_started: &mut bool,
        early_audit: &mut Option<Value>,
    ) -> Result<(u16, Value)> {
        self.rate(&format!("operator:{principal}"), r.method != "GET")?;
        let tenant_override = if admin {
            r.headers.get("x-provisiond-tenant").map(String::as_str)
        } else {
            None
        };
        if let Some(tenant) = tenant_override
            && uuid::Uuid::parse_str(tenant).is_err()
        {
            return Err(invalid("/tenant").into());
        }
        let path = r.target.split('?').next().unwrap_or(&r.target);
        let Some((act, id, _)) = routes::act(&r.method, path, Listener::Operator) else {
            return Err(unsupported().into());
        };
        if matches!(
            act,
            Act::InvitationList | Act::InvitationCreate | Act::InvitationWithdraw
        ) {
            if !admin || tenant_override.is_some() {
                return Err(Error::missing().into());
            }
            return self.invitation_action(r, act, id, early_audit).await;
        }
        if r.method == "GET" {
            return match act {
                Act::Providers => Ok((200, self.operator_providers().await?)),
                Act::Operations => {
                    let scope = json!(["operator", principal, tenant_override]).to_string();
                    let page = self
                        .scoped_page(r, tenant_override, &scope, "operations")
                        .await?;
                    Ok((
                        200,
                        json!({"operations":page["items"],"next_cursor":page["next_cursor"]}),
                    ))
                }
                Act::Episodes => Ok((200, self.episode_page(r, principal, tenant_override).await?)),
                Act::Episode => Ok((200, self.episode(id, tenant_override).await?)),
                Act::Billing => Ok((200, self.billing_read(r, principal, id).await?)),
                Act::Operation => {
                    // WIR-27/51: the same receipt horizon and retained identities
                    // as customer detail, with operator effective-tenant authority.
                    let history = operation_history(
                        "candidate.id::text=$1",
                        "i.resource_id::text=$1",
                        self.p.n("retention_seconds"),
                    );
                    let sql = format!(
                        "SELECT COALESCE((SELECT jsonb_build_object('body',h.body,'expired',h.expired,'retained_until',provisiond.wire_time(h.expires_at)) FROM {history} h WHERE h.id::text=$1 AND ($2::text IS NULL OR h.tenant_id=$2 OR (h.tenant_id IS NULL AND EXISTS(SELECT 1 FROM provisiond.idempotency_records r WHERE r.resource_kind='operation' AND r.resource_id=h.id AND r.scope_kind='tenant' AND r.scope_id=$2) OR h.tenant_id IS NULL AND EXISTS(SELECT 1 FROM provisiond.episodes e JOIN provisiond.machines m ON m.id=e.machine_id WHERE e.current_operation_id=h.id AND m.tenant_id=$2)))),'null'::jsonb)::text"
                    );
                    let found = self.store.value(&sql, &[&id, &tenant_override]).await?;
                    Ok((
                        200,
                        self.suspension_report(operation_result(&found)?).await?,
                    ))
                }
                _ => Err(unsupported().into()),
            };
        }
        let Some((entity, verb)) = decision(act) else {
            return Err(unsupported().into());
        };
        if entity == "provider_account" {
            // API-63/66: only POST records; each verb audits its outcome itself from here on.
            *decision_started = true;
            return if act == Act::RecordStatus {
                self.record_status(r, correlation, principal, id).await
            } else {
                self.record_billing(r, correlation, principal, id).await
            };
        }
        if entity == "tenant" {
            *decision_started = true;
            return self
                .tenant_action(r, correlation, principal, tenant_override, (id, verb))
                .await;
        }
        let key = idempotency_key(r)?;
        let record = if entity == "operation" {
            // API-7/11, STO-25/33: authorize a retired identity by its retained
            // tenant. Retirement copies the actual kind and audit identity,
            // independently of receipt scope or any prior operator decision.
            // No retired identity is eligible for a new decision below.
            self.store.value("SELECT COALESCE((SELECT to_jsonb(o)-'request'-'installation_request' FROM provisiond.operations o WHERE id::text=$1 AND ($2::text IS NULL OR tenant_id=$2)),(SELECT jsonb_build_object('tenant_id',o.tenant_id,'retired',true,'kind',o.kind,'machine_id',o.machine_id) FROM provisiond.retired_operations o WHERE o.id::text=$1 AND ($2::text IS NULL OR o.tenant_id=$2)),'null')::text",&[&id,&tenant_override]).await?
        } else {
            self.store.value("SELECT COALESCE((SELECT to_jsonb(e)||jsonb_build_object('tenant_id',m.tenant_id,'provider_account',m.provider_account) FROM provisiond.episodes e JOIN provisiond.machines m ON m.id=e.machine_id WHERE e.id::text=$1 AND ($2::text IS NULL OR m.tenant_id=$2)),'null')::text",&[&id,&tenant_override]).await?
        };
        if record.is_null() {
            return Err(Error::missing().into());
        }
        let tenant = record["tenant_id"].as_str().context("operation tenant")?;
        // Scoped target lookup has succeeded. These facts are safe to retain
        // even if parsing or verb-field validation now refuses the request.
        if let Some(audit) = early_audit {
            audit["tenant"] = json!(tenant);
            audit["machine_id"] = record["machine_id"].clone();
            audit["prior_operation_id"] = record["current_operation_id"].clone();
            if entity == "operation" {
                audit["operation_kind"] = record["kind"].clone();
            }
        }
        let body = wire::parse(&r.body)?;
        if verb == "resolve" {
            let resolution = body["resolution"].as_str().unwrap_or("");
            if !resolutions(record["kind"].as_str().unwrap_or("")).contains(&resolution) {
                return Err(invalid("/resolution").into());
            }
            // WIR-35: the kind of create is the one that was accepted, not the account's present terms.
            let pay_first = pricing::pay_first(
                &record["request_summary"]["offer"]["accepted_terms"]["pricing_descriptor"],
            );
            let mut bad = wire::unknown(
                &body,
                if resolution == "observed" {
                    &[
                        "resolution",
                        "external_id",
                        "kept_duplicate",
                        "operator_ref",
                    ]
                } else if resolution == "absent" && (pay_first || record["retired"] == true) {
                    &["resolution", "operator_ref", "payer_evidence"]
                } else {
                    &["resolution", "operator_ref"]
                },
            );
            if let Some(payer) = body.get("payer_evidence") {
                bad.extend(payer_evidence_errors(payer));
            }
            if resolution == "observed" && !body["external_id"].as_str().is_some_and(opaque) {
                bad.push("/external_id".into());
            }
            if body.get("kept_duplicate").is_some()
                && !body["kept_duplicate"].as_str().is_some_and(opaque)
            {
                bad.push("/kept_duplicate".into());
            }
            if !body["operator_ref"].as_str().is_some_and(opaque) {
                bad.push("/operator_ref".into());
            }
            wire::least(bad)?;
        } else if verb == "keep" {
            let mut bad = wire::unknown(&body, &["operator_ref"]);
            if !body["operator_ref"].as_str().is_some_and(opaque) {
                bad.push("/operator_ref".into());
            }
            wire::least(bad)?;
        } else {
            let mut bad = wire::unknown(&body, &["reason"]);
            if !body["reason"]
                .as_str()
                .is_some_and(|s| !s.is_empty() && s.len() <= 1024)
            {
                bad.push("/reason".into());
            }
            wire::least(bad)?;
        }
        // SEC-32/39: free-form retry prose is represented only by its digest.
        let reason = if verb == "retry" {
            format!(
                "sha256:{}",
                wire::digest(
                    body["reason"]
                        .as_str()
                        .context("validated reason")?
                        .as_bytes()
                )
            )
        } else {
            body["operator_ref"]
                .as_str()
                .context("validated evidence reference")?
                .to_owned()
        };
        let mut audit = json!({"event":"operator_decision","correlation_id":correlation,
            "principal":principal,"tenant":tenant,"admin_override":tenant_override,
            "target":id,"target_kind":entity,"verb":verb,"reason":reason,
            "resolution":body["resolution"],"operation_id":if entity=="operation" {json!(id)} else {Value::Null},
            "prior_operation_id":record["current_operation_id"],
            "operation_kind":if entity=="operation" {record["kind"].clone()} else {json!("delete")},"machine_id":record["machine_id"]});
        *decision_started = true;
        let mut observed_outcome = "refused";
        let result: Result<(u16,Value)> = async {
        let fingerprint = wire::fingerprint(&r.method, &r.target, &body);
        let component = self.store.component();
        let mut tx = component.begin().await?;
        // API-10: one principal owns a key across all target tenants/routes.
        tx.rows(
            "SELECT pg_advisory_xact_lock(1347572817,hashtext($1))",
            &[&principal],
        )
        .await?;
        let history = operation_history(
            "candidate.id=r.resource_id AND r.resource_kind='operation'",
            "i.resource_id=r.resource_id AND r.resource_kind='operation'",
            self.p.n("retention_seconds"),
        );
        let prior_sql = format!("SELECT r.fingerprint,r.status,r.response_body::text,r.expires_at<=transaction_timestamp(),jsonb_build_object('body',h.body,'expired',h.expired,'retained_until',provisiond.wire_time(h.expires_at))::text,provisiond.wire_time(r.expires_at) FROM provisiond.idempotency_records r LEFT JOIN LATERAL {history} h ON r.resource_kind='operation' AND h.id=r.resource_id WHERE r.scope_kind='operator' AND r.scope_id=$1 AND r.key=$2");
        let prior=tx.rows(&prior_sql,&[&principal,&key]).await?;
        if let Some(prior) = prior.first() {
            if prior.get::<_, String>(0) != fingerprint {
                return Err(Error::conflict(Reason::IdempotencyMismatch).into());
            }
            if entity == "operation" {
                // Mismatch wins above. Operation receipts share the all-scope
                // maximum and logical cutoff used by GET, even after retirement.
                let retained: Value = serde_json::from_str(&prior.get::<_, String>(4))?;
                operation_result(&retained)?;
            } else if prior.get::<_, bool>(3) {
                // WIR-9a/DOM-21: only episode retry and keep reach here; their
                // gone carries the receipt's own horizon, as the customer
                // receipt path does (D-82).
                return Err(Error::new(
                    "gone",
                    "receipt retention ended",
                    false,
                    json!({"retained_until":prior.get::<_, String>(5)}),
                )
                .into());
            }
            let response = (
                prior.get::<_, i32>(1) as u16,
                serde_json::from_str(&prior.get::<_, String>(2))?,
            );
            tx.rollback().await?;
            observed_outcome="replayed";
            return Ok(response);
        }
        // Retained metadata authorizes receipt decisions only. A fresh key must
        // never reach a ceiling, resolution write or synthetic success.
        if record["retired"] == true {
            return Err(Error::missing().into());
        }
        tx.serialize_tenants(&[tenant]).await?;
        self.operator_ceiling(&mut tx, principal, verb, &mut audit).await?;
        if verb == "resolve" {
            let verb = body["resolution"].as_str().context("validated verb")?;
            let resolution = crate::engine::Resolution {
                id: id.into(),
                tenant: tenant.into(),
                verb: verb.into(),
                resolver: principal.into(),
                automatic: false,
                evidence: body.clone(),
                machine: json!({"external_id":body["external_id"],"state":"unknown","public_ips":[]}),
                earliest_date: None,
                observed_at: chrono::Utc::now(),
            };
            // OPS-27/LDG-32: propagate the store's attachment conflict (WIR-9a
            // reason "state", D-81) as an operator refusal; this transaction
            // posts no debit.
            if !self.queue.resolve(&mut tx, &resolution).await? {
                return Err(Error::conflict(Reason::State).into());
            }
        } else {
            if verb == "retry"
                && !self
                    .catalog
                    .get(
                        record["provider_account"]
                            .as_str()
                            .context("retry account")?,
                    )
                    .is_some_and(|d| pricing::has(d, "delete_machine"))
            {
                return Err(unsupported().into());
            }
            self.queue.episode(&mut tx,&EpisodeAction{episode:id,tenant,verb,principal,body:&body})
                .await?;
        }
        let response: Value = if entity == "operation" {
            serde_json::from_str(
                &tx.rows(
                    "SELECT body::text FROM provisiond.operation_views WHERE id::text=$1",
                    &[&id],
                )
                .await?[0]
                    .get::<_, String>(0),
            )?
        } else {
            serde_json::from_str(
                &tx.rows(
                    "SELECT body::text FROM provisiond.episode_views WHERE id::text=$1",
                    &[&id],
                )
                .await?[0]
                    .get::<_, String>(0),
            )?
        };
        tx.rows("INSERT INTO provisiond.idempotency_records(scope_kind,scope_id,key,fingerprint,resource_kind,resource_id,status,response_body,expires_at) VALUES('operator',$1,$2,$3,$4,$5::text::uuid,200,$6::text::jsonb,transaction_timestamp()+$7::bigint*interval '1 second') RETURNING resource_id",&[&principal,&key,&fingerprint,&entity,&id,&response.to_string(),&self.p.n("receipt_seconds")]).await?;
        if entity == "episode" {
            audit["operation_id"] = response["current_operation_id"].clone();
        }
        self.commit_decision(&component, tx, &audit, &mut observed_outcome).await?;
        Ok((200, response))
        }.await;
        if entity == "episode" {
            match &result {
                Ok((_, response)) => {
                    audit["operation_id"] = response["current_operation_id"].clone();
                }
                // A decision that wrote nothing made no attempt.
                Err(_) if observed_outcome == "refused" => audit["operation_id"] = Value::Null,
                Err(_) => {}
            }
        }
        self.decided(audit, observed_outcome, &result);
        result
    }
    async fn episode(&self, id: &str, tenant: Option<&str>) -> Result<Value> {
        let result=self.store.value("SELECT COALESCE((SELECT body FROM provisiond.episode_views WHERE id::text=$1 AND ($2::text IS NULL OR tenant_id=$2)),'null')::text",&[&id,&tenant]).await?;
        if result.is_null() {
            return Err(Error::missing().into());
        }
        Ok(result)
    }
    async fn episode_page(
        &self,
        r: &Request,
        principal: &str,
        tenant: Option<&str>,
    ) -> Result<Value> {
        let mut query = BTreeMap::new();
        for key in ["state", "limit", "cursor"] {
            if let Some(value) = super::query(&r.target, key)? {
                query.insert(key, value);
            }
        }
        let states = query
            .get("state")
            .map(|s| s.split(',').collect::<Vec<_>>())
            .unwrap_or_else(|| vec!["attempting", "uncertain", "stalled", "scheduled"]);
        if states.iter().any(|s| {
            !matches!(
                *s,
                "attempting" | "uncertain" | "stalled" | "scheduled" | "closed"
            )
        }) {
            return Err(invalid("/state").into());
        }
        let limit = crate::wire::page_limit(query.get("limit").map(String::as_str))
            .map_err(|_| invalid("/limit"))?;
        let scope = json!([principal, tenant, states]).to_string();
        let cursor = match query.get("cursor") {
            Some(token) => Some(
                self.admission
                    .open(token)
                    .and_then(|v| serde_json::from_str::<Value>(&v).ok())
                    .filter(|v| v["scope"] == scope)
                    .ok_or_else(|| invalid("/cursor"))?,
            ),
            None => None,
        };
        let date = cursor.as_ref().and_then(|c| c["opened_at"].as_str());
        let id = cursor.as_ref().and_then(|c| c["id"].as_str());
        let states: Vec<String> = states.into_iter().map(str::to_owned).collect();
        let rows=self.store.value("SELECT COALESCE(jsonb_agg(to_jsonb(v) ORDER BY opened_at DESC,id),'[]')::text FROM (SELECT * FROM provisiond.episode_views WHERE state=ANY($1::text[]) AND ($2::text IS NULL OR tenant_id=$2) AND ($3::text IS NULL OR (opened_at<$3::text::timestamptz OR (opened_at=$3::text::timestamptz AND id::text>$4))) ORDER BY opened_at DESC,id LIMIT $5) v",&[&states,&tenant,&date,&id,&(limit+1)]).await?;
        let mut rows = rows.as_array().context("episode page")?.clone();
        let more = rows.len() > limit as usize;
        rows.truncate(limit as usize);
        let next = if more {
            rows.last().map(|last| {
                self.admission.seal(
                    &json!({"scope":scope,"opened_at":last["opened_at"],"id":last["id"]})
                        .to_string(),
                )
            })
        } else {
            None
        };
        Ok(
            json!({"episodes":rows.into_iter().map(|v|v["body"].clone()).collect::<Vec<_>>(),"next_cursor":next}),
        )
    }
    pub(super) async fn delete(
        &self,
        tx: &mut Transaction,
        tenant: &str,
        machine: &str,
        request: &Request,
        body: &Value,
        correlation: &str,
    ) -> Result<(u16, Value)> {
        let key = request
            .headers
            .get("idempotency-key")
            .context("validated idempotency key")?;
        let fingerprint = wire::fingerprint(&request.method, &request.target, body);
        self.ceiling(
            tx,
            tenant,
            "machines_destroyed",
            1,
            self.p.n("destroyed_limit"),
            false,
        )
        .await?;
        let row=tx.rows("SELECT provider_account,external_id FROM provisiond.machines WHERE id::text=$1 AND tenant_id=$2",&[&machine,&tenant]).await?;
        let row = row.first().ok_or_else(Error::missing)?;
        let account: String = row.get(0);
        let external: String = row.get(1);
        // PRV-13: the configured capability governs customer deletion.
        if !self
            .catalog
            .get(&account)
            .is_some_and(|d| pricing::has(d, "delete_machine"))
        {
            return Err(unsupported().into());
        }
        let id = self
            .queue
            .delete(
                tx,
                &DeleteRequest {
                    tenant,
                    key,
                    machine,
                    account: &account,
                    external: &external,
                    correlation,
                    body,
                },
            )
            .await?;
        self.ceiling(
            tx,
            tenant,
            "machines_destroyed",
            1,
            self.p.n("destroyed_limit"),
            true,
        )
        .await?;
        let response: Value = serde_json::from_str(
            &tx.rows(
                "SELECT body::text FROM provisiond.operation_views WHERE id::text=$1",
                &[&id],
            )
            .await?[0]
                .get::<_, String>(0),
        )?;
        tx.rows("INSERT INTO provisiond.idempotency_records(scope_kind,scope_id,key,fingerprint,resource_kind,resource_id,status,response_body,expires_at) VALUES('tenant',$1,$2,$3,'operation',$4::text::uuid,202,$5::text::jsonb,transaction_timestamp()+$6::bigint*interval '1 second') RETURNING resource_id",&[&tenant,&key,&fingerprint,&id,&response.to_string(),&self.p.n("receipt_seconds")]).await?;
        Ok((202, response))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::environment::child;
    use std::{os::unix::ffi::OsStringExt, path::PathBuf};

    /// WIR-35: the shape of `payer_evidence`, by the field each fault names.
    #[test]
    fn wir35_payer_evidence_names_the_field_that_is_wrong() {
        let good = json!({"payment_hash":"0f".repeat(32),"payment":"in_flight",
            "no_authorization_since":"2026-12-28T10:05:00Z","read_at":"2026-12-28T10:00:00Z"});
        assert!(payer_evidence_errors(&good).is_empty());
        assert_eq!(payer_evidence_errors(&Value::Null), ["/payer_evidence"]);
        for (member, value) in [
            ("payment_hash", json!("0F".repeat(32))),
            ("payment_hash", json!("0f")),
            ("payment", json!("paid")),
            ("no_authorization_since", json!("2026-12-28T10:05:00+00:00")),
            ("read_at", Value::Null),
            ("note", json!("more")),
        ] {
            let mut bad = good.clone();
            bad[member] = value;
            assert_eq!(
                payer_evidence_errors(&bad),
                [format!("/payer_evidence/{member}")]
            );
        }
        let mut short = good.clone();
        short.as_object_mut().unwrap().remove("payment");
        assert_eq!(payer_evidence_errors(&short), ["/payer_evidence/payment"]);
    }

    // Invented words, no credentials. Every token is at least the 24-byte floor.
    const FILE_A: &str = "inventedfiletokenalpha-0123456789";
    const FILE_B: &str = "inventedfiletokenbravo-0123456789";
    const ENV_C: &str = "inventedenvtokencharlie-012345678";
    // Every invented value that has text holds this word, so a refusal that repeats one is caught;
    // invalid bytes are caught as U+FFFD or an escape.
    const WORD: &str = "invented";

    /// A private credentials directory, removed when dropped.
    struct Directory(PathBuf);
    impl Directory {
        fn new(case: &str) -> Self {
            let path = std::env::temp_dir().join(format!(
                "provisiond-operator-tokens-{}-{case}",
                std::process::id()
            ));
            let _ = std::fs::remove_dir_all(&path);
            std::fs::create_dir_all(&path).expect("credentials directory");
            Self(path)
        }
        fn put(&self, name: &str, bytes: &[u8]) -> &Self {
            std::fs::write(self.0.join(name), bytes).expect("credential");
            self
        }
    }
    impl Drop for Directory {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn authority(entries: &[(&str, &str)]) -> Value {
        Value::Array(
            entries
                .iter()
                .enumerate()
                .map(|(i, (principal, setting))| {
                    json!({"principal":principal,"token_env":setting,"admin":i == 0})
                })
                .collect(),
        )
    }
    fn load(
        entries: &[(&str, &str)],
        directory: Option<&Directory>,
        environment: &[(&str, OsString)],
    ) -> Result<Vec<(String, String, bool)>> {
        let lookup = |name: &str| {
            environment
                .iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| value.clone())
        };
        principals(
            &authority(entries),
            directory.map(|d| d.0.as_path()),
            &lookup,
        )
    }
    fn text(value: &str) -> OsString {
        value.into()
    }
    /// The refusal, checked to hold no token, no piece of an invented word and no decoded or
    /// escaped invalid byte, in both its display and debug forms.
    fn refusal(result: Result<Vec<(String, String, bool)>>) -> String {
        let error = result.expect_err("startup must be refused");
        let shown = [format!("{error:#}"), format!("{error:?}")];
        for text in &shown {
            assert!(!text.contains(WORD), "value exposed: {text}");
            assert!(
                !text.contains('\u{fffd}') && !text.contains("\\x"),
                "{text}"
            );
        }
        shown[0].clone()
    }
    fn digests(loaded: &[(String, String, bool)]) -> Vec<(&str, &str)> {
        loaded
            .iter()
            .map(|(p, d, _)| (p.as_str(), d.as_str()))
            .collect()
    }

    /// API-4, CNF-81: the environment alone, as before the credential-file source.
    #[test]
    fn tokens_from_the_environment_alone() {
        let environment = [("TOKEN_A", text(FILE_A)), ("TOKEN_C", text(ENV_C))];
        let entries = [("operator-a", "TOKEN_A"), ("operator-c", "TOKEN_C")];
        for directory in [None, Some(Directory::new("environment-alone"))] {
            let loaded = load(&entries, directory.as_ref(), &environment).unwrap();
            assert_eq!(
                digests(&loaded),
                [
                    ("operator-a", wire::digest(FILE_A.as_bytes()).as_str()),
                    ("operator-c", wire::digest(ENV_C.as_bytes()).as_str())
                ]
            );
            assert!(loaded[0].2 && !loaded[1].2);
        }
    }

    /// API-4, CNF-81: credential files alone; one trailing newline is not part of the token.
    #[test]
    fn tokens_from_credential_files_alone() {
        let directory = Directory::new("files-alone");
        directory
            .put("operator-tokens_TOKEN_A", FILE_A.as_bytes())
            .put("operator-tokens_TOKEN_B", format!("{FILE_B}\n").as_bytes())
            .put("database-url", b"not an operator token");
        let entries = [("operator-a", "TOKEN_A"), ("operator-b", "TOKEN_B")];
        let loaded = load(&entries, Some(&directory), &[]).unwrap();
        assert_eq!(
            digests(&loaded),
            [
                ("operator-a", wire::digest(FILE_A.as_bytes()).as_str()),
                ("operator-b", wire::digest(FILE_B.as_bytes()).as_str())
            ]
        );
    }

    /// CNF-81: one startup that mixes the two sources authenticates a token from each.
    #[test]
    fn one_start_mixes_the_two_sources() {
        let directory = Directory::new("mixed");
        directory.put("operator-tokens_TOKEN_A", FILE_A.as_bytes());
        let entries = [("operator-a", "TOKEN_A"), ("operator-c", "TOKEN_C")];
        let loaded = load(&entries, Some(&directory), &[("TOKEN_C", text(ENV_C))]).unwrap();
        assert_eq!(
            digests(&loaded),
            [
                ("operator-a", wire::digest(FILE_A.as_bytes()).as_str()),
                ("operator-c", wire::digest(ENV_C.as_bytes()).as_str())
            ]
        );
    }

    /// API-4: a name present in both sources fails startup, whatever either holds and before the
    /// file's content is judged.
    #[test]
    fn a_name_in_both_sources_is_refused() {
        let invalid = OsString::from_vec(b"inventedbytes\xff\xfe-0123456789abcdef".to_vec());
        for (case, content) in [
            ("both-valid", Some(FILE_A.as_bytes())),
            (
                "both-invalid-file",
                Some(b"inventedbytes\xff-0123456789abcdef".as_slice()),
            ),
            ("both-short-file", Some(b"inventedtiny".as_slice())),
            ("both-unreadable-file", None),
        ] {
            for environment in [text(ENV_C), invalid.clone(), text("inventedtiny")] {
                let directory = Directory::new(case);
                match content {
                    Some(content) => {
                        directory.put("operator-tokens_TOKEN_A", content);
                    }
                    None => std::fs::create_dir(directory.0.join("operator-tokens_TOKEN_A"))
                        .expect("unreadable credential"),
                }
                let result = load(
                    &[("operator-a", "TOKEN_A")],
                    Some(&directory),
                    &[("TOKEN_A", environment)],
                );
                assert_eq!(
                    refusal(result),
                    "TOKEN_A is set in the environment and as credential operator-tokens_TOKEN_A; \
                     remove it from the environment file",
                    "{case}"
                );
            }
        }
    }

    /// API-4, CNF-81: the same token for two identities fails startup, whichever source each came
    /// from, and the refusal names both settings.
    #[test]
    fn a_duplicate_token_is_refused_across_and_within_sources() {
        let directory = Directory::new("duplicates");
        directory
            .put("operator-tokens_TOKEN_A", format!("{FILE_A}\n").as_bytes())
            .put("operator-tokens_TOKEN_B", FILE_A.as_bytes());
        let across = load(
            &[("operator-a", "TOKEN_A"), ("operator-c", "TOKEN_C")],
            Some(&directory),
            &[("TOKEN_C", text(FILE_A))],
        );
        assert_eq!(
            refusal(across),
            "operator tokens TOKEN_A and TOKEN_C are the same token"
        );
        let files = load(
            &[("operator-a", "TOKEN_A"), ("operator-b", "TOKEN_B")],
            Some(&directory),
            &[],
        );
        assert_eq!(
            refusal(files),
            "operator tokens TOKEN_A and TOKEN_B are the same token"
        );
        let environment = load(
            &[("operator-c", "TOKEN_C"), ("operator-d", "TOKEN_D")],
            None,
            &[("TOKEN_C", text(ENV_C)), ("TOKEN_D", text(ENV_C))],
        );
        assert_eq!(
            refusal(environment),
            "operator tokens TOKEN_C and TOKEN_D are the same token"
        );
        let shared = load(
            &[("operator-c", "TOKEN_C"), ("operator-d", "TOKEN_C")],
            None,
            &[("TOKEN_C", text(ENV_C))],
        );
        assert_eq!(
            refusal(shared),
            "operator token TOKEN_C is named by more than one authority entry"
        );
        let principal = load(
            &[("operator-c", "TOKEN_C"), ("operator-c", "TOKEN_D")],
            None,
            &[("TOKEN_C", text(ENV_C)), ("TOKEN_D", text(FILE_B))],
        );
        assert_eq!(
            refusal(principal),
            "duplicate operator principal operator-c"
        );
    }

    /// API-4, CNF-81: the 24-byte floor holds for each source; the dropped newline does not count.
    #[test]
    fn the_length_floor_holds_for_each_source() {
        let short = "invented-short-23-bytes";
        assert_eq!(short.len(), TOKEN_FLOOR - 1);
        let enough = "invented-short-24-bytes!";
        assert_eq!(enough.len(), TOKEN_FLOOR);
        let refused = "operator token TOKEN_A is shorter than 24 bytes";
        let environment = load(
            &[("operator-a", "TOKEN_A")],
            None,
            &[("TOKEN_A", text(short))],
        );
        assert_eq!(refusal(environment), refused);
        for (case, content, accepted) in [
            ("floor-short", short.to_owned(), false),
            ("floor-short-newline", format!("{short}\n"), false),
            ("floor-empty", String::new(), false),
            ("floor-newline-only", "\n".to_owned(), false),
            ("floor-exact", enough.to_owned(), true),
            ("floor-exact-newline", format!("{enough}\n"), true),
        ] {
            let directory = Directory::new(case);
            directory.put("operator-tokens_TOKEN_A", content.as_bytes());
            let result = load(&[("operator-a", "TOKEN_A")], Some(&directory), &[]);
            if accepted {
                assert_eq!(
                    result.unwrap()[0].1,
                    wire::digest(enough.as_bytes()),
                    "{case}"
                );
            } else {
                assert_eq!(refusal(result), refused, "{case}");
            }
        }
        let environment = load(
            &[("operator-a", "TOKEN_A")],
            None,
            &[("TOKEN_A", text(enough))],
        );
        assert_eq!(environment.unwrap()[0].1, wire::digest(enough.as_bytes()));
    }

    /// D-79: exactly one trailing newline is dropped. White space left at the end, which no request
    /// can carry (the HTTP parser trims the end of header values), refuses startup by name.
    #[test]
    fn only_one_trailing_newline_is_dropped() {
        let directory = Directory::new("newline-one");
        directory.put("operator-tokens_TOKEN_A", format!("{FILE_A}\n").as_bytes());
        let loaded = load(&[("operator-a", "TOKEN_A")], Some(&directory), &[]).unwrap();
        assert_eq!(loaded[0].1, wire::digest(FILE_A.as_bytes()));
        // White space inside or at the start stays part of the token: a request carries it after
        // `Bearer `.
        for token in [
            "invented token-with inner space".to_owned(),
            format!(" {FILE_A}"),
            format!("\t{FILE_A}"),
        ] {
            directory.put("operator-tokens_TOKEN_A", format!("{token}\n").as_bytes());
            let loaded = load(&[("operator-a", "TOKEN_A")], Some(&directory), &[]).unwrap();
            assert_eq!(loaded[0].1, wire::digest(token.as_bytes()), "{token:?}");
        }
        for (case, content) in [
            ("newline-two", format!("{FILE_A}\n\n")),
            ("newline-crlf", format!("{FILE_A}\r\n")),
            ("newline-cr", format!("{FILE_A}\r")),
            ("newline-space", format!("{FILE_A} ")),
            ("newline-tab", format!("{FILE_A}\t\n")),
        ] {
            let directory = Directory::new(case);
            directory.put("operator-tokens_TOKEN_A", content.as_bytes());
            assert_eq!(
                refusal(load(&[("operator-a", "TOKEN_A")], Some(&directory), &[])),
                "credential operator-tokens_TOKEN_A (TOKEN_A) ends with white space, which no \
                 request can carry",
                "{case}"
            );
        }
        // The environment value is used as it is, as before.
        let environment = load(
            &[("operator-a", "TOKEN_A")],
            None,
            &[("TOKEN_A", text(&format!("{FILE_A}\n")))],
        );
        assert_eq!(
            environment.unwrap()[0].1,
            wire::digest(format!("{FILE_A}\n").as_bytes())
        );
    }

    /// D-80 (pvr-yy3j): after the one-newline rule, a file token that holds CR or LF at its start
    /// or inside it refuses startup by name, with no part of the token in the message.
    #[test]
    fn a_file_token_holding_a_line_break_is_refused() {
        for (case, content) in [
            ("break-leading-crlf", format!("\r\n{FILE_A}\n")),
            (
                "break-inner-crlf",
                "invented-token\r\nwith-a-break-0123\n".to_owned(),
            ),
            (
                "break-inner-cr",
                "invented-token\rwith-a-break-0123".to_owned(),
            ),
            (
                "break-inner-lf",
                "invented-token\nwith-a-break-0123\n".to_owned(),
            ),
            ("break-leading-cr", format!("\r{FILE_A}")),
            ("break-leading-lf", format!("\n{FILE_A}")),
        ] {
            let directory = Directory::new(case);
            directory.put("operator-tokens_TOKEN_A", content.as_bytes());
            assert_eq!(
                refusal(load(&[("operator-a", "TOKEN_A")], Some(&directory), &[])),
                "credential operator-tokens_TOKEN_A (TOKEN_A) holds a line break, which no request \
                 can carry",
                "{case}"
            );
        }
        // A file that ends in CR LF is refused as before, by the white-space rule.
        let directory = Directory::new("break-trailing-crlf");
        directory.put(
            "operator-tokens_TOKEN_A",
            format!("{FILE_A}\r\n").as_bytes(),
        );
        assert!(
            refusal(load(&[("operator-a", "TOKEN_A")], Some(&directory), &[]))
                .ends_with("ends with white space, which no request can carry")
        );
        // Well-formed tokens still load, one with a leading space included.
        for token in [FILE_A.to_owned(), format!(" {FILE_A}")] {
            directory.put("operator-tokens_TOKEN_A", format!("{token}\n").as_bytes());
            let loaded = load(&[("operator-a", "TOKEN_A")], Some(&directory), &[]).unwrap();
            assert_eq!(loaded[0].1, wire::digest(token.as_bytes()), "{token:?}");
        }
        // The environment value is used as it is, as before.
        let token = format!("\r\n{FILE_A}");
        let environment = load(
            &[("operator-a", "TOKEN_A")],
            None,
            &[("TOKEN_A", text(&token))],
        );
        assert_eq!(environment.unwrap()[0].1, wire::digest(token.as_bytes()));
    }

    /// D-80 (pvr-qe54): an empty or relative CREDENTIALS_DIRECTORY is treated as unset, so neither
    /// a token file nor an unnamed token file in the working directory is read, and the token
    /// comes from the environment. The real `Authority::load` runs in a child process whose
    /// working directory holds those files; an absolute directory is still read.
    #[test]
    fn an_empty_or_relative_credentials_directory_is_unset() {
        const NAME: &str =
            "api::operator::tests::an_empty_or_relative_credentials_directory_is_unset";
        if child::inside() {
            let loaded = Authority::load()
                .map(|authority| {
                    let principals = authority.expect("operator listener").principals;
                    principals
                        .into_iter()
                        .map(|(_, digest, _)| digest)
                        .collect()
                })
                .map_err(|error| format!("{error:#}"));
            let expected = std::env::var("PROVISIOND_TEST_EXPECT")
                .map(|token| vec![wire::digest(token.as_bytes())])
                .map_err(|_| "missing operator token TOKEN_A".to_owned());
            assert_eq!(loaded, expected);
            return;
        }
        let root = child::Root::new("operator-credentials-directory");
        let authority = authority(&[("operator-a", "TOKEN_A")]).to_string();
        root.put("authority.json", authority.as_bytes())
            .put("operator-tokens_TOKEN_A", FILE_A.as_bytes())
            .put("operator-tokens_TOKEN_TYPO", FILE_B.as_bytes())
            .put("credentials/operator-tokens_TOKEN_A", FILE_A.as_bytes())
            .put("credentials/operator-tokens_TOKEN_TYPO", FILE_B.as_bytes())
            .put("delivered/operator-tokens_TOKEN_A", FILE_A.as_bytes());
        let path = |name: &str| root.0.join(name).into_os_string();
        let run = |directory: OsString, environment: Option<&str>, expected: Option<&str>| {
            let mut settings = vec![
                ("PROVISIOND_OPERATOR_LISTEN", OsString::from("127.0.0.1:1")),
                ("PROVISIOND_OPERATOR_AUTHORITY", path("authority.json")),
                ("CREDENTIALS_DIRECTORY", directory),
            ];
            settings.extend(environment.map(|token| ("TOKEN_A", text(token))));
            settings.extend(expected.map(|token| ("PROVISIOND_TEST_EXPECT", text(token))));
            child::run(NAME, &root, &settings)
        };
        for directory in ["", "credentials", "./credentials"] {
            run(text(directory), Some(ENV_C), Some(ENV_C));
            run(text(directory), None, None);
        }
        // The control: an absolute directory is the supervisor's, and its token file is read.
        run(path("delivered"), None, Some(FILE_A));
    }

    /// SEC-3, pvr-vu57: a token whose bytes are not valid UTF-8 text is refused from either source
    /// with a message that names the setting, and no byte or piece of it appears in the message.
    /// The file route also delivers a valid credential first, so the refusal is about content that
    /// was read, not a missing source.
    #[test]
    fn a_token_that_is_not_text_is_refused_without_its_bytes() {
        for (case, value) in [
            (
                "bytes-before",
                b"\xff\xfeinventedbytes-0123456789abcdef".to_vec(),
            ),
            (
                "bytes-after",
                b"inventedbytes-0123456789abcdef\xff\xfe".to_vec(),
            ),
            (
                "bytes-around",
                b"\xffinventedbytes-0123456789abcdef\xfe".to_vec(),
            ),
            ("bytes-only", vec![0xff; 32]),
            (
                "bytes-newline",
                b"inventedbytes-0123456789abcdef\xc3\n".to_vec(),
            ),
        ] {
            let directory = Directory::new(case);
            directory
                .put("operator-tokens_TOKEN_A", FILE_A.as_bytes())
                .put("operator-tokens_TOKEN_B", &value);
            let entries = [("operator-a", "TOKEN_A"), ("operator-b", "TOKEN_B")];
            let file = load(&entries, Some(&directory), &[]);
            assert_eq!(
                refusal(file),
                "credential operator-tokens_TOKEN_B (TOKEN_B) is not valid UTF-8 text",
                "{case}"
            );
            let environment = load(
                &entries,
                None,
                &[
                    ("TOKEN_A", text(FILE_A)),
                    ("TOKEN_B", OsString::from_vec(value)),
                ],
            );
            assert_eq!(
                refusal(environment),
                "TOKEN_B is not valid UTF-8 text",
                "{case}"
            );
        }
    }

    /// D-79: an unreadable credential and a missing token are refused by name; a name that is not
    /// a setting name is never used in a path.
    #[test]
    fn file_cases_and_names_are_refused_by_name() {
        let directory = Directory::new("unreadable");
        std::fs::create_dir(directory.0.join("operator-tokens_TOKEN_A")).expect("directory");
        assert_eq!(
            refusal(load(&[("operator-a", "TOKEN_A")], Some(&directory), &[])),
            "credential operator-tokens_TOKEN_A (TOKEN_A) cannot be read: is a directory"
        );
        let directory = Directory::new("missing");
        assert_eq!(
            refusal(load(&[("operator-a", "TOKEN_A")], Some(&directory), &[])),
            "missing operator token TOKEN_A"
        );
        assert_eq!(
            refusal(load(&[("operator-a", "TOKEN_A")], None, &[])),
            "missing operator token TOKEN_A"
        );
        // A name that is not a setting name never becomes part of a path: with or without a
        // credentials directory it is read from the environment, as before.
        for name in [
            "../TOKEN_A",
            "TOKEN/A",
            ".",
            "..",
            "",
            "1TOKEN",
            "TOKEN-A",
            "TOKEN A",
        ] {
            for directory in [Some(&directory), None] {
                let loaded = load(&[("operator-a", name)], directory, &[(name, text(ENV_C))]);
                assert_eq!(
                    loaded.unwrap()[0].1,
                    wire::digest(ENV_C.as_bytes()),
                    "{name:?}"
                );
            }
        }
        // So a token file under such a name is never read; it names no entry and is refused.
        let directory = Directory::new("not-a-setting-name");
        directory.put("operator-tokens_TOKEN-A", FILE_B.as_bytes());
        std::fs::create_dir(directory.0.join("operator-tokens_..")).expect("directory");
        directory.put("operator-tokens_../TOKEN_A", FILE_B.as_bytes());
        for name in ["TOKEN-A", "../TOKEN_A"] {
            assert!(
                refusal(load(
                    &[("operator-a", name)],
                    Some(&directory),
                    &[(name, text(ENV_C))]
                ))
                .ends_with(
                    "matches no operator authority entry's setting name; name it in the \
                     authority or remove its file"
                ),
                "{name:?}"
            );
        }
    }

    /// D-79: a token credential no entry names refuses startup; other credentials are ignored.
    #[test]
    fn a_token_credential_no_entry_names_is_refused() {
        let directory = Directory::new("unnamed");
        directory
            .put("operator-tokens_TOKEN_A", FILE_A.as_bytes())
            .put("operator-tokens_TOKEN_TYPO", FILE_B.as_bytes())
            .put("database-url", b"not an operator token");
        assert_eq!(
            refusal(load(&[("operator-a", "TOKEN_A")], Some(&directory), &[])),
            "credential operator-tokens_TOKEN_TYPO matches no operator authority entry's setting \
             name; name it in the authority or remove its file"
        );
        // A token credential an entry names passes beside a token from the environment.
        let directory = Directory::new("unnamed-other");
        directory.put("operator-tokens_TOKEN_A", FILE_A.as_bytes());
        let loaded = load(
            &[("operator-a", "TOKEN_A"), ("operator-c", "TOKEN_C")],
            Some(&directory),
            &[("TOKEN_C", text(ENV_C))],
        );
        assert_eq!(loaded.unwrap().len(), 2);
    }
}
