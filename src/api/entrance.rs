//! API-29/36 and STO-55: listener admission before any database checkout.
use super::*;
use std::net::Ipv6Addr;

const PROXIES: &str = "PROVISIOND_TRUSTED_PROXIES";
pub(super) const SMALL_BODY: usize = 8192;

/// D-219: how many requests each caller holds at this moment. A place is free again when it is dropped.
pub(super) struct Places<K: Ord>(Arc<Mutex<BTreeMap<K, usize>>>);
pub(super) struct Place<K: Ord>(Places<K>, K);

impl<K: Ord> Default for Places<K> {
    fn default() -> Self {
        Self(Arc::default())
    }
}
impl<K: Ord + Clone> Places<K> {
    pub(super) fn take(&self, caller: K, most: usize) -> Result<Place<K>> {
        let mut held = self.0.lock().expect("places");
        let count = held.entry(caller.clone()).or_default();
        if *count >= most {
            return Err(Error::new(
                "rate_limited",
                "too many requests at once",
                true,
                json!({"retry_after_ms":1000}),
            )
            .into());
        }
        *count += 1;
        drop(held);
        Ok(Place(Self(self.0.clone()), caller))
    }
}
impl<K: Ord> Drop for Place<K> {
    fn drop(&mut self) {
        let mut held = self.0.0.lock().expect("places");
        if let Some(count) = held.get_mut(&self.1) {
            *count -= 1;
            if *count == 0 {
                held.remove(&self.1);
            }
        }
    }
}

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
        // D-195: the last entry is what the proxy itself saw, and a caller can write every other one. It
        // counts even inside a trusted range, so a caller beside the proxy is charged as itself.
        r.headers
            .get("x-forwarded-for")
            .and_then(|chain| chain.rsplit(',').next()?.trim().parse().ok())
            .map(group)
            .ok_or_else(|| Error::field("/source").into())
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
