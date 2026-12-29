use super::{State, Transaction, pricing};
use crate::{
    ledger,
    wire::{Error, Reason},
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};

// API-7 step 5d, API-69: one READ COMMITTED statement supplies both selection
// and the purchase tail. Bind the runtime descriptor's channel and currency.
// LDG-40: the caller holds the tenant's lock, so this statement's snapshot is
// taken after it. Its instant orders the purchase and a halt, and dates the check.
const SNAPSHOTS: &str = r"
SELECT c.account, jsonb_build_object(
    'status', s.status,
    'offer', matched.offer,
    'stale', l.read_at IS NULL OR l.read_at < transaction_timestamp() - $3::bigint * interval '1 second',
    'solvency', health.halted,
    'check_stale', health.stale,
    'ledger_valid', (SELECT ledger_valid FROM provisiond.spending_health WHERE singleton),
    'rate', CASE WHEN r.available THEN r.value END,
    'closed_ms', greatest(0, ceil(extract(epoch FROM ch.closed_until-transaction_timestamp())*1000))::bigint,
    'effective_visibility', ceil(COALESCE((
        SELECT max(extract(epoch FROM o.observed_at-o.dispatched_at))
        FROM provisiond.provider_observations o WHERE o.provider_account=c.account
    ), 0)),
    'balance', funds.balance,
    'reserved', funds.reserved
)::text
FROM jsonb_to_recordset($4::text::jsonb) AS c(account text, channel text, currency text)
JOIN provisiond.provider_account_status s ON s.provider_account=c.account
LEFT JOIN provisiond.offer_listings l ON l.provider_account=c.account
LEFT JOIN provisiond.current_rates r ON r.currency=c.currency
LEFT JOIN provisiond.channel_closures ch ON ch.provider_account=c.account AND ch.channel=c.channel
LEFT JOIN LATERAL (
    SELECT o AS offer FROM jsonb_array_elements(l.offers) o WHERE o->'id'=to_jsonb($2::text) LIMIT 1
) matched ON true
CROSS JOIN ({balance}) AS funds(balance, reserved)
CROSS JOIN provisiond.solvency_verdict($5) AS health
WHERE EXISTS (
    SELECT 1 FROM provisiond.tenant_provider_accounts a
    WHERE a.tenant_id=$1 AND a.provider_account=c.account
)";

pub(super) struct CreateOffer {
    pub(super) account: String,
    pub(super) descriptor: Value,
    pub(super) snapshot: Value,
    pub(super) rate: Value,
    pub(super) sellable: bool,
}

impl CreateOffer {
    fn read(
        account: String,
        descriptor: &Value,
        snapshot: Value,
        now: DateTime<Utc>,
    ) -> Result<Self> {
        let descriptor = pricing::with_visibility(
            descriptor,
            snapshot["effective_visibility"].as_i64().unwrap_or(0),
        );
        let offer = &snapshot["offer"];
        let rate = match crate::terms::lnvps_currency(&descriptor) {
            Some("BTC") if pricing::pay_first(&descriptor) => pricing::btc_rate(),
            Some("EUR")
                if pricing::pay_first(&descriptor)
                    && crate::terms::pilot_limit_msat(&descriptor)?.is_some() =>
            {
                crate::terms::fresh_pay_first_rate(offer, &descriptor, now).unwrap_or(Value::Null)
            }
            _ => snapshot["rate"].clone(),
        };
        let sellable =
            !offer.is_null() && crate::terms::sellable_at(offer, &descriptor, now.date_naive());
        Ok(Self {
            account,
            descriptor,
            snapshot,
            rate,
            sellable,
        })
    }

    pub(super) fn offer(&self) -> Option<&Value> {
        self.snapshot.get("offer").filter(|offer| !offer.is_null())
    }

    fn eligible(&self) -> bool {
        self.snapshot["status"] == "healthy"
            && self.snapshot["stale"] == false
            && self.sellable
            && self.descriptor["allow_orders"] == true
            && pricing::has(&self.descriptor, "list_offers")
            && self.offer().is_some_and(|offer| {
                pricing::has(
                    &self.descriptor,
                    pricing::capability(offer["kind"].as_str().unwrap_or("")),
                )
            })
    }

    pub(super) fn available(&self) -> Result<i64> {
        let balance = self.snapshot["balance"].as_i64().context("balance")?;
        let reserved = self.snapshot["reserved"].as_i64().context("commitments")?;
        ensure!(
            balance >= reserved,
            "negative available balance; fail closed"
        );
        Ok(balance - reserved)
    }

    pub(super) fn price(&self, runway: i64) -> Option<pricing::Price> {
        if self.rate.is_null() {
            return None;
        }
        crate::terms::customer_quote_at_runway(self.offer()?, &self.descriptor, &self.rate, runway)
            .ok()
    }
}

impl State {
    pub(super) async fn create_offer(
        &self,
        tx: &mut Transaction,
        tenant: &str,
        request: &Value,
    ) -> Result<CreateOffer> {
        let named = request["provider_account"].as_str();
        let mut accounts = Vec::new();
        for (account, descriptor) in &self.catalog {
            if named.is_none_or(|name| name == account) {
                accounts.push(json!({
                    "account": account, "channel": descriptor["channel"], "currency": descriptor["currency"]
                }));
            }
        }
        let sql = SNAPSHOTS.replace("{balance}", ledger::BALANCE_QUERY);
        let offer = request["offer"].as_str().context("offer")?;
        let rows = tx
            .rows(
                &sql,
                &[
                    &tenant,
                    &offer,
                    &self.p.n("listing_age_seconds"),
                    &json!(accounts).to_string(),
                    &self.p.n("solvency_check_age_seconds"),
                ],
            )
            .await?;
        let now = Utc::now();
        let mut eligible = Vec::new();
        for row in rows {
            let account: String = row.get(0);
            let descriptor = self
                .catalog
                .get(&account)
                .context("configured descriptor")?;
            let snapshot = serde_json::from_str(&row.get::<_, String>(1))?;
            let candidate = CreateOffer::read(account, descriptor, snapshot, now)?;
            if named.is_some() {
                return Ok(candidate);
            }
            if candidate.eligible() {
                eligible.push(candidate);
            }
        }
        if named.is_some() {
            return Err(Error::missing().into());
        }
        select(
            eligible,
            request["runway_seconds"].as_i64().context("runway")?,
        )
    }
}

fn select(eligible: Vec<CreateOffer>, runway: i64) -> Result<CreateOffer> {
    // WIR-9a: selection refusals disclose only the reason.
    let Some(first) = eligible.first() else {
        return Err(Error::conflicting(
            Reason::NoEligibleProviderAccount,
            "no eligible provider account",
            true,
        )
        .into());
    };
    if eligible
        .iter()
        .any(|candidate| candidate.descriptor["kind"] != first.descriptor["kind"])
    {
        return Err(Error::conflict(Reason::AmbiguousOfferIdentifier).into());
    }
    eligible
        .into_iter()
        .map(|candidate| {
            let price = candidate.price(runway).map(|price| price.reserve);
            (price, candidate)
        })
        .min_by(|(a_price, a), (b_price, b)| {
            (a_price.is_none(), a_price, a.account.as_bytes()).cmp(&(
                b_price.is_none(),
                b_price,
                b.account.as_bytes(),
            ))
        })
        .map(|(_, candidate)| candidate)
        .context("eligible provider account")
}
