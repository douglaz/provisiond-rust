//! OPS-51, STO-60, PRV-41/50 (pvr-e0vd, D-94): the offer-listing refresh pass.
//!
//! OPS-51: "A refresh pass MUST read every account declaring `list_offers` at least once per
//! stated offer-listing refresh interval, except while that credential is subject to the
//! authentication stop." STO-60: "`read_at` is the dispatch instant of the successful driver List
//! offers call. Every successful driver List offers read MUST publish its complete result to the
//! account's row, replacing an existing row only when the incoming `read_at` is later. A failed
//! read MUST leave the row unchanged. The read's caller publishes the result, outside the driver
//! read".
use super::credentials::ReadTiming;
use super::dispatch::Dispatcher;
use super::*;
use crate::pricing;
use std::time::SystemTime;

/// OVR-19's "Offer-listing refresh interval" (OPS-51), stated by the profile beside the listing
/// age: a finite, positive duration shorter than the offer-listing age.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ListingRefresh {
    interval: Duration,
}
impl ListingRefresh {
    /// The engine reads the local profile (`PROVISIOND_LOCAL_PARAMETERS`), validated as the API
    /// validates it (`local::Parameters::new`), so a profile that states no interval, or one that
    /// breaks a bound, refuses startup before the engine takes its lock.
    pub fn from_profile() -> Result<Self> {
        Self::from_parameters(&crate::local::Parameters::load()?)
    }
    pub(in crate::engine) fn from_parameters(p: &crate::local::Parameters) -> Result<Self> {
        let seconds = p.n("listing_refresh_seconds");
        ensure!(
            seconds > 0 && seconds < p.n("listing_age_seconds"),
            "missing or invalid parameter listing_refresh_seconds"
        );
        Self::new(Duration::from_secs(seconds as u64))
    }
    /// A stated interval; positive.
    pub fn new(interval: Duration) -> Result<Self> {
        ensure!(
            !interval.is_zero(),
            "offer-listing refresh interval must be positive"
        );
        Ok(Self { interval })
    }
    pub fn interval(&self) -> Duration {
        self.interval
    }
    /// How long after one read of an account was dispatched the next is due: half the stated
    /// interval. A successful read every half interval keeps the gap between two published
    /// `read_at` values within the interval with room for the pass's own delays, and with one
    /// failed read in between (STO-60 leaves the row unchanged) the gap is still one interval.
    pub fn period(&self) -> Duration {
        self.interval / 2
    }
}

/// When each listing account is next due. Pure: the pass supplies the clock.
#[derive(Debug)]
pub struct ListingSchedule {
    interval: Duration,
    period: Duration,
    started: bool,
    // None: not due again within the monotonic clock's range (a period beyond it).
    next: BTreeMap<String, Option<Instant>>,
}
impl ListingSchedule {
    pub fn new(refresh: ListingRefresh) -> Self {
        Self {
            interval: refresh.interval(),
            period: refresh.period(),
            started: false,
            next: BTreeMap::new(),
        }
    }
    pub fn started(&self) -> bool {
        self.started
    }
    /// The first pass after the engine starts. An account with no stored listing, or whose
    /// stored `read_at` is a period or more old, is due at once; one read less than a period ago
    /// (by an earlier engine process) is due a period after that read. `stored` gives each
    /// listing account's stored listing age at `now`, negative for a `read_at` in the future.
    pub fn start(&mut self, now: Instant, stored: &[(String, Option<chrono::Duration>)]) {
        for (account, age) in stored {
            let due = match age {
                None => Some(now),
                Some(age) => match (chrono::Duration::from_std(self.period).ok(), age) {
                    (Some(period), age) if *age >= period => Some(now),
                    (Some(period), age) => (period - *age)
                        .to_std()
                        .ok()
                        .and_then(|wait| now.checked_add(wait)),
                    (None, _) => None,
                },
            };
            self.next.insert(account.clone(), due);
        }
        self.started = true;
    }
    /// The accounts due at `now`, in account order.
    pub fn due(&self, now: Instant) -> Vec<String> {
        self.next
            .iter()
            .filter(|(_, due)| due.is_some_and(|due| due <= now))
            .map(|(account, _)| account.clone())
            .collect()
    }
    /// A read (successful, failed or skipped for the authentication stop) was dispatched or
    /// decided at `at`: the account is due again a period later.
    pub fn attempted(&mut self, account: &str, at: Instant) {
        self.next
            .insert(account.to_owned(), at.checked_add(self.period));
    }
    /// How long the pass may sleep from `now`: until the earliest due account, at most a second.
    pub fn wait(&self, now: Instant) -> Duration {
        self.next
            .values()
            .flatten()
            .map(|due| due.saturating_duration_since(now))
            .min()
            .unwrap_or(Duration::MAX)
            .min(Duration::from_secs(1))
    }
}

fn unix_seconds(t: SystemTime) -> f64 {
    t.duration_since(std::time::UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

impl Engine {
    /// One tick of the refresh pass: on its first tick it reads the stored listing ages, then
    /// reads every due listing account one after another. Each account's read is licensed by a
    /// generation-checked read transaction (OPS-50) that also reads the account's durable
    /// credential status (PRV-41); the driver call runs with no transaction and no checkout held
    /// (STO-55); a successful read is published in its own generation-checked transaction.
    pub async fn refresh_listings(
        &self,
        d: &Dispatcher,
        schedule: &mut ListingSchedule,
    ) -> Result<()> {
        // A tick with no account due touches nothing: no store, no provider, no lock observation.
        if schedule.started() && schedule.due(Instant::now()).is_empty() {
            return Ok(());
        }
        self.database.ensure_new_work()?;
        // STO-55: this periodic component checks out from the write checkout set aside for it
        // (entry::ENGINE_PERIODIC), one transaction at a time.
        let component = self.database.periodic_component();
        let accounts: Vec<String> = d
            .catalog
            .iter()
            .filter(|(_, descriptor)| pricing::has(descriptor, "list_offers"))
            .map(|(account, _)| account.clone())
            .collect();
        if !schedule.started() {
            let stored = self
                .transaction(&component, |tx| {
                    Box::pin(async move {
                        let rows = tx.rows("SELECT COALESCE(jsonb_object_agg(provider_account,extract(epoch FROM read_at)),'{}'::jsonb)::text FROM provisiond.offer_listings", &[]).await?;
                        Ok(serde_json::from_str::<Value>(&rows[0].get::<_, String>(0))?)
                    })
                })
                .await?;
            let now = Instant::now();
            let wall = unix_seconds(SystemTime::now());
            let ages: Vec<(String, Option<chrono::Duration>)> = accounts
                .iter()
                .map(|account| {
                    let age = stored[account].as_f64().map(|read_at| {
                        chrono::Duration::microseconds(((wall - read_at) * 1e6) as i64)
                    });
                    (account.clone(), age)
                })
                .collect();
            schedule.start(now, &ages);
            // An account that left the configuration has no pass that could end its episode.
            self.subjects_left(&component, "offers", |id| accounts.iter().any(|a| a == id))
                .await?;
            self.subjects_left(&component, "account", |id| d.catalog.contains_key(id))
                .await?;
            component.trace(json!({"event":"offer_listing_refresh_started","accounts":accounts,
                "interval_ms":schedule.interval.as_millis() as u64,"period_ms":schedule.period.as_millis() as u64,
                "due_now":schedule.due(now)}));
        }
        for account in schedule.due(Instant::now()) {
            self.database.ensure_new_work()?;
            let Some(descriptor) = d.catalog.get(&account) else {
                schedule.attempted(&account, Instant::now());
                continue;
            };
            let refresh = self.refresh_account(&component, d, &account, descriptor);
            let at = self
                .subject(&component, "offers", &account, refresh)
                .await?;
            schedule.attempted(&account, at.unwrap_or_else(Instant::now));
        }
        Ok(())
    }
    /// One account: the stop check, the driver read and the publication. Returns the instant
    /// the read was dispatched, or decided against for the authentication stop, and whether the
    /// account's listing is now as it should be.
    async fn refresh_account(
        &self,
        component: &Component,
        d: &Dispatcher,
        account: &str,
        descriptor: &Value,
    ) -> Result<(Instant, bool)> {
        // PRV-41: the credential stop and the committed status row come before the read. A
        // terminated account (write-once, 05-persistence.md) is not read either. No transaction or
        // checkout is held across the call (the component's external permit refuses one).
        let (result, dispatched) = self
            .credential_read_at(
                component,
                d,
                descriptor,
                "/offers",
                &json!({"account":account}),
                ReadTiming::default(),
            )
            .await?;
        // STO-60: `read_at` is the dispatch instant of the call; a read never sent has none.
        let Some((dispatched, read_at)) = dispatched.filter(
            |_| !matches!(&result, Err(error) if crate::engine::provider::was_not_sent(error)),
        ) else {
            let stopped = matches!(&result, Err(error) if error.0["kind"] == "authentication");
            component.trace(
                json!({"event":"offer_listing_read_skipped","provider_account":account,
                "status":if stopped {"credentials_rejected"} else {"terminated"},
                "scheduled_retry":false}),
            );
            return Ok((Instant::now(), !stopped));
        };
        let offers = match result {
            Ok(offers) if offers.is_array() => offers,
            Ok(_) => {
                component.trace(
                    json!({"event":"offer_listing_read_failed","provider_account":account,
                    "kind":"invalid_reply","row_unchanged":true}),
                );
                return Ok((dispatched, false));
            }
            Err(error) => {
                component.trace(
                    json!({"event":"offer_listing_read_failed","provider_account":account,
                    "kind":error.0["kind"],"retryable":error.0["retryable"],"row_unchanged":true}),
                );
                // The provider repeats what it sent: the operator hears of it, once.
                if crate::engine::provider::was_unreadable(&error) {
                    return Err(error.into());
                }
                return Ok((dispatched, false));
            }
        };
        let stamp = read_at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true);
        let count = offers.as_array().map_or(0, Vec::len);
        let body = offers.to_string();
        let owned = account.to_owned();
        let published = self
            .transaction(component, move |tx| {
                let (account, stamp, body) = (owned.clone(), stamp.clone(), body.clone());
                Box::pin(async move {
                    Ok(!tx.rows("INSERT INTO provisiond.offer_listings(provider_account,offers,read_at) VALUES($1,$2::text::jsonb,$3::text::timestamptz) ON CONFLICT(provider_account) DO UPDATE SET offers=EXCLUDED.offers,read_at=EXCLUDED.read_at WHERE provisiond.offer_listings.read_at<EXCLUDED.read_at RETURNING provider_account /* OPS-51 offer-listing publication */", &[&account,&body,&stamp]).await?.is_empty())
                })
            })
            .await?;
        component.trace(json!({"event":if published {"offer_listing_published"} else {"offer_listing_not_replaced"},
            "provider_account":account,"read_at":read_at.to_rfc3339_opts(chrono::SecondsFormat::Micros, true),"offers":count}));
        Ok((dispatched, true))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn refresh(seconds: u64) -> ListingRefresh {
        ListingRefresh::new(Duration::from_secs(seconds)).expect("interval")
    }

    /// OPS-51 (pvr-e0vd): the setting comes from the profile and is validated with it.
    #[test]
    fn the_interval_is_the_profiles_and_a_read_is_due_every_half_interval() {
        let mut profile = serde_json::json!({});
        for (key, value) in [
            ("activation_sats", 100),
            ("deposit_seconds", 3600),
            ("finality_seconds", 600),
            ("tenant_seconds", 10800),
            ("pending_limit", 64),
            ("admission_delay_ms", 50),
            ("admission_validity_seconds", 60),
            ("admission_capacity", 256),
            ("source_concurrency", 2),
            ("rate_interval_ms", 1000),
            ("read_limit", 1000),
            ("write_limit", 1000),
            ("created_limit", 100),
            ("destroyed_limit", 100),
            ("operator_resolution_limit", 100),
            ("operator_retry_limit", 100),
            ("operator_keep_limit", 100),
            ("operator_account_status_limit", 100),
            ("operator_billing_limit", 100),
            ("spend_limit", 1000000),
            ("ceiling_seconds", 3600),
            ("retention_seconds", 86400),
            ("receipt_seconds", 86400),
            ("listing_age_seconds", 3600),
            ("listing_refresh_seconds", 1800),
            ("solvency_check_age_seconds", 60),
            ("lightning_floor_sats", 1),
            ("onchain_floor_sats", 20),
            ("confirmation_depth", 2),
        ] {
            profile[key] = json!(value);
        }
        let p = crate::local::Parameters::new(profile).expect("profile");
        let r = ListingRefresh::from_parameters(&p).expect("interval");
        assert_eq!(r.interval(), Duration::from_secs(1800));
        assert_eq!(r.period(), Duration::from_secs(900));
        assert_eq!(refresh(1).period(), Duration::from_millis(500));
        assert!(ListingRefresh::new(Duration::ZERO).is_err());
    }

    /// OPS-51 (pvr-e0vd): the first pass reads at once an account with no listing or one a
    /// period old, and defers one read less than a period ago until a period after that read.
    #[test]
    fn the_first_pass_follows_the_stored_listing() {
        let now = Instant::now();
        let mut s = ListingSchedule::new(refresh(20));
        assert!(!s.started());
        s.start(
            now,
            &[
                ("absent".into(), None),
                ("old".into(), Some(chrono::Duration::seconds(10))),
                ("older".into(), Some(chrono::Duration::seconds(3600))),
                ("recent".into(), Some(chrono::Duration::seconds(4))),
                ("future".into(), Some(chrono::Duration::seconds(-5))),
            ],
        );
        assert!(s.started());
        assert_eq!(s.due(now), ["absent", "old", "older"]);
        // Recent: six seconds left of its ten-second period; a read_at five seconds ahead: fifteen.
        assert_eq!(s.wait(now), Duration::ZERO);
        for account in ["absent", "old", "older"] {
            s.attempted(account, now);
        }
        assert_eq!(s.wait(now), Duration::from_secs(1));
        assert!(s.due(now + Duration::from_millis(5999)).is_empty());
        assert_eq!(s.due(now + Duration::from_secs(6)), ["recent"]);
        assert_eq!(
            s.due(now + Duration::from_secs(10)),
            ["absent", "old", "older", "recent"]
        );
        assert_eq!(
            s.due(now + Duration::from_secs(15)),
            ["absent", "future", "old", "older", "recent"]
        );
    }

    /// OPS-51 (pvr-e0vd): every attempt, successful, failed or skipped, makes the account due a
    /// period after it was dispatched; the pass sleeps until the earliest due account, at most a
    /// second; a period beyond the clock's range is never due.
    #[test]
    fn each_attempt_is_followed_by_the_next_a_period_later() {
        let now = Instant::now();
        let mut s = ListingSchedule::new(refresh(4));
        s.start(now, &[("a".into(), None), ("b".into(), None)]);
        assert_eq!(s.due(now), ["a", "b"]);
        s.attempted("a", now);
        s.attempted("b", now + Duration::from_millis(300));
        assert_eq!(s.wait(now), Duration::from_secs(1));
        assert_eq!(
            s.wait(now + Duration::from_millis(1500)),
            Duration::from_millis(500)
        );
        assert_eq!(s.due(now + Duration::from_secs(2)), ["a"]);
        assert_eq!(s.due(now + Duration::from_millis(2300)), ["a", "b"]);
        assert_eq!(s.wait(now + Duration::from_secs(3)), Duration::ZERO);
        let mut never = ListingSchedule::new(ListingRefresh {
            interval: Duration::MAX,
        });
        never.start(now, &[("a".into(), Some(chrono::Duration::seconds(1)))]);
        never.attempted("a", now);
        assert!(never.due(now + Duration::from_secs(1 << 40)).is_empty());
        assert_eq!(never.wait(now), Duration::from_secs(1));
    }
}
