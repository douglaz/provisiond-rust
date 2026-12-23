//! D-119: the STO-7 check message and the one connection a store opens without checking it.
//!
//! STO-7, as amended on 2026-12-22 (ADR-0045), makes this connection a narrow exception to
//! checking each new connection: it issues no statement but the message, takes its settings as
//! connection parameters, and never carries component work, enters a pool or reaches a caller.
//! Nothing outside this module can reach its client: `spawn` takes no statement and returns
//! nothing.
use super::{Settings, Trace, at_ns, endpoint};
use anyhow::Context;
use futures_util::{FutureExt, TryStreamExt, future::poll_fn};
use serde_json::json;
use std::{
    future::Future,
    io,
    pin::Pin,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    task::{Context as Cx, Poll},
    time::Instant,
};
use tokio::{
    io::{AsyncRead, AsyncWrite, ReadBuf},
    net::TcpStream,
    sync::{Notify, oneshot},
};
use tokio_postgres::NoTls;

/// One non-transactional WAL message, flushed: no transaction ID, no COMMIT, no table.
const MESSAGE: &str =
    "SELECT pg_catalog.pg_logical_emit_message(false, 'provisiond', ''::text, true)";

const CALL_DEADLINE: &str = "check message call deadline";

/// STO-55 (D-119): the store's one message connection, held from before the writer connects
/// until its client is closed.
#[derive(Default)]
pub(super) struct Slot {
    taken: Mutex<bool>,
    freed: Notify,
}
struct Held(Arc<Slot>);
impl Slot {
    fn try_take(self: &Arc<Self>) -> Option<Held> {
        let mut taken = self.taken.lock().expect("message slot");
        (!std::mem::replace(&mut *taken, true)).then(|| Held(self.clone()))
    }
}
impl Drop for Held {
    fn drop(&mut self) {
        *self.0.taken.lock().expect("message slot") = false;
        self.0.freed.notify_waiters();
    }
}

/// STO-7 (D-119): `call` runs only before `deadline`. The deadline is checked before every
/// poll, so a writer that resumes at or after it never polls `call` again; `Timeout` would
/// poll the call first.
async fn within<T>(
    deadline: tokio::time::Instant,
    call: impl Future<Output = anyhow::Result<T>>,
) -> anyhow::Result<T> {
    let expiry = tokio::time::sleep_until(deadline);
    tokio::pin!(call, expiry);
    poll_fn(|cx| {
        if tokio::time::Instant::now() >= deadline || expiry.as_mut().poll(cx).is_ready() {
            return Poll::Ready(Err(anyhow::anyhow!(CALL_DEADLINE)));
        }
        call.as_mut().poll(cx)
    })
    .await
}

/// STO-7 (D-119): one poll of the message connection, the only thing that writes to its
/// socket, made only before `deadline`. At or after it nothing more is written, not even the
/// termination message.
fn before<T>(
    deadline: tokio::time::Instant,
    mut poll: impl FnMut(&mut Cx<'_>) -> Poll<anyhow::Result<T>>,
) -> impl Future<Output = anyhow::Result<T>> {
    poll_fn(move |cx| {
        if tokio::time::Instant::now() >= deadline {
            return Poll::Ready(Err(anyhow::anyhow!(CALL_DEADLINE)));
        }
        poll(cx)
    })
}

/// STO-7 (D-119): the message connection's socket, which refuses every read and write at or after
/// the call deadline. `within` and `before` check the deadline before a poll, but inside one poll
/// the connection can read and then write a queued request, and authentication can write its
/// answer to what it just read, so the deadline is also checked at the socket.
struct DeadlineStream {
    socket: TcpStream,
    deadline: tokio::time::Instant,
}
impl DeadlineStream {
    fn open(&self) -> io::Result<()> {
        if tokio::time::Instant::now() >= self.deadline {
            return Err(io::Error::new(io::ErrorKind::TimedOut, CALL_DEADLINE));
        }
        Ok(())
    }
}
impl AsyncRead for DeadlineStream {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Cx<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        this.open()?;
        #[cfg(test)]
        tests::pause("reading");
        let read = Pin::new(&mut this.socket).poll_read(cx, buf);
        #[cfg(test)]
        if read.is_ready() {
            tests::pause("read");
        }
        read
    }
}
impl AsyncWrite for DeadlineStream {
    fn poll_write(self: Pin<&mut Self>, cx: &mut Cx<'_>, buf: &[u8]) -> Poll<io::Result<usize>> {
        let this = self.get_mut();
        this.open()?;
        Pin::new(&mut this.socket).poll_write(cx, buf)
    }
    fn poll_write_vectored(
        self: Pin<&mut Self>,
        cx: &mut Cx<'_>,
        bufs: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        let this = self.get_mut();
        this.open()?;
        Pin::new(&mut this.socket).poll_write_vectored(cx, bufs)
    }
    fn is_write_vectored(&self) -> bool {
        self.socket.is_write_vectored()
    }
    fn poll_flush(self: Pin<&mut Self>, cx: &mut Cx<'_>) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        this.open()?;
        Pin::new(&mut this.socket).poll_flush(cx)
    }
    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Cx<'_>) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        this.open()?;
        Pin::new(&mut this.socket).poll_shutdown(cx)
    }
}

/// The check's end, held by the check. The message is decided once, by whichever comes first:
/// the writer's claim, which dispatches it, or dropping this end when the check ends, which
/// stops it. Both set one flag, the writer by an atomic swap, so they exclude each other and
/// neither waits for the other: the message is either dispatched before the check ends or never
/// sent, and the check's end never waits for the writer. The writer's own call deadline stops
/// it too: a claim at or after that deadline is refused, and nothing is written to the socket
/// at or after it, so a claimed message is never sent after it either.
///
/// Dispatch is the claim. The writer then encodes the claimed message and hands it, whole, to
/// its connection's queue for writing, without waiting for the network. Dispatch promises
/// nothing about the wire: the connection writes the request to the socket only when the
/// writer next polls it, which can be after the check has ended, and never if the connection
/// fails or the call deadline passes first.
pub(super) struct End {
    decided: Arc<AtomicBool>,
    _wake: oneshot::Sender<()>,
}
impl Drop for End {
    fn drop(&mut self) {
        self.decided.store(true, Ordering::SeqCst);
    }
}

/// Starts the message for one check. The check does not wait for it: dropping the returned
/// `End`, when the check ends, stops the message unless it has already been dispatched. A store
/// holds at most one message connection, through `slot`, from before it connects until its
/// client is closed; the client is closed after the server's reply to what it sent, or at
/// the call bound.
///
/// The writer runs on its own thread and runtime, so authentication's CPU work and the
/// writer's I/O never run on the check's runtime, and dropping that runtime neither stops the
/// writer nor waits for it. `trace` is the store's, which hands each event to the trace
/// writer thread (D-119): the writer never enters the sink, so it holds nothing the check's
/// traces wait for.
pub(super) fn spawn(
    settings: Settings,
    trace: Trace,
    slot: Arc<Slot>,
    session: i32,
    kind: String,
) -> End {
    let decided = Arc::new(AtomicBool::new(false));
    let (wake, woken) = oneshot::channel();
    let claim = decided.clone();
    let (failed, label) = (trace.clone(), kind.clone());
    let started = std::thread::Builder::new()
        .name("check-message".into())
        .spawn(move || {
            match tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
            {
                Ok(runtime) => {
                    runtime.block_on(write(settings, trace, slot, session, kind, claim, woken));
                }
                Err(error) => unstarted(&trace, session, &kind, &error),
            }
        });
    if let Err(error) = started {
        unstarted(&failed, session, &label, &error);
    }
    End {
        decided,
        _wake: wake,
    }
}

/// A writer that could not start sends nothing and reports it as a finished message.
fn unstarted(trace: &Trace, session: i32, kind: &str, error: &std::io::Error) {
    trace(
        json!({"event":"check_message_finished","kind":kind,"session":session,"dispatched":false,"error":format!("check message writer not started: {error}"),"at_ns":at_ns()}),
    );
}

async fn write(
    settings: Settings,
    trace: Trace,
    slot: Arc<Slot>,
    session: i32,
    kind: String,
    decided: Arc<AtomicBool>,
    mut woken: oneshot::Receiver<()>,
) {
    let started = Instant::now();
    // pvr-erey: `reply_ms` runs from dispatch to the server's reply, which includes the
    // primary's flush of the message.
    let finished = |dispatched: Option<Instant>,
                    replied: Option<Instant>,
                    error: Option<String>| {
        let since = |at: Option<Instant>| at.map(|at| at.duration_since(started).as_millis());
        let reply_ms = dispatched
            .zip(replied)
            .map(|(from, to)| to.duration_since(from).as_millis());
        trace(
            json!({"event":"check_message_finished","kind":kind,"session":session,"dispatched":dispatched.is_some(),"elapsed_ms":started.elapsed().as_millis(),"dispatched_ms":since(dispatched),"reply_ms":reply_ms,"error":error,"at_ns":at_ns()}),
        );
    };
    // STO-7: the call deadline starts no later than taking the slot. The clock is read before
    // the slot is tried, so a writer descheduled after taking it spends its own bound and never
    // gains a fresh one.
    let (_held, deadline) = loop {
        let freed = slot.freed.notified();
        tokio::pin!(freed);
        freed.as_mut().enable();
        if decided.load(Ordering::SeqCst) {
            return finished(None, None, None);
        }
        let now = tokio::time::Instant::now();
        if let Some(held) = slot.try_take() {
            #[cfg(test)]
            tests::pause("slot_taken");
            break (held, now + settings.call_bound);
        }
        tokio::select! {
            biased;
            _ = &mut woken => return finished(None, None, None),
            () = freed => {}
        }
    };
    trace(json!({"event":"check_message_started","kind":kind,"session":session,"at_ns":at_ns()}));
    let (mut dispatched, mut replied) = (None, None);
    let outcome = within(deadline, async {
        let mut config = settings.connection.clone();
        let options = format!(
            "{} -c statement_timeout={} -c default_transaction_read_only=on",
            config.get_options().unwrap_or_default(),
            settings.statement_ms
        );
        config
            .options(options.trim_start())
            .application_name("provisiond-check-message");
        let (host, port) = endpoint(&config)?;
        let socket = TcpStream::connect((host.as_str(), port)).await?;
        socket.set_nodelay(true)?;
        let socket = DeadlineStream { socket, deadline };
        let (client, mut connection) = config
            .connect_raw(socket, NoTls)
            .await
            .context("check message connection")?;
        trace(json!({"event":"check_message_connected","kind":kind,"session":session,"elapsed_ms":started.elapsed().as_millis(),"at_ns":at_ns()}));
        // The isolated test build can hold the writer before it claims the message
        // (`check_message_dispatch_gap`), or after it claims and before it queues, blocking its
        // thread (`check_message_queue_gap`).
        #[cfg(feature = "store-test-hooks")]
        if super::test_defect("check_message_dispatch_gap") {
            trace(json!({"event":"check_message_dispatch_held","kind":kind,"session":session,"at_ns":at_ns()}));
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
        }
        // Dispatch is the claim (see `End`), made only before the call deadline. A writer
        // can resume past its deadline inside one poll, so the clock is read again after the
        // swap, so a claim that goes on was made before the deadline, and again before the
        // message is queued and before every poll of the connection, and the socket refuses
        // every read and write at or after it (`DeadlineStream`): a claimed message is never
        // written at or after the deadline. Refusing drops the socket without the termination
        // message.
        let late = || tokio::time::Instant::now() >= deadline;
        if late() {
            anyhow::bail!(CALL_DEADLINE);
        }
        if decided.swap(true, Ordering::SeqCst) {
            // The check has ended: close without dispatching the message.
            drop(client);
            return before(deadline, |cx| {
                connection
                    .poll_unpin(cx)
                    .map(|closed| closed.context("check message close"))
            })
            .await;
        }
        #[cfg(test)]
        tests::pause("swapped");
        if late() {
            anyhow::bail!(CALL_DEADLINE);
        }
        dispatched = Some(Instant::now());
        #[cfg(test)]
        tests::pause("claimed");
        #[cfg(feature = "store-test-hooks")]
        let gap = super::test_defect("check_message_queue_gap");
        #[cfg(feature = "store-test-hooks")]
        if gap {
            trace(json!({"event":"check_message_queue_held","kind":kind,"session":session,"at_ns":at_ns()}));
            std::thread::sleep(std::time::Duration::from_millis(500));
        }
        if late() {
            anyhow::bail!(CALL_DEADLINE);
        }
        #[cfg(feature = "store-test-hooks")]
        let queued_at = at_ns();
        let queued = client.simple_query_raw(MESSAGE).now_or_never();
        #[cfg(test)]
        tests::pause("queued");
        #[cfg(feature = "store-test-hooks")]
        if gap {
            trace(json!({"event":"check_message_queued","kind":kind,"session":session,"at_ns":queued_at}));
        }
        let stream = queued.context("check message not queued at once")?;
        let result = {
            let stream = stream.context("check message")?;
            let query = stream.try_collect::<Vec<_>>();
            tokio::pin!(query);
            loop {
                tokio::select! {
                    biased;
                    result = &mut query => {
                        replied = Some(Instant::now());
                        break result.map(drop).context("check message");
                    }
                    message = before(deadline, |cx| connection.poll_message(cx).map(Ok)) => match message {
                        Ok(Some(Ok(_))) => {}
                        Ok(Some(Err(error))) => break Err(error).context("check message connection"),
                        Ok(None) => break Err(anyhow::anyhow!("check message connection closed")),
                        Err(late) => break Err(late),
                    },
                }
            }
        };
        // Terminate after the reply: the backend is idle and ends when it reads this.
        drop(client);
        result?;
        before(deadline, |cx| {
            connection
                .poll_unpin(cx)
                .map(|closed| closed.context("check message close"))
        })
        .await
    })
    .await;
    // A read or write the socket refused at the deadline reports the deadline itself.
    let error = outcome.err().map(|error| {
        if error
            .chain()
            .any(|cause| cause.to_string() == CALL_DEADLINE)
        {
            CALL_DEADLINE.to_owned()
        } else {
            format!("{error:#}")
        }
    });
    finished(dispatched, replied, error);
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;
    use std::{
        net::{Ipv4Addr, SocketAddr},
        time::Duration,
    };
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio_postgres::{Config, config::SslMode};

    std::thread_local! {
        /// Where the writer on this thread stalls, once, and for how long: at the last point of
        /// the path, once it has passed the points before it in order.
        static PAUSE: std::cell::Cell<Option<(&'static [&'static str], Duration)>> =
            const { std::cell::Cell::new(None) };
        /// Whether the writer on this thread stalled at the end of its path.
        static STALLED: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    }

    /// Asks the writer on this thread to stall for `stall` at the end of `path`.
    fn stall_at(path: &'static [&'static str], stall: Duration) {
        STALLED.set(false);
        PAUSE.set(Some((path, stall)));
    }

    /// Fails unless the writer reached the end of `path` and stalled there.
    fn assert_stalled(path: &[&str]) {
        PAUSE.set(None);
        assert!(
            STALLED.take(),
            "the writer never stalled at the end of {path:?}"
        );
    }

    /// Blocks the writer's thread at `point` when a test on this thread asked for it, as a
    /// descheduled thread would be.
    pub(super) fn pause(point: &'static str) {
        if let Some((path, stall)) = PAUSE.get()
            && let Some((&at, rest)) = path.split_first()
            && at == point
        {
            if rest.is_empty() {
                PAUSE.set(None);
                STALLED.set(true);
                std::thread::sleep(stall);
            } else {
                PAUSE.set(Some((rest, stall)));
            }
        }
    }

    fn settings(address: SocketAddr, bound: Duration) -> Settings {
        let mut connection = Config::new();
        connection
            .host(address.ip().to_string())
            .port(address.port())
            .user("check")
            .ssl_mode(SslMode::Disable);
        Settings {
            connection,
            designated_name: "standby".into(),
            designated_role: "replicator".into(),
            designated_address: "standby".into(),
            statement_ms: 100,
            lock_ms: 100,
            idle_transaction_ms: 100,
            call_bound: bound,
            check_bound: bound,
            checkout_bound: bound,
            keepalive_idle: Duration::from_secs(1),
            keepalive_interval: Duration::from_secs(1),
            keepalive_count: 1,
        }
    }

    /// A trace that records each `check_message_finished` error and runs `stall` first.
    fn recording(stall: &'static str, errors: &Arc<std::sync::Mutex<Vec<Value>>>) -> Trace {
        let seen = errors.clone();
        Arc::new(move |event| {
            if event["event"] == stall {
                std::thread::sleep(Duration::from_millis(500));
            }
            if event["event"] == "check_message_finished" {
                seen.lock().unwrap().push(event["error"].clone());
            }
        })
    }

    /// The trace a store gives its checks and their message writer.
    fn store_trace(sink: Trace) -> Trace {
        super::super::trace::Writer::new(sink).trace()
    }

    /// A sink that takes one lock for every event and, whichever thread calls it, holds it for
    /// 1 s on each `check_message_*` event. It records every event.
    fn stalling_sink(log: &Arc<std::sync::Mutex<Vec<Value>>>) -> Trace {
        let log = log.clone();
        Arc::new(move |event: Value| {
            let mut log = log.lock().unwrap();
            if event["event"]
                .as_str()
                .is_some_and(|name| name.starts_with("check_message"))
            {
                std::thread::sleep(Duration::from_secs(1));
            }
            log.push(event);
        })
    }

    /// A server that accepts one connection and never answers: only the deadline ends a call.
    async fn silent_server() -> SocketAddr {
        let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .unwrap();
        let address = listener.local_addr().unwrap();
        drop(tokio::spawn(async move {
            let _held = listener.accept().await;
            std::future::pending::<()>().await;
        }));
        address
    }

    /// The writer's events as (event, error), in the order the sink received them.
    fn writer_events(log: &[Value]) -> Vec<(Value, Value)> {
        log.iter()
            .filter(|e| e["event"].as_str().unwrap().starts_with("check_message"))
            .map(|e| (e["event"].clone(), e["error"].clone()))
            .collect()
    }

    /// STO-7 (D-119): the check never waits on a sink the message writer's diagnostics hold.
    /// While the writer reports into a sink that stalls 1 s on each of its events, each check
    /// step (a 20 ms timer and one observation trace) stays within the 250 ms checkout bound,
    /// and every event still arrives, unchanged and in order.
    async fn the_check_never_waits_for_the_writers_sink() {
        let log = Arc::default();
        let trace = store_trace(stalling_sink(&log));
        let address = silent_server().await;
        let _end = spawn(
            settings(address, Duration::from_millis(300)),
            trace.clone(),
            Arc::default(),
            1,
            "admission".into(),
        );
        let mut longest = Duration::ZERO;
        for n in 0..30 {
            let step = Instant::now();
            tokio::time::sleep(Duration::from_millis(20)).await;
            trace(json!({"event":"check_observation","n":n}));
            longest = longest.max(step.elapsed());
        }
        assert!(
            longest < Duration::from_millis(250),
            "a check step took {longest:?}"
        );
        let waited = Instant::now();
        while log.lock().unwrap().len() < 32 {
            assert!(
                waited.elapsed() < Duration::from_secs(5),
                "events lost: {:?}",
                log.lock().unwrap()
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let log = log.lock().unwrap().clone();
        let observed: Vec<_> = log
            .iter()
            .filter(|e| e["event"] == "check_observation")
            .map(|e| e["n"].clone())
            .collect();
        assert_eq!(observed, (0..30).map(Value::from).collect::<Vec<_>>());
        // Each writer event carries the time it happened at (D-119).
        let times: Vec<_> = log.iter().filter_map(|e| e["at_ns"].as_u64()).collect();
        assert!(times.len() == 2 && times[0] < times[1], "{times:?}");
        assert_eq!(
            writer_events(&log),
            [
                (json!("check_message_started"), Value::Null),
                (
                    json!("check_message_finished"),
                    json!("check message call deadline")
                )
            ]
        );
    }

    #[tokio::test(flavor = "current_thread")]
    async fn a_current_thread_check_never_waits_for_the_writers_sink() {
        the_check_never_waits_for_the_writers_sink().await;
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_multithreaded_check_never_waits_for_the_writers_sink() {
        the_check_never_waits_for_the_writers_sink().await;
    }

    /// D-119: each of the writer's events carries the time it happened at.
    #[tokio::test]
    async fn every_writer_event_carries_its_time() {
        let (address, _server) = answering_server(TRUST).await;
        let log = Arc::new(std::sync::Mutex::new(Vec::<Value>::new()));
        let seen = log.clone();
        let (_wake, woken) = oneshot::channel();
        write(
            settings(address, Duration::from_millis(300)),
            Arc::new(move |event| seen.lock().unwrap().push(event)),
            Arc::default(),
            1,
            "admission".into(),
            Arc::new(AtomicBool::new(false)),
            woken,
        )
        .await;
        let log = log.lock().unwrap();
        let names: Vec<_> = log.iter().map(|e| e["event"].clone()).collect();
        assert_eq!(
            names,
            [
                "check_message_started",
                "check_message_connected",
                "check_message_finished"
            ]
        );
        assert!(log.iter().all(|e| e["at_ns"].is_u64()), "{log:?}");
    }

    /// STO-7 (D-119): dropping the check's runtime discards none of the writer's events and
    /// does not wait for the sink. The runtime never yields after the writer starts, so
    /// nothing on it can have delivered an event before it is dropped.
    #[test]
    fn dropping_the_runtime_keeps_every_writer_event() {
        let log = Arc::default();
        let trace = store_trace(stalling_sink(&log));
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let end = runtime.block_on(async {
            let address = silent_server().await;
            let end = spawn(
                settings(address, Duration::from_millis(300)),
                trace,
                Arc::default(),
                1,
                "admission".into(),
            );
            std::thread::sleep(Duration::from_millis(200));
            end
        });
        drop(end);
        let dropping = Instant::now();
        drop(runtime);
        let took = dropping.elapsed();
        let waited = Instant::now();
        while writer_events(&log.lock().unwrap()).len() < 2 {
            assert!(
                waited.elapsed() < Duration::from_secs(5),
                "events lost: {:?}",
                log.lock().unwrap()
            );
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(took < Duration::from_millis(250), "the drop took {took:?}");
        assert_eq!(
            writer_events(&log.lock().unwrap())[0],
            (json!("check_message_started"), Value::Null)
        );
    }

    /// `AuthenticationOk`, then `ReadyForQuery` (idle): the server trusts the client.
    const TRUST: &[u8] = &[b'R', 0, 0, 0, 8, 0, 0, 0, 0, b'Z', 0, 0, 0, 5, b'I'];
    /// `AuthenticationCleartextPassword`: the client must answer with its password.
    const ASK_PASSWORD: &[u8] = &[b'R', 0, 0, 0, 8, 0, 0, 0, 3];

    /// A server that answers the startup packet with `reply`, then keeps every byte it receives
    /// until the client goes.
    async fn answering_server(
        reply: &'static [u8],
    ) -> (SocketAddr, tokio::task::JoinHandle<Vec<u8>>) {
        let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let length = socket.read_i32().await.unwrap();
            let mut startup = vec![0; usize::try_from(length).unwrap() - 4];
            socket.read_exact(&mut startup).await.unwrap();
            socket.write_all(reply).await.unwrap();
            let mut received = Vec::new();
            let _ = socket.read_to_end(&mut received).await;
            received
        });
        (address, server)
    }

    /// Runs one writer against a server that answers with `reply`, against a 300 ms call bound,
    /// stalled for 500 ms at the end of `path`. Returns its error, whether it claimed the
    /// message, and what the server received after the startup packet.
    async fn stalled_at(
        reply: &'static [u8],
        path: &'static [&'static str],
    ) -> (Vec<Value>, bool, Vec<u8>) {
        let (address, server) = answering_server(reply).await;
        let errors = Arc::default();
        let decided = Arc::new(AtomicBool::new(false));
        let (_wake, woken) = oneshot::channel();
        let mut settings = settings(address, Duration::from_millis(300));
        settings.connection.password("check");
        stall_at(path, Duration::from_millis(500));
        write(
            settings,
            recording("", &errors),
            Arc::default(),
            1,
            "admission".into(),
            decided.clone(),
            woken,
        )
        .await;
        assert_stalled(path);
        let errors = errors.lock().unwrap().clone();
        (
            errors,
            decided.load(Ordering::SeqCst),
            server.await.unwrap(),
        )
    }

    /// STO-7 (D-119): `within` reads the deadline before it polls the call, so a call that
    /// would finish at once is never polled at or after its deadline. `Timeout` polls it first.
    #[tokio::test]
    async fn within_never_polls_a_call_at_its_deadline() {
        let polled = AtomicBool::new(false);
        let outcome = within(tokio::time::Instant::now(), async {
            polled.store(true, Ordering::SeqCst);
            anyhow::Ok(())
        })
        .await;
        assert!(outcome.is_err() && !polled.load(Ordering::SeqCst));
    }

    /// STO-7 (D-119): a writer that claims the message before its deadline and resumes after
    /// it sends nothing: no query and no termination reach the server.
    #[tokio::test]
    async fn a_claim_that_resumes_past_the_deadline_sends_nothing() {
        let (errors, claimed, received) = stalled_at(TRUST, &["claimed"]).await;
        assert_eq!(errors, ["check message call deadline"]);
        assert!(claimed);
        assert!(
            received.is_empty(),
            "received {:?}",
            String::from_utf8_lossy(&received)
        );
    }

    /// STO-7 (D-119): the deadline passing between the clock reads around the claim's swap is
    /// caught by the second read: nothing reaches the server.
    #[tokio::test]
    async fn a_deadline_passing_across_the_swap_sends_nothing() {
        let (errors, _, received) = stalled_at(TRUST, &["swapped"]).await;
        assert_eq!(errors, ["check message call deadline"]);
        assert!(
            received.is_empty(),
            "received {:?}",
            String::from_utf8_lossy(&received)
        );
    }

    /// STO-7 (D-119): a writer that queued the message before its deadline, and is held inside
    /// the connection's next poll after the socket's deadline check for the read and before the
    /// delegated read, while the query is still unwritten, sends nothing: the socket refuses
    /// the query at the deadline.
    #[tokio::test]
    async fn a_queued_message_is_never_written_past_the_deadline() {
        let (errors, claimed, received) = stalled_at(TRUST, &["queued", "reading"]).await;
        assert_eq!(errors, ["check message call deadline"]);
        assert!(claimed);
        assert!(
            received.is_empty(),
            "received {:?}",
            String::from_utf8_lossy(&received)
        );
    }

    /// STO-7 (D-119): a writer held right after authentication has read the server's request,
    /// past its deadline, never writes its answer: the socket refuses the password at the
    /// deadline.
    #[tokio::test]
    async fn authentication_never_answers_past_the_deadline() {
        let (errors, claimed, received) = stalled_at(ASK_PASSWORD, &["read"]).await;
        assert_eq!(errors, ["check message call deadline"]);
        assert!(!claimed);
        assert!(
            received.is_empty(),
            "received {:?}",
            String::from_utf8_lossy(&received)
        );
    }

    /// STO-7 (D-119): the call deadline starts no later than taking the slot, so a stall right
    /// after taking it counts against the deadline.
    #[tokio::test]
    async fn a_stall_after_taking_the_slot_counts_against_the_deadline() {
        let address = silent_server().await;
        let errors = Arc::default();
        let (_wake, woken) = oneshot::channel();
        let bound = Duration::from_millis(400);
        stall_at(&["slot_taken"], Duration::from_millis(500));
        let started = Instant::now();
        write(
            settings(address, bound),
            recording("", &errors),
            Arc::default(),
            1,
            "admission".into(),
            Arc::new(AtomicBool::new(false)),
            woken,
        )
        .await;
        let elapsed = started.elapsed();
        assert_stalled(&["slot_taken"]);
        assert_eq!(*errors.lock().unwrap(), ["check message call deadline"]);
        // The stall, then at once the deadline: not the stall plus a fresh bound (900 ms).
        assert!(elapsed < Duration::from_millis(700), "{elapsed:?}");
    }

    /// STO-7 (D-119): a writer that resumes after its own call deadline claims nothing and
    /// sends nothing. The timeout is checked only between polls, so the writer held after
    /// authentication would otherwise claim, queue and write the message in the poll that
    /// resumes it.
    #[tokio::test]
    async fn an_expired_call_claims_and_sends_nothing() {
        let (address, server) = answering_server(TRUST).await;
        let errors = Arc::default();
        // The writer held after authentication, past its 300 ms deadline.
        let trace = recording("check_message_connected", &errors);
        let decided = Arc::new(AtomicBool::new(false));
        let (_wake, woken) = oneshot::channel();
        write(
            settings(address, Duration::from_millis(300)),
            trace,
            Arc::default(),
            1,
            "admission".into(),
            decided.clone(),
            woken,
        )
        .await;
        assert_eq!(*errors.lock().unwrap(), ["check message call deadline"]);
        // Nothing was claimed, and nothing, not even the termination message, reached the
        // server.
        let claimed = decided.load(Ordering::SeqCst);
        let received = server.await.unwrap();
        assert!(
            !claimed && received.is_empty(),
            "claimed {claimed}, received {:?}",
            String::from_utf8_lossy(&received)
        );
    }
}
