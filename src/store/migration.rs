//! STO-12/13: forward-only offline migrations through the existing admitted
//! session factory and process-owned synchronous COMMIT lifecycle.
use super::{CommitOutcome, Store};
use anyhow::{Context, Result, ensure};
use serde_json::json;

const MIGRATIONS: &[(&str, i64, bool)] = &[
    (include_str!("../../migrations/0001-core.sql"), 1, true),
    (
        include_str!("../../migrations/0002-local-service.sql"),
        2,
        true,
    ),
    (
        include_str!("../../migrations/0003-reconciliation.sql"),
        3,
        true,
    ),
    (include_str!("../../migrations/0004-recovery.sql"), 4, true),
    (
        include_str!("../../migrations/0005-offline-release.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0006-deposit-expiry-index.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0007-pay-first-steps.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0008-pay-first-attribution.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0009-pay-first-evidence.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0010-pilot-spend-ceilings.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0011-confirmed-pay-first-payees.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0012-provider-billing.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0013-store-backed-cleanup.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0014-recorded-authentication-stop.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0015-recovery-attestations.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0016-exact-clamp-remainder.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0017-solvency-halt-default.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0018-exact-native-cost.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0019-periodic-metering.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0020-rate-window.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0021-observed-holdings.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0022-provider-network-observations.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0023-rail-cursors.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0024-ages-and-outage-starts.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0025-outage-ends.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0026-books-constraints.sql"),
        5,
        true,
    ),
    (
        include_str!("../../migrations/0027-traffic-and-end-reason.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0028-deposit-entrance.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0029-runway-grace.sql"),
        5,
        false,
    ),
    (
        include_str!("../../migrations/0030-included-installation.sql"),
        5,
        false,
    ),
];
pub const SCHEMA_VERSION: i64 = MIGRATIONS.len() as i64;
pub const SEMANTIC_VERSION: i64 = 5;
pub(crate) const MIGRATION_LOCK: i64 = 0x5052_4f56_4d49_4752;
pub(crate) const STARTUP_LOCK: i64 = 0x5052_4f56_5354_4152;
// STO-13: serving binaries require the indexed schema. The offline migrator
// additionally accepts exact historical prefixes.
pub const MIN_SCHEMA_VERSION: i64 = SCHEMA_VERSION;
pub const STOP_ORDER: &str = "stop all components; prevent restart; disable application login; drain all application sessions; migrate; enable login; start engine; start api";
const FIRST_DECLARED_RELEASE: i64 = 5;

fn declared_releases() -> Vec<serde_json::Value> {
    MIGRATIONS
        .iter()
        .enumerate()
        .map(|(i, (_, semantics, contract))| json!([i + 1, STOP_ORDER, contract, semantics]))
        .collect()
}

/// OVR-19: migrator inputs, not settled production defaults.
pub struct MigrationOptions {
    pub lock_ms: u32,
    pub lock_retries: u32,
}
impl Store {
    /// Deployment must first stop old components and establish that their sessions
    /// cannot write. The bootstrap schema/observer must already exist (D-5).
    pub async fn migrate(&self, options: MigrationOptions) -> Result<()> {
        ensure!(
            options.lock_ms > 0 && options.lock_ms <= self.settings.statement_ms,
            "migration lock timeout must be positive and no greater than statement timeout"
        );
        // STO-13: fail closed even on a no-op invocation. These are the complete
        // deployment login identities, not group roles or the migrator identity.
        let configured = std::env::var("PROVISIOND_APPLICATION_ROLES")
            .context("migrate requires PROVISIOND_APPLICATION_ROLES (comma-separated application login roles)")?;
        let roles: Vec<String> = configured.split(',').map(|r| r.trim().to_owned()).collect();
        ensure!(
            roles.iter().all(|r| !r.is_empty())
                && roles
                    .iter()
                    .collect::<std::collections::BTreeSet<_>>()
                    .len()
                    == roles.len(),
            "migrate requires nonempty, distinct application login roles"
        );
        let mut connected = false;
        let mut lock_attempt = 0;
        let mut reported_meter_quarantines = false;
        loop {
            // Deliberately no pool, acquisition retry or reconnect on failure.
            let stage = if connected {
                "reconnect"
            } else {
                "initial acquisition"
            };
            let session = self.dedicated().await.map_err(|error| {
                anyhow::anyhow!("migrate release schema {SCHEMA_VERSION}/semantics {SEMANTIC_VERSION}: {stage} failed: {}", connection_reason(&error))
            })?;
            connected = true;
            let mut tx = self.begin_dedicated(session).await?;
            let result=async {
                tx.batch(&format!("SET LOCAL lock_timeout={}",options.lock_ms)).await?;
                tx.rows("SELECT pg_advisory_xact_lock($1)",&[&MIGRATION_LOCK]).await?;
                // pg_roles and pg_stat_activity session identities are public;
                // no query text, wait event or privileged statistics is needed.
                let stopped = tx.rows("SELECT r.name, p.rolcanlogin, (SELECT count(*) FROM pg_catalog.pg_stat_activity a WHERE a.usename=r.name) FROM unnest($1::text[]) AS r(name) LEFT JOIN pg_catalog.pg_roles p ON p.rolname=r.name", &[&roles]).await?;
                for row in stopped {
                    let name: String = row.get(0);
                    let login: Option<bool> = row.get(1);
                    let backends: i64 = row.get(2);
                    ensure!(login == Some(false) && backends == 0,
                        "migrate offline prerequisite refused: application role {name}: rolcanlogin={login:?}, remaining backends={backends}; require existing NOLOGIN role and zero backends before DDL");
                }
                tx.batch("CREATE TABLE IF NOT EXISTS provisiond.schema_migrations (version bigint PRIMARY KEY, semantics bigint NOT NULL, completed_at timestamptz NOT NULL DEFAULT transaction_timestamp())").await?;
                let history=tx.rows("SELECT version,semantics FROM provisiond.schema_migrations ORDER BY version",&[]).await?;
                let recorded = history.iter().map(|r| [r.get::<_,i64>(0), r.get::<_,i64>(1)]).collect::<Vec<_>>();
                ensure!(recorded.len()<=MIGRATIONS.len() && recorded.iter().zip(MIGRATIONS.iter().enumerate()).all(|(r,(i,(_,semantics,_)))| *r==[(i+1) as i64,*semantics]),"migrate recorded schema/semantics {recorded:?} unsupported; require exact history prefix, migration input range 0..={SCHEMA_VERSION}, current semantics {SEMANTIC_VERSION}");
                let current = history.len() as i64;
                if current >= FIRST_DECLARED_RELEASE {
                    let declarations = tx.rows("SELECT version,stop_order,contract_step,rollback_floor FROM provisiond.schema_migrations ORDER BY version", &[]).await?;
                    let recorded_declarations = declarations.iter().map(|r| json!([r.get::<_,i64>(0),r.get::<_,String>(1),r.get::<_,bool>(2),r.get::<_,i64>(3)])).collect::<Vec<_>>();
                    ensure!(declared_releases()[..recorded.len()]==recorded_declarations, "migrate recorded schema/semantics {recorded:?}, contract/rollback declarations {recorded_declarations:?} unsupported; require exact declarations for schema range 0..={SCHEMA_VERSION}");
                }
                // LDG-72: a previous invocation can lose its COMMIT reply after
                // 0003 lands. Report the retained records before applying later DDL.
                if current >= 3 && !reported_meter_quarantines {
                    crate::alarm::alarm_meter_quarantines("migrate", super::quarantine::meter_quarantines(&mut tx).await?);
                    reported_meter_quarantines = true;
                }
                if current == SCHEMA_VERSION {
                    return Ok(None);
                }
                // STO-12: one complete migration program and its history row per
                // acknowledged transaction, including on a fresh database.
                let version=current+1;
                let (sql,semantics,contract) = MIGRATIONS[current as usize];
                tx.batch(sql).await?;
                // LDG-72: only migration 0003 runs the meter audit.
                let quarantines = if version == 3 {
                    super::quarantine::meter_quarantines(&mut tx).await?
                } else {
                    Vec::new()
                };
                if super::test_defect("migration_failure") {tx.batch("SELECT 1/0 /* interrupted migration fixture */").await?;}
                if version >= FIRST_DECLARED_RELEASE {
                    tx.rows("INSERT INTO provisiond.schema_migrations(version,semantics,stop_order,contract_step,rollback_floor) VALUES($1,$2,$3,$4,$2) RETURNING version", &[&version,&semantics,&STOP_ORDER,&contract]).await?;
                } else {
                    tx.rows("INSERT INTO provisiond.schema_migrations(version,semantics) VALUES($1,$2) RETURNING version",&[&version,&semantics]).await?;
                }
                anyhow::Ok(Some((version, semantics, quarantines)))
            }.await;
            match result {
                Ok(None) => {
                    tx.rollback().await?;
                    return Ok(());
                }
                Ok(Some((version, semantics, quarantines))) => {
                    let outcome = self.commit(tx)?.wait().await?;
                    ensure!(
                        outcome == CommitOutcome::Acknowledged,
                        "migrate release {SCHEMA_VERSION}: completion uncertain or rejected: {outcome:?}; inspect history on next invocation"
                    );
                    if version == 3 {
                        crate::alarm::alarm_meter_quarantines("migrate", quarantines);
                        reported_meter_quarantines = true;
                    }
                    (self.trace)(
                        json!({"event":"migration_acknowledged","version":version,"semantics":semantics}),
                    );
                    if version == SCHEMA_VERSION {
                        return Ok(());
                    }
                    lock_attempt = 0;
                }
                Err(error) => {
                    let lock_timeout = error
                        .downcast_ref::<tokio_postgres::Error>()
                        .and_then(|e| e.code())
                        .is_some_and(|c| c.code() == "55P03");
                    drop(tx);
                    if !lock_timeout || lock_attempt == options.lock_retries {
                        return Err(error).with_context(|| format!("migrate release {SCHEMA_VERSION}/{SEMANTIC_VERSION} SQL/DDL failure ({stage}): inspect history; no connection retry"));
                    }
                    lock_attempt += 1;
                    (self.trace)(
                        json!({"event":"migration_lock_retry","attempt":lock_attempt,"limit":options.lock_retries}),
                    );
                }
            }
        }
    }

    /// STO-13: called before an API listener, engine lifetime lock or recovery write.
    pub async fn compatible_schema(&self) -> Result<()> {
        self.compatible_schema_for("component").await
    }
    pub async fn compatible_schema_for(&self, binary: &str) -> Result<()> {
        let session = self.read_session().await?;
        // STO-13: exercise an older binary's exact range through the serving startup check.
        let (min, max, contract_steps) = if super::test_defect("schema_15") {
            (15, 15, "1..=5, 9..=11 and 14..=15")
        } else {
            (
                MIN_SCHEMA_VERSION,
                SCHEMA_VERSION,
                "1..=5, 9..=11, 14..=16, 18, 20 and 24",
            )
        };
        let migrations = &MIGRATIONS[..max as usize];
        let supported = format!(
            "{binary} supports schema range {min}..={max}, shared-row semantics {SEMANTIC_VERSION}, contract steps {contract_steps}, and rollback floor 5"
        );
        ensure!(
            session
                .scalar("SELECT to_regclass('provisiond.schema_migrations') IS NOT NULL")
                .await?
                == "t",
            "{binary}: recorded schema/semantics missing; {supported}"
        );
        let recorded = session.scalar("SELECT COALESCE(json_agg(json_build_array(version,semantics) ORDER BY version)::text,'[]') FROM provisiond.schema_migrations").await?;
        let expected = json!(
            migrations
                .iter()
                .enumerate()
                .map(|(i, (_, semantics, _))| [i as i64 + 1, *semantics])
                .collect::<Vec<_>>()
        );
        ensure!(
            serde_json::from_str::<serde_json::Value>(&recorded)? == expected,
            "{binary}: recorded schema/semantics {recorded}; {supported}"
        );
        let declarations = session.scalar("SELECT json_agg(json_build_array(version,stop_order,contract_step,rollback_floor) ORDER BY version)::text FROM provisiond.schema_migrations").await
            .with_context(|| format!("{binary}: recorded schema/semantics {recorded}, unreadable contract/rollback declarations; {supported}"))?;
        ensure!(
            serde_json::from_str::<Vec<serde_json::Value>>(&declarations)?
                == declared_releases()[..migrations.len()],
            "{binary}: recorded schema/semantics {recorded}, contract/rollback declarations {declarations}; {supported}"
        );
        (self.trace)(
            json!({"event":"schema_compatible","binary":binary,"version":max,"semantics":SEMANTIC_VERSION,"supported_min":min,"supported_max":max}),
        );
        Ok(())
    }
}

/// STO-13: keep the database's reason verbatim and include SQLSTATE, without
/// formatting a connection configuration (which can contain credentials).
fn connection_reason(error: &anyhow::Error) -> String {
    if let Some(db) = error
        .downcast_ref::<tokio_postgres::Error>()
        .and_then(|e| e.as_db_error())
    {
        format!("SQLSTATE {}: {}", db.code().code(), db.message())
    } else {
        format!("{error:#}")
    }
}
