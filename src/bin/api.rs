//! STO-13: schema compatibility precedes the explicit local HTTP service.
//! OVR-9/10b, D-131: the customer and operator surface is compiled here and nowhere else, so the
//! library, with its engine and its provider drivers, cannot name it or the credentials it holds.
#[path = "../api/mod.rs"]
mod api;
use provisiond::{
    address, engine, entry, environment, http, ledger, local, pricing,
    store::{self, Process},
    terms, wire,
};
use std::{sync::Arc, time::Duration};
#[tokio::main]
async fn main() {
    let mut arguments = std::env::args().skip(1);
    if arguments.next().as_deref() == Some("--test-alarm") {
        if let Err(error) = api::raise_test_alarm(arguments.next()) {
            eprintln!("provisiond api: {error:#}");
            std::process::exit(1);
        }
        return;
    }
    // D-119: one trace writer thread prints every event this process traces.
    let printer = entry::event_printer().unwrap_or_else(|error| {
        eprintln!("provisiond api: {error:#}");
        std::process::exit(1);
    });
    let mut process = Process::new(printer);
    let trace = process.trace();
    let result = async {
        let store = entry::local_api_store(process.clone(), trace.clone())?;
        provisiond_guard_ffi::ensure_started()?;
        store.compatible_schema_for("api").await?;
        if std::env::args().any(|a| a == "--check-schema") {
            Ok(())
        } else {
            store::quarantine::report_meter_quarantines(&store, "api").await?;
            api::serve(store, trace).await
        }
    }
    .await;
    if let Err(error) = &result {
        provisiond::alarm::alarm(
            "api",
            &format!("api unavailable after fatal startup or service failure: {error:#}"),
            0,
        );
        eprintln!("provisiond api: {error:#}");
    }
    // STO-7: if an owner remains, exit without unwinding its live work. Never
    // turn an ordinary service failure into an ownership-assertion panic.
    if Arc::strong_count(&process) > 1 {
        eprintln!("provisiond api: store owners remain at shutdown; process must exit");
        process.exit(1);
    }
    let owner = Arc::get_mut(&mut process).expect("sole process owner");
    let shutdown = owner.shutdown(Duration::from_secs(1)).await;
    if let Err(error) = &shutdown {
        eprintln!("provisiond api: {error:#}");
    }
    if result.is_err() || shutdown.is_err() {
        process.exit(1);
    }
}
