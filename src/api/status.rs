//! OVR-18, D-193: one page with every open alarm of both components, for a reader outside the cluster.
//! It names kinds, counts and times: no customer, address, invoice, balance or token.
use crate::{http::status, store::Store};
use anyhow::{Context, Result};
use chrono::{DateTime, TimeDelta, Utc};
use serde_json::{Value, json};
use std::{path::PathBuf, sync::Arc, time::Duration};

/// A round takes seconds, and minutes when a provider answers slowly.
const ROUND_AGE: TimeDelta = TimeDelta::minutes(5);
/// How much later than its interval a dump may be. The file that the dumps leave states the interval.
const DUMP_GRACE: TimeDelta = TimeDelta::minutes(30);
/// A time that is further ahead than this comes from a clock that was set back, and proves nothing.
const AHEAD: TimeDelta = TimeDelta::minutes(1);
const TEST_ALARM: &str = "PROVISIOND_STATUS_TEST_ALARM";
const KINDS: &str = "SELECT COALESCE(jsonb_agg(jsonb_build_object('kind',kind,'count',n,'oldest',oldest)),'[]')::text
    FROM (SELECT kind,count(*) AS n,min(since) AS oldest FROM (
        SELECT name AS kind,raised_at AS since FROM provisiond.alarm_episodes
        UNION ALL SELECT 'provider_credential_refused',observed_at FROM provisiond.provider_account_status
            WHERE status='credentials_rejected'
        UNION ALL SELECT 'meter_quarantine',a.observed_at FROM provisiond.meter_alerts a
            JOIN provisiond.machines m ON m.id=a.machine_id WHERE m.meter_quarantined
        UNION ALL SELECT 'recovery_incident_open',COALESCE(restore_instant,statement_timestamp()) FROM provisiond.recovery_incidents
            WHERE closed_at IS NULL) held GROUP BY kind) kinds";

struct Settings {
    engine: String,
    dump: PathBuf,
    test_alarm: PathBuf,
}

/// Runs `work` with the page beside it. The page ends with it and holds nothing after it.
pub(super) async fn beside(
    store: Arc<Store>,
    work: impl Future<Output = Result<()>>,
) -> Result<()> {
    let listener = status::listen().await?;
    let settings = match &listener {
        None => None,
        Some(_) => Some(Settings {
            engine: crate::environment::var("PROVISIOND_STATUS_ENGINE")
                .context("missing PROVISIOND_STATUS_ENGINE")?,
            dump: crate::environment::var("PROVISIOND_STATUS_DUMP")
                .context("missing PROVISIOND_STATUS_DUMP")?
                .into(),
            test_alarm: crate::environment::var(TEST_ALARM)
                .with_context(|| format!("missing {TEST_ALARM}"))?
                .into(),
        }),
    };
    let page = || async {
        match &settings {
            Some(settings) => page(&store, settings).await,
            None => Value::Null,
        }
    };
    tokio::select! {
        result = work => result,
        () = status::serve(listener, page) => unreachable!("the page never ends"),
        () = test_alarms(settings.as_ref()) => unreachable!("the test alarm is always watched"),
    }
}

async fn page(store: &Store, settings: &Settings) -> Value {
    let (database, engine) = tokio::join!(store.value(KINDS, &[]), status::peer(&settings.engine));
    let dump = std::fs::read(&settings.dump)
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok());
    merge(
        &provisiond::alarm::open_kinds(),
        database.ok().as_ref(),
        engine.ok().as_ref(),
        dump.as_ref(),
        Utc::now(),
    )
}

fn instant(value: &Value) -> Option<DateTime<Utc>> {
    value.as_str()?.parse().ok()
}

fn merge(
    api: &Value,
    database: Option<&Value>,
    engine: Option<&Value>,
    dump: Option<&Value>,
    now: DateTime<Utc>,
) -> Value {
    let (mut alarms, mut unreadable) = (Vec::new(), Vec::new());
    let mut add = |component: &str, kinds: Option<&Value>| {
        match kinds.and_then(Value::as_array) {
        Some(kinds) => alarms.extend(kinds.iter().map(|a| {
            json!({"component":component,"kind":a["kind"],"count":a["count"],"oldest":a["oldest"]})
        })),
        None => unreadable.push(component.to_owned()),
    }
    };
    add("api", Some(api));
    add("database", database);
    add("engine", engine.map(|page| &page["alarms"]));
    let round = engine.and_then(|page| instant(&page["last_round"]));
    let good = dump.and_then(|dump| instant(&dump["last_good"]));
    let every = dump
        .and_then(|dump| dump["interval_seconds"].as_i64())
        .filter(|seconds| (1..=86_400).contains(seconds))
        .map(TimeDelta::seconds);
    let failed = dump.and_then(|dump| instant(&dump["failed_since"]));
    let mut own = |kind: &str, since: DateTime<Utc>| {
        alarms.push(json!({"component":"api","kind":kind,"count":1,"oldest":since}));
    };
    match round {
        Some(at) if now - at > ROUND_AGE || at - now > AHEAD => own("engine_round_late", at),
        Some(_) => {}
        None => unreadable.push("last_engine_round".into()),
    }
    match good.zip(every) {
        Some((at, every)) if now - at > every + DUMP_GRACE || at - now > AHEAD => {
            own("dump_late", at)
        }
        Some(_) => {}
        None => unreadable.push("last_good_dump".into()),
    }
    if let Some(since) = failed {
        own("dump_failed", since);
    }
    json!({"healthy":alarms.is_empty() && unreadable.is_empty(),"at":now,"alarms":alarms,
        "last_engine_round":round,"last_good_dump":good,"unreadable":unreadable})
}

/// The test alarm goes the way of every other one: a line on standard error, and open until it is over.
async fn test_alarms(settings: Option<&Settings>) {
    let mut open = false;
    loop {
        tokio::time::sleep(Duration::from_secs(1)).await;
        let until = settings
            .and_then(|settings| std::fs::read_to_string(&settings.test_alarm).ok())
            .and_then(|text| text.parse::<DateTime<Utc>>().ok());
        let wanted = until.is_some_and(|until| until > Utc::now());
        if wanted && !open {
            provisiond::alarm::open("test_alarm", "");
            provisiond::alarm::named_alarm(
                "api",
                "test_alarm",
                "test_alarm",
                "an operator tests the way of an alarm to a person; it ends by itself",
                &json!({"until":until}),
            );
        } else if !wanted && open {
            provisiond::alarm::over("test_alarm", "");
        }
        open = wanted;
    }
}

/// `api --test-alarm SECONDS`, beside a running API: raise the test alarm, and let it end.
pub(super) fn raise_test_alarm(seconds: Option<String>) -> Result<()> {
    let seconds = seconds
        .and_then(|text| text.parse().ok())
        .filter(|seconds| (0..=3600).contains(seconds))
        .context("usage: --test-alarm SECONDS, at most 3600")?;
    let path =
        crate::environment::var(TEST_ALARM).with_context(|| format!("missing {TEST_ALARM}"))?;
    let until = Utc::now() + TimeDelta::seconds(seconds);
    std::fs::write(&path, until.to_rfc3339()).with_context(|| path.clone())?;
    println!("{}", json!({"event":"test_alarm_requested","until":until}));
    Ok(())
}

#[test]
fn a_part_that_cannot_be_read_or_is_late_is_never_healthy() {
    let now: DateTime<Utc> = "2027-01-02T12:00:00Z".parse().unwrap();
    let none = json!([]);
    let engine = |at: &str| json!({"alarms":[],"last_round":at});
    let dump = |at: &str| json!({"last_good":at,"failed_since":null,"interval_seconds":3600});
    let round = || Some(engine("2027-01-02T11:59:58Z"));
    let good = || Some(dump("2027-01-02T11:00:00Z"));
    let read = || Some(json!([]));
    let healthy = |database: Option<Value>, engine: Option<Value>, dump: Option<Value>| {
        merge(
            &none,
            database.as_ref(),
            engine.as_ref(),
            dump.as_ref(),
            now,
        )["healthy"]
            == true
    };
    assert!(healthy(read(), round(), good()));
    assert!(!healthy(None, round(), good()));
    assert!(!healthy(read(), None, good()));
    assert!(!healthy(read(), round(), None));
    let no_round = json!({"alarms":[],"last_round":null});
    assert!(!healthy(read(), Some(no_round), good()));
    let late = engine("2027-01-02T11:54:00Z");
    assert!(!healthy(read(), Some(late), good()));
    // The clock was set back since.
    assert!(!healthy(
        read(),
        Some(engine("2027-01-02T13:00:00Z")),
        good()
    ));
    assert!(!healthy(
        read(),
        round(),
        Some(dump("2027-01-02T13:00:00Z"))
    ));
    let old = dump("2027-01-02T10:29:00Z");
    assert!(!healthy(read(), round(), Some(old)));
    let mut failed = dump("2027-01-02T11:00:00Z");
    failed["failed_since"] = json!("2027-01-02T11:30:00Z");
    assert!(!healthy(read(), round(), Some(failed)));
}
