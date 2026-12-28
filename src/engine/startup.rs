//! OPS-15 (ADR-0057): after a start, creates naming a provider account wait until a complete pass
//! this process began has run on it, and one summary says what needs a person. The wait is this
//! process's memory; nothing here is stored.
use super::*;
use std::collections::BTreeSet;

/// How an account pass ended: complete, or the DOM-17 kind of the first error it met. `unowned`
/// holds what the pass reported because the store records no owner for it.
pub(super) struct PassEnd {
    pub error_kind: Option<String>,
    pub unowned: Vec<Unowned>,
}
impl PassEnd {
    pub(super) fn stopped(kind: &str) -> Self {
        Self {
            error_kind: Some(kind.to_owned()),
            unowned: Vec::new(),
        }
    }
}

/// A resource with no stored owner. `identifier` is the provider's, and present only where it is
/// opaque: distinct from the resource's name, its tag and a key's fingerprint.
#[derive(Clone)]
pub(super) struct Unowned {
    kind: &'static str,
    identifier: Option<Value>,
}
impl Unowned {
    pub(super) fn new(kind: &'static str, resource: &Value) -> Self {
        let text = |value: &Value| match value {
            Value::String(text) if !text.is_empty() => Some(text.clone()),
            Value::Number(number) => Some(number.to_string()),
            _ => None,
        };
        let identifier = &resource[if kind == "key" { "id" } else { "external_id" }];
        let describes = |id: &String| {
            [
                "name",
                "hostname",
                "operation",
                "correlator",
                "tag",
                "fingerprint",
            ]
            .iter()
            .any(|field| text(&resource[field]).as_ref() == Some(id))
        };
        Self {
            kind,
            identifier: text(identifier)
                .filter(|id| !describes(id))
                .map(|_| identifier.clone()),
        }
    }
}

#[derive(Default)]
pub(super) struct Startup {
    /// Accounts on which a pass this process began has completed.
    converged: BTreeSet<String>,
    /// How each account's first pass ended; `None` for a terminated account, which takes none.
    first: BTreeMap<String, Option<PassEnd>>,
    logged: bool,
    /// D-142: the configured accounts whose creates wait for a payment.
    pay_first: BTreeSet<String>,
    #[cfg(feature = "store-test-hooks")]
    unfenced: bool,
}

fn or_none(entries: Vec<Value>) -> Value {
    if entries.is_empty() {
        json!("none")
    } else {
        Value::Array(entries)
    }
}

impl Startup {
    fn passes(&self) -> impl Iterator<Item = (&String, &PassEnd)> {
        self.first
            .iter()
            .filter_map(|(account, pass)| Some((account, pass.as_ref()?)))
    }
    fn unowned(&self) -> Vec<Value> {
        let mut entries = Vec::new();
        for (account, pass) in self.passes() {
            let mut counts: BTreeMap<&str, u64> = BTreeMap::new();
            for resource in &pass.unowned {
                match &resource.identifier {
                    Some(id) => entries.push(json!({"provider_account":account,
                        "resource_kind":resource.kind,"identifier":id})),
                    None => *counts.entry(resource.kind).or_default() += 1,
                }
            }
            for (kind, count) in counts {
                entries
                    .push(json!({"provider_account":account,"resource_kind":kind,"count":count}));
            }
        }
        entries
    }
    fn waiting(&self, terminated: &Value) -> Vec<Value> {
        self.passes()
            .filter(|(account, _)| !self.converged.contains(*account))
            .filter(|(account, _)| {
                !terminated
                    .as_array()
                    .is_some_and(|list| list.iter().any(|t| t == account.as_str()))
            })
            .map(|(account, pass)| json!({"provider_account":account,"error_kind":pass.error_kind}))
            .collect()
    }
}

// The stored half of the summary: OPS-15's entries 1, 3, 4, 5, 7 and 8, and the accounts entry 6 omits.
const SUMMARY: &str = "SELECT jsonb_build_object(
    'operations',(SELECT COALESCE(jsonb_agg(jsonb_build_object('operation',id,
            'kind',CASE kind WHEN 'create' THEN 'create_machine' WHEN 'delete' THEN 'delete_machine' ELSE kind END)
            ORDER BY created_at,id),'[]')
        FROM provisiond.operations WHERE status='needs_reconciliation'),
    'outages',(SELECT COALESCE(jsonb_agg(jsonb_build_object('id',id,'subject_kind',subject_kind,
            'subject_id',subject_id) ORDER BY opened_at,id),'[]')
        FROM provisiond.operator_deficiencies WHERE cause='rate_outage' AND absorbed_until IS NULL),
    'invoices',(SELECT COALESCE(jsonb_agg(jsonb_build_object('operation',o.id) ORDER BY o.created_at,o.id),'[]')
        FROM provisiond.operations o
        JOIN provisiond.pay_first_decisions d ON d.operation_id=o.id AND d.status='payable'
        JOIN provisiond.provider_accounts a ON a.account=o.provider_account
        WHERE o.kind='create' AND o.status NOT IN ('succeeded','failed')
          AND jsonb_typeof(a.descriptor->'internal_pilot') IS DISTINCT FROM 'object'
          AND NOT EXISTS(SELECT 1 FROM provisiond.pay_first_invoice_payments p WHERE p.operation_id=o.id)),
    'closures',(SELECT COALESCE(jsonb_agg(jsonb_build_object('provider_account',provider_account,
            'channel',channel,'closed_until',provisiond.wire_time(closed_until)) ORDER BY provider_account,channel),'[]')
        FROM provisiond.channel_closures WHERE closed_until>clock_timestamp()),
    'quarantines',(SELECT COALESCE(jsonb_agg(jsonb_build_object('subject_kind','machine',
            'subject_id',id) ORDER BY id),'[]') FROM provisiond.machines WHERE meter_quarantined),
    'halt',(SELECT CASE WHEN solvency_halt THEN 'solvency' ELSE 'none' END
        FROM provisiond.funding_health WHERE singleton),
    'terminated',(SELECT COALESCE(jsonb_agg(provider_account),'[]')
        FROM provisiond.provider_account_status WHERE status='terminated'))::text";

impl Engine {
    /// The accounts whose creates may be claimed, or `None` where a fixture drives claims without
    /// any pass. Without `pay_first` the claim passes over the creates that wait for a payment.
    pub(super) fn claimable_creates(&self, pay_first: bool) -> Option<Vec<String>> {
        let startup = self.startup.lock().expect("startup wait");
        #[cfg(feature = "store-test-hooks")]
        if startup.unfenced {
            return None;
        }
        let accounts = startup.converged.iter();
        let claimable = accounts.filter(|a| pay_first || !startup.pay_first.contains(*a));
        Some(claimable.cloned().collect())
    }
    pub(super) fn is_pay_first(&self, account: &str) -> bool {
        let startup = self.startup.lock().expect("startup wait");
        startup.pay_first.contains(account)
    }
    /// D-142: with one worker no pay-first create could ever run beside a free one.
    pub(super) fn pay_first_accounts(&self, accounts: BTreeSet<String>) -> Result<()> {
        ensure!(
            accounts.is_empty() || self.database.worker_limit() > 1,
            "PROVISIOND_WORKERS is 1, and these provider accounts are paid first: {accounts:?}. \
             An unpaid order would hold the only worker; set at least 2"
        );
        self.startup.lock().expect("startup wait").pay_first = accounts;
        Ok(())
    }
    /// Store fixtures claim creates with no provider and so no pass to wait for.
    #[cfg(feature = "store-test-hooks")]
    pub fn test_without_startup_wait(&self) {
        self.startup.lock().expect("startup wait").unfenced = true;
    }
    #[cfg(feature = "store-test-hooks")]
    pub(super) fn test_converged(&self, subject: &str) -> bool {
        let startup = self.startup.lock().expect("startup wait");
        let all = startup.logged && startup.passes().all(|(a, _)| startup.converged.contains(a));
        all || startup.converged.contains(subject)
    }
    /// A complete pass ends the account's wait at once, before any deletion the pass licensed.
    pub(super) fn converged(&self, component: &Component, account: &str) {
        let mut startup = self.startup.lock().expect("startup wait");
        if startup.converged.insert(account.to_owned()) {
            component.trace(json!({"event":"startup_wait_ended","provider_account":account}));
        }
    }
    /// Keep how the account's first pass ended, and say how many accounts have ended theirs.
    pub(super) fn pass_ended(&self, account: &str, end: Option<PassEnd>) -> usize {
        let mut startup = self.startup.lock().expect("startup wait");
        startup.first.entry(account.to_owned()).or_insert(end);
        startup.first.len()
    }
    /// Log the summary once per start, after every first pass has ended. The append finishes while
    /// its transaction still holds OPS-50's lock, so no superseded engine logs one, and a store
    /// repeat does not append it again.
    pub async fn startup_summary(&self) -> Result<()> {
        if self.startup.lock().expect("startup wait").logged {
            return Ok(());
        }
        let component = self.database.reconciliation_component();
        let (startup, log) = (self.startup.clone(), component.clone());
        self.transaction(&component, move |tx| {
            let (startup, log) = (startup.clone(), log.clone());
            Box::pin(async move {
                if startup.lock().expect("startup wait").logged {
                    return Ok(());
                }
                let rows = tx.rows(SUMMARY, &[]).await?;
                let mut stored: Value = serde_json::from_str(&rows[0].get::<_, String>(0))?;
                let event = {
                    let startup = startup.lock().expect("startup wait");
                    let mut entry = |name: &str| match stored[name].take() {
                        Value::Array(entries) => or_none(entries),
                        _ => json!("none"),
                    };
                    json!({"event":"startup_summary",
                        "needs_reconciliation":entry("operations"),
                        "open_rate_outages":entry("outages"),
                        "invoices_for_payer_review":entry("invoices"),
                        "closed_ordering_channels":entry("closures"),
                        "meter_quarantines":entry("quarantines"),
                        "solvency_halt":stored["halt"].as_str().context("missing funding health")?,
                        "unowned_resources":or_none(startup.unowned()),
                        "accounts_waiting":or_none(startup.waiting(&stored["terminated"]))})
                };
                append(log, event).await?;
                startup.lock().expect("startup wait").logged = true;
                Ok(())
            })
        })
        .await
    }
}

/// OPS-15: append to the local log within a bound. The server ends an idle transaction, and with it
/// the lock a successor waits on, so a log that takes no write in half that time ends the process.
/// Plain threads do both, because a blocked log can hold every runtime thread too. An event the
/// log never took is no append: the call fails, so the summary is not remembered as logged.
async fn append(log: Component, event: Value) -> Result<()> {
    let bound = log.idle_transaction() / 2;
    let (written, waiting) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        #[cfg(feature = "store-test-hooks")]
        if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
            let hold = std::path::Path::new(&root).join("hold-startup-append");
            if hold.exists() {
                log.trace(json!({"event":"test_held","hold":"hold-startup-append"}));
                while hold.exists() {
                    std::thread::sleep(Duration::from_millis(2));
                }
            }
        }
        let _ = written.send(log.trace_written(event));
    });
    let (finished, ended) = tokio::sync::oneshot::channel();
    std::thread::spawn(move || {
        let Ok(appended) = waiting.recv_timeout(bound) else {
            std::thread::spawn(|| {
                eprintln!("provisiond engine: startup summary append exceeded its bound")
            });
            std::thread::sleep(Duration::from_millis(20));
            std::process::exit(1);
        };
        let _ = finished.send(appended);
    });
    anyhow::ensure!(ended.await?, "startup summary not written to the local log");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::{Process, Store, Trace};

    /// OPS-15: an append completes only once its event is in the local log. A log whose writer
    /// died (a sink that panicked, as `println!` does on a closed stdout) never took the event,
    /// so the append fails, and the summary is not remembered as logged.
    #[tokio::test]
    async fn an_append_the_log_never_took_fails() {
        let process = Process::new(Arc::new(|_| {}));
        let closed: Trace = Arc::new(|_| panic!("local log closed"));
        let store = Store::new(
            crate::store::Settings::test_unreachable(Duration::from_millis(250)),
            process.clone(),
            1,
            1,
            closed,
        )
        .unwrap();
        let appended = append(
            Arc::new(store).component(),
            json!({"event":"startup_summary"}),
        )
        .await;
        // The process still runs its supervisor; dropping it would abort the test binary.
        std::mem::forget(process);
        assert!(
            appended.is_err(),
            "an unwritten startup summary was appended"
        );
    }
}
