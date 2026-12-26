//! LDG-58/59/60/61, OVR-19: the stated rate settings and the exact arithmetic of a rate pass. The
//! engine's loop reads the sources and stores the result; nothing here reads a clock or the store.
use anyhow::{Context, Result, bail, ensure};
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

/// What one source answered: its price, and the instant that price dates from.
#[derive(Clone, Debug)]
pub struct Quote {
    pub price: Price,
    pub observed_at: DateTime<Utc>,
}

/// LDG-59/60: why a source did not count in a pass.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Exclusion {
    Silent,
    Stale,
    Deviating,
}

/// The pass's result for one currency: the median source and its price, if the quorum was met.
#[derive(Debug, PartialEq, Eq)]
pub struct Pass<'a> {
    pub accepted: Option<(&'a str, Price)>,
    pub excluded: Vec<(&'a str, Exclusion)>,
}

/// LDG-58: the middle value in price order, or the lower of the two middle values.
fn lower_median<T: Copy>(items: &[T], price: impl Fn(&T) -> Price) -> Option<T> {
    let mut sorted = items.to_vec();
    sorted.sort_by(|a, b| price(a).compare(&price(b)));
    sorted.get(sorted.len().checked_sub(1)? / 2).copied()
}

/// LDG-58/59/60: one pass over the answers of the fixed source set, read by `read_at`.
pub fn pass<'a>(
    answers: &'a [(String, Option<Quote>)],
    read_at: DateTime<Utc>,
    staleness_seconds: i64,
    band_bps: i64,
    quorum: usize,
) -> Pass<'a> {
    let mut excluded = Vec::new();
    let mut live = Vec::new();
    for (name, answer) in answers {
        match answer {
            None => excluded.push((name.as_str(), Exclusion::Silent)),
            // A price dated later than it was read comes from a clock that cannot be trusted.
            Some(quote)
                if quote.observed_at > read_at
                    || read_at - quote.observed_at > TimeDelta::seconds(staleness_seconds) =>
            {
                excluded.push((name.as_str(), Exclusion::Stale));
            }
            Some(quote) => live.push((name.as_str(), quote.price)),
        }
    }
    if let Some((_, median)) = lower_median(&live, |(_, price)| *price) {
        live.retain(|(name, price)| {
            let deviates = price.deviates(&median, band_bps);
            if deviates {
                excluded.push((name, Exclusion::Deviating));
            }
            !deviates
        });
    }
    Pass {
        accepted: (live.len() >= quorum)
            .then(|| lower_median(&live, |(_, price)| *price))
            .flatten(),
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

impl Settings {
    pub fn new(value: serde_json::Value) -> Result<Self> {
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
                (0..=18).contains(&currency.minor_scale)
                    && (0..=10_000).contains(&currency.haircut_bps),
                "invalid rates precision or haircut for {code}"
            );
        }
        Ok(())
    }
    /// LDG-61: the source set, fixed when the process starts.
    pub fn sources(&self) -> &[String] {
        &self.sources
    }
}

/// LDG-61: a member of the source set. The only kind is the simulator, and only in a test build:
/// any other build refuses to start with a source named.
#[derive(Debug)]
pub enum Source {
    #[cfg(feature = "store-test-hooks")]
    Simulator(String),
}

impl Source {
    pub fn configured(name: &str) -> Result<Self> {
        #[cfg(feature = "store-test-hooks")]
        if name.starts_with("simulator-") {
            return Ok(Self::Simulator(name.to_owned()));
        }
        bail!("this build has no exchange-rate source named {name}")
    }
    pub fn name(&self) -> &str {
        match *self {
            #[cfg(feature = "store-test-hooks")]
            Self::Simulator(ref name) => name,
        }
    }
    /// LDG-59: this source's answer for one currency. Any failure is silence.
    pub async fn read(&self, currency: &str) -> Option<Quote> {
        let _ = currency;
        match *self {
            #[cfg(feature = "store-test-hooks")]
            Self::Simulator(ref name) => simulated(name, currency),
        }
    }
}

/// The simulator's answer: `rates/<source>.json` in the test control directory, by currency.
#[cfg(feature = "store-test-hooks")]
fn simulated(name: &str, currency: &str) -> Option<Quote> {
    let root = std::env::var("PROVISIOND_TEST_CONTROL").ok()?;
    let path = std::path::Path::new(&root).join(format!("rates/{name}.json"));
    let answers: serde_json::Value = serde_json::from_slice(&std::fs::read(path).ok()?).ok()?;
    let answer = answers.get(currency)?;
    Some(Quote {
        price: Price::new(answer["rate_num"].as_i64()?, answer["rate_den"].as_i64()?).ok()?,
        observed_at: match answer.get("observed_at") {
            None => Utc::now(),
            Some(at) => at.as_str()?.parse().ok()?,
        },
    })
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

    /// LDG-58/59/60: each row gives the sources' answers as `price@age` or `-` for silence, with a
    /// staleness bound of 60 seconds, a band of 5% and a quorum of three.
    #[test]
    fn ldg58_ldg59_ldg60_one_pass_excludes_then_needs_a_quorum() {
        use Exclusion::{Deviating, Silent, Stale};
        type Case<'a> = (
            &'a str,
            Option<(&'a str, &'a str)>,
            &'a [(&'a str, Exclusion)],
        );
        let cases: &[Case] = &[
            ("100@0 103@0 101@0", Some(("c", "101")), &[]),
            ("7/2@0 10/3@0 17/5@0", Some(("c", "17/5")), &[]),
            // The bound is inclusive, like the band. One second or one unit more is excluded.
            ("100@60 101@0 102@0", Some(("b", "101")), &[]),
            ("100@61 101@0 102@0", None, &[("a", Stale)]),
            ("100@0 105@0 95@0", Some(("a", "100")), &[]),
            ("1000@0 1051@0 1000@0", None, &[("b", Deviating)]),
            ("1000@0 949@0 1000@0", None, &[("b", Deviating)]),
            // A price dated after it was read dates from no instant that has happened.
            ("100@-1 101@0 102@0", None, &[("a", Stale)]),
            ("- 101@0 102@0", None, &[("a", Silent)]),
            // An exclusion lowers the count; the rest still meets the quorum. Four are left, so the
            // lower of the two middle prices is taken: always a price that a source gave.
            (
                "100@0 101@0 102@0 103@0 900@0",
                Some(("b", "101")),
                &[("e", Deviating)],
            ),
            // The band is measured from the median of the live sources, never from a stale one.
            (
                "1@61 100@0 1@61 101@0 102@0",
                Some(("d", "101")),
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
                        observed_at: at(-age.parse::<i64>().unwrap()),
                    });
                    (name.to_string(), quote)
                })
                .collect();
            let result = pass(&answers, at(0), 60, 500, 3);
            let accepted = accepted.map(|(name, value)| (name, price(value)));
            assert_eq!(result.accepted, accepted, "{answers:?}");
            assert_eq!(result.excluded, *excluded, "{answers:?}");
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
            ("/currencies/USD/haircut_bps", json!(10_001)),
            (
                "/currencies/USD",
                json!({"window_seconds":60,"quorum":3,"minor_scale":2}),
            ),
            (
                "/currencies",
                json!({"BTC":{"window_seconds":60,"quorum":3,"minor_scale":2,"haircut_bps":0}}),
            ),
        ] {
            let mut stated = stated();
            *stated.pointer_mut(pointer).unwrap() = value.clone();
            assert!(Settings::new(stated).is_err(), "{pointer} {value}");
        }
    }
}
