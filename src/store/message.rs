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
    sync::{Arc, Mutex, PoisonError},
    time::Instant,
};
use tokio::sync::{Semaphore, oneshot};
use tokio_postgres::{AsyncMessage, NoTls};

/// One non-transactional WAL message, flushed: no transaction ID, no COMMIT, no table.
const MESSAGE: &str =
    "SELECT pg_catalog.pg_logical_emit_message(false, 'provisiond', ''::text, true)";

/// The isolated test build can hold the message first, and reports from inside the held
/// statement that it is held, so a test can show what the check observes meanwhile.
#[cfg(feature = "store-test-hooks")]
fn statement() -> &'static str {
    if super::test_defect("slow_check_message") {
        "DO $$BEGIN RAISE NOTICE 'check message held'; PERFORM pg_catalog.pg_sleep(0.5); END$$; SELECT pg_catalog.pg_logical_emit_message(false, 'provisiond', ''::text, true)"
    } else {
        MESSAGE
    }
}
#[cfg(not(feature = "store-test-hooks"))]
fn statement() -> &'static str {
    MESSAGE
}

/// The check's end, held by the check. Dropping it ends the check for the writer: under
/// the lock that the writer holds while it dispatches the message, so the message is either
/// dispatched before the check ends or never sent.
///
/// Dispatch is queue acceptance: the client encodes the request and its connection's queue
/// accepts it, with no wait. It says nothing about the wire. The connection writes the
/// request to the socket only when the writer next polls it, which can be after the check
/// has ended, and never if the connection fails first.
pub(super) struct End {
    ended: Arc<Mutex<bool>>,
    _wake: oneshot::Sender<()>,
}
impl Drop for End {
    fn drop(&mut self) {
        *self.ended.lock().unwrap_or_else(PoisonError::into_inner) = true;
    }
}

/// Starts the message for one check. The check does not wait for it: dropping the returned
/// `End`, when the check ends, stops the message unless it has already been dispatched. A store
/// holds at most one message connection, through `slot`, from before it connects until its
/// client is closed; the client is closed after the server's reply to what it sent, or at
/// the call bound. Authentication is CPU work, so the writer runs on a blocking-pool thread
/// rather than on the worker that drives the check's timers.
pub(super) fn spawn(
    settings: Settings,
    trace: Trace,
    slot: Arc<Semaphore>,
    session: i32,
    kind: String,
) -> End {
    let ended = Arc::new(Mutex::new(false));
    let (wake, woken) = oneshot::channel();
    let runtime = tokio::runtime::Handle::current();
    let gate = ended.clone();
    drop(tokio::task::spawn_blocking(move || {
        runtime.block_on(write(settings, trace, slot, session, kind, gate, woken))
    }));
    End { ended, _wake: wake }
}

async fn write(
    settings: Settings,
    trace: Trace,
    slot: Arc<Semaphore>,
    session: i32,
    kind: String,
    ended: Arc<Mutex<bool>>,
    mut woken: oneshot::Receiver<()>,
) {
    let started = Instant::now();
    let finished = |dispatched: bool, error: Option<String>| {
        trace(
            json!({"event":"check_message_finished","kind":kind,"session":session,"dispatched":dispatched,"elapsed_ms":started.elapsed().as_millis(),"error":error}),
        );
    };
    let permit = tokio::select! {
        biased;
        _ = &mut woken => return finished(false, None),
        permit = slot.acquire_owned() => permit,
    };
    let Ok(_slot) = permit else {
        return finished(false, Some("check message slot closed".into()));
    };
    trace(json!({"event":"check_message_started","kind":kind,"session":session}));
    let mut dispatched = false;
    let outcome = tokio::time::timeout(settings.call_bound, async {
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
        // The isolated test build can hold the writer before it decides
        // (`check_message_dispatch_gap`), or after it decides and before it queues, under the
        // lock (`check_message_queue_gap`).
        #[cfg(feature = "store-test-hooks")]
        if super::test_defect("check_message_dispatch_gap") {
            trace(json!({"event":"check_message_dispatch_held","kind":kind,"session":session}));
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
        }
        // Dispatch under the check's end lock (see `End`): the check's end waits at most for
        // the request to be encoded and accepted into the connection's queue.
        let queued = {
            let ended = ended.lock().unwrap_or_else(PoisonError::into_inner);
            (!*ended).then(|| {
                #[cfg(feature = "store-test-hooks")]
                let gap = super::test_defect("check_message_queue_gap");
                #[cfg(feature = "store-test-hooks")]
                if gap {
                    trace(json!({"event":"check_message_queue_held","kind":kind,"session":session}));
                    std::thread::sleep(std::time::Duration::from_millis(500));
                }
                let queued = client.simple_query_raw(statement()).now_or_never();
                #[cfg(feature = "store-test-hooks")]
                if gap {
                    trace(json!({"event":"check_message_queued","kind":kind,"session":session}));
                }
                queued
            })
        };
        let Some(queued) = queued else {
            // The check has ended: close without dispatching the message.
            drop(client);
            return connection.await.context("check message close");
        };
        let stream = queued.context("check message not queued at once")?;
        let result = {
            let stream = stream.context("check message")?;
            dispatched = true;
            let query = stream.try_collect::<Vec<_>>();
            tokio::pin!(query);
            loop {
                tokio::select! {
                    biased;
                    result = &mut query => break result.map(drop).context("check message"),
                    message = poll_fn(|cx| connection.poll_message(cx)) => match message {
                        Some(Ok(AsyncMessage::Notice(n))) => trace(json!({"event":"check_message_notice","kind":kind,"session":session,"message":n.message()})),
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
        Err(_) => Some("check message call deadline".into()),
    };
    finished(dispatched, error);
}
