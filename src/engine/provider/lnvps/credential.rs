//! OVR-10b/10c, D-79/80: the one reader of the LNVPS signing key.
use crate::environment::credentials_directory;
use anyhow::{Context, Result};

/// D-79/D-80 and OVR-10b: only the driver reads this credential, once at startup.
pub(super) fn signing_key(name: &str) -> Result<k256::schnorr::SigningKey> {
    use k256::elliptic_curve::zeroize::Zeroizing;

    anyhow::ensure!(
        !name.is_empty()
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b)),
        "invalid LNVPS credential name"
    );
    anyhow::ensure!(
        std::env::var_os(name).is_none(),
        "LNVPS credential must be supplied only in the credentials directory"
    );
    let directory = credentials_directory().context("missing absolute credentials directory")?;
    let bytes = Zeroizing::new(
        std::fs::read(directory.join(name))
            .map_err(|_| anyhow::anyhow!("cannot read LNVPS credential"))?,
    );
    let hex = bytes.strip_suffix(b"\n").unwrap_or(&bytes);
    let invalid = || anyhow::anyhow!("invalid LNVPS signing credential");
    anyhow::ensure!(
        hex.len() == 64 && hex.iter().all(u8::is_ascii_hexdigit),
        invalid()
    );
    let mut secret = Zeroizing::new([0_u8; 32]);
    let hex = std::str::from_utf8(hex).map_err(|_| invalid())?;
    for (i, byte) in secret.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&hex[2 * i..2 * i + 2], 16).map_err(|_| invalid())?;
    }
    k256::schnorr::SigningKey::from_bytes(secret.as_ref()).map_err(|_| invalid())
}
