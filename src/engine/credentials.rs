//! PRV-41 (ADR-0057): the authentication stop. One refusal stops a credential in every component
//! and on every provider account that uses it, until the process ends; its record outlives it.
use super::dispatch::provider_io;
use super::*;
use crate::wire::Error;
use std::future::Future;

/// One provider credential of this process, shared by every account configured with it.
pub(super) struct Credential {
    accounts: Vec<String>,
    refused: AtomicBool,
    accepted: AtomicBool,
    // Held across each request until the provider accepts the credential.
    first: tokio::sync::Mutex<()>,
}
impl Credential {
    pub(super) fn new(accounts: Vec<String>) -> Self {
        Self {
            accounts,
            refused: AtomicBool::new(false),
            accepted: AtomicBool::new(false),
            first: tokio::sync::Mutex::new(()),
        }
    }
    pub(super) fn refused(&self) -> bool {
        self.refused.load(Ordering::Acquire)
    }
    /// One admitted request and what its reply says about the credential.
    async fn exchange(
        &self,
        driver: &provider::Driver,
        call: impl Future<Output = std::result::Result<Value, Error>>,
    ) -> Sent {
        let dispatched = (Instant::now(), chrono::Utc::now());
        let result = call.await;
        let refusal = driver.auth_refused()
            || matches!(&result, Err(error) if error.0["kind"] == "authentication" && !provider::was_not_sent(error));
        let refusal = if refusal {
            !self.refused.swap(true, Ordering::AcqRel)
        } else {
            if result.is_ok() {
                self.accepted.store(true, Ordering::Release);
            }
            false
        };
        Sent {
            result,
            dispatched,
            refusal,
        }
    }
}

/// STO-60: one instant on the monotonic and the wall clock.
pub(super) type Dispatched = (Instant, chrono::DateTime<chrono::Utc>);

/// A request's reply, when it was dispatched, and whether it is the provider's first refusal of
/// the credential.
struct Sent {
    result: std::result::Result<Value, Error>,
    dispatched: Dispatched,
    refusal: bool,
}

#[derive(Default)]
pub(super) struct ReadTiming<'a> {
    pub execution: Option<&'a Execution>,
    pub deadline: Option<tokio::time::Instant>,
}

impl<'a> From<&'a Execution> for ReadTiming<'a> {
    fn from(execution: &'a Execution) -> Self {
        Self {
            execution: Some(execution),
            deadline: None,
        }
    }
}

// PRV-51: limit the provider read itself. The store checks around it have their own bounds.
pub(super) async fn read_before<T>(
    deadline: Option<tokio::time::Instant>,
    read: impl Future<Output = std::result::Result<T, Error>>,
) -> std::result::Result<T, Error> {
    let Some(deadline) = deadline else {
        return read.await;
    };
    let expired = || {
        Error::new(
            "timeout",
            "LNVPS read bound elapsed",
            false,
            json!({"accepted":false}),
        )
    };
    if tokio::time::Instant::now() >= deadline {
        return Err(expired());
    }
    tokio::time::timeout_at(deadline, read)
        .await
        .unwrap_or_else(|_| Err(expired()))
}

impl Engine {
    /// PRV-41/OPS-21: ordinary verification and periodic reads share the credential stop; only
    /// external I/O is subject to worker cancellation.
    pub(super) async fn credential_read(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        path: &str,
        body: &Value,
        timing: ReadTiming<'_>,
    ) -> Result<std::result::Result<Value, Error>> {
        Ok(self
            .credential_read_at(component, d, descriptor, path, body, timing)
            .await?
            .0)
    }
    /// STO-60: the same read with its dispatch instant, which a request never sent does not have.
    pub(super) async fn credential_read_at(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        path: &str,
        body: &Value,
        timing: ReadTiming<'_>,
    ) -> Result<(std::result::Result<Value, Error>, Option<Dispatched>)> {
        let account = body["account"].as_str().context("provider account")?;
        let (driver, credential) = (d.driver(account)?, d.credential(account)?);
        let turn = match self
            .admit(component, credential, account, path, &timing)
            .await?
        {
            Ok(turn) => turn,
            Err(prevented) => {
                trace_prevented(component, account, path, &prevented);
                return Ok((Err(prevented), None));
            }
        };
        let body = self.provider_day(component, descriptor, path, body).await?;
        let read = read_before(timing.deadline, async {
            // Boxed: every wrapper up to the dispatch task would otherwise hold its own copy of the
            // driver's large state.
            let call = Box::pin(driver.call(component, descriptor, path, &body));
            Ok(credential.exchange(driver, call).await)
        });
        let sent = if let Some(execution) = timing.execution {
            provider_io(execution, async { Ok(read.await) }).await?
        } else {
            read.await
        };
        drop(turn);
        let sent = match sent {
            Ok(sent) => sent,
            Err(expired) => return Ok((Err(expired), None)),
        };
        if sent.refusal {
            self.record_refusal(component, credential, account, path)
                .await?;
        }
        if let Err(error) = &sent.result {
            trace_prevented(component, account, path, error);
        }
        self.retain_order_closure(component, descriptor, driver)
            .await?;
        Ok((sent.result, Some(sent.dispatched)))
    }
    /// PRV-41/OPS-12: store checks and the stop's record surround one external permit. Neither a
    /// store retry nor a stop ever repeats provider I/O.
    pub(super) async fn credential_mutation(
        &self,
        c: &Claim,
        component: &Component,
        d: &Dispatcher,
        path: &str,
        body: &Value,
        execution: &Execution,
    ) -> Result<Value> {
        let admission = async {
            let account = body["account"].as_str().context("provider account")?;
            let descriptor = d.catalog.get(account).context("provider descriptor")?;
            let (driver, credential) = (d.driver(account)?, d.credential(account)?);
            let turn = self
                .admit(component, credential, account, path, &execution.into())
                .await??;
            Ok((account, descriptor, driver, credential, turn))
        };
        let (account, descriptor, driver, credential, turn) =
            admission.await.map_err(mutation_not_sent)?;
        let authority =
            if descriptor["kind"] == crate::terms::ROBOT && matches!(path, "/order" | "/delete") {
                Box::pin(self.robot_authority(c, component, execution, account, path))
                    .await
                    .map_err(mutation_not_sent)?
            } else {
                None
            };
        let body = self
            .provider_day(component, descriptor, path, body)
            .await
            .map_err(mutation_not_sent)?;
        let permit = || {
            let workers = self.workers.lock().expect("workers");
            let w = workers.get(&c.id).context("mutation worker")?;
            if execution.stopped.load(Ordering::Acquire) {
                return Err(ExecutionStopped.into());
            }
            ensure!(
                w.claim.number == c.number
                    && w.execution
                        .as_ref()
                        .is_some_and(|x| std::ptr::eq(x.as_ref(), execution)),
                "mutation execution replaced"
            );
            let permit = component.external(crate::store::ExternalKind::Provider)?;
            execution.dispatched.store(true, Ordering::Release);
            Ok(permit)
        };
        let mut unpermitted = None;
        let call = async {
            match permit() {
                Ok(_permit) => {
                    let observed = || {
                        // PRV-5: a key upload, renewal change or invoice is never the order.
                        if matches!(path, "/order" | "/delete") {
                            execution
                                .evidence
                                .lock()
                                .expect("mutation evidence")
                                .accepted = true;
                        }
                        component.trace(
                            json!({"event":"provider_mutation_2xx","operation":c.id,"path":path}),
                        );
                    };
                    Box::pin(driver.call_entered_observing(
                        descriptor,
                        path,
                        &body,
                        authority.as_ref(),
                        Some(&observed),
                    ))
                    .await
                }
                Err(error) => {
                    unpermitted = Some(error);
                    Err(provider::not_sent("conflict", "state"))
                }
            }
        };
        let sent = provider_io(execution, async {
            Ok(credential.exchange(driver, call).await)
        })
        .await;
        drop(turn);
        if let Some(error) = unpermitted {
            return Err(mutation_not_sent(error));
        }
        let sent = sent?;
        // OPS-13: keep only the driver's public identifiers. Never copy a provider
        // response wholesale into a customer-visible error.
        if let Ok(reply) = &sent.result {
            let mut evidence = execution.evidence.lock().expect("mutation evidence");
            match path {
                "/keys" => {
                    evidence.key = super::keys::registration_id(&reply["id"]);
                    evidence.fingerprint = reply["fingerprint"]
                        .as_str()
                        .filter(|value| {
                            value.strip_prefix("SHA256:").is_some_and(|hex| {
                                hex.len() == 16 && hex.bytes().all(|b| b.is_ascii_hexdigit())
                            })
                        })
                        .map(str::to_owned);
                }
                "/order" if crate::pricing::pay_first(descriptor) => {
                    evidence.order = super::pay_first::order_reply(reply);
                }
                "/order" if reply["accepted"] == true => {
                    let mut order = json!({"accepted":true});
                    if let Some(id) = super::dispatch::external_id(reply) {
                        order["external_id"] = json!(id);
                    }
                    evidence.order = Some(order);
                }
                _ => (),
            }
        }
        if sent.refusal {
            self.record_refusal(component, credential, account, path)
                .await?;
        }
        self.retain_order_closure(component, descriptor, driver)
            .await?;
        Ok(sent.result?)
    }

    async fn provider_day<'a>(
        &self,
        component: &Component,
        descriptor: &Value,
        path: &str,
        body: &'a Value,
    ) -> Result<std::borrow::Cow<'a, Value>> {
        if descriptor["kind"] != crate::terms::ROBOT
            || !matches!(path, "/offers" | "/order" | "/delete")
        {
            return Ok(std::borrow::Cow::Borrowed(body));
        }
        let mut body = body.clone();
        // Periodic components have a reserved transaction checkout. They
        // cannot use the worker's autocommit read pool.
        body["offer_day"] = self
            .transaction(component, |tx| {
                Box::pin(async move {
                    let rows = tx.rows(
                    "SELECT to_char(clock_timestamp() AT TIME ZONE 'Europe/Berlin','YYYY-MM-DD')",
                    &[],
                ).await?;
                    Ok(json!(rows[0].get::<_, &str>(0)))
                })
            })
            .await?;
        Ok(std::borrow::Cow::Owned(body))
    }

    /// PRV-13/26/42: use provider identities earned by a fingerprint match.
    /// A manually observed machine does not have a stored Robot fingerprint.
    async fn robot_authority(
        &self,
        c: &Claim,
        component: &Component,
        execution: &Execution,
        account: &str,
        path: &str,
    ) -> Result<Option<provider::MutationAuthority>> {
        let row = self.preflight_value(c, component, execution, "store_provider_identity",
            "SELECT COALESCE((SELECT jsonb_build_object(
                'delete',CASE WHEN o.kind='delete' AND o.write_started_at IS NOT NULL THEN
                    (SELECT m.external_id FROM provisiond.machines m WHERE m.id=o.machine_id
                     AND m.provider_account=o.provider_account AND m.correlator_kind='ssh_key_fingerprint'
                     AND m.meter_stopped_at IS NULL) END,
                'fingerprint',CASE WHEN o.kind='create' AND o.about_to_order_at IS NOT NULL
                    AND o.correlator_kind='ssh_key_fingerprint' THEN o.correlator_value END,
                'ready_by',o.request_summary->'ready_by',
                'offer',o.request_summary#>'{offer,accepted_terms,offer}',
                'servers',CASE WHEN o.kind='create' THEN
                    (SELECT COALESCE(jsonb_agg(external_id),'[]') FROM (
                        SELECT m.external_id FROM provisiond.machines m
                        WHERE m.provider_account=o.provider_account AND m.correlator_kind='ssh_key_fingerprint'
                        AND m.meter_stopped_at IS NULL
                    ) owned) ELSE '[]' END,
                'deliveries',CASE WHEN o.kind='create' THEN
                    (SELECT COALESCE(jsonb_agg(jsonb_build_object('server',p.request_summary->>'external_id',
                            'address',p.error#>>'{details,reconciliation,ready_ipv4}')),'[]')
                        FROM provisiond.operations p WHERE p.provider_account=o.provider_account
                        AND p.kind='create' AND p.status='needs_reconciliation'
                        AND p.correlator_kind='ssh_key_fingerprint' AND p.installation_step IS NOT NULL
                        AND (NOT p.restore_markers_untrusted OR p.installation_step='cancelling'))
                    ELSE '[]' END)
              FROM provisiond.operations o WHERE o.id=$1::text::uuid AND o.claim_number=$2
                  AND o.provider_account=$3 AND o.status='running'),'null')::text",
            &[&c.id,&c.number,&account],
        ).await?;
        if row.is_null() {
            return Ok(None);
        }
        let parse = |s: &Value| s.as_str().and_then(|s| crate::terms::decimal_id(s).ok());
        Ok(Some(provider::MutationAuthority {
            delete: (path == "/delete").then(|| parse(&row["delete"])).flatten(),
            fingerprint: row["fingerprint"].as_str().map(str::to_owned),
            offer: row["offer"].clone(),
            ready_by: row["ready_by"].as_str().map(str::to_owned),
            installation: None,
            deliveries: row["deliveries"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|row| {
                    Some((
                        parse(&row["server"])?,
                        row["address"].as_str()?.parse().ok()?,
                    ))
                })
                .collect(),
            servers: row["servers"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(parse)
                .collect(),
        }))
    }

    /// PRV-40: a provider-reported closure survives the worker and the process.
    /// A throttle absorbed during read-back is also retained here.
    async fn retain_order_closure(
        &self,
        component: &Component,
        descriptor: &Value,
        driver: &provider::Driver,
    ) -> Result<()> {
        let until = driver.order_closed_until();
        if until <= chrono::Utc::now().timestamp_millis() {
            return Ok(());
        }
        let account = descriptor["account"]
            .as_str()
            .context("provider account")?
            .to_owned();
        let channel = descriptor["channel"]
            .as_str()
            .context("provider channel")?
            .to_owned();
        self.transaction(component, move |tx| {
            let (account, channel) = (account.clone(), channel.clone());
            Box::pin(async move {
                tx.rows("INSERT INTO provisiond.channel_closures(provider_account,channel,closed_until)
                    VALUES($1,$2,to_timestamp($3::bigint::numeric/1000))
                    ON CONFLICT (provider_account,channel) DO UPDATE SET closed_until=EXCLUDED.closed_until
                    WHERE provisiond.channel_closures.closed_until<EXCLUDED.closed_until",
                    &[&account,&channel,&until]).await?;
                Ok(())
            })
        }).await
    }
    /// PRV-41: the decision to send. Until the provider accepts the credential one request at a
    /// time is outstanding on it, so a request first waits its turn, which the worker's stop or the
    /// read's deadline cuts short. The stop, the worker and the account's status are read only
    /// after that wait, so whatever changed during it still prevents the request.
    async fn admit<'c>(
        &self,
        component: &Component,
        credential: &'c Credential,
        account: &str,
        path: &str,
        timing: &ReadTiming<'_>,
    ) -> Result<std::result::Result<Option<tokio::sync::MutexGuard<'c, ()>>, Error>> {
        let mut turn = None;
        if !credential.accepted.load(Ordering::Acquire) {
            let wait = read_before(timing.deadline, async {
                if let Ok(turn) = credential.first.try_lock() {
                    return Ok(turn);
                }
                component.trace(json!({"event":"provider_request_waiting",
                    "provider_account":account,"path":path}));
                Ok(credential.first.lock().await)
            });
            let waited = match timing.execution {
                Some(execution) => provider_io(execution, async { Ok(wait.await) }).await?,
                None => wait.await,
            };
            match waited {
                Ok(taken) => turn = Some(taken),
                Err(expired) => return Ok(Err(expired)),
            }
            if credential.accepted.load(Ordering::Acquire) {
                turn = None;
            }
        }
        Ok(
            match self
                .prevented(component, credential, account, path, timing.execution)
                .await?
            {
                Some(error) => Err(error),
                None => Ok(turn),
            },
        )
    }
    /// PRV-41: the stop in this process, then a committed read of the account's status row. Either
    /// prevents the request, which the provider then never receives.
    async fn prevented(
        &self,
        component: &Component,
        credential: &Credential,
        account: &str,
        path: &str,
        execution: Option<&Execution>,
    ) -> Result<Option<Error>> {
        if credential.refused() {
            return Ok(Some(provider::credential_stopped()));
        }
        let owned = account.to_owned();
        let path = path.to_owned();
        // OPS-21/49: this worker read may finish a sent attempt, but a stop
        // forbids beginning or repeating another transaction before dispatch.
        let status = self
            .transaction_stoppable(
                component,
                &mut move |tx| {
                    let account = owned.clone();
                    let path = path.clone();
                    Box::pin(async move { provider::account_status(tx, &account, &path).await })
                },
                execution.map(|e| &e.stopped),
                None,
            )
            .await?;
        Ok(match status.as_deref() {
            Some("credentials_rejected") => Some(provider::credential_stopped()),
            Some("terminated") => Some(provider::not_sent("conflict", "account_terminated")),
            // Another request can be refused while this one reads the row.
            _ => credential.refused().then(provider::credential_stopped),
        })
    }
    /// PRV-41: alarm and record the stop for every account configured with the credential. A store
    /// repeat records it again whatever an operator recorded since the first attempt; only
    /// OPS-50's generation check stops it.
    async fn record_refusal(
        &self,
        component: &Component,
        credential: &Credential,
        account: &str,
        path: &str,
    ) -> Result<()> {
        let refused_at = chrono::Utc::now();
        component.trace(
            json!({"event":"provider_credentials_rejected","provider_account":account,
            "provider_accounts":credential.accounts,"path":path,"scheduled_retry":false}),
        );
        for account in &credential.accounts {
            provider::refusal_alarm("engine", account);
        }
        self.test_hold("hold-authentication-stop", account).await?;
        let accounts = credential.accounts.clone();
        self.transaction(component, move |tx| {
            let accounts = accounts.clone();
            Box::pin(async move { provider::record_stop(tx, &accounts, &refused_at).await })
        })
        .await?;
        component.trace(json!({"event":"provider_credentials_stop_recorded",
            "provider_accounts":credential.accounts}));
        Ok(())
    }
    /// Fixture only: pause at a named point while its control file exists, owning no checkout.
    pub(super) async fn test_hold(&self, name: &str, subject: &str) -> Result<()> {
        #[cfg(feature = "store-test-hooks")]
        if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
            let hold = std::path::Path::new(&root).join(name);
            if hold.exists() {
                self.component()
                    .trace(json!({"event":"test_held","hold":name,"subject":subject}));
                while hold.exists() {
                    self.database.ensure_new_work()?;
                    tokio::time::sleep(Duration::from_millis(2)).await;
                }
            }
        }
        let _ = (name, subject);
        Ok(())
    }
}

/// PRV-41: a read that the stop held back, here or in the driver, and what its caller was told.
fn trace_prevented(component: &Component, account: &str, path: &str, error: &Error) {
    if error.0["kind"] == "authentication" && provider::was_not_sent(error) {
        component.trace(
            json!({"event":"provider_read_prevented","provider_account":account,
            "path":path,"error":error.0}),
        );
    }
}

// PRV-5: a local failure before the permit. It is `internal`, whose account of what was sent OPS-11
// does not take: past the write-started marker or an earlier step-9 call it stays ambiguous.
fn mutation_not_sent(error: anyhow::Error) -> anyhow::Error {
    if error.is::<ExecutionStopped>() || error.is::<FatalEngine>() || error.is::<Error>() {
        return error;
    }
    let mut error = provider::not_sent("internal", "state");
    error.0["retryable"] = json!(true);
    error.into()
}

impl Engine {
    /// OPS-50/52: one fresh ownership read for each changing Robot call.
    pub(super) async fn robot_installation_write(
        &self,
        component: &Component,
        d: &Dispatcher,
        descriptor: &Value,
        path: &str,
        body: &Value,
        step: &str,
    ) -> Result<std::result::Result<Value, Error>> {
        let (account, id, server, ipv4, attempt) = (
            body["account"].as_str().context("installation account")?,
            body["operation"]
                .as_str()
                .context("installation operation")?,
            body["external_id"]
                .as_str()
                .context("installation server")?,
            body["delivery_ipv4"]
                .as_str()
                .context("installation address")?,
            body["installation_attempt"]
                .as_i64()
                .and_then(|n| i32::try_from(n).ok())
                .context("installation attempt")?,
        );
        let driver = d.driver(account)?;
        let credential = d.credential(account)?;
        let turn = match self
            .admit(component, credential, account, path, &ReadTiming::default())
            .await?
        {
            Ok(turn) => turn,
            Err(error) => return Ok(Err(error)),
        };
        let authority = provider::MutationAuthority {
            installation: Some(provider::InstallationAuthority {
                account: account.to_owned(),
                server: crate::terms::decimal_id(server)?,
                ipv4: ipv4.parse().context("installation IPv4")?,
                step: step.into(),
            }),
            ..Default::default()
        };
        let fingerprint = body["correlator"]
            .as_str()
            .context("installation fingerprint")?;
        let licence = self.transaction(component, |tx| {
            let (id, account, server, ipv4, step, fingerprint) = (id.to_owned(),account.to_owned(),server.to_owned(),ipv4.to_owned(),step.to_owned(),fingerprint.to_owned());
            Box::pin(async move {
                let rows = tx.rows(
                    "SELECT 1 FROM provisiond.operations o
                     WHERE o.id=$1::text::uuid AND o.provider_account=$2 AND o.kind='create'
                        AND o.status='needs_reconciliation' AND o.resolution IS NULL
                        AND o.about_to_order_at IS NOT NULL AND o.correlator_kind='ssh_key_fingerprint'
                        AND o.correlator_value=o.request_summary#>>'{correlator,value}'
                        AND o.request_summary->>'external_id'=$3
                        AND o.error#>>'{details,reconciliation,provider_identifiers,0}'=$3
                        AND o.error#>>'{details,reconciliation,ready_ipv4}'=$4
                        AND o.error#>>'{details,reconciliation,single_match}'='true'
                        AND COALESCE(o.error#>>'{details,reconciliation,delivery_mismatch}','false')='false'
                        AND o.installation_step=$5 AND o.installation_attempt=$6
                        AND o.correlator_value=$7 AND NOT o.restore_markers_untrusted
                        AND ($5<>'restarting' OR jsonb_typeof(o.installation_pins)='array')
                        AND NOT EXISTS(SELECT 1 FROM provisiond.recovery_incidents WHERE closed_at IS NULL)
                        AND NOT EXISTS(SELECT 1 FROM provisiond.machines WHERE provider_account=$2
                            AND external_id=$3 AND meter_stopped_at IS NULL)
                        AND ($5='cancelling' OR (o.installation_request IS NOT NULL
                            AND (o.request_summary->>'ready_by')::timestamptz>clock_timestamp()
                            AND EXISTS(SELECT 1 FROM provisiond.commitments WHERE id=o.commitment_id AND state='open')))
                     FOR UPDATE OF o",
                    &[&id,&account,&server,&ipv4,&step,&attempt,&fingerprint],
                ).await?;
                if rows.is_empty() {
                    return Ok(None);
                }
                if step != "cancelling" {
                    return Ok(Some(None));
                }
                let written = tx.rows(
                    "UPDATE provisiond.operations SET installation_cancel_sent_at=clock_timestamp()
                     WHERE id=$1::text::uuid AND installation_cancel_sent_at IS NULL
                     RETURNING installation_cancel_sent_at::text", &[&id],
                ).await?;
                Ok(written.first().map(|row| Some(row.get::<_, String>(0))))
            })
        }).await?;
        let Some(marker) = licence else {
            return Ok(Err(provider::not_sent("conflict", "state")));
        };
        let sent = match component.external(crate::store::ExternalKind::Provider) {
            Ok(_permit) => {
                let call =
                    driver.call_entered_observing(descriptor, path, body, Some(&authority), None);
                Ok(credential.exchange(driver, call).await)
            }
            Err(error) => Err(error),
        };
        drop(turn);
        // OPS-12/52 and D-222: only this live sender can undo its own licence,
        // and only when it can establish that the change did not happen.
        if let Some(marker) = marker
            && sent.as_ref().map_or(true, |sent| {
                sent.result
                    .as_ref()
                    .is_err_and(provider::robot::installation_refused)
            })
        {
            self.transaction(component, |tx| {
                let (id, marker) = (id.to_owned(), marker.clone());
                Box::pin(async move {
                    tx.rows(
                        "UPDATE provisiond.operations SET installation_cancel_sent_at=NULL
                         WHERE id=$1::text::uuid AND status='needs_reconciliation' AND resolution IS NULL
                           AND installation_step='cancelling' AND installation_attempt=$2
                           AND installation_cancel_sent_at=$3::text::timestamptz
                           AND NOT restore_markers_untrusted RETURNING id",
                        &[&id,&attempt,&marker],
                    ).await?;
                    Ok(())
                })
            }).await?;
        }
        let sent = sent?;
        if sent.refusal {
            self.record_refusal(component, credential, account, path)
                .await?;
        }
        self.retain_order_closure(component, descriptor, driver)
            .await?;
        Ok(sent.result)
    }
}
