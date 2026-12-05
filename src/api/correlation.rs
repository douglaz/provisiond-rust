//! WIR-4, API-28, SEC-3 (D-87): whether the caller's `X-Correlation-Id` is adopted.
//!
//! WIR-4 lets the server adopt the caller's correlation id or generate one. The id is printed in
//! every line about the request, returned in the reply and stored with an operation (API-28), so a
//! value that could be a credential is never adopted: SEC-3 keeps credentials out of log lines,
//! results and stored metadata. `connection` asks this once, after the whole request (its body
//! included) is read and before anything about the request is printed or stored.
use crate::{http::Request, wire};

/// The stem every credential the service issues starts with: spending tokens `pvd_s_`, recovery
/// credentials `pvd_r_` and admission tokens `pvd_a_` (`auth::secret`, `Admission::issue`).
const CREDENTIAL_STEM: &str = "pvd_";

/// The caller's correlation id when it is adopted; `None` when the header is absent, oversized
/// (over 128 bytes), not printable ASCII, or could be a secret. On `None` the caller generates an
/// id exactly as for an absent header. The value is only compared here: nothing prints it.
pub(super) fn adopted(r: &Request, operator: bool) -> Option<&str> {
    let value = r.headers.get("x-correlation-id")?;
    // Unchanged from before D-87: printable ASCII, at most 128 bytes.
    if value.len() > 128 || !value.bytes().all(|b| b.is_ascii_graphic()) {
        return None;
    }
    // Any credential form the service issues, in any letter case, anywhere in the value.
    if value.to_ascii_lowercase().contains(CREDENTIAL_STEM) {
        return None;
    }
    // The credentials this request carries: its bearer (a spending token, a recovery credential
    // or an operator token, whichever listener), its idempotency key, and a signup's admission
    // token from the body. The value may not contain any of them, nor a piece of the bearer or
    // the admission token; the key is the caller's own text, so only the whole key counts.
    let authorization = header(r, "authorization");
    let bearer = authorization
        .split_once(' ')
        .map_or(authorization, |(_, token)| token)
        .trim();
    let key = header(r, "idempotency-key");
    if contains(value, key) || shares(value, bearer) {
        return None;
    }
    // API-7: no body is read before authentication, except the customer signup route's, which has
    // no authentication and whose handler parses it anyway (WIR-12). It is parsed by the handler's
    // own strict parser, so a body the handler refuses before consuming its token (a duplicated
    // member, for example) declines the value rather than hiding the token from the comparison.
    let path = r.target.split('?').next().unwrap_or(&r.target);
    if !operator && r.method == "POST" && path == "/v1/enrol" {
        let Ok(body) = wire::parse(&r.body) else {
            return None;
        };
        if shares(value, body["admission_token"].as_str().unwrap_or("").trim()) {
            return None;
        }
    }
    Some(value)
}

/// A piece this long of a carried credential is treated as the credential: an issued one is a
/// public stem and 64 hex characters, so its hex alone, or most of it, is as good as the whole.
const PIECE: usize = 16;

/// Whether `value` contains `secret`. An empty secret is absent and contains nothing.
fn contains(value: &str, secret: &str) -> bool {
    !secret.is_empty() && value.contains(secret)
}

/// Whether `value` contains `secret`, or any `PIECE`-byte piece of `value` occurs in `secret`.
/// `value` is printable ASCII, so byte windows are whole characters.
fn shares(value: &str, secret: &str) -> bool {
    contains(value, secret)
        || (!secret.is_empty()
            && value.len() >= PIECE
            && (0..=value.len() - PIECE).any(|at| secret.contains(&value[at..at + PIECE])))
}

fn header<'a>(r: &'a Request, name: &str) -> &'a str {
    r.headers.get(name).map(String::as_str).unwrap_or("").trim()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;

    fn request(headers: &[(&str, &str)], body: &str) -> Request {
        request_to("/v1/machines", headers, body)
    }

    fn request_to(target: &str, headers: &[(&str, &str)], body: &str) -> Request {
        Request {
            method: "POST".into(),
            target: target.into(),
            headers: headers
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect::<BTreeMap<_, _>>(),
            body: body.as_bytes().to_vec(),
        }
    }

    const BEARER: &str = "pvd_s_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const RECOVERY: &str = "pvd_r_fedcba9876543210fedcba9876543210fedcba9876543210fedcba98765432";
    const ADMISSION: &str = "pvd_a_1764900000.00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff.ffeeddccbbaa99887766554433221100ffeeddccbbaa99887766554433221100";
    const OPERATOR: &str = "operator-token-0123456789abcdef0123456789abcdef";
    const KEY: &str = "create-key-20261205-a1b2c3";

    fn adopts(correlation: &str, headers: &[(&str, &str)], body: &str) -> bool {
        adopts_at("/v1/machines", correlation, headers, body)
    }

    fn adopts_at(target: &str, correlation: &str, headers: &[(&str, &str)], body: &str) -> bool {
        adopts_on(false, target, correlation, headers, body)
    }

    fn adopts_on(
        operator: bool,
        target: &str,
        correlation: &str,
        headers: &[(&str, &str)],
        body: &str,
    ) -> bool {
        let mut all = headers.to_vec();
        all.push(("x-correlation-id", correlation));
        let r = request_to(target, &all, body);
        let adopted = adopted(&r, operator);
        assert!(adopted.is_none() || adopted == Some(correlation));
        adopted.is_some()
    }

    fn signup(correlation: &str, body: &str) -> bool {
        adopts_at("/v1/enrol", correlation, &[], body)
    }

    // WIR-4/API-28: an ordinary id is adopted as sent; for an absent one the caller makes a new id.
    #[test]
    fn an_ordinary_correlation_id_is_adopted_as_sent() {
        let carried = [
            ("authorization", "Bearer pvd_s_00ff"),
            ("idempotency-key", KEY),
        ];
        for id in [
            "0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11",
            "trace.42:span-7",
            &"a".repeat(128),
        ] {
            assert!(adopts(id, &carried, "{}"), "{id}");
        }
        assert_eq!(adopted(&request(&carried, "{}"), false), None);
    }

    // Unchanged before and after D-87: over 128 bytes or not printable ASCII is not adopted.
    #[test]
    fn the_printable_rule_and_the_length_limit_are_unchanged() {
        assert!(!adopts(&"a".repeat(129), &[], ""));
        for id in ["with space", "tab\there", "caf\u{e9}"] {
            assert!(!adopts(id, &[], ""), "{id:?}");
        }
        // As before D-87, an empty value passes both rules and is adopted.
        assert!(adopts("", &[("idempotency-key", KEY)], ""));
    }

    // SEC-3 (D-87): the request's own bearer, whatever its form and listener, equal or contained.
    #[test]
    fn the_requests_bearer_is_never_adopted() {
        for bearer in [BEARER, RECOVERY, OPERATOR] {
            let authorization = format!("Bearer {bearer}");
            let headers = [("authorization", authorization.as_str())];
            assert!(!adopts(bearer, &headers, ""));
            assert!(!adopts(&format!("x-{bearer}-y"), &headers, ""));
        }
        // The operator token has no stem: only the bearer comparison refuses it.
        assert!(adopts(OPERATOR, &[], ""));
        // A token without the `Bearer` scheme, or after another scheme, still counts.
        assert!(!adopts(OPERATOR, &[("authorization", OPERATOR)], ""));
        let basic = format!("Basic   {OPERATOR}");
        assert!(!adopts(OPERATOR, &[("authorization", basic.as_str())], ""));
    }

    // SEC-3 (D-87): the request's idempotency key, equal or contained.
    #[test]
    fn the_requests_idempotency_key_is_never_adopted() {
        let headers = [("idempotency-key", KEY)];
        assert!(!adopts(KEY, &headers, "{}"));
        assert!(!adopts(&format!("trace-{KEY}-1"), &headers, "{}"));
        assert!(adopts("trace-1", &headers, "{}"));
    }

    // SEC-3 (D-87): a signup's admission token, read from the body before anything is printed.
    #[test]
    fn a_signups_admission_token_is_never_adopted() {
        // An issued admission token is longer than 128 bytes, so the length rule alone already
        // kept it out before D-87; its first 128 bytes carry the credential stem, its last 128
        // bytes are a piece of it.
        assert!(ADMISSION.len() > 128);
        let body = format!("{{\"admission_token\":\"{ADMISSION}\"}}");
        assert!(!signup(ADMISSION, &body));
        assert!(!signup(ADMISSION.get(..128).unwrap(), &body));
        let last = ADMISSION.get(ADMISSION.len() - 128..).unwrap();
        assert!(!signup(last, &body));
        // A value with no stem in the body's admission_token field: only the body comparison
        // can refuse it.
        let short = "admission-0123456789";
        let body_short = format!("{{\"admission_token\":\"{short}\"}}");
        assert!(!signup(short, &body_short));
        assert!(!signup(&format!("t-{short}"), &body_short));
        // A body without the field refuses nothing by itself.
        assert!(signup(short, "{\"amount_sats\":60}"));
        // The handler's own strict parser: a body it refuses (not JSON, a duplicated member, which
        // it refuses before consuming the token) declines the value; so does a larger valid body.
        assert!(!signup(short, "{broken"));
        assert!(!signup(short, ""));
        let twice = format!("{{\"admission_token\":\"{ADMISSION}\",\"admission_token\":\"x\"}}");
        assert!(!signup(last, &twice));
        assert!(!signup("trace-1", &twice));
        let padded = format!("{body}{}", " ".repeat(8192));
        assert!(!signup(last, &padded));
        assert!(signup("trace-1", &padded));
    }

    // API-7 (D-87): no body is read but the customer listener's signup route's.
    #[test]
    fn only_the_customer_signup_body_is_read() {
        let short = "admission-0123456789";
        let body = format!("{{\"admission_token\":\"{short}\"}}");
        assert!(adopts(short, &[], &body));
        assert!(adopts(short, &[], "{broken"));
        assert!(adopts_at("/v1/recovery/revoke", short, &[], &body));
        assert!(!adopts_at("/v1/enrol?x=1", short, &[], &body));
        // The operator listener authenticates first, so it reads no body here.
        assert!(adopts_on(true, "/v1/enrol", short, &[], &body));
        assert!(adopts_on(true, "/v1/enrol", short, &[], "{broken"));
        let mut get = request_to("/v1/enrol", &[("x-correlation-id", short)], &body);
        get.method = "GET".into();
        assert_eq!(adopted(&get, false), Some(short));
    }

    // SEC-3 (D-87): a piece of 16 bytes or more of a carried secret counts as the secret.
    #[test]
    fn a_piece_of_a_carried_secret_is_never_adopted() {
        let authorization = format!("Bearer {BEARER}");
        let headers = [("authorization", authorization.as_str())];
        let hex = BEARER.strip_prefix("pvd_s_").unwrap();
        assert!(!adopts(hex, &headers, ""));
        assert!(!adopts(&hex[10..26], &headers, ""));
        assert!(!adopts(&format!("trace-{}", &hex[..20]), &headers, ""));
        // Fifteen bytes is below the piece length.
        assert!(adopts(&hex[..15], &headers, ""));
        // The first 128 bytes of a long operator token.
        let long = format!("operator-{}", "0123456789abcdef".repeat(10));
        let authorization = format!("Bearer {long}");
        let headers = [("authorization", authorization.as_str())];
        assert!(!adopts(&long[..128], &headers, ""));
        // The idempotency key is the caller's own text: only the whole key counts, so an id that
        // shares part of it (a date, a service name) is still adopted.
        let headers = [("idempotency-key", KEY)];
        assert!(adopts(&KEY[2..20], &headers, ""));
        assert!(adopts("req-20261205-a1b2c3-trace", &headers, ""));
    }

    // SEC-3 (D-87): any value carrying a credential stem, in any letter case and at any position,
    // also when it is no real credential and the request carries nothing.
    #[test]
    fn a_value_with_a_credential_prefix_is_never_adopted() {
        for id in [
            "pvd_s_made-up",
            "pvd_r_made-up",
            "pvd_a_made-up",
            "PVD_S_made-up",
            "trace-pvd_x-pvd_r_1",
            "pvd_",
        ] {
            assert!(!adopts(id, &[], ""), "{id}");
        }
        assert!(adopts("pvd-s-not-a-stem", &[], ""));
    }

    // An empty or blank credential header compares as absent, so it refuses nothing.
    #[test]
    fn empty_credentials_refuse_nothing() {
        let headers = [("authorization", "Bearer "), ("idempotency-key", "  ")];
        assert!(adopts("trace-1", &headers, "{\"admission_token\":\"\"}"));
    }
}
