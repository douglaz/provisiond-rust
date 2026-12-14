//! PRV-51: read the BOLT11 fields used by the invoice gate.
use bech32::{Bech32, Checksum, Fe32, Fe32IterExt, primitives::decode::CheckedHrpstring};
use chrono::{DateTime, Utc};
use serde::Serialize;

pub(super) const NETWORKS: &[&str] = &["bitcoin", "regtest", "testnet", "signet", "simnet"];

// BOLT11 permits invoices longer than the address checksum's code length.
struct Bolt11Checksum;
impl Checksum for Bolt11Checksum {
    type MidstateRepr = u32;
    const CODE_LENGTH: usize = usize::MAX;
    const CHECKSUM_LENGTH: usize = Bech32::CHECKSUM_LENGTH;
    const GENERATOR_SH: [u32; 5] = Bech32::GENERATOR_SH;
    const TARGET_RESIDUE: u32 = Bech32::TARGET_RESIDUE;
}

#[derive(Serialize)]
pub(crate) struct Invoice {
    pub payment_hash: String,
    pub amount_msat: Option<u64>,
    pub currency: &'static str,
    pub network: &'static str,
    pub timestamp: DateTime<Utc>,
    pub expires_at: DateTime<Utc>,
}

pub(crate) fn decode(encoded: &str) -> Option<Invoice> {
    let invoice = CheckedHrpstring::new::<Bolt11Checksum>(encoded).ok()?;
    let hrp = invoice.hrp().as_str().to_ascii_lowercase();
    let (network, amount) = [
        ("lnbcrt", "regtest"),
        ("lntbs", "signet"),
        ("lntb", "testnet"),
        ("lnbc", "bitcoin"),
        ("lnsb", "simnet"),
    ]
    .into_iter()
    .find_map(|(prefix, network)| hrp.strip_prefix(prefix).map(|a| (network, a)))?;
    let amount_msat = if amount.is_empty() {
        None
    } else {
        Some(parse_amount(amount)?)
    };
    let words: Vec<_> = invoice.fe32_iter::<std::iter::Empty<u8>>().collect();
    // Seven timestamp words, then the fields, then 104 signature words.
    let timestamp = integer(words.get(..7)?)?;
    let signature = words.len().checked_sub(104)?;
    let mut fields = words.get(7..signature)?;
    let mut hash = None;
    let mut secret = false;
    let mut description = false;
    let mut expiry = None;
    while !fields.is_empty() {
        let [tag, high, low, rest @ ..] = fields else {
            return None;
        };
        let len = usize::from(high.to_u8()) * 32 + usize::from(low.to_u8());
        let (value, remaining) = rest.split_at_checked(len)?;
        match tag.to_char() {
            'p' if hash.is_none() => hash = Some(payment_hash(value)?),
            's' if !secret && hash_shape(value) => secret = true,
            'd' if !description && valid_description(value) => description = true,
            'h' if !description && hash_shape(value) => description = true,
            'n' if value.len() != 53 => return None,
            'x' if expiry.is_none() => expiry = Some(integer(value)?),
            'p' | 's' | 'd' | 'h' | 'x' => return None,
            _ => {}
        }
        fields = remaining;
    }
    if !secret || !description {
        return None;
    }
    Some(Invoice {
        payment_hash: hash?,
        amount_msat,
        currency: "BTC",
        network,
        timestamp: DateTime::from_timestamp(i64::try_from(timestamp).ok()?, 0)?,
        expires_at: DateTime::from_timestamp(
            i64::try_from(timestamp.checked_add(expiry.unwrap_or(3600))?).ok()?,
            0,
        )?,
    })
}

fn integer(words: &[Fe32]) -> Option<u64> {
    if words.is_empty() {
        return None;
    }
    words.iter().try_fold(0_u64, |n, word| {
        n.checked_mul(32)?.checked_add(u64::from(word.to_u8()))
    })
}

fn payment_hash(words: &[Fe32]) -> Option<String> {
    use std::fmt::Write as _;

    if !hash_shape(words) {
        return None;
    }
    let mut hash = String::with_capacity(64);
    let mut bits = 0;
    let mut buffer = 0_u16;
    for word in words {
        buffer = (buffer << 5) | u16::from(word.to_u8());
        bits += 5;
        if bits >= 8 {
            bits -= 8;
            write!(&mut hash, "{:02x}", (buffer >> bits) as u8).ok()?;
        }
    }
    Some(hash)
}

fn hash_shape(words: &[Fe32]) -> bool {
    words.len() == 52 && words[51].to_u8() & 15 == 0
}

fn valid_description(words: &[Fe32]) -> bool {
    let padding = (words.len() * 5) % 8;
    padding < 5
        && words
            .last()
            .is_none_or(|last| last.to_u8() & ((1 << padding) - 1) == 0)
        && String::from_utf8(words.iter().copied().fes_to_bytes().collect()).is_ok()
}

fn parse_amount(amount: &str) -> Option<u64> {
    let (digits, multiplier) = match amount.as_bytes().last()? {
        b'm' => (amount.get(..amount.len() - 1)?, 100_000_000),
        b'u' => (amount.get(..amount.len() - 1)?, 100_000),
        b'n' => (amount.get(..amount.len() - 1)?, 100),
        b'p' => (amount.get(..amount.len() - 1)?, 0),
        b'0'..=b'9' => (amount, 100_000_000_000),
        _ => return None,
    };
    if !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let number = digits.parse::<u64>().ok().filter(|n| *n > 0)?;
    if multiplier == 0 {
        return (number % 10 == 0).then_some(number / 10);
    }
    number.checked_mul(multiplier)
}

#[cfg(test)]
pub(crate) mod tests;
