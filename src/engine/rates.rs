//! LDG-58/61, OVR-17: the periodic rate pass and the runway dates that follow the rate. `ledger::rates`
//! holds the arithmetic and `ledger::observations` the writes; this module reads the sources between
//! them.
use super::*;
use crate::ledger::rates::{Price, Quote, Settings, pass};

/// LDG-61: the stated settings and the source set, both fixed when the process starts.
pub struct RateFeed {
    settings: Settings,
    sources: Vec<Source>,
}

impl RateFeed {
    pub fn new(settings: Settings) -> Result<Self> {
        let sources = settings
            .sources()
            .iter()
            .map(|name| Source::configured(name))
            .collect::<Result<_>>()?;
        Ok(Self { settings, sources })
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
        let reads = feed.sources.iter().flat_map(|source| {
            codes.iter().map(move |code| async move {
                (code, source.name().to_owned(), source.read(code).await)
            })
        });
        let answers: Vec<(&String, String, Option<Quote>)> =
            futures_util::future::join_all(reads).await;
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
            let quotes: Vec<(String, Option<Quote>)> = answers
                .iter()
                .filter(|(currency, ..)| *currency == code)
                .map(|(_, name, quote)| (name.clone(), quote.clone()))
                .collect();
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
                let result = pass(&quotes, observed_at, staleness, band, stated.quorum);
                let shown = |price: Price| json!([price.num, price.den]);
                component.trace(json!({"event":"rate_pass","currency":code,"accepted":accepted.written,
                "observation":result.accepted.map(|(source, price, _)| json!({"source":source,"price":shown(price)})),
                "staleness_bound_seconds":result.accepted.map(|(_, _, left)| left),
                "window_rate":accepted.verdict.map(shown),"closed_outages":accepted.closed_outages,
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
                Box::pin(async move { tx.due_runways(oldest).await })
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
        anyhow::bail!("this build has no exchange-rate source named {name}")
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
        quoted_at: match answer.get("observed_at") {
            None => Some(chrono::Utc::now()),
            Some(at) => at.as_str().and_then(|at| at.parse().ok()),
        },
    })
}
