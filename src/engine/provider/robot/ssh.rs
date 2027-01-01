//! RSC-3/9/10/12/47: the rescue connection and the unauthenticated start probe.
use anyhow::{Context, Result, ensure};
use base64::{
    Engine as _,
    engine::general_purpose::{STANDARD, STANDARD_NO_PAD},
};
use k256::elliptic_curve::zeroize::Zeroizing;
use md5::Md5;
use ring::rand::{SecureRandom, SystemRandom};
use russh::{
    ChannelMsg, Preferred, client,
    keys::{
        HashAlg, PrivateKey, PrivateKeyWithHashAlg, PublicKeyOrCertificate,
        ssh_key::private::Ed25519Keypair,
    },
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    net::{Shutdown, SocketAddr},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};
use tokio::{
    io::AsyncReadExt,
    net::TcpStream,
    time::{Instant, timeout_at},
};

const HOOK: &str = include_str!("post-install.sh");
const SCRIPT: &str = include_str!("install.sh");
const OUTPUT: usize = 2048;

#[derive(Clone, PartialEq, Eq, Deserialize, Serialize)]
pub(in crate::engine) struct Pin {
    algorithm: String,
    digest: String,
}

impl Pin {
    pub(super) fn provider(key: &Value) -> Option<Self> {
        let algorithm = match (key["type"].as_str()?, key["size"].as_u64()) {
            ("ED25519", _) => "ssh-ed25519",
            ("RSA", _) => "ssh-rsa",
            ("ECDSA", Some(256)) => "ecdsa-sha2-nistp256",
            ("ECDSA", Some(384)) => "ecdsa-sha2-nistp384",
            ("ECDSA", Some(521)) => "ecdsa-sha2-nistp521",
            _ => return None,
        };
        let digest = key["fingerprint"].as_str()?;
        let digest = digest.strip_prefix("SHA256:").unwrap_or(digest);
        let decoded = STANDARD_NO_PAD.decode(digest).ok()?;
        (decoded.len() == 32).then(|| Self {
            algorithm: algorithm.into(),
            digest: digest.into(),
        })
    }
}

struct Verify {
    pins: Vec<Pin>,
    installed: bool,
    chosen: Option<russh::keys::PublicKey>,
    rejected: Arc<AtomicBool>,
}

impl client::Handler for Verify {
    type Error = russh::Error;

    async fn check_server_key(
        &mut self,
        key: &PublicKeyOrCertificate,
    ) -> Result<bool, Self::Error> {
        let accepted = match key {
            PublicKeyOrCertificate::PublicKey { key, .. } if self.chosen.is_some() => {
                self.chosen.as_ref() == Some(key)
            }
            PublicKeyOrCertificate::PublicKey { key, .. } => {
                let algorithm = key.algorithm();
                let fingerprint = key.fingerprint(HashAlg::Sha256).to_string();
                let matches = self.pins.iter().any(|pin| {
                    let same_digest =
                        fingerprint.strip_prefix("SHA256:") == Some(pin.digest.as_str());
                    // For the first start, even a rescue digest recorded under another algorithm is excluded.
                    same_digest && (self.installed || pin.algorithm == algorithm.as_str())
                });
                if !self.installed && matches {
                    self.chosen = Some(key.clone());
                }
                self.installed != matches
            }
            PublicKeyOrCertificate::Certificate(_) => false,
        };
        self.rejected.store(!accepted, Ordering::Relaxed);
        Ok(accepted)
    }
}

pub(in crate::engine) struct Key {
    private: Arc<PrivateKey>,
    pub(in crate::engine) public: String,
    pub(in crate::engine) fingerprint: String,
}

impl Key {
    pub(in crate::engine) fn new() -> Result<Self> {
        let mut seed = Zeroizing::new([0; 32]);
        SystemRandom::new()
            .fill(seed.as_mut())
            .map_err(|_| anyhow::anyhow!("rescue key generation"))?;
        let private = PrivateKey::from(Ed25519Keypair::from_seed(&seed));
        let public = private
            .public_key()
            .to_openssh()
            .context("encode rescue key")?;
        let blob = private
            .public_key()
            .to_bytes()
            .context("encode rescue key blob")?;
        let fingerprint = <Md5 as md5::Digest>::digest(blob)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<Vec<_>>()
            .join(":");
        Ok(Self {
            private: Arc::new(private),
            public,
            fingerprint,
        })
    }
}

#[derive(Debug, PartialEq, Eq)]
pub(in crate::engine) enum SshFailure {
    Unavailable,
    Integrity,
    Installation,
    Phase(&'static str),
    Clock,
}

const PHASES: [&str; 8] = [
    "disks",
    "image",
    "installer",
    "mark",
    "seed",
    "sshd",
    "keys",
    "clock",
];

fn failed_phase(output: &[u8]) -> Option<&'static str> {
    let output = output.strip_prefix(b"ready\n").unwrap_or(output);
    PHASES
        .into_iter()
        .find(|word| output.strip_suffix(b"\n") == Some(word.as_bytes()))
}

async fn connect(
    address: SocketAddr,
    pins: &[Pin],
    installed: bool,
    deadline: Instant,
) -> Result<client::Handle<Verify>, SshFailure> {
    if pins.is_empty() {
        return Err(SshFailure::Integrity);
    }
    let rejected = Arc::new(AtomicBool::new(false));
    let handler = Verify {
        pins: pins.to_vec(),
        installed,
        chosen: None,
        rejected: rejected.clone(),
    };
    let config = client::Config {
        channel_buffer_size: 8,
        maximum_packet_size: 4096,
        window_size: 16_384,
        inactivity_timeout: None,
        keepalive_interval: Some(Duration::from_secs(20)),
        keepalive_max: 3,
        // The pins are of plain keys. A customer's first boot may give the server a certificate too.
        preferred: Preferred {
            host_key_certificates: (&[]).into(),
            ..Default::default()
        },
        ..Default::default()
    };
    // The library's own task outlives a caller that gives up during the key exchange.
    let mut socket = None;
    let attempt = timeout_at(
        deadline.min(Instant::now() + Duration::from_secs(10)),
        async {
            let stream = TcpStream::connect(address).await?.into_std()?;
            socket = Some(stream.try_clone()?);
            let (read, write) = TcpStream::from_std(stream)?.into_split();
            client::connect_stream(
                Arc::new(config),
                tokio::io::join(read.take(1_048_576), write),
                handler,
            )
            .await
        },
    )
    .await;
    if let Ok(Ok(session)) = attempt {
        return Ok(session);
    }
    if let Some(socket) = socket {
        let _ = socket.shutdown(Shutdown::Both);
    }
    if rejected.load(Ordering::Relaxed) {
        Err(SshFailure::Integrity)
    } else {
        Err(SshFailure::Unavailable)
    }
}

pub(in crate::engine) async fn started(
    address: SocketAddr,
    pins: &[Pin],
    deadline: Instant,
) -> bool {
    // Connecting completes and verifies key exchange. No user authentication is requested.
    connect(address, pins, true, deadline).await.is_ok()
}

pub(in crate::engine) struct Rescue(client::Handle<Verify>);

impl Rescue {
    pub(in crate::engine) async fn login(
        address: SocketAddr,
        pins: &[Pin],
        key: &Key,
        user: &str,
        deadline: Instant,
    ) -> Result<Self, SshFailure> {
        let mut session = connect(address, pins, false, deadline).await?;
        let auth = timeout_at(
            deadline.min(Instant::now() + Duration::from_secs(10)),
            session.authenticate_publickey(
                user,
                PrivateKeyWithHashAlg::new(key.private.clone(), None),
            ),
        )
        .await;
        if auth.is_ok_and(|auth| auth.is_ok_and(|auth| auth.success())) {
            Ok(Self(session))
        } else {
            Err(SshFailure::Integrity)
        }
    }

    async fn command(&mut self, command: &str, deadline: Instant) -> Result<Vec<u8>, SshFailure> {
        timeout_at(deadline, async {
            let mut channel = self.0.channel_open_session().await.ok()?;
            channel.exec(true, command).await.ok()?;
            channel.eof().await.ok()?;
            let mut output = Vec::new();
            let mut status = None;
            while let Some(message) = channel.wait().await {
                match message {
                    ChannelMsg::Data { data } if output.len() + data.len() <= OUTPUT => {
                        output.extend_from_slice(&data)
                    }
                    ChannelMsg::Data { .. } | ChannelMsg::ExtendedData { .. } => return None,
                    ChannelMsg::ExitStatus { exit_status } => status = Some(exit_status),
                    _ => {}
                }
            }
            (status == Some(0)).then_some(output)
        })
        .await
        .ok()
        .flatten()
        .ok_or(SshFailure::Installation)
    }

    pub(in crate::engine) async fn clock(&mut self, deadline: Instant) -> Result<i64, SshFailure> {
        let bytes = self.command("date -u +%s", deadline).await?;
        std::str::from_utf8(&bytes)
            .ok()
            .and_then(|s| s.trim().parse().ok())
            .ok_or(SshFailure::Clock)
    }

    pub(in crate::engine) async fn install(
        &mut self,
        request: &Value,
        operation: &str,
        timeout: Duration,
        deadline: Instant,
    ) -> Result<(), SshFailure> {
        let hostname = request["hostname"]
            .as_str()
            .ok_or(SshFailure::Installation)?;
        let keys =
            checked_keys(&request["ssh_public_keys"]).map_err(|_| SshFailure::Installation)?;
        let user_data = request["user_data"].as_str().unwrap_or_default();
        // Quoted: a label such as `true` or `123` is text.
        let metadata = format!("instance-id: {operation}\nlocal-hostname: \"{hostname}\"\n");
        let seconds = timeout.as_secs().max(1);
        let script = SCRIPT.replace("@POST_INSTALL@", HOOK);
        let command = format!("bash -c '{}' -- {seconds}", script.replace('\'', "'\\''"));
        let header = Zeroizing::new(format!(
            "{}\n{}\n",
            STANDARD.encode(hostname),
            STANDARD.encode(keys)
        ));
        let seed = Zeroizing::new(format!(
            "{}\n{}\n",
            STANDARD.encode(&metadata),
            STANDARD.encode(user_data)
        ));
        let expected = format!(
            "ready\n{:x}\n{:x}\n",
            Sha256::digest(user_data),
            Sha256::digest(metadata)
        );
        timeout_at(deadline, async {
            let channel = self.0.channel_open_session().await.ok()?;
            channel.exec(true, command).await.ok()?;
            let (mut read, write) = channel.split();
            write.data(header.as_bytes()).await.ok()?;
            let mut output = Zeroizing::new(Vec::new());
            let mut sent = false;
            let mut status = None;
            while let Some(message) = read.wait().await {
                match message {
                    ChannelMsg::Data { data } if output.len() + data.len() <= OUTPUT => {
                        output.extend_from_slice(&data);
                        if !sent && output.as_slice() == b"ready\n" {
                            // The installer has exited. Only now send the user's first-boot text.
                            write.data(seed.as_bytes()).await.ok()?;
                            write.eof().await.ok()?;
                            sent = true;
                        }
                        let phase = output.strip_prefix(b"ready\n").unwrap_or(&output);
                        if !expected.as_bytes().starts_with(&output)
                            && failed_phase(&output).is_none()
                            && !PHASES.iter().any(|word| word.as_bytes().starts_with(phase))
                        {
                            return None;
                        }
                    }
                    ChannelMsg::Data { .. } | ChannelMsg::ExtendedData { .. } => return None,
                    ChannelMsg::ExitStatus { exit_status } => status = Some(exit_status),
                    _ => {}
                }
            }
            Some(
                if status == Some(0) && output.as_slice() == expected.as_bytes() {
                    Ok(())
                } else if status.is_some_and(|status| status != 0) {
                    Err(failed_phase(&output).map_or(SshFailure::Installation, SshFailure::Phase))
                } else {
                    Err(SshFailure::Installation)
                },
            )
        })
        .await
        .ok()
        .flatten()
        .unwrap_or(Err(SshFailure::Installation))
    }
}

pub(in crate::engine) fn checked_keys(value: &Value) -> Result<String> {
    let keys = value.as_array().context("missing installed keys")?;
    ensure!(!keys.is_empty(), "missing installed keys");
    let mut canonical = Vec::new();
    for key in keys {
        let key = key.as_str().context("invalid installed key")?;
        let mut words = key.split_ascii_whitespace();
        let algorithm = words.next().context("invalid installed key")?;
        let blob = words.next().context("invalid installed key")?;
        let public = russh::keys::PublicKey::from_openssh(&format!("{algorithm} {blob}"))
            .context("invalid installed key")?;
        ensure!(
            public.algorithm().as_str() == algorithm,
            "invalid installed key algorithm"
        );
        canonical.push(format!("{algorithm} {blob}\n"));
    }
    Ok(canonical.concat())
}
