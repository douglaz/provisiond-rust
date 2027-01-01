//! PRV-13b/13d, LDG-1/2/3/4/23/24/27/28/29: exact local-product pricing.
use anyhow::{Context, Result, ensure};
use provisiond_guard_ffi::BigNat;
use serde_json::{Value, json};
#[derive(Clone, Copy)]
struct Q {
    n: i128,
    d: i128,
}
impl Q {
    fn new(n: i128, d: i128) -> Result<Self> {
        ensure!(n >= 0 && d > 0, "invalid rational");
        let (mut a, mut b) = (n, d);
        while b != 0 {
            (a, b) = (b, a % b);
        }
        Ok(Self { n: n / a, d: d / a })
    }
    fn add(self, b: Self) -> Result<Self> {
        Self::new(
            self.n
                .checked_mul(b.d)
                .and_then(|n| b.n.checked_mul(self.d).and_then(|b| n.checked_add(b)))
                .context("price overflow")?,
            self.d.checked_mul(b.d).context("price overflow")?,
        )
    }
    fn mul(self, n: i128, d: i128) -> Result<Self> {
        Self::new(
            self.n.checked_mul(n).context("price overflow")?,
            self.d.checked_mul(d).context("price overflow")?,
        )
    }
    fn whole_ceil(self) -> i128 {
        self.n / self.d + i128::from(self.n % self.d != 0)
    }
    fn ceil(self) -> Result<i64> {
        let x = i64::try_from(self.whole_ceil())?;
        ensure!(x <= crate::wire::SAFE_INTEGER, "wire monetary range");
        Ok(x)
    }
}
/// LDG-3: native amounts may be added only within the same currency.
#[derive(Clone, Copy)]
struct NativeAmount<'a> {
    currency: &'a str,
    minor: Q,
}

impl NativeAmount<'_> {
    fn add(self, other: Self) -> Result<Self> {
        ensure!(self.currency == other.currency, "currency mismatch");
        Ok(Self {
            currency: self.currency,
            minor: self.minor.add(other.minor)?,
        })
    }
}

/// LDG-23, CNF-104: the one reader of a provider price string. It is private, so a caller outside this
/// module gets a customer price only from [`rates`], through one of the functions below.
fn minor(s: &str, scale: u32) -> Result<i64> {
    ensure!(
        scale <= BTC_SCALE && !s.is_empty(),
        "unsupported native precision"
    );
    let (a, b) = s.split_once('.').unwrap_or((s, ""));
    ensure!(
        !a.is_empty()
            && a.bytes().all(|x| x.is_ascii_digit())
            && b.bytes().all(|x| x.is_ascii_digit())
            && b.len() <= scale as usize,
        "invalid exact native price"
    );
    let unit = 10_i64.pow(scale);
    let whole = a
        .parse::<i64>()?
        .checked_mul(unit)
        .context("native overflow")?;
    whole
        .checked_add(if b.is_empty() {
            0
        } else {
            b.parse::<i64>()?
                .checked_mul(10_i64.pow(scale - b.len() as u32))
                .context("native overflow")?
        })
        .context("native overflow")
}
/// D-151: the same string as an exact amount of minor units, where a price for an hour is finer than one
/// of them. Nothing is rounded here: the obligation that is computed from it is.
fn exact(s: &str, scale: u32) -> Result<Q> {
    let digits = s.split_once('.').map_or(0, |(_, b)| b.len());
    let finer = u32::try_from(digits)?.saturating_sub(scale);
    let unit = 10_i128.checked_pow(finer).context("price precision")?;
    Q::new(minor(s, scale + finer)?.into(), unit)
}
/// D-152: whether the provider now charges more than the `accepted` offer says that an account's caps count.
pub(crate) fn dearer(current: &Value, accepted: &Value) -> Result<bool> {
    if accepted["month_limit"].is_null() {
        return Ok(false);
    }
    for price in ["recurring_price", "month_limit"] {
        let of = |offer: &Value| exact(offer[price].as_str().context("offer price")?, 2);
        let (now, then) = (of(current)?, of(accepted)?);
        let left = now.n.checked_mul(then.d).context("price overflow")?;
        if left > then.n.checked_mul(now.d).context("price overflow")? {
            return Ok(true);
        }
    }
    Ok(false)
}
/// D-152: what a provider charges for `periods` begun periods of `price`, at most `limit`, in whole minor
/// units and rounded up. It is a cost, never a customer's price.
pub(crate) fn begun_cost(
    price: &str,
    limit: Option<&str>,
    periods: i64,
    scale: u32,
) -> Result<i64> {
    let cost = exact(price, scale)?.mul(periods.into(), 1)?.ceil()?;
    let limit = limit.map(|limit| exact(limit, scale)?.ceil()).transpose()?;
    Ok(limit.map_or(cost, |limit| cost.min(limit)))
}
#[derive(Clone)]
pub struct Price {
    pub reserve: i64,
    pub setup: Value,
    pub unit: Option<Value>,
    pub recurring_sats: i64,
    pub wind_sats: i64,
    pub per_second_num: i64,
    pub per_second_den: i64,
    required_native: Q,
}
/// The seven sequential waits are descriptor/configuration inputs, never max().
pub fn wind_seconds(d: &Value) -> Result<i64> {
    let mut n = 0_i64;
    for k in [
        "meter_seconds",
        "call_seconds",
        "visibility_seconds",
        "resolution_seconds",
        "read_seconds",
        "hold_seconds",
        "margin_seconds",
    ] {
        let declared = d[k]
            .as_i64()
            .filter(|n| *n > 0)
            .context("missing positive wind-down term")?;
        let value = if k == "visibility_seconds" {
            d["effective_visibility_seconds"]
                .as_i64()
                .unwrap_or(declared)
                .max(declared)
        } else {
            declared
        };
        n = n.checked_add(value).context("duration overflow")?;
    }
    Ok(n)
}
/// PRV-36/STO-53: declaration stays immutable; effective sizing only widens.
pub fn with_visibility(d: &Value, seconds: i64) -> Value {
    let mut effective = d.clone();
    if seconds > d["visibility_seconds"].as_i64().unwrap_or(0) {
        effective["effective_visibility_seconds"] = json!(seconds);
    }
    effective
}
/// PRV-44: a term map is keyed by the opaque offer identifier.
fn descriptor_term<'a>(offer: &Value, descriptor: &'a Value, field: &str) -> &'a Value {
    offer["id"]
        .as_str()
        .map_or(&Value::Null, |id| &descriptor[field][id])
}

fn billing_unit<'a>(offer: &'a Value, descriptor: &'a Value) -> Option<&'a Value> {
    let declared = descriptor_term(offer, descriptor, "billing_unit");
    let reported = &offer["billing_unit"];
    if declared.is_null() {
        Some(reported)
    } else if reported.is_null() || reported == declared {
        Some(declared)
    } else {
        None
    }
}

/// PRV-44 and CNF-313: seconds and the explicit string or null floor must both be stated.
pub fn declared_billing_unit<'a>(offer: &'a Value, descriptor: &'a Value) -> Option<&'a Value> {
    let unit = billing_unit(offer, descriptor)?;
    let floor = unit.get("native_floor")?;
    let seconds = unit["seconds"].as_i64()?;
    ((0..=crate::wire::SAFE_INTEGER).contains(&seconds) && (floor.is_null() || floor.is_string()))
        .then_some(unit)
}

/// PRV-31: the later of two declared bounds is the one that protects the reserve.
pub fn cancellation_date(offer: &Value, descriptor: &Value) -> Result<Option<chrono::NaiveDate>> {
    // Read the original scalar account declaration as well as the per-offer form.
    let declared = match &descriptor["cancellation_bound"] {
        Value::Null | Value::Object(_) => descriptor_term(offer, descriptor, "cancellation_bound"),
        date => date,
    };
    let date = |value: &Value| -> Result<Option<chrono::NaiveDate>> {
        if value.is_null() {
            return Ok(None);
        }
        Ok(Some(chrono::NaiveDate::parse_from_str(
            value.as_str().context("invalid cancellation bound")?,
            "%Y-%m-%d",
        )?))
    };
    Ok(date(declared)?.max(date(&offer["cancellation_bound"])?))
}

/// PRV-13c: the permitted-from bound begins at midnight in the date's zone.
pub fn cancellation_bound_stamp(offer: &Value, descriptor: &Value) -> Result<Option<String>> {
    Ok(cancellation_date(offer, descriptor)?.map(|date| {
        if let Some(zone) = descriptor["cancellation_date_zone"].as_str() {
            format!("{date} 00:00:00 {zone}")
        } else {
            format!("{date}T00:00:00Z")
        }
    }))
}

/// PRV-44: the order channel that is paid before the machine exists.
pub fn pay_first(descriptor: &Value) -> bool {
    descriptor["provider_payment"] == "pay_first"
}

/// PRV-44: the typed traffic bound of one offer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Traffic {
    Unlimited,
    Throttled(u64),
    /// The allowance less its headroom, in bytes.
    Allowance(u64),
}

fn traffic(value: &Value) -> Option<Traffic> {
    let fields = match value {
        Value::String(s) if s == "unlimited" => return Some(Traffic::Unlimited),
        Value::Object(fields) => fields,
        _ => return None,
    };
    if let Some(gb) = fields.get("throttled_no_overage_gb") {
        // Zero, negative, fractional and oversized thresholds declare nothing.
        let gb = gb.as_u64().filter(|&n| n > 0 && u32::try_from(n).is_ok());
        return gb.filter(|_| fields.len() == 1).map(Traffic::Throttled);
    }
    let bytes = |key| fields.get(key).and_then(Value::as_u64);
    let (allowance, headroom) = (bytes("allowance_bytes")?, bytes("headroom_bytes")?);
    (fields.len() == 2 && 0 < headroom && headroom <= allowance)
        .then(|| Traffic::Allowance(allowance - headroom))
}

/// PRV-13b/44: a non-null descriptor entry declares the bound. An explicit null
/// entry, or no entry, defers to the offer. Two differing values stay undeclared (pv-2s6).
pub(crate) fn declared_traffic(offer: &Value, descriptor: &Value) -> Option<Traffic> {
    let entry = descriptor_term(offer, descriptor, "traffic_bound");
    let offered = &offer["traffic_bound"];
    if entry.is_null() {
        traffic(offered)
    } else if offered.is_null() || offered == entry {
        traffic(entry)
    } else {
        None
    }
}

/// PRV-13b: dated terms that throttle a stated threshold without billed overage.
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct TrafficEvidence {
    offer: String,
    throttled_no_overage_gb: u64,
    billed_overage: bool,
    post_pay_traffic: bool,
    observed_on: chrono::NaiveDate,
    reference: String,
}

/// Provider-notes evidence lives on the account; admission evidence in its pilot record.
pub(crate) fn traffic_evidence(descriptor: &Value) -> Result<Vec<TrafficEvidence>> {
    let mut all = Vec::new();
    for list in [
        &descriptor["traffic_evidence"],
        &descriptor["internal_pilot"]["traffic_evidence"],
    ] {
        if !list.is_null() {
            let entries: Vec<TrafficEvidence> =
                serde_json::from_value(list.clone()).context("invalid traffic evidence")?;
            ensure!(
                entries.iter().all(|e| !e.reference.trim().is_empty()),
                "invalid traffic evidence"
            );
            all.extend(entries);
        }
    }
    Ok(all)
}

/// PRV-13b, ADR-0039/0053: unlimited sells; a throttle sells only with matching
/// evidence; allowance and headroom wait for the live counter gate (CNF-341), except on an account
/// whose driver declares that the engine stops a machine at the bound (D-153).
pub(crate) fn traffic_sellable(offer: &Value, descriptor: &Value) -> bool {
    match declared_traffic(offer, descriptor) {
        Some(Traffic::Unlimited) => true,
        Some(Traffic::Throttled(gb)) => {
            let today = chrono::Utc::now().date_naive();
            traffic_evidence(descriptor).is_ok_and(|all| {
                let applicable = all
                    .iter()
                    .filter(|e| offer["id"] == e.offer.as_str() && e.observed_on <= today);
                let Some(latest) = applicable.clone().map(|e| e.observed_on).max() else {
                    return false;
                };
                applicable.filter(|e| e.observed_on == latest).all(|e| {
                    e.throttled_no_overage_gb == gb && !e.billed_overage && !e.post_pay_traffic
                })
            })
        }
        Some(Traffic::Allowance(_)) => descriptor["traffic_stop"] == true,
        None => false,
    }
}

/// WIR-30: the listed bound and its before-purchase disclosure for a sellable offer.
pub fn traffic_disclosure(offer: &Value, descriptor: &Value) -> (Value, Value) {
    match declared_traffic(offer, descriptor) {
        Some(Traffic::Throttled(gb)) => (
            json!({"throttled_no_overage_gb": gb}),
            json!(format!(
                "Traffic above {gb} GB is throttled. Exceeding it adds no traffic overage charge."
            )),
        ),
        Some(Traffic::Allowance(limit)) => (
            json!({"limit_bytes": limit}),
            json!(format!(
                "Outgoing traffic is limited to {limit} bytes in a calendar month. A machine that \
                 reaches the limit is deleted with everything on it."
            )),
        ),
        _ => (json!("unlimited"), Value::Null),
    }
}

/// PRV-51 step 3, STO-61: the claim-rechecked native price, converted at the accepted
/// rate, bounds the invoice before margin, runway or wind-down. A matching BTC pair
/// compares exact millisatoshis; a fiat price needs both operator caps and rounds the
/// period plus setup up once to a whole satoshi (`ceil-v1`). The least limit governs.
pub(crate) fn invoice_basis(offer: &Value, rate: &Value, caps: [Option<u64>; 2]) -> Result<Value> {
    ensure!(
        offer["currency"] == rate["currency"],
        "unapproved currency pair"
    );
    let scale = u32::try_from(rate["minor_scale"].as_u64().context("native precision")?)?;
    let amount = |key: &str| minor(offer[key].as_str().context("claimed price")?, scale);
    let (period, setup) = (amount("recurring_price")?, amount("setup_fee")?);
    let num = i128::from(rate["rate_num"].as_i64().context("rate numerator")?);
    let den = i128::from(rate["rate_den"].as_i64().context("rate denominator")?);
    ensure!(num > 0, "invalid invoice rate");
    let sats = Q::new(i128::from(period) + i128::from(setup), 1)?.mul(num, den)?;
    let (ceiling, rounding) = if rate["currency"] == "BTC" {
        let msat = sats.mul(1000, 1)?;
        (u64::try_from(msat.n / msat.d)?, "exact-msat")
    } else {
        ensure!(caps.iter().all(Option::is_some), "missing operator cap");
        let whole = u64::try_from(sats.ceil()?)?;
        (
            whole.checked_mul(1000).context("invoice limit overflow")?,
            "ceil-v1",
        )
    };
    let limit = caps.into_iter().flatten().fold(ceiling, u64::min);
    Ok(
        json!({"currency":offer["currency"],"minor_scale":scale,"period_minor":period,
        "setup_minor":setup,"rate_num":num,"rate_den":den,"rate_source":rate["source"],
        "rate_observed_at":rate["observed_at"],"rounding_rule_version":rounding,
        "ceiling_msat":ceiling,"admission_cap_msat":caps[0],"dispatch_cap_msat":caps[1],
        "limit_msat":limit}),
    )
}

/// LDG-39: value a confirmed pay-first payment in the offer's native unit as
/// `[setup, first unit]`. BTC uses the paid millisatoshis (LDG-4). A fiat price divides
/// the paid satoshis by the accepted rational and rounds up once, capped at the claimed
/// period plus setup for a payment within the ceiling. `None` keeps the payment for
/// native-cost reconciliation instead of copying satoshis as native units.
pub(crate) fn pay_first_loss(paid_msat: i64, basis: &Value) -> Option<[i64; 2]> {
    let num = i128::from(basis["rate_num"].as_i64().filter(|&n| n > 0)?);
    let den = i128::from(basis["rate_den"].as_i64().filter(|&n| n > 0)?);
    let (period, setup) = (
        basis["period_minor"].as_i64()?,
        basis["setup_minor"].as_i64()?,
    );
    let (total, setup) = if basis["currency"] == "BTC" {
        let setup = Q::new(setup.into(), 1).ok()?.mul(num * 1000, den).ok()?;
        (paid_msat, setup.ceil().ok()?)
    } else {
        let native = Q::new(paid_msat.into(), 1)
            .ok()?
            .mul(den, num * 1000)
            .ok()?;
        let within = u64::try_from(paid_msat).ok()? <= basis["ceiling_msat"].as_u64()?;
        let native = native.ceil().ok()?;
        (
            if within {
                native.min(period + setup)
            } else {
                native
            },
            setup,
        )
    };
    let setup = setup.min(total);
    Some([setup, total - setup])
}

/// LDG-4/28/58: exact cents-to-satoshi basis for an indicative single-source quote. The basis
/// names its rounding rule so every quote and acceptance that carries it is self-explanatory.
pub(crate) fn indicative_eur_rate(
    decimal: &str,
    observed_at: chrono::DateTime<chrono::Utc>,
    source: &str,
) -> Result<Value> {
    let (mantissa, exponent) = decimal.split_once(['e', 'E']).unwrap_or((decimal, "0"));
    let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    let digits = format!("{whole}{fraction}");
    ensure!(
        !whole.is_empty() && digits.bytes().all(|byte| byte.is_ascii_digit()),
        "invalid EUR per BTC rate"
    );
    let units: i128 = digits.parse()?;
    let places = i32::try_from(fraction.len())?
        .checked_sub(exponent.parse::<i32>()?)
        .context("rate exponent overflow")?;
    let factor = 10_i128
        .checked_pow(places.unsigned_abs())
        .context("rate overflow")?;
    // (100,000,000 sats/BTC) / (100 cents/EUR * EUR/BTC).
    let rate = if places >= 0 {
        Q::new(1_000_000, units)?.mul(factor, 1)?
    } else {
        Q::new(1_000_000, units)?.mul(1, factor)?
    };
    Ok(
        json!({"currency":"EUR","minor_scale":2,"rate_num":i64::try_from(rate.n)?,
        "rate_den":i64::try_from(rate.d)?,"observed_at":observed_at,
        "source":source,"haircut_bps":0,"rounding_rule_version":"ceil-v1"}),
    )
}

/// LDG-75: a closed rate outage's native cost in each UTC month its absorbed window touches,
/// each share rounded up to whole native minor units.
pub(crate) fn outage_month_shares(
    terms: &Value,
    from: chrono::DateTime<chrono::Utc>,
    until: chrono::DateTime<chrono::Utc>,
) -> Result<Vec<(String, i128)>> {
    use chrono::Datelike;
    let mut shares = Vec::new();
    let mut start = from;
    while start < until {
        let (year, month) = if start.month() == 12 {
            (start.year() + 1, 1)
        } else {
            (start.year(), start.month() + 1)
        };
        let end = chrono::NaiveDate::from_ymd_opt(year, month, 1)
            .and_then(|day| day.and_hms_opt(0, 0, 0))
            .context("month boundary")?
            .and_utc()
            .min(until);
        let share = native_elapsed(terms, start, end)?;
        shares.push((format!("{:04}-{:02}", start.year(), start.month()), share));
        start = end;
    }
    Ok(shares)
}

/// STO-37/LDG-75: the native cost a closed rate outage stores as `native_minor`: the sum of its
/// rounded monthly shares, so the read's apportionment adds back up to the stored amount.
pub(crate) fn outage_close_minor(
    terms: &Value,
    from: chrono::DateTime<chrono::Utc>,
    until: chrono::DateTime<chrono::Utc>,
) -> Result<i128> {
    outage_month_shares(terms, from, until)?
        .iter()
        .try_fold(0_i128, |sum, (_, share)| sum.checked_add(*share))
        .context("outage cost range")
}

/// LDG-38/64: native provider cost of the elapsed span at the accepted terms, rounded up to
/// whole native minor units.
fn native_elapsed(
    terms: &Value,
    from: chrono::DateTime<chrono::Utc>,
    until: chrono::DateTime<chrono::Utc>,
) -> Result<i128> {
    let (cost, denominator) = native_usage(terms, from, until)?;
    Ok((cost + denominator - 1) / denominator)
}

/// LDG-38: the same cost as an exact fraction of a native minor unit. The denominator depends on
/// the accepted terms alone.
pub(crate) fn native_usage(
    terms: &Value,
    from: chrono::DateTime<chrono::Utc>,
    until: chrono::DateTime<chrono::Utc>,
) -> Result<(i128, i128)> {
    let native = exact(
        terms["offer"]["recurring_price"]
            .as_str()
            .context("native price")?,
        terms["rate"]["minor_scale"]
            .as_u64()
            .context("native precision")? as u32,
    )?;
    let micros = (until - from)
        .num_microseconds()
        .context("native elapsed range")?
        .max(0);
    let denominator = i128::from(
        terms["offer"]["period_seconds"]
            .as_i64()
            .filter(|&seconds| seconds > 0)
            .context("native period")?,
    ) * 1_000_000;
    Ok((
        native
            .n
            .checked_mul(micros.into())
            .context("native cost range")?,
        native
            .d
            .checked_mul(denominator)
            .context("native cost range")?,
    ))
}

/// LDG-4: BTC amounts are recorded in millisatoshis, 100,000,000,000 to the BTC.
pub(crate) const BTC_SCALE: u32 = 11;

/// LDG-4: a millisatoshi is exactly 1/1000 satoshi, with no feed and no haircut.
pub fn btc_rate() -> Value {
    json!({"currency":"BTC","minor_scale":BTC_SCALE,"rate_num":1,"rate_den":1000,"haircut_bps":0,
           "source":"btc_unit_identity","observed_at":"1970-01-01T00:00:00Z"})
}

/// D-111: creates admitted before the millisatoshi unit keep their micro-BTC identity.
pub(crate) fn btc_identity(rate: &Value) -> bool {
    let mut micro = btc_rate();
    micro["minor_scale"] = json!(6);
    micro["rate_num"] = json!(100);
    micro["rate_den"] = json!(1);
    *rate == btc_rate() || *rate == micro
}

/// LDG-4: a BTC native amount in millisatoshis under the unit identity that recorded it.
pub(crate) fn btc_msat(native: i64, rate: &Value) -> Option<i64> {
    let num = i128::from(rate["rate_num"].as_i64()?);
    let den = i128::from(rate["rate_den"].as_i64().filter(|&den| den > 0)?);
    i64::try_from(i128::from(native) * num * 1000 / den).ok()
}

pub fn capability(kind: &str) -> &'static str {
    if kind == "bare_metal" {
        "provision_bare_metal"
    } else {
        "provision_virtual"
    }
}
pub fn has(d: &Value, cap: &str) -> bool {
    d["capabilities"]
        .as_array()
        .is_some_and(|a| a.iter().any(|v| v == cap))
}
pub fn calculate(o: &Value, d: &Value, r: &Value, runway: i64) -> Result<Price> {
    let wind = wind_seconds(d)?;
    ensure!(runway >= wind, "runway below wind-down floor");
    calculate_at_runway(o, d, r, runway, wind)
}

/// The provider's and customer's exact native rates per second, and the conversion to satoshis.
struct Rates {
    scale: u32,
    native: Q,
    customer: Q,
    period: i64,
    margin: i64,
    haircut: i64,
    num: i64,
    den: i64,
}

impl Rates {
    fn convert(&self, native: Q) -> Result<Q> {
        native
            .mul(self.num.into(), self.den.into())?
            .mul((10000 + self.haircut).into(), 10000)
    }

    fn wind_down(&self, seconds: i64) -> Result<Q> {
        self.convert(self.customer.mul(seconds.into(), 1)?)
    }

    /// The customer rate in satoshis per second, as a reduced rational.
    fn per_second(&self) -> Result<(i64, i64)> {
        let rate = self.convert(self.customer)?;
        Ok((i64::try_from(rate.n)?, i64::try_from(rate.d)?))
    }
}

/// Whether a driver's price string is an exact amount above zero.
pub(crate) fn positive(price: &str, scale: u32) -> bool {
    minor(price, scale).is_ok_and(|price| price > 0)
}

/// The provider's own setup fee and first billing unit in minor units, before any margin.
pub(crate) fn native_charges(offer: &Value, rate: &Value) -> Result<(i64, i64)> {
    let scale = u32::try_from(rate["minor_scale"].as_u64().context("native precision")?)?;
    let price = |value: &Value| minor(value.as_str().context("native price")?, scale);
    let unit = &offer["billing_unit"];
    let period = offer["period_seconds"].as_i64().filter(|n| *n > 0);
    let period = i128::from(period.context("native period")?);
    let seconds = unit["seconds"].as_i64().filter(|n| *n >= 0);
    let recurring = offer["recurring_price"].as_str().context("native price")?;
    let elapsed = exact(recurring, scale)?
        .mul(seconds.context("billing duration")?.into(), period)?
        .whole_ceil();
    let floor = match &unit["native_floor"] {
        Value::Null => 0,
        floor => price(floor)?,
    };
    let unit = i64::try_from(elapsed.max(floor.into()))?;
    Ok((price(&offer["setup_fee"])?, unit))
}

/// What the provider charges the operator for the wind-down, in minor units, before any margin.
pub(crate) fn wind_down_native(o: &Value, d: &Value, basis: &Value) -> Result<i64> {
    let scale = basis["minor_scale"].as_u64().context("precision")? as u32;
    let native = exact(o["recurring_price"].as_str().context("price")?, scale)?;
    let period = o["period_seconds"].as_i64().context("period")?;
    let cost = native.mul(wind_seconds(d)?.into(), period.into())?;
    Ok(i64::try_from(cost.whole_ceil())?)
}

/// OPS-36: price only the wind-down floor against available balance.
pub(crate) fn wind_down_sats(o: &Value, d: &Value, r: &Value) -> Result<i64> {
    let floor = rates(o, d, r)?.wind_down(wind_seconds(d)?)?;
    i64::try_from(floor.whole_ceil()).context("wind-down floor range")
}

pub struct RunwayPrice {
    pub wind_sats: i64,
    pub per_second_num: i64,
    pub per_second_den: i64,
}

impl RunwayPrice {
    /// LDG-62: what an extension by `seconds` reserves, rounded up. One that opens the commitment
    /// also covers the wind-down. `None` is an amount past the wire's integers.
    pub fn extension_sats(&self, seconds: i64, opening: bool) -> Option<i64> {
        let (num, den) = (
            i128::from(self.per_second_num),
            i128::from(self.per_second_den),
        );
        let usage = -(-i128::from(seconds) * num).div_euclid(den);
        let total = usage + if opening { self.wind_sats.into() } else { 0 };
        i64::try_from(total)
            .ok()
            .filter(|n| *n <= crate::wire::SAFE_INTEGER)
    }
}

/// LDG-33, OPS-41: reprice the stored runway using only its rate and wind-down floor.
pub fn runway_price(o: &Value, d: &Value, r: &Value) -> Result<RunwayPrice> {
    let rates = rates(o, d, r)?;
    let (per_second_num, per_second_den) = rates.per_second()?;
    let floor = rates.wind_down(wind_seconds(d)?)?;
    Ok(RunwayPrice {
        wind_sats: i64::try_from(floor.whole_ceil()).context("wind-down floor range")?,
        per_second_num,
        per_second_den,
    })
}

/// LDG-38: the customer rate alone, in satoshis per second, for metering elapsed time. Unlike
/// [`calculate`] it sizes no reservation, so it does not require one at this rate to fit the wire's
/// monetary range. It is the exact fraction, not necessarily in lowest terms: a valid `bigint` rate
/// can reduce to a numerator or denominator past `bigint`, and past `i128` for a high price.
pub(crate) fn customer_rate(o: &Value, d: &Value, r: &Value) -> Result<(BigNat, BigNat)> {
    let rates = rates(o, d, r)?;
    let conversion =
        Q::new(rates.num.into(), rates.den.into())?.mul((10000 + rates.haircut).into(), 10000)?;
    let product = |a: i128, b: i128| -> Result<BigNat> {
        Ok(BigNat::from_u128(a.try_into()?).mul(&BigNat::from_u128(b.try_into()?)))
    };
    Ok((
        product(rates.customer.n, conversion.n)?,
        product(rates.customer.d, conversion.d)?,
    ))
}

fn rates(o: &Value, d: &Value, r: &Value) -> Result<Rates> {
    ensure!(o["currency"] == r["currency"], "currency mismatch");
    let scale = r["minor_scale"]
        .as_u64()
        .context("missing currency scale")? as u32;
    let recurring = exact(
        o["recurring_price"]
            .as_str()
            .context("missing native price")?,
        scale,
    )?;
    let period = o["period_seconds"]
        .as_i64()
        .filter(|v| *v > 0)
        .context("invalid period")?;
    let margin = d
        .get("margin_bps")
        .unwrap_or(&r["margin_bps"])
        .as_i64()
        .filter(|v| (0..=10000).contains(v))
        .context("invalid margin")?;
    let haircut = r["haircut_bps"]
        .as_i64()
        .filter(|v| (0..=10000).contains(v))
        .context("invalid haircut")?;
    let num = r["rate_num"]
        .as_i64()
        .filter(|v| *v > 0)
        .context("invalid rate")?;
    let den = r["rate_den"]
        .as_i64()
        .filter(|v| *v > 0)
        .context("invalid rate")?;
    let native = recurring.mul(1, period.into())?;
    Ok(Rates {
        scale,
        native,
        customer: native.mul((10000 + margin).into(), 10000)?,
        period,
        margin,
        haircut,
        num,
        den,
    })
}

pub(crate) fn calculate_at_runway(
    o: &Value,
    d: &Value,
    r: &Value,
    runway: i64,
    wind: i64,
) -> Result<Price> {
    let rates = rates(o, d, r)?;
    let (per_second_num, per_second_den) = rates.per_second()?;
    let Rates {
        scale,
        native: native_rate,
        customer,
        period,
        margin,
        haircut,
        num,
        den,
    } = rates;
    let setup = minor(o["setup_fee"].as_str().context("missing setup")?, scale)?;
    let bill = billing_unit(o, d).context("conflicting billing units")?;
    let seconds = bill["seconds"]
        .as_i64()
        .filter(|v| *v >= 0)
        .context("invalid billing unit")?;
    let floor = match &bill["native_floor"] {
        Value::Null => 0,
        value => minor(value.as_str().context("invalid native floor")?, scale)?,
    };
    let unit_time = native_rate.mul(seconds.into(), 1)?;
    let unit_native = if unit_time.n
        >= i128::from(floor)
            .checked_mul(unit_time.d)
            .context("price overflow")?
    {
        unit_time
    } else {
        Q::new(floor.into(), 1)?
    };
    let unit = unit_native.mul((10000 + margin).into(), 10000)?;
    let convert = |q: Q| rates.convert(q)?.ceil();
    let currency = o["currency"].as_str().context("native currency")?;
    let amount = |minor| NativeAmount { currency, minor };
    let duration = runway.checked_add(wind).context("duration overflow")?;
    let required_native = amount(Q::new(setup.into(), 1)?)
        .add(amount(unit))?
        .add(amount(customer.mul(duration.into(), 1)?))?
        .minor;
    let reserve = convert(required_native)?;
    let evidence = |sats: i64, native: i64| json!({"sats":sats,"native_minor":native,"currency":o["currency"],"rate_num":num,"rate_den":den,"rate_source":r["source"],"rate_observed_at":r["observed_at"],"haircut_bps":haircut,"rounding_rule_version":"ceil-v1"});
    let unit_sats = convert(unit)?;
    let mut unit_evidence = evidence(unit_sats, unit_native.ceil()?);
    unit_evidence["seconds"] = json!(seconds);
    Ok(Price {
        reserve,
        setup: evidence(convert(Q::new(setup.into(), 1)?)?, setup),
        unit: (unit_sats > 0).then_some(unit_evidence),
        recurring_sats: convert(customer.mul(period.into(), 1)?)?,
        wind_sats: rates.wind_down(wind)?.ceil()?,
        per_second_num,
        per_second_den,
        required_native,
    })
}
/// OPS-43: measure coverage at the accepted conversion basis, including offsets
/// between native components and the rounding headroom in the admitted reserve.
pub(crate) fn native_coverage_shortfall(
    offer: &Value,
    descriptor: &Value,
    rate: &Value,
    runway: i64,
    admitted_sats: i64,
) -> Result<i64> {
    ensure!(admitted_sats > 0, "invalid admitted reserve");
    let price = calculate(offer, descriptor, rate, runway)?;
    if price.reserve <= admitted_sats {
        return Ok(0);
    }
    let coverage = Q::new(i128::from(admitted_sats), 1)?
        .mul(
            i128::from(rate["rate_den"].as_i64().context("rate denominator")?),
            i128::from(rate["rate_num"].as_i64().context("rate numerator")?),
        )?
        .mul(
            10000,
            i128::from(10000 + rate["haircut_bps"].as_i64().context("haircut")?),
        )?;
    let required = price.required_native;
    let deficit = required
        .n
        .checked_mul(coverage.d)
        .and_then(|n| {
            coverage
                .n
                .checked_mul(required.d)
                .and_then(|c| n.checked_sub(c))
        })
        .context("native shortfall overflow")?;
    Q::new(
        deficit,
        required
            .d
            .checked_mul(coverage.d)
            .context("native shortfall overflow")?,
    )?
    .ceil()
}
/// PRV-44/OVR-19: explicit simulator ordering channels and immediate destruction.
pub(crate) fn validate_descriptor(d: &Value) -> Result<()> {
    ensure!(
        (d["delete_shape"] == "immediate_destroy"
            && d["surviving_attachments"]
                .as_array()
                .is_some_and(|a| a.is_empty()))
            || (d["correlator"] == "per_order_key"
                && d["delete_shape"] == "scheduled_cancellation"
                && d["surviving_attachments"].is_array()),
        "unsupported provider deletion declaration"
    );
    ensure!(
        d["negative_seconds"]
            .as_i64()
            .is_some_and(|n| n > 0 && n <= i64::from(i32::MAX)),
        "missing bounded provider negative window"
    );
    ensure!(
        d["channels"].as_array().is_some_and(|a| !a.is_empty()
            && a.iter().all(|v| v.as_str().is_some_and(|s| !s.is_empty()))
            && a.contains(&d["channel"])
            && a.iter()
                .map(|v| v.as_str().expect("validated channel"))
                .collect::<std::collections::BTreeSet<_>>()
                .len()
                == a.len())
            && d["channel"].is_string(),
        "unsupported local ordering-channel declaration"
    );
    ensure!(
        matches!(
            d["correlator"].as_str(),
            Some("operation_id" | "per_order_key" | "none")
        ) && d["temporary_keys"].is_boolean()
            && d.get("key_identity").is_none_or(|identity| {
                matches!(identity.as_str(), Some("registration" | "fingerprint"))
            })
            && d["offer_is_resource"].is_boolean(),
        "unsupported correlator/key declaration"
    );
    ensure!(
        d["order_budget"]["limit"].as_i64().is_some_and(|n| n > 0)
            && d["order_budget"]["per_seconds"]
                .as_i64()
                .is_some_and(|n| n > 0),
        "missing positive channel order-budget declaration"
    );
    ensure!(
        d["capabilities"]
            .as_array()
            .is_some_and(|a| a.iter().all(|v| matches!(
                v.as_str(),
                Some(
                    "provision_virtual" | "provision_bare_metal" | "list_offers" | "delete_machine"
                )
            )))
            && d["allow_orders"].is_boolean(),
        "unsupported local capability"
    );
    ensure!(
        d["allow_orders"] == true
            || !(has(d, "provision_virtual") || has(d, "provision_bare_metal")),
        "ordering capability requires allow_orders"
    );
    ensure!(
        d["margin_bps"]
            .as_i64()
            .is_some_and(|n| (0..=10000).contains(&n))
            && d["max_rate_outage_seconds"].as_i64().is_some_and(|n| n > 0),
        "invalid margin/outage configuration"
    );
    // OVR-19/LDG-76: omitted means false. Any other value than a boolean refuses startup.
    ensure!(
        d.get("bitcoin_direct").is_none_or(Value::is_boolean),
        "invalid bitcoin_direct declaration"
    );
    ensure!(
        d.get("traffic_bound").is_none_or(|map| map.is_null()
            || map.as_object().is_some_and(|entries| entries
                .values()
                .all(|v| v.is_null() || traffic(v).is_some()))),
        "invalid traffic bound declaration"
    );
    traffic_evidence(d)?;
    wind_seconds(d)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    // PayFirstPilot.payableLimitMsat: exact BTC minor units and the least live cap.
    #[test]
    fn pay_first_pilot_mirror_uses_the_least_limit_at_one_msat() {
        let rate = json!({"currency":"BTC","minor_scale":11,"rate_num":1,"rate_den":1000});
        let offer = json!({"currency":"BTC","recurring_price":"0.00010643001","setup_fee":"0"});
        for (caps, limit) in [
            ([None, None], 10_643_001),
            ([Some(10_643_000), Some(10_643_001)], 10_643_000),
            ([Some(10_643_001), Some(10_643_000)], 10_643_000),
        ] {
            assert_eq!(
                invoice_basis(&offer, &rate, caps).unwrap()["limit_msat"],
                limit
            );
        }
    }

    use super::*;
    const MONTH: i64 = 31 * 24 * 3600;

    #[test]
    fn cnf_92_rejects_mixed_currency_addition() {
        let amount = |currency| NativeAmount {
            currency,
            minor: Q::new(3, 2).unwrap(),
        };
        assert_eq!(
            amount("EUR")
                .add(amount("EUR"))
                .unwrap()
                .minor
                .ceil()
                .unwrap(),
            3
        );
        assert_eq!(
            amount("EUR").add(amount("USD")).err().unwrap().to_string(),
            "currency mismatch"
        );
    }

    #[test]
    fn native_exact() {
        assert_eq!(minor("12.34", 2).unwrap(), 1234);
        for s in ["1e2", "-1", "1.001", "NaN"] {
            assert!(minor(s, 2).is_err());
        }
    }

    #[test]
    fn cnf380_ldg39_values_a_btc_payment_in_native_minor_units() {
        let basis = |period: i64, setup: i64| {
            json!({"currency":"EUR","period_minor":period,"setup_minor":setup,
                "rate_num":1_000_000,"rate_den":42_283,"ceiling_msat":10_643_000})
        };
        // 10,643 sats at 1,000,000/42,283 sats per cent is 450.02 cents, capped at 450.
        assert_eq!(pay_first_loss(10_643_000, &basis(450, 0)), Some([0, 450]));
        assert_eq!(pay_first_loss(10_643_000, &basis(400, 50)), Some([50, 400]));
        // A lower cap paid less: 422.83 cents rounds up once. Above the ceiling, no cap.
        assert_eq!(pay_first_loss(10_000_000, &basis(450, 0)), Some([0, 423]));
        assert_eq!(pay_first_loss(10_643_001, &basis(450, 0)), Some([0, 451]));
        let mut missing = basis(450, 0);
        missing.as_object_mut().unwrap().remove("rate_num");
        assert_eq!(pay_first_loss(10_643_000, &missing), None);
        assert_eq!(pay_first_loss(10_643_000, &Value::Null), None);
        let btc = json!({"currency":"BTC","period_minor":106,"setup_minor":0,
            "rate_num":100,"rate_den":1,"ceiling_msat":10_600_000});
        assert_eq!(pay_first_loss(10_600_001, &btc), Some([0, 10_600_001]));
    }

    #[test]
    fn ldg4_btc_amounts_are_exact_millisatoshis_under_either_identity() {
        let month = MONTH;
        let offer = |price: &str| {
            json!({"currency":"BTC","recurring_price":price,"setup_fee":"0",
                "billing_unit":{"seconds":month},"period_seconds":month})
        };
        let descriptor = json!({"margin_bps":0,"meter_seconds":1,"call_seconds":1,
            "visibility_seconds":1,"resolution_seconds":1,"read_seconds":1,"hold_seconds":1,"margin_seconds":1});
        // 0.00010000001 BTC is 10,000,001 msat, which micro-BTC precision cannot hold.
        assert_eq!(minor("0.00010000001", BTC_SCALE).unwrap(), 10_000_001);
        assert!(minor("0.00010000001", 6).is_err());
        assert!(minor("0.000000000001", BTC_SCALE).is_err());
        let rate = btc_rate();
        assert_eq!(
            (&rate["minor_scale"], &rate["rate_num"], &rate["rate_den"]),
            (&json!(11), &json!(1), &json!(1000))
        );
        let basis = invoice_basis(&offer("0.00010000001"), &rate, [None; 2]).unwrap();
        for key in ["period_minor", "ceiling_msat", "limit_msat"] {
            assert_eq!(basis[key], 10_000_001, "{key}");
        }
        assert_eq!(basis["rounding_rule_version"], "exact-msat");
        assert_eq!(pay_first_loss(10_000_001, &basis), Some([0, 10_000_001]));
        let unit = calculate(&offer("0.00010000001"), &descriptor, &rate, 7)
            .unwrap()
            .unit
            .unwrap();
        assert_eq!(unit["native_minor"], 10_000_001);
        assert_eq!(unit["sats"], 10_001, "LDG-28 rounds the debit up once");
        assert_eq!(unit["rate_source"], "btc_unit_identity");

        // A create admitted in micro-BTC keeps its identity and the same amounts.
        let mut micro = rate.clone();
        micro["minor_scale"] = json!(6);
        micro["rate_num"] = json!(100);
        micro["rate_den"] = json!(1);
        assert!(btc_identity(&micro) && btc_identity(&rate));
        let admitted = invoice_basis(&offer("0.0001"), &micro, [None; 2]).unwrap();
        let current = invoice_basis(&offer("0.0001"), &rate, [None; 2]).unwrap();
        assert_eq!(
            (&admitted["period_minor"], &current["period_minor"]),
            (&json!(100), &json!(10_000_000))
        );
        assert_eq!(admitted["ceiling_msat"], current["ceiling_msat"]);
        assert_eq!(
            pay_first_loss(10_000_000, &admitted),
            pay_first_loss(10_000_000, &current)
        );
        let sats = |rate| {
            calculate(&offer("0.0001"), &descriptor, rate, 7)
                .unwrap()
                .reserve
        };
        assert_eq!(sats(&micro), sats(&rate));
        assert_eq!(btc_msat(100, &micro), Some(10_000_000));
        assert_eq!(btc_msat(10_000_001, &rate), Some(10_000_001));
        // Only the two fixed definitions are identities; an observed BTC rate is not.
        for (key, value) in [
            ("source", json!("feed")),
            ("rate_den", json!(999)),
            ("haircut_bps", json!(1)),
        ] {
            let mut other = rate.clone();
            other[key] = value;
            assert!(!btc_identity(&other), "{key}");
        }
    }

    #[test]
    fn ldg4_ldg28_indicative_eur_quote_uses_the_observed_rational() {
        let observed_at = "2026-12-17T00:26:00Z".parse().unwrap();
        let rate = indicative_eur_rate("4.121825e4", observed_at, "fixture").unwrap();
        let offer = json!({"currency":"EUR","recurring_price":"4.5","setup_fee":"0",
            "billing_unit":{"seconds":MONTH},"period_seconds":MONTH});
        let descriptor = json!({"margin_bps":0,"meter_seconds":1,"call_seconds":1,
            "visibility_seconds":1,"resolution_seconds":1,"read_seconds":1,"hold_seconds":1,"margin_seconds":1});
        let price = calculate(&offer, &descriptor, &rate, 7).unwrap();
        let unit = price.unit.unwrap();
        assert_eq!(unit["native_minor"], 450);
        assert_eq!(unit["rate_num"], 4_000_000);
        assert_eq!(unit["rate_den"], 164_873);
        assert_eq!(unit["rate_observed_at"], json!(observed_at));
        assert_eq!(unit["sats"], 10_918);
        assert_eq!(price.reserve, 10_918);
        for invalid in ["0", "-1", "NaN", "1e99"] {
            assert!(
                indicative_eur_rate(invalid, observed_at, "fixture").is_err(),
                "{invalid}"
            );
        }
    }

    /// `Provisiond.PayFirstPilot.ceilDiv` at the pinned specification: `(a + d - 1) / d`, and
    /// zero for a zero divisor.
    fn lean_ceil_div(a: u128, d: u128) -> u128 {
        (a + d).saturating_sub(1).checked_div(d).unwrap_or(0)
    }

    /// `Provisiond.PayFirstPilot.priceCeilingMsat current`: a BTC pair adds exact millisatoshis;
    /// a fiat pair converts period plus setup at `sats / minor`, rounds up once and scales by 1000.
    fn lean_price_ceiling_msat(basis: Option<(u128, u128)>, period: u128, setup: u128) -> u128 {
        match basis {
            None => period + setup,
            Some((sats, minor)) => lean_ceil_div((period + setup) * sats, minor) * 1000,
        }
    }

    fn cents(minor: u128) -> String {
        format!("{}.{:02}", minor / 100, minor % 100)
    }

    /// PRV-51 step 3, LDG-4, LDG-28, STO-61: mirror of `PayFirstPilot.priceCeilingMsat` and
    /// `ceilDiv`. Over at least 1,000 enumerated (price, rate) pairs the invoice ceiling equals the
    /// model, is never below the exact product, rounds up once and only once, and the quote and
    /// the accepted basis both carry the exact rational, its source, observation time and
    /// `ceil-v1`. Boundary cases include exact products, one-cent prices, zero setup and
    /// rates whose reduced denominator is large.
    #[test]
    fn prv51_eur_invoice_ceiling_mirrors_the_lean_model_over_1000_pairs() {
        let observed_at: chrono::DateTime<chrono::Utc> = "2026-12-19T00:00:00Z".parse().unwrap();
        let rates = "1 2 3 7 10 64 100 125 999.99 1000 4096 10000 12345.6789 25000 33333.33 40000 \
            41218.25 4.121825e4 42283 42283.123456 50000 62500 65536 77777.77 80000 99999.99 1e5 \
            123456.789 250000 1000000";
        // Native minor units of the period price plus the setup fee.
        let prices: Vec<(u128, u128)> =
            "1+0 1+1 2+0 3+0 7+0 10+0 25+0 99+1 100+0 101+0 128+0 333+0 400+100 449+1 450+0 451+0 \
            499+1 500+0 512+0 999+0 1000+0 1024+0 1250+250 2000+0 4096+0 5000+1000 9999+0 \
            10000+0 12345+678 25000+0 50000+0 65536+0 99999+1 100000+0"
                .split_whitespace()
                .map(|pair| {
                    let (period, setup) = pair.split_once('+').unwrap();
                    (period.parse().unwrap(), setup.parse().unwrap())
                })
                .collect();
        let (mut pairs, mut exact, mut rounded) = (0, 0, 0);
        for decimal in rates.split_whitespace() {
            let rate = indicative_eur_rate(decimal, observed_at, "fixture").unwrap();
            assert_eq!(rate["rounding_rule_version"], "ceil-v1", "{decimal}");
            assert_eq!(rate["source"], "fixture");
            assert_eq!(rate["observed_at"], json!(observed_at));
            let (num, den) = (
                u128::try_from(rate["rate_num"].as_i64().unwrap()).unwrap(),
                u128::try_from(rate["rate_den"].as_i64().unwrap()).unwrap(),
            );
            for &(period, setup) in &prices {
                let offer = json!({"currency":"EUR","recurring_price":cents(period),
                    "setup_fee":cents(setup),"billing_unit":{"seconds":30},"period_seconds":30});
                let basis = invoice_basis(&offer, &rate, [Some(u64::MAX); 2]).unwrap();
                let ceiling = u128::from(basis["ceiling_msat"].as_u64().unwrap());
                assert_eq!(
                    ceiling,
                    lean_price_ceiling_msat(Some((num, den)), period, setup),
                    "{decimal} {period}+{setup}"
                );
                // Never below the exact product, and less than one satoshi above it.
                let product = (period + setup) * num * 1000;
                assert!(ceiling * den >= product, "{decimal} {period}+{setup}");
                assert!((ceiling - 1000) * den < product || period + setup == 0);
                if ceiling * den == product {
                    exact += 1;
                } else {
                    rounded += 1;
                }
                assert_eq!(basis["limit_msat"].as_u64().map(u128::from), Some(ceiling));
                assert_eq!(
                    (
                        &basis["rate_num"],
                        &basis["rate_den"],
                        &basis["rate_source"],
                        &basis["rate_observed_at"],
                        &basis["rounding_rule_version"],
                    ),
                    (
                        &rate["rate_num"],
                        &rate["rate_den"],
                        &rate["source"],
                        &rate["observed_at"],
                        &json!("ceil-v1"),
                    )
                );
                // The customer's first-unit and setup quotes round each leg up once at the same
                // rational, with no margin or haircut here, and carry the same basis.
                let descriptor = json!({"margin_bps":0});
                let price = calculate_at_runway(&offer, &descriptor, &rate, 0, 0).unwrap();
                let unit = price.unit.unwrap();
                assert_eq!(
                    u128::try_from(unit["sats"].as_i64().unwrap()).unwrap() * 1000,
                    lean_price_ceiling_msat(Some((num, den)), period, 0)
                );
                assert_eq!(
                    u128::try_from(price.setup["sats"].as_i64().unwrap()).unwrap() * 1000,
                    lean_price_ceiling_msat(Some((num, den)), setup, 0)
                );
                for evidence in [&unit, &price.setup] {
                    assert_eq!(evidence["rate_source"], "fixture");
                    assert_eq!(evidence["rate_observed_at"], json!(observed_at));
                    assert_eq!(evidence["rounding_rule_version"], "ceil-v1");
                }
                pairs += 1;
            }
        }
        // The same model with a BTC pair compares exact millisatoshis without rounding.
        for &(period, setup) in &prices {
            let msat = |minor: u128| format!("0.{minor:011}");
            let offer =
                json!({"currency":"BTC","recurring_price":msat(period),"setup_fee":msat(setup)});
            let basis = invoice_basis(&offer, &btc_rate(), [None, None]).unwrap();
            assert_eq!(
                u128::from(basis["ceiling_msat"].as_u64().unwrap()),
                lean_price_ceiling_msat(None, period, setup)
            );
            assert_eq!(basis["rounding_rule_version"], "exact-msat");
            pairs += 1;
        }
        assert!(pairs >= 1000, "{pairs} pairs");
        assert!(exact > 0 && rounded > 0, "{exact} exact, {rounded} rounded");
        assert_eq!(lean_ceil_div(5, 0), 0);
    }
}
