//! Compiled Lean 4 FFI guard for `Provisiond.Meter` (`LDG-38`) and `Provisiond.Runway`
//! (`LDG-16`, `LDG-33`, `OPS-41`, `ADR-0033`), and for the retry decision of `Provisiond.Claim`
//! (`OPS-49`).
//!
//! All `unsafe` C FFI calls are confined to `owner.rs` on a single dedicated OS thread
//! (`"provisiond-lean-owner"`), preserving `unsafe_code = "forbid"` in the root `provisiond`
//! crate.

mod owner;
pub mod wire;

pub use owner::ensure_started;
#[cfg(feature = "test-controls")]
pub use owner::{eval_raw, owner_started, panic_probe};
pub use wire::{
    BigNat, Error, MAX_FRAME_BYTES, MAX_STREAM_COUNT, MeterStepRequest, MeterStepResponse,
    MeterStreamRequest, MeterStreamResponse, PROVISIOND_GUARD_ALLOCATION_FAILED,
    PROVISIOND_GUARD_BOUNDS, PROVISIOND_GUARD_INIT_FAILED, PROVISIOND_GUARD_MALFORMED,
    PROVISIOND_GUARD_OK, PROVISIOND_GUARD_OUTPUT_INVALID, PROVISIOND_GUARD_PANIC_SETTING,
    RetryClass, RetryDecision, RetryRequest, RetryResponse, RunwayDeriveRequest,
    RunwayDeriveResponse,
};

/// Synchronously evaluate one `LDG-38` metering step via Lean (`Provisiond.Meter`).
pub fn meter_step(req: &MeterStepRequest) -> Result<MeterStepResponse, Error> {
    let frame = wire::encode_meter_step(req)?;
    let reply = owner::eval_sync(frame)?;
    wire::decode_meter_step(&reply)
}

/// Asynchronously evaluate one `LDG-38` metering step via Lean without blocking Tokio workers.
pub async fn meter_step_async(req: &MeterStepRequest) -> Result<MeterStepResponse, Error> {
    let frame = wire::encode_meter_step(req)?;
    let reply = owner::eval_async(frame).await?;
    wire::decode_meter_step(&reply)
}

/// Synchronously evaluate `LDG-33` / `LDG-16` / `OPS-41` runway derivation via Lean
/// (`Provisiond.Runway`).
pub fn derive_runway(req: &RunwayDeriveRequest) -> Result<RunwayDeriveResponse, Error> {
    let frame = wire::encode_runway_derive(req)?;
    let reply = owner::eval_sync(frame)?;
    wire::decode_runway_derive(&reply)
}

/// Asynchronously evaluate `LDG-33` / `LDG-16` / `OPS-41` runway derivation via Lean without
/// blocking Tokio workers.
pub async fn derive_runway_async(req: &RunwayDeriveRequest) -> Result<RunwayDeriveResponse, Error> {
    let frame = wire::encode_runway_derive(req)?;
    let reply = owner::eval_async(frame).await?;
    wire::decode_runway_derive(&reply)
}

/// Charge one failed try of a store loop and decide what follows it (`OPS-49`) via Lean
/// (`Provisiond.Claim.retryCharge` and `retryDecision`), without blocking Tokio workers.
pub async fn retry_async(req: &RetryRequest) -> Result<RetryResponse, Error> {
    let reply = owner::eval_async(wire::encode_retry(req)).await?;
    wire::decode_retry(&reply)
}

/// Synchronously evaluate a batch of `LDG-38` metering steps via Lean
/// (`Provisiond.Meter.debits` and `creditAfter`).
pub fn meter_stream(req: &MeterStreamRequest) -> Result<MeterStreamResponse, Error> {
    let frame = wire::encode_meter_stream(req)?;
    let reply = owner::eval_sync(frame)?;
    wire::decode_meter_stream(&reply)
}
