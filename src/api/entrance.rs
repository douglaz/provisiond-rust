//! API-29/36 and STO-55: listener admission before any database checkout.
use super::*;
use std::net::Ipv6Addr;

const PROXIES: &str = "PROVISIOND_TRUSTED_PROXIES";
pub(super) const SMALL_BODY: usize = 8192;

#[derive(Default)]
pub(super) struct Proxies(Vec<(IpAddr, u32)>);

impl Proxies {
    pub(super) fn load(real_money: bool) -> Result<(SocketAddr, Self)> {
        let address: SocketAddr = crate::environment::var("PROVISIOND_API_LISTEN")
            .context("missing or invalid PROVISIOND_API_LISTEN")?
            .parse()
            .context("PROVISIOND_API_LISTEN must be a socket address")?;
        let stated = std::env::var_os(PROXIES).is_some();
        ensure!(
            address.port() != 0,
            "PROVISIOND_API_LISTEN requires a positive port"
        );
        ensure!(
            stated || (!real_money && address.ip().is_loopback()),
            "{PROXIES} must name trusted CIDR ranges or be set to none for PROVISIOND_API_LISTEN or mainnet"
        );
        let mut proxies = Self::default();
        if stated {
            let value = crate::environment::var(PROXIES)?;
            if value != "none" {
                for range in value.split(',') {
                    let (ip, bits) = range
                        .trim()
                        .split_once('/')
                        .context("expected proxy CIDR")?;
                    let ip: IpAddr = ip.parse().context("invalid proxy CIDR address")?;
                    let bits: u32 = bits.parse().context("invalid proxy CIDR prefix")?;
                    ensure!(
                        bits > 0 && bits <= if ip.is_ipv4() { 32 } else { 128 } && normal(ip) == ip,
                        "invalid proxy CIDR prefix or mapped address"
                    );
                    proxies.0.push((ip, bits));
                }
            }
        }
        Ok((address, proxies))
    }

    fn trusts(&self, ip: IpAddr) -> bool {
        self.0.iter().any(|(network, bits)| match (ip, network) {
            (IpAddr::V4(ip), IpAddr::V4(network)) => {
                u32::from(ip) >> (32 - bits) == u32::from(*network) >> (32 - bits)
            }
            (IpAddr::V6(ip), IpAddr::V6(network)) => {
                u128::from(ip) >> (128 - bits) == u128::from(*network) >> (128 - bits)
            }
            _ => false,
        })
    }

    pub(super) fn source(&self, peer: IpAddr, r: &Request) -> Result<IpAddr> {
        let peer = normal(peer);
        if !self.trusts(peer) {
            return Ok(group(peer));
        }
        for entry in r
            .headers
            .get("x-forwarded-for")
            .into_iter()
            .flat_map(|v| v.rsplit(','))
        {
            let ip = entry
                .trim()
                .parse()
                .map(normal)
                .map_err(|_| Error::field("/source"))?;
            if !self.trusts(ip) {
                return Ok(group(ip));
            }
        }
        Err(Error::field("/source").into())
    }
}

fn normal(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(ip) => ip
            .to_ipv4_mapped()
            .map(IpAddr::V4)
            .unwrap_or(IpAddr::V6(ip)),
        ip => ip,
    }
}

pub(super) fn group(ip: IpAddr) -> IpAddr {
    match normal(ip) {
        IpAddr::V6(ip) => Ipv6Addr::from(u128::from(ip) & (u128::MAX << 64)).into(),
        IpAddr::V4(ip) => ip.into(),
    }
}
