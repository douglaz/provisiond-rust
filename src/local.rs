//! OVR-19: explicit, validated parameters of the local simulator profile.
use anyhow::{Context, Result, ensure};
use serde_json::Value;
/// LDG-53: the deployment states how to count the local, encumbered part of a channel.
#[derive(Clone, Copy)]
pub enum ChannelBalanceTreatment {
    FaceValue,
    ExcludeEncumbered,
}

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
            "destroyed_limit",
            "operator_resolution_limit",
            "operator_retry_limit",
            "operator_keep_limit",
            "operator_suspension_limit",
            "operator_account_status_limit",
            "operator_billing_limit",
            "spend_limit",
            "ceiling_seconds",
            "retention_seconds",
            "receipt_seconds",
            "listing_age_seconds",
            "listing_refresh_seconds",
            // LDG-40: the greatest age of the solvency check that a sale may rely on.
            "solvency_check_age_seconds",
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
        // D-211: the customers behind one address share its allowance, so it holds at least one of theirs.
        for (shared, own) in [
            ("source_read_limit", "read_limit"),
            ("source_write_limit", "write_limit"),
        ] {
            ensure!(
                p.value.get(shared).is_none()
                    || (p.n(own)..=crate::wire::SAFE_INTEGER).contains(&p.n(shared)),
                "{shared} must be a whole number and not below {own}"
            );
        }
        for k in [
            "lightning_floor_sats",
            "onchain_floor_sats",
            "confirmation_depth",
        ] {
            ensure!(p.n(k) > 0, "invalid rail parameter {k}");
        }
        // SEC-39 (D-131): the override path names one principal, one incident and an end no more
        // than a day away. A principal cannot state it for itself: no request carries it.
        if let Some(stated) = p.value.get("operator_ceiling_override") {
            let reference = |name: &str| stated[name].as_str().is_some_and(crate::wire::opaque);
            let end = stated["until"]
                .as_str()
                .filter(|t| t.ends_with('Z'))
                .and_then(|t| chrono::DateTime::parse_from_rfc3339(t).ok());
            ensure!(
                stated.as_object().is_some_and(|o| o.len() == 3)
                    && reference("principal")
                    && reference("incident")
                    && end
                        .is_some_and(|end| end <= chrono::Utc::now() + chrono::TimeDelta::days(1)),
                "operator_ceiling_override needs principal, incident and an until within a day"
            );
        }
        ensure!(
            p.value.get("held_sats").is_none(),
            "held_sats has been replaced by observed holdings"
        );
        ensure!(
            p.value.get("channel_balance_treatment").is_none()
                || p.channel_balance_treatment().is_some(),
            "channel_balance_treatment must be face_value or exclude_encumbered"
        );
        Ok(p)
    }

    pub fn channel_balance_treatment(&self) -> Option<ChannelBalanceTreatment> {
        match self.value["channel_balance_treatment"].as_str()? {
            "face_value" => Some(ChannelBalanceTreatment::FaceValue),
            "exclude_encumbered" => Some(ChannelBalanceTreatment::ExcludeEncumbered),
            _ => None,
        }
    }
    /// SEC-39: the incident under which `principal` may pass its ceilings now, if one is stated.
    pub fn ceiling_override(&self, principal: &str) -> Option<&str> {
        let stated = self.value.get("operator_ceiling_override")?;
        let until = chrono::DateTime::parse_from_rfc3339(stated["until"].as_str()?).ok()?;
        (stated["principal"] == principal && chrono::Utc::now() < until)
            .then(|| stated["incident"].as_str())
            .flatten()
    }
    /// D-211: the requests of one interval, for one principal or for all behind one source address.
    pub fn pacing(&self, source: bool, write: bool) -> i64 {
        let (own, shared) = if write {
            ("write_limit", "source_write_limit")
        } else {
            ("read_limit", "source_read_limit")
        };
        let stated = source && self.value.get(shared).is_some();
        self.n(if stated { shared } else { own })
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
            "destroyed_limit":100,"operator_resolution_limit":100,"operator_retry_limit":100,
            "operator_keep_limit":100,"operator_suspension_limit":100,"operator_account_status_limit":100,"operator_billing_limit":100,
            "spend_limit":1000000,"ceiling_seconds":3600,"retention_seconds":86400,
            "receipt_seconds":86400,"listing_age_seconds":3600,"lightning_floor_sats":1,
            "solvency_check_age_seconds":60,"onchain_floor_sats":20,"confirmation_depth":2});
        if let Some(value) = refresh {
            p["listing_refresh_seconds"] = value;
        }
        p
    }

    /// D-211: an address has the allowance of one customer, unless the deployment states a larger one.
    #[test]
    fn the_allowance_of_an_address_is_never_below_that_of_a_customer() {
        let stated = |value: Value| {
            let mut p = profile(Some(json!(1800)));
            p["source_write_limit"] = value;
            Parameters::new(p)
        };
        let paced = Parameters::new(profile(Some(json!(1800)))).unwrap();
        assert_eq!(paced.pacing(true, true), 1000);
        let paced = stated(json!(4000)).unwrap();
        assert_eq!(
            [(true, true), (false, true), (true, false)].map(|(s, w)| paced.pacing(s, w)),
            [4000, 1000, 1000]
        );
        for value in [
            json!(999),
            json!(-1),
            json!("4000"),
            json!(1e300),
            json!(null),
        ] {
            assert!(stated(value.clone()).is_err(), "{value}");
        }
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

    /// LDG-40, OVR-19, SEC-39, CNF-70, CNF-253: the solvency check's greatest age and every ceiling are stated,
    /// and the override is one principal's, for one incident, until a stated instant within a day.
    #[test]
    fn ceilings_have_no_default_and_the_override_is_bounded() {
        // CNF-70: the runbook records each ceiling, what it counts and where it is enforced.
        let runbook = include_str!("../docs/runbook.md");
        let recorded = |name: &str| runbook.contains(&format!("\n| `{name}` | "));
        let limits = [
            "created_limit",
            "destroyed_limit",
            "spend_limit",
            "operator_resolution_limit",
            "operator_retry_limit",
            "operator_keep_limit",
            "operator_suspension_limit",
            "operator_account_status_limit",
            "operator_billing_limit",
        ];
        assert!(limits.iter().all(|name| recorded(name)));
        assert_eq!(runbook.matches("_limit` | ").count(), limits.len());
        for name in limits
            .into_iter()
            .chain(["ceiling_seconds", "solvency_check_age_seconds"])
        {
            let mut p = profile(Some(json!(1800)));
            p.as_object_mut().expect("object").remove(name);
            let error = Parameters::new(p).err().expect("refused").to_string();
            assert_eq!(error, format!("missing or invalid parameter {name}"));
        }
        let stated = |value: Value| {
            let mut p = profile(Some(json!(1800)));
            p["operator_ceiling_override"] = value;
            Parameters::new(p)
        };
        let at = |hours: i64| {
            let time = chrono::Utc::now() + chrono::TimeDelta::hours(hours);
            time.to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
        };
        let value = |hours| json!({"principal":"operator-a","incident":"inc-1","until":at(hours)});
        let open = stated(value(23)).expect("valid");
        assert_eq!(open.ceiling_override("operator-a"), Some("inc-1"));
        assert_eq!(open.ceiling_override("operator-b"), None);
        let ended = stated(value(-1)).expect("an ended override does not stop a start");
        assert_eq!(ended.ceiling_override("operator-a"), None);
        let mut unnamed = value(1);
        unnamed["incident"] = json!("has space");
        for bad in [
            value(25),
            unnamed,
            json!({"principal":"operator-a"}),
            json!(true),
        ] {
            assert!(stated(bad.clone()).is_err(), "{bad}");
        }
    }
}
