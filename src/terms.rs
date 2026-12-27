//! DOM-9, DOM-16, PRV-13/44/47/51: the terms a deployment states for an LNVPS account, and what the
//! LNVPS driver declares. Plain values: nothing here holds a credential or sends a request.
use crate::{address::Address, pricing, wire};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use std::collections::BTreeSet;

pub const NETWORKS: &[&str] = &["bitcoin", "regtest", "testnet", "signet", "simnet"];

pub const MONTH_BOUND: u64 = 31 * 24 * 3600;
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
pub struct EurBasis {
    pub source: String,
    max_age_seconds: u64,
    pub offers: Vec<String>,
    pub approval: String,
}

impl EurBasis {
    pub fn max_age(&self) -> Option<chrono::TimeDelta> {
        i64::try_from(self.max_age_seconds)
            .ok()
            .filter(|&seconds| seconds > 0)
            .and_then(chrono::TimeDelta::try_seconds)
    }
}

fn pilot(config: &Value) -> Result<Option<Pilot>> {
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
pub fn pilot_limit_msat(config: &Value) -> Result<Option<u64>> {
    Ok(pilot(config)?.map(|p| p.max_invoice_sats * 1000))
}

/// OVR-20: the EUR basis approved for this offer by a valid pilot record.
pub fn eur_basis(config: &Value, offer: &str) -> Option<EurBasis> {
    pilot(config)
        .ok()??
        .eur_rate
        .filter(|basis| basis.offers.iter().any(|id| id == offer))
}

pub enum OrderTemplate<'a> {
    Standard(u64),
    Custom(&'a str),
}

/// PRV-47/51, D-109: only a pilot account can use a namespaced custom offer.
pub fn order_template<'a>(
    id: &'a str,
    descriptor: &Value,
) -> Result<OrderTemplate<'a>, wire::Error> {
    match id.strip_prefix("custom:") {
        Some(name)
            if pilot_limit_msat(descriptor).is_ok_and(|limit| limit.is_some())
                && valid_offer_name(name) =>
        {
            Ok(OrderTemplate::Custom(name))
        }
        _ => decimal_id(id).map(OrderTemplate::Standard),
    }
}

/// Each DB-backed account retains its deployment terms. Only the driver owns
/// the capability and channel declarations.
pub fn engine_descriptor(account: &str, config: &Value) -> Result<Value> {
    let mut descriptor = config.clone();
    if config["kind"] == "lnvps" {
        pilot_limit_msat(config)?;
        let allow_orders = config["allow_orders"]
            .as_bool()
            .context("LNVPS allow_orders")?;
        let base = config["base_url"].as_str().context("LNVPS base URL")?;
        Address::parse(base)
            .map_err(|_| invalid("expected HTTPS or localhost HTTP with an explicit port"))?;
        custom_offers(config)?;
        let currency = pricing::lnvps_currency(config).context("invalid LNVPS currency")?;
        // PRV-13: keep existing A2 account records usable with a finite bound.
        let delete_seconds = config
            .get("delete_seconds")
            .map_or(Some(DEFAULT_DELETE_SECONDS), Value::as_u64)
            .filter(|&n| n > 0 && n <= i32::MAX as u64)
            .context("invalid LNVPS delete bound")?;
        ensure!(
            config["network"]
                .as_str()
                .is_some_and(|s| NETWORKS.contains(&s))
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
    } else if config["allow_orders"] == false
        && let Some(capabilities) = descriptor["capabilities"].as_array_mut()
    {
        // DOM-16: a simulator configuration lists the capabilities it supports.
        // The effective descriptor exposes ordering only while the account has opted in.
        capabilities.retain(|capability| capability != "provision_virtual");
    }
    pricing::validate_descriptor(&descriptor)?;
    // PRV-44, DOM-15: project the validated deployment inputs into the same
    // declaration the driver and the engine consume. The legacy simulator profile
    // states one budget and correlator for every listed channel.
    let payment = if pricing::pay_first(&descriptor) {
        "pay_first"
    } else {
        "invoiced_later"
    };
    let channels: Vec<_> = descriptor["channels"]
        .as_array()
        .context("ordering channels")?
        .iter()
        .map(|name| {
            json!({
                "name":name,"provider_payment":payment,"correlator":descriptor["correlator"],
                "offer_is_resource":descriptor["offer_is_resource"],
                "order_budget":{"limit":descriptor["order_budget"]["limit"],
                                "per":descriptor["order_budget"]["per_seconds"]},
            })
        })
        .collect();
    descriptor["ordering_channels"] = json!(channels);
    descriptor["visibility_window"] = json!({
        "declared_seconds":descriptor["visibility_seconds"],"sample_size":0,"unmeasured":true,
    });
    let deletes = pricing::has(&descriptor, "delete_machine");
    let fields = descriptor.as_object_mut().context("descriptor fields")?;
    fields.entry("evidence_sources").or_insert_with(|| {
        if deletes {
            json!({"delete":["write_goal_state","resource_read"]})
        } else {
            json!({})
        }
    });
    for field in [
        "billing_unit",
        "traffic_bound",
        "cancellation_bound",
        "rescue_address_family",
    ] {
        fields.entry(field).or_insert(Value::Null);
    }
    Ok(descriptor)
}

pub fn decimal_id(id: &str) -> Result<u64, wire::Error> {
    // PRV-6. Only decimal digits are accepted. Digits are unreserved in a percent-encoded path.
    id.parse()
        .ok()
        .filter(|_| id.bytes().all(|b| b.is_ascii_digit()))
        .ok_or_else(|| invalid("expected a decimal LNVPS id"))
}

fn invalid(message: &str) -> wire::Error {
    wire::Error::new(
        "invalid_request",
        message,
        false,
        json!({"status": null, "accepted": false}),
    )
}

#[derive(Serialize)]
pub struct Descriptor<'a> {
    pub account: &'a str,
    pub kind: &'static str,
    pub capabilities: &'static [&'static str],
    pub ordering_channels: [OrderingChannel; 1],
    pub allow_orders: bool,
    pub evidence_sources: [&'static str; 0],
    pub visibility_window: Visibility,
    pub cancellation_bound: Option<String>,
    pub traffic_bound: Option<TrafficBound>,
    pub billing_unit: Option<BillingUnit>,
    pub rescue_address_family: Option<&'static str>,
    pub stop_cost: bool,
    pub delete_shape: &'static str,
    pub surviving_attachments: [&'static str; 0],
}

pub fn declaration(account: &str, allow_orders: bool) -> Descriptor<'_> {
    Descriptor {
        account,
        kind: "lnvps",
        capabilities: if allow_orders {
            &["list_offers", "provision_virtual", "delete_machine"]
        } else {
            &["list_offers", "delete_machine"]
        },
        ordering_channels: [OrderingChannel {
            correlator: "none",
            offer_is_resource: false,
            provider_payment: "pay_first",
            order_budget: OrderBudget {
                limit: 20,
                per: 3600,
            },
        }],
        allow_orders,
        evidence_sources: [],
        visibility_window: Visibility {
            declared_seconds: None,
            sample_size: 0,
            unmeasured: true,
        },
        cancellation_bound: None,
        traffic_bound: None,
        billing_unit: None,
        rescue_address_family: None,
        // PRV-13/13a/13b: absent read completes the queued immediate destroy.
        stop_cost: true,
        delete_shape: "immediate_destroy",
        surviving_attachments: [],
    }
}

#[derive(Serialize)]
pub struct OrderingChannel {
    pub correlator: &'static str,
    pub offer_is_resource: bool,
    pub provider_payment: &'static str,
    pub order_budget: OrderBudget,
}

#[derive(Serialize)]
pub struct OrderBudget {
    pub limit: u64,
    pub per: u64,
}

#[derive(Serialize)]
pub struct Visibility {
    pub declared_seconds: Option<u64>,
    pub sample_size: u64,
    pub unmeasured: bool,
}

#[derive(Serialize)]
pub struct BillingUnit {
    pub seconds: u64,
    pub native_floor: Option<String>,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
pub enum TrafficBound {
    Unlimited,
    #[serde(rename = "throttled_no_overage_gb")]
    ThrottledNoOverage(u32),
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum DiskType {
    Hdd,
    Ssd,
    #[serde(other)]
    Unknown,
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum DiskInterface {
    Sata,
    Scsi,
    Pcie,
    #[serde(other)]
    Unknown,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CustomOffer {
    pub id: String,
    pub name: String,
    pub pricing_id: u64,
    pub cpu: u16,
    pub memory: u64,
    pub disk: u64,
    pub disk_type: DiskType,
    pub disk_interface: DiskInterface,
    pub transfer_gb: u32,
    #[serde(default = "one_address")]
    pub ip4_count: u16,
    #[serde(default = "one_address")]
    pub ip6_count: u16,
}

fn one_address() -> u16 {
    1
}

pub fn valid_offer_name(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 249
        && id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_-".contains(&byte))
}

pub fn custom_offers(config: &Value) -> Result<Vec<CustomOffer>> {
    let Some(settings) = config.get("custom_offers") else {
        return Ok(Vec::new());
    };
    let offers: Vec<CustomOffer> = serde_json::from_value(settings.clone())
        .map_err(|_| anyhow::anyhow!("invalid LNVPS custom_offers"))?;
    let mut ids = BTreeSet::new();
    for offer in &offers {
        ensure!(
            valid_offer_name(&offer.id)
                && ids.insert(offer.id.as_str())
                && !offer.name.trim().is_empty()
                && !offer.name.chars().any(char::is_control)
                && offer.pricing_id > 0
                && offer.cpu > 0
                && offer.memory > 0
                && offer.disk > 0
                && offer.disk_type != DiskType::Unknown
                && offer.disk_interface != DiskInterface::Unknown
                && offer.transfer_gb > 0,
            "invalid or duplicate LNVPS custom offer"
        );
    }
    Ok(offers)
}

impl CustomOffer {
    pub fn spec(&self) -> Value {
        json!({
            "pricing_id":self.pricing_id, "cpu":self.cpu, "memory":self.memory, "disk":self.disk,
            "disk_type":self.disk_type, "disk_interface":self.disk_interface, "transfer_gb":self.transfer_gb,
            "ip4_count":self.ip4_count, "ip6_count":self.ip6_count,
        })
    }
}
