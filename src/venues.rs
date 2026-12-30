//! LDG-58/59/61: the public last trade of BTC/EUR at each trading venue, for the rate pass, and the one of EUR/USD
//! that converts it (D-206).
//! The host, the path and the pair are fixed here. A request carries no credential and names nobody.
use crate::{
    http::{self, Endpoint},
    ledger::rates::Decimal,
};
use anyhow::{Context, Result};
use chrono::{DateTime, TimeDelta, Utc};
use serde_json::Value;
use std::{
    sync::Mutex,
    time::{Duration, Instant},
};

/// The currency in which the venues price a bitcoin.
pub const CURRENCY: &str = "EUR";
/// The currency that a price is converted to with `Venue::usd_per_eur`.
pub const CONVERTED: &str = "USD";
/// One venue's time for one reply, connection included. The sources of a pass are read side by side, so
/// this is also the longest that a slow one delays it, and twice this with the conversion, which is read first: a
/// small part of a staleness bound of 120 s.
const DEADLINE: Duration = Duration::from_secs(5);
/// A trade dated further ahead than this is nonsense. One dated less far ahead goes to the pass, which
/// counts none that is later than its own reading (LDG-59).
const SKEW: TimeDelta = TimeDelta::seconds(2);
/// How long a venue that refuses the rate of requests is left alone: what it asks for, within these.
const REST: std::ops::RangeInclusive<u64> = 60..=86_400;

/// Where a venue publishes its newest trades, and where a trade states its price and its own time.
#[derive(Debug)]
struct Layout {
    name: &'static str,
    origin: &'static str,
    target: &'static str,
    /// JSON pointers: to the list of trades, then into one trade.
    trades: &'static str,
    price: &'static str,
    time: &'static str,
    milliseconds: bool,
    /// The pair, where a trade names it. Elsewhere the path or `trades` alone does.
    pair: Option<(&'static str, &'static str)>,
}

const LAYOUTS: [Layout; 5] = [
    Layout {
        name: "kraken",
        origin: "https://api.kraken.com",
        target: "/0/public/Trades?pair=XBTEUR&count=1",
        trades: "/result/XXBTZEUR",
        price: "/0",
        time: "/2",
        milliseconds: false,
        pair: None,
    },
    Layout {
        name: "bitvavo",
        origin: "https://api.bitvavo.com",
        target: "/v2/BTC-EUR/trades?limit=1",
        trades: "",
        price: "/price",
        time: "/timestamp",
        milliseconds: true,
        pair: None,
    },
    Layout {
        name: "binance",
        origin: "https://api.binance.com",
        target: "/api/v3/trades?symbol=BTCEUR&limit=1",
        trades: "",
        price: "/price",
        time: "/time",
        milliseconds: true,
        pair: None,
    },
    // The trades of the last minute: the next longer list is of an hour, and too large for one price.
    Layout {
        name: "bitstamp",
        origin: "https://www.bitstamp.net",
        target: "/api/v2/transactions/btceur/?time=minute",
        trades: "",
        price: "/price",
        time: "/date",
        milliseconds: false,
        pair: None,
    },
    Layout {
        name: "okx",
        origin: "https://www.okx.com",
        target: "/api/v5/market/trades?instId=BTC-EUR&limit=1",
        trades: "/data",
        price: "/px",
        time: "/ts",
        milliseconds: true,
        pair: Some(("/instId", "BTC-EUR")),
    },
];

/// D-206: what a euro costs in dollars.
const USD_PER_EUR: Layout = Layout {
    name: "kraken",
    origin: "https://api.kraken.com",
    target: "/0/public/Trades?pair=EURUSD&count=1",
    trades: "/result/ZEURZUSD",
    price: "/0",
    time: "/2",
    milliseconds: false,
    pair: None,
};

/// LDG-59: a trade's price, and that trade's own time.
#[derive(Clone, Copy, Debug)]
pub struct Trade {
    pub price: Decimal,
    pub at: DateTime<Utc>,
}

#[derive(Debug)]
pub struct Venue {
    layout: &'static Layout,
    endpoint: Endpoint,
    /// Until when the venue asked to be left alone. A restart forgets it.
    resting: Mutex<Option<Instant>>,
}

impl Venue {
    /// LDG-61: the venue of this name, if one is built.
    pub fn named(name: &str) -> Option<Result<Self>> {
        let layout = LAYOUTS.iter().find(|layout| layout.name == name)?;
        Some(Self::built(layout))
    }
    pub fn usd_per_eur() -> Result<Self> {
        Self::built(&USD_PER_EUR)
    }
    fn built(layout: &'static Layout) -> Result<Self> {
        if cfg!(feature = "store-test-hooks") {
            Self::at(layout, &stand_in()?)
        } else {
            Self::at(layout, layout.origin)
        }
    }
    fn at(layout: &'static Layout, origin: &str) -> Result<Self> {
        Ok(Self {
            layout,
            endpoint: Endpoint::parse(origin)?,
            resting: Mutex::new(None),
        })
    }
    pub fn name(&self) -> &'static str {
        self.layout.name
    }
    /// LDG-59: the last trade, or why there is none.
    pub async fn last_trade(&self) -> Result<Trade, String> {
        let resting = *self.resting.lock().expect("venue rest");
        if resting.is_some_and(|until| Instant::now() < until) {
            return Err("resting".into());
        }
        let reply = http::read_public(&self.endpoint, self.layout.target, DEADLINE)
            .await
            .map_err(|error| match error.kind() {
                std::io::ErrorKind::TimedOut => "deadline",
                std::io::ErrorKind::InvalidData | std::io::ErrorKind::UnexpectedEof => {
                    "unreadable_reply"
                }
                _ => "unreachable",
            })?;
        let asked = reply.retry_after.as_deref().map(seconds_asked);
        if matches!(reply.status, 418 | 429) || reply.status != 200 && asked.is_some() {
            self.rest(asked.unwrap_or_default());
        }
        if reply.status != 200 {
            return Err(format!("status_{}", reply.status));
        }
        let body = http::exact(&reply.body).map_err(|_| "not_json")?;
        // Kraken refuses with the status 200, and says why only here.
        if let Some(refusal) = body.pointer("/error/0").and_then(Value::as_str) {
            let refusal = refusal.to_ascii_lowercase();
            if refusal.contains("too many requests") || refusal.contains("rate limit") {
                self.rest(0);
            }
            return Err("refused".into());
        }
        Ok(self.layout.newest(&body, Utc::now())?)
    }
    fn rest(&self, seconds: u64) {
        let seconds = seconds.clamp(*REST.start(), *REST.end());
        *self.resting.lock().expect("venue rest") =
            Some(Instant::now() + Duration::from_secs(seconds));
    }
}

/// The test builds ask one server on the loopback interface, and never a venue.
fn stand_in() -> Result<String> {
    let root = std::env::var("PROVISIOND_TEST_CONTROL").context("a test build has no venue")?;
    let origin = std::fs::read_to_string(std::path::Path::new(&root).join("rates/venues"))?;
    anyhow::ensure!(
        origin.starts_with("http://127.0.0.1:"),
        "not a loopback stand-in"
    );
    Ok(origin)
}

/// `Retry-After` is a number of seconds or a date.
fn seconds_asked(text: &str) -> u64 {
    text.parse().unwrap_or_else(|_| {
        DateTime::parse_from_rfc2822(text)
            .ok()
            .and_then(|at| u64::try_from((at.to_utc() - Utc::now()).num_seconds()).ok())
            .unwrap_or_default()
    })
}

impl Layout {
    fn newest(&self, body: &Value, now: DateTime<Utc>) -> Result<Trade, &'static str> {
        let trades = body.pointer(self.trades).and_then(Value::as_array);
        let mut newest: Option<(DateTime<Utc>, &Value)> = None;
        for trade in trades.ok_or("unexpected_reply")? {
            if let Some((place, pair)) = self.pair
                && trade.pointer(place).and_then(Value::as_str) != Some(pair)
            {
                return Err("wrong_pair");
            }
            let at = trade.pointer(self.time);
            let at = at.and_then(|at| instant(at, self.milliseconds));
            let at = at.ok_or("no_trade_time")?;
            if newest.is_none_or(|(newest, _)| at > newest) {
                newest = Some((at, trade));
            }
        }
        let (at, trade) = newest.ok_or("no_trade")?;
        if at > now + SKEW {
            return Err("trade_in_the_future");
        }
        let price = trade.pointer(self.price).and_then(Value::as_str);
        let price = price.and_then(Decimal::read).ok_or("no_usable_price")?;
        Ok(Trade { price, at })
    }
}

fn digits(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit())
}

/// A count of seconds, perhaps with a fraction, or a whole count of milliseconds, since 1970.
fn instant(value: &Value, milliseconds: bool) -> Option<DateTime<Utc>> {
    let text = match value {
        Value::String(text) => text.clone(),
        Value::Number(whole) => whole.to_string(),
        _ => return None,
    };
    if milliseconds {
        return digits(&text)
            .then(|| text.parse().ok().and_then(DateTime::from_timestamp_millis))
            .flatten();
    }
    let (whole, part) = text.split_once('.').unwrap_or((&text, "0"));
    if !digits(whole) || !digits(part) || part.len() > 9 {
        return None;
    }
    DateTime::from_timestamp(whole.parse().ok()?, format!("{part:0<9}").parse().ok()?)
}

#[cfg(test)]
mod tests;
