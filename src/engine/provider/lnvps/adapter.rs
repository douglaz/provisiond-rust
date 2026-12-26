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
        && scale.is_some_and(|scale| {
            crate::pricing::minor(&offer.recurring_price, scale).is_ok_and(|price| price > 0)
        });
    let mut mapped = json!(offer);
    mapped["attachments"] = json!([]);
    mapped["period_seconds"] = json!(offer.billing_unit_seconds);
    if monthly {
        // PRV-31 and D-104. The pinned provider's dates use UTC.
        mapped["cancellation_bound"] = json!(chrono::Utc::now().date_naive().to_string());
        mapped["billing_unit"] = json!({"seconds": MONTH_BOUND, "native_floor": null});
        mapped["billing_unit_seconds"] = json!(MONTH_BOUND);
        mapped["period_seconds"] = json!(MONTH_BOUND);
        mapped["sellable"] = json!(crate::pricing::lnvps_sale_terms(&mapped, descriptor));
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
