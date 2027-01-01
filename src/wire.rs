//! WIR-1a/2/3/9/9a: strict I-JSON, UTF-16 JCS ordering and closed errors.
use serde::de::{self, Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::fmt;

pub const SAFE_INTEGER: i64 = 9_007_199_254_740_991;
#[derive(Clone, Debug)]
pub struct Error(pub Value);
impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.0["message"].as_str().unwrap_or("request refused"))
    }
}
impl std::error::Error for Error {}
/// WIR-9a, CNF-248: every reason a `conflict` may carry. A member this build never gives is one of a
/// route or state it does not have.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reason {
    IdempotencyMismatch,
    State,
    CredentialAlreadyReplaced,
    SuspensionInFlight,
    TenantSuspended,
    CaseClosed,
    SignupWindowClosed,
    DepositAlreadyAttributed,
    CancellationCommitted,
    PriceMoved,
    AccountTerminated,
    IncompleteRecord,
    CutOff,
    NoEligibleProviderAccount,
    AmbiguousOfferIdentifier,
}
impl Reason {
    pub const ALL: [(Reason, &'static str); 15] = [
        (Reason::IdempotencyMismatch, "idempotency_mismatch"),
        (Reason::State, "state"),
        (
            Reason::CredentialAlreadyReplaced,
            "credential_already_replaced",
        ),
        (Reason::SuspensionInFlight, "suspension_in_flight"),
        (Reason::TenantSuspended, "tenant_suspended"),
        (Reason::CaseClosed, "case_closed"),
        (Reason::SignupWindowClosed, "signup_window_closed"),
        (
            Reason::DepositAlreadyAttributed,
            "deposit_already_attributed",
        ),
        (Reason::CancellationCommitted, "cancellation_committed"),
        (Reason::PriceMoved, "price_moved"),
        (Reason::AccountTerminated, "account_terminated"),
        (Reason::IncompleteRecord, "incomplete_record"),
        (Reason::CutOff, "cut_off"),
        (
            Reason::NoEligibleProviderAccount,
            "no_eligible_provider_account",
        ),
        (
            Reason::AmbiguousOfferIdentifier,
            "ambiguous_offer_identifier",
        ),
    ];
    pub fn word(self) -> &'static str {
        Self::ALL[self as usize].1
    }
}
impl Error {
    pub fn new(kind: &str, message: &str, retryable: bool, details: Value) -> Self {
        Self(json!({"kind":kind,"message":message,"retryable":retryable,"details":details}))
    }
    pub fn field(field: &str) -> Self {
        Self::new(
            "invalid_request",
            "invalid request field",
            false,
            json!({"field":field}),
        )
    }
    pub fn conflict(reason: Reason) -> Self {
        Self::conflicting(reason, "request conflicts with stored state", false)
    }
    /// A conflict whose message or retry differs from the plain refusal.
    pub fn conflicting(reason: Reason, message: &str, retryable: bool) -> Self {
        Self::new(
            "conflict",
            message,
            retryable,
            json!({"reason":reason.word()}),
        )
    }
    /// D-152: the provider has none left, or an operator's cap leaves no room for one more.
    pub fn sold_out() -> Self {
        Self::new(
            "invalid_request",
            "sold out",
            true,
            json!({"reason":"offer_not_sellable","sold_out":true}),
        )
    }
    pub fn missing() -> Self {
        Self::new("not_found", "resource not found", false, json!({}))
    }
    pub fn status(&self) -> u16 {
        match self.0["kind"].as_str().unwrap_or("internal") {
            "invalid_request" => 400,
            "authentication" => 401,
            "insufficient_balance" => 402,
            "not_activated" | "suspended" => 403,
            "not_found" => 404,
            "conflict" => 409,
            "gone" => 410,
            "integrity" => 422,
            "rate_limited" | "ceiling_exceeded" => 429,
            "unsupported" => 501,
            "provider" | "network" | "timeout" => 502,
            "halted" | "overloaded" => 503,
            _ => 500,
        }
    }
}
pub fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
/// Test-hook builds only (D-88): how many bodies `parse` has been given, so a focused case can see
/// that a request was refused without a strict parse of its body.
#[cfg(feature = "store-test-hooks")]
pub static PARSES: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
// Safe integers are exactly representable, but JCS serializes negative zero as zero.
pub fn parse(bytes: &[u8]) -> Result<Value, Error> {
    #[cfg(feature = "store-test-hooks")]
    PARSES.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    /// D-138: neither `text` nor `jsonb` can hold U+0000, so no request with it can be recorded.
    fn storable<E: de::Error>(text: &str) -> Result<(), E> {
        if text.contains('\0') {
            return Err(E::custom("U+0000"));
        }
        Ok(())
    }
    struct Strict(Value);
    impl<'de> Deserialize<'de> for Strict {
        fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
            struct V;
            impl<'de> Visitor<'de> for V {
                type Value = Strict;
                fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                    f.write_str("I-JSON with bounded integers")
                }
                fn visit_bool<E: de::Error>(self, v: bool) -> Result<Strict, E> {
                    Ok(Strict(Value::Bool(v)))
                }
                fn visit_unit<E: de::Error>(self) -> Result<Strict, E> {
                    Ok(Strict(Value::Null))
                }
                fn visit_str<E: de::Error>(self, v: &str) -> Result<Strict, E> {
                    storable(v)?;
                    Ok(Strict(json!(v)))
                }
                fn visit_i64<E: de::Error>(self, v: i64) -> Result<Strict, E> {
                    if (-SAFE_INTEGER..=SAFE_INTEGER).contains(&v) {
                        Ok(Strict(json!(v)))
                    } else {
                        Err(E::custom("integer range"))
                    }
                }
                fn visit_u64<E: de::Error>(self, v: u64) -> Result<Strict, E> {
                    if v <= SAFE_INTEGER as u64 {
                        Ok(Strict(json!(v)))
                    } else {
                        Err(E::custom("integer range"))
                    }
                }
                #[expect(
                    clippy::disallowed_types,
                    reason = "the parser offers one, to be refused"
                )]
                fn visit_f64<E: de::Error>(self, _: f64) -> Result<Strict, E> {
                    Err(E::custom("fraction or exponent"))
                }
                fn visit_seq<A: SeqAccess<'de>>(self, mut a: A) -> Result<Strict, A::Error> {
                    let mut out = Vec::new();
                    while let Some(Strict(v)) = a.next_element()? {
                        out.push(v);
                    }
                    Ok(Strict(Value::Array(out)))
                }
                fn visit_map<A: MapAccess<'de>>(self, mut a: A) -> Result<Strict, A::Error> {
                    let mut out = serde_json::Map::new();
                    while let Some(k) = a.next_key::<String>()? {
                        storable(&k)?;
                        if out.contains_key(&k) {
                            return Err(de::Error::custom("duplicate member"));
                        }
                        let Strict(v) = a.next_value()?;
                        out.insert(k, v);
                    }
                    Ok(Strict(Value::Object(out)))
                }
            }
            d.deserialize_any(V)
        }
    }
    // serde_json represents the integer spelling -0 as a float. Normalize only
    // that token; fraction/exponent spellings still reach the rejecting visitor.
    let mut normalized = bytes.to_vec();
    let (mut quoted, mut escaped) = (false, false);
    for i in 0..bytes.len() {
        if quoted {
            if escaped {
                escaped = false;
            } else if bytes[i] == b'\\' {
                escaped = true;
            } else if bytes[i] == b'"' {
                quoted = false;
            }
        } else if bytes[i] == b'"' {
            quoted = true;
        } else if bytes[i] == b'-'
            && bytes.get(i + 1) == Some(&b'0')
            && bytes
                .get(i + 2)
                .is_none_or(|b| b.is_ascii_whitespace() || b",]}".contains(b))
        {
            normalized[i] = b' ';
        }
    }
    let mut d = serde_json::Deserializer::from_slice(&normalized);
    let value = Strict::deserialize(&mut d).and_then(|v| d.end().map(|()| v.0));
    value.map_err(|_| {
        Error::new(
            "invalid_request",
            "body must be valid bounded I-JSON",
            false,
            json!({}),
        )
    })
}
pub fn canonical(v: &Value) -> String {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<_> = m.keys().collect();
            keys.sort_by_cached_key(|k| k.encode_utf16().collect::<Vec<_>>());
            format!(
                "{{{}}}",
                keys.into_iter()
                    .map(|k| format!("{}:{}", json!(k), canonical(&m[k])))
                    .collect::<Vec<_>>()
                    .join(",")
            )
        }
        Value::Array(a) => format!(
            "[{}]",
            a.iter().map(canonical).collect::<Vec<_>>().join(",")
        ),
        _ => v.to_string(),
    }
}
pub fn fingerprint(method: &str, target: &str, body: &Value) -> String {
    digest(
        format!(
            "{}\n{}\n{}",
            method.to_uppercase(),
            if target
                .split_once('?')
                .is_some_and(|(_, query)| query.is_empty())
            {
                &target[..target.len() - 1]
            } else {
                target
            },
            digest(canonical(body).as_bytes())
        )
        .as_bytes(),
    )
}
pub fn pointer(k: &str) -> String {
    format!("/{}", k.replace('~', "~0").replace('/', "~1"))
}
pub fn least(mut fields: Vec<String>) -> Result<(), Error> {
    fields.sort_by_cached_key(|s| s.encode_utf16().collect::<Vec<_>>());
    if let Some(f) = fields.first() {
        Err(Error::field(f))
    } else {
        Ok(())
    }
}
/// WIR-32: a page `limit`, 50 by default. Any base-10 integer is clamped to 1-200, including
/// one too large for a machine integer; anything else is refused.
pub fn page_limit(value: Option<&str>) -> Result<i64, Error> {
    let Some(value) = value else {
        return Ok(50);
    };
    let digits = value.strip_prefix(['+', '-']).unwrap_or(value);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err(Error::field("/limit"));
    }
    Ok(match value.parse::<i64>() {
        Ok(limit) => limit.clamp(1, 200),
        Err(_) if value.starts_with('-') => 1,
        Err(_) => 200,
    })
}
pub fn unknown(v: &Value, allowed: &[&str]) -> Vec<String> {
    match v.as_object() {
        Some(m) => m
            .keys()
            .filter(|k| !allowed.contains(&k.as_str()))
            .map(|k| pointer(k))
            .collect(),
        None => vec![String::new()],
    }
}

/// API-13/15, PRV-8/10: one validator for admission and OPS-23 repetition.
pub fn validate_create(v: &Value, min_runway: i64) -> Result<(), Error> {
    validate_create_fields(v, Some(min_runway))
}

pub fn validate_create_fields(v: &Value, min_runway: Option<i64>) -> Result<(), Error> {
    let mut bad = unknown(
        v,
        &[
            "provider_account",
            "offer",
            "region",
            "hostname",
            "image",
            "ssh_public_keys",
            "user_data",
            "labels",
            "runway_seconds",
            "max_commitment_sats",
            "ready_by",
            "acknowledge_purchase",
            "provider_options",
        ],
    );
    if v.get("ready_by").is_some() && ready_by(v).is_none() {
        bad.push(pointer("ready_by"));
    }
    // WIR-17: an absent account delegates selection. A present value still must be a string.
    for (k, max) in [("provider_account", 256), ("offer", 256), ("hostname", 253)] {
        if k == "provider_account" && v.get(k).is_none() {
            continue;
        }
        if !v[k]
            .as_str()
            .is_some_and(|s| !s.is_empty() && s.chars().count() <= max && !s.contains(['\r', '\n']))
        {
            bad.push(pointer(k));
        }
    }
    if v["acknowledge_purchase"] != true {
        bad.push(pointer("acknowledge_purchase"));
    }
    if !v["runway_seconds"]
        .as_i64()
        .is_some_and(|n| min_runway.is_none_or(|min| n >= min))
    {
        bad.push(pointer("runway_seconds"));
    }
    if v.get("max_commitment_sats")
        .is_some_and(|v| !v.as_i64().is_some_and(|n| n >= 0))
    {
        bad.push(pointer("max_commitment_sats"));
    }
    match v["ssh_public_keys"].as_array() {
        Some(a) if !a.is_empty() && a.len() <= 64 => {
            for (i, k) in a.iter().enumerate() {
                if !k.as_str().is_some_and(|s| {
                    s.len() <= 16384
                        && (s.starts_with("ssh-ed25519 ")
                            || s.starts_with("ssh-rsa ")
                            || s.starts_with("ecdsa-sha2-"))
                        && s.split_whitespace().nth(1).is_some_and(|s| s.len() >= 8)
                }) {
                    bad.push(format!("/ssh_public_keys/{i}"));
                }
            }
        }
        _ => bad.push(pointer("ssh_public_keys")),
    }
    for (k, max) in [("image", 256), ("region", 256)] {
        if let Some(x) = v.get(k)
            && !x.is_null()
            && !x.as_str().is_some_and(|s| !s.is_empty() && s.len() <= max)
        {
            bad.push(pointer(k));
        }
    }
    // API-13/WIR-17: user data has a size limit, including the valid empty string.
    if let Some(x) = v.get("user_data")
        && !x.is_null()
        && !x.as_str().is_some_and(|s| s.len() <= 1_048_576)
    {
        bad.push(pointer("user_data"));
    }
    if let Some(labels) = v.get("labels") {
        match labels.as_object() {
            Some(m) => {
                for (k, x) in m {
                    if !x.is_string() || k == "provisiond_operation" {
                        bad.push(format!("/labels{}", pointer(k)));
                    }
                }
            }
            None => bad.push(pointer("labels")),
        }
    }
    if !v["provider_options"].is_object() {
        bad.push(pointer("provider_options"));
    }
    least(bad).map_err(|mut e| {
        if let Some(min) = min_runway
            && e.0["details"]["field"] == "/runway_seconds"
        {
            e.0["details"]["min_runway_seconds"] = json!(min);
        }
        e
    })
}
/// WIR-1/17: UTC RFC 3339, to seconds.
pub fn ready_by(body: &Value) -> Option<&str> {
    let instant = body["ready_by"].as_str()?;
    let stem = instant
        .strip_suffix('Z')
        .or_else(|| instant.strip_suffix("+00:00"))?;
    (stem.len() == 19 && chrono::DateTime::parse_from_rfc3339(instant).is_ok()).then_some(instant)
}

/// OPS-53: the reason is shared by refusal before dispatch and release in reconciliation.
pub(crate) fn not_ready_in_time() -> Error {
    Error::new(
        "provider",
        "server not ready in time",
        false,
        json!({"reason":"not_ready_in_time"}),
    )
}

/// DOM-6/18, SEC-3/4: scrub metadata/error objects before persistence or exposure.
pub fn redact(mut value: Value) -> Value {
    match &mut value {
        Value::Object(m) => {
            for (key, value) in m.iter_mut() {
                let key = key.to_lowercase();
                if ["password", "secret", "private_key"]
                    .iter()
                    .any(|part| key.contains(part))
                    || ["token", "api_key", "authorization", "credential"].contains(&key.as_str())
                {
                    *value = json!(REDACTED);
                } else {
                    *value = redact(value.take());
                }
            }
        }
        Value::Array(a) => {
            for value in a {
                *value = redact(value.take());
            }
        }
        _ => {}
    }
    value
}

/// The marker `redact` puts in place of a value, and `redact_text` in place of a credential.
pub const REDACTED: &str = "[redacted]";

/// The stem every credential the service issues starts with: spending tokens `pvd_s_`, recovery
/// credentials `pvd_r_` and admission tokens `pvd_a_` (`auth::secret`, `Admission::issue`; D-87).
pub const CREDENTIAL_STEM: &str = "pvd_";

/// The hex digits of each secret part of an issued credential (`auth::secret`, `Admission::issue`).
const CREDENTIAL_HEX: usize = 64;
/// The fewest hex digits that make a part a credential cut short: D-87's piece of 16 bytes.
const CREDENTIAL_PIECE: usize = 16;

/// SEC-3, DOM-6 (D-90): free text has no keys, so `redact`'s key rule cannot protect it. Each
/// credential in a form the service issues, in any letter case, is replaced by `REDACTED`:
/// `pvd_s_` or `pvd_r_` with its hex part (a spending token or a recovery credential), and
/// `pvd_a_` with its digits, `.` and nonce part, then `.` and its signature part when the nonce
/// is whole (an admission token). A hex part counts with at least 16 hex digits (cut short) and
/// ends at the issued 64. Only those bytes are replaced; the rest of the text is kept, including
/// `pvd_` that starts no such form (`pvd_s_backup`, `pvd_a_2026`), and text with none is
/// returned unchanged, borrowed. A secret of another system, or an operator token (no prefix),
/// has no recognisable form and is not found here.
pub fn redact_text(text: &str) -> std::borrow::Cow<'_, str> {
    // ASCII case folding keeps every byte offset, so offsets in `folded` are offsets in `text`.
    let folded = text.to_ascii_lowercase();
    let bytes = folded.as_bytes();
    // The end of the hex part at `at`, at most 64 digits, when it has at least 16.
    let part = |at: usize| {
        let mut end = at;
        while end - at < CREDENTIAL_HEX && bytes.get(end).is_some_and(u8::is_ascii_hexdigit) {
            end += 1;
        }
        (end - at >= CREDENTIAL_PIECE).then_some(end)
    };
    let (mut out, mut copied, mut from) = (String::new(), 0, 0);
    while let Some(found) = folded[from..].find(CREDENTIAL_STEM) {
        let start = from + found;
        // The byte after the stem names the kind; the form's body starts after its `_`.
        let body = start + CREDENTIAL_STEM.len() + 2;
        let end = match (bytes.get(body - 2), bytes.get(body - 1)) {
            (Some(b's' | b'r'), Some(b'_')) => part(body),
            (Some(b'a'), Some(b'_')) => {
                let mut time = body;
                while bytes.get(time).is_some_and(u8::is_ascii_digit) {
                    time += 1;
                }
                let nonce = (time > body && bytes.get(time) == Some(&b'.'))
                    .then(|| part(time + 1))
                    .flatten();
                nonce.map(|nonce| {
                    let whole = nonce - (time + 1) == CREDENTIAL_HEX;
                    (whole && bytes.get(nonce) == Some(&b'.'))
                        .then(|| part(nonce + 1))
                        .flatten()
                        .unwrap_or(nonce)
                })
            }
            _ => None,
        };
        if let Some(end) = end {
            out.push_str(&text[copied..start]);
            out.push_str(REDACTED);
            copied = end;
            from = end;
        } else {
            from = start + 1;
        }
    }
    if copied == 0 {
        return std::borrow::Cow::Borrowed(text);
    }
    out.push_str(&text[copied..]);
    std::borrow::Cow::Owned(out)
}

/// SEC-3/4, DOM-6 (D-90): operator-supplied JSON kept in a record. `redact`'s key rule first, then
/// `redact_text` on every string value and every object key, recursively through objects and
/// arrays. A key that held a credential and now equals another key of its object gets the
/// smallest free suffix ` (2)`, ` (3)` …, so no value is lost; keys without a credential keep
/// their text. Input with no credential key and no credential form comes back equal.
pub fn redact_operator_input(value: Value) -> Value {
    fn texts(value: Value) -> Value {
        match value {
            Value::String(text) => match redact_text(&text) {
                std::borrow::Cow::Borrowed(_) => Value::String(text),
                std::borrow::Cow::Owned(redacted) => Value::String(redacted),
            },
            Value::Array(items) => Value::Array(items.into_iter().map(texts).collect()),
            Value::Object(members) => {
                let (mut kept, mut renamed) = (serde_json::Map::new(), Vec::new());
                for (key, value) in members {
                    match redact_text(&key) {
                        std::borrow::Cow::Borrowed(_) => {
                            kept.insert(key, texts(value));
                        }
                        std::borrow::Cow::Owned(new) => renamed.push((new, texts(value))),
                    }
                }
                for (key, value) in renamed {
                    let mut free = key.clone();
                    let mut n = 2;
                    while kept.contains_key(&free) {
                        free = format!("{key} ({n})");
                        n += 1;
                    }
                    kept.insert(free, value);
                }
                Value::Object(kept)
            }
            other => other,
        }
    }
    texts(redact(value))
}

/// An opaque reference: no spaces, names or contact strings (WIR-50's constraint).
pub fn opaque(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn strict_profile() {
        for s in [
            r#"{"x":{"a":1,"a":2}}"#,
            r#"{"x":[1.0]}"#,
            "1e0",
            "9007199254740992",
            r#"{"x":["a\u0000b"]}"#,
            r#"{"a\u0000b":1}"#,
        ] {
            assert!(parse(s.as_bytes()).is_err(), "{s}");
        }
        assert!(parse(&[255]).is_err());
    }
    #[test]
    fn integer_negative_zero() {
        assert_eq!(
            parse(b"-0").expect("integer negative zero is permitted"),
            json!(0)
        );
    }
    #[test]
    fn nonempty_question_query_is_part_of_target() {
        assert_ne!(
            fingerprint("POST", "/v1/machines??", &json!({})),
            fingerprint("POST", "/v1/machines", &json!({})),
            "nonempty query must remain in the fingerprint"
        );
    }
    #[test]
    fn jcs_and_fingerprint() {
        let a = parse(br#"{ "z": 2, "a":1 }"#).unwrap();
        let b = parse(br#"{"a":1,"z":2}"#).unwrap();
        assert_eq!(
            fingerprint("POST", "/v1/machines", &a),
            fingerprint("POST", "/v1/machines", &b)
        );
        assert_ne!(
            fingerprint("POST", "/v1/machines", &a),
            fingerprint("POST", "/v1/deposits", &b)
        );
        assert_ne!(
            fingerprint("POST", "/v1/machines", &a),
            fingerprint("GET", "/v1/machines", &a)
        );
        assert_eq!(
            canonical(&json!({"\u{e000}":1,"\u{10000}":2})),
            "{\"𐀀\":2,\"\":1}"
        );
    }
}
