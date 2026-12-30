//! OVR-9/STO-7/STO-55: sole transaction entry, admission, pools and COMMIT ownership.
mod accounting;
mod capacity;
mod commit;
mod component;
mod customer;
mod message;
pub use component::{
    Component, EngineDatabase, ExternalCall, ExternalKind, FatalEngine, startup_milliseconds,
};
pub mod incident;
mod instant;
pub(crate) use instant::{PgInstant, parse_pg_time};
pub mod migration;
mod process;
pub mod quarantine;
mod trace;
use trace::at_ns;
/// D-119: the process-wide time the store's events carry as `at_ns`, so the test build's probe
/// can stamp when its own commands end on the same clock.
#[cfg(feature = "store-test-hooks")]
pub fn test_at_ns() -> u64 {
    at_ns()
}
mod transport;
use anyhow::{Context, Result, bail, ensure};
#[cfg(feature = "store-test-hooks")]
pub use commit::TestCommitDefect;
pub use commit::{CommitOutcome, CommitReceipt};
use deadpool::managed::{self, Metrics, RecycleError, RecycleResult};
use futures_util::future::poll_fn;
pub use process::Process;
use serde_json::{Value, json};
use std::{
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};
use tokio_postgres::{AsyncMessage, Client, Config, NoTls, SimpleQueryMessage};

/// One parameter of a statement. Other modules name it here and never the database client.
pub type Param<'a> = &'a (dyn tokio_postgres::types::ToSql + Sync);

/// Structured observations. Callbacks must not panic; never log credentials. A store calls its
/// sink only from its trace writer's thread (D-119).
pub type Trace = Arc<dyn Fn(Value) + Send + Sync>;

/// Provisional OVR-19 values; deployment parameter selection remains D-6/W8.
#[derive(Clone)]
pub struct Settings {
    pub connection: Config,
    pub designated_name: String,
    pub designated_role: String,
    pub designated_address: String,
    pub statement_ms: u32,
    pub lock_ms: u32,
    pub idle_transaction_ms: u32,
    pub call_bound: Duration,
    pub check_bound: Duration,
    pub checkout_bound: Duration,
    pub keepalive_idle: Duration,
    pub keepalive_interval: Duration,
    pub keepalive_count: u32,
}
impl Settings {
    /// For tests that need a store and no database.
    #[cfg(any(test, feature = "store-test-hooks"))]
    pub fn test_unreachable(checkout_bound: Duration) -> Self {
        Self {
            // Nothing listens on port 1: a checkout that passes its share fails to connect.
            connection: "host=127.0.0.1 port=1 user=nobody dbname=none sslmode=disable"
                .parse()
                .expect("configuration"),
            designated_name: "standby".into(),
            designated_role: "replicator".into(),
            designated_address: "127.0.0.1".into(),
            statement_ms: 1000,
            lock_ms: 500,
            idle_transaction_ms: 1000,
            call_bound: Duration::from_secs(2),
            check_bound: Duration::from_secs(3),
            checkout_bound,
            keepalive_idle: Duration::from_secs(2),
            keepalive_interval: Duration::from_secs(1),
            keepalive_count: 2,
        }
    }

    fn validate(&self) -> Result<()> {
        let max = self
            .statement_ms
            .max(self.lock_ms)
            .max(self.idle_transaction_ms);
        ensure!(
            self.statement_ms > 0
                && self.lock_ms > 0
                && self.idle_transaction_ms > 0
                && max <= i32::MAX as u32,
            "invalid server timeouts"
        );
        ensure!(
            self.call_bound >= Duration::from_millis(max.into())
                && self.check_bound >= self.call_bound,
            "client deadline shorter than server timeouts"
        );
        ensure!(
            !self.checkout_bound.is_zero()
                && self.keepalive_idle.as_secs() > 0
                && self.keepalive_interval.as_secs() > 0
                && self.keepalive_idle == Duration::from_secs(self.keepalive_idle.as_secs())
                && self.keepalive_interval
                    == Duration::from_secs(self.keepalive_interval.as_secs())
                && self.keepalive_count > 0
                && self.keepalive_count <= i32::MAX as u32,
            "invalid checkout/keepalive bounds"
        );
        ensure!(
            !self.designated_name.is_empty()
                && !self.designated_role.is_empty()
                && !self.designated_address.is_empty(),
            "missing designated identity"
        );
        Ok(())
    }
}

/// STO-55 (D-119): the ordinary connections a store holds beside its pools for STO-7's check
/// message. Each process's budget counts them; a backend that outlives its client is residual.
pub const MESSAGE_CONNECTIONS: usize = 1;

#[derive(Clone)]
pub struct Manager {
    settings: Settings,
    process: Arc<Process>,
    trace: Trace,
    /// D-119: at most one check message connection per store at a time.
    message_slot: Arc<message::Slot>,
}
type Pool = managed::Pool<Manager>;

/// STO-55: "each pool is sized by construction": the stated concurrency of its ordinary
/// consumers (workers or admitted requests) plus one checkout per periodic component that
/// draws from it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PoolSize {
    pub stated: usize,
    pub periodic: usize,
}
impl PoolSize {
    pub const fn new(stated: usize, periodic: usize) -> Self {
        Self { stated, periodic }
    }
    /// The pool's size: every connection it may hold at once.
    pub const fn checkouts(&self) -> usize {
        self.stated + self.periodic
    }
}

/// STO-55: whom a store handle checks out for. Ordinary consumers (workers, admitted
/// requests, startup and tool work) share the stated concurrency; periodic components share
/// the checkouts set aside for them. Neither share can take the other's connections.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Consumer {
    Ordinary,
    Periodic,
}

/// STO-55: one ordinary bounded pool of `size.checkouts()` connections, reserved in two
/// shares. A checkout holds a permit of its consumer's share for as long as it holds the
/// connection, so the ordinary consumers together never hold more than the stated
/// concurrency, and the periodic components never more than their reservation.
#[derive(Clone)]
struct Partition {
    pool: Pool,
    size: PoolSize,
    ordinary: Arc<Semaphore>,
    periodic: Arc<Semaphore>,
}
impl Partition {
    fn new(manager: &Manager, size: PoolSize, bound: Duration) -> Result<Self> {
        Ok(Self {
            pool: Pool::builder(manager.clone())
                .max_size(size.checkouts())
                .wait_timeout(Some(bound))
                .runtime(deadpool::Runtime::Tokio1)
                .build()?,
            size,
            ordinary: Arc::new(Semaphore::new(size.stated)),
            periodic: Arc::new(Semaphore::new(size.periodic)),
        })
    }
    fn share(&self, consumer: Consumer) -> &Arc<Semaphore> {
        match consumer {
            Consumer::Ordinary => &self.ordinary,
            Consumer::Periodic => &self.periodic,
        }
    }
}

/// A pooled session and the share permit it was checked out under (STO-55). Fields drop
/// in order: the session returns to the pool before its share permit is released.
pub struct Checkout {
    object: managed::Object<Manager>,
    _share: OwnedSemaphorePermit,
}
impl std::ops::Deref for Checkout {
    type Target = Session;
    fn deref(&self) -> &Session {
        &self.object
    }
}
impl std::ops::DerefMut for Checkout {
    fn deref_mut(&mut self) -> &mut Session {
        &mut self.object
    }
}
impl Checkout {
    /// Removes the session from the pool; its share permit is released with this checkout.
    fn take(self) -> Session {
        managed::Object::take(self.object)
    }
    fn pool(&self) -> Option<Pool> {
        managed::Object::pool(&self.object)
    }
}

/// STO-55/OVR-18: a pool's checkout failure streak. A checkout set aside for a periodic
/// component ends a streak in which an ordinary consumer was refused only while the stated
/// share has a free permit: while that share stays exhausted the reservation cannot hide the
/// refusals the alarm reported before it existed, and once it frees, any success ends the
/// streak as before.
#[derive(Default)]
struct Streak {
    started: Option<std::time::Instant>,
    /// D-193: the name under which this streak's alarm is open.
    alarmed: Option<String>,
    ordinary_refused: bool,
    // A reserved checkout succeeded while the stated share was exhausted; on the base that
    // component would have been refused too and retried after the share freed.
    periodic_succeeded: bool,
}
impl Streak {
    /// Records one checkout result; returns the start of a new streak to time its alarm.
    /// `ordinary_free`: the stated share had a free permit when the result was recorded.
    fn record(
        &mut self,
        consumer: Consumer,
        ok: bool,
        ordinary_free: bool,
    ) -> Option<std::time::Instant> {
        if ok {
            if consumer == Consumer::Ordinary || !self.ordinary_refused || ordinary_free {
                if let Some(subject) = self.alarmed.take() {
                    crate::alarm::over("database_checkout_failing", &subject);
                }
                *self = Self::default();
            } else {
                self.periodic_succeeded = true;
            }
            return None;
        }
        self.ordinary_refused |= consumer == Consumer::Ordinary;
        if self.started.is_some() {
            return None;
        }
        let started = std::time::Instant::now();
        self.started = Some(started);
        Some(started)
    }
    /// At the threshold: whether the streak that began at `started` still stands and alarms. One
    /// in which a reserved checkout succeeded while the stated share was exhausted ends here once
    /// the share has a free permit, as that component's retry after the share freed would have
    /// ended it; it is cleared, so the next failure starts a new streak and its own alarm timer.
    fn alarms(&mut self, started: std::time::Instant, ordinary_free: bool) -> bool {
        if self.started != Some(started) {
            return false;
        }
        if self.periodic_succeeded && ordinary_free {
            *self = Self::default();
            return false;
        }
        let subject = format!("{started:?}");
        crate::alarm::open("database_checkout_failing", &subject);
        self.alarmed = Some(subject);
        true
    }
}

tokio::task_local!(static READING: ());
/// API-54, CNF-157: runs a request that only reads. A write transaction asked for inside it is
/// refused before any checkout. Every session starts read-only as well, so a statement outside a
/// write transaction cannot write either.
pub async fn reading<F: Future>(work: F) -> F::Output {
    READING.scope((), work).await
}

/// Separate ordinary read/write pools. Checkout failure starts no transaction (STO-55).
pub struct Store {
    read: Partition,
    write: Partition,
    consumer: Consumer,
    settings: Settings,
    trace: Trace,
    writer: trace::Writer,
    process: Arc<Process>,
    manager: Manager,
    accounting: Option<Arc<accounting::Accounting>>,
    // STO-55/OVR-18: independent read/write failure streaks. A healthy read
    // cannot conceal a saturated write pool; these observers never reconnect.
    read_failure: Arc<Mutex<Streak>>,
    write_failure: Arc<Mutex<Streak>>,
}
impl Store {
    /// A store whose pools hold only the stated ordinary concurrency, for a process that runs
    /// no periodic component.
    pub fn new(
        settings: Settings,
        process: Arc<Process>,
        read_limit: usize,
        write_limit: usize,
        trace: Trace,
    ) -> Result<Self> {
        Self::sized(
            settings,
            process,
            PoolSize::new(read_limit, 0),
            PoolSize::new(write_limit, 0),
            trace,
        )
    }
    /// STO-55: pools sized from the stated concurrency plus one checkout per periodic
    /// component, each share reserved. This handle checks out for the ordinary consumers;
    /// `periodic` gives the handle that checks out from the reservation.
    ///
    /// D-119: `trace` is the process's (`Process::trace`), or a sink this store then gives its
    /// own trace writer thread, which the process's stop and exit wait for. Either way no check
    /// calls a sink on its own thread.
    pub fn sized(
        settings: Settings,
        process: Arc<Process>,
        read: PoolSize,
        write: PoolSize,
        trace: Trace,
    ) -> Result<Self> {
        settings.validate()?;
        ensure!(read.stated > 0 && write.stated > 0, "empty pool budget");
        let writer = if std::ptr::addr_eq(Arc::as_ptr(&trace), Arc::as_ptr(&process.trace())) {
            process.writer().clone()
        } else {
            let writer = trace::Writer::new(trace);
            process.register(writer.clone());
            writer
        };
        let trace = writer.trace();
        let manager = Manager {
            settings: settings.clone(),
            process: process.clone(),
            trace: trace.clone(),
            message_slot: Arc::default(),
        };
        let read = Partition::new(&manager, read, settings.checkout_bound)?;
        let write = Partition::new(&manager, write, settings.checkout_bound)?;
        Ok(Self {
            read,
            write,
            consumer: Consumer::Ordinary,
            manager,
            settings,
            trace,
            writer,
            process,
            accounting: None,
            read_failure: Arc::new(Mutex::new(Streak::default())),
            write_failure: Arc::new(Mutex::new(Streak::default())),
        })
    }
    /// STO-55: the handle a periodic component uses. It shares this store's pools, failure
    /// streaks and COMMIT accounting, and checks out only from the reservation.
    pub fn periodic(&self) -> Result<Self> {
        ensure!(
            self.read.size.periodic + self.write.size.periodic > 0,
            "this store sets aside no checkout for a periodic component"
        );
        Ok(self.sibling(Consumer::Periodic))
    }
    fn sibling(&self, consumer: Consumer) -> Self {
        Self {
            read: self.read.clone(),
            write: self.write.clone(),
            consumer,
            settings: self.settings.clone(),
            trace: self.trace.clone(),
            writer: self.writer.clone(),
            process: self.process.clone(),
            manager: self.manager.clone(),
            accounting: self.accounting.clone(),
            read_failure: self.read_failure.clone(),
            write_failure: self.write_failure.clone(),
        }
    }
    /// D-119: waits until `deadline` at the latest for this store's trace writer to write every
    /// event traced before this call. It holds no checkout and blocks no thread.
    pub async fn flush_trace_until(&self, deadline: tokio::time::Instant) -> bool {
        self.writer.flush_until(deadline).await
    }
    /// STO-55: the read and write pool sizes, stated concurrency and reservation.
    pub fn pool_sizes(&self) -> (PoolSize, PoolSize) {
        (self.read.size, self.write.size)
    }
    async fn checkout(
        &self,
        partition: &Partition,
        failure: &Arc<Mutex<Streak>>,
    ) -> Result<Checkout> {
        let pool = &partition.pool;
        let share = partition.share(self.consumer);
        #[cfg(feature = "store-test-hooks")]
        if share.available_permits() == 0
            || pool.status().available == 0 && pool.status().size == pool.status().max_size
        {
            (self.trace)(json!({"event":"pool_checkout_waiting"}));
        }
        let bound = self.settings.checkout_bound;
        let acquisition = async {
            // STO-55: a consumer first waits for its own share within the whole checkout bound.
            let permit = tokio::time::timeout(bound, share.clone().acquire_owned())
                .await
                .map_err(|_| {
                    let wait =
                        managed::PoolError::<anyhow::Error>::Timeout(managed::TimeoutType::Wait);
                    anyhow::anyhow!("pool checkout/create/check: {wait}")
                })?
                .map_err(|_| anyhow::anyhow!("pool checkout/create/check: pool closed"))?;
            let object = pool.get().await.map_err(|error| match error {
                // STO-55: retain the database reason, SQLSTATE and typed cause.
                managed::PoolError::Backend(error) => error.context("pool checkout/create/check"),
                error => anyhow::anyhow!("pool checkout/create/check: {error}"),
            })?;
            Ok(Checkout {
                object,
                _share: permit,
            })
        };
        if test_defect("checkout") {
            return acquisition.await;
        }
        // STO-55: one bound includes waiting, recycling, construction and admission.
        let result = tokio::time::timeout(bound, acquisition)
            .await
            .context("whole pool checkout deadline (waiting/create/admission)")
            .and_then(|r| r);
        let ordinary_free = partition.ordinary.available_permits() > 0;
        let mut streak = failure.lock().expect("checkout alarm state");
        if let Some(started) = streak.record(self.consumer, result.is_ok(), ordinary_free) {
            let failure = Arc::downgrade(failure);
            let ordinary = partition.ordinary.clone();
            tokio::spawn(async move {
                tokio::time::sleep(Duration::from_secs(2)).await;
                if failure.upgrade().is_some_and(|f| {
                    f.lock()
                        .expect("checkout alarm state")
                        .alarms(started, ordinary.available_permits() > 0)
                }) {
                    let binary = std::env::current_exe().ok();
                    let component = binary
                        .as_ref()
                        .and_then(|p| p.file_name())
                        .and_then(|n| n.to_str())
                        .unwrap_or("component");
                    crate::alarm::alarm(
                        component,
                        "No successful database checkout observed for 2000 ms after a failure; possible database outage or connection exhaustion: follow the saturation recovery runbook",
                        2000,
                    );
                }
            });
        }
        result
    }
    pub async fn read_session(&self) -> Result<Checkout> {
        self.checkout(&self.read, &self.read_failure).await
    }
    pub async fn write_session(&self) -> Result<Checkout> {
        if READING.try_with(|()| ()).is_ok() {
            (self.trace)(json!({"event":"read_asked_for_write_transaction"}));
            anyhow::bail!("a read may not open a write transaction");
        }
        self.checkout(&self.write, &self.write_failure).await
    }

    /// STO-7: repeat SELECT and post-read check on a new session after any failure.
    /// The old value never survives the failed attempt. Two whole-read attempts;
    /// this is not OPS-49's later engine retry policy.
    pub async fn destination(&self, id: i32) -> Result<String> {
        let mut last = None;
        for attempt in 1..=2 {
            // A cancelled attempt drops this guard and discards the physical session.
            let mut attempt_session = DiscardUnlessFinished(Some(self.read_session().await?));
            let session = attempt_session.0.as_ref().expect("attempt session");
            let result = session.destination(id, attempt).await;
            let session = attempt_session.0.take().expect("attempt session");
            match result {
                Ok(value) => return Ok(value),
                Err(error) => {
                    (self.trace)(
                        json!({"event":"destination_discarded","session":session.pid,"attempt":attempt,"at_ns":at_ns()}),
                    );
                    drop(session.take());
                    last = Some(error);
                }
            }
        }
        Err(last.expect("two attempts"))
    }

    /// Discard idle capacity; outstanding objects remain owned until completion.
    pub fn recycle_idle(&self) {
        drop(self.write.pool.retain(|_, _| false));
        drop(self.read.pool.retain(|_, _| false));
    }
    pub fn write_checked_out(&self) -> usize {
        let status = self.write.pool.status();
        status.size - status.available
    }
    pub fn write_available(&self) -> usize {
        self.write.pool.status().available
    }
    pub fn checkout_bound(&self) -> Duration {
        self.settings.checkout_bound
    }
}

pub struct Session {
    client: Arc<Client>,
    protocol: Arc<transport::Protocol>,
    pub pid: i32,
    backend_start: String,
    settings: Settings,
    trace: Trace,
    notices: Arc<Mutex<Diagnostics>>,
    close_driver: Mutex<Option<tokio::sync::oneshot::Sender<()>>>,
    tainted: AtomicBool,
    message_slot: Arc<message::Slot>,
}
impl managed::Manager for Manager {
    type Type = Session;
    type Error = anyhow::Error;
    async fn create(&self) -> Result<Session> {
        ensure!(
            self.process.accepting.load(Ordering::Acquire),
            "store is stopping"
        );
        let mut config = self.settings.connection.clone();
        config
            .keepalives(true)
            .keepalives_idle(self.settings.keepalive_idle)
            .keepalives_interval(self.settings.keepalive_interval)
            .keepalives_retries(self.settings.keepalive_count);
        // A thin TCP observer retains command tags without changing the driver.
        let (host, port) = endpoint(&config)?;
        let protocol = Arc::new(transport::Protocol::default());
        let settings = self.settings.clone();
        let trace = self.trace.clone();
        let connect_protocol = protocol.clone();
        // STO-7: socket registration and authentication use the process reactor,
        // not the runtime that happens to poll pool.get(). Moving a registered
        // socket's driver later would leave its I/O tied to that caller.
        let (client, mut connection) = self
            .process
            .run(async move {
                tokio::time::timeout(settings.call_bound, async {
                    let socket = tokio::net::TcpStream::connect((host.as_str(), port)).await?;
                    socket.set_nodelay(true)?;
                    let reference = socket2::SockRef::from(&socket);
                    reference.set_keepalive(true)?;
                    reference.set_tcp_keepalive(
                        &socket2::TcpKeepalive::new()
                            .with_time(settings.keepalive_idle)
                            .with_interval(settings.keepalive_interval)
                            .with_retries(settings.keepalive_count),
                    )?;
                    ensure!(
                        reference.keepalive()?
                            && reference.tcp_keepalive_time()? == settings.keepalive_idle
                            && reference.tcp_keepalive_interval()? == settings.keepalive_interval
                            && reference.tcp_keepalive_retries()? == settings.keepalive_count,
                        "client keepalive settings did not apply"
                    );
                    trace(json!({"event":"client_keepalives_observed","idle_seconds":reference.tcp_keepalive_time()?.as_secs(),"interval_seconds":reference.tcp_keepalive_interval()?.as_secs(),"count":reference.tcp_keepalive_retries()?}));
                    config
                        .connect_raw(transport::Transport::new(socket, connect_protocol), NoTls)
                        .await
                        .map_err(|error| {
                            let reason = error.as_db_error().map(|db|
                                format!("SQLSTATE {}: {}", db.code().code(), db.message()));
                            let error = anyhow::Error::new(error);
                            match reason { Some(reason) => error.context(reason), None => error }
                        })
                        .context("connect authentication")
                })
                .await
                .context("connect deadline")?
            })
            .await??;
        let notices = Arc::new(Mutex::new(Diagnostics::default()));
        let diagnostics = notices.clone();
        let trace = self.trace.clone();
        let driver_protocol = protocol.clone();
        let (close_driver, mut close) = tokio::sync::oneshot::channel();
        self.process.submit(async move {
            loop {
                let message = tokio::select! {
                    message = poll_fn(|cx| connection.poll_message(cx)) => message,
                    _ = &mut close => { trace(json!({"event":"driver_closed_unused"})); break; }
                };
                match message {
                    Some(Ok(AsyncMessage::Notice(n))) => {
                        let diagnostic=json!({"event":"driver_notice","severity":n.severity(),"sqlstate":n.code().code(),"message":n.message(),"detail":n.detail()});
                        let mut retained = diagnostics.lock().expect("notice lock");
                        if retained.committing && n.severity() == "WARNING" {
                            retained.commit_warning = true;
                        }
                        if retained.values.len() < NOTICE_CAP || test_defect("notices") {
                            retained.values.push(diagnostic.clone());
                        }
                        drop(retained);
                        trace(diagnostic);
                    }
                    Some(Ok(_)) => {},
                    Some(Err(e)) => { trace(json!({"event":"driver_dead","error":e.to_string()})); break; }
                    None => { trace(json!({"event":"driver_closed"})); break; }
                }
            }
            driver_protocol.dead();
        })?;
        let mut session = Session {
            client: Arc::new(client),
            protocol,
            pid: 0,
            backend_start: String::new(),
            settings: self.settings.clone(),
            trace: self.trace.clone(),
            notices,
            close_driver: Mutex::new(Some(close_driver)),
            tainted: AtomicBool::new(false),
            message_slot: self.message_slot.clone(),
        };
        // STO-7: these apply on every new physical session, before admission.
        let s = &session.settings;
        session.query(&format!("SET statement_timeout={}; SET lock_timeout={}; SET idle_in_transaction_session_timeout={}; SET default_transaction_isolation='read committed'; SET search_path=pg_catalog,fixture; SET synchronous_commit=on; SET default_transaction_read_only=on; SET tcp_keepalives_idle={}; SET tcp_keepalives_interval={}; SET tcp_keepalives_count={}",s.statement_ms,s.lock_ms,s.idle_transaction_ms,s.keepalive_idle.as_secs(),s.keepalive_interval.as_secs(),s.keepalive_count)).await?;
        session.pid = session
            .scalar("SELECT pg_backend_pid()::text")
            .await?
            .parse()?;
        session.backend_start = session
            .scalar("SELECT backend_start::text FROM pg_stat_activity WHERE pid=pg_backend_pid()")
            .await?;
        session.check("admission").await?;
        (self.trace)(json!({"event":"session_admitted","session":session.pid,"at_ns":at_ns()}));
        Ok(session)
    }
    async fn recycle(&self, obj: &mut Session, _: &Metrics) -> RecycleResult<anyhow::Error> {
        if !self.process.accepting.load(Ordering::Acquire)
            || obj.client.is_closed()
            || obj.tainted.load(Ordering::Acquire)
        {
            return Err(RecycleError::Message("closed/stopping".into()));
        }
        // No transaction object can return dirty: pre-COMMIT abandonment removes it.
        Ok(())
    }
}
impl Session {
    /// STO-7: deadline-driven closure does not wait for checkout/transaction Drop
    /// or recycling. This is never used by the sent-COMMIT owner.
    fn close(&self) {
        self.tainted.store(true, Ordering::Release);
        if let Some(close) = self.close_driver.lock().expect("driver close lock").take() {
            let _ = close.send(());
        }
    }
    async fn query(&self, sql: &str) -> Result<Vec<SimpleQueryMessage>> {
        if self.tainted.load(Ordering::Acquire) {
            return Err(Unusable("unusable session").into());
        }
        // A caller that drops this future mid-call leaves a reply outstanding; the
        // guard closes the session so recycling rejects it.
        let mut in_flight = CloseUnlessFinished(Some(self));
        let outcome =
            tokio::time::timeout(self.settings.call_bound, self.client.simple_query(sql)).await;
        in_flight.0 = None;
        match outcome {
            Ok(result) => result.context("store query"),
            Err(error) => {
                self.close();
                Err(error).context("pre-COMMIT call deadline")
            }
        }
    }
    async fn scalar(&self, sql: &str) -> Result<String> {
        let messages = self.query(sql).await?;
        for message in messages {
            if let SimpleQueryMessage::Row(row) = message {
                return row
                    .get(0)
                    .map(str::to_owned)
                    .context("unexpected NULL scalar");
            }
        }
        bail!("missing scalar")
    }
    pub async fn ping(&mut self) -> Result<()> {
        ensure!(self.scalar("SELECT 1::text").await? == "1", "ping");
        Ok(())
    }
    pub fn diagnostics(&self) -> Vec<Value> {
        self.notices.lock().expect("notice lock").values.clone()
    }
    pub async fn settings(&mut self) -> Result<Vec<String>> {
        let mut result = Vec::new();
        for name in [
            "statement_timeout",
            "lock_timeout",
            "idle_in_transaction_session_timeout",
            "default_transaction_isolation",
            "search_path",
            "synchronous_commit",
            "tcp_keepalives_idle",
            "tcp_keepalives_interval",
            "tcp_keepalives_count",
            "synchronous_standby_names",
        ] {
            result.push(format!(
                "{name}={}",
                self.scalar(&format!("SHOW {name}")).await?
            ));
        }
        Ok(result)
    }
    /// STO-7: one fixed primary FLUSH target, refreshed implicit statement snapshots.
    /// Only the designated walsender's flush position is evidence, never a commit
    /// or the insertion position. When the first observation falls short, one
    /// flushed WAL message completes any record the target cuts (D-119).
    async fn check(&self, kind: &str) -> Result<()> {
        // STO-54 sensitivity control: an isolated test build admits the engine
        // without its replacement peer. The fixture must observe real startup
        // SQL/SyncRep, rather than count a harness permission as activation.
        if test_defect("w7_no_ack") {
            (self.trace)(
                json!({"event":"test_recovery_admission_bypassed","kind":kind,"session":self.pid}),
            );
            return Ok(());
        }
        let started = std::time::Instant::now();
        let result = tokio::time::timeout(self.settings.check_bound, async {
            let target=self.scalar(&format!("SELECT pg_current_wal_flush_lsn()::text /* store {kind} target */")).await?;
            // pvr-erey: each statement's timing tells a slow session statement from a slow
            // primary flush (the message's reply) or a slow standby (short observations).
            (self.trace)(json!({"event":"check_target","kind":kind,"session":self.pid,"target":target,"elapsed_ms":started.elapsed().as_millis(),"at_ns":at_ns()}));
            let wanted = tokio::sync::Notify::new();
            let observe = async {
                let mut requested = false;
                loop {
                    let polled = std::time::Instant::now();
                    let messages=self.query("SELECT pid::text, usename::text, application_name, host(client_addr), state, sync_state, flush_lsn::text FROM store_guard.sample() /* store poll */").await?;
                    let (statement_ms, observed_at) = (polled.elapsed().as_millis(), at_ns());
                    let rows:Vec<_>=messages.into_iter().filter_map(|m|if let SimpleQueryMessage::Row(r)=m {Some(r)} else {None}).collect();
                    // A missing or invalid observation fails the check at once; only valid
                    // observations below the target keep it polling, until its bound (D-119).
                    ensure!(rows.len()==1,"expected exactly one designated walsender, got {}",rows.len());
                    let values:Vec<_>= (0..7).map(|i|rows[0].get(i).map(str::to_owned).context("unknown replication observation (NULL)")).collect::<Result<_>>()?;
                    (self.trace)(json!({"event":"check_observation","kind":kind,"session":self.pid,"target":target,"observed":values,"elapsed_ms":started.elapsed().as_millis(),"statement_ms":statement_ms,"at_ns":observed_at}));
                    ensure!(values[1]==self.settings.designated_role && values[2]==self.settings.designated_name && values[3]==self.settings.designated_address,"wrong designated identity");
                    ensure!(values[4]=="streaming" && values[5]=="sync","not designated synchronous streaming peer");
                    if lsn(&values[6])? >= lsn(&target)? { return anyhow::Ok(()); }
                    if !requested {
                        // The WAL writer flushes whole pages, so the target can end inside a
                        // record whose tail is not flushed; the standby then reports the end
                        // of the last whole record until more WAL is flushed (D-119). Ask for
                        // one flushed message and keep polling: only a later sender
                        // observation can satisfy the original target.
                        wanted.notify_one();
                        requested = true;
                    }
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            };
            // D-119: the message is written on its own connection while this session keeps
            // observing, so a slow local flush delays no acknowledgement. The check does not
            // wait for it; its end only stops a message not yet sent.
            let message = async {
                wanted.notified().await;
                let _end = message::spawn(
                    self.settings.clone(),
                    self.trace.clone(),
                    self.message_slot.clone(),
                    self.pid,
                    kind.to_owned(),
                );
                std::future::pending::<()>().await
            };
            tokio::select! {
                result = observe => result,
                () = message => unreachable!("the check message future never completes"),
            }
        }).await;
        let deadline = result.is_err();
        if deadline {
            self.close();
        }
        let result = match result.context("read-only check deadline") {
            Ok(inner) => inner,
            Err(error) => Err(error),
        };
        if let Err(error) = &result {
            (self.trace)(
                json!({"event":"check_failed","kind":kind,"session":self.pid,"deadline":deadline,"elapsed_ms":started.elapsed().as_millis(),"error":format!("{error:#}"),"at_ns":at_ns()}),
            );
        }
        result
    }
    async fn destination(&self, id: i32, attempt: u32) -> Result<String> {
        let value=self.scalar(&format!("SELECT destination FROM fixture.destinations WHERE id={id} /* destination SELECT */")).await?;
        (self.trace)(json!({"event":"destination_read","session":self.pid,"attempt":attempt}));
        self.check("post_read").await?;
        (self.trace)(json!({"event":"destination_exposed","session":self.pid,"attempt":attempt}));
        Ok(value)
    }
    #[cfg(feature = "store-test-hooks")]
    pub async fn test_query(&mut self, sql: &str) -> Result<String> {
        self.scalar(sql).await
    }
    #[cfg(feature = "store-test-hooks")]
    pub async fn test_check(&mut self) -> Result<()> {
        self.check("test").await
    }
}
/// This prototype supports one explicit TCP endpoint with TLS disabled.
fn endpoint(config: &Config) -> Result<(String, u16)> {
    ensure!(
        config.get_hosts().len() == 1
            && config.get_ssl_mode() == tokio_postgres::config::SslMode::Disable,
        "store spike requires one direct TCP endpoint with sslmode=disable"
    );
    let tokio_postgres::config::Host::Tcp(host) = config.get_hosts()[0].clone() else {
        bail!("TCP endpoint required");
    };
    Ok((host, config.get_ports().first().copied().unwrap_or(5432)))
}
fn lsn(value: &str) -> Result<u64> {
    let (hi, lo) = value.split_once('/').context("invalid pg_lsn")?;
    Ok((u64::from(u32::from_str_radix(hi, 16)?) << 32) | u64::from(u32::from_str_radix(lo, 16)?))
}

impl Drop for Session {
    fn drop(&mut self) {
        self.close();
    }
}

/// STO-7: closes a session whose pre-COMMIT call was cancelled before it finished.
struct CloseUnlessFinished<'a>(Option<&'a Session>);
impl Drop for CloseUnlessFinished<'_> {
    fn drop(&mut self) {
        if let Some(session) = self.0.take() {
            (session.trace)(json!({"event":"call_cancelled_session_closed","session":session.pid}));
            session.close();
        }
    }
}

/// STO-7: discards a read attempt's checkout unless the attempt finished.
struct DiscardUnlessFinished(Option<Checkout>);
impl Drop for DiscardUnlessFinished {
    fn drop(&mut self) {
        if let Some(checkout) = self.0.take() {
            (checkout.trace)(
                json!({"event":"destination_cancelled_session_discarded","session":checkout.pid}),
            );
            checkout.close();
            drop(checkout.take());
        }
    }
}

/// STO-55: a failed whole checkout, before request BEGIN is submitted.
#[derive(Debug)]
pub struct CheckoutRefused;
impl std::fmt::Display for CheckoutRefused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("pool checkout refused before BEGIN")
    }
}
impl std::error::Error for CheckoutRefused {}

/// STO-7: the session or transaction can run no statement any more.
#[derive(Debug)]
struct Unusable(&'static str);
impl std::fmt::Display for Unusable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for Unusable {}

/// STO-7: pre-COMMIT cancellation or failure closes the physical session before
/// another checkout can use it. This guard never sends a PostgreSQL cancel packet.
pub struct Transaction {
    id: u64,
    checkout: Option<Connection>,
    failed: bool,
    permit: Option<tokio::sync::OwnedSemaphorePermit>,
    pub(crate) tenants: Vec<String>,
    pub(crate) engine_fenced: bool,
}
impl Store {
    pub async fn begin(&self) -> Result<Transaction> {
        self.begin_checked(|| Ok(())).await
    }
    /// OPS-47/50: arbitrate dispatch after every acquisition wait. The returned
    /// short guard covers only the first poll, which submits tokio-postgres's
    /// simple query before waiting for its reply; never hold it across I/O.
    async fn begin_checked<G>(&self, admission: impl FnOnce() -> Result<G>) -> Result<Transaction> {
        let checkout = self.write_session().await.context(CheckoutRefused)?;
        let transaction = Transaction {
            id: next_transaction(),
            checkout: Some(Connection::Pooled(checkout)),
            failed: false,
            permit: None,
            tenants: Vec::new(),
            engine_fenced: false,
        };
        transaction
            .checkout
            .as_ref()
            .expect("checkout")
            .notices
            .lock()
            .expect("notice lock")
            .reset();
        {
            let query = transaction
                .checkout
                .as_ref()
                .expect("checkout")
                .query("BEGIN READ WRITE");
            tokio::pin!(query);
            let mut admission = Some(admission);
            std::future::poll_fn(|cx| {
                if let Some(check) = admission.take() {
                    let _guard = match check() {
                        Ok(guard) => guard,
                        Err(error) => return std::task::Poll::Ready(Err(error)),
                    };
                    query.as_mut().poll(cx)
                } else {
                    query.as_mut().poll(cx)
                }
            })
            .await?;
        }
        Ok(transaction)
    }
}
/// The server's error code in `error`, so that no other module names the database client.
pub fn sqlstate(error: &anyhow::Error) -> Option<&str> {
    error
        .downcast_ref::<tokio_postgres::Error>()?
        .code()
        .map(tokio_postgres::error::SqlState::code)
}
/// OPS-49: whether the store could not do its work, so that the same transaction may succeed later.
/// SQL classes 22 and 23 refuse the data they were given, and refuse it again. An error that never
/// came from the store is no fault of it either.
pub(crate) fn is_fault(error: &anyhow::Error) -> bool {
    if let Some(error) = error.downcast_ref::<tokio_postgres::Error>() {
        return !error
            .code()
            .is_some_and(|code| code.code().starts_with("22") || code.code().starts_with("23"));
    }
    error.is::<tokio::time::error::Elapsed>()
        || error.is::<Unusable>()
        || error.is::<CheckoutRefused>()
}
fn next_transaction() -> u64 {
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);
    NEXT.fetch_add(1, Ordering::Relaxed)
}
impl Transaction {
    pub(crate) fn identity(&self) -> u64 {
        self.id
    }
    fn usable(&self) -> Result<()> {
        if self.failed {
            return Err(Unusable("transaction has a failed/cancelled statement").into());
        }
        Ok(())
    }
    pub fn trace(&self, value: Value) {
        (self.checkout.as_ref().expect("live transaction").trace)(value);
    }
    pub fn session_id(&self) -> i32 {
        self.checkout.as_ref().expect("live transaction").pid
    }
    /// Trusted fixture SQL is absent from production builds. Business statements
    /// are private constants with parameters; callers cannot supply SQL (STO-7).
    #[cfg(feature = "store-test-hooks")]
    pub async fn execute(&mut self, statement: &str) -> Result<u64> {
        self.execute_internal(statement).await
    }
    #[cfg(feature = "store-test-hooks")]
    async fn execute_internal(&mut self, statement: &str) -> Result<u64> {
        self.usable()?;
        self.failed = true;
        let session = self
            .checkout
            .as_ref()
            .ok_or(Unusable("transaction consumed"))?;
        let mut in_flight = CloseUnlessFinished(if test_defect("execute_cancel") {
            None
        } else {
            Some(session)
        });
        let result = tokio::time::timeout(
            session.settings.call_bound,
            session.client.execute(statement, &[]),
        )
        .await;
        in_flight.0 = None;
        match result {
            Ok(Ok(rows)) => {
                self.failed = false;
                Ok(rows)
            }
            Ok(Err(error)) => {
                self.failed = true;
                Err(error).context("transaction statement")
            }
            Err(error) => {
                self.failed = true;
                session.close();
                Err(error).context("pre-COMMIT transaction deadline")
            }
        }
    }
    /// No production caller-SQL surface exists. This hook demonstrates refusal
    /// without parsing or executing even indirect settings functions (STO-7).
    #[cfg(feature = "store-test-hooks")]
    pub async fn test_caller_sql(&mut self, sql: &str) -> Result<()> {
        if test_defect("caller_sql") {
            self.execute(sql).await?;
            return Ok(());
        }
        bail!("caller SQL is not an admitted business statement")
    }
    #[cfg(feature = "store-test-hooks")]
    pub async fn test_scalar(&self, sql: &str) -> Result<String> {
        self.checkout
            .as_ref()
            .ok_or(Unusable("transaction consumed"))?
            .scalar(sql)
            .await
    }
    #[cfg(feature = "store-test-hooks")]
    pub fn test_diagnostics(&self) -> Vec<Value> {
        self.checkout.as_ref().expect("checkout").diagnostics()
    }
    pub async fn rollback(mut self) -> Result<()> {
        self.checkout
            .as_ref()
            .ok_or(Unusable("transaction consumed"))?
            .query(&format!("ROLLBACK /* store transaction {} */", self.id))
            .await?;
        let session = self.checkout.as_ref().expect("checkout");
        (session.trace)(
            json!({"event":"transaction_rollback_acknowledged","transaction":self.id,"session":session.pid,"backend_start":session.backend_start,"ready_status":session.protocol.snapshot().status}),
        );
        self.release(false);
        Ok(())
    }
    fn release(&mut self, discard: bool) {
        if let Some(checkout) = self.checkout.take() {
            let trace = checkout.trace.clone();
            let pid = checkout.pid;
            let backend_start = checkout.backend_start.clone();
            let pool = match &checkout {
                Connection::Pooled(c) => c.pool(),
                _ => None,
            };
            let gate = self.permit.as_ref().map(|p| p.semaphore().clone());
            if discard {
                trace(json!({"event":"precommit_session_discarded","session":pid}));
                checkout.discard();
            } else {
                drop(checkout);
            }
            drop(self.permit.take());
            trace(
                json!({"event":"transaction_resources_released","transaction":self.id,"session":pid,"backend_start":backend_start,"discarded":discard,"component_available":gate.map(|g|g.available_permits()),"pool_available":pool.as_ref().map(|p|p.status().available),"pool_checked_out":pool.as_ref().map(|p|{let s=p.status();s.size-s.available})}),
            );
        }
    }
}
impl Drop for Transaction {
    fn drop(&mut self) {
        self.release(true);
    }
}

// STO-7: diagnostic payload retention is bounded independently of warning safety.
const NOTICE_CAP: usize = 16;
#[derive(Default)]
struct Diagnostics {
    values: Vec<Value>,
    committing: bool,
    commit_warning: bool,
}
impl Diagnostics {
    fn reset(&mut self) {
        self.values.clear();
        self.committing = false;
        self.commit_warning = false;
    }
}
pub fn test_defect(name: &str) -> bool {
    #[cfg(feature = "store-test-hooks")]
    {
        std::env::var("STORE_TEST_DEFECT").as_deref() == Ok(name)
    }
    #[cfg(not(feature = "store-test-hooks"))]
    {
        let _ = name;
        false
    }
}

/// Dedicated adapters share the same transaction and COMMIT owner (STO-7/12/51).
enum Connection {
    Pooled(Checkout),
    Dedicated(Session),
}
impl std::ops::Deref for Connection {
    type Target = Session;
    fn deref(&self) -> &Session {
        match self {
            Self::Pooled(c) => c,
            Self::Dedicated(s) => s,
        }
    }
}
impl Connection {
    fn unpool(self) -> Session {
        match self {
            Self::Pooled(c) => c.take(),
            Self::Dedicated(s) => s,
        }
    }
    fn discard(self) {
        drop(self.unpool());
    }
}
impl Store {
    /// CNF-368/369 isolated fault holder, outside ordinary pools. This deliberately
    /// disables server timeouts only for the test's independently owned session.
    #[cfg(feature = "store-test-hooks")]
    pub async fn test_generation_holder(&self) -> Result<Transaction> {
        let session = self.dedicated().await?;
        session
            .query("SET statement_timeout=0; SET idle_in_transaction_session_timeout=0")
            .await?;
        let mut tx = self.begin_dedicated(session).await?;
        tx.rows(
            "SELECT generation FROM provisiond.startup_generation WHERE singleton FOR SHARE",
            &[],
        )
        .await?;
        Ok(tx)
    }
    async fn dedicated(&self) -> Result<Session> {
        use deadpool::managed::Manager as _;
        self.manager.create().await
    }
    async fn begin_dedicated(&self, session: Session) -> Result<Transaction> {
        let tx = Transaction {
            id: next_transaction(),
            checkout: Some(Connection::Dedicated(session)),
            failed: false,
            permit: None,
            tenants: Vec::new(),
            engine_fenced: false,
        };
        let session = tx.checkout.as_ref().expect("checkout");
        session.notices.lock().expect("notice lock").reset();
        session.query("BEGIN READ WRITE").await?;
        Ok(tx)
    }
}
impl Transaction {
    /// Internal parameterized statements only; never a production caller-SQL API.
    pub async fn rows(
        &mut self,
        sql: &str,
        params: &[Param<'_>],
    ) -> Result<Vec<tokio_postgres::Row>> {
        let bound = self
            .checkout
            .as_ref()
            .ok_or(Unusable("transaction consumed"))?
            .settings
            .call_bound;
        self.rows_bound(sql, params, bound).await
    }
    async fn rows_bound(
        &mut self,
        sql: &str,
        params: &[Param<'_>],
        bound: Duration,
    ) -> Result<Vec<tokio_postgres::Row>> {
        self.usable()?;
        self.failed = true;
        let session = self
            .checkout
            .as_ref()
            .ok_or(Unusable("transaction consumed"))?;
        let mut in_flight = CloseUnlessFinished(Some(session));
        let outcome = tokio::time::timeout(bound, session.client.query(sql, params)).await;
        in_flight.0 = None;
        match outcome {
            Ok(Ok(rows)) => {
                self.failed = false;
                Ok(rows)
            }
            Ok(Err(e)) => Err(e).context("transaction statement"),
            Err(e) => {
                session.close();
                Err(e).context("pre-COMMIT transaction deadline")
            }
        }
    }
    /// Marks the transaction as one that cannot commit, as a failed statement does.
    pub(crate) fn spoil(&mut self, failed: bool) {
        self.failed |= failed;
    }
    /// Rolls back to a savepoint, which clears the failure that followed it.
    pub(crate) async fn undo_to(&mut self, savepoint: &'static str) -> Result<()> {
        self.failed = false;
        self.batch(&format!(
            "ROLLBACK TO SAVEPOINT {savepoint}; RELEASE SAVEPOINT {savepoint}"
        ))
        .await
    }
    pub(crate) async fn batch(&mut self, sql: &str) -> Result<()> {
        self.usable()?;
        self.failed = true;
        self.checkout
            .as_ref()
            .ok_or(Unusable("transaction consumed"))?
            .query(sql)
            .await?;
        self.failed = false;
        Ok(())
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    /// API-54, CNF-157: inside a read the store refuses a write transaction before it connects.
    #[tokio::test]
    async fn a_read_is_refused_a_write_transaction() {
        let traced = Arc::new(Mutex::new(Vec::new()));
        let sink = traced.clone();
        let mut process = Process::new(Arc::new(move |event| sink.lock().unwrap().push(event)));
        let settings = Settings::test_unreachable(Duration::from_millis(50));
        let store = Store::new(settings, process.clone(), 1, 1, process.trace());
        let store = Arc::new(store.expect("store"));
        let begin = async || format!("{:#}", store.component().begin().await.err().expect("none"));
        let (inside, outside) = (reading(begin()).await, begin().await);
        drop(store);
        let owner = Arc::get_mut(&mut process).expect("sole process owner");
        owner.shutdown(Duration::from_secs(2)).await.expect("stop");
        assert!(
            inside.ends_with("a read may not open a write transaction"),
            "{inside}"
        );
        assert!(outside.contains("pool checkout"), "{outside}");
        let asked = json!({"event":"read_asked_for_write_transaction"});
        assert_eq!(
            traced
                .lock()
                .unwrap()
                .iter()
                .filter(|e| **e == asked)
                .count(),
            1
        );
    }

    /// STO-55 (pvr-x13z): an ordinary consumer refused at the checkout bound starts a streak.
    /// While the stated share stays exhausted only an ordinary success ends it, so a reserved
    /// checkout's success cannot hide the refusal; once that share has a free permit, any
    /// success ends it, as every success did before the reservation existed.
    #[test]
    fn a_reserved_success_ends_an_ordinary_refusal_streak_only_once_the_share_frees() {
        let (exhausted, free) = (false, true);
        let mut streak = Streak::default();
        let started = streak.record(Consumer::Ordinary, false, exhausted);
        assert!(started.is_some());
        assert_eq!(streak.record(Consumer::Periodic, true, exhausted), None);
        assert_eq!(
            streak.started, started,
            "a reserved success hid the refusal while the stated share was exhausted"
        );
        assert_eq!(
            streak.record(Consumer::Periodic, false, exhausted),
            None,
            "one alarm per streak"
        );
        assert_eq!(streak.record(Consumer::Ordinary, true, exhausted), None);
        assert_eq!(streak.started, None);
        // The hold ends: the stated share has a free permit, and a reserved success ends it.
        assert!(
            streak
                .record(Consumer::Ordinary, false, exhausted)
                .is_some()
        );
        assert_eq!(streak.record(Consumer::Periodic, true, free), None);
        assert_eq!(
            streak.started, None,
            "a success after the share freed must end the streak"
        );
        // Unchanged for a streak of reserved refusals alone: any success ends it.
        assert!(streak.record(Consumer::Periodic, false, free).is_some());
        assert_eq!(streak.record(Consumer::Periodic, true, exhausted), None);
        assert_eq!(streak.started, None);
        assert!(streak.record(Consumer::Periodic, false, free).is_some());
        assert_eq!(streak.record(Consumer::Ordinary, true, free), None);
        assert_eq!(streak.started, None);
        // A reserved success while the share was exhausted, then the share frees with no further
        // checkout: no alarm at the threshold (the base's component would have retried and won).
        let started = streak
            .record(Consumer::Ordinary, false, exhausted)
            .expect("new streak");
        assert_eq!(streak.record(Consumer::Periodic, true, exhausted), None);
        assert!(
            streak.alarms(started, exhausted),
            "still exhausted: the alarm stands"
        );
        assert!(
            !streak.alarms(started, free),
            "the share freed after a reserved success"
        );
        assert_eq!(streak.started, None, "the held-back streak is ended");
        assert!(
            streak.record(Consumer::Ordinary, false, free).is_some(),
            "a later failure starts a new streak and alarm timer"
        );
        // Without any success the alarm stands, freed share or not, as before.
        let mut quiet = Streak::default();
        let started = quiet
            .record(Consumer::Ordinary, false, exhausted)
            .expect("new streak");
        assert!(quiet.alarms(started, free) && quiet.alarms(started, exhausted));
    }

    /// A held share can time out at either the slot wait or the whole checkout deadline.
    fn share_refused(error: &anyhow::Error) -> bool {
        error.is::<tokio::time::error::Elapsed>()
            || error.to_string().contains(
                "pool checkout/create/check: Timeout occurred while waiting for a slot to become available",
            )
    }

    /// STO-55: each pool preserves both shares when either is fully occupied.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn the_two_shares_reserve_their_checkouts() {
        let trace: Trace = Arc::new(|_| {});
        let mut process = Process::new(trace.clone());
        let bound = Duration::from_millis(100);
        let checked = async {
            let store = Store::sized(
                Settings::test_unreachable(bound),
                process.clone(),
                PoolSize::new(1, 2),
                PoolSize::new(3, 1),
                trace.clone(),
            )?;
            ensure!(
                store.pool_sizes() == (PoolSize::new(1, 2), PoolSize::new(3, 1))
                    && store.write.pool.status().max_size == 4
                    && store.read.pool.status().max_size == 3,
                "pool sizes differ from their concurrency and reservations"
            );
            let periodic = store.periodic()?;
            for (partition, ordinary_count, periodic_count) in
                [(&store.read, 1, 2), (&store.write, 3, 1)]
            {
                let reading = std::ptr::eq(partition, &store.read);
                let session = |s: &Store| {
                    let s = s.sibling(s.consumer);
                    async move {
                        if reading {
                            s.read_session().await.map(|_| ())
                        } else {
                            s.write_session().await.map(|_| ())
                        }
                    }
                };
                for (held, other, permits, count) in [
                    (&store, &periodic, &partition.ordinary, ordinary_count),
                    (&periodic, &store, &partition.periodic, periodic_count),
                ] {
                    let _held = permits.clone().try_acquire_many_owned(count)?;
                    let started = std::time::Instant::now();
                    let Err(refused) = session(held).await else {
                        bail!("checkout succeeded with its share held");
                    };
                    ensure!(share_refused(&refused), "held share: {refused:#}");
                    ensure!(started.elapsed() >= bound, "refused before checkout bound");
                    let Err(passed) = session(other).await else {
                        bail!("connected to an unused test port");
                    };
                    ensure!(
                        passed.chain().any(|cause| {
                            cause.downcast_ref::<std::io::Error>().is_some_and(|err| {
                                err.kind() == std::io::ErrorKind::ConnectionRefused
                            })
                        }),
                        "the other share did not reach the backend: {passed:#}"
                    );
                }
            }
            let tool = Store::new(
                Settings::test_unreachable(bound),
                process.clone(),
                1,
                1,
                trace,
            )?;
            ensure!(
                tool.pool_sizes() == (PoolSize::new(1, 0), PoolSize::new(1, 0))
                    && tool.periodic().is_err(),
                "an unreserved pool supplied a periodic handle"
            );
            Ok::<_, anyhow::Error>(())
        }
        .await;
        let stopped = match Arc::get_mut(&mut process) {
            Some(owner) => owner.shutdown(Duration::from_secs(2)).await,
            None => Err(anyhow::anyhow!("a store still holds the process")),
        };
        if let Err(error) = stopped {
            // Dropping a live Process aborts the test binary, discarding this
            // test's captured panic message with it (pvr-qjqw).
            std::mem::forget(process);
            panic!("store process shutdown: {error:#}; checks: {checked:?}");
        }
        checked.expect("pool shares preserve their checkouts");
    }
}
