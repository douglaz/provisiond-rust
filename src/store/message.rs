//! D-119: the STO-7 check message and the one connection a store opens without checking it.
//!
//! The draft amendment makes this connection a narrow exception to checking each new
//! connection: it issues no statement but the message, takes its settings as connection
//! parameters, and never carries component work, enters a pool or reaches a caller. Nothing
//! outside this module can reach its client: `spawn` takes no statement and returns nothing.
use super::{Settings, Trace, endpoint};
use anyhow::Context;
use futures_util::{FutureExt, TryStreamExt, future::poll_fn};
use serde_json::json;
use std::{
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Instant,
};
use tokio::sync::{Semaphore, oneshot};
use tokio_postgres::NoTls;

/// One non-transactional WAL message, flushed: no transaction ID, no COMMIT, no table.
const MESSAGE: &str =
    "SELECT pg_catalog.pg_logical_emit_message(false, 'provisiond', ''::text, true)";

const CALL_DEADLINE: &str = "check message call deadline";

/// The check's end, held by the check. The message is decided once, by whichever comes first:
/// the writer's claim, which dispatches it, or dropping this end when the check ends, which
/// stops it. Both set one flag, the writer by an atomic swap, so they exclude each other and
/// neither waits for the other: the message is either dispatched before the check ends or never
/// sent, and the check's end never waits for the writer. The writer's own call deadline stops
/// it the same way: a claim at or after that deadline is refused, so the message is never
/// dispatched after it.
///
/// Dispatch is the claim. The writer then encodes the claimed message and hands it, whole, to
/// its connection's queue for writing, without waiting for the network. Dispatch promises
/// nothing about the wire: the connection writes the request to the socket only when the
/// writer next polls it, which can be after the check has ended, and never if the connection
/// fails first.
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
    slot: Arc<Semaphore>,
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
        json!({"event":"check_message_finished","kind":kind,"session":session,"dispatched":false,"error":format!("check message writer not started: {error}")}),
    );
}

async fn write(
    settings: Settings,
    trace: Trace,
    slot: Arc<Semaphore>,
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
            json!({"event":"check_message_finished","kind":kind,"session":session,"dispatched":dispatched.is_some(),"elapsed_ms":started.elapsed().as_millis(),"dispatched_ms":since(dispatched),"reply_ms":reply_ms,"error":error}),
        );
    };
    // The call deadline starts the moment the slot is taken, before any trace or other work
    // (STO-7 draft): a stall after it counts against the deadline.
    let (permit, deadline) = tokio::select! {
        biased;
        _ = &mut woken => return finished(None, None, None),
        permit = slot.acquire_owned() => (permit, tokio::time::Instant::now() + settings.call_bound),
    };
    let Ok(_slot) = permit else {
        return finished(None, None, Some("check message slot closed".into()));
    };
    trace(json!({"event":"check_message_started","kind":kind,"session":session}));
    let (mut dispatched, mut replied) = (None, None);
    let outcome = tokio::time::timeout_at(deadline, async {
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
        let socket = tokio::net::TcpStream::connect((host.as_str(), port)).await?;
        socket.set_nodelay(true)?;
        let (client, mut connection) = config
            .connect_raw(socket, NoTls)
            .await
            .context("check message connection")?;
        trace(json!({"event":"check_message_connected","kind":kind,"session":session,"elapsed_ms":started.elapsed().as_millis()}));
        // The isolated test build can hold the writer before it claims the message
        // (`check_message_dispatch_gap`), or after it claims and before it queues, blocking its
        // thread (`check_message_queue_gap`).
        #[cfg(feature = "store-test-hooks")]
        if super::test_defect("check_message_dispatch_gap") {
            trace(json!({"event":"check_message_dispatch_held","kind":kind,"session":session}));
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
        }
        // Dispatch is the claim (see `End`), made only before the call deadline. The timeout
        // is checked only between polls, so a writer that resumes past its deadline would
        // otherwise claim, queue and write in the poll that resumes it. The clock is read again
        // after the swap, so a claim that goes on was made before the deadline. Refusing drops
        // the socket without the termination message.
        let late = || tokio::time::Instant::now() >= deadline;
        if late() {
            anyhow::bail!(CALL_DEADLINE);
        }
        if decided.swap(true, Ordering::SeqCst) {
            // The check has ended: close without dispatching the message.
            drop(client);
            return connection.await.context("check message close");
        }
        if late() {
            anyhow::bail!(CALL_DEADLINE);
        }
        dispatched = Some(Instant::now());
        #[cfg(feature = "store-test-hooks")]
        let gap = super::test_defect("check_message_queue_gap");
        #[cfg(feature = "store-test-hooks")]
        if gap {
            trace(json!({"event":"check_message_queue_held","kind":kind,"session":session}));
            std::thread::sleep(std::time::Duration::from_millis(500));
        }
        let queued = client.simple_query_raw(MESSAGE).now_or_never();
        #[cfg(feature = "store-test-hooks")]
        if gap {
            trace(json!({"event":"check_message_queued","kind":kind,"session":session}));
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
                    message = poll_fn(|cx| connection.poll_message(cx)) => match message {
                        Some(Ok(_)) => {}
                        Some(Err(error)) => break Err(error).context("check message connection"),
                        None => break Err(anyhow::anyhow!("check message connection closed")),
                    },
                }
            }
        };
        // Terminate after the reply: the backend is idle and ends when it reads this.
        drop(client);
        result?;
        connection.await.context("check message close")
    })
    .await;
    let error = match outcome {
        Ok(Ok(())) => None,
        Ok(Err(error)) => Some(format!("{error:#}")),
        Err(_) => Some(CALL_DEADLINE.into()),
    };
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

    /// STO-7 (D-119): the message connection's call deadline starts when it takes the store's
    /// message slot, before it traces or does anything else, so a stalled trace counts
    /// against the deadline instead of adding to it.
    #[tokio::test]
    async fn the_call_deadline_starts_when_the_slot_is_taken() {
        // A server that accepts and never answers: only the deadline ends the call.
        let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .unwrap();
        let address = listener.local_addr().unwrap();
        let _server = tokio::spawn(async move {
            let _held = listener.accept().await;
            std::future::pending::<()>().await;
        });
        let bound = Duration::from_millis(400);
        let errors = Arc::default();
        // A stdout that stalls on the first trace after the slot is taken.
        let trace = recording("check_message_started", &errors);
        let (_wake, woken) = oneshot::channel();
        let started = Instant::now();
        write(
            settings(address, bound),
            trace,
            Arc::new(Semaphore::new(1)),
            1,
            "admission".into(),
            Arc::new(AtomicBool::new(false)),
            woken,
        )
        .await;
        let elapsed = started.elapsed();
        assert_eq!(*errors.lock().unwrap(), ["check message call deadline"]);
        // From the slot: the deadline, not the stall plus a fresh deadline (900 ms).
        assert!(
            elapsed >= bound && elapsed < Duration::from_millis(700),
            "{elapsed:?}"
        );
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
            Arc::new(Semaphore::new(1)),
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
                Arc::new(Semaphore::new(1)),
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

    /// STO-7 (D-119): a writer that resumes after its own call deadline claims nothing and
    /// sends nothing. The timeout is checked only between polls, so the writer held after
    /// authentication would otherwise claim, queue and write the message in the poll that
    /// resumes it.
    #[tokio::test]
    async fn an_expired_call_claims_and_sends_nothing() {
        // A server that trusts the client, then keeps everything it receives until it closes.
        let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let length = socket.read_i32().await.unwrap();
            let mut startup = vec![0; usize::try_from(length).unwrap() - 4];
            socket.read_exact(&mut startup).await.unwrap();
            // AuthenticationOk, then ReadyForQuery (idle).
            socket
                .write_all(&[b'R', 0, 0, 0, 8, 0, 0, 0, 0, b'Z', 0, 0, 0, 5, b'I'])
                .await
                .unwrap();
            let mut received = Vec::new();
            let _ = socket.read_to_end(&mut received).await;
            received
        });
        let errors = Arc::default();
        // The writer held after authentication, past its 300 ms deadline.
        let trace = recording("check_message_connected", &errors);
        let decided = Arc::new(AtomicBool::new(false));
        let (_wake, woken) = oneshot::channel();
        write(
            settings(address, Duration::from_millis(300)),
            trace,
            Arc::new(Semaphore::new(1)),
            1,
            "admission".into(),
            decided.clone(),
            woken,
        )
        .await;
        assert_eq!(*errors.lock().unwrap(), ["check message call deadline"]);
        // Nothing was claimed, and nothing but, at most, the termination message ('X')
        // reached the server.
        let claimed = decided.load(Ordering::SeqCst);
        let received = server.await.unwrap();
        assert!(
            !claimed && (received.is_empty() || received == [b'X', 0, 0, 0, 4]),
            "claimed {claimed}, received {:?}",
            String::from_utf8_lossy(&received)
        );
    }
}
