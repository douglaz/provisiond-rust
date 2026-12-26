//! PRV-51: read the BOLT11 fields used by the invoice gate.
use bech32::{Bech32, Checksum, Fe32, Fe32IterExt, primitives::decode::CheckedHrpstring};
use chrono::{DateTime, Utc};
use k256::ecdsa::{RecoveryId, Signature, VerifyingKey};
use serde::Serialize;
use sha2::{Digest, Sha256};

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
pub(in crate::engine) struct Invoice {
    #[serde(flatten)]
    pub(in crate::engine) fields: InvoiceFields,
    pub(in crate::engine) payee_pubkey: String,
}

#[derive(Serialize)]
pub(in crate::engine) struct InvoiceFields {
    pub(in crate::engine) payment_hash: String,
    pub(in crate::engine) amount_msat: Option<u64>,
    pub(in crate::engine) currency: &'static str,
    pub(in crate::engine) network: &'static str,
    pub(in crate::engine) timestamp: DateTime<Utc>,
    pub(in crate::engine) expires_at: DateTime<Utc>,
}

pub(in crate::engine) fn decode(encoded: &str) -> Option<Invoice> {
    let checked = parse(encoded)?;
    let (payload, signature) = checked.words.split_at(checked.signature_start);
    let payee = recover_payee(&checked.hrp, payload, signature)?.to_encoded_point(true);
    if checked
        .tagged_payee
        .is_some_and(|tag| tag != payee.as_bytes())
    {
        return None;
    }
    Some(Invoice {
        fields: checked.fields,
        payee_pubkey: lower_hex(payee.as_bytes()),
    })
}

// PRV-51/STO-61: value entries the provider already reports as paid. Legacy
// signatures may be unusable for key verification. This type carries no key.
pub(super) fn paid_invoice_fields(encoded: &str) -> Option<InvoiceFields> {
    Some(parse(encoded)?.fields)
}

struct CheckedInvoice {
    fields: InvoiceFields,
    hrp: String,
    words: Vec<Fe32>,
    signature_start: usize,
    tagged_payee: Option<Vec<u8>>,
}

fn parse(encoded: &str) -> Option<CheckedInvoice> {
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
    let mut tagged_payee = None;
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
            'n' if tagged_payee.is_none() && value.len() == 53 && value[52].to_u8() & 1 == 0 => {
                tagged_payee = Some(value.iter().copied().fes_to_bytes().collect::<Vec<_>>());
            }
            'x' if expiry.is_none() => expiry = Some(integer(value)?),
            'p' | 's' | 'd' | 'h' | 'n' | 'x' => return None,
            _ => {}
        }
        fields = remaining;
    }
    if !secret || !description {
        return None;
    }
    let fields = InvoiceFields {
        payment_hash: hash?,
        amount_msat,
        currency: "BTC",
        network,
        timestamp: DateTime::from_timestamp(i64::try_from(timestamp).ok()?, 0)?,
        expires_at: DateTime::from_timestamp(
            i64::try_from(timestamp.checked_add(expiry.unwrap_or(3600))?).ok()?,
            0,
        )?,
    };
    Some(CheckedInvoice {
        fields,
        hrp,
        words,
        signature_start: signature,
        tagged_payee,
    })
}

fn signature_digest(hrp: &str, words: &[Fe32]) -> [u8; 32] {
    let padded: Vec<_> = words
        .iter()
        .copied()
        .chain([Fe32::Q; 2])
        .fes_to_bytes()
        .take((words.len() * 5).div_ceil(8))
        .collect();
    let mut digest = Sha256::new();
    digest.update(hrp);
    digest.update(padded);
    digest.finalize().into()
}

fn recover_payee(hrp: &str, fields: &[Fe32], signature: &[Fe32]) -> Option<VerifyingKey> {
    let bytes: Vec<_> = signature.iter().copied().fes_to_bytes().collect();
    let (&last, compact) = bytes.split_last()?;
    let recovery = RecoveryId::try_from(last).ok()?;
    let signature = Signature::from_slice(compact).ok()?;
    // k256 verifies with the recovered key and refuses noncanonical high-S signatures.
    VerifyingKey::recover_from_prehash(&signature_digest(hrp, fields), &signature, recovery).ok()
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
    if !hash_shape(words) {
        return None;
    }
    let bytes: Vec<_> = words.iter().copied().fes_to_bytes().collect();
    Some(lower_hex(&bytes))
}

fn lower_hex(bytes: &[u8]) -> String {
    use std::fmt::Write as _;

    let mut hex = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        write!(&mut hex, "{byte:02x}").expect("write to String");
    }
    hex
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
    // BOLT11 denotes amounts in pico-BTC. Check that representation before
    // converting to whole millisatoshis, as the independent invoice reader does.
    let (digits, multiplier) = match amount.as_bytes().last()? {
        b'm' => (amount.get(..amount.len() - 1)?, 1_000_000_000),
        b'u' => (amount.get(..amount.len() - 1)?, 1_000_000),
        b'n' => (amount.get(..amount.len() - 1)?, 1_000),
        b'p' => (amount.get(..amount.len() - 1)?, 1),
        b'0'..=b'9' => (amount, 1_000_000_000_000),
        _ => return None,
    };
    if !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let pico = digits.parse::<u64>().ok()?.checked_mul(multiplier)?;
    (pico > 0 && pico % 10 == 0).then_some(pico / 10)
}

#[cfg(test)]
pub(in crate::engine) mod tests;
