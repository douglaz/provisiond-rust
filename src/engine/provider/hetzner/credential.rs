//! OVR-10b/10c, D-151: the one reader of a Hetzner Cloud API token.
use crate::environment::credentials_directory;
use anyhow::{Context, Result, ensure};
use k256::elliptic_curve::zeroize::Zeroizing;

/// Only the driver reads this credential, once at startup. No error says what the file holds.
pub(super) fn api_token(name: &str) -> Result<Zeroizing<String>> {
    ensure!(
        !name.is_empty()
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b)),
        "invalid Hetzner credential name"
    );
    ensure!(
        std::env::var_os(name).is_none(),
        "Hetzner credential must be supplied only in the credentials directory"
    );
    let directory = credentials_directory().context("missing absolute credentials directory")?;
    let bytes = Zeroizing::new(
        std::fs::read(directory.join(name))
            .map_err(|_| anyhow::anyhow!("cannot read Hetzner credential"))?,
    );
    let token = bytes.strip_suffix(b"\n").unwrap_or(&bytes);
    // The token goes into a header line, so nothing that could end the line is accepted.
    ensure!(
        (1..=512).contains(&token.len()) && token.iter().all(u8::is_ascii_alphanumeric),
        "invalid Hetzner credential"
    );
    Ok(Zeroizing::new(std::str::from_utf8(token)?.to_owned()))
}
