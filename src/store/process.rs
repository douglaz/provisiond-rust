//! STO-7: connection drivers have an explicitly retained process lifetime.
use super::{Trace, trace::Writer};
use futures_util::{StreamExt, stream::FuturesUnordered};
use std::{
    future::Future,
    pin::Pin,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::Duration,
};
use tokio::sync::mpsc;

type Work = Pin<Box<dyn Future<Output = ()> + Send>>;
enum Job {
    Work(Work),
    Stop,
}

/// A process must retain this owner and explicitly drain it, or exit the process.
/// Dropping it with a live supervisor aborts rather than silently abandoning work.
pub struct Process {
    sender: mpsc::UnboundedSender<Job>,
    thread: Option<thread::JoinHandle<()>>,
    done: Arc<AtomicBool>,
    pub(crate) accepting: Arc<AtomicBool>,
    writer: Writer,
    /// The writers of stores given a sink of their own, which the stop and the exit also wait
    /// for (D-119).
    store_writers: Mutex<Vec<Writer>>,
}

/// How long `exit` lets the trace writer take the events already handed to it.
const EXIT_FLUSH_BOUND: Duration = Duration::from_millis(500);

/// Abort before unwinding can discard any other supervised owner/checkout.
pub(super) struct AbortOnPanic;
impl Drop for AbortOnPanic {
    fn drop(&mut self) {
        if thread::panicking() {
            std::process::abort();
        }
    }
}

impl Process {
    /// `sink` receives every event traced through `trace()`, on the process's one trace writer
    /// thread and never on a caller's thread (D-119).
    pub fn new(sink: Trace) -> Arc<Self> {
        let writer = Writer::new(sink);
        let trace = writer.trace();
        let (sender, mut receiver) = mpsc::unbounded_channel();
        let done = Arc::new(AtomicBool::new(false));
        let finished = done.clone();
        let handle = thread::Builder::new()
            .name("store-process".into())
            .spawn(move || {
                let _abort = AbortOnPanic;
                let runtime = tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .expect("store runtime");
                runtime.block_on(async move {
                    let mut tasks = FuturesUnordered::<Work>::new();
                    let _abort = AbortOnPanic;
                    let mut stopping = false;
                    loop {
                        if stopping && tasks.is_empty() {
                            break;
                        }
                        tokio::select! {
                            job = receiver.recv(), if !stopping => match job {
                                Some(Job::Work(work)) => tasks.push(work),
                                Some(Job::Stop) | None => { stopping = true; receiver.close(); }
                            },
                            Some(()) = tasks.next(), if !tasks.is_empty() => {}
                        }
                    }
                    trace(serde_json::json!({"event":"supervisor_drained"}));
                });
                finished.store(true, Ordering::Release);
            })
            .expect("store supervisor thread");
        Arc::new(Self {
            sender,
            thread: Some(handle),
            done,
            accepting: Arc::new(AtomicBool::new(true)),
            writer,
            store_writers: Mutex::default(),
        })
    }

    /// The process's trace: it hands each event to the trace writer and never blocks. A store
    /// given this trace shares the writer, so one process's events keep one order (D-119).
    pub fn trace(&self) -> Trace {
        self.writer.trace()
    }

    pub(super) fn writer(&self) -> &Writer {
        &self.writer
    }

    /// Adds the writer of a store given a sink of its own, so the stop and the exit wait for it.
    pub(super) fn register(&self, writer: Writer) {
        self.writers().push(writer);
    }

    fn writers(&self) -> std::sync::MutexGuard<'_, Vec<Writer>> {
        self.store_writers.lock().expect("store trace writers")
    }

    /// Exits the process once every sink has taken the events already traced, or after a short
    /// bound if one has not. Live work is not unwound.
    pub fn exit(&self, code: i32) -> ! {
        self.flush_for_exit(EXIT_FLUSH_BOUND);
        std::process::exit(code)
    }

    /// `exit`'s flush: every registered writer and the process's own, under one bound.
    fn flush_for_exit(&self, bound: Duration) -> bool {
        let mut writers = self.writers().clone();
        writers.push(self.writer.clone());
        Writer::flush_all_blocking(&writers, bound)
    }

    pub(crate) fn submit(
        &self,
        work: impl Future<Output = ()> + Send + 'static,
    ) -> anyhow::Result<()> {
        anyhow::ensure!(self.accepting.load(Ordering::Acquire), "store is stopping");
        self.sender
            .send(Job::Work(Box::pin(work)))
            .map_err(|_| anyhow::anyhow!("store supervisor unavailable"))
    }

    /// STO-7: construct I/O on the supervisor's reactor, before handing it to
    /// any caller. Cancellation drops unfinished construction or its undelivered
    /// result on this runtime; it cannot leave an unowned connection behind.
    pub(super) async fn run<T: Send + 'static>(
        &self,
        work: impl Future<Output = T> + Send + 'static,
    ) -> anyhow::Result<T> {
        let (mut sender, receiver) = tokio::sync::oneshot::channel();
        self.submit(async move {
            tokio::select! {
                _ = sender.closed() => {},
                result = work => { let _ = sender.send(result); }
            }
        })?;
        receiver
            .await
            .map_err(|_| anyhow::anyhow!("store construction owner disappeared"))
    }

    /// OPS-21 lifecycle fixture support. Drop stores first. Expiry does not abort
    /// tasks or release ownership: the process owner must then exit the process. Within the
    /// same bound the process's sink, and the sink of every store given one of its own, then
    /// take every event traced before; a stalled sink holds the stop no longer than the bound
    /// (D-119).
    pub async fn shutdown(&mut self, bound: Duration) -> anyhow::Result<()> {
        // One deadline for the drain and every flush.
        let deadline = tokio::time::Instant::now() + bound;
        self.accepting.store(false, Ordering::Release);
        let _ = self.sender.send(Job::Stop);
        tokio::time::timeout_at(deadline, async {
            while !self.done.load(Ordering::Acquire) {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .map_err(|_| {
            anyhow::anyhow!("unresolved store work at process stop bound; process must exit")
        })?;
        if self.thread.take().expect("shutdown once").join().is_err() {
            std::process::abort();
        }
        let mut writers = self.writers().clone();
        writers.push(self.writer.clone());
        let flushed = futures_util::future::join_all(
            writers.iter().map(|writer| writer.flush_until(deadline)),
        )
        .await;
        anyhow::ensure!(
            flushed.into_iter().all(|flushed| flushed),
            "trace output not written at process stop bound"
        );
        // Only a complete flush releases the store writers' handles, so their threads end once
        // they have written; after a failure the exit still waits for them.
        self.writers().clear();
        Ok(())
    }
}

impl Drop for Process {
    fn drop(&mut self) {
        if self.thread.is_some() {
            std::process::abort();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::Store;
    use serde_json::{Value, json};
    use std::{sync::Mutex, time::Instant};

    fn recording(stall: Duration) -> (Trace, Arc<Mutex<Vec<Value>>>) {
        let log = Arc::new(Mutex::new(Vec::new()));
        let seen = log.clone();
        let sink: Trace = Arc::new(move |event| {
            std::thread::sleep(stall);
            seen.lock().unwrap().push(event);
        });
        (sink, log)
    }

    /// D-119: a clean stop writes every event traced before it, in order.
    #[tokio::test]
    async fn shutdown_writes_every_traced_event() {
        let (sink, log) = recording(Duration::ZERO);
        let mut process = Process::new(sink);
        let trace = process.trace();
        for n in 0..100 {
            trace(json!({ "n": n }));
        }
        Arc::get_mut(&mut process)
            .unwrap()
            .shutdown(Duration::from_secs(5))
            .await
            .unwrap();
        let log = log.lock().unwrap().clone();
        let mut expected: Vec<_> = (0..100).map(|n| json!({ "n": n })).collect();
        expected.push(json!({"event":"supervisor_drained"}));
        assert_eq!(log, expected);
    }

    /// A store with a sink of its own, which takes `stall` for each event it records.
    fn own_sink_store(process: &Arc<Process>, stall: Duration) -> (Store, Arc<Mutex<Vec<Value>>>) {
        let (sink, log) = recording(stall);
        (sink_store(process, sink), log)
    }

    fn sink_store(process: &Arc<Process>, sink: Trace) -> Store {
        let settings = super::super::tests::unreachable_settings(Duration::from_millis(250));
        Store::new(settings, process.clone(), 1, 1, sink).unwrap()
    }

    /// D-119: a clean stop also writes every event a dropped store traced to a sink of its own.
    #[tokio::test]
    async fn shutdown_writes_every_event_a_store_traced_to_its_own_sink() {
        let (sink, _) = recording(Duration::ZERO);
        let mut process = Process::new(sink);
        let (store, log) = own_sink_store(&process, Duration::from_millis(20));
        for n in 0..20 {
            (store.trace)(json!({ "n": n }));
        }
        drop(store);
        let stopped = Arc::get_mut(&mut process)
            .unwrap()
            .shutdown(Duration::from_secs(5))
            .await;
        let written = log.lock().unwrap().clone();
        stopped.unwrap();
        assert_eq!(
            written,
            (0..20).map(|n| json!({ "n": n })).collect::<Vec<_>>()
        );
    }

    /// D-119: a store's own sink that stalls holds the stop no longer than its bound, and the
    /// stop then fails.
    #[tokio::test]
    async fn shutdown_keeps_its_bound_on_a_stores_stalled_sink() {
        let (sink, _) = recording(Duration::ZERO);
        let mut process = Process::new(sink);
        let (store, _log) = own_sink_store(&process, Duration::from_secs(1));
        (store.trace)(json!({}));
        (store.trace)(json!({}));
        drop(store);
        let stopping = Instant::now();
        let stopped = Arc::get_mut(&mut process)
            .unwrap()
            .shutdown(Duration::from_millis(200))
            .await;
        let took = stopping.elapsed();
        assert!(
            stopped.is_err(),
            "the stop passed with a store's events unwritten"
        );
        assert!(took < Duration::from_millis(300), "{took:?}");
    }

    /// D-119: a stop that fails at its bound leaves the store writers registered, so the exit
    /// that must follow still waits for their events. The store's sink waits for a gate the
    /// test opens only after the stop, so the stop's flush always reaches the bound; it then
    /// takes 100 ms an event. The stop begins only once the supervisor has run a task and the
    /// sink is at its gate, so the empty supervisor's drain has the whole bound.
    #[tokio::test]
    async fn a_failed_stop_leaves_the_store_writers_to_the_exit() {
        let (sink, _) = recording(Duration::ZERO);
        let mut process = Process::new(sink);
        // Dropping the sender opens the gate: every wait on it then returns at once.
        let (gate, opened) = std::sync::mpsc::channel::<()>();
        let opened = Mutex::new(opened);
        let (entering, entered) = std::sync::mpsc::channel();
        let (record, log) = recording(Duration::from_millis(100));
        let store = sink_store(
            &process,
            Arc::new(move |event| {
                let _ = entering.send(());
                let _ = opened.lock().unwrap().recv();
                record(event)
            }),
        );
        for n in 0..5 {
            (store.trace)(json!({ "n": n }));
        }
        drop(store);
        let process = Arc::get_mut(&mut process).unwrap();
        let ran = process.run(async {}).await;
        let entered = entered.recv_timeout(Duration::from_secs(5));
        let stopped = process.shutdown(Duration::from_secs(1)).await;
        // A drain that missed the bound leaves the supervisor thread in place, told to stop.
        // Join it before any assertion: dropping the process with it aborts the test binary.
        if let Some(supervisor) = process.thread.take() {
            supervisor.join().unwrap();
        }
        ran.unwrap();
        entered.unwrap();
        assert_eq!(
            stopped.map_err(|e| e.to_string()),
            Err("trace output not written at process stop bound".into())
        );
        drop(gate);
        assert!(process.flush_for_exit(Duration::from_secs(5)));
        assert_eq!(
            log.lock().unwrap().clone(),
            (0..5).map(|n| json!({ "n": n })).collect::<Vec<_>>(),
            "the exit after a failed stop did not wait for a store's events"
        );
    }

    /// D-119: a stalled sink holds the stop no longer than its bound.
    #[tokio::test]
    async fn shutdown_keeps_its_bound_on_a_stalled_sink() {
        let (sink, _log) = recording(Duration::from_secs(1));
        let mut process = Process::new(sink);
        let trace = process.trace();
        trace(json!({}));
        trace(json!({}));
        let stopping = Instant::now();
        let stopped = Arc::get_mut(&mut process)
            .unwrap()
            .shutdown(Duration::from_millis(200))
            .await;
        let took = stopping.elapsed();
        assert!(stopped.is_err());
        assert!(took < Duration::from_millis(300), "{took:?}");
    }
}
