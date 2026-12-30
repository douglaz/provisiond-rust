//! Unconfigured prototype entries fail closed without starting PostgreSQL.
#![recursion_limit = "256"]

use std::process::Command;

#[test]
fn unconfigured_entries_refuse_and_exit_nonzero() {
    for (name, path) in [
        ("api", env!("CARGO_BIN_EXE_api")),
        ("engine", env!("CARGO_BIN_EXE_engine")),
        ("migrate", env!("CARGO_BIN_EXE_migrate")),
        ("recovery", env!("CARGO_BIN_EXE_recovery")),
    ] {
        let output = Command::new(path)
            .env_remove("PROVISIOND_PROFILE")
            .output()
            .expect("spawn stub");
        assert!(!output.status.success(), "{name} exited with success");
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains(&format!("provisiond {name}:")),
            "entry diagnostic: {stderr}"
        );
    }
}

/// Guards against exposing non-UTF-8 configuration values in startup diagnostics.
#[test]
fn invalid_utf8_settings_are_named_without_exposing_values() {
    use std::ffi::OsString;
    use std::os::unix::ffi::OsStringExt;
    use std::process::Stdio;

    let binaries: [(&str, &str, &[&str]); 4] = [
        ("api", env!("CARGO_BIN_EXE_api"), &[]),
        ("engine", env!("CARGO_BIN_EXE_engine"), &[]),
        ("migrate", env!("CARGO_BIN_EXE_migrate"), &[]),
        ("recovery", env!("CARGO_BIN_EXE_recovery"), &["report"]),
    ];
    for setting in [
        "PROVISIOND_DATABASE_URL",
        "PROVISIOND_STANDBY_NAME",
        "PROVISIOND_STANDBY_ROLE",
        "PROVISIOND_STANDBY_ADDRESS",
    ] {
        let invalid_value: &[u8] = if setting == "PROVISIOND_DATABASE_URL" {
            b"host=127.0.0.1 port=9 user=app password=SAMPLEVALUE\xff dbname=postgres"
        } else {
            b"standby-SAMPLEVALUE\xff"
        };
        let invalid_value = OsString::from_vec(invalid_value.to_vec());
        for (name, path, args) in binaries {
            let output = Command::new(path)
                .args(args)
                .env_clear()
                .env("PROVISIOND_PROFILE", "local-simulator")
                .env(
                    "PROVISIOND_DATABASE_URL",
                    "host=127.0.0.1 port=9 user=app dbname=postgres",
                )
                .env("PROVISIOND_STANDBY_NAME", "provisiond_sync")
                .env("PROVISIOND_STANDBY_ROLE", "replicator")
                .env("PROVISIOND_STANDBY_ADDRESS", "127.0.0.1")
                .env(setting, &invalid_value)
                .stdin(Stdio::null())
                .output()
                .unwrap_or_else(|err| {
                    panic!("{name} with invalid {setting} failed to spawn: {err}")
                });

            assert_eq!(
                output.status.code(),
                Some(1),
                "{name} with invalid {setting}"
            );
            for (stream, bytes) in [("stdout", &output.stdout), ("stderr", &output.stderr)] {
                assert!(
                    !bytes
                        .windows(b"SAMPLEVALUE".len())
                        .any(|bytes| bytes == b"SAMPLEVALUE"),
                    "{name} with invalid {setting} exposed the setting value on {stream}"
                );
            }
            let stderr = String::from_utf8_lossy(&output.stderr);
            let prefix = format!("provisiond {name}: ");
            assert!(
                stderr
                    .lines()
                    .any(|line| line.starts_with(&prefix) && line.contains(setting)),
                "{name} with invalid {setting} did not name the setting in its diagnostic: {stderr}"
            );
        }
    }
}

/// SEC-3, pvr-w6nq: every entry reads the database address from systemd's credentials directory
/// when the credential is there, and names it without repeating a value that is not valid UTF-8.
#[test]
fn invalid_utf8_database_credential_is_named_without_exposing_it() {
    use std::process::Stdio;

    let directory = std::path::Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join(format!("database-credential-{}", std::process::id()));
    std::fs::create_dir_all(&directory).expect("credentials directory");
    std::fs::write(
        directory.join("database-url"),
        b"host=127.0.0.1 port=9 user=app password=\xffSAMPLEVALUE\xfe dbname=postgres",
    )
    .expect("credential");
    for (name, path, args) in [
        ("api", env!("CARGO_BIN_EXE_api"), &[][..]),
        ("engine", env!("CARGO_BIN_EXE_engine"), &[]),
        ("migrate", env!("CARGO_BIN_EXE_migrate"), &[]),
        ("recovery", env!("CARGO_BIN_EXE_recovery"), &["report"]),
    ] {
        let output = Command::new(path)
            .args(args)
            .env_clear()
            .env("PROVISIOND_PROFILE", "local-simulator")
            .env("CREDENTIALS_DIRECTORY", &directory)
            .env("PROVISIOND_STANDBY_NAME", "provisiond_sync")
            .env("PROVISIOND_STANDBY_ROLE", "replicator")
            .env("PROVISIOND_STANDBY_ADDRESS", "127.0.0.1")
            .stdin(Stdio::null())
            .output()
            .unwrap_or_else(|err| panic!("{name} failed to spawn: {err}"));
        assert_eq!(output.status.code(), Some(1), "{name}");
        for (stream, bytes) in [("stdout", &output.stdout), ("stderr", &output.stderr)] {
            // No 8-byte piece of the word, and neither invalid byte.
            let piece = |piece: &[u8]| bytes.windows(8).any(|bytes| bytes == piece);
            assert!(
                !b"SAMPLEVALUE".windows(8).any(piece) && !bytes.iter().any(|b| *b >= 0xfe),
                "{name} exposed the credential on {stream}"
            );
        }
        let expected = format!(
            "provisiond {name}: credential database-url (PROVISIOND_DATABASE_URL) is not valid UTF-8 text"
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.lines().any(|line| line == expected),
            "{name}: {stderr}"
        );
    }
    std::fs::remove_dir_all(&directory).expect("remove credentials directory");
}

/// pvr-w6nq: the shipped units load the database address as a credential, never from their
/// environment files, and the runbook says how to provide it.
#[test]
fn shipped_units_pass_the_database_address_as_a_credential() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    for component in ["api", "engine"] {
        let unit = std::fs::read_to_string(
            root.join(format!("deploy/systemd/provisiond-{component}@.service")),
        )
        .expect("unit file");
        let settings: Vec<&str> = unit.lines().filter(|l| !l.starts_with('#')).collect();
        let credential = format!(
            "LoadCredential=database-url:%h/.config/provisiond/%i-{component}-database-url"
        );
        assert!(
            settings.contains(&credential.as_str()),
            "{component}: {credential}"
        );
        assert!(
            settings
                .iter()
                .all(|l| !l.contains("PROVISIOND_DATABASE_URL")
                    && (!l.starts_with("Environment=")
                        || *l == "Environment=LEAN_ABORT_ON_PANIC=1")),
            "{component} unit must not carry the database address"
        );
    }
    let runbook = std::fs::read_to_string(root.join("docs/release.md")).expect("runbook");
    assert!(
        runbook.contains("local-api-database-url") && runbook.contains("local-engine-database-url")
    );
}

/// API-4, pvr-vu57: the shipped API unit delivers operator tokens as credential files from one
/// fixed directory, and the runbook says how to fill it and how to move existing tokens there.
#[test]
fn shipped_api_unit_passes_operator_tokens_as_credentials() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let unit = std::fs::read_to_string(root.join("deploy/systemd/provisiond-api@.service"))
        .expect("unit file");
    let settings: Vec<&str> = unit.lines().filter(|l| !l.starts_with('#')).collect();
    assert!(
        settings.contains(
            &"LoadCredential=operator-tokens:%h/.config/provisiond/%i-api-operator-tokens/"
        )
    );
    assert!(
        settings.iter().all(|l| (!l.starts_with("Environment=")
            || *l == "Environment=LEAN_ABORT_ON_PANIC=1")
            && !l.starts_with("SetCredential")),
        "the API unit must not carry a token value"
    );
    let engine = std::fs::read_to_string(root.join("deploy/systemd/provisiond-engine@.service"))
        .expect("unit file");
    assert!(!engine.contains("operator-tokens"));
    let runbook = std::fs::read_to_string(root.join("docs/release.md")).expect("runbook");
    for text in [
        "local-api-operator-tokens",
        "Moving operator tokens out of the environment file",
        // The command an operator copies, whole on one line.
        "\n      journalctl --user --grep 'invalid UTF-8 value for key|Ignoring invalid environment \
         assignment'\n",
    ] {
        assert!(runbook.contains(text), "runbook: {text}");
    }
}

/// OVR-19, OPS-32, PRV-13e, LDG-59/61: a missing or invalid interval or rate setting, and any
/// exchange-rate source this build does not have, refuse engine startup.
#[test]
fn engine_refuses_invalid_intervals_and_rate_settings() {
    let profile = std::path::Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join(format!("account-sweep-{}.json", std::process::id()));
    let mut settings = serde_json::json!({
        "activation_sats": 100, "deposit_seconds": 3600, "finality_seconds": 600,
        "tenant_seconds": 10800, "pending_limit": 64, "admission_delay_ms": 50,
        "admission_validity_seconds": 60, "admission_capacity": 256, "source_concurrency": 2,
        "rate_interval_ms": 1000, "read_limit": 1000, "write_limit": 1000,
        "created_limit": 100, "destroyed_limit": 100, "operator_resolution_limit": 100,
        "operator_retry_limit": 100, "operator_keep_limit": 100, "operator_suspension_limit": 100, "operator_account_status_limit": 100,
        "operator_billing_limit": 100, "spend_limit": 1000000, "ceiling_seconds": 3600,
        "retention_seconds": 86400, "receipt_seconds": 86400, "listing_age_seconds": 3600, "solvency_check_age_seconds": 60,
        "listing_refresh_seconds": 1800, "lightning_floor_sats": 1, "onchain_floor_sats": 20,
        "confirmation_depth": 2
    });
    let database = std::net::TcpListener::bind("127.0.0.1:0").expect("reserve fixture port");
    let port = database.local_addr().expect("fixture address").port();
    let database_url =
        format!("host=127.0.0.1 port={port} user=app dbname=postgres sslmode=disable");
    let rates = |sources: &[&str]| {
        serde_json::json!({"sources": sources, "staleness_seconds": 60, "deviation_band_bps": 500,
            "cadence_seconds": 20, "currencies": {"USD": {"window_seconds": 60, "quorum": 3,
            "minor_scale": 2, "haircut_bps": 0}}})
    };
    let sweep = "missing or invalid parameter account_sweep_seconds";
    let interval = "missing or invalid parameter rederivation_seconds";
    // Each refusal comes from the setting named, with every earlier one valid.
    for (setting, value, refusal) in [
        ("confirmation_depth", serde_json::json!(2), sweep),
        ("account_sweep_seconds", serde_json::json!(0), sweep),
        ("account_sweep_seconds", serde_json::json!(1.5), sweep),
        ("account_sweep_seconds", serde_json::json!(300), interval),
        ("rederivation_seconds", serde_json::json!(0), interval),
        (
            "rederivation_seconds",
            serde_json::json!(3600),
            "invalid parameter rates",
        ),
        ("rates", rates(&["venue-a"]), "an odd number of sources"),
        (
            "rates",
            rates(&["venue-a", "venue-b", "venue-c"]),
            "this build has no exchange-rate source named venue-a",
        ),
    ] {
        settings[setting] = value;
        std::fs::write(&profile, settings.to_string()).expect("write profile fixture");

        let output = Command::new(env!("CARGO_BIN_EXE_engine"))
            .env_clear()
            .env("PROVISIOND_PROFILE", "local-simulator")
            .env("PROVISIOND_LOCAL_PARAMETERS", &profile)
            .env("PROVISIOND_STARTUP_WAIT_MS", "500")
            .env("PROVISIOND_DATABASE_URL", &database_url)
            .env("PROVISIOND_STANDBY_NAME", "provisiond_sync")
            .env("PROVISIOND_STANDBY_ROLE", "replicator")
            .env("PROVISIOND_STANDBY_ADDRESS", "127.0.0.1")
            .output()
            .expect("start engine with invalid profile");
        std::fs::remove_file(&profile).expect("remove profile fixture");
        assert_eq!(output.status.code(), Some(1));
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains(refusal),
            "OVR-19 must refuse {setting} before opening a connection: {stderr}"
        );
    }
}

/// Every link target in `text`.
fn link_targets(text: &str) -> Vec<&str> {
    text.split("](")
        .skip(1)
        .filter_map(|rest| rest.split_once(')').map(|(target, _)| target))
        .collect()
}

/// Whether a page has a heading whose generated anchor is `anchor`.
fn has_heading(page: &str, anchor: &str) -> bool {
    page.lines().filter(|l| l.starts_with('#')).any(|line| {
        let slug: String = line
            .trim_start_matches('#')
            .trim()
            .to_lowercase()
            .chars()
            .filter(|c| c.is_alphanumeric() || matches!(c, ' ' | '-' | '_'))
            .map(|c| if c == ' ' { '-' } else { c })
            .collect();
        slug == anchor
    })
}

/// Why a launch-gate page is not acceptable: a row with neither a link nor "open" or without its
/// leading pipe, or a link that resolves neither in this repository nor to a file of the pinned
/// specification.
fn launch_gate_faults(page: &str) -> Vec<String> {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let lock: serde_json::Value =
        serde_json::from_str(include_str!("../spec-lock.json")).expect("spec lock");
    let pinned = format!(
        "{}/blob/{}/",
        lock["specification"]["repository"]
            .as_str()
            .expect("repository"),
        lock["specification"]["commit"].as_str().expect("commit")
    );
    let resolves = |target: &str| {
        if let Some(path) = target.strip_prefix(&pinned) {
            let path = path.split('#').next().unwrap_or_default();
            let files = lock["files"].as_array().expect("locked files");
            return files.iter().any(|file| file["path"] == path);
        }
        let (path, anchor) = target.split_once('#').unwrap_or((target, ""));
        std::fs::read_to_string(root.join("docs").join(path))
            .is_ok_and(|text| anchor.is_empty() || has_heading(&text, anchor))
    };
    let mut faults: Vec<String> = link_targets(page)
        .into_iter()
        .filter(|target| !resolves(target))
        .map(|target| format!("unresolved link: {target}"))
        .collect();
    let rows: Vec<&str> = page
        .lines()
        .skip_while(|line| !line.starts_with("| Condition |"))
        .skip(2)
        .take_while(|line| !line.trim().is_empty())
        .collect();
    if rows.is_empty() {
        faults.push("no condition table".to_owned());
    }
    for row in rows {
        let cells: Vec<&str> = row.trim_matches('|').split(" | ").map(str::trim).collect();
        let evidence = cells.last().copied().unwrap_or_default();
        if !row.starts_with('|') {
            faults.push(format!("row without its leading pipe: {row}"));
        } else if cells.len() != 3 || (evidence != "open" && link_targets(evidence).is_empty()) {
            faults.push(format!("row with neither a link nor \"open\": {row}"));
        }
    }
    faults
}

/// OVR-20: each launch-gate condition shows its evidence or says it is open.
#[test]
fn launch_gate_rows_link_their_evidence_or_say_open() {
    let page = include_str!("../docs/launch-gate.md");
    assert_eq!(launch_gate_faults(page), Vec::<String>::new());
    for (good, bad) in [
        ("| open |\n| **Restart without", "| |\n| **Restart without"),
        ("\n| **Restart without", "\n**Restart without"),
        ("(rate-feed-proposal.md)", "(no-such-page.md)"),
        (
            "(exposure.md#acceptable-exposure)",
            "(exposure.md#no-such-heading)",
        ),
        ("/00-overview.md#L613", "/no-such-file.md#L613"),
    ] {
        assert!(page.contains(good), "{good}");
        assert_eq!(
            launch_gate_faults(&page.replacen(good, bad, 1)).len(),
            1,
            "{bad}"
        );
    }
}

/// Guard FFI startup refuses missing or non-1 `LEAN_ABORT_ON_PANIC` before opening PostgreSQL.
#[test]
fn api_and_engine_refuse_missing_lean_abort_on_panic_before_postgres() {
    let profile = std::path::Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join(format!("guard-panic-setting-{}.json", std::process::id()));
    let settings = serde_json::json!({
        "activation_sats": 100, "deposit_seconds": 3600, "finality_seconds": 600,
        "tenant_seconds": 10800, "pending_limit": 64, "admission_delay_ms": 50,
        "admission_validity_seconds": 60, "admission_capacity": 256, "source_concurrency": 2,
        "rate_interval_ms": 1000, "read_limit": 1000, "write_limit": 1000,
        "created_limit": 100, "destroyed_limit": 100, "operator_resolution_limit": 100,
        "operator_retry_limit": 100, "operator_keep_limit": 100, "operator_suspension_limit": 100, "operator_account_status_limit": 100,
        "operator_billing_limit": 100, "spend_limit": 1000000, "ceiling_seconds": 3600,
        "retention_seconds": 86400, "receipt_seconds": 86400, "listing_age_seconds": 3600, "solvency_check_age_seconds": 60,
        "listing_refresh_seconds": 1800, "account_sweep_seconds": 300, "lightning_floor_sats": 1,
        "onchain_floor_sats": 20, "confirmation_depth": 2, "rederivation_seconds": 3600,
        "rates": {"sources": [], "staleness_seconds": 3600, "deviation_band_bps": 500,
            "cadence_seconds": 300, "currencies": {"USD": {"window_seconds": 900, "quorum": 3,
            "minor_scale": 2, "haircut_bps": 0}}}
    });
    std::fs::write(&profile, settings.to_string()).expect("write profile fixture");
    let loopback = std::net::Ipv4Addr::LOCALHOST;
    let database = std::net::TcpListener::bind((loopback, 0)).expect("reserve fixture port");
    let port = database.local_addr().expect("fixture address").port();
    let database_url =
        format!("host={loopback} port={port} user=app dbname=postgres sslmode=disable");

    for (name, path) in [
        ("api", env!("CARGO_BIN_EXE_api")),
        ("engine", env!("CARGO_BIN_EXE_engine")),
    ] {
        for setting in [None, Some("0")] {
            let mut cmd = Command::new(path);
            cmd.env_clear()
                .env("PROVISIOND_PROFILE", "local-simulator")
                .env("PROVISIOND_LOCAL_PARAMETERS", &profile)
                .env("PROVISIOND_STARTUP_WAIT_MS", "500")
                .env("PROVISIOND_DATABASE_URL", &database_url)
                .env("PROVISIOND_STANDBY_NAME", "provisiond_sync")
                .env("PROVISIOND_STANDBY_ROLE", "replicator")
                .env("PROVISIOND_STANDBY_ADDRESS", loopback.to_string());
            if let Some(value) = setting {
                cmd.env("LEAN_ABORT_ON_PANIC", value);
            }
            let output = cmd.output().expect("spawn binary");
            assert_eq!(output.status.code(), Some(1), "{name} setting={setting:?}");
            let stderr = String::from_utf8_lossy(&output.stderr);
            assert!(
                stderr.contains("guard runtime startup failed with status 3"),
                "{name} setting={setting:?} stderr={stderr}"
            );
        }
    }
    std::fs::remove_file(&profile).expect("remove profile fixture");
}
