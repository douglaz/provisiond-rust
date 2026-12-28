//! OPS-49: what a store loop does after a try that failed. The compiled `Provisiond.Claim` charges
//! the try and decides (D-144); nothing here compares the time spent with the bound.
use super::{Engine, subjects};
use crate::retry::{RetryClass, RetryDecision, decide};
use crate::store::{CommitOutcome, Component, FatalEngine};
use anyhow::Result;
use serde_json::{Value, json};
use std::{
    sync::atomic::Ordering,
    time::{Duration, Instant},
};

const PAUSE: Duration = Duration::from_millis(10);

/// The class of a COMMIT that was not acknowledged. `None` is a constraint, for which OPS-49 has
/// no answer unless an earlier try committed: it goes back to the caller.
pub(super) fn commit_class(outcome: &CommitOutcome) -> Option<RetryClass> {
    match outcome {
        CommitOutcome::Unresolved { .. } => Some(RetryClass::LostReply),
        CommitOutcome::Rejected { reason } if reason.contains("40001") => {
            Some(RetryClass::Serialization)
        }
        CommitOutcome::Rejected { reason } if reason.contains("23") => None,
        _ => Some(RetryClass::StoreError),
    }
}

/// The class of an error met before the COMMIT. `None` is an error that the store did not cause:
/// data that it refused, or one of our own.
pub(super) fn error_class(error: &anyhow::Error) -> Option<RetryClass> {
    if crate::store::sqlstate(error) == Some("40001") {
        Some(RetryClass::Serialization)
    } else {
        subjects::store_fault(error).then_some(RetryClass::StoreError)
    }
}

/// The failed tries of one loop.
pub(super) struct Tries<'a> {
    engine: &'a Engine,
    component: &'a Component,
    exhausted: &'static str,
    /// Where a test may hold this loop before it repeats.
    pub(super) boundary: &'static str,
    spent: Duration,
    /// STO-55: the last refusal, for the journal of an engine that exits.
    pub(super) error: Option<anyhow::Error>,
}

impl<'a> Tries<'a> {
    pub(super) fn new(
        engine: &'a Engine,
        component: &'a Component,
        exhausted: &'static str,
    ) -> Self {
        Self {
            engine,
            component,
            exhausted,
            boundary: "store_retry",
            spent: Duration::ZERO,
            error: None,
        }
    }
    pub(super) fn spent_ms(&self) -> u128 {
        self.spent.as_millis()
    }
    fn trace(&self, mut event: Value, serialization: bool) {
        event["spent_ms"] = json!(self.spent_ms());
        event["serialization"] = json!(serialization);
        self.component.trace(event);
    }

    /// Returns when the next try may start. `stopped` is asked again after the pause.
    pub(super) async fn next(
        &mut self,
        class: RetryClass,
        elapsed: Duration,
        standby: Duration,
        event: Value,
        stopped: impl Fn() -> Result<()> + Send + Sync,
    ) -> Result<()> {
        let mut decision = self.decide(class, elapsed, standby).await?;
        if matches!(
            decision,
            RetryDecision::RepeatNow | RetryDecision::RepeatAfterPause
        ) {
            self.trace(event, class == RetryClass::Serialization);
            self.engine.test_boundary(self.boundary).await;
        }
        if decision == RetryDecision::RepeatAfterPause {
            let pause = Instant::now();
            tokio::time::sleep(PAUSE).await;
            stopped()?;
            decision = self.decide(class, pause.elapsed(), Duration::ZERO).await?;
        }
        match decision {
            RetryDecision::RepeatNow | RetryDecision::RepeatAfterPause => Ok(()),
            // `later_stop` has already said why.
            _ if self.engine.later_stopped.load(Ordering::Acquire) => {
                Err(FatalEngine("later stop: exit without repeating pending records").into())
            }
            _ if class == RetryClass::LostClaimReply => self
                .engine
                .fatal("claim acknowledgment lost; no blind claim retry"),
            _ => self
                .engine
                .fatal_with_error(self.exhausted, self.error.as_ref()),
        }
    }

    /// Outside OPS-49, which knows only store errors: a repeat after an error of our own. The
    /// caller counts these.
    pub(super) async fn repeat_own(&mut self, started: Instant, event: Value) {
        self.trace(event, false);
        tokio::time::sleep(PAUSE).await;
        self.spent += started.elapsed();
    }

    async fn decide(
        &mut self,
        class: RetryClass,
        elapsed: Duration,
        standby: Duration,
    ) -> Result<RetryDecision> {
        let (bound, later) = (
            self.engine.retry_bound,
            self.engine.later_stopped.load(Ordering::Acquire),
        );
        let decided = decide(class, &mut self.spent, elapsed, standby, bound, later).await;
        // As for the meter: without the compiled rule the engine cannot go on.
        let decision = match decided {
            Ok(decision) => decision,
            Err(error) => {
                return self
                    .engine
                    .fatal_with_error("compiled retry decision failed", Some(&error));
            }
        };
        self.component
            .trace(json!({"event":"retry_decided","class":format!("{class:?}"),
            "decision":format!("{decision:?}"),"spent_ms":self.spent_ms()}));
        Ok(decision)
    }
}
