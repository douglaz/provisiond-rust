//! OVR-19: explicit, validated parameters of the local simulator profile.
use anyhow::{Context, Result, ensure};
use serde_json::Value;
#[derive(Clone)]
pub struct Parameters {
    pub value: Value,
}
impl Parameters {
    pub fn load() -> Result<Self> {
        let path = crate::environment::var("PROVISIOND_LOCAL_PARAMETERS")
            .context("missing local parameters file")?;
        Self::new(serde_json::from_slice(&std::fs::read(path)?)?)
    }
    pub fn new(value: Value) -> Result<Self> {
        let p = Self { value };
        for k in [
            "activation_sats",
            "deposit_seconds",
            "finality_seconds",
            "tenant_seconds",
            "pending_limit",
            "admission_delay_ms",
            "admission_validity_seconds",
            "admission_capacity",
            "source_concurrency",
            "rate_interval_ms",
            "read_limit",
            "write_limit",
            "created_limit",
            "spend_limit",
            "ceiling_seconds",
            "retention_seconds",
            "receipt_seconds",
            "listing_age_seconds",
            "listing_refresh_seconds",
        ] {
            ensure!(
                p.n(k) > 0 && p.n(k) <= crate::wire::SAFE_INTEGER,
                "missing or invalid parameter {k}"
            );
        }
        // OVR-19's row "Offer-listing refresh interval": "finite, positive duration, shorter
        // than the offer-listing age" (OPS-51). Whole seconds, as the listing age is stated.
        ensure!(
            p.n("listing_refresh_seconds") < p.n("listing_age_seconds"),
            "listing_refresh_seconds must be shorter than listing_age_seconds"
        );
        for key in [
            "tenant_seconds",
            "deposit_seconds",
            "finality_seconds",
            "admission_validity_seconds",
            "retention_seconds",
            "receipt_seconds",
        ] {
            ensure!(
                chrono::Utc::now()
                    .timestamp()
                    .checked_add(p.n(key))
                    .and_then(|t| chrono::DateTime::from_timestamp(t, 0))
                    .is_some(),
                "timestamp parameter out of range: {key}"
            );
        }
        ensure!(
            p.n("ceiling_seconds") <= crate::wire::SAFE_INTEGER / 1000,
            "ceiling pacing exceeds wire range"
        );
        ensure!(
            p.n("tenant_seconds") > p.n("deposit_seconds") + p.n("finality_seconds"),
            "pending TTL must exceed expiry plus finality"
        );
        ensure!(
            p.n("receipt_seconds") == p.n("retention_seconds"),
            "receipt_seconds and retention_seconds must equal one operation replay/readability horizon"
        );
        // API-50: three fleet reads per advertised 1000 ms cadence, including
        // a partial interval. Windows start on the caller's first request.
        ensure!(
            p.n("read_limit")
                >= ((p.n("rate_interval_ms") + 999) / 1000)
                    .checked_mul(3)
                    .context("read budget overflow")?,
            "read budget must admit list, balance and machine polls at advertised cadence"
        );
        for k in [
            "lightning_floor_sats",
            "onchain_floor_sats",
            "confirmation_depth",
        ] {
            ensure!(p.n(k) > 0, "invalid rail parameter {k}");
        }
        // SEC-39: local provisional operator allowance; absent means the stated
        // created_limit, as with the existing local operator retry allowance.
        if let Some(limit) = p.value.get("operator_resolution_limit") {
            ensure!(
                limit
                    .as_i64()
                    .is_some_and(|n| n > 0 && n <= crate::wire::SAFE_INTEGER),
                "invalid operator_resolution_limit"
            );
        }
        // LDG-75/LDG-53: the operator's statement of held satoshis for the payables check.
        // Absent, no headroom check runs and the billing read reports zero held.
        if let Some(held) = p.value.get("held_sats") {
            ensure!(
                held.as_i64()
                    .is_some_and(|n| (0..=crate::wire::SAFE_INTEGER).contains(&n)),
                "invalid held_sats"
            );
        }
        Ok(p)
    }
    /// LDG-75: the stated held satoshis, if the profile states them.
    pub fn held_sats(&self) -> Option<i64> {
        self.value.get("held_sats").and_then(Value::as_i64)
    }
    pub fn n(&self, k: &str) -> i64 {
        self.value[k].as_i64().unwrap_or(0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn profile(refresh: Option<Value>) -> Value {
        let mut p = json!({"activation_sats":100,"deposit_seconds":3600,"finality_seconds":600,
            "tenant_seconds":10800,"pending_limit":64,"admission_delay_ms":50,
            "admission_validity_seconds":60,"admission_capacity":256,"source_concurrency":2,
            "rate_interval_ms":1000,"read_limit":1000,"write_limit":1000,"created_limit":100,
            "spend_limit":1000000,"ceiling_seconds":3600,"retention_seconds":86400,
            "receipt_seconds":86400,"listing_age_seconds":3600,"lightning_floor_sats":1,
            "onchain_floor_sats":20,"confirmation_depth":2});
        if let Some(value) = refresh {
            p["listing_refresh_seconds"] = value;
        }
        p
    }

    /// OVR-19, OPS-51 (pvr-e0vd): the offer-listing refresh interval is required, a finite,
    /// positive whole number of seconds, and shorter than the offer-listing age.
    #[test]
    fn the_refresh_interval_is_stated_positive_finite_and_shorter_than_the_listing_age() {
        let refused = |value: Option<Value>| {
            format!(
                "{:#}",
                Parameters::new(profile(value)).err().expect("refused")
            )
        };
        let invalid = "missing or invalid parameter listing_refresh_seconds";
        for value in [
            None,
            Some(json!(0)),
            Some(json!(-1)),
            Some(json!(1.5)),
            Some(json!(1e300)),
            Some(json!("Infinity")),
            Some(json!(null)),
            Some(json!(9_007_199_254_740_992_i64)),
        ] {
            assert_eq!(refused(value.clone()), invalid, "{value:?}");
        }
        let shorter = "listing_refresh_seconds must be shorter than listing_age_seconds";
        assert_eq!(refused(Some(json!(3600))), shorter);
        assert_eq!(refused(Some(json!(3601))), shorter);
        for valid in [1, 1800, 3599] {
            let p = Parameters::new(profile(Some(json!(valid)))).expect("valid");
            assert_eq!(p.n("listing_refresh_seconds"), valid);
        }
    }
}
