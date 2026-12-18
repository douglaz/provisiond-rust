//! PRV-44/47/51: translate LNVPS declarations and catalogue terms for the engine.
use super::*;
use anyhow::{Context, ensure};
use serde_json::Map;

pub(crate) const MONTH_BOUND: u64 = 31 * 24 * 3600;
const DEFAULT_DELETE_SECONDS: u64 = 30;

/// OVR-20, D-109/110: the pilot admission record carried on the account.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Pilot {
    max_invoice_sats: u64,
    max_daily_invoice_sats: u64,
    max_monthly_invoice_sats: u64,
    dedicated_payer: bool,
    operator_only: bool,
    #[serde(default)]
    eur_rate: Option<EurBasis>,
    // PRV-13b evidence; `pricing::traffic_sellable` reads and validates it.
    #[serde(default, rename = "traffic_evidence")]
    _traffic_evidence: Option<serde::de::IgnoredAny>,
}

/// OVR-20: the approved single-source EUR basis and its freshness bound.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct EurBasis {
    pub source: String,
    max_age_seconds: u64,
    pub offers: Vec<String>,
    pub approval: String,
}

impl EurBasis {
    pub(crate) fn max_age(&self) -> Option<chrono::TimeDelta> {
        i64::try_from(self.max_age_seconds)
            .ok()
            .filter(|&seconds| seconds > 0)
            .and_then(chrono::TimeDelta::try_seconds)
    }
}

fn pilot(config: &Value) -> anyhow::Result<Option<Pilot>> {
    // OVR-19/21: an omitted or false `internal_pilot` is off. An opt-in must
    // state a per-invoice cap and both UTC spend ceilings.
    let record = match config.get("internal_pilot") {
        None | Some(Value::Bool(false)) => return Ok(None),
        Some(record) => record,
    };
    ensure!(record.is_object(), "invalid LNVPS internal_pilot");
    serde_json::from_value::<Pilot>(record.clone())
        .ok()
        .filter(|p| {
            p.max_invoice_sats
                .checked_mul(1000)
                .is_some_and(|msat| msat > 0)
                && [p.max_daily_invoice_sats, p.max_monthly_invoice_sats]
                    .into_iter()
                    .all(|sats| (1..=i64::MAX as u64 / 1000).contains(&sats))
                && p.dedicated_payer
                && p.operator_only
                && p.eur_rate.as_ref().is_none_or(|basis| {
                    basis.source == "lnvps_exchange_rate"
                        && basis.max_age().is_some()
                        && !basis.offers.is_empty()
                        && !basis.approval.trim().is_empty()
                })
        })
        .map(Some)
        .context("invalid LNVPS internal_pilot")
}

/// D-109: validate the optional operator ceiling without exposing configuration values.
pub(crate) fn pilot_limit_msat(config: &Value) -> anyhow::Result<Option<u64>> {
    Ok(pilot(config)?.map(|p| p.max_invoice_sats * 1000))
}

/// OVR-20: the EUR basis approved for this offer by a valid pilot record.
pub(crate) fn eur_basis(config: &Value, offer: &str) -> Option<EurBasis> {
    pilot(config)
        .ok()??
        .eur_rate
        .filter(|basis| basis.offers.iter().any(|id| id == offer))
}

pub(crate) enum OrderTemplate<'a> {
    Standard(u64),
    Custom(&'a str),
}

/// PRV-47/51, D-109: only a pilot account can use a namespaced custom offer.
pub(crate) fn order_template<'a>(id: &'a str, descriptor: &Value) -> Result<OrderTemplate<'a>> {
    match id.strip_prefix("custom:") {
        Some(name)
            if pilot_limit_msat(descriptor).is_ok_and(|limit| limit.is_some())
                && catalogue::valid_offer_name(name) =>
        {
            Ok(OrderTemplate::Custom(name))
        }
        _ => decimal_id(id).map(OrderTemplate::Standard),
    }
}

/// Each DB-backed account retains its deployment terms. Only the driver owns
/// the capability and channel declarations.
pub(crate) fn engine_descriptor(account: &str, config: &Value) -> anyhow::Result<Value> {
    let mut descriptor = config.clone();
    if config["kind"] == "lnvps" {
        pilot_limit_msat(config)?;
        let allow_orders = config["allow_orders"]
            .as_bool()
            .context("LNVPS allow_orders")?;
        let base = config["base_url"].as_str().context("LNVPS base URL")?;
        super::endpoint(base)?;
        super::catalogue::custom_offers(config)?;
        let currency = crate::pricing::lnvps_currency(config).context("invalid LNVPS currency")?;
        // PRV-13: keep existing A2 account records usable with a finite bound.
        let delete_seconds = config
            .get("delete_seconds")
            .map_or(Some(DEFAULT_DELETE_SECONDS), Value::as_u64)
            .filter(|&n| n > 0 && n <= i32::MAX as u64)
            .context("invalid LNVPS delete bound")?;
        ensure!(
            config["network"]
                .as_str()
                .is_some_and(|s| invoice::NETWORKS.contains(&s))
                && config["image_id"].as_u64().is_some_and(|n| n > 0)
                && config["delivery_seconds"]
                    .as_u64()
                    .is_some_and(|n| n > 0 && n <= i32::MAX as u64),
            "invalid LNVPS network, image or delivery bound"
        );
        let declared = declaration(account, allow_orders);
        let channel = &declared.ordering_channels[0];
        descriptor.as_object_mut().context("LNVPS account configuration")?.extend(
            serde_json::from_value::<Map<String, Value>>(json!({
                "account": declared.account,
                "kind": declared.kind,
                "capabilities": declared.capabilities,
                "allow_orders": declared.allow_orders,
                "channel": "pay_first",
                "channels": ["pay_first"],
                "provider_payment": channel.provider_payment,
                "correlator": channel.correlator,
                "offer_is_resource": channel.offer_is_resource,
                "order_budget": {"limit": channel.order_budget.limit, "per_seconds": channel.order_budget.per},
                "temporary_keys": true,
                "stop_cost": declared.stop_cost,
                "delete_shape": declared.delete_shape,
                "delete_seconds": delete_seconds,
                "surviving_attachments": declared.surviving_attachments,
                "currency": currency,
            }))?,
        );
    } else if config["allow_orders"] == false {
        if let Some(capabilities) = descriptor["capabilities"].as_array_mut() {
            // DOM-16: a simulator configuration lists the capabilities it supports.
            // The effective descriptor exposes ordering only while the account has opted in.
            capabilities.retain(|capability| capability != "provision_virtual");
        }
    }
    crate::pricing::validate_descriptor(&descriptor)?;
    Ok(descriptor)
}

pub(crate) fn engine_offer(offer: Offer, descriptor: &Value) -> Value {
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
pub(crate) fn validate_create(request: &Value, descriptor: &Value, offer: &Value) -> Result<()> {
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
        .is_some_and(crate::provider::is_ed25519)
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
