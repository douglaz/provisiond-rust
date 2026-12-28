//! OPS-49: the compiled retry decision of a store loop (`Provisiond.Claim`, D-144).
use anyhow::{Context, Result};
pub(crate) use provisiond_guard_ffi::{RetryClass, RetryDecision};
use provisiond_guard_ffi::{RetryRequest, retry_async};
use std::time::Duration;

/// Charges to `spent` the try, or the pause, that just ended, and decides what follows it. Only the
/// later stop of OPS-21 is `later_stop`.
pub(crate) async fn decide(
    class: RetryClass,
    spent: &mut Duration,
    elapsed: Duration,
    standby: Duration,
    bound: Duration,
    later_stop: bool,
) -> Result<RetryDecision> {
    let us = |time: Duration| u64::try_from(time.as_micros()).context("retry time");
    let answer = retry_async(&RetryRequest {
        class,
        spent_us: us(*spent)?,
        elapsed_us: us(elapsed)?,
        standby_us: us(standby)?,
        bound_us: us(bound)?,
        later_stop,
    })
    .await?;
    *spent = Duration::from_micros(answer.spent_us);
    Ok(answer.decision)
}
