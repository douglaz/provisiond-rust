//! OVR-18, D-193: the read-only status page of each component, on a port of its own.
//! `/live` says only that the process runs, so that no node, provider or database restarts it.
use super::{read, respond};
use anyhow::{Context, Result};
use chrono::{DateTime, Utc};
use futures_util::{StreamExt, stream::FuturesUnordered};
use serde_json::{Value, json};
use std::{net::SocketAddr, sync::Mutex, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
};

const LISTEN: &str = "PROVISIOND_STATUS_LISTEN";
const CLIENTS: usize = 16;
const DEADLINE: Duration = Duration::from_secs(5);
const PEER: Duration = Duration::from_secs(2);
const MAX_PEER: u64 = 65_536;

static ROUND: Mutex<Option<DateTime<Utc>>> = Mutex::new(None);

/// The engine calls this after each complete round without an error.
pub fn round_completed() {
    *ROUND.lock().expect("engine round") = Some(Utc::now());
}

/// What the engine knows by itself. The API's page takes it in.
pub fn engine_page() -> Value {
    json!({"last_round":*ROUND.lock().expect("engine round"),"alarms":crate::alarm::open_kinds()})
}

/// The page is off unless its address is set.
pub async fn listen() -> Result<Option<TcpListener>> {
    if std::env::var_os(LISTEN).is_none() {
        return Ok(None);
    }
    let address: SocketAddr = crate::environment::var(LISTEN)?
        .parse()
        .with_context(|| format!("{LISTEN} must be a socket address"))?;
    Ok(Some(TcpListener::bind(address).await.context(LISTEN)?))
}

/// Never returns. A page that is not healthy has the status 503, for a reader that looks at nothing else.
pub async fn serve<F: Future<Output = Value>>(listener: Option<TcpListener>, page: impl Fn() -> F) {
    let Some(listener) = listener else {
        return std::future::pending().await;
    };
    let mut clients = FuturesUnordered::new();
    loop {
        tokio::select! {
            accepted = listener.accept(), if clients.len() < CLIENTS => match accepted {
                Ok((stream, _)) => clients.push(tokio::time::timeout(DEADLINE, answer(stream, &page))),
                Err(_) => tokio::time::sleep(Duration::from_millis(100)).await,
            },
            Some(_) = clients.next(), if !clients.is_empty() => {}
        }
    }
}

async fn answer<F: Future<Output = Value>>(
    mut stream: TcpStream,
    page: impl Fn() -> F,
) -> Result<()> {
    let request = read(&mut stream).await?;
    let (status, body) = match (request.method.as_str(), request.target.as_str()) {
        ("GET", "/live") => (200, json!({"live":true})),
        ("GET", "/status") => {
            let body = page().await;
            (if body["healthy"] == false { 503 } else { 200 }, body)
        }
        _ => (404, json!({"error":"not found"})),
    };
    respond(&mut stream, status, &body, &[]).await
}

/// The page of the other component. It holds no secret and gets none.
pub async fn peer(address: &str) -> Result<Value> {
    tokio::time::timeout(PEER, async {
        let mut stream = TcpStream::connect(address).await?;
        let request = "GET /status HTTP/1.1\r\nHost: status\r\nConnection: close\r\n\r\n";
        stream.write_all(request.as_bytes()).await?;
        let mut reply = String::new();
        stream.take(MAX_PEER).read_to_string(&mut reply).await?;
        let (head, body) = reply.split_once("\r\n\r\n").context("no reply")?;
        anyhow::ensure!(head.starts_with("HTTP/1.1 200 "), "refused");
        Ok(serde_json::from_str(body)?)
    })
    .await?
}
