//! OPS-15/47/50, STO-13: supported-schema startup and lifetime lock monitor.
use provisiond::{
    alarm,
    engine::{Engine, ListingRefresh, ListingSchedule, RateFeed},
    entry,
    http::status,
    store::{Process, startup_milliseconds},
};
use std::{sync::Arc, time::Duration};
#[tokio::main]
async fn main() {
    let mut arguments = std::env::args().skip(1);
    let asked = match arguments.next().as_deref() {
        Some("--watch-rates") => Some(watch_rates(arguments.next()).await),
        Some("--check-provider") => Some(check_provider(arguments.next()).await),
        _ => None,
    };
    if let Some(answer) = asked {
        if let Err(error) = answer {
            eprintln!("provisiond engine: {error:#}");
            std::process::exit(1);
        }
        return;
    }
    // D-119: one trace writer thread prints every event this process traces.
    let printer = entry::event_printer().unwrap_or_else(|error| {
        eprintln!("provisiond engine: {error:#}");
        std::process::exit(1);
    });
    let mut process = Process::new(printer);
    let trace = process.trace();
    let result = async {
        let store = entry::local_engine_store(process.clone(), trace.clone())?;
        if std::env::args().any(|a| a == "--check-schema") {
            provisiond_guard_ffi::ensure_started()?;
            return store.compatible_schema_for("engine").await;
        }
        let wait = startup_milliseconds(&std::env::var("PROVISIOND_STARTUP_WAIT_MS")?)?;
        // OVR-19, OPS-51 (D-94): the profile's offer-listing refresh interval is validated with
        // the rest of the profile before the startup lock, the generation advance or any claim.
        let settings = provisiond::engine::local_engine_settings()?;
        // D-193: reachable from here on, so the wait for the startup lock is no restart.
        let listener = status::listen().await?;
        tokio::spawn(status::serve(listener, || async { status::engine_page() }));
        provisiond_guard_ffi::ensure_started()?;
        entry::continue_pre_lock(&store, trace).await?;
        let engine = Engine::start(
            store,
            process.clone(),
            wait,
            Duration::from_secs(2),
            Duration::from_secs(1),
        )
        .await?;
        let dispatcher = Arc::new(provisiond::engine::Dispatcher::load(&engine).await?);
        settings.rates.covers(&dispatcher)?;
        // OPS-47/STO-7: observe independently of a dispatch's possibly indefinite
        // claim COMMIT. Keep both futures alive until whole-process exit: neither
        // a pending claim receipt nor its sent transaction is a shutdown lever.
        let dispatch = dispatch(engine.clone(), dispatcher.clone());
        let deadlines = release_dedicated_deadlines(engine.clone(), dispatcher.clone());
        let resolution = resolve_operations(
            engine.clone(),
            dispatcher.clone(),
            settings.check_holdings,
            settings.check_age_seconds,
        );
        let cancellations = route_cancellations(engine.clone(), settings.rederivation);
        let graces = keep_graces(
            engine.clone(),
            dispatcher.clone(),
            settings.check_age_seconds,
        );
        let sweeps = sweep_accounts(engine.clone(), dispatcher.clone(), settings.account_sweep);
        let installations = install_dedicated(engine.clone(), dispatcher.clone());
        let listings = refresh_listings(engine.clone(), dispatcher, settings.listings);
        let meter = meter_machines(engine.clone());
        let rates = read_rates(engine.clone(), settings.rates);
        let observation = observe(engine.clone());
        let controls = test_stops(engine);
        tokio::pin!(
            dispatch,
            observation,
            controls,
            resolution,
            deadlines,
            cancellations,
            graces,
            sweeps,
            installations,
            listings,
            meter,
            rates
        );
        let stopped = tokio::select! {
            result = &mut dispatch => result,
            result = &mut observation => result,
            result = &mut controls => result,
            result = &mut resolution => result,
            result = &mut deadlines => result,
            result = &mut cancellations => result,
            result = &mut graces => result,
            result = &mut sweeps => result,
            result = &mut installations => result,
            result = &mut listings => result,
            result = &mut meter => result,
            result = &mut rates => result,
        };
        eprintln!("provisiond engine loop stopped: {stopped:?}");
        alarm::alarm("engine", &format!("Engine stopped; database failure or ownership loss requires bounded supervisor recovery: {stopped:?}"), 0);
        // Observe completion/failure of either required path. The lock observer
        // has already applied the original OPS-21 record bounds/exits. Exit
        // before either pinned future or any process-owned work can be dropped.
        process.exit(1)
    }
    .await;
    if let Err(error) = &result {
        alarm::alarm(
            "engine",
            &format!("engine unavailable after fatal startup or service failure: {error:#}"),
            0,
        );
        eprintln!("provisiond engine: {error:#}");
    }
    // An uncertain sent transaction is never released merely to keep this process
    // alive. Whole-process exit is the bounded stop's final ownership boundary.
    if process_refcount(&process) > 1 {
        process.exit(1);
    }
    let shutdown = Arc::get_mut(&mut process)
        .expect("store released")
        .shutdown(Duration::from_secs(1))
        .await;
    if result.is_err() || shutdown.is_err() {
        process.exit(1);
    }
}
/// LDG-58/60: show what the configured rate sources answer, for a stated number of seconds. It opens no
/// store and starts no engine; of the parameters file it uses the block `rates` alone.
async fn watch_rates(seconds: Option<String>) -> anyhow::Result<()> {
    use anyhow::Context;
    let seconds = seconds.and_then(|text| text.parse().ok());
    let length = Duration::from_secs(seconds.context("usage: --watch-rates SECONDS")?);
    let parameters = provisiond::local::Parameters::load()?;
    let settings = provisiond::ledger::rates::Settings::new(parameters.value["rates"].clone())?;
    let show = |line| println!("{line}");
    RateFeed::new(settings)?.watch_rates(length, show).await
}
/// D-205: read one account at its provider and print what it would sell. The account's descriptor comes from standard
/// input. It opens no store, starts no engine and changes nothing.
async fn check_provider(account: Option<String>) -> anyhow::Result<()> {
    use anyhow::Context;
    let account = account.context("usage: --check-provider ACCOUNT < descriptor.json")?;
    let descriptor = std::io::read_to_string(std::io::stdin())?;
    let descriptor = serde_json::from_str(&descriptor).context("the descriptor is not JSON")?;
    let lines = provisiond::engine::check_provider(&account, &descriptor).await?;
    lines.iter().for_each(|line| println!("{line}"));
    let marked = lines
        .last()
        .is_some_and(|line| line["project_marked"] == true);
    anyhow::ensure!(
        marked,
        "the token's project has no key with the name in project_marker"
    );
    Ok(())
}
/// OPS-27/33: the resolution sweep. Like every loop here, an error ends the engine through the lock
/// observation, while the other loops stay polled.
async fn resolve_operations(
    engine: Arc<Engine>,
    dispatcher: Arc<provisiond::engine::Dispatcher>,
    check_holdings: bool,
    check_age_seconds: i64,
) -> anyhow::Result<()> {
    loop {
        let result = async {
            engine.reconcile_operations(&dispatcher).await?;
            // After this pass's evidence is retained, alarm each new disagreement once.
            engine
                .reconciliation_alarms(check_holdings, check_age_seconds)
                .await
        }
        .await;
        if let Err(error) = result {
            engine.observe_lock().await?;
            return Err(error);
        }
        status::round_completed();
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}
/// LDG-13/16/64, PRV-13e: the cancellations, in a loop that waits for no provider: a slow reply to a
/// resolution read delays none of them.
async fn route_cancellations(engine: Arc<Engine>, rederivation: Duration) -> anyhow::Result<()> {
    loop {
        let result = async {
            // PRV-13e: the dates follow the rate before the sweep reads them.
            engine.rederive_runways(rederivation).await?;
            engine.route_cancellations().await
        }
        .await;
        if let Err(error) = result {
            engine.observe_lock().await?;
            return Err(error);
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}
/// D-181: the runway graces, in a loop of their own: a slow provider delays no cancellation.
async fn keep_graces(
    engine: Arc<Engine>,
    dispatcher: Arc<provisiond::engine::Dispatcher>,
    check_age_seconds: i64,
) -> anyhow::Result<()> {
    loop {
        let seconds = match engine.keep_graces(&dispatcher, check_age_seconds).await {
            Ok(open) => {
                if open {
                    1
                } else {
                    5
                }
            }
            Err(error) => {
                engine.observe_lock().await?;
                return Err(error);
            }
        };
        tokio::time::sleep(Duration::from_secs(seconds)).await;
    }
}
/// OPS-32, LDG-74: every account's passes, each account on its own schedule, so that one provider's
/// slow reply delays no other account. OPS-15: after a start all of them begin at once.
async fn sweep_accounts(
    engine: Arc<Engine>,
    dispatcher: Arc<provisiond::engine::Dispatcher>,
    interval: Duration,
) -> anyhow::Result<()> {
    let sweeps = dispatcher.accounts().map(|account| {
        let (engine, dispatcher) = (&engine, &dispatcher);
        async move {
            loop {
                if let Err(error) = engine.sweep_account(dispatcher, account).await {
                    engine.observe_lock().await?;
                    return Err::<(), anyhow::Error>(error);
                }
                tokio::time::sleep(interval).await;
            }
        }
    });
    futures_util::future::try_join_all(sweeps).await?;
    // Reached only with no account to sweep. OPS-15: then no pass is left to end before the summary.
    if let Err(error) = engine.startup_summary().await {
        engine.observe_lock().await?;
        return Err(error);
    }
    std::future::pending().await
}
/// OPS-53: the database's ready-by release must advance while provider calls wait.
async fn release_dedicated_deadlines(
    engine: Arc<Engine>,
    dispatcher: Arc<provisiond::engine::Dispatcher>,
) -> anyhow::Result<()> {
    loop {
        if let Err(error) = engine.release_dedicated_deadlines(&dispatcher).await {
            engine.observe_lock().await?;
            return Err(error);
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}
/// OPS-52: one installation loop per provider account independent of its reads.
async fn install_dedicated(
    engine: Arc<Engine>,
    dispatcher: Arc<provisiond::engine::Dispatcher>,
) -> anyhow::Result<()> {
    let passes = dispatcher
        .accounts()
        .flat_map(|account| ["installing", "restarting", "cancelling"].map(|step| (account, step)));
    futures_util::future::try_join_all(passes.map(|(account, step)| {
        let (engine, dispatcher) = (&engine, &dispatcher);
        async move {
            loop {
                if let Err(error) = engine
                    .reconcile_installation(dispatcher, account, step)
                    .await
                {
                    engine.observe_lock().await?;
                    return Err::<(), anyhow::Error>(error);
                }
                tokio::time::sleep(Duration::from_secs(1)).await;
            }
        }
    }))
    .await?;
    std::future::pending().await
}
/// OPS-51 (D-94): the offer-listing refresh pass. Its first tick runs as soon as the engine has
/// started, so an account with no stored listing is read at once; after that each account is
/// read half an interval after its previous read was dispatched. Like the reconciliation loops, an
/// error ends the engine through the same lock observation and exit.
async fn refresh_listings(
    engine: Arc<Engine>,
    dispatcher: Arc<provisiond::engine::Dispatcher>,
    refresh: ListingRefresh,
) -> anyhow::Result<()> {
    let mut schedule = ListingSchedule::new(refresh);
    loop {
        if let Err(error) = engine.refresh_listings(&dispatcher, &mut schedule).await {
            engine.observe_lock().await?;
            return Err(error);
        }
        tokio::time::sleep(schedule.wait(std::time::Instant::now())).await;
    }
}
/// LDG-37: the periodic meter, on its own schedule beside the other loops.
async fn meter_machines(engine: Arc<Engine>) -> anyhow::Result<()> {
    loop {
        match engine.meter_machines().await {
            Ok(wait) => tokio::time::sleep(wait).await,
            Err(error) => {
                engine.observe_lock().await?;
                return Err(error);
            }
        }
    }
}
/// LDG-58: the periodic rate pass, on its own schedule beside the other loops.
async fn read_rates(engine: Arc<Engine>, feed: RateFeed) -> anyhow::Result<()> {
    let result = engine.read_rates(&feed).await;
    engine.observe_lock().await?;
    result
}
// OPS-21: opt-in fixture requests use the executable's real record arbitration.
// Default builds cannot request stops through files or environment variables.
async fn test_stops(engine: Arc<Engine>) -> anyhow::Result<()> {
    #[cfg(feature = "store-test-hooks")]
    if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
        let root = std::path::Path::new(&root);
        let request = root.join("stop-operation");
        loop {
            if request.exists() {
                let id = std::fs::read_to_string(&request)?;
                std::fs::remove_file(&request)?;
                println!(
                    "{}",
                    serde_json::json!({"event":"test_stop_requested","operation":id})
                );
                engine.record_stop(&id)?;
                println!(
                    "{}",
                    serde_json::json!({"event":"test_record_snapshot","operation":id,"record":engine.test_record(&id)})
                );
                tokio::select! {
                    result = engine.wait_records() => {result?; anyhow::bail!("fixture stop recorded");},
                    _ = async {
                        loop {
                            let snapshot = root.join("snapshot-record");
                            if snapshot.exists() {
                                std::fs::remove_file(&snapshot).expect("fixture snapshot request");
                                println!("{}", serde_json::json!({"event":"test_record_snapshot","operation":id,"record":engine.test_record(&id)}));
                            }
                            if root.join("later-stop").exists() {break;}
                            tokio::time::sleep(Duration::from_millis(2)).await;
                        }
                    } => {
                        let result = engine.record_stop(&id);
                        println!("{}", serde_json::json!({"event":"test_later_stop_arbitrated","operation":id,"record":engine.test_record(&id),"fatal":engine.is_fatal(),"error":result.as_ref().err().map(|e|format!("{e:#}"))}));
                        result?;
                    }
                }
            }
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    }
    let _ = engine;
    std::future::pending().await
}
async fn dispatch(
    engine: Arc<Engine>,
    dispatcher: Arc<provisiond::engine::Dispatcher>,
) -> anyhow::Result<()> {
    loop {
        #[cfg(feature = "store-test-hooks")]
        if let Ok(root) = std::env::var("PROVISIOND_TEST_CONTROL") {
            let hold = std::path::Path::new(&root).join("hold-dispatch");
            if hold.exists() {
                println!("{}", serde_json::json!({"event":"test_dispatch_paused"}));
                while hold.exists() {
                    tokio::time::sleep(Duration::from_millis(2)).await;
                }
            }
        }
        if let Err(error) = engine.dispatch_next(&dispatcher).await {
            // OPS-47: a pre-loss claim may finish during fan-out. Its next
            // new-work refusal must join the ongoing record drain, not win the
            // outer select and bypass it. Both paths remain polled while this
            // serialized observation waits; fatal engine errors still exit.
            engine.observe_lock().await?;
            return Err(error);
        }
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}
async fn observe(engine: Arc<Engine>) -> anyhow::Result<()> {
    loop {
        engine.observe_lock().await?;
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}
fn process_refcount(process: &Arc<Process>) -> usize {
    Arc::strong_count(process)
}
