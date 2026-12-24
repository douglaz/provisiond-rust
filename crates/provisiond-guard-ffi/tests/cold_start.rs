//! A cold owner start must not block the Tokio worker that asks for it. This is its own test
//! binary, with one test, so the process-wide owner is still unstarted when the test begins.
#![cfg(feature = "test-controls")]

use provisiond_guard_ffi::{BigNat, MeterStepRequest, meter_step_async, owner_started};
use std::sync::mpsc;

#[test]
fn cold_async_call_leaves_its_worker_to_sibling_tasks() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .max_blocking_threads(1)
        .build()
        .expect("current-thread runtime");
    runtime.block_on(async {
        assert!(
            !owner_started(),
            "this process must begin with a cold owner"
        );
        // The only blocking thread is held until the sibling lets it go, so a start that waits off
        // the worker cannot finish first. A start on the worker would, before the sibling runs.
        let (release, held) = mpsc::channel::<()>();
        let holder = tokio::task::spawn_blocking(move || held.recv());
        let call = tokio::spawn(async {
            meter_step_async(&MeterStepRequest {
                exact_num: BigNat::from_u64(5),
                exact_den: BigNat::from_u64(2),
                credit_num: BigNat::zero(),
                credit_den: BigNat::from_u64(1),
            })
            .await
        });
        let sibling = tokio::spawn(async move {
            for _ in 0..100 {
                tokio::task::yield_now().await;
            }
            let started = owner_started();
            release.send(()).expect("blocking thread still held");
            started
        });
        assert!(
            !sibling.await.expect("sibling task"),
            "the cold owner started on the worker thread"
        );
        holder.await.expect("holder").expect("released by sibling");
        let reply = call.await.expect("call task").expect("cold meter step");
        assert_eq!(reply.posted_debit, BigNat::from_u64(3));
        assert!(owner_started());
    });
}
