//! STO-12/13: forward-only offline migration from exact supported history prefixes.
use provisiond::{entry, store::Process};
use std::{sync::Arc, time::Duration};
#[tokio::main]
async fn main() {
    // D-119: one trace writer thread prints every event this process traces.
    let mut process = Process::new(Arc::new(|event| println!("{event}")));
    let result = async {
        let store = entry::local_store(process.clone(), process.trace())?;
        entry::migrate(&store).await
    }
    .await;
    if let Err(error) = &result {
        eprintln!("provisiond migrate: {error:#}");
    }
    let shutdown = Arc::get_mut(&mut process)
        .expect("store released")
        .shutdown(Duration::from_secs(1))
        .await;
    if result.is_err() || shutdown.is_err() {
        process.exit(1);
    }
}
