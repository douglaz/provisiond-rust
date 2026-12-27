//! SEC-48, LDG-50: a deposit's address, from the public half of the operator's key alone.
//! BIP32 public derivation and BIP86's key-path output, for `tr([origin]tpub.../0/*)#checksum`.
use anyhow::{Context, Result, ensure};
use bech32::{Fe32, Hrp, segwit};
use hmac::{Hmac, Mac};
use k256::{
    AffinePoint, ProjectivePoint, PublicKey, Scalar,
    elliptic_curve::{PrimeField, sec1::ToEncodedPoint},
};
use sha2::{Digest, Sha256, Sha512};

/// SEC-52: it links every deposit of the deployment, so it has no `Debug` and no error repeats it.
pub(super) struct Descriptor {
    text: String,
    branch: Key,
}

struct Key {
    point: ProjectivePoint,
    chain_code: [u8; 32],
}

impl Key {
    /// BIP32's CKDpub for one unhardened step.
    fn child(&self, index: u32) -> Result<Self> {
        let mut mac = Hmac::<Sha512>::new_from_slice(&self.chain_code)?;
        mac.update(self.point.to_affine().to_encoded_point(true).as_bytes());
        mac.update(&index.to_be_bytes());
        let digest = mac.finalize().into_bytes();
        let point = self.point + ProjectivePoint::GENERATOR * scalar(&digest[..32])?;
        ensure!(
            point != ProjectivePoint::IDENTITY,
            "no key at this derivation index"
        );
        Ok(Self {
            point,
            chain_code: digest[32..].try_into()?,
        })
    }
}

fn scalar(bytes: &[u8]) -> Result<Scalar> {
    let bytes: [u8; 32] = bytes.try_into()?;
    Option::from(Scalar::from_repr(bytes.into())).context("no key at this derivation index")
}

fn x_only(point: ProjectivePoint) -> [u8; 32] {
    let point = point.to_affine().to_encoded_point(true);
    point.as_bytes()[1..].try_into().expect("32 bytes")
}

impl Descriptor {
    pub(super) fn parse(text: &str) -> Result<Self> {
        Self::read(text).context("the descriptor is not tr([origin]tpub.../0/*)#checksum")
    }

    fn read(text: &str) -> Result<Self> {
        let (body, checksum) = text.split_once('#').context("checksum")?;
        ensure!(checksum.len() == 8, "checksum");
        let inner = body.strip_prefix("tr(").and_then(|b| b.strip_suffix(')'));
        let mut key = inner.context("form")?;
        if let Some(origin) = key.strip_prefix('[') {
            key = origin.split_once(']').context("origin")?.1;
        }
        let key = key.strip_suffix("/0/*").context("path")?;
        let bytes = base58check(key)?;
        // The version of public test keys, which regtest uses. A private key has another one.
        ensure!(
            bytes.len() == 78 && bytes[..4] == [0x04, 0x35, 0x87, 0xcf],
            "version"
        );
        let point = PublicKey::from_sec1_bytes(&bytes[45..])?.to_projective();
        let account = Key {
            point,
            chain_code: bytes[13..45].try_into()?,
        };
        Ok(Self {
            text: text.into(),
            branch: account.child(0)?,
        })
    }

    pub(super) fn text(&self) -> &str {
        &self.text
    }

    pub(super) fn address(&self, index: u32) -> Result<String> {
        ensure!(index < 1 << 31, "the derivation indexes are used up");
        let internal = x_only(self.branch.child(index)?.point);
        let tag = Sha256::digest(b"TapTweak");
        let tweak = Sha256::new()
            .chain_update(tag)
            .chain_update(tag)
            .chain_update(internal)
            .finalize();
        // BIP340's lift: the point with this x and an even y.
        let mut even = [2; 33];
        even[1..].copy_from_slice(&internal);
        let lifted = ProjectivePoint::from(AffinePoint::from(PublicKey::from_sec1_bytes(&even)?));
        let output = x_only(lifted + ProjectivePoint::GENERATOR * scalar(&tweak)?);
        let prefix = Hrp::parse_unchecked("bcrt");
        let mut address = String::new();
        segwit::encode_lower_to_fmt_unchecked(&mut address, prefix, Fe32::P, &output)?;
        Ok(address)
    }
}

fn base58check(text: &str) -> Result<Vec<u8>> {
    const DIGITS: &[u8] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
    let mut bytes = vec![0u8; 82];
    for character in text.bytes() {
        let mut carry = DIGITS.iter().position(|d| *d == character).context("key")?;
        for byte in bytes.iter_mut().rev() {
            carry += usize::from(*byte) * 58;
            *byte = carry as u8;
            carry >>= 8;
        }
        ensure!(carry == 0, "key length");
    }
    let checksum = Sha256::digest(Sha256::digest(&bytes[..78]));
    ensure!(bytes[78..] == checksum[..4], "key checksum");
    bytes.truncate(78);
    Ok(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// SEC-48, LDG-50: the addresses that Bitcoin Core 31.1 derives from the same descriptor.
    #[test]
    fn addresses_are_the_ones_bitcoin_core_derives() {
        let descriptor = Descriptor::parse("tr([9b0fa064/86h/1h/0h]tpubDDnWfP8yHco81JdAn98ZUr9NMWSTHE3VgaCa7psR7cv5UXc77HhDTuKyAsPm6cG59ffQATsK4ztfXMvcsdkv6EKDECB2qbVCaygpaUoTYrD/0/*)#nyunmcuq").unwrap();
        for (index, address) in [
            (
                0,
                "bcrt1pmwm3vue2pr8ku55dmrw6fhu3ym69nvvujqfcy2037zck8etes3cqmhm7yj",
            ),
            (
                1,
                "bcrt1prusgs8v740asjxkdy9glzlc5hfz2y73mw78mup2k62fh9nwxg8qst2rkt9",
            ),
            (
                7,
                "bcrt1pjejzvsz33fmpfpz4lneymryuq29h6v4leseshuh2jc5k0xtawplq7v2882",
            ),
            (
                9999,
                "bcrt1pc88hnc0vn750v644vu6j3d48kfkz4v9g7m57n4n867nu8l92yktq660wg4",
            ),
            (
                2147483647,
                "bcrt1pa00w6yerf8awlkewfyedh9zsvhurxzzg93ejakq5yh3nhp2k4g8qq4fk3k",
            ),
        ] {
            assert_eq!(descriptor.address(index).unwrap(), address);
        }
        assert!(descriptor.address(1 << 31).is_err());
    }

    #[test]
    fn another_form_is_refused_without_repeating_it() {
        let valid = "tr([9b0fa064/86h/1h/0h]tpubDDnWfP8yHco81JdAn98ZUr9NMWSTHE3VgaCa7psR7cv5UXc77HhDTuKyAsPm6cG59ffQATsK4ztfXMvcsdkv6EKDECB2qbVCaygpaUoTYrD/0/*)#nyunmcuq";
        for text in [
            valid.replace("tr(", "wpkh("),
            valid.replace("/0/*", "/*"),
            valid.replace("tpub", "xpub"),
            valid.replacen("tpubD", "tpubE", 1),
            valid.split_once('#').unwrap().0.into(),
            String::new(),
        ] {
            let error = format!("{:?}", Descriptor::parse(&text).err().expect("refused"));
            assert!(
                !error.contains("pubD") && !error.contains("pubE"),
                "{error}"
            );
        }
    }
}
