//! LDG-58/61, OVR-17: the periodic rate pass and the runway dates that follow the rate. `ledger::rates`
//! holds the arithmetic and `ledger::observations` the writes; this module reads the sources between
//! them.
use super::*;
use crate::ledger::rates::{Currency, Factor, Pass, Price, Quote, Settings, pass, window_rate};
use crate::venues::{self, Trade, Venue};
use chrono::{DateTime, TimeDelta, Utc};
use std::collections::BTreeMap;

/// What each source answered for one currency: its quote, or why it gave none.
struct Answers {
    quotes: Vec<(String, Result<Quote, String>)>,
    conversion: Option<Conversion>,
}

/// D-206: the trade that converts the venues' prices, and why it may not.
struct Conversion {
    trade: Option<Trade>,
    refusal: Option<String>,
    staleness_seconds: i64,
}

/// LDG-61: the stated settings and the source set, both fixed when the process starts.
pub struct RateFeed {
    settings: Settings,
    sources: Vec<Source>,
    usd_per_eur: Option<(Venue, Factor)>,
}

impl RateFeed {
    pub fn new(settings: Settings) -> Result<Self> {
        let sources = settings
            .sources()
            .iter()
            .map(|name| Source::configured(name))
            .collect::<Result<Vec<_>>>()?;
        // LDG-59: a currency that no source quotes would be in an outage for ever.
        let venues = sources.iter().any(|s| matches!(s, Source::Venue(_)));
        for code in settings.currencies.keys().filter(|_| venues) {
            ensure!(
                [venues::CURRENCY, venues::CONVERTED].contains(&code.as_str()),
                "no exchange-rate source quotes {code}: rates.currencies may state {} and {} alone",
                venues::CURRENCY,
                venues::CONVERTED
            );
        }
        let converts = venues && settings.currencies.contains_key(venues::CONVERTED);
        let usd_per_eur = if converts {
            let stated = settings.usd_per_eur.clone().context(
                "missing parameter rates.usd_per_eur: the exchange-rate sources quote EUR, and rates.currencies states USD",
            )?;
            Some((Venue::usd_per_eur()?, stated))
        } else {
            None
        };
        Ok(Self {
            settings,
            sources,
            usd_per_eur,
        })
    }
    /// D-206: the trade that converts a price to `code`, where the venues do not give one.
    async fn conversion(&self, code: &str) -> Option<Conversion> {
        let (venue, stated) = self
            .usd_per_eur
            .as_ref()
            .filter(|_| code == venues::CONVERTED)?;
        let (trade, refusal) = match venue.last_trade().await {
            Err(why) => (None, Some(why)),
            Ok(trade) => {
                let bound = TimeDelta::seconds(stated.staleness_seconds);
                let refusal = if !stated.holds(trade.price) {
                    Some("outside_band".into())
                } else if Utc::now() - trade.at >= bound {
                    Some("stale".into())
                } else {
                    None
                };
                (Some(trade), refusal)
            }
        };
        Some(Conversion {
            trade,
            refusal,
            staleness_seconds: stated.staleness_seconds,
        })
    }
    /// One read of every source for every currency, side by side.
    async fn answers(&self) -> BTreeMap<&str, Answers> {
        let reads = self.settings.currencies.iter().map(|(code, stated)| async {
            let conversion = self.conversion(code).await;
            let each = self.sources.iter().map(|source| async {
                let answer = source.read(code, stated.minor_scale, conversion.as_ref());
                (source.name().to_owned(), answer.await)
            });
            let quotes = futures_util::future::join_all(each).await;
            (code.as_str(), Answers { quotes, conversion })
        });
        let answers = futures_util::future::join_all(reads).await;
        answers.into_iter().collect()
    }
    /// LDG-58/60: poll the configured sources for `length` as the engine would, and show each pass. It has no
    /// store: the window is kept in memory and ends with the process.
    pub async fn watch_rates(&self, length: Duration, show: impl Fn(Value)) -> Result<()> {
        ensure!(!self.sources.is_empty(), "rates.sources names no source");
        let cadence = Duration::from_secs(self.settings.cadence_seconds.try_into()?);
        let end = tokio::time::Instant::now() + length;
        let mut passes = tokio::time::interval(cadence);
        let mut windows: BTreeMap<&str, Vec<(Price, DateTime<Utc>)>> = BTreeMap::new();
        let mut held: BTreeMap<&str, DateTime<Utc>> = BTreeMap::new();
        let (mut count, mut accepted, mut lapsed) = (0, 0, 0);
        let mut left_out: BTreeMap<String, BTreeMap<String, u64>> = BTreeMap::new();
        while tokio::time::timeout_at(end, passes.tick()).await.is_ok() {
            count += 1;
            for (code, answers) in self.answers().await {
                let (stated, now) = (&self.settings.currencies[code], Utc::now());
                let quotes = quotes(&answers);
                let result = self.pass(&quotes, now, stated);
                let mut line = shown(code, stated, &answers, &result, now);
                // LDG-59: the time that the last accepted observation had is over before this pass.
                lapsed += u64::from(held.get(code).is_some_and(|until| *until <= now));
                if let Some((_, price, left)) = result.accepted {
                    accepted += 1;
                    let window = windows.entry(code).or_default();
                    window.push((price, now));
                    let length = TimeDelta::seconds(stated.window_seconds);
                    window.retain(|(_, at)| now - at < length);
                    held.insert(code, now + TimeDelta::seconds(left));
                    line["window_median"] = json!(
                        window_rate(window, stated.window_seconds, now)
                            .map(|price| bitcoin(price, stated))
                    );
                }
                for quote in line["quotes"].as_array().into_iter().flatten() {
                    if let (Some(source), Some(why)) =
                        (quote["source"].as_str(), quote["left_out"].as_str())
                    {
                        let reasons = left_out.entry(source.into()).or_default();
                        *reasons.entry(why.into()).or_default() += 1;
                    }
                }
                line["event"] = json!("rate_watch");
                line["at"] = json!(now.to_rfc3339());
                show(line);
            }
        }
        show(
            json!({"event":"rate_watch_ended","passes":count,"accepted":accepted,
            "lapsed_before_a_pass":lapsed,"left_out":left_out}),
        );
        Ok(())
    }
    fn pass<'a>(
        &self,
        quotes: &'a [(String, Option<Quote>)],
        observed_at: DateTime<Utc>,
        stated: &Currency,
    ) -> Pass<'a> {
        let (staleness, band) = (
            self.settings.staleness_seconds,
            self.settings.deviation_band_bps,
        );
        pass(quotes, observed_at, staleness, band, stated.quorum)
    }
    /// OVR-19, PRV-13b: no start with an account whose billing currency has no stated haircut. A
    /// pay-first account converts at its own rate, whose haircut is zero (D-109).
    pub fn covers(&self, dispatcher: &Dispatcher) -> Result<()> {
        for (account, descriptor) in &dispatcher.catalog {
            if !crate::pricing::pay_first(descriptor)
                && let Some(code) = descriptor["currency"].as_str()
            {
                self.settings.covers(account, code)?;
            }
        }
        Ok(())
    }
}

fn quotes(answers: &Answers) -> Vec<(String, Option<Quote>)> {
    let quote = |(name, answer): &(String, Result<Quote, String>)| {
        (name.clone(), answer.as_ref().ok().cloned())
    };
    answers.quotes.iter().map(quote).collect()
}

/// The price of one bitcoin in the currency, rounded down to its minor unit, for a person to read.
fn bitcoin(price: Price, stated: &Currency) -> String {
    let minor = 100_000_000 * i128::from(price.den) / i128::from(price.num);
    let digits = format!("{minor:0>width$}", width = stated.minor_scale as usize + 1);
    let (whole, part) = digits.split_at(digits.len() - stated.minor_scale as usize);
    format!("{whole}.{part}")
}

/// LDG-59/60: what one pass made of each source: its last trade's price and age, and why it was left out.
fn shown(
    code: &str,
    stated: &Currency,
    answers: &Answers,
    result: &Pass<'_>,
    observed_at: DateTime<Utc>,
) -> Value {
    let why = |name: &str| {
        let excluded = result.excluded.iter().find(|(source, _)| *source == name);
        excluded.map(|(_, why)| format!("{why:?}").to_lowercase())
    };
    let age = |at: DateTime<Utc>| (observed_at - at).num_milliseconds();
    let quotes: Vec<_> = answers
        .quotes
        .iter()
        .map(|(name, answer)| match answer {
            Err(reason) => json!({"source":name,"left_out":reason}),
            Ok(quote) => json!({"source":name,"price":bitcoin(quote.price, stated),
                "quoted_at":quote.quoted_at.map(|at| at.to_rfc3339()),
                "age_ms":quote.quoted_at.map(age),
                "left_out":why(name)}),
        })
        .collect();
    let conversion = answers.conversion.as_ref().map(|conversion| {
        json!({"price":conversion.trade.map(|trade| trade.price.to_string()),
            "quoted_at":conversion.trade.map(|trade| trade.at.to_rfc3339()),
            "age_ms":conversion.trade.map(|trade| age(trade.at)),"refused":conversion.refusal})
    });
    json!({"currency":code,"quotes":quotes,"usd_per_eur":conversion,
        "median":result.accepted.map(|(_, price, _)| bitcoin(price, stated))})
}

impl Engine {
    /// LDG-59/61: one pass a cadence. With no source there is no rate, and nothing takes its place.
    pub async fn read_rates(&self, feed: &RateFeed) -> Result<()> {
        let component = self.database.reconciliation_component();
        if feed.sources.is_empty() {
            component.trace(json!({"event":"rate_sources_absent","message":
                "no exchange-rate source is configured: nothing priced in a billed currency is sold"}));
            return std::future::pending().await;
        }
        let codes: Vec<String> = feed.settings.currencies.keys().cloned().collect();
        self.subjects_left(&component, "rates", |id| {
            codes.iter().any(|code| code == id)
        })
        .await?;
        let cadence = feed.settings.cadence_seconds;
        let mut wait = self.rate_schedule(&component, &codes, cadence).await?.1;
        loop {
            tokio::time::sleep(Duration::from_millis(wait)).await;
            let started = Instant::now();
            self.rate_pass(feed, &component, &codes).await?;
            // A pass below the quorum leaves no row, so the cadence runs from this pass's start.
            let spent = u64::try_from(started.elapsed().as_millis())?;
            wait = (cadence as u64 * 1000).saturating_sub(spent);
        }
    }
    async fn rate_schedule(
        &self,
        component: &Component,
        codes: &[String],
        cadence: i64,
    ) -> Result<(chrono::DateTime<chrono::Utc>, u64)> {
        let codes = codes.to_vec();
        let (now, wait) = self
            .transaction(component, move |tx| {
                let codes = codes.clone();
                Box::pin(async move { tx.next_rate_pass(&codes, cadence).await })
            })
            .await?;
        Ok((now, u64::try_from(wait)?))
    }
    async fn rate_pass(
        &self,
        feed: &RateFeed,
        component: &Component,
        codes: &[String],
    ) -> Result<()> {
        self.database.ensure_new_work()?;
        let settings = &feed.settings;
        let answers = feed.answers().await;
        // LDG-59, STO-49: the store's clock dates the observation once the last answer is in, so that a
        // quote given while the pass read is not later than the pass. Each quote's age is taken then,
        // and the row's stamp leaves out that age, so a later instant here makes no price last longer.
        let (observed_at, _) = self
            .rate_schedule(component, codes, settings.cadence_seconds)
            .await?;
        #[cfg(feature = "store-test-hooks")]
        self.test_hold("hold-rate-acceptance", "rates").await?;
        for (code, stated) in &settings.currencies {
            self.database.ensure_new_work()?;
            let answers = &answers[code.as_str()];
            let quotes = quotes(answers);
            let (staleness, band) = (settings.staleness_seconds, settings.deviation_band_bps);
            let accepting = async {
                let (currency, terms, given) = (code.clone(), stated.clone(), quotes.clone());
                let accepted = self
                    .transaction(component, move |tx| {
                        let (currency, terms, given) =
                            (currency.clone(), terms.clone(), given.clone());
                        Box::pin(async move {
                            let result = pass(&given, observed_at, staleness, band, terms.quorum);
                            tx.accept_rate(&currency, &terms, &observed_at, &result)
                                .await
                        })
                    })
                    .await?;
                let result = feed.pass(&quotes, observed_at, stated);
                let pair = |price: Price| json!([price.num, price.den]);
                let shown = shown(code, stated, answers, &result, observed_at);
                component.trace(json!({"event":"rate_pass","currency":code,"accepted":accepted.written,
                "observation":result.accepted.map(|(source, price, _)| json!({"source":source,"price":pair(price)})),
                "staleness_bound_seconds":result.accepted.map(|(_, _, left)| left),
                "window_rate":accepted.verdict.map(pair),"closed_outages":accepted.closed_outages,
                "quotes":shown["quotes"],"usd_per_eur":shown["usd_per_eur"],"median":shown["median"],
                "excluded":result.excluded.iter().map(|(source, why)| json!([source, format!("{why:?}").to_lowercase()]))
                    .collect::<Vec<_>>()}));
                if accepted.written {
                    let (currency, window) = (code.clone(), stated.window_seconds);
                    let pruned = self
                        .transaction(component, move |tx| {
                            let currency = currency.clone();
                            Box::pin(async move { tx.prune_rates(&currency, window).await })
                        })
                        .await?;
                    if pruned > 0 {
                        component.trace(
                            json!({"event":"rate_history_pruned","currency":code,"rows":pruned}),
                        );
                    }
                }
                Ok(((), true))
            };
            self.subject(component, "rates", code, accepting).await?;
        }
        Ok(())
    }
    /// PRV-13e, LDG-33: derive again every date that is half the stated interval old, each machine in
    /// its own transaction, so that no date is ever older than the interval.
    pub async fn rederive_runways(&self, interval: Duration) -> Result<()> {
        self.database.ensure_new_work()?;
        self.test_hold("hold-resolution-sweep", "cancellations")
            .await?;
        let component = self.database.reconciliation_component();
        let oldest = i64::try_from(interval.as_millis() / 2)?;
        let due = self
            .transaction(&component, move |tx| {
                Box::pin(async move { tx.due_runways(oldest, crate::terms::ROBOT).await })
            })
            .await?;
        for (id, tenant) in &due {
            self.database.ensure_new_work()?;
            let (machine, tenant) = (id.clone(), tenant.clone());
            let derivation = self.transaction(&component, move |tx| {
                let (machine, tenant) = (machine.clone(), tenant.clone());
                Box::pin(async move { tx.rederive_runway(&machine, &tenant).await })
            });
            let derivation = async { Ok((derivation.await?, true)) };
            self.subject(&component, "runway", id, derivation).await?;
        }
        self.subjects_left(&component, "runway", |id| {
            due.iter().any(|(machine, _)| machine == id)
        })
        .await
    }
}

/// LDG-61: a member of the source set. A build refuses to start with a source that it does not have. The
/// simulator is in the test builds alone.
#[derive(Debug)]
pub enum Source {
    Venue(Venue),
    #[cfg(feature = "store-test-hooks")]
    Simulator(String),
}

impl Source {
    pub fn configured(name: &str) -> Result<Self> {
        #[cfg(feature = "store-test-hooks")]
        if name.starts_with("simulator-") {
            return Ok(Self::Simulator(name.to_owned()));
        }
        match Venue::named(name) {
            Some(venue) => Ok(Self::Venue(venue?)),
            None => anyhow::bail!("this build has no exchange-rate source named {name}"),
        }
    }
    pub fn name(&self) -> &str {
        match self {
            Self::Venue(venue) => venue.name(),
            #[cfg(feature = "store-test-hooks")]
            Self::Simulator(name) => name,
        }
    }
    /// LDG-59: this source's answer for one currency, or why it has none. Any failure is silence.
    async fn read(
        &self,
        currency: &str,
        minor_scale: i64,
        conversion: Option<&Conversion>,
    ) -> Result<Quote, String> {
        let _ = currency;
        match self {
            // D-206: without a usable conversion no venue has a price, and each says why.
            Self::Venue(venue) => {
                if let Some(why) = conversion.and_then(|c| c.refusal.as_ref()) {
                    return Err(format!("usd_per_eur_{why}"));
                }
                let trade = venue.last_trade().await?;
                let factor = conversion.and_then(|c| Some((c.trade?, c.staleness_seconds)));
                let price = match factor {
                    None => Some(trade.price),
                    Some((factor, _)) => trade.price.times(factor.price),
                };
                let price = price.and_then(|price| price.satoshis(minor_scale));
                Ok(Quote {
                    price: price.ok_or("no_usable_price")?,
                    quoted_at: Some(trade.at),
                    converted: factor.map(|(factor, bound)| (factor.at, bound)),
                })
            }
            #[cfg(feature = "store-test-hooks")]
            Self::Simulator(name) => simulated(name, currency).ok_or("silent".into()),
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
        quoted_at: match answer.get("observed_at") {
            None => Some(chrono::Utc::now()),
            Some(at) => at.as_str().and_then(|at| at.parse().ok()),
        },
        converted: None,
    })
}
