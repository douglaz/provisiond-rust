//! PRV-44/47/51: translate LNVPS declarations and catalogue terms for the engine.
use super::*;

pub(in crate::engine) fn engine_offer(offer: Offer, descriptor: &Value) -> Value {
    let scale = match offer.currency.as_str() {
        "BTC" => Some(crate::pricing::BTC_SCALE),
        "EUR" => Some(2),
        _ => None,
    };
    let monthly = offer.recurring_period == "month"
        && offer.setup_fee == "0"
        && scale.is_some_and(|scale| crate::pricing::positive(&offer.recurring_price, scale));
    let mut mapped = json!(offer);
    mapped["attachments"] = json!([]);
    mapped["period_seconds"] = json!(offer.billing_unit_seconds);
    if monthly {
        // PRV-51 fixes the upper bound for the calendar month the provider reports.
        // PRV-31's cancellation bound is supplied by the offer or descriptor.
        mapped["billing_unit"] = json!({"seconds": MONTH_BOUND, "native_floor": null});
        mapped["billing_unit_seconds"] = json!(MONTH_BOUND);
        mapped["period_seconds"] = json!(MONTH_BOUND);
        // PRV-13b/13c: a reported quota cannot be sold against older throttle terms.
        // The descriptor and dated evidence must apply to this exact threshold.
        let mut traffic_matches = true;
        if let Some(quota) = mapped["metadata"]
            .get("transfer_gb")
            .filter(|v| !v.is_null())
        {
            let bound = &descriptor["traffic_bound"][offer.id.as_str()];
            traffic_matches = quota
                .as_u64()
                .is_some_and(|gb| gb > 0 && bound["throttled_no_overage_gb"].as_u64() == Some(gb));
            if traffic_matches {
                mapped["traffic_bound"] = json!({"throttled_no_overage_gb":quota});
            }
        }
        mapped["sellable"] =
            json!(traffic_matches && crate::pricing::lnvps_sale_terms(&mapped, descriptor));
    }
    mapped
}

/// PRV-47: validate the caller values that the engine will use to place the order.
pub(in crate::engine) fn validate_create(
    request: &Value,
    descriptor: &Value,
    offer: &Value,
) -> Result<()> {
    let mut bad = Vec::new();
    if !request["image"].is_null()
        && request["image"].as_str() != Some(&descriptor["image_id"].to_string())
    {
        bad.push("/image".into());
    }
    if !request["region"].is_null()
        && !offer["regions"]
            .as_array()
            .is_some_and(|list| list.contains(&request["region"]))
    {
        bad.push("/region".into());
    }
    if !request["ssh_public_keys"][0]
        .as_str()
        .is_some_and(super::super::is_ed25519)
    {
        bad.push("/ssh_public_keys/0".into());
    }
    if !request["offer"]
        .as_str()
        .is_some_and(|id| order_template(id, descriptor).is_ok())
    {
        bad.push("/offer".into());
    }
    if !request["user_data"].is_null() {
        bad.push("/user_data".into());
    }
    for option in request["provider_options"]
        .as_object()
        .into_iter()
        .flatten()
    {
        bad.push(format!("/provider_options{}", wire::pointer(option.0)));
    }
    wire::least(bad).map_err(|mut error| {
        error.0["details"]["accepted"] = json!(false);
        error
    })
}
