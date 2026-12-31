//! STO-13: explicit local-prototype entry configuration and compatibility checks.
use crate::environment::{credentials_directory, secret_from, setting};
use crate::store::{PoolSize, Process, Settings, Store, Trace, migration::MigrationOptions};
use anyhow::{Context, Result, ensure};
use serde_json::Value;
use std::{env, sync::Arc, time::Duration};

/// D-210: what prints this process's events. `PROVISIOND_EVENTS=outcomes` leaves out the lines of a transaction that
/// went as it should: an idle engine makes about 80 a second, and with seven lines each a node's log ends within minutes.
pub fn event_printer() -> Result<Trace> {
    let outcomes = match env::var_os("PROVISIOND_EVENTS") {
        None => false,
        Some(value) if value == "all" => false,
        Some(value) if value == "outcomes" => true,
        Some(_) => anyhow::bail!("PROVISIOND_EVENTS must be all or outcomes"),
    };
    Ok(Arc::new(move |event| {
        if !(outcomes && routine(&event)) {
            println!("{event}");
        }
    }))
}

/// A line that is written for every transaction and says that nothing is wrong with it.
fn routine(event: &Value) -> bool {
    match event["event"].as_str().unwrap_or_default() {
        "owner_accepted"
        | "commit_possible_dispatch"
        | "commit_owner_completed"
        | "commit_accounting_registered"
        | "commit_accounting_completed"
        | "commit_observer_sample"
        | "transaction_rollback_acknowledged"
        | "external_entry" => true,
        "commit_classified" => event["outcome"] == "acknowledged",
        "generation_checked" => event["equal"] == true,
        "transaction_resources_released" => event["discarded"] == false,
        _ => false,
    }
}

// STO-55: "The deployment MUST state the engine's worker count and each replica's read and
// write request concurrency (OVR-19); the pools are sized from them." The local profile's
// stated numbers (D-6, provisional):
/// Engine workers when `PROVISIOND_WORKERS` is unset.
pub const DEFAULT_WORKERS: usize = 3;
/// The engine's one compatibility read checkout, shared by its workers' preflight reads.
pub const ENGINE_READS: usize = 1;
/// Each `api` replica's read request concurrency.
pub const API_READ_REQUESTS: usize = 1;
/// Each `api` replica's write request concurrency.
pub const API_WRITE_REQUESTS: usize = 1;

/// OVR-17's periodic components as this repository hosts them, with the pools their
/// transactions and reads draw from. Each holds at most one checkout at a time (STO-55).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PeriodicComponent {
    pub name: &'static str,
    pub reads: bool,
    pub writes: bool,
}
/// The engine process: the reconciliation loop (OPS-27's resolution sweep, OPS-32's account
/// sweep and OPS-33's release, one pass at a time) writes; it reads only inside transactions.
/// The offer-listing refresh (OPS-51, D-94) writes each listing it publishes; its stop check and
/// stored-listing read are inside transactions too, and it holds no checkout across a driver call.
/// The meter (LDG-37) reads what is due and writes each machine's increment in transactions.
pub const ENGINE_PERIODIC: &[PeriodicComponent] = &[
    PeriodicComponent {
        name: "reconciliation",
        reads: false,
        writes: true,
    },
    PeriodicComponent {
        name: "offer-listing refresh",
        reads: false,
        writes: true,
    },
    PeriodicComponent {
        name: "meter",
        reads: false,
        writes: true,
    },
];
/// Each `api` replica: housekeeping (API-34's time-to-live sweep and STO-14's retention) and
/// the funding watcher (the settlement watcher and the halted-invoice cancellation) each read
/// before they write. A separate settlement sighting retry component writes independently.
pub const API_PERIODIC: &[PeriodicComponent] = &[
    PeriodicComponent {
        name: "housekeeping",
        reads: true,
        writes: true,
    },
    PeriodicComponent {
        name: "funding watcher",
        reads: true,
        writes: true,
    },
    PeriodicComponent {
        name: "settlement sighting retry",
        reads: false,
        writes: true,
    },
];

/// STO-55: each pool is its stated concurrency plus one checkout per periodic component that
/// draws from it. Returns the read and write pool sizes.
pub fn pool_sizes(
    reads: usize,
    writes: usize,
    periodic: &[PeriodicComponent],
) -> (PoolSize, PoolSize) {
    let count =
        |draws: fn(&PeriodicComponent) -> bool| periodic.iter().filter(|c| draws(c)).count();
    (
        PoolSize::new(reads, count(|c| c.reads)),
        PoolSize::new(writes, count(|c| c.writes)),
    )
}

/// D-192: whether this is the internal test with real servers and real money. There is no third profile.
/// A build with test hooks speaks to stand-ins, so it never runs under this name.
pub fn internal_test() -> Result<bool> {
    match env::var("PROVISIOND_PROFILE").as_deref() {
        Ok("local-simulator") => Ok(false),
        Ok("internal-test") => {
            ensure!(
                !cfg!(feature = "store-test-hooks"),
                "a build with test hooks refuses PROVISIOND_PROFILE=internal-test"
            );
            Ok(true)
        }
        _ => anyhow::bail!(
            "pre-conformance prototype requires PROVISIOND_PROFILE=local-simulator or internal-test"
        ),
    }
}

/// D-152, D-192: every configured account is one of the real provider's and states both caps.
pub fn internal_test_accounts<'a>(
    descriptors: impl Iterator<Item = (&'a String, &'a serde_json::Value)>,
) -> Result<()> {
    let mut accounts = 0;
    for (account, descriptor) in descriptors {
        ensure!(
            crate::terms::caps(descriptor)?.is_some(),
            "PROVISIOND_PROFILE=internal-test refuses provider account {account}: only a Hetzner Cloud account with both caps"
        );
        accounts += 1;
    }
    ensure!(
        accounts > 0,
        "PROVISIOND_PROFILE=internal-test needs a provider account"
    );
    Ok(())
}

/// No deployment defaults are selected by the prototype. This named profile uses
/// D-6's provisional local fixture settings and cannot contact external providers.
/// For a process that runs no periodic component (migrate, recovery, test tools): one read
/// and one write checkout, nothing set aside.
pub fn local_store(process: Arc<Process>, trace: Trace) -> Result<Store> {
    let (read, write) = pool_sizes(1, 1, &[]);
    local_store_sized(process, trace, read, write)
}
/// The `api` replica: stated request concurrency plus the API's periodic reservations.
pub fn local_api_store(process: Arc<Process>, trace: Trace) -> Result<Store> {
    let reads =
        crate::environment::positive("PROVISIOND_API_READ_REQUESTS", API_READ_REQUESTS, 256)?;
    let writes =
        crate::environment::positive("PROVISIOND_API_WRITE_REQUESTS", API_WRITE_REQUESTS, 256)?;
    let (read, write) = pool_sizes(reads, writes, API_PERIODIC);
    local_store_sized(process, trace, read, write)
}
/// The engine: its stated workers plus its periodic components.
pub fn local_engine_store(process: Arc<Process>, trace: Trace) -> Result<Store> {
    let workers = env::var("PROVISIOND_WORKERS")
        .unwrap_or_else(|_| DEFAULT_WORKERS.to_string())
        .parse::<usize>()
        .context("invalid worker count")?;
    ensure!(workers > 0, "worker count must be positive");
    let (read, write) = pool_sizes(ENGINE_READS, workers, ENGINE_PERIODIC);
    local_store_sized(process, trace, read, write)
}
fn local_store_sized(
    process: Arc<Process>,
    trace: Trace,
    read: PoolSize,
    write: PoolSize,
) -> Result<Store> {
    internal_test()?;
    let connection = database_url()?
        .parse()
        .map_err(|_| anyhow::anyhow!("invalid database connection configuration"))?;
    Store::sized(
        Settings {
            connection,
            designated_name: read_setting("PROVISIOND_STANDBY_NAME")?,
            designated_role: read_setting("PROVISIOND_STANDBY_ROLE")?,
            designated_address: read_setting("PROVISIOND_STANDBY_ADDRESS")?,
            statement_ms: 1000,
            lock_ms: 500,
            idle_transaction_ms: 1000,
            call_bound: Duration::from_secs(2),
            check_bound: Duration::from_secs(3),
            checkout_bound: Duration::from_millis(250),
            keepalive_idle: Duration::from_secs(2),
            keepalive_interval: Duration::from_secs(1),
            keepalive_count: 2,
        },
        process,
        read,
        write,
        trace,
    )
}

// SEC-3 says "No credential — provider token, rescue password, private key, signed URL — may
// appear in a log line, an operation result, an error message, or a stored metadata blob."
// The database address setting can carry the database password, so a setting error names the
// setting and never repeats its value.
fn read_setting(name: &str) -> Result<String> {
    setting(name, env::var(name))
}
const DATABASE_SETTING: &str = "PROVISIOND_DATABASE_URL";
/// The credential `deploy/systemd/` units load with `LoadCredential=database-url:...`.
const DATABASE_CREDENTIAL: &str = "database-url";

/// SEC-3, pvr-w6nq: the shipped units pass the database address as a systemd credential, because
/// systemd itself repeats an environment-file value that is not valid UTF-8 in the journal. Without
/// that credential (development, tests, a shell that sources a settings file) the environment
/// setting is read as before.
fn database_url() -> Result<String> {
    let credential =
        credentials_directory().map(|directory| std::fs::read(directory.join(DATABASE_CREDENTIAL)));
    database_address(credential, env::var(DATABASE_SETTING))
}
fn database_address(
    credential: Option<std::io::Result<Vec<u8>>>,
    environment: Result<String, env::VarError>,
) -> Result<String> {
    secret_from(
        DATABASE_CREDENTIAL,
        DATABASE_SETTING,
        credential,
        environment,
    )
}

pub async fn migrate(store: &Store) -> Result<()> {
    store
        .migrate(MigrationOptions {
            lock_ms: 500,
            lock_retries: 2,
        })
        .await
}

/// STO-54/56: continue an unmarked pre-lock phase in a separate process. The
/// engine still makes no write before its own generation-only advance. A parent
/// pipe makes the recovery actor exit if this startup process dies mid-phase.
pub async fn continue_pre_lock(store: &Store, trace: Trace) -> Result<()> {
    // STO-13: the existing isolated startup-order control must bypass this
    // additional compatibility read too, so it still reaches the forbidden
    // real startup boundary. Ordinary builds cannot select the defect.
    if crate::store::test_defect("startup_order") {
        return Ok(());
    }
    store.compatible_schema_for("engine").await?;
    let incident = crate::store::incident::current(store).await?;
    if incident.is_null() {
        return Ok(());
    }
    ensure!(
        incident["legacy"] == false,
        "open recovery incident unsupported: legacy establishment prerequisites missing"
    );
    if incident["steps_completed"]
        .as_i64()
        .context("recovery step marks")?
        >= 1
    {
        return Ok(());
    }
    let program = std::env::current_exe()?.with_file_name("recovery");
    let mut child = std::process::Command::new(program)
        .arg("prepare")
        .env("PROVISIOND_COMPONENTS_STOPPED", "yes")
        .env("PROVISIOND_RECOVERY_PARENT_PIPE", "yes")
        .stdin(std::process::Stdio::piped())
        .spawn()?;
    let pipe = child.stdin.take().context("recovery parent pipe")?;
    trace(
        serde_json::json!({"event":"pre_lock_actor_started","pid":child.id(),"incident":incident["id"]}),
    );
    let status = child.wait()?;
    drop(pipe);
    ensure!(
        status.success(),
        "pre-lock recovery actor failed; no startup lock or generation write"
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::environment::{child, credentials_path};
    use std::{env::VarError, ffi::OsString, os::unix::ffi::OsStringExt};

    /// STO-55 (pvr-x13z): each pool is the stated concurrency plus one checkout per periodic
    /// component that draws from it; the stated numbers are unchanged.
    #[test]
    fn pool_sizes_follow_the_stated_numbers() {
        assert_eq!(
            (
                DEFAULT_WORKERS,
                ENGINE_READS,
                API_READ_REQUESTS,
                API_WRITE_REQUESTS
            ),
            (3, 1, 1, 1)
        );
        // The engine: its workers plus the reconciliation loop, the offer-listing refresh
        // (D-94) and the meter (D-126) on the write pool.
        assert_eq!(
            ENGINE_PERIODIC
                .iter()
                .map(|c| (c.name, c.reads, c.writes))
                .collect::<Vec<_>>(),
            [
                ("reconciliation", false, true),
                ("offer-listing refresh", false, true),
                ("meter", false, true)
            ]
        );
        let (read, write) = pool_sizes(ENGINE_READS, DEFAULT_WORKERS, ENGINE_PERIODIC);
        assert_eq!((read, write), (PoolSize::new(1, 0), PoolSize::new(3, 3)));
        assert_eq!((read.checkouts(), write.checkouts()), (1, 6));
        let (_, write) = pool_sizes(ENGINE_READS, 5, ENGINE_PERIODIC);
        assert_eq!(write, PoolSize::new(5, 3));
        // API reads reserve for housekeeping and funding. Writes also reserve for sighting retry.
        let (read, write) = pool_sizes(API_READ_REQUESTS, API_WRITE_REQUESTS, API_PERIODIC);
        assert_eq!((read, write), (PoolSize::new(1, 2), PoolSize::new(1, 3)));
        assert_eq!((read.checkouts(), write.checkouts()), (3, 4));
        // STO-55 (D-119): with its store's check-message connection, a replica's budget is eight.
        assert_eq!(
            read.checkouts() + write.checkouts() + crate::store::MESSAGE_CONNECTIONS,
            8
        );
        // A process with no periodic component keeps one and one.
        assert_eq!(
            pool_sizes(1, 1, &[]),
            (PoolSize::new(1, 0), PoolSize::new(1, 0))
        );
        // A component counts only against the pools it draws from.
        let reader = [PeriodicComponent {
            name: "reader",
            reads: true,
            writes: false,
        }];
        assert_eq!(
            pool_sizes(2, 2, &reader),
            (PoolSize::new(2, 1), PoolSize::new(2, 0))
        );
    }

    /// D-192: the internal test runs with the real provider and its two caps, or not at all.
    #[test]
    fn the_internal_test_takes_only_capped_accounts_of_the_real_provider() {
        use serde_json::json;
        let accepted = |accounts: serde_json::Value| {
            internal_test_accounts(accounts.as_object().unwrap().iter()).is_ok()
        };
        let real = json!({"kind":"hetzner_cloud","max_servers":3,"max_month_cents":5000});
        assert!(accepted(json!({"a":real})));
        assert!(!accepted(json!({})));
        assert!(!accepted(json!({"a":real,"b":{"kind":"simulator"}})));
        assert!(!accepted(
            json!({"a":{"kind":"hetzner_cloud","max_servers":3}})
        ));
        assert!(!accepted(
            json!({"a":{"kind":"hetzner_cloud","max_month_cents":5000}})
        ));
    }

    /// SEC-3, pvr-w6nq: the database address credential is named, never repeated, and decides
    /// alone; without it the environment setting is read as before.
    #[test]
    fn database_address_credential_is_named_without_its_value() {
        use std::io::{Error, ErrorKind};
        let word = b"inventedsampleword";
        let unset = || Err(VarError::NotPresent);
        let shown = |error: anyhow::Error| {
            let shown = [format!("{error:#}"), format!("{error:?}")];
            for text in &shown {
                assert!(
                    !text.contains("inventedsampleword"),
                    "value exposed: {text}"
                );
                assert!(!text.contains('\u{fffd}') && !text.contains("\\x"));
            }
            shown[0].clone()
        };
        for value in [
            [b"\xff\xfe".as_slice(), word].concat(),
            [word.as_slice(), b"\xff\xfe"].concat(),
            [b"\xff".as_slice(), word, b"\xfe"].concat(),
        ] {
            let error = database_address(Some(Ok(value)), unset()).unwrap_err();
            assert_eq!(
                shown(error),
                "credential database-url (PROVISIOND_DATABASE_URL) is not valid UTF-8 text"
            );
        }
        let error = database_address(Some(Err(Error::from(ErrorKind::PermissionDenied))), unset())
            .unwrap_err();
        assert_eq!(
            shown(error),
            "credential database-url (PROVISIOND_DATABASE_URL) cannot be read: permission denied"
        );
        // Both present: refused, whatever either holds, and neither value is repeated.
        for environment in [
            Ok("host=127.0.0.1 password=inventedsampleword".to_owned()),
            Err(VarError::NotUnicode(OsString::from_vec(
                [word.as_slice(), b"\xff"].concat(),
            ))),
        ] {
            let error = database_address(Some(Ok(word.to_vec())), environment).unwrap_err();
            assert_eq!(
                shown(error),
                "PROVISIOND_DATABASE_URL is set in the environment and as credential database-url; \
                 remove it from the environment file"
            );
        }
        // A valid credential is the address; one trailing newline is dropped.
        for value in [
            "host=127.0.0.1 dbname=postgres",
            "host=127.0.0.1 dbname=postgres\n",
        ] {
            let address = database_address(Some(Ok(value.into())), unset()).unwrap();
            assert_eq!(address, "host=127.0.0.1 dbname=postgres");
        }
        // No credentials directory, or no such credential in it: the environment setting as before.
        for credential in [None, Some(Err(Error::from(ErrorKind::NotFound)))] {
            let address = database_address(credential, Ok("host=127.0.0.1".into())).unwrap();
            assert_eq!(address, "host=127.0.0.1");
        }
        let error = database_address(None, unset()).unwrap_err();
        assert_eq!(shown(error), "missing PROVISIOND_DATABASE_URL");
        let invalid = OsString::from_vec([word.as_slice(), b"\xff"].concat());
        let error = database_address(None, Err(VarError::NotUnicode(invalid))).unwrap_err();
        assert_eq!(
            shown(error),
            "PROVISIOND_DATABASE_URL is not valid UTF-8 text"
        );
    }

    /// D-80 (pvr-qe54): only an absolute CREDENTIALS_DIRECTORY is a credentials directory. An
    /// empty or relative one is treated as unset, so the real `database_url`, run in a child
    /// process, reads the environment setting and never a `database-url` file in its working
    /// directory; an absolute directory is still read.
    #[test]
    fn an_empty_or_relative_credentials_directory_is_unset() {
        const NAME: &str = "entry::tests::an_empty_or_relative_credentials_directory_is_unset";
        if child::inside() {
            let expected = env::var("PROVISIOND_TEST_EXPECT")
                .map_err(|_| "missing PROVISIOND_DATABASE_URL".to_owned());
            assert_eq!(
                database_url().map_err(|error| format!("{error:#}")),
                expected
            );
            return;
        }
        for value in [
            "",
            "credentials",
            "./credentials",
            "../credentials",
            "relative/",
        ] {
            assert_eq!(credentials_path(Some(value.into())), None, "{value:?}");
        }
        assert_eq!(credentials_path(None), None);
        assert_eq!(
            credentials_path(Some("/run/credentials/provisiond".into())),
            Some(std::path::PathBuf::from("/run/credentials/provisiond"))
        );
        let root = child::Root::new("database-credentials-directory");
        let found = "host=127.0.0.1 dbname=invented-working-directory";
        root.put(DATABASE_CREDENTIAL, found.as_bytes())
            .put("credentials/database-url", found.as_bytes())
            .put(
                "delivered/database-url",
                b"host=127.0.0.1 dbname=delivered\n",
            );
        let run = |directory: OsString, address: Option<&str>, expected: Option<&str>| {
            let mut settings = vec![("CREDENTIALS_DIRECTORY", directory)];
            settings.extend(address.map(|address| (DATABASE_SETTING, address.into())));
            settings.extend(expected.map(|address| ("PROVISIOND_TEST_EXPECT", address.into())));
            child::run(NAME, &root, &settings);
        };
        let environment = "host=127.0.0.1 dbname=environment";
        for directory in ["", "credentials", "./credentials"] {
            run(directory.into(), Some(environment), Some(environment));
            run(directory.into(), None, None);
        }
        // The control: an absolute directory is the supervisor's, and its credential is read.
        let delivered = root.0.join("delivered").into_os_string();
        run(delivered, None, Some("host=127.0.0.1 dbname=delivered"));
    }

    #[test]
    fn only_a_transaction_that_went_well_is_routine() {
        use serde_json::json;
        for (event, expected) in [
            (json!({"event":"owner_accepted"}), true),
            (
                json!({"event":"commit_classified","outcome":"acknowledged"}),
                true,
            ),
            (
                json!({"event":"commit_classified","outcome":"unresolved"}),
                false,
            ),
            (
                json!({"event":"commit_classified","outcome":"rejected"}),
                false,
            ),
            (json!({"event":"generation_checked","equal":false}), false),
            (
                json!({"event":"transaction_resources_released","discarded":true}),
                false,
            ),
            (json!({"event":"alarm"}), false),
            (json!({"no":"event"}), false),
        ] {
            assert_eq!(routine(&event), expected, "{event}");
        }
    }
}
