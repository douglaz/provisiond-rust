//! Settings read from the process environment, and the credentials directory (D-73, D-80).
//! No secret's value is repeated in an error (SEC-3).
use anyhow::{Context, Result, ensure};
use std::{env, ffi::OsString, path::PathBuf};

/// D-73, D-79, D-80 (pvr-qe54): the credentials directory the supervisor delivered, for every
/// credential reader. systemd only ever sets an absolute path. An empty or relative value would
/// resolve against the working directory, so it is treated as unset and each setting is read from
/// the environment as before.
pub fn credentials_directory() -> Option<PathBuf> {
    credentials_path(env::var_os("CREDENTIALS_DIRECTORY"))
}

pub(crate) fn credentials_path(value: Option<OsString>) -> Option<PathBuf> {
    value.map(PathBuf::from).filter(|path| path.is_absolute())
}

/// SEC-3: the fixed error for a setting that is not valid UTF-8 names the setting only.
pub fn not_unicode(name: &str) -> anyhow::Error {
    anyhow::anyhow!("{name} is not valid UTF-8 text")
}

/// SEC-3: `std::env::var` for a setting that holds an operator token, or that an operator
/// authority's `token_env` can name, since that may be any setting the API reads first.
/// `VarError::NotUnicode` carries the value, so it becomes the fixed error; an unset setting
/// keeps `VarError`'s own error, which carries no value.
pub fn var(name: &str) -> Result<String> {
    named(name, env::var(name))
}
fn named(name: &str, value: Result<String, env::VarError>) -> Result<String> {
    value.map_err(|error| match error {
        env::VarError::NotUnicode(_) => not_unicode(name),
        missing @ env::VarError::NotPresent => missing.into(),
    })
}

pub(crate) fn setting(name: &str, value: Result<String, env::VarError>) -> Result<String> {
    value.map_err(|error| match error {
        env::VarError::NotPresent => anyhow::anyhow!("missing {name}"),
        env::VarError::NotUnicode(_) => not_unicode(name),
    })
}

/// SEC-3: a secret the supervisor delivered as `credential`, or else the setting `name`.
pub fn secret(credential: &str, name: &str) -> Result<String> {
    let delivered =
        credentials_directory().map(|directory| std::fs::read(directory.join(credential)));
    secret_from(credential, name, delivered, env::var(name))
}
/// A credential that is present wins only alone: a value also left in the environment refuses
/// startup, so the operator removes it from the file systemd parses. Errors name the credential and
/// the setting, never any part of the value. One trailing newline is not part of the secret.
pub(crate) fn secret_from(
    credential: &str,
    name: &str,
    delivered: Option<std::io::Result<Vec<u8>>>,
    environment: Result<String, env::VarError>,
) -> Result<String> {
    let bytes = match delivered {
        None => return setting(name, environment),
        Some(Err(error)) if error.kind() == std::io::ErrorKind::NotFound => {
            return setting(name, environment);
        }
        Some(Err(error)) => anyhow::bail!(
            "credential {credential} ({name}) cannot be read: {}",
            error.kind()
        ),
        Some(Ok(bytes)) => bytes,
    };
    ensure!(
        matches!(environment, Err(env::VarError::NotPresent)),
        "{name} is set in the environment and as credential {credential}; \
         remove it from the environment file"
    );
    let mut value = String::from_utf8(bytes)
        .map_err(|_| anyhow::anyhow!("credential {credential} ({name}) is not valid UTF-8 text"))?;
    if value.ends_with('\n') {
        value.pop();
    }
    Ok(value)
}

pub fn positive(name: &str, default: usize, max: usize) -> Result<usize> {
    let n = if std::env::var_os(name).is_some() {
        var(name)?
            .parse()
            .with_context(|| format!("invalid {name}"))?
    } else {
        default
    };
    ensure!(n != 0 && n <= max, "{name} must be between 1 and {max}");
    Ok(n)
}

/// D-80 (pvr-qe54) tests: a check that needs a real working directory and real settings runs in
/// a child process of the test binary, so the test process changes neither.
#[cfg(any(test, feature = "store-test-hooks"))]
pub mod child {
    use std::{ffi::OsString, path::PathBuf};

    const MARK: &str = "PROVISIOND_TEST_CHILD";

    /// True in the child, which then does its test's check and nothing else.
    pub fn inside() -> bool {
        std::env::var_os(MARK).is_some()
    }

    /// A private working directory for the child, removed when dropped.
    pub struct Root(pub PathBuf);
    impl Root {
        pub fn new(case: &str) -> Self {
            let path = std::env::temp_dir().join(format!(
                "provisiond-working-directory-{}-{case}",
                std::process::id()
            ));
            let _ = std::fs::remove_dir_all(&path);
            std::fs::create_dir_all(&path).expect("working directory");
            Self(path)
        }
        pub fn put(&self, name: &str, bytes: &[u8]) -> &Self {
            let path = self.0.join(name);
            std::fs::create_dir_all(path.parent().expect("parent")).expect("directory");
            std::fs::write(path, bytes).expect("file");
            self
        }
    }
    impl Drop for Root {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// Runs the test `name` alone in a child whose working directory is `root` and whose
    /// environment holds only `settings`, and requires it to pass.
    pub fn run(name: &str, root: &Root, settings: &[(&str, OsString)]) {
        let output = std::process::Command::new(std::env::current_exe().expect("test binary"))
            .args([name, "--exact", "--nocapture", "--test-threads=1"])
            .current_dir(&root.0)
            .env_clear()
            .env(MARK, "1")
            .envs(settings.iter().map(|(key, value)| (key, value)))
            .output()
            .expect("child test");
        let shown = String::from_utf8_lossy(&output.stdout);
        assert!(
            output.status.success() && shown.contains("1 passed"),
            "child {name} with {settings:?}:\n{shown}{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{env::VarError, os::unix::ffi::OsStringExt};

    /// SEC-3, pvr-r7ov: a token setting that is not valid UTF-8 is named, never repeated.
    #[test]
    fn invalid_utf8_token_setting_is_named_without_its_value() {
        let word = b"inventedsampleword";
        for value in [
            [b"\xff\xfe".as_slice(), word].concat(),
            [word.as_slice(), b"\xff\xfe"].concat(),
            [b"\xff".as_slice(), word, b"\xfe"].concat(),
        ] {
            let value = Err(VarError::NotUnicode(OsString::from_vec(value)));
            let error = named("TEST_OPERATOR_TOKEN", value).unwrap_err();
            for shown in [format!("{error:#}"), format!("{error:?}")] {
                assert!(
                    !shown.contains("inventedsampleword"),
                    "value exposed: {shown}"
                );
                assert!(!shown.contains('\u{fffd}') && !shown.contains("\\x"));
            }
            assert_eq!(
                format!("{error:#}"),
                "TEST_OPERATOR_TOKEN is not valid UTF-8 text"
            );
        }
        // Unchanged: a valid setting passes through and an unset one keeps its error.
        let token = named("TEST_OPERATOR_TOKEN", Ok("valid".into())).unwrap();
        assert_eq!(token, "valid");
        let error = named("TEST_OPERATOR_TOKEN", Err(VarError::NotPresent)).unwrap_err();
        assert_eq!(format!("{error:#}"), "environment variable not found");
    }
}
