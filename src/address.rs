//! Addresses a configuration states: a loopback socket, or an HTTPS origin. Nothing here connects.
use anyhow::{Context, Result, ensure};
use rustls::pki_types::ServerName;
use std::net::{Ipv6Addr, SocketAddr};

pub enum Address {
    Loopback(SocketAddr),
    Https {
        host: String,
        port: u16,
        server_name: ServerName<'static>,
    },
}

impl Address {
    pub fn parse(base_url: &str) -> Result<Self> {
        let (scheme, authority) = base_url.split_once("://").context("URL scheme")?;
        let authority = authority.strip_suffix('/').unwrap_or(authority);
        if scheme == "http" {
            return Ok(Self::Loopback(loopback(authority)?));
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
        })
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

pub fn loopback(value: &str) -> Result<SocketAddr> {
    let a: SocketAddr = value.parse()?;
    ensure!(
        a.ip().is_loopback() && a.port() > 0,
        "listener must be loopback with an explicit port"
    );
    Ok(a)
}
