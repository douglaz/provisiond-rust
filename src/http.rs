//! Bounded HTTP transport for loopback services and the LNVPS provider.
use anyhow::{Context, Result, ensure};
use rustls::pki_types::ServerName;
use serde_json::Value;
use std::{
    collections::BTreeMap,
    io::{Error, ErrorKind},
    net::{Ipv4Addr, Ipv6Addr, SocketAddr},
    sync::{Arc, LazyLock},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader},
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

#[allow(
    deprecated,
    reason = "ring is required by the deployment toolchain and has no post-quantum algorithms"
)]
pub(crate) fn tls_provider() -> Arc<rustls::crypto::CryptoProvider> {
    Arc::new(rustls::crypto::ring::default_provider())
}

pub(crate) enum Endpoint {
    Loopback(SocketAddr),
    Https {
        host: String,
        port: u16,
        server_name: ServerName<'static>,
        tls: Arc<rustls::ClientConfig>,
    },
}

impl Endpoint {
    pub(crate) fn parse(base_url: &str) -> Result<Self> {
        let (scheme, authority) = base_url.split_once("://").context("URL scheme")?;
        let authority = authority.strip_suffix('/').unwrap_or(authority);
        if scheme == "http" {
            let address = loopback(authority)?;
            ensure!(
                address.ip() == Ipv4Addr::LOCALHOST || address.ip() == Ipv6Addr::LOCALHOST,
                "expected a localhost address"
            );
            return Ok(Self::Loopback(address));
        }
        ensure!(scheme == "https", "expected an HTTPS URL");
        let (host, port) = if let Some(ip) = authority.strip_prefix('[') {
            let (ip, suffix) = ip.split_once(']').context("IPv6 URL host")?;
            let ip: Ipv6Addr = ip.parse()?;
            let port = match suffix {
                "" => 443,
                suffix => parse_port(suffix.strip_prefix(':').context("HTTPS URL port")?)?,
            };
            (ip.to_string(), port)
        } else {
            let (host, port) = match authority.split_once(':') {
                Some((host, port)) => (host, parse_port(port)?),
                None => (authority, 443),
            };
            ensure!(
                !host.is_empty()
                    && host
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-'),
                "invalid HTTPS URL host"
            );
            (host.to_ascii_lowercase(), port)
        };
        let server_name = ServerName::try_from(host.clone())?;
        Ok(Self::Https {
            host,
            port,
            server_name,
            tls: TLS.clone(),
        })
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

fn parse_port(port: &str) -> Result<u16> {
    ensure!(
        port.bytes().all(|byte| byte.is_ascii_digit()),
        "invalid HTTPS port"
    );
    let port = port.parse()?;
    ensure!(port != 0, "invalid HTTPS port");
    Ok(port)
}
pub struct Request {
    pub method: String,
    pub target: String,
    pub headers: BTreeMap<String, String>,
    pub body: Vec<u8>,
}
pub fn loopback(value: &str) -> Result<SocketAddr> {
    let a: SocketAddr = value.parse()?;
    ensure!(
        a.ip().is_loopback() && a.port() > 0,
        "listener must be loopback with an explicit port"
    );
    Ok(a)
}
pub async fn read(stream: &mut TcpStream) -> Result<Request> {
    let mut head = Vec::new();
    let mut b = [0];
    while !head.ends_with(b"\r\n\r\n") {
        ensure!(head.len() < 16384, "HTTP headers too large");
        ensure!(stream.read(&mut b).await? == 1, "incomplete HTTP headers");
        head.push(b[0]);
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
        .map(|v| v.parse::<usize>())
        .transpose()?
        .unwrap_or(0);
    ensure!(len <= 2_097_152, "HTTP body too large");
    let mut body = vec![0; len];
    stream.read_exact(&mut body).await?;
    Ok(Request {
        method,
        target,
        headers,
        body,
    })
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
/// Simulator transport owns no credential or transaction. Callers hold ExternalCall.
pub(crate) async fn call(
    address: SocketAddr,
    method: &str,
    path: &str,
    body: &Value,
    bound: Duration,
) -> Result<Value> {
    ensure!(address.ip().is_loopback(), "simulator must use loopback");
    tokio::time::timeout(bound,async{
  let mut s=TcpStream::connect(address).await?;let body=body.to_string();s.write_all(format!("{method} {path} HTTP/1.1\r\nHost: simulator\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",body.len()).as_bytes()).await?;
  let mut bytes=Vec::new();s.take(2_097_153).read_to_end(&mut bytes).await?;ensure!(bytes.len()<=2_097_152,"simulator response too large");
  let at=bytes.windows(4).position(|w|w==b"\r\n\r\n").context("simulator reply absent")?;
  let header=std::str::from_utf8(&bytes[..at])?;ensure!(header.starts_with("HTTP/1.1 200 ")||header.starts_with("HTTP/1.0 200 "),"simulator refused request");
  Ok(serde_json::from_slice(&bytes[at+4..])?)
 }).await.context("simulator call deadline")?
}

pub(crate) struct ProviderReply {
    pub status: Option<u16>,
    pub sent: bool,
    pub body: std::io::Result<Vec<u8>>,
}

/// PRV-5: preserve whether bytes left the client and the final status when known.
pub(crate) async fn call_provider(
    endpoint: &Endpoint,
    request: &Request,
    deadline: Instant,
    confirms_absence: bool,
) -> ProviderReply {
    let mut status = None;
    let mut sent = false;
    let body = tokio::time::timeout_at(deadline, async {
        check_deadline(deadline)?;
        // VM absence and hosted requests use HTTP/1.1. Keep HTTP/1.0 for
        // other plaintext requests to avoid chunking on the local stack.
        let version = if confirms_absence || endpoint.is_https() {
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
                    confirms_absence,
                    &mut sent,
                    &mut status,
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
                        confirms_absence,
                        &mut sent,
                        &mut status,
                    )
                    .await
                })
                .await
            }
        }
    })
    .await
    .unwrap_or_else(|_| Err(Error::from(ErrorKind::TimedOut)));
    ProviderReply { status, sent, body }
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
    confirms_absence: bool,
    sent: &mut bool,
    status: &mut Option<u16>,
) -> std::io::Result<Vec<u8>> {
    use std::{future::poll_fn, pin::Pin};

    for mut remaining in buffers {
        while !remaining.is_empty() {
            let written = poll_fn(|cx| {
                // PRV-5: readiness can resume after the timer has expired.
                check_deadline(deadline)?;
                Pin::new(&mut stream).poll_write(cx, remaining)
            })
            .await?;
            if written == 0 {
                return Err(Error::from(ErrorKind::WriteZero));
            }
            // With TLS, bytes accepted by the stream can reach the peer on flush.
            *sent = true;
            remaining = &remaining[written..];
        }
    }
    poll_fn(|cx| {
        check_deadline(deadline)?;
        Pin::new(&mut stream).poll_flush(cx)
    })
    .await?;
    read_provider_reply(stream, confirms_absence, status).await
}

async fn read_provider_reply(
    stream: impl AsyncRead + Unpin,
    confirms_absence: bool,
    status: &mut Option<u16>,
) -> std::io::Result<Vec<u8>> {
    const MAX_HEADERS: u64 = 16_384;
    const MAX_BODY: u64 = 2_097_152;
    let invalid = || Error::new(ErrorKind::InvalidData, "invalid provider HTTP response");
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
    let code = parts
        .next()
        .filter(|p| p.len() == 3 && p.bytes().all(|b| b.is_ascii_digit()))
        .and_then(|p| p.parse().ok())
        .filter(|code| (200..600).contains(code))
        .ok_or_else(invalid)?;
    if code != 404 {
        *status = Some(code);
    } else if confirms_absence {
        // PRV-12: require the status separator and reject controls in the reason phrase.
        let reason = parts.next().ok_or_else(invalid)?;
        if version != Some("HTTP/1.1")
            || reason
                .bytes()
                .any(|byte| byte.is_ascii_control() && byte != b'\t')
        {
            return Err(invalid());
        }
    }
    if code != 404 && !(200..300).contains(&code) {
        // PRV-7: an HTTP error needs only the status. Discard all provider text.
        return Ok(Vec::new());
    }

    let mut length = None;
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
        let header = std::str::from_utf8(&line[..line.len() - 2]).map_err(|_| invalid())?;
        let (key, value) = header.split_once(':').ok_or_else(invalid)?;
        // PRV-12: malformed fields cannot turn a framed 404 into a close-delimited one.
        if code == 404
            && (key.is_empty()
                || !key
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^`_|~".contains(&b))
                || value.bytes().any(|b| b.is_ascii_control() && b != b'\t'))
        {
            return Err(invalid());
        }
        if key.eq_ignore_ascii_case("transfer-encoding") {
            return Err(invalid());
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
    let mut body = Vec::new();
    let has_no_body = matches!(code, 204 | 205);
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
        *status = Some(code);
        body.clear();
    }
    Ok(body)
}
