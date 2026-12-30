//! Bounded unary gRPC over an authenticated HTTP/2 connection.
use super::{Address, Pinned, tls_provider};
use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use rustls::pki_types::{CertificateDer, ServerName, pem::PemObject};
use std::{sync::Arc, time::Duration};
use tokio::{net::TcpStream, task::JoinHandle};
use tokio_rustls::TlsConnector;

const CALL: Duration = Duration::from_secs(2);
const MAX_RESPONSE: usize = 262_144;
const MAX_REQUEST: usize = 8_192;

#[derive(Debug)]
pub struct Unreachable;
impl std::fmt::Display for Unreachable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("LND is unreachable within the gRPC deadline")
    }
}
impl std::error::Error for Unreachable {}

#[derive(Debug)]
pub struct ReplyTooLarge;
impl std::fmt::Display for ReplyTooLarge {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("LND gRPC reply too large")
    }
}
impl std::error::Error for ReplyTooLarge {}

#[derive(Debug)]
pub struct Status {
    code: u32,
    permission_denied: bool,
    starting: bool,
}
impl Status {
    pub fn permission_denied(&self) -> bool {
        self.permission_denied
    }

    /// LND knows no invoice with this payment hash. An older LND answers with another code.
    pub fn not_found(&self) -> bool {
        self.code == 5
    }

    pub fn unavailable(&self) -> bool {
        matches!(self.code, 4 | 14) || self.starting
    }
}
impl std::fmt::Display for Status {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "LND gRPC status {}", self.code)
    }
}
impl std::error::Error for Status {}

pub struct Endpoint {
    host: String,
    port: u16,
    authority: String,
    name: ServerName<'static>,
    tls: TlsConnector,
}

impl Endpoint {
    pub fn pinned(address: &str, server_name: &str, pem: &[u8]) -> Result<Self> {
        ensure!(
            !address.contains('/'),
            "LND gRPC address must be a host and port"
        );
        let Address::Https { host, port, .. } =
            Address::parse(&format!("https://{address}")).context("invalid LND gRPC address")?
        else {
            anyhow::bail!("invalid LND gRPC address");
        };
        ensure!(
            address
                .rsplit_once(':')
                .is_some_and(|(_, port)| !port.ends_with(']')),
            "LND gRPC address requires a port"
        );
        let name =
            ServerName::try_from(server_name.to_owned()).context("invalid LND TLS server name")?;
        let authority = if server_name.contains(':') {
            format!("https://[{server_name}]")
        } else {
            format!("https://{server_name}")
        };
        let certificate = CertificateDer::from_pem_slice(pem)
            .map_err(|_| anyhow::anyhow!("invalid LND TLS certificate PEM"))?;
        rustls::client::verify_server_name(
            &rustls::server::ParsedCertificate::try_from(&certificate)?,
            &name,
        )
        .map_err(|_| anyhow::anyhow!("LND pinned TLS certificate does not name tls_server_name"))?;
        let provider = tls_provider();
        let mut tls = rustls::ClientConfig::builder_with_provider(provider.clone())
            .with_safe_default_protocol_versions()?
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(Pinned {
                certificate,
                provider,
            }))
            .with_no_client_auth();
        tls.alpn_protocols = vec![b"h2".to_vec()];
        Ok(Self {
            host,
            port,
            authority,
            name,
            tls: TlsConnector::from(Arc::new(tls)),
        })
    }

    pub async fn connect(&self) -> Result<Session> {
        tokio::time::timeout(CALL, async {
            let socket = TcpStream::connect((self.host.as_str(), self.port))
                .await
                .map_err(|_| Unreachable)?;
            let tls = self
                .tls
                .connect(self.name.clone(), socket)
                .await
                .map_err(|error| {
                    if error.kind() == std::io::ErrorKind::InvalidData {
                        anyhow::anyhow!("LND TLS handshake failed for the pinned certificate")
                    } else {
                        Unreachable.into()
                    }
                })?;
            let peer = tls.get_ref().1;
            ensure!(
                peer.alpn_protocol() == Some(b"h2"),
                "LND did not negotiate HTTP/2"
            );
            let (sender, connection) = h2::client::Builder::new()
                .max_header_list_size(16_384)
                .handshake(tls)
                .await
                .map_err(transport)
                .context("LND HTTP/2 handshake")?;
            Ok(Session {
                authority: self.authority.clone(),
                sender,
                connection: tokio::spawn(async move {
                    let _ = connection.await;
                }),
            })
        })
        .await
        .map_err(|_| Unreachable)?
    }
}

pub struct Session {
    authority: String,
    sender: h2::client::SendRequest<Bytes>,
    connection: JoinHandle<()>,
}

impl Drop for Session {
    fn drop(&mut self) {
        self.connection.abort();
    }
}

impl Session {
    pub async fn unary(&self, path: &str, macaroon: &str, message: &[u8]) -> Result<Bytes> {
        tokio::time::timeout(CALL, async {
            ensure!(message.len() <= MAX_REQUEST, "LND gRPC request too large");
            let mut frame = vec![0];
            frame.extend_from_slice(&(message.len() as u32).to_be_bytes());
            frame.extend_from_slice(message);
            let request = http_types::Request::post(format!("{}{path}", self.authority))
                .header("content-type", "application/grpc")
                .header("te", "trailers")
                .header("grpc-timeout", "2S")
                .header("macaroon", macaroon)
                .body(())?;
            let (response, mut send) = self
                .sender
                .clone()
                .ready()
                .await
                .map_err(transport)?
                .send_request(request, false)
                .map_err(transport)?;
            send.send_data(Bytes::from(frame), true)
                .map_err(transport)?;
            let response = response.await.map_err(transport)?;
            ensure!(
                response.status() == 200,
                "LND gRPC HTTP status {}",
                response.status()
            );
            let (head, mut stream) = response.into_parts();
            ensure!(
                head.headers
                    .get("content-type")
                    .and_then(|v| v.to_str().ok())
                    .is_some_and(|v| matches!(v, "application/grpc" | "application/grpc+proto")),
                "invalid LND gRPC content type"
            );
            let mut data = Vec::new();
            while let Some(chunk) = stream.data().await {
                let chunk = chunk.map_err(transport)?;
                ensure!(
                    data.len() + chunk.len() <= MAX_RESPONSE,
                    ReplyTooLarge
                );
                data.extend_from_slice(&chunk);
                stream
                    .flow_control()
                    .release_capacity(chunk.len())
                    .map_err(transport)?;
            }
            let trailers = stream.trailers().await.map_err(transport)?;
            let status = match &trailers {
                Some(trailers) => trailers,
                // gRPC permits a trailers-only reply with no message on error.
                None if data.is_empty() && stream.is_end_stream() => &head.headers,
                None => anyhow::bail!("LND gRPC reply has no trailers"),
            };
            let code: u32 = status
                .get("grpc-status")
                .context("missing LND gRPC status")?
                .to_str()?
                .parse()?;
            if code != 0 {
                // gRPC-Go maps LND's untyped macaroon bakery refusal to Unknown.
                let permission_denied = code == 7
                    || code == 2
                        && status.get("grpc-message").is_some_and(|v| {
                            v == "permission denied" || v == "permission%20denied"
                        });
                let starting = code == 2 && status.get("grpc-message").is_some_and(|v| {
                    v == "waiting to start, RPC services not available"
                        || v == "the RPC server is in the process of starting up, but not yet ready to accept calls"
                        || v == "wallet locked, unlock it to enable full RPC access"
                });
                return Err(Status {
                    code,
                    permission_denied,
                    starting,
                }
                .into());
            }
            ensure!(
                trailers.is_some() && data.len() >= 5 && data[0] == 0,
                "invalid LND unary gRPC frame"
            );
            let len = u32::from_be_bytes(data[1..5].try_into()?) as usize;
            ensure!(
                len == data.len() - 5,
                "invalid LND unary gRPC message length"
            );
            Ok(Bytes::from(data).slice(5..))
        })
        .await
        .map_err(|_| Unreachable)?
    }
}

fn transport(error: h2::Error) -> anyhow::Error {
    if error.is_io() || error.is_go_away() {
        Unreachable.into()
    } else {
        anyhow::anyhow!("LND HTTP/2 stream failed")
    }
}
