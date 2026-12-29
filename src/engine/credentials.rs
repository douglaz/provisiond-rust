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
        call: impl Future<Output = std::result::Result<Value, Error>>,
    ) -> Sent {
        let dispatched = (Instant::now(), chrono::Utc::now());
        let result = call.await;
        let mut refusal = false;
        match &result {
            Ok(_) => self.accepted.store(true, Ordering::Release),
            Err(error) if error.0["kind"] == "authentication" && !provider::was_not_sent(error) => {
                refusal = !self.refused.swap(true, Ordering::AcqRel);
            }
            Err(_) => (),
        }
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
        let read = read_before(timing.deadline, async {
            // Boxed: every wrapper up to the dispatch task would otherwise hold its own copy of the
            // driver's large state.
            let call = Box::pin(driver.call(component, descriptor, path, body));
            Ok(credential.exchange(call).await)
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
                    Box::pin(driver.call_entered_observing(descriptor, path, body, Some(&observed)))
                        .await
                }
                Err(error) => {
                    unpermitted = Some(error);
                    Err(provider::not_sent("conflict", "state"))
                }
            }
        };
        let sent = provider_io(execution, async { Ok(credential.exchange(call).await) }).await;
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
        Ok(sent.result?)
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
