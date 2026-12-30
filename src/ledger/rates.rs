//! LDG-58/59/60/61, OVR-19: the stated rate settings and the exact arithmetic of a rate pass. The
//! engine's loop reads the sources and stores the result; nothing here reads a clock or the store.
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, TimeDelta, Utc};
use serde::Deserialize;
use std::{
    cmp::Ordering,
    collections::{BTreeMap, BTreeSet},
};

/// LDG-59: fewer observations than this inside the window is no rate.
const THIN: usize = 3;
/// The longest stated duration, in seconds: a century, so that every instant it dates exists.
const LONGEST: i64 = 3_155_760_000;

/// LDG-4: satoshis for one minor unit, as an exact positive rational.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Price {
    pub num: i64,
    pub den: i64,
}

impl Price {
    /// Both parts stay inside the wire's integers, so that no comparison below overflows.
    pub fn new(num: i64, den: i64) -> Result<Self> {
        let valid = 1..=crate::wire::SAFE_INTEGER;
        ensure!(
            valid.contains(&num) && valid.contains(&den),
            "invalid price"
        );
        Ok(Self { num, den })
    }
    fn compare(&self, other: &Self) -> Ordering {
        (i128::from(self.num) * i128::from(other.den))
            .cmp(&(i128::from(other.num) * i128::from(self.den)))
    }
    /// LDG-60: whether this price is more than `band_bps` away from `median`, on either side.
    fn deviates(&self, median: &Self, band_bps: i64) -> bool {
        let own = i128::from(self.num) * i128::from(median.den);
        let base = i128::from(median.num) * i128::from(self.den);
        (own - base).abs() * 10_000 > base * i128::from(band_bps)
    }
}

/// The decimal places that a price may have. With more, or with more than seven digits before the point, the
/// runway arithmetic of a monthly offer can leave 64 bits (`pvr-03pb`).
const PLACES: u32 = 5;

/// A positive price as decimal text states it, in units of 10^-`PLACES`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize)]
#[serde(try_from = "String")]
pub struct Decimal(i64);

impl Decimal {
    pub fn read(text: &str) -> Option<Self> {
        let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
        let (whole, part) = text.split_once('.').unwrap_or((text, "0"));
        let kept = part.trim_end_matches('0');
        if !digits(whole) || !digits(part) || part.len() > 9 || kept.len() > PLACES as usize {
            return None;
        }
        let units = format!("{whole}{kept:0<width$}", width = PLACES as usize);
        Self::units(units.parse().ok()?)
    }
    fn units(units: i128) -> Option<Self> {
        let most = 10_i128.pow(7 + PLACES);
        (1..most).contains(&units).then_some(())?;
        i64::try_from(units).ok().map(Self)
    }
    /// D-206: the product, rounded down. A lower price of a bitcoin is more satoshis for a cent, so the rounding
    /// never undercharges.
    pub fn times(self, factor: Self) -> Option<Self> {
        Self::units(i128::from(self.0) * i128::from(factor.0) / 10_i128.pow(PLACES))
    }
    /// LDG-1/4: satoshis for one minor unit, exactly, where this is the price of one bitcoin.
    pub fn satoshis(self, minor_scale: i64) -> Option<Price> {
        let (mut den, mut places) = (self.0, PLACES);
        while places > 0 && den % 10 == 0 {
            (den, places) = (den / 10, places - 1);
        }
        // One bitcoin is 10^8 satoshis, and its price is `den` units of 10^-places.
        let power = u32::try_from(i64::from(8 + places) - minor_scale).ok()?;
        Price::new(10_i64.checked_pow(power)?, den).ok()
    }
}

impl TryFrom<String> for Decimal {
    type Error = &'static str;
    fn try_from(text: String) -> Result<Self, Self::Error> {
        Self::read(&text).ok_or("not a price in decimal text")
    }
}

impl std::fmt::Display for Decimal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let one = 10_i64.pow(PLACES);
        let places = PLACES as usize;
        write!(f, "{}.{:0places$}", self.0 / one, self.0 % one)
    }
}

/// What one source answered: its price, and the time the source gives for that price, if it gives one.
#[derive(Clone, Debug)]
pub struct Quote {
    pub price: Price,
    pub quoted_at: Option<DateTime<Utc>>,
    /// D-206: the time of the trade that converted this price, and the seconds after which that trade is stale.
    pub converted: Option<(DateTime<Utc>, i64)>,
}

/// LDG-59/60: why a source did not count in a pass.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Exclusion {
    Silent,
    Stale,
    Deviating,
}

/// The pass's result for one currency: the median source and its price, if the quorum was met, and the
/// whole seconds that the oldest quote it counted had left (LDG-59, STO-49).
#[derive(Debug, PartialEq, Eq)]
pub struct Pass<'a> {
    pub accepted: Option<(&'a str, Price, i64)>,
    pub excluded: Vec<(&'a str, Exclusion)>,
}

/// LDG-58: the middle value in price order, or the lower of the two middle values.
fn lower_median<T: Copy>(items: &[T], price: impl Fn(&T) -> Price) -> Option<T> {
    let mut sorted = items.to_vec();
    sorted.sort_by(|a, b| price(a).compare(&price(b)));
    sorted.get(sorted.len().checked_sub(1)? / 2).copied()
}

/// LDG-58/59/60: one pass over the answers of the fixed source set, which it read by `observed_at`.
pub fn pass<'a>(
    answers: &'a [(String, Option<Quote>)],
    observed_at: DateTime<Utc>,
    staleness_seconds: i64,
    band_bps: i64,
    quorum: usize,
) -> Pass<'a> {
    let mut excluded = Vec::new();
    let mut live = Vec::new();
    for (name, answer) in answers {
        let Some(quote) = answer else {
            excluded.push((name.as_str(), Exclusion::Silent));
            continue;
        };
        // LDG-59: the age counts from the source's own time. A quote with no time, or with one after
        // this pass read it, has no known age. One whose age is the bound has none left.
        // D-206: a converted quote ends with the first of its two trades to become stale.
        let left = |(at, bound): (DateTime<Utc>, i64)| {
            let left = TimeDelta::seconds(bound) - (observed_at - at);
            (at <= observed_at && left > TimeDelta::zero()).then_some(left)
        };
        let left = quote
            .quoted_at
            .and_then(|quoted_at| left((quoted_at, staleness_seconds)))
            .and_then(|own| Some(own.min(quote.converted.map_or(Some(own), left)?)));
        match left {
            None => excluded.push((name.as_str(), Exclusion::Stale)),
            Some(left) => live.push((name.as_str(), quote.price, left)),
        }
    }
    if let Some((_, median, _)) = lower_median(&live, |(_, price, _)| *price) {
        live.retain(|(name, price, _)| {
            let deviates = price.deviates(&median, band_bps);
            if deviates {
                excluded.push((name, Exclusion::Deviating));
            }
            !deviates
        });
    }
    let median = lower_median(&live, |(_, price, _)| *price);
    let left = live.iter().map(|(_, _, left)| left.num_seconds()).min();
    Pass {
        accepted: median
            .zip(left)
            .filter(|_| live.len() >= quorum)
            .map(|((name, price, _), left)| (name, price, left)),
        excluded,
    }
}

/// LDG-58/59: the rate over the window as of the pass at `pass_at`, or none where it is thin.
pub fn window_rate(
    observations: &[(Price, DateTime<Utc>)],
    window_seconds: i64,
    pass_at: DateTime<Utc>,
) -> Option<Price> {
    let length = TimeDelta::seconds(window_seconds);
    let inside: Vec<Price> = observations
        .iter()
        .filter(|(_, observed_at)| *observed_at <= pass_at && pass_at - observed_at < length)
        .map(|(price, _)| *price)
        .collect();
    (inside.len() >= THIN)
        .then(|| lower_median(&inside, |price| *price))
        .flatten()
}

/// OVR-19: the parameters file's `rates` block. Every value is stated; none has a default.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    sources: Vec<String>,
    pub staleness_seconds: i64,
    pub deviation_band_bps: i64,
    pub cadence_seconds: i64,
    pub currencies: BTreeMap<String, Currency>,
    /// Stated where a trading venue prices USD, which is nowhere else.
    pub usd_per_eur: Option<Factor>,
}

/// D-206: what is stated for the one trade that converts every venue's price of a bitcoin from EUR to USD.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Factor {
    reference: Decimal,
    band_bps: i64,
    pub staleness_seconds: i64,
}

impl Factor {
    /// Whether a price of one euro in dollars is one that the operator expects.
    pub fn holds(&self, price: Decimal) -> bool {
        let (own, base) = (i128::from(price.0), i128::from(self.reference.0));
        (own - base).abs() * 10_000 <= base * i128::from(self.band_bps)
    }
}

/// LDG-58/59: what is stated for one billing currency.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Currency {
    pub window_seconds: i64,
    pub quorum: usize,
    pub minor_scale: i64,
    pub haircut_bps: i64,
}

fn haircut_parameter(code: &str) -> String {
    format!("rates.currencies.{code}.haircut_bps")
}

impl Settings {
    pub fn new(value: serde_json::Value) -> Result<Self> {
        for (code, currency) in value["currencies"].as_object().into_iter().flatten() {
            // PRV-13b, OVR-19: stated for each currency. No value stands in for a missing one.
            ensure!(
                currency["haircut_bps"]
                    .as_i64()
                    .is_some_and(|bps| (0..=10_000).contains(&bps)),
                "missing or invalid parameter {}",
                haircut_parameter(code)
            );
        }
        let settings: Self = serde_json::from_value(value).context("invalid parameter rates")?;
        settings.validate()?;
        Ok(settings)
    }
    fn validate(&self) -> Result<()> {
        let seconds = 1..=LONGEST;
        let name = |s: &String| {
            (1..=64).contains(&s.len())
                && s.bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        };
        let count = self.sources.len();
        ensure!(
            count == 0 || count >= THIN && count % 2 == 1,
            "rates.sources must name an odd number of sources, three or more, or none"
        );
        ensure!(
            self.sources.iter().all(name)
                && self.sources.iter().collect::<BTreeSet<_>>().len() == count,
            "rates.sources must be distinct lower-case names"
        );
        ensure!(
            seconds.contains(&self.staleness_seconds),
            "invalid parameter rates.staleness_seconds"
        );
        ensure!(
            (1..=10_000).contains(&self.deviation_band_bps),
            "invalid parameter rates.deviation_band_bps"
        );
        ensure!(
            seconds.contains(&self.cadence_seconds),
            "invalid parameter rates.cadence_seconds"
        );
        ensure!(
            !self.currencies.is_empty(),
            "rates.currencies must state every billing currency"
        );
        if let Some(factor) = &self.usd_per_eur {
            // A wide band would accept any price, and nothing else looks at this one.
            ensure!(
                (1..=1_000).contains(&factor.band_bps)
                    && seconds.contains(&factor.staleness_seconds),
                "invalid parameter rates.usd_per_eur"
            );
        }
        for (code, currency) in &self.currencies {
            // LDG-4: BTC converts by a fixed unit and never has a rate.
            ensure!(
                code.len() == 3 && code.bytes().all(|b| b.is_ascii_uppercase()) && code != "BTC",
                "invalid billing currency {code}"
            );
            ensure!(
                currency.quorum >= THIN && (count == 0 || currency.quorum <= count),
                "rates quorum for {code} must be at least three and at most the source count"
            );
            ensure!(
                seconds.contains(&currency.window_seconds)
                    && self.cadence_seconds.saturating_mul(THIN as i64) <= currency.window_seconds,
                "rates window for {code} must hold at least three passes"
            );
            ensure!(
                (0..=18).contains(&currency.minor_scale),
                "invalid rates precision for {code}"
            );
        }
        Ok(())
    }
    /// OVR-19, PRV-13b: a provider account that bills in `code` needs its conversion haircut. BTC
    /// converts by a fixed unit (LDG-4).
    pub fn covers(&self, account: &str, code: &str) -> Result<()> {
        ensure!(
            code == "BTC" || self.currencies.contains_key(code),
            "missing parameter {}: provider account {account} bills in {code}",
            haircut_parameter(code)
        );
        Ok(())
    }
    /// LDG-61: the source set, fixed when the process starts.
    pub fn sources(&self) -> &[String] {
        &self.sources
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    fn at(seconds: i64) -> DateTime<Utc> {
        DateTime::from_timestamp(1_000_000 + seconds, 0).unwrap()
    }
    fn price(text: &str) -> Price {
        let (num, den) = text.split_once('/').unwrap_or((text, "1"));
        Price::new(num.parse().unwrap(), den.parse().unwrap()).unwrap()
    }

    /// LDG-58/59/60: each row gives the sources' answers as `price@age`, `price@-` for a quote with no
    /// time or `-` for silence, with a staleness bound of 60 seconds, a band of 5% and a quorum of three.
    /// The accepted row's last value is its stamp: the bound less the oldest counted quote's age.
    #[test]
    fn ldg58_ldg59_ldg60_one_pass_excludes_then_needs_a_quorum() {
        use Exclusion::{Deviating, Silent, Stale};
        type Case<'a> = (
            &'a str,
            Option<(&'a str, &'a str, i64)>,
            &'a [(&'a str, Exclusion)],
        );
        let cases: &[Case] = &[
            ("100@0 103@0 101@0", Some(("c", "101", 60)), &[]),
            ("7/2@30 10/3@0 17/5@20", Some(("c", "17/5", 30)), &[]),
            // A quote counts while it is younger than the bound. The band is inclusive.
            ("100@59 101@0 102@0", Some(("b", "101", 1)), &[]),
            ("100@60 101@0 102@0", None, &[("a", Stale)]),
            ("100@0 105@0 95@0", Some(("a", "100", 60)), &[]),
            ("1000@0 1051@0 1000@0", None, &[("b", Deviating)]),
            ("1000@0 949@0 1000@0", None, &[("b", Deviating)]),
            // A price dated after it was read dates from no instant that has happened.
            ("100@-1 101@0 102@0", None, &[("a", Stale)]),
            ("100@- 101@0 102@0", None, &[("a", Stale)]),
            ("- 101@0 102@0", None, &[("a", Silent)]),
            // An exclusion lowers the count; the rest still meets the quorum. Four are left, so the
            // lower of the two middle prices is taken: always a price that a source gave.
            (
                "100@0 101@10 102@0 103@0 900@50",
                // The stamp is of the quotes that counted: the outlier's age is not in it.
                Some(("b", "101", 50)),
                &[("e", Deviating)],
            ),
            // The band is measured from the median of the live sources, never from a stale one.
            (
                "1@61 100@0 1@61 101@0 102@0",
                Some(("d", "101", 60)),
                &[("a", Stale), ("c", Stale)],
            ),
        ];
        for (answers, accepted, excluded) in cases {
            let answers: Vec<_> = ["a", "b", "c", "d", "e"]
                .iter()
                .zip(answers.split(' '))
                .map(|(name, answer)| {
                    let quote = answer.split_once('@').map(|(value, age)| Quote {
                        price: price(value),
                        quoted_at: age.parse::<i64>().ok().map(|age| at(-age)),
                        converted: None,
                    });
                    (name.to_string(), quote)
                })
                .collect();
            let result = pass(&answers, at(0), 60, 500, 3);
            let accepted = accepted.map(|(name, value, left)| (name, price(value), left));
            assert_eq!(result.accepted, accepted, "{answers:?}");
            assert_eq!(result.excluded, *excluded, "{answers:?}");
        }
        // LDG-59: a part of a second is rounded down, to a stamp of zero in the last second.
        let quote = |millis| {
            let quoted_at = Some(at(0) - TimeDelta::milliseconds(millis));
            Some(Quote {
                price: price("100"),
                quoted_at,
                converted: None,
            })
        };
        for (age, left) in [(1, 59), (59_001, 0), (59_999, 0)] {
            let answers = ["a", "b", "c"].map(|name| (name.to_string(), quote(age)));
            let stamp = pass(&answers, at(0), 60, 500, 3).accepted.map(|a| a.2);
            assert_eq!(stamp, Some(left), "{age}");
        }
        // D-206: a converted quote also ends with its other trade, whose bound here is 300 seconds.
        for (age, left) in [(0, Some(50)), (260, Some(40)), (300, None), (-1, None)] {
            let quote = Quote {
                price: price("100"),
                quoted_at: Some(at(-10)),
                converted: Some((at(-age), 300)),
            };
            let answers = ["a", "b", "c"].map(|name| (name.to_string(), Some(quote.clone())));
            let stamp = pass(&answers, at(0), 60, 500, 3).accepted.map(|a| a.2);
            assert_eq!(stamp, left, "{age}");
        }
    }

    /// D-206: the product has at most five places and is never above the exact one, and the band is inclusive.
    #[test]
    fn ldg4_a_converted_price_is_exact_or_rounded_down() {
        let read = |text| Decimal::read(text).unwrap();
        for (euros, factor, dollars) in [
            ("45000", "1.0626", "47817.00000"),
            ("44990.25", "1.06263", "47807.98935"),
            ("0.00001", "1.99999", "0.00001"),
        ] {
            let product = read(euros).times(read(factor)).unwrap();
            assert_eq!(product.to_string(), dollars);
        }
        assert_eq!(read("9999999.99999").times(read("1.00001")), None);
        assert_eq!(read("0.00001").times(read("0.99999")), None);
        let mut value = stated();
        value["usd_per_eur"] = json!({"reference":"1.06","band_bps":500,"staleness_seconds":300});
        let factor = Settings::new(value.clone()).unwrap().usd_per_eur.unwrap();
        for (price, holds) in [
            ("1.007", true),
            ("1.00699", false),
            ("1.113", true),
            ("1.11301", false),
        ] {
            assert_eq!(factor.holds(read(price)), holds, "{price}");
        }
        for (key, wrong) in [
            ("reference", json!(1.06)),
            ("reference", json!("0")),
            ("band_bps", json!(1_001)),
            ("staleness_seconds", json!(0)),
        ] {
            let mut value = value.clone();
            value["usd_per_eur"][key] = wrong;
            assert!(Settings::new(value).is_err(), "{key}");
        }
    }

    #[test]
    fn ldg60_the_band_is_exact_at_the_largest_prices() {
        let most = crate::wire::SAFE_INTEGER;
        let (high, low) = (price(&format!("{most}/1")), price(&format!("1/{most}")));
        assert!(high.deviates(&low, 10_000) && low.deviates(&high, 9_999));
        assert!(!low.deviates(&high, 10_000));
        let near = price(&format!("{}/{most}", most - 1));
        assert!(near.deviates(&price("1"), 0) && !near.deviates(&price("1"), 1));
        for (num, den) in [(0, 1), (1, 0), (-1, 1), (most + 1, 1), (1, most + 1)] {
            assert!(Price::new(num, den).is_err());
        }
    }

    /// LDG-58/59, CNF-99: each row gives the window as `price@age`, oldest first, with a window of
    /// 100 seconds. The poisoned-print and half-window cases are the checklist's own.
    #[test]
    fn ldg58_ldg59_the_window_gives_its_lower_median_or_no_rate() {
        for (observations, rate) in [
            ("101@80 102@60 103@40 104@20 105@0", Some("103")),
            ("1@80 102@60 103@40 104@20 105@0", Some("103")),
            ("101@80 102@60 1@40 104@20 105@0", Some("102")),
            ("101@80 102@60 103@40 104@20 1@0", Some("102")),
            ("9999@80 102@60 103@40 104@20 105@0", Some("104")),
            ("101@80 102@60 9999@40 104@20 105@0", Some("104")),
            ("101@80 102@60 103@40 104@20 9999@0", Some("103")),
            ("100@40 101500/1000@20 104@0", Some("101500/1000")),
            // Half the window carries one print, so the print is the rate.
            ("50@60 100@40 50@20 101@0", Some("50")),
            // Thin, and thin because the oldest is exactly one window old.
            ("100@20 101@0", None),
            ("100@100 101@50 102@0", None),
            ("100@99 101@50 102@0", Some("101")),
            // An observation made after the pass is not in the pass's window.
            ("100@50 101@20 102@-1", None),
            // CNF-99: the oldest has aged out, and the next pass moves the rate from 104 to 106.
            ("104@80 100@60 102@40 106@20 108@0", Some("104")),
            ("104@100 100@80 102@60 106@40 108@20 110@0", Some("106")),
            ("104@99 100@80 102@60 106@40 108@20 110@0", Some("104")),
        ] {
            let window: Vec<_> = observations
                .split(' ')
                .map(|o| {
                    let (value, age) = o.split_once('@').unwrap();
                    (price(value), at(-age.parse::<i64>().unwrap()))
                })
                .collect();
            let expected = rate.map(price);
            assert_eq!(window_rate(&window, 100, at(0)), expected, "{observations}");
        }
    }

    fn stated() -> Value {
        json!({"sources":["simulator-a","simulator-b","simulator-c"],"staleness_seconds":60,
            "deviation_band_bps":500,"cadence_seconds":20,"currencies":{"USD":
            {"window_seconds":60,"quorum":3,"minor_scale":2,"haircut_bps":0}}})
    }

    /// OVR-19, LDG-58/59/61: every value is stated, and a full window holds three passes.
    #[test]
    fn ovr19_ldg59_rate_settings_are_stated_and_consistent() {
        assert_eq!(Settings::new(stated()).unwrap().sources().len(), 3);
        // LDG-61: a deployment with no source states that too. It has no rate.
        let mut none = stated();
        none["sources"] = json!([]);
        assert!(Settings::new(none).unwrap().sources().is_empty());
        for key in stated().as_object().unwrap().keys() {
            let mut value = stated();
            value.as_object_mut().unwrap().remove(key);
            assert!(Settings::new(value).is_err(), "missing {key}");
        }
        for (pointer, value) in [
            ("/sources", json!(["simulator-a"])),
            (
                "/sources",
                json!(["simulator-a", "simulator-b", "simulator-a"]),
            ),
            ("/sources", json!(["a", "b", "c", "d"])),
            ("/sources", json!(["a", "b", "../c"])),
            ("/staleness_seconds", json!(0)),
            ("/staleness_seconds", json!(LONGEST + 1)),
            ("/deviation_band_bps", json!(0)),
            ("/deviation_band_bps", json!(10_001)),
            ("/cadence_seconds", json!(0)),
            ("/cadence_seconds", json!(21)),
            ("/currencies", json!({})),
            ("/currencies/USD/quorum", json!(2)),
            ("/currencies/USD/quorum", json!(4)),
            ("/currencies/USD/window_seconds", json!(59)),
            ("/currencies/USD/minor_scale", json!(-1)),
            (
                "/currencies",
                json!({"BTC":{"window_seconds":60,"quorum":3,"minor_scale":2,"haircut_bps":0}}),
            ),
        ] {
            let mut stated = stated();
            *stated.pointer_mut(pointer).unwrap() = value.clone();
            assert!(Settings::new(stated).is_err(), "{pointer} {value}");
        }
        // PRV-13b: the refusal names the parameter, stated wrongly or not at all.
        for value in [
            json!(null),
            json!(-1),
            json!(0.5),
            json!("0"),
            json!(10_001),
        ] {
            let mut stated = stated();
            stated["currencies"]["USD"]["haircut_bps"] = value;
            let refusal = Settings::new(stated).unwrap_err().to_string();
            assert!(
                refusal.contains("rates.currencies.USD.haircut_bps"),
                "{refusal}"
            );
        }
        let settings = Settings::new(stated()).unwrap();
        assert!(settings.covers("a", "USD").is_ok() && settings.covers("a", "BTC").is_ok());
        let refusal = settings.covers("a", "EUR").unwrap_err().to_string();
        assert!(
            refusal.contains("rates.currencies.EUR.haircut_bps"),
            "{refusal}"
        );
    }
}
