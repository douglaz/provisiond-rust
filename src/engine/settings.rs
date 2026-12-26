//! OVR-19: what the engine's loops run by.
use super::{ListingRefresh, RateFeed};
use crate::ledger::rates::Settings;
use anyhow::{Result, ensure};
use std::time::Duration;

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
        listings: ListingRefresh::from_parameters(&parameters)?,
        account_sweep: interval("account_sweep_seconds")?,
        rederivation: interval("rederivation_seconds")?,
        held_sats: parameters.held_sats(),
        rates: RateFeed::new(Settings::new(parameters.value["rates"].clone())?)?,
    })
}
/// OVR-19: what the engine's loops run by. All of it is read once, before the startup lock.
pub struct EngineSettings {
    pub listings: ListingRefresh,
    pub account_sweep: Duration,
    pub rederivation: Duration,
    pub held_sats: Option<i64>,
    pub rates: RateFeed,
}
