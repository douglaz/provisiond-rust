//! STO-7 (D-119): one trace writer per process. Every event a store, its checks, its message
//! connection and its process report is handed to one OS thread, which alone calls the sink.
//! Handing an event over never blocks, so no check waits for a sink, for the lock a sink takes
//! (stdout's, for the shipped binaries) or for another caller holding it. One queue keeps one
//! process's events in the order they were handed over.
use super::Trace;
use serde_json::Value;
use std::{
    sync::{Arc, OnceLock, mpsc},
    thread,
    time::{Duration, Instant},
};

/// D-119: a process-wide monotonic time in nanoseconds, taken where an operation happens and
/// carried in its event as `at_ns`. Events from one process compare by it, whatever order they
/// are written in.
pub(crate) fn at_ns() -> u64 {
    static ORIGIN: OnceLock<Instant> = OnceLock::new();
    u64::try_from(ORIGIN.get_or_init(Instant::now).elapsed().as_nanos()).unwrap_or(u64::MAX)
}

enum Item {
    Event(Value),
    Flush(Box<dyn FnOnce() + Send>),
}

/// A handle on one writer thread. The thread ends once every handle and trace from it is gone
/// and it has written every event handed to it.
#[derive(Clone)]
pub(crate) struct Writer {
    items: mpsc::Sender<Item>,
    trace: Trace,
}

impl Writer {
    pub(crate) fn new(sink: Trace) -> Self {
        let (items, queue) = mpsc::channel();
        thread::Builder::new()
            .name("store-trace".into())
            .spawn(move || {
                for item in queue {
                    match item {
                        Item::Event(event) => sink(event),
                        Item::Flush(done) => done(),
                    }
                }
            })
            .expect("store trace writer thread");
        let sender = items.clone();
        let trace: Trace = Arc::new(move |event| drop(sender.send(Item::Event(event))));
        Self { items, trace }
    }

    /// The trace that hands events to this writer. Every call returns the same trace.
    pub(crate) fn trace(&self) -> Trace {
        self.trace.clone()
    }

    /// Waits until `deadline` at the latest for the sink to take every event handed over before
    /// this call.
    pub(crate) async fn flush_until(&self, deadline: tokio::time::Instant) -> bool {
        let (done, flushed) = tokio::sync::oneshot::channel();
        self.barrier(move || {
            let _ = done.send(());
        }) && matches!(tokio::time::timeout_at(deadline, flushed).await, Ok(Ok(())))
    }

    /// `flush_until` for a plain thread, with a bound; with none it waits as long as the sink
    /// takes.
    pub(crate) fn flush_blocking(&self, bound: Option<Duration>) -> bool {
        let (done, flushed) = mpsc::sync_channel(1);
        self.barrier(move || {
            let _ = done.send(());
        }) && match bound {
            Some(bound) => flushed.recv_timeout(bound).is_ok(),
            None => flushed.recv().is_ok(),
        }
    }

    /// `flush_blocking` for several writers under one bound. Every barrier is queued before
    /// any wait, so one stalled sink does not keep the others from being waited for.
    pub(crate) fn flush_all_blocking(writers: &[Writer], bound: Duration) -> bool {
        let until = Instant::now() + bound;
        let waits: Vec<_> = writers
            .iter()
            .map(|writer| {
                let (done, flushed) = mpsc::sync_channel(1);
                writer
                    .barrier(move || {
                        let _ = done.send(());
                    })
                    .then_some(flushed)
            })
            .collect();
        waits.into_iter().fold(true, |all, wait| {
            let left = until.saturating_duration_since(Instant::now());
            wait.is_some_and(|flushed| flushed.recv_timeout(left).is_ok()) && all
        })
    }

    /// Queues `done` behind every event handed over so far.
    fn barrier(&self, done: impl FnOnce() + Send + 'static) -> bool {
        self.items.send(Item::Flush(Box::new(done))).is_ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::{sync::Mutex, time::Instant};

    #[test]
    fn events_reach_the_sink_in_order_and_a_flush_waits_for_them() {
        let log = Arc::new(Mutex::new(Vec::new()));
        let seen = log.clone();
        let writer = Writer::new(Arc::new(move |event| {
            std::thread::sleep(Duration::from_millis(1));
            seen.lock().unwrap().push(event);
        }));
        let trace = writer.trace();
        assert!(Arc::ptr_eq(&trace, &writer.trace()));
        for n in 0..50 {
            trace(json!({ "n": n }));
        }
        assert!(writer.flush_blocking(Some(Duration::from_secs(5))));
        let log = log.lock().unwrap().clone();
        assert_eq!(log, (0..50).map(|n| json!({ "n": n })).collect::<Vec<_>>());
    }

    /// `Process::exit`'s flush: one bound for every writer, not one each.
    #[test]
    fn a_flush_of_several_writers_shares_one_bound() {
        let writers: Vec<_> = (0..2)
            .map(|_| Writer::new(Arc::new(|_| std::thread::sleep(Duration::from_secs(1)))))
            .collect();
        for writer in &writers {
            writer.trace()(json!({}));
        }
        let flushing = Instant::now();
        assert!(!Writer::flush_all_blocking(
            &writers,
            Duration::from_millis(200)
        ));
        let took = flushing.elapsed();
        assert!(took < Duration::from_millis(350), "{took:?}");
    }

    #[test]
    fn a_flush_gives_up_at_its_bound_on_a_stalled_sink() {
        let writer = Writer::new(Arc::new(|_| std::thread::sleep(Duration::from_secs(1))));
        let trace = writer.trace();
        let handing = Instant::now();
        trace(json!({}));
        trace(json!({}));
        assert!(handing.elapsed() < Duration::from_millis(50));
        let flushing = Instant::now();
        assert!(!writer.flush_blocking(Some(Duration::from_millis(100))));
        let took = flushing.elapsed();
        assert!(took < Duration::from_millis(250), "{took:?}");
    }
}
