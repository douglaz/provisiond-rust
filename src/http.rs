//! Bounded HTTP transport for loopback services and the LNVPS provider.
pub mod grpc;
pub mod status;

use crate::address::Address;
use anyhow::{Context, Result, ensure};
use rustls::{
    DigitallySignedStruct,
    client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier},
    pki_types::{CertificateDer, ServerName, UnixTime, pem::PemObject},
};
use serde_json::{Value, value::RawValue};
use std::{
    collections::BTreeMap,
    io::{Error, ErrorKind},
    net::SocketAddr,
    sync::{Arc, LazyLock},
    time::Duration,
};
use tokio::{
    io::{
        AsyncBufRead, AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt,
        BufReader,
    },
    net::TcpStream,
    time::Instant,
};

static TLS: LazyLock<Arc<rustls::ClientConfig>> = LazyLock::new(|| {
    let roots = rustls::RootCertStore {
        roots: webpki_roots::TLS_SERVER_ROOTS.to_vec(),
    };
    tls_config(roots)
});

fn tls_config(roots: rustls::RootCertStore) -> Arc<rustls::ClientConfig> {
    Arc::new(
        rustls::ClientConfig::builder_with_provider(tls_provider())
            .with_safe_default_protocol_versions()
            .expect("ring supports the default TLS versions")
            .with_root_certificates(roots)
            .with_no_client_auth(),
    )
}

/// SEC-48: the one certificate a configuration pins. No authority, name or date replaces it.
#[derive(Debug)]
struct Pinned {
    certificate: CertificateDer<'static>,
    provider: Arc<rustls::crypto::CryptoProvider>,
}
impl ServerCertVerifier for Pinned {
    fn verify_server_cert(
        &self,
        presented: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        if *presented == self.certificate {
            Ok(ServerCertVerified::assertion())
        } else {
            Err(rustls::CertificateError::ApplicationVerificationFailure.into())
        }
    }
    fn verify_tls12_signature(
        &self,
        message: &[u8],
        certificate: &CertificateDer<'_>,
        signature: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        let algorithms = &self.provider.signature_verification_algorithms;
        rustls::crypto::verify_tls12_signature(message, certificate, signature, algorithms)
    }
    fn verify_tls13_signature(
        &self,
        message: &[u8],
        certificate: &CertificateDer<'_>,
        signature: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        let algorithms = &self.provider.signature_verification_algorithms;
        rustls::crypto::verify_tls13_signature(message, certificate, signature, algorithms)
    }
    fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
        self.provider
            .signature_verification_algorithms
            .supported_schemes()
    }
}

#[allow(
    deprecated,
    reason = "ring is required by the deployment toolchain and has no post-quantum algorithms"
)]
pub(crate) fn tls_provider() -> Arc<rustls::crypto::CryptoProvider> {
    Arc::new(rustls::crypto::ring::default_provider())
}

#[derive(Debug)]
pub enum Endpoint {
    Loopback(SocketAddr),
    Https {
        host: String,
        port: u16,
        server_name: ServerName<'static>,
        tls: Arc<rustls::ClientConfig>,
    },
}

impl Endpoint {
    pub fn parse(base_url: &str) -> Result<Self> {
        Ok(match Address::parse(base_url)? {
            Address::Loopback(address) => Self::Loopback(address),
            Address::Https {
                host,
                port,
                server_name,
            } => Self::Https {
                host,
                port,
                server_name,
                tls: TLS.clone(),
            },
        })
    }

    /// An HTTPS server that is known by its certificate alone.
    pub fn pinned(base_url: &str, certificate: &str) -> Result<Self> {
        let mut endpoint = Self::parse(base_url)?;
        let Self::Https { tls, .. } = &mut endpoint else {
            anyhow::bail!("a pinned certificate needs an HTTPS URL");
        };
        let provider = tls_provider();
        let certificate = CertificateDer::from_pem_slice(certificate.as_bytes())
            .map_err(|_| anyhow::anyhow!("the pinned certificate is not one PEM certificate"))?;
        *tls = Arc::new(
            rustls::ClientConfig::builder_with_provider(provider.clone())
                .with_safe_default_protocol_versions()?
                .dangerous()
                .with_custom_certificate_verifier(Arc::new(Pinned {
                    certificate,
                    provider,
                }))
                .with_no_client_auth(),
        );
        Ok(endpoint)
    }

    pub(crate) fn authority(&self) -> String {
        match self {
            Self::Loopback(address) => address.to_string(),
            Self::Https { host, port, .. } => {
                let host = if host.contains(':') {
                    format!("[{host}]")
                } else {
                    host.clone()
                };
                if *port == 443 {
                    host
                } else {
                    format!("{host}:{port}")
                }
            }
        }
    }

    pub(crate) fn origin(&self) -> String {
        let scheme = if self.is_https() { "https" } else { "http" };
        format!("{scheme}://{}", self.authority())
    }

    pub(crate) fn is_https(&self) -> bool {
        matches!(self, Self::Https { .. })
    }

    #[cfg(test)]
    pub(crate) fn set_test_roots(&mut self, roots: rustls::RootCertStore) {
        let Self::Https { tls, .. } = self else {
            panic!("expected HTTPS")
        };
        *tls = tls_config(roots);
    }
}

pub struct Request {
    pub method: String,
    pub target: String,
    pub headers: BTreeMap<String, String>,
    pub body: Vec<u8>,
}
pub async fn read(stream: &mut TcpStream) -> Result<Request> {
    let mut reader = BufReader::new(stream);
    let (mut request, len) = read_head(&mut reader).await?;
    read_body(&mut reader, &mut request, len, LARGE_BODY).await?;
    Ok(request)
}

pub const LARGE_BODY: usize = 2_097_152;

pub async fn read_head(reader: &mut (impl AsyncBufRead + Unpin)) -> Result<(Request, usize)> {
    let mut head = Vec::new();
    let mut bounded = reader.take(16_384);
    loop {
        ensure!(
            bounded.read_until(b'\n', &mut head).await? > 0,
            "incomplete or oversized HTTP headers"
        );
        if head.ends_with(b"\r\n\r\n") {
            break;
        }
    }
    let text = std::str::from_utf8(&head)?;
    let mut lines = text.split("\r\n");
    let mut start = lines.next().context("request line")?.split(' ');
    let method = start.next().context("method")?.to_owned();
    let target = start.next().context("target")?.to_owned();
    ensure!(
        start.next() == Some("HTTP/1.1")
            && start.next().is_none()
            && target.starts_with('/')
            && !target.contains('#'),
        "unsupported HTTP request line"
    );
    let mut headers = BTreeMap::new();
    for line in lines.filter(|s| !s.is_empty()) {
        let (k, v) = line.split_once(':').context("header")?;
        ensure!(
            !k.is_empty()
                && k.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b)),
            "invalid HTTP header name"
        );
        ensure!(
            v.bytes().all(|b| !b.is_ascii_control() || b == b'\t'),
            "invalid HTTP header value"
        );
        let k = k.to_ascii_lowercase();
        ensure!(
            headers.insert(k, v.trim().to_owned()).is_none(),
            "duplicate HTTP header"
        );
    }
    ensure!(
        !headers.contains_key("transfer-encoding"),
        "chunked requests unsupported in local profile"
    );
    let len = headers
        .get("content-length")
        .map(|v| {
            ensure!(
                !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit()),
                "invalid Content-Length"
            );
            Ok::<_, anyhow::Error>(v.parse::<usize>()?)
        })
        .transpose()?
        .unwrap_or(0);
    Ok((
        Request {
            method,
            target,
            headers,
            body: Vec::new(),
        },
        len,
    ))
}

pub async fn read_body(
    reader: &mut (impl AsyncRead + Unpin),
    request: &mut Request,
    len: usize,
    limit: usize,
) -> Result<()> {
    ensure!(len <= limit, "HTTP body too large");
    let mut chunk = [0; 8192];
    while request.body.len() < len {
        let remaining = (len - request.body.len()).min(chunk.len());
        let received = reader.read(&mut chunk[..remaining]).await?;
        ensure!(received != 0, "incomplete HTTP body");
        request.body.extend_from_slice(&chunk[..received]);
    }
    Ok(())
}
pub async fn respond(
    stream: &mut TcpStream,
    status: u16,
    body: &Value,
    headers: &[(String, String)],
) -> Result<()> {
    let data = body.to_string();
    let mut head = format!(
        "HTTP/1.1 {status} response\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n",
        data.len()
    );
    for (k, v) in headers {
        ensure!(
            !k.contains(['\r', '\n']) && !v.contains(['\r', '\n']),
            "invalid response header"
        );
        head.push_str(&format!("{k}: {v}\r\n"));
    }
    head.push_str("\r\n");
    stream.write_all(head.as_bytes()).await?;
    stream.write_all(data.as_bytes()).await?;
    stream.shutdown().await?;
    Ok(())
}
/// PRV-5/OPS-21: notify the current request synchronously at the status line,
/// before cancellation can interrupt a header or body read.
pub(crate) type StatusObserver<'a> = Option<&'a (dyn Fn() + Sync)>;

/// Simulator transport owns no credential or transaction. Callers hold ExternalCall.
pub async fn call(
    address: SocketAddr,
    method: &str,
    path: &str,
    body: &Value,
    bound: Duration,
) -> Result<Value> {
    let (_, body) = call_with_status(address, method, path, body, bound, None, &mut false).await?;
    Ok(body)
}

/// `sent` is set once a byte of the request may have been handed to the connection (PRV-5).
pub(crate) async fn call_with_status(
    address: SocketAddr,
    method: &str,
    path: &str,
    body: &Value,
    bound: Duration,
    on_accepted: StatusObserver<'_>,
    sent: &mut bool,
) -> Result<(u16, Value)> {
    ensure!(address.ip().is_loopback(), "simulator must use loopback");
    tokio::time::timeout(bound, async {
        let mut stream = TcpStream::connect(address).await?;
        let body = body.to_string();
        let request = format!("{method} {path} HTTP/1.1\r\nHost: simulator\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
        *sent = true;
        stream.write_all(request.as_bytes()).await?;
        let mut bytes = Vec::new();
        let mut reader = BufReader::new(stream.take(2_097_153));
        reader.read_until(b'\n', &mut bytes).await?;
        let line = std::str::from_utf8(&bytes)?.strip_suffix("\r\n").context("simulator status absent")?;
        let mut fields = line.splitn(3, ' ');
        let protocol = fields.next();
        let code = fields.next().filter(|code| code.len() == 3 && code.bytes().all(|b| b.is_ascii_digit()));
        ensure!(matches!(protocol, Some("HTTP/1.0" | "HTTP/1.1")) && fields.next().is_some(), "invalid simulator status line");
        let status: u16 = code.context("invalid simulator status code")?.parse()?;
        if (200..300).contains(&status) && let Some(observe) = on_accepted {
            observe();
        }
        reader.read_to_end(&mut bytes).await?;
        ensure!(bytes.len() <= 2_097_152, "simulator response too large");
        let at = bytes.windows(4).position(|w| w == b"\r\n\r\n").context("simulator reply absent")?;
        std::str::from_utf8(&bytes[..at])?;
        let reply: Value = serde_json::from_slice(&bytes[at+4..])?;
        ensure!(status == 200 || ((400..600).contains(&status) && reply["error"].is_object()), "simulator refused request");
        Ok((status, reply))
    }).await.context("simulator call deadline")?
}

pub(crate) struct ProviderReply {
    pub status: Option<u16>,
    /// Whether a byte of the request may have been handed to the connection.
    pub sent: bool,
    /// The requests left in the provider's rate limit, where a success states them.
    pub remaining: Option<u64>,
    pub body: std::io::Result<Vec<u8>>,
}

/// What a reply has said so far. It outlives a read that fails or runs out of time.
#[derive(Default)]
struct Seen {
    status: Option<u16>,
    remaining: Option<u64>,
}

/// One JSON exchange with a payment node. The status is `None` for a 404, and the body is empty
/// for any other refusal: what a node says about a refusal is not used.
pub async fn call_node(
    endpoint: &Endpoint,
    method: &str,
    target: &str,
    authorization: &[(String, String)],
    body: Option<&Value>,
    bound: Duration,
) -> Result<(Option<u16>, Value)> {
    let request = node_request(endpoint, method, target, authorization, body);
    let deadline = Instant::now() + bound;
    let reply = call_provider(endpoint, &request, deadline, false, None).await;
    let bytes = reply.body.context("payment node call")?;
    let value = if reply.status == Some(200) {
        exact(&bytes).map_err(|_| anyhow::anyhow!("the payment node's answer is not JSON"))?
    } else {
        Value::Null
    };
    Ok((reply.status, value))
}

/// LDG-1: the value, with each number that is no integer as the text that the node wrote.
pub fn exact(bytes: &[u8]) -> serde_json::Result<Value> {
    // The first parse refuses what is nested too deep to walk.
    serde_json::from_slice::<Value>(bytes)?;
    exact_value(serde_json::from_slice(bytes)?)
}

fn exact_value(raw: &RawValue) -> serde_json::Result<Value> {
    let text = raw.get();
    match text.as_bytes()[0] {
        b'{' => serde_json::from_str::<BTreeMap<String, Box<RawValue>>>(text)?
            .into_iter()
            .map(|(name, raw)| Ok((name, exact_value(&raw)?)))
            .collect(),
        b'[' => serde_json::from_str::<Vec<Box<RawValue>>>(text)?
            .iter()
            .map(|raw| exact_value(raw))
            .collect(),
        b'-' | b'0'..=b'9' if text.contains(['.', 'e', 'E']) => Ok(text.into()),
        _ => serde_json::from_str(text),
    }
}

fn node_request(
    endpoint: &Endpoint,
    method: &str,
    target: &str,
    authorization: &[(String, String)],
    body: Option<&Value>,
) -> Request {
    let body = body.map(|v| v.to_string().into_bytes()).unwrap_or_default();
    let mut headers: BTreeMap<_, _> = authorization.iter().cloned().collect();
    headers.insert("Host".into(), endpoint.authority());
    headers.insert("Content-Type".into(), "application/json".into());
    headers.insert("Content-Length".into(), body.len().to_string());
    headers.insert("Connection".into(), "close".into());
    Request {
        method: method.into(),
        target: target.into(),
        headers,
        body,
    }
}

/// What a public read came back with. The body is empty unless the status is in the 200s.
pub(crate) struct PublicReply {
    pub status: u16,
    pub retry_after: Option<String>,
    pub body: Vec<u8>,
}

/// One GET of public data, without a credential. No redirect is followed: it is a status like another.
pub(crate) async fn read_public(
    endpoint: &Endpoint,
    target: &str,
    bound: Duration,
) -> std::io::Result<PublicReply> {
    let head = format!(
        "GET {target} HTTP/1.1\r\nHost: {}\r\nUser-Agent: http-client\r\nAccept: application/json\r\nConnection: close\r\n\r\n",
        endpoint.authority()
    );
    Box::pin(tokio::time::timeout(bound, async {
        match endpoint {
            Endpoint::Loopback(address) => {
                public_exchange(TcpStream::connect(address).await?, &head).await
            }
            Endpoint::Https {
                host,
                port,
                server_name,
                tls,
            } => {
                let stream = TcpStream::connect((host.as_str(), *port)).await?;
                let stream = tokio_rustls::TlsConnector::from(tls.clone())
                    .connect(server_name.clone(), stream)
                    .await
                    .map_err(|_| Error::other("TLS handshake failed"))?;
                public_exchange(stream, &head).await
            }
        }
    }))
    .await
    .unwrap_or_else(|_| Err(Error::from(ErrorKind::TimedOut)))
}

async fn public_exchange(
    mut stream: impl AsyncRead + AsyncWrite + Unpin,
    request: &str,
) -> std::io::Result<PublicReply> {
    stream.write_all(request.as_bytes()).await?;
    stream.flush().await?;
    let mut stream = BufReader::new(stream.take(MAX_PUBLIC));
    let (mut head, mut retry_after, mut line) = (Vec::new(), None, 0);
    while head[line..] != *b"\r\n" {
        line = head.len();
        if stream.read_until(b'\n', &mut head).await? == 0 {
            return Err(Error::from(ErrorKind::UnexpectedEof));
        }
        if let Ok((key, value)) = response_field(head[line..].trim_ascii_end())
            && key.eq_ignore_ascii_case("retry-after")
        {
            retry_after = Some(value.trim().to_owned());
        }
    }
    let mut seen = Seen::default();
    let reply = head.as_slice().chain(stream);
    let body = read_provider_reply_observing(reply, ReplyMode::Status, &mut seen, None).await?;
    Ok(PublicReply {
        // That reader gives no status for a 404 (PRV-12).
        status: seen.status.unwrap_or(404),
        retry_after,
        body,
    })
}

/// A reply without an end: one JSON value on each line, as the node sends them.
pub struct Lines {
    stream: Box<dyn AsyncRead + Send + Sync + Unpin>,
    buffer: Vec<u8>,
    begun: bool,
}

impl Lines {
    /// Sends the request. The node may not answer before its first line, so nothing is read here.
    pub async fn open(
        endpoint: &Endpoint,
        target: &str,
        authorization: &[(String, String)],
        bound: Duration,
    ) -> Result<Self> {
        let Endpoint::Https {
            host,
            port,
            server_name,
            tls,
        } = endpoint
        else {
            anyhow::bail!("a payment node's stream needs HTTPS");
        };
        let request = node_request(endpoint, "GET", target, authorization, None);
        // HTTP/1.0: the lines arrive as they are, without chunks around them.
        let mut head = format!("GET {} HTTP/1.0\r\n", request.target);
        for (key, value) in &request.headers {
            head.push_str(&format!("{key}: {value}\r\n"));
        }
        head.push_str("\r\n");
        tokio::time::timeout(bound, async {
            let stream = TcpStream::connect((host.as_str(), *port)).await?;
            let mut stream = tokio_rustls::TlsConnector::from(tls.clone())
                .connect(server_name.clone(), stream)
                .await?;
            stream.write_all(head.as_bytes()).await?;
            stream.flush().await?;
            Ok(Self {
                stream: Box::new(stream),
                buffer: Vec::new(),
                begun: false,
            })
        })
        .await
        .context("payment node stream deadline")?
    }

    /// The next value. A caller may drop the wait and call again: no byte is lost.
    pub async fn next(&mut self) -> Result<Value> {
        loop {
            if !self.begun
                && let Some(end) = self.buffer.windows(4).position(|w| w == b"\r\n\r\n")
            {
                ensure!(
                    self.buffer.starts_with(b"HTTP/1.0 200 ")
                        || self.buffer.starts_with(b"HTTP/1.1 200 "),
                    "the payment node refused the stream"
                );
                self.buffer.drain(..end + 4);
                self.begun = true;
            }
            if self.begun
                && let Some(end) = self.buffer.iter().position(|b| *b == b'\n')
            {
                let line: Vec<_> = self.buffer.drain(..=end).collect();
                return serde_json::from_slice(&line)
                    .map_err(|_| anyhow::anyhow!("the payment node's stream is not JSON lines"));
            }
            ensure!(
                self.buffer.len() as u64 <= MAX_BODY,
                "payment node line too large"
            );
            let mut part = [0; 8192];
            let read = self.stream.read(&mut part).await?;
            ensure!(read > 0, "the payment node ended the stream");
            self.buffer.extend_from_slice(&part[..read]);
        }
    }
}

/// PRV-5: preserve whether bytes left the client and the final status when known.
pub(crate) async fn call_provider(
    endpoint: &Endpoint,
    request: &Request,
    deadline: Instant,
    confirms_absence: bool,
    on_accepted: StatusObserver<'_>,
) -> ProviderReply {
    let mode = if confirms_absence {
        ReplyMode::Absence
    } else {
        ReplyMode::Status
    };
    provider_exchange(endpoint, request, deadline, mode, on_accepted).await
}

pub(crate) async fn call_provider_json_errors(
    endpoint: &Endpoint,
    request: &Request,
    deadline: Instant,
    on_accepted: StatusObserver<'_>,
) -> ProviderReply {
    provider_exchange(
        endpoint,
        request,
        deadline,
        ReplyMode::JsonErrors,
        on_accepted,
    )
    .await
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ReplyMode {
    Status,
    Absence,
    JsonErrors,
}

async fn provider_exchange(
    endpoint: &Endpoint,
    request: &Request,
    deadline: Instant,
    mode: ReplyMode,
    on_accepted: StatusObserver<'_>,
) -> ProviderReply {
    let mut seen = Seen::default();
    let mut sent = false;
    let body = tokio::time::timeout_at(deadline, async {
        check_deadline(deadline)?;
        // VM absence and hosted requests use HTTP/1.1. Keep HTTP/1.0 for
        // other plaintext requests to avoid chunking on the local stack.
        let version = if mode != ReplyMode::Status || endpoint.is_https() {
            "HTTP/1.1"
        } else {
            "HTTP/1.0"
        };
        let mut head = format!("{} {} {version}\r\n", request.method, request.target);
        for (key, value) in &request.headers {
            head.push_str(&format!("{key}: {value}\r\n"));
        }
        head.push_str("\r\n");
        match endpoint {
            Endpoint::Loopback(address) => {
                let stream = TcpStream::connect(address).await?;
                exchange(
                    stream,
                    [head.as_bytes(), &request.body],
                    deadline,
                    mode,
                    &mut sent,
                    &mut seen,
                    on_accepted,
                )
                .await
            }
            Endpoint::Https {
                host,
                port,
                server_name,
                tls,
            } => {
                Box::pin(async {
                    // Keep TLS state off the stack of nested engine futures,
                    // including when an order uses the loopback TCP branch.
                    let stream = TcpStream::connect((host.as_str(), *port)).await?;
                    let stream = tokio_rustls::TlsConnector::from(tls.clone())
                        .connect(server_name.clone(), stream)
                        .await
                        .map_err(|_| Error::other("provider TLS handshake failed"))?;
                    exchange(
                        stream,
                        [head.as_bytes(), &request.body],
                        deadline,
                        mode,
                        &mut sent,
                        &mut seen,
                        on_accepted,
                    )
                    .await
                })
                .await
            }
        }
    })
    .await
    .unwrap_or_else(|_| Err(Error::from(ErrorKind::TimedOut)));
    ProviderReply {
        status: seen.status,
        sent,
        remaining: seen.remaining,
        body,
    }
}

fn check_deadline(deadline: Instant) -> std::io::Result<()> {
    if Instant::now() >= deadline {
        return Err(Error::from(ErrorKind::TimedOut));
    }
    Ok(())
}

async fn exchange(
    mut stream: impl AsyncRead + AsyncWrite + Unpin,
    buffers: [&[u8]; 2],
    deadline: Instant,
    mode: ReplyMode,
    sent: &mut bool,
    seen: &mut Seen,
    on_accepted: StatusObserver<'_>,
) -> std::io::Result<Vec<u8>> {
    use std::{future::poll_fn, pin::Pin};

    for mut remaining in buffers {
        while !remaining.is_empty() {
            let written = poll_fn(|cx| {
                // PRV-5: readiness can resume after the timer has expired.
                check_deadline(deadline)?;
                // With TLS, a write can fail after part of its record reached the connection.
                *sent = true;
                Pin::new(&mut stream).poll_write(cx, remaining)
            })
            .await?;
            if written == 0 {
                return Err(Error::from(ErrorKind::WriteZero));
            }
            remaining = &remaining[written..];
        }
    }
    poll_fn(|cx| {
        check_deadline(deadline)?;
        Pin::new(&mut stream).poll_flush(cx)
    })
    .await?;
    read_provider_reply_observing(stream, mode, seen, on_accepted).await
}

const MAX_HEADERS: u64 = 16_384;
const MAX_BODY: u64 = 2_097_152;
/// A public reply, its headers included. The largest that is read here is one minute of trades.
const MAX_PUBLIC: u64 = 65_536;

fn invalid_response() -> Error {
    Error::new(ErrorKind::InvalidData, "invalid provider HTTP response")
}

fn response_field(line: &[u8]) -> std::io::Result<(&str, &str)> {
    let header = std::str::from_utf8(line).map_err(|_| invalid_response())?;
    let (key, value) = header.split_once(':').ok_or_else(invalid_response)?;
    if key.is_empty()
        || !key
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^`_|~".contains(&b))
        || value.bytes().any(|b| b.is_ascii_control() && b != b'\t')
    {
        return Err(invalid_response());
    }
    Ok((key, value))
}

#[cfg(test)]
async fn read_provider_reply(
    stream: impl AsyncRead + Unpin,
    confirms_absence: bool,
    status: &mut Option<u16>,
) -> std::io::Result<Vec<u8>> {
    let mut seen = Seen::default();
    let mode = if confirms_absence {
        ReplyMode::Absence
    } else {
        ReplyMode::Status
    };
    let reply = read_provider_reply_observing(stream, mode, &mut seen, None).await;
    *status = seen.status;
    reply
}

async fn read_provider_reply_observing(
    stream: impl AsyncRead + Unpin,
    mode: ReplyMode,
    seen: &mut Seen,
    on_accepted: StatusObserver<'_>,
) -> std::io::Result<Vec<u8>> {
    let invalid = invalid_response;
    let mut stream = BufReader::new(stream).take(MAX_HEADERS);
    let mut line = Vec::new();
    stream.read_until(b'\n', &mut line).await?;
    if !line.ends_with(b"\r\n") {
        return Err(Error::from(ErrorKind::UnexpectedEof));
    }
    let start = std::str::from_utf8(&line[..line.len() - 2]).map_err(|_| invalid())?;
    let mut parts = start.splitn(3, ' ');
    let version = parts.next();
    if !matches!(version, Some("HTTP/1.0" | "HTTP/1.1")) {
        return Err(invalid());
    }
    let is_http11 = version == Some("HTTP/1.1");
    let code = parts
        .next()
        .filter(|p| p.len() == 3 && p.bytes().all(|b| b.is_ascii_digit()))
        .and_then(|p| p.parse().ok())
        .filter(|code| (200..600).contains(code))
        .ok_or_else(invalid)?;
    if code != 404 {
        seen.status = Some(code);
        if (200..300).contains(&code)
            && let Some(accepted) = on_accepted
        {
            accepted();
        }
    } else if mode != ReplyMode::Status {
        // PRV-12: require the status separator and reject controls in the reason phrase.
        let reason = parts.next().ok_or_else(invalid)?;
        if !is_http11
            || reason
                .bytes()
                .any(|byte| byte.is_ascii_control() && byte != b'\t')
        {
            return Err(invalid());
        }
    }
    if code != 404
        && !(200..300).contains(&code)
        && !(mode == ReplyMode::JsonErrors && matches!(code, 403 | 409 | 412))
    {
        // PRV-7: an HTTP error needs only the status. Discard all provider text.
        return Ok(Vec::new());
    }

    let has_no_body = matches!(code, 204 | 205);
    let mut length = None;
    let mut chunked = false;
    loop {
        line.clear();
        stream.read_until(b'\n', &mut line).await?;
        if line == b"\r\n" {
            break;
        }
        if !line.ends_with(b"\r\n") {
            return Err(if stream.limit() == 0 {
                invalid()
            } else {
                Error::from(ErrorKind::UnexpectedEof)
            });
        }
        // PRV-12: malformed fields cannot turn a framed 404 into a close-delimited one.
        let (key, value) = response_field(&line[..line.len() - 2])?;
        if key.eq_ignore_ascii_case("transfer-encoding") {
            if has_no_body
                || !is_http11
                || chunked
                || !value
                    .trim_matches([' ', '\t'])
                    .eq_ignore_ascii_case("chunked")
            {
                return Err(invalid());
            }
            chunked = true;
        }
        if key.eq_ignore_ascii_case("ratelimit-remaining") {
            seen.remaining = value.trim().parse().ok();
        }
        if key.eq_ignore_ascii_case("content-length") {
            let value = if code == 404 {
                let digits = value.trim_matches([' ', '\t']);
                if !digits.bytes().all(|b| b.is_ascii_digit()) {
                    return Err(invalid());
                }
                digits
            } else {
                value.trim()
            };
            let len = value.parse::<u64>().map_err(|_| invalid())?;
            if length.replace(len).is_some() || len > MAX_BODY {
                return Err(invalid());
            }
        }
    }
    if chunked {
        if length.is_some() {
            return Err(invalid());
        }
        let mut body = read_chunked(stream.into_inner()).await?;
        // PRV-12: the last chunk ends the reply as surely as a length does.
        if code == 404 {
            seen.status = Some(code);
            if mode != ReplyMode::JsonErrors {
                body.clear();
            }
        }
        return Ok(body);
    }
    let mut body = Vec::new();
    let length = if has_no_body { Some(0) } else { length };
    stream
        .into_inner()
        .take(length.unwrap_or(MAX_BODY + 1))
        .read_to_end(&mut body)
        .await?;
    if length.is_some_and(|len| body.len() as u64 != len) {
        return Err(Error::from(ErrorKind::UnexpectedEof));
    }
    if body.len() as u64 > MAX_BODY {
        return Err(invalid());
    }
    // PRV-12: a 404 can prove the resource gone only with complete framing.
    if code == 404 {
        seen.status = Some(code);
        if mode != ReplyMode::JsonErrors {
            body.clear();
        }
    }
    Ok(body)
}

// PRV-5: bound decoded data and framing separately, including the final trailers.
async fn read_chunked(mut stream: impl AsyncBufRead + Unpin) -> std::io::Result<Vec<u8>> {
    let mut body = Vec::new();
    let mut line = Vec::new();
    let mut framing = MAX_HEADERS;
    loop {
        read_chunk_line(&mut stream, &mut line, &mut framing).await?;
        let header = std::str::from_utf8(&line).map_err(|_| invalid_response())?;
        let digits = match header.split_once(';') {
            Some((digits, _)) => digits.trim_end_matches([' ', '\t']),
            None => header,
        };
        if !digits.bytes().all(|byte| byte.is_ascii_hexdigit())
            || header
                .bytes()
                .any(|byte| byte.is_ascii_control() && byte != b'\t')
        {
            return Err(invalid_response());
        }
        let size = usize::from_str_radix(digits, 16).map_err(|_| invalid_response())?;
        if size == 0 {
            break;
        }
        let start = body.len();
        if size > MAX_BODY as usize - start || framing < 2 {
            return Err(invalid_response());
        }
        body.resize(start + size, 0);
        stream.read_exact(&mut body[start..]).await?;
        let mut end = [0; 2];
        stream.read_exact(&mut end).await?;
        if end != *b"\r\n" {
            return Err(invalid_response());
        }
        framing -= 2;
    }
    loop {
        read_chunk_line(&mut stream, &mut line, &mut framing).await?;
        if line.is_empty() {
            return Ok(body);
        }
        let (key, _) = response_field(&line)?;
        if key.eq_ignore_ascii_case("content-length")
            || key.eq_ignore_ascii_case("transfer-encoding")
        {
            return Err(invalid_response());
        }
    }
}

async fn read_chunk_line(
    stream: &mut (impl AsyncBufRead + Unpin),
    line: &mut Vec<u8>,
    framing: &mut u64,
) -> std::io::Result<()> {
    line.clear();
    let read = stream.take(*framing).read_until(b'\n', line).await?;
    *framing -= read as u64;
    if !line.ends_with(b"\r\n") {
        return Err(if *framing == 0 || line.ends_with(b"\n") {
            invalid_response()
        } else {
            Error::from(ErrorKind::UnexpectedEof)
        });
    }
    line.truncate(line.len() - 2);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const CHUNKED_OK: &[u8] = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: ChuNkEd\r\n\r\n";

    #[test]
    fn loopback_http_accepts_aliases_with_explicit_ports() {
        let endpoint = Endpoint::parse("http://127.0.0.2:8080").unwrap();
        assert_eq!(endpoint.origin(), "http://127.0.0.2:8080");
        assert!(Endpoint::parse("http://192.0.2.1:8080").is_err());
        assert!(Endpoint::parse("http://127.0.0.2").is_err());
    }

    #[tokio::test]
    async fn prv5_chunked_ok_decodes_across_reads() {
        let (mut writer, reader) = tokio::io::duplex(7);
        let send = async {
            writer.write_all(CHUNKED_OK).await?;
            writer
                .write_all(b"3\r\nabc\r\n2\r\nde\r\n0\r\nX-Trailer: value\r\n\r\n")
                .await
        };
        let mut status = None;
        let (reply, sent) = tokio::join!(read_provider_reply(reader, false, &mut status), send);
        assert_eq!(reply.unwrap(), b"abcde");
        assert_eq!(status, Some(200));
        sent.unwrap();
    }

    #[tokio::test]
    async fn prv5_chunked_payload_and_overhead_are_bounded() {
        let mut max = CHUNKED_OK.to_vec();
        max.extend(b"1\r\na\r\n1fffff\r\n");
        max.resize(max.len() + 2_097_151, b'b');
        max.extend(b"\r\n0\r\n\r\n");
        let body = read_provider_reply(max.as_slice(), false, &mut None)
            .await
            .unwrap();
        assert_eq!(body.len(), 2_097_152);

        for chunks in [
            b"1\r\na\r\n200000\r\n".to_vec(),
            b"1\r\na\r\n".repeat(16_384),
        ] {
            let mut reply = CHUNKED_OK.to_vec();
            reply.extend(chunks);
            let error = read_provider_reply(reply.as_slice(), false, &mut None)
                .await
                .unwrap_err();
            assert_eq!(error.kind(), ErrorKind::InvalidData);
        }
    }

    #[tokio::test]
    async fn prv5_rejects_malformed_chunked_success() {
        for bytes in [
            "+1\r\na\r\n0\r\n\r\n",
            "x\r\n",
            "1\na\r\n0\r\n\r\n",
            "1\r\na\n0\r\n\r\n",
            "1\r\na\r\n",
            "0\r\n",
        ] {
            let mut reply = CHUNKED_OK.to_vec();
            reply.extend(bytes.as_bytes());
            assert!(
                read_provider_reply(reply.as_slice(), false, &mut None)
                    .await
                    .is_err(),
                "{bytes:?}"
            );
        }
    }

    #[tokio::test]
    async fn prv5_rejects_chunked_no_content() {
        for code in [204, 205] {
            let response = format!(
                "HTTP/1.1 {code} No Content\r\nTransfer-Encoding: chunked\r\n\r\n1\r\na\r\n0\r\n\r\n"
            );
            let error = read_provider_reply(response.as_bytes(), false, &mut None)
                .await
                .unwrap_err();
            assert_eq!(error.kind(), ErrorKind::InvalidData);
        }
    }

    #[tokio::test]
    async fn prv5_prv12_rejects_ambiguous_or_unsupported_transfer_encoding() {
        for headers in [
            "Transfer-Encoding: chunked\r\nContent-Length: 0",
            "Content-Length: 0\r\nTransfer-Encoding: chunked",
            "Transfer-Encoding: gzip, chunked",
            "Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked",
        ] {
            let response = format!("HTTP/1.1 200 OK\r\n{headers}\r\n\r\n0\r\n\r\n");
            assert!(
                read_provider_reply(response.as_bytes(), false, &mut None)
                    .await
                    .is_err(),
                "{headers}"
            );
        }
        // PRV-12: a chunked 404 proves absence only with its last chunk.
        for (ending, expected) in [("", None), ("0\r\n\r\n", Some(404))] {
            let response = format!(
                "HTTP/1.1 404 Missing\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nx\r\n{ending}"
            );
            let mut status = None;
            let reply = read_provider_reply(response.as_bytes(), true, &mut status).await;
            assert_eq!((reply.is_ok(), status), (expected.is_some(), expected));
        }
    }
}
