//! DOM-9, DOM-16, PRV-13/44/47/51: the terms a deployment states for an LNVPS or a Hetzner Cloud account,
//! and what their drivers declare. Plain values: nothing here holds a credential or sends a request. CNF-144:
//! this layer is the only place outside the driver that may state such a term; `core` cannot name it.
use crate::{address::Address, pricing, wire};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use std::collections::BTreeSet;

pub const NETWORKS: &[&str] = &["bitcoin", "regtest", "testnet", "signet", "simnet"];

pub const MONTH_BOUND: u64 = 31 * 24 * 3600;
const DEFAULT_DELETE_SECONDS: u64 = 30;
/// OVR-20: the only source that an approved EUR basis may name.
pub(crate) const RATE_SOURCE: &str = "lnvps_exchange_rate";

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
                    basis.source == RATE_SOURCE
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
    ensure!(
        config["kind"] == "lnvps"
            || matches!(
                config["kind"].as_str(),
                Some("local_simulator" | HETZNER | ROBOT)
            ) && !pricing::pay_first(config),
        "unsupported provider account kind"
    );
    if config["kind"] == "lnvps" {
        pilot_limit_msat(config)?;
        let allow_orders = config["allow_orders"]
            .as_bool()
            .context("LNVPS allow_orders")?;
        let base = config["base_url"].as_str().context("LNVPS base URL")?;
        Address::parse(base)
            .map_err(|_| invalid("expected HTTPS or localhost HTTP with an explicit port"))?;
        custom_offers(config)?;
        let currency = lnvps_currency(config).context("invalid LNVPS currency")?;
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
    } else if matches!(config["kind"].as_str(), Some(HETZNER | ROBOT)) {
        let declared = if config["kind"] == ROBOT {
            robot_declaration(account, config)?
        } else {
            hetzner_declaration(account, config)?
        };
        descriptor
            .as_object_mut()
            .context("Hetzner account configuration")?
            .extend(declared);
    } else if config["allow_orders"] == false
        && let Some(capabilities) = descriptor["capabilities"].as_array_mut()
    {
        // DOM-16: a simulator configuration lists the capabilities it supports.
        // The effective descriptor exposes ordering only while the account has opted in.
        capabilities.retain(|capability| capability != "provision_virtual");
    }
    if config["kind"] != ROBOT {
        ensure!(
            descriptor["correlator"] != "per_order_key",
            "unsupported correlator"
        );
        descriptor
            .as_object_mut()
            .context("descriptor fields")?
            .remove("cancellation_date_zone");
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
        .ok_or_else(|| invalid("expected a decimal provider id"))
}

pub const HETZNER: &str = "hetzner_cloud";
pub const ROBOT: &str = "hetzner_robot";
/// Published limit of a server's `user_data` (read 2026-12-29).
const HETZNER_USER_DATA: usize = 32 * 1024;

/// D-151: one product that the operator sells: a server type at a location with an image.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HetznerOffer {
    pub id: String,
    pub name: String,
    pub server_type: String,
    pub location: String,
    pub image: String,
}

pub fn hetzner_offers(config: &Value) -> Result<Vec<HetznerOffer>> {
    let offers: Vec<HetznerOffer> = serde_json::from_value(config["offers"].clone())
        .map_err(|_| anyhow::anyhow!("invalid Hetzner offers"))?;
    let mut ids = BTreeSet::new();
    for offer in &offers {
        let slug = |s: &str| valid_offer_name(&s.replace('.', "-"));
        ensure!(
            valid_offer_name(&offer.id)
                && ids.insert(offer.id.as_str())
                && !offer.name.trim().is_empty()
                && !offer.name.chars().any(char::is_control)
                && slug(&offer.server_type)
                && slug(&offer.location)
                && slug(&offer.image),
            "invalid or duplicate Hetzner offer"
        );
    }
    Ok(offers)
}

/// The currencies that the provider bills an account in, each with 100 cents.
pub const HETZNER_CURRENCIES: [&str; 2] = ["EUR", "USD"];

/// The most hours in a month.
pub const MONTH_HOURS: u16 = 744;

/// D-152: the most that one account may hold and may cost in a UTC month.
#[derive(Clone, Copy)]
pub struct Caps {
    pub servers: i64,
    pub month_cents: i64,
}

/// D-152: both caps, which a Hetzner account must state. Zero is a cap too: it sells nothing.
pub fn caps(config: &Value) -> Result<Option<Caps>> {
    if !matches!(config["kind"].as_str(), Some(HETZNER | ROBOT)) {
        return Ok(None);
    }
    let cap = |name: &str| {
        config[name]
            .as_i64()
            .filter(|cap| (0..=100_000_000).contains(cap))
            .with_context(|| format!("a Hetzner account must state {name}"))
    };
    Ok(Some(Caps {
        servers: cap("max_servers")?,
        month_cents: cap("max_month_cents")?,
    }))
}

/// D-181: how long this account keeps the disk of a machine whose paid runway is over. `None`: such a machine is
/// deleted at once.
pub fn grace_seconds(config: &Value) -> Result<Option<i64>> {
    let stated = &config["grace_seconds"];
    ensure!(
        config["kind"] != ROBOT || config.get("grace_seconds").is_none(),
        "Robot does not support grace_seconds"
    );
    if config["kind"] != HETZNER || stated.is_null() {
        return Ok(None);
    }
    let seconds = stated.as_i64().filter(|n| (1..=30 * 86_400).contains(n));
    seconds
        .map(Some)
        .context("invalid Hetzner grace_seconds: 1 second to 30 days")
}

/// D-153: the part of the provider's allowance that is never sold, in percent.
pub fn traffic_headroom_percent(config: &Value) -> Result<u64> {
    config
        .get("traffic_headroom_percent")
        .map_or(Some(50), Value::as_u64)
        .filter(|percent| (1..=99).contains(percent))
        .context("invalid Hetzner traffic_headroom_percent")
}

/// D-151: validate the deployment's settings, and give what the driver declares.
fn hetzner_declaration(account: &str, config: &Value) -> Result<Map<String, Value>> {
    caps(config)?;
    grace_seconds(config)?;
    traffic_headroom_percent(config)?;
    ensure!(
        !hetzner_offers(config)?.is_empty(),
        "a Hetzner account must state its offers"
    );
    // An order's key is named by its operation, so the marker is never such a name.
    ensure!(
        config["project_marker"]
            .as_str()
            .is_some_and(|name| valid_offer_name(name)
                && name.len() <= 63
                && uuid::Uuid::parse_str(name).is_err()),
        "a Hetzner account must state project_marker, the name of an SSH key in its project"
    );
    ensure!(
        config["currency"]
            .as_str()
            .is_some_and(|code| HETZNER_CURRENCIES.contains(&code))
            && matches!(config["price_basis"].as_str(), Some("net" | "gross"))
            && config["traffic_unread_seconds"]
                .as_u64()
                .is_some_and(|n| n > 0 && n <= i32::MAX as u64),
        "a Hetzner account must state currency EUR or USD, price_basis and traffic_unread_seconds"
    );
    let allow_orders = config["allow_orders"]
        .as_bool()
        .context("Hetzner allow_orders")?;
    let capabilities: &[&str] = if allow_orders {
        &["list_offers", "provision_virtual", "delete_machine"]
    } else {
        &["list_offers", "delete_machine"]
    };
    Ok(serde_json::from_value(json!({
        "account": account,
        "capabilities": capabilities,
        "channel": "api",
        "channels": ["api"],
        "provider_payment": "invoiced_later",
        "correlator": "operation_id",
        "offer_is_resource": false,
        "order_budget": {"limit": 20, "per_seconds": 3600},
        "temporary_keys": true,
        "stop_cost": true,
        "delete_shape": "immediate_destroy",
        "surviving_attachments": [],
        // PRV-31: an hourly server has no minimum term, so any day will do.
        "cancellation_bound": "2000-01-01",
        "traffic_stop": true,
        "max_user_data_bytes": HETZNER_USER_DATA,
    }))?)
}

/// PRV-32/34/38/40/42/44: only the auction market is reachable.
fn robot_declaration(account: &str, config: &Value) -> Result<Map<String, Value>> {
    caps(config)?;
    grace_seconds(config)?;
    let allow_orders = config
        .get("allow_orders")
        .map_or(Some(false), Value::as_bool)
        .context("Robot allow_orders must be boolean")?;
    ensure!(
        !allow_orders || cfg!(feature = "store-test-hooks"),
        "Robot ordering requires live verification of the auction channel and included installation"
    );
    let positive = |name: &str, max: u64| -> Result<u64> {
        config[name]
            .as_u64()
            .filter(|n| (1..=max).contains(n))
            .with_context(|| format!("invalid Robot {name}"))
    };
    positive("min_memory_gb", i32::MAX as u64)?;
    positive("max_offer_month_cents", 100_000_000)?;
    positive("max_offers", i32::MAX as u64)?;
    positive("delivery_alarm_seconds", i32::MAX as u64)?;
    let settings = [
        "rescue_seconds",
        "first_start_seconds",
        "installation_seconds",
        "min_ready_seconds",
    ];
    let mut times = Map::new();
    for (name, default) in settings.into_iter().zip([900, 900, 3600, 3600]) {
        let seconds = if config.get(name).is_some() {
            positive(name, i32::MAX as u64)?
        } else {
            default
        };
        times.insert(name.into(), json!(seconds));
    }
    ensure!(
        config["image"] == "ubuntu-24.04",
        "Robot image must be ubuntu-24.04"
    );
    ensure!(
        config["currency"] == "EUR"
            && matches!(config["price_basis"].as_str(), Some("net" | "gross")),
        "Robot auction prices are in EUR and require price_basis net or gross"
    );
    ensure!(
        config["project_marker"]
            .as_str()
            .is_some_and(|name| valid_offer_name(name)
                && name.len() <= 63
                && uuid::Uuid::parse_str(name).is_err()),
        "Robot requires a project_marker key name"
    );
    ensure!(
        config.get("untouchable").is_none_or(|v| v
            .as_array()
            .is_some_and(|a| a.iter().all(|n| n.as_u64().is_some_and(|n| n > 0)))),
        "Robot untouchable must list positive server numbers"
    );
    let mut capabilities = vec!["list_offers", "delete_machine"];
    if allow_orders {
        capabilities.push("provision_bare_metal");
    }
    times.extend(serde_json::from_value::<Map<String, Value>>(json!({
        "account": account,
        "allow_orders": allow_orders,
        "capabilities": capabilities,
        "channel": "server_market",
        "channels": ["server_market"],
        "provider_payment": "invoiced_later",
        "correlator": "per_order_key",
        "offer_is_resource": true,
        "order_budget": {"limit": 20, "per_seconds": 86400},
        "temporary_keys": true,
        "key_identity": "fingerprint",
        "stop_cost": true,
        "delete_shape": "scheduled_cancellation",
        "cancellation_date_zone": "Europe/Berlin",
        "cancellation_bound": null,
        "surviving_attachments": [{"kind":"additional_ip","cleanup":"api"},
                                  {"kind":"subnet","cleanup":"api"}],
        "traffic_stop": false,
        "max_user_data_bytes": 1_048_576,
        "rescue_address_family": "ipv4",
    }))?);
    Ok(times)
}

/// RSC-47: validate the accepted system and a single safe installer hostname.
pub fn validate_included_install(request: &Value, offer: &Value) -> Result<(), wire::Error> {
    let mut fields = Vec::new();
    if let Some(image) = offer["included_install"].as_str() {
        if !request["image"].is_null() && request["image"] != image {
            fields.push("/image".into());
        }
        if !request["hostname"].as_str().is_some_and(|host| {
            host.split('.').all(|label| {
                !label.is_empty()
                    && label.len() <= 63
                    && !label.starts_with('-')
                    && !label.ends_with('-')
                    && label
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'-')
            })
        }) {
            fields.push("/hostname".into());
        }
    }
    wire::least(fields)
}

/// PRV-47: a first-boot script that the provider would refuse, with its limit.
pub fn check_user_data(request: &Value, descriptor: &Value) -> Result<(), wire::Error> {
    let size = request["user_data"].as_str().map_or(0, str::len);
    match descriptor["max_user_data_bytes"].as_u64() {
        Some(limit) if size as u64 > limit => Err(wire::Error::new(
            "invalid_request",
            &format!("user_data is limited to {limit} bytes by this provider"),
            false,
            json!({"field":"/user_data","max_bytes":limit}),
        )),
        _ => Ok(()),
    }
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

pub fn sellable(o: &Value, d: &Value) -> bool {
    sellable_at(o, d, chrono::Utc::now().date_naive())
}

pub fn sellable_at(o: &Value, d: &Value, today: chrono::NaiveDate) -> bool {
    let Some(unit) = pricing::declared_billing_unit(o, d) else {
        return false;
    };
    // PRV-13b/31/51: both products need a provider cost stop and delete path.
    let product = if pricing::pay_first(d) {
        o["kind"] == "virtual"
            && o["recurring_period"] == "month"
            && o["period_seconds"] == MONTH_BOUND
            && o["period_seconds"] == unit["seconds"]
            && o["setup_fee"] == "0"
            && lnvps_sale_terms(o, d)
    } else {
        o["period_seconds"] == 3600
    };
    product
        && (o["kind"] != "bare_metal"
            || o["min_ready_seconds"]
                .as_i64()
                .is_some_and(|n| n > 0 && n <= i64::from(i32::MAX)))
        && pricing::traffic_sellable(o, d)
        && d["stop_cost"] == true
        && pricing::has(d, "delete_machine")
        && o["attachments"].as_array().is_some_and(|a| a.is_empty())
        && o["sellable"] == true
        && pricing::cancellation_date(o, d).is_ok_and(|date| {
            date.is_some_and(|date| {
                // The auction's offer date is read in Berlin, which can be a
                // civil day ahead of UTC. The driver stamps the current day.
                date <= today || d["kind"] == ROBOT && today.succ_opt() == Some(date)
            })
        })
}

pub fn lnvps_currency(descriptor: &Value) -> Option<&str> {
    match descriptor.get("currency") {
        None => Some("BTC"),
        Some(value) => value.as_str().filter(|code| matches!(*code, "BTC" | "EUR")),
    }
}

/// PRV-13b/44/51, D-109: keep the strict BTC profile as the default.
pub(crate) fn lnvps_sale_terms(offer: &Value, descriptor: &Value) -> bool {
    offer["id"]
        .as_str()
        .is_some_and(|id| order_template(id, descriptor).is_ok())
        && approved_pair(offer, descriptor).is_some_and(|scale| {
            offer["recurring_price"]
                .as_str()
                .is_some_and(|price| pricing::positive(price, scale))
        })
}

/// PRV-51 step 3, OVR-20: BTC pays BTC; EUR needs the pilot's basis for this offer.
/// The claim re-check uses the accepted rate, so sale does not need a current one.
fn approved_pair(offer: &Value, descriptor: &Value) -> Option<u32> {
    let pilot = pilot_limit_msat(descriptor).ok()?;
    match (lnvps_currency(descriptor)?, offer["currency"].as_str()?) {
        ("BTC", "BTC") => Some(pricing::BTC_SCALE),
        ("EUR", "EUR") if pilot.is_some() => {
            eur_basis(descriptor, offer["id"].as_str()?).map(|_| 2)
        }
        _ => None,
    }
}

/// LDG-4/28 and D-109: select the conversion carried by the offer for this profile.
pub(crate) fn pay_first_rate(offer: &Value, descriptor: &Value) -> Option<Value> {
    match approved_pair(offer, descriptor)? {
        pricing::BTC_SCALE => Some(pricing::btc_rate()),
        _ => {
            let rate = &offer["metadata"]["quote_rate"];
            (rate["currency"] == "EUR"
                && rate["minor_scale"] == 2
                && rate["source"] == RATE_SOURCE
                && rate["haircut_bps"] == 0
                && rate["rate_num"].as_i64().is_some_and(|n| n > 0)
                && rate["rate_den"].as_i64().is_some_and(|n| n > 0)
                && rate["observed_at"]
                    .as_str()
                    .is_some_and(|s| chrono::DateTime::parse_from_rfc3339(s).is_ok()))
            .then(|| rate.clone())
        }
    }
}

/// OVR-20: quotes and acceptance need a positive observation within the approved age.
pub fn fresh_pay_first_rate(
    offer: &Value,
    descriptor: &Value,
    now: chrono::DateTime<chrono::Utc>,
) -> Option<Value> {
    let rate = pay_first_rate(offer, descriptor)?;
    if rate["currency"] == "BTC" {
        return Some(rate);
    }
    let basis = eur_basis(descriptor, offer["id"].as_str()?)?;
    let observed = chrono::DateTime::parse_from_rfc3339(rate["observed_at"].as_str()?).ok()?;
    let age = now.signed_duration_since(observed);
    let bound = basis.max_age()?;
    (chrono::TimeDelta::zero()..=bound)
        .contains(&age)
        .then_some(rate)
}

/// WIR-30, API-7 and PRV-51: price customer quotes and verify pay-first conversion.
pub fn customer_quote(
    offer: &Value,
    descriptor: &Value,
    rate: &Value,
    runway: i64,
) -> Result<pricing::Price> {
    ensure!(
        runway >= pricing::wind_seconds(descriptor)?,
        "runway below wind-down floor"
    );
    customer_quote_at_runway(offer, descriptor, rate, runway)
}

/// API-69: rank using the requested runway and the account's winding costs.
/// WIR-17 validates the runway floor on the chosen account.
pub fn customer_quote_at_runway(
    offer: &Value,
    descriptor: &Value,
    rate: &Value,
    runway: i64,
) -> Result<pricing::Price> {
    let price = pricing::calculate_at_runway(
        offer,
        descriptor,
        rate,
        runway,
        pricing::wind_seconds(descriptor)?,
    )?;
    if pricing::pay_first(descriptor) {
        let cap = pilot_limit_msat(descriptor)?;
        pricing::invoice_basis(offer, rate, [cap; 2])?;
    }
    Ok(price)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pricing::{Traffic, declared_traffic, traffic_disclosure};

    #[test]
    fn prv51_sale_opens_only_the_monthly_pay_first_gate() {
        let mut descriptor = json!({"kind":"lnvps","provider_payment":"pay_first","stop_cost":true,
            "capabilities":["delete_machine"]});
        let mut offer = json!({"id":"1","kind":"virtual","currency":"BTC","recurring_period":"month","recurring_price":"0.0001",
            "period_seconds":2678400,"billing_unit":{"seconds":2678400,"native_floor":null},"setup_fee":"0",
            "cancellation_bound":chrono::Utc::now().date_naive().to_string(),
            "traffic_bound":"unlimited","attachments":[],"sellable":true});
        assert!(sellable(&offer, &descriptor));
        descriptor["cancellation_bound"] = json!(false);
        assert!(!sellable(&offer, &descriptor));
        descriptor["cancellation_bound"] = Value::Null;
        assert!(!sellable(
            &offer,
            &json!({"stop_cost":true,"capabilities":["delete_machine"]})
        ));
        descriptor["stop_cost"] = json!(false);
        assert!(!sellable(&offer, &descriptor));
        descriptor["stop_cost"] = json!(true);
        descriptor["capabilities"] = json!([]);
        assert!(!sellable(&offer, &descriptor));
        descriptor["capabilities"] = json!(["delete_machine"]);
        for (key, invalid) in [
            ("period_seconds", json!(3600)),
            ("currency", json!("USD")),
            ("setup_fee", json!("0.1")),
            ("recurring_period", json!("hour")),
            ("traffic_bound", Value::Null),
            ("traffic_bound", json!({"throttled_no_overage_gb":500})),
            ("sellable", json!(false)),
        ] {
            let valid = std::mem::replace(&mut offer[key], invalid);
            assert!(!sellable(&offer, &descriptor), "{key}");
            offer[key] = valid;
        }
        descriptor["currency"] = json!("EUR");
        assert!(!sellable(&offer, &descriptor));
        offer["currency"] = json!("EUR");
        assert!(!sellable(&offer, &descriptor));
    }

    #[test]
    fn cnf377_cnf378_throttle_is_typed_disclosed_and_evidence_gated() {
        let today = chrono::Utc::now().date_naive();
        let evidence = |offer: &str, gb: u64| {
            json!({"offer":offer,"throttled_no_overage_gb":gb,"billed_overage":false,
                "post_pay_traffic":false,"observed_on":today.to_string(),"reference":"notes"})
        };
        let throttle = json!({"throttled_no_overage_gb":500});
        let mut offer = json!({"id":"s1","period_seconds":3600,"traffic_bound":throttle,
            "billing_unit":{"seconds":3600,"native_floor":null},
            "attachments":[],"sellable":true,"cancellation_bound":today.to_string()});
        let mut descriptor = json!({"stop_cost":true,"capabilities":["delete_machine"],
            "traffic_bound":{"s1":null},"traffic_evidence":[evidence("s1", 500)]});
        let disclosed = |o: &Value, d: &Value| {
            let (bound, text) = traffic_disclosure(o, d);
            assert!(text.as_str().unwrap().contains("above 500 GB is throttled"));
            assert!(text.as_str().unwrap().contains("no traffic overage charge"));
            bound
        };
        // An offer-reported value under a null descriptor entry, then the descriptor entry.
        assert!(sellable(&offer, &descriptor));
        assert_eq!(disclosed(&offer, &descriptor), throttle);
        offer["traffic_bound"] = Value::Null;
        descriptor["traffic_bound"]["s1"] = throttle.clone();
        assert!(sellable(&offer, &descriptor));
        assert_eq!(disclosed(&offer, &descriptor), throttle);
        offer["traffic_bound"] = json!({"throttled_no_overage_gb":400});
        assert_eq!(
            declared_traffic(&offer, &descriptor),
            None,
            "pv-2s6 conflict"
        );
        descriptor["traffic_bound"]["s1"] = Value::Null;
        for invalid in [
            json!(0),
            json!(-1),
            json!(1.5),
            json!("500"),
            json!(1_u64 << 32),
        ] {
            offer["traffic_bound"] = json!({"throttled_no_overage_gb":invalid});
            assert_eq!(declared_traffic(&offer, &descriptor), None, "{invalid}");
            assert!(!sellable(&offer, &descriptor));
        }
        offer["traffic_bound"] = json!({"throttled_no_overage_gb":500,"extra":1});
        assert_eq!(declared_traffic(&offer, &descriptor), None);
        offer["traffic_bound"] = json!("unlimited");
        descriptor["traffic_evidence"] = json!([]);
        assert!(sellable(&offer, &descriptor));
        assert_eq!(
            traffic_disclosure(&offer, &descriptor),
            (json!("unlimited"), Value::Null)
        );
        // CNF-341 stays closed: allowance and headroom need the live counter gate.
        offer["traffic_bound"] = json!({"allowance_bytes":10,"headroom_bytes":1});
        assert_eq!(
            declared_traffic(&offer, &descriptor),
            Some(Traffic::Allowance(9))
        );
        assert!(!sellable(&offer, &descriptor));

        offer["traffic_bound"] = throttle;
        let tomorrow = (today + chrono::Days::new(1)).to_string();
        for (key, value) in [
            ("offer", json!("s2")),
            ("throttled_no_overage_gb", json!(400)),
            ("billed_overage", json!(true)),
            ("post_pay_traffic", json!(true)),
            ("observed_on", json!(tomorrow)),
        ] {
            let mut changed = evidence("s1", 500);
            changed[key] = value;
            descriptor["traffic_evidence"] = json!([changed]);
            assert!(!sellable(&offer, &descriptor), "{key}");
        }
        descriptor
            .as_object_mut()
            .unwrap()
            .remove("traffic_evidence");
        assert!(!sellable(&offer, &descriptor));
        descriptor["internal_pilot"] = json!({"max_invoice_sats":12_000,
            "max_daily_invoice_sats":21_285,"max_monthly_invoice_sats":31_929,
            "dedicated_payer":true,"operator_only":true,"traffic_evidence":[evidence("s1", 500)]});
        assert!(
            sellable(&offer, &descriptor),
            "pilot admission record evidence"
        );
        let mut billed = evidence("s1", 500);
        billed["billed_overage"] = json!(true);
        descriptor["internal_pilot"]["traffic_evidence"][0]["observed_on"] =
            json!((today - chrono::Days::new(1)).to_string());
        descriptor["traffic_evidence"] = json!([billed]);
        assert!(!sellable(&offer, &descriptor), "newer billed traffic terms");
        let mut blank = evidence("s1", 500);
        blank["reference"] = json!(" ");
        for malformed in [json!({"offer":"s1"}), json!([blank])] {
            descriptor["traffic_evidence"] = malformed;
            assert!(pricing::traffic_evidence(&descriptor).is_err());
        }
    }
}
