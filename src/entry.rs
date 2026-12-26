//! STO-13: explicit local-prototype entry configuration and compatibility checks.
use crate::store::{
    PoolSize, Process, Settings, Store, Trace, Transaction, migration::MigrationOptions,
};
use anyhow::{Context, Result, ensure};
use std::{env, ffi::OsString, path::PathBuf, sync::Arc, time::Duration};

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
    let (read, write) = pool_sizes(API_READ_REQUESTS, API_WRITE_REQUESTS, API_PERIODIC);
    local_store_sized(process, trace, read, write)
}
/// OVR-19, OPS-32/51 and LDG-74: load both periodic settings before taking the startup lock,
/// with the stated held satoshis the payables alarm compares against (LDG-75), and the rate feed
/// (LDG-58/61) with the interval at which the runway dates follow it (PRV-13e).
pub fn local_engine_settings() -> Result<EngineSettings> {
    let parameters = crate::local::Parameters::load()?;
    let interval = |key: &str| -> Result<Duration> {
        let seconds = parameters.n(key);
        let stated = Duration::from_secs(u64::try_from(seconds).unwrap_or(0));
        ensure!(
            (1..=crate::wire::SAFE_INTEGER).contains(&seconds)
                && tokio::time::Instant::now().checked_add(stated).is_some(),
            "missing or invalid parameter {key}"
        );
        Ok(stated)
    };
    Ok(EngineSettings {
        listings: crate::engine::ListingRefresh::from_parameters(&parameters)?,
        account_sweep: interval("account_sweep_seconds")?,
        rederivation: interval("rederivation_seconds")?,
        held_sats: parameters.held_sats(),
        rates: crate::engine::RateFeed::new(crate::rates::Settings::new(
            parameters.value["rates"].clone(),
        )?)?,
    })
}
/// OVR-19: what the engine's loops run by. All of it is read once, before the startup lock.
pub struct EngineSettings {
    pub listings: crate::engine::ListingRefresh,
    pub account_sweep: Duration,
    pub rederivation: Duration,
    pub held_sats: Option<i64>,
    pub rates: crate::engine::RateFeed,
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
    ensure!(
        env::var("PROVISIOND_PROFILE").as_deref() == Ok("local-simulator"),
        "pre-conformance prototype requires PROVISIOND_PROFILE=local-simulator"
    );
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
fn setting(name: &str, value: Result<String, env::VarError>) -> Result<String> {
    value.map_err(|error| match error {
        env::VarError::NotPresent => anyhow::anyhow!("missing {name}"),
        env::VarError::NotUnicode(_) => not_unicode(name),
    })
}

const DATABASE_SETTING: &str = "PROVISIOND_DATABASE_URL";
/// The credential `deploy/systemd/` units load with `LoadCredential=database-url:...`.
const DATABASE_CREDENTIAL: &str = "database-url";

/// D-73, D-79, D-80 (pvr-qe54): the credentials directory the supervisor delivered, for every
/// credential reader. systemd only ever sets an absolute path. An empty or relative value would
/// resolve against the working directory, so it is treated as unset and each setting is read from
/// the environment as before.
pub(crate) fn credentials_directory() -> Option<PathBuf> {
    credentials_path(env::var_os("CREDENTIALS_DIRECTORY"))
}

/// D-79/D-80 and OVR-10b: only the driver reads this credential, once at startup.
pub(crate) fn lnvps_signing_key(name: &str) -> Result<k256::schnorr::SigningKey> {
    use k256::elliptic_curve::zeroize::Zeroizing;

    anyhow::ensure!(
        !name.is_empty()
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b)),
        "invalid LNVPS credential name"
    );
    anyhow::ensure!(
        env::var_os(name).is_none(),
        "LNVPS credential must be supplied only in the credentials directory"
    );
    let directory = credentials_directory().context("missing absolute credentials directory")?;
    let bytes = Zeroizing::new(
        std::fs::read(directory.join(name))
            .map_err(|_| anyhow::anyhow!("cannot read LNVPS credential"))?,
    );
    let hex = bytes.strip_suffix(b"\n").unwrap_or(&bytes);
    let invalid = || anyhow::anyhow!("invalid LNVPS signing credential");
    anyhow::ensure!(
        hex.len() == 64 && hex.iter().all(u8::is_ascii_hexdigit),
        invalid()
    );
    let mut secret = Zeroizing::new([0_u8; 32]);
    let hex = std::str::from_utf8(hex).map_err(|_| invalid())?;
    for (i, byte) in secret.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&hex[2 * i..2 * i + 2], 16).map_err(|_| invalid())?;
    }
    k256::schnorr::SigningKey::from_bytes(secret.as_ref()).map_err(|_| invalid())
}
fn credentials_path(value: Option<OsString>) -> Option<PathBuf> {
    value.map(PathBuf::from).filter(|path| path.is_absolute())
}

/// SEC-3, pvr-w6nq: the shipped units pass the database address as a systemd credential, because
/// systemd itself repeats an environment-file value that is not valid UTF-8 in the journal. Without
/// that credential (development, tests, a shell that sources a settings file) the environment
/// setting is read as before.
fn database_url() -> Result<String> {
    let credential =
        credentials_directory().map(|directory| std::fs::read(directory.join(DATABASE_CREDENTIAL)));
    database_address(credential, env::var(DATABASE_SETTING))
}
/// A credential that is present wins only alone: an address also left in the environment refuses
/// startup, so the operator removes it from the file systemd parses. Errors name the credential and
/// the setting, never any part of the value. One trailing newline is not part of the address.
fn database_address(
    credential: Option<std::io::Result<Vec<u8>>>,
    environment: Result<String, env::VarError>,
) -> Result<String> {
    let bytes = match credential {
        None => return setting(DATABASE_SETTING, environment),
        Some(Err(error)) if error.kind() == std::io::ErrorKind::NotFound => {
            return setting(DATABASE_SETTING, environment);
        }
        Some(Err(error)) => anyhow::bail!(
            "credential {DATABASE_CREDENTIAL} ({DATABASE_SETTING}) cannot be read: {}",
            error.kind()
        ),
        Some(Ok(bytes)) => bytes,
    };
    ensure!(
        matches!(environment, Err(env::VarError::NotPresent)),
        "{DATABASE_SETTING} is set in the environment and as credential {DATABASE_CREDENTIAL}; \
         remove it from the environment file"
    );
    let mut address = String::from_utf8(bytes).map_err(|_| {
        anyhow::anyhow!(
            "credential {DATABASE_CREDENTIAL} ({DATABASE_SETTING}) is not valid UTF-8 text"
        )
    })?;
    if address.ends_with('\n') {
        address.pop();
    }
    Ok(address)
}

/// SEC-3: the fixed error for a setting that is not valid UTF-8 names the setting only.
pub(crate) fn not_unicode(name: &str) -> anyhow::Error {
    anyhow::anyhow!("{name} is not valid UTF-8 text")
}

/// SEC-3: `std::env::var` for a setting that holds an operator token, or that an operator
/// authority's `token_env` can name, since that may be any setting the API reads first.
/// `VarError::NotUnicode` carries the value, so it becomes the fixed error; an unset setting
/// keeps `VarError`'s own error, which carries no value.
pub(crate) fn var(name: &str) -> Result<String> {
    named(name, env::var(name))
}
fn named(name: &str, value: Result<String, env::VarError>) -> Result<String> {
    value.map_err(|error| match error {
        env::VarError::NotUnicode(_) => not_unicode(name),
        missing @ env::VarError::NotPresent => missing.into(),
    })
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
    let incident = crate::recovery::current(store).await?;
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

/// OVR-18/19, STO-55: stderr is retained by the supervisor journal. Runtime
/// checkout failure streaks alarm at 2000 ms; fatal component exits alarm at once.
pub fn alarm(component: &str, message: &str, threshold_ms: u64) {
    eprintln!(
        "{}",
        serde_json::json!({"event":"alarm","component":component,
        "message":message,"threshold_ms":threshold_ms,"operator_action_required":true})
    );
}

/// The same alarm line for a reconciliation condition, with one event name per condition, the
/// episode's stable id and the identifiers the runbook's first action needs. A line repeated
/// after a restart carries the same `episode_id`. `docs/runbook.md` lists the names.
pub(crate) fn named_alarm(
    component: &str,
    name: &str,
    episode: &str,
    message: &str,
    details: &serde_json::Value,
) {
    eprintln!(
        "{}",
        serde_json::json!({"event":"alarm","component":component,"name":name,
        "episode_id":episode,"message":message,"threshold_ms":0,
        "operator_action_required":true,"details":details})
    );
}

// LDG-72: explain quarantines using the checks in migration 0003. Retained
// alerts can outlive the evidence that originally caused the quarantine.
const METER_QUARANTINES: &str = "
    SELECT COALESCE(json_agg(json_build_array(a.machine_id, COALESCE(NULLIF(concat_ws('; ',
        CASE WHEN m.native_terms IS NULL OR NOT EXISTS (
            SELECT 1 FROM provisiond.meter_totals t WHERE t.subject_kind='machine' AND t.subject_id=m.id
        ) THEN 'missing meter or pricing evidence' END,
        CASE WHEN EXISTS (
            SELECT 1 FROM provisiond.meter_totals t WHERE t.subject_kind='machine' AND t.subject_id=m.id
              AND (t.credit_num<0 OR t.credit_num>=t.credit_den)
        ) THEN 'rounding credit out of range' END,
        CASE WHEN EXISTS (
            SELECT 1 FROM provisiond.ledger_entries l LEFT JOIN provisiond.meter_totals t
              ON t.subject_kind='machine' AND t.subject_id=l.machine_id
              AND t.billing_period=split_part(l.idempotency_key,':',4)
            WHERE l.machine_id=m.id AND l.kind='usage_debit'
              AND (t.high_water_mark IS NULL OR provisiond.usage_increment_end(l.idempotency_key) IS NULL
                OR t.high_water_mark<provisiond.usage_increment_end(l.idempotency_key))
        ) THEN 'high-water check failed for a usage debit' END
    ), ''), a.reason)) ORDER BY a.machine_id), '[]')::text
    FROM provisiond.meter_alerts a JOIN provisiond.machines m ON m.id = a.machine_id
    WHERE m.meter_quarantined";

const RETAINED_METER_QUARANTINES: &str = "
    SELECT COALESCE(json_agg(json_build_array(a.machine_id, a.reason) ORDER BY a.machine_id), '[]')::text
    FROM provisiond.meter_alerts a JOIN provisiond.machines m ON m.id = a.machine_id
    WHERE m.meter_quarantined";

pub(crate) async fn meter_quarantines(tx: &mut Transaction) -> Result<Vec<(String, String)>> {
    let rows = tx.rows(METER_QUARANTINES, &[]).await?;
    Ok(serde_json::from_str(rows[0].get(0))?)
}

pub(crate) fn alarm_meter_quarantines(component: &str, quarantines: Vec<(String, String)>) {
    for (machine, reason) in quarantines {
        alarm(
            component,
            &format!("LDG-72 meter quarantine for machine {machine}: {reason}"),
            0,
        );
    }
}

/// LDG-72: remind the operator of outstanding meter quarantines.
pub async fn report_meter_quarantines(store: &Store, component: &str) -> Result<()> {
    let retained = serde_json::from_value::<Vec<(String, String)>>(
        store.value(RETAINED_METER_QUARANTINES, &[]).await?,
    )?;
    if retained.is_empty() {
        return Ok(());
    }
    // LDG-72: keep cancellation and deletion available even if the bounded
    // ledger read for a more specific reason fails during startup.
    let explained = store
        .value(METER_QUARANTINES, &[])
        .await
        .and_then(|value| serde_json::from_value(value).map_err(Into::into));
    alarm_meter_quarantines(component, explained.unwrap_or(retained));
    Ok(())
}

/// D-80 (pvr-qe54) tests: a check that needs a real working directory and real settings runs in
/// a child process of the test binary, so the test process changes neither.
#[cfg(test)]
pub(crate) mod child {
    use std::{ffi::OsString, path::PathBuf};

    const MARK: &str = "PROVISIOND_TEST_CHILD";

    /// True in the child, which then does its test's check and nothing else.
    pub fn inside() -> bool {
        std::env::var_os(MARK).is_some()
    }

    /// A private working directory for the child, removed when dropped.
    pub struct Root(pub PathBuf);
    impl Root {
        pub fn new(case: &str) -> Self {
            let path = std::env::temp_dir().join(format!(
                "provisiond-working-directory-{}-{case}",
                std::process::id()
            ));
            let _ = std::fs::remove_dir_all(&path);
            std::fs::create_dir_all(&path).expect("working directory");
            Self(path)
        }
        pub fn put(&self, name: &str, bytes: &[u8]) -> &Self {
            let path = self.0.join(name);
            std::fs::create_dir_all(path.parent().expect("parent")).expect("directory");
            std::fs::write(path, bytes).expect("file");
            self
        }
    }
    impl Drop for Root {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// Runs the test `name` alone in a child whose working directory is `root` and whose
    /// environment holds only `settings`, and requires it to pass.
    pub fn run(name: &str, root: &Root, settings: &[(&str, OsString)]) {
        let output = std::process::Command::new(std::env::current_exe().expect("test binary"))
            .args([name, "--exact", "--nocapture", "--test-threads=1"])
            .current_dir(&root.0)
            .env_clear()
            .env(MARK, "1")
            .envs(settings.iter().map(|(key, value)| (key, value)))
            .output()
            .expect("child test");
        let shown = String::from_utf8_lossy(&output.stdout);
        assert!(
            output.status.success() && shown.contains("1 passed"),
            "child {name} with {settings:?}:\n{shown}{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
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

    /// SEC-3, pvr-r7ov: a token setting that is not valid UTF-8 is named, never repeated.
    #[test]
    fn invalid_utf8_token_setting_is_named_without_its_value() {
        let word = b"inventedsampleword";
        for value in [
            [b"\xff\xfe".as_slice(), word].concat(),
            [word.as_slice(), b"\xff\xfe"].concat(),
            [b"\xff".as_slice(), word, b"\xfe"].concat(),
        ] {
            let value = Err(VarError::NotUnicode(OsString::from_vec(value)));
            let error = named("TEST_OPERATOR_TOKEN", value).unwrap_err();
            for shown in [format!("{error:#}"), format!("{error:?}")] {
                assert!(
                    !shown.contains("inventedsampleword"),
                    "value exposed: {shown}"
                );
                assert!(!shown.contains('\u{fffd}') && !shown.contains("\\x"));
            }
            assert_eq!(
                format!("{error:#}"),
                "TEST_OPERATOR_TOKEN is not valid UTF-8 text"
            );
        }
        // Unchanged: a valid setting passes through and an unset one keeps its error.
        let token = named("TEST_OPERATOR_TOKEN", Ok("valid".into())).unwrap();
        assert_eq!(token, "valid");
        let error = named("TEST_OPERATOR_TOKEN", Err(VarError::NotPresent)).unwrap_err();
        assert_eq!(format!("{error:#}"), "environment variable not found");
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
            Some(PathBuf::from("/run/credentials/provisiond"))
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
}
