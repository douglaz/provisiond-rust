//! PRV-41 (ADR-0057): the authentication stop. One refusal stops a credential in every component
//! and on every provider account that uses it, until the process ends; its record outlives it.
use super::dispatch::provider_io;
use super::*;
use crate::{provider, wire::Error};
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
        if let Some(error) = self
            .prevented(component, credential, account, timing.execution)
            .await?
        {
            return Ok((Err(error), None));
        }
        let read = read_before(timing.deadline, async {
            // Boxed: every wrapper up to the dispatch task would otherwise hold its own copy of the
            // driver's large state.
            let call = Box::pin(driver.call(component, descriptor, path, body));
            Ok(self.send(component, credential, account, call).await)
        });
        let sent = if let Some(execution) = timing.execution {
            provider_io(execution, async { Ok(read.await) }).await?
        } else {
            read.await
        };
        let sent = match sent {
            Ok(sent) => sent,
            Err(expired) => return Ok((Err(expired), None)),
        };
        if sent.refusal {
            self.record_refusal(component, credential, account, path)
                .await?;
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
        let account = body["account"].as_str().context("provider account")?;
        let descriptor = d.catalog.get(account).context("provider descriptor")?;
        let (driver, credential) = (d.driver(account)?, d.credential(account)?);
        if let Some(error) = self
            .prevented(component, credential, account, Some(execution))
            .await?
        {
            return Err(error.into());
        }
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
                Ok(_permit) => Box::pin(driver.call_entered(descriptor, path, body)).await,
                Err(error) => {
                    unpermitted = Some(error);
                    Err(provider::not_sent("conflict", "state"))
                }
            }
        };
        let sent = provider_io(execution, async {
            Ok(self.send(component, credential, account, call).await)
        })
        .await;
        if let Some(error) = unpermitted {
            return Err(error);
        }
        let sent = sent?;
        if sent.refusal {
            self.record_refusal(component, credential, account, path)
                .await?;
        }
        Ok(sent.result?)
    }
    /// PRV-41: the stop in this process, then a committed read of the account's status row. Either
    /// prevents the request, which the provider then never receives.
    async fn prevented(
        &self,
        component: &Component,
        credential: &Credential,
        account: &str,
        execution: Option<&Execution>,
    ) -> Result<Option<Error>> {
        if credential.refused() {
            return Ok(Some(provider::credential_stopped()));
        }
        let owned = account.to_owned();
        // OPS-21/49: this worker read may finish a sent attempt, but a stop
        // forbids beginning or repeating another transaction before dispatch.
        let status = self
            .transaction_stoppable(
                component,
                &mut move |tx| {
                    let account = owned.clone();
                    Box::pin(async move { provider::account_status(tx, &account).await })
                },
                execution.map(|e| &e.stopped),
                None,
            )
            .await?;
        Ok(match status.as_deref() {
            Some("credentials_rejected") => Some(provider::credential_stopped()),
            Some("terminated") => Some(provider::not_sent("conflict", "account_terminated")),
            _ => None,
        })
    }
    /// PRV-41: until the provider accepts the credential, one request at a time is outstanding on
    /// it. A request that waited behind a refusal is never sent.
    async fn send(
        &self,
        component: &Component,
        credential: &Credential,
        account: &str,
        call: impl Future<Output = std::result::Result<Value, Error>>,
    ) -> Sent {
        let mut first = None;
        if !credential.accepted.load(Ordering::Acquire) {
            if credential.first.try_lock().is_err() {
                component.trace(json!({"event":"provider_request_waiting",
                    "provider_account":account}));
            }
            first = Some(credential.first.lock().await);
            if credential.accepted.load(Ordering::Acquire) {
                first = None;
            }
        }
        let dispatched = (Instant::now(), chrono::Utc::now());
        if credential.refused() {
            return Sent {
                result: Err(provider::credential_stopped()),
                dispatched,
                refusal: false,
            };
        }
        let result = call.await;
        let mut refusal = false;
        match &result {
            Ok(_) => credential.accepted.store(true, Ordering::Release),
            Err(error) if error.0["kind"] == "authentication" && !provider::was_not_sent(error) => {
                refusal = !credential.refused.swap(true, Ordering::AcqRel);
            }
            Err(_) => (),
        }
        drop(first);
        Sent {
            result,
            dispatched,
            refusal,
        }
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
