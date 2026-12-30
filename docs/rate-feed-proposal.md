# Rate feed

The rate for customer sales comes from the public last BTC/EUR trades of several trading venues, and for an account billed in USD from [those and one EUR/USD trade](#dollars). The adapters are built
([D-162](decisions.md#d-162-the-exchange-rate-comes-from-the-last-trades-of-named-venues)). The rules for the median, the window, a stale price and
an outage are those of [D-130](decisions.md#d-130-the-rate-window-and-time-without-a-rate). A deployment
names its venues in its parameters file, and no venue is on until it does.

Kraken, Bitvavo and Binance are the default sources, and their terms of use are accepted for this deployment. A free, public
endpoint is not permission by itself: a venue added to the set needs its terms settled first.

**Open before go-live:** a run of `engine --watch-rates` for a few hours with the configuration that will be used
([runbook](runbook.md#watch-the-sources-before-go-live)).

## Venues

| Name | State | Terms and independence |
|---|---|---|
| `kraken` | Default set | Accepted |
| `bitvavo` | Default set | Accepted |
| `binance` | Default set. A thin book: EUR 56 thousand within 2% of the middle on 2026-12-27. | Accepted |
| `bitstamp` | Built, not in the default set | Commercial use needs a signed data licence first |
| `okx` | Built, not in the default set | Whether its European book is its own is not confirmed. LDG-58 counts only independent sources. |

Coinbase is not built: its market data terms of 2026-08-07 forbid this use without written consent. Bybit EU, Bitfinex and
Gemini trade BTC/EUR too rarely, and One Trading's market is closed. Price indexes average the venues above, so
none is an independent source.

## A quote

- **The last trade's price with that trade's own time.** A ticker is not used: some carry the time of the reply, so an
  old price looks current. A reply without a trade time, or with one more than 2 seconds ahead, is no quote. The pass
  then leaves out any trade that is later than its own reading (LDG-59).
- **The price is decimal text** and is converted exactly. A price of zero, a sign, an exponent, more than seven digits
  before the point or five after it, or another pair is no quote.
- **The request** goes over HTTPS with a verified certificate to a host fixed in the code. It carries no credential
  and no name. A redirect is refused, a reply may have 64 KiB, and each venue has 5 seconds. All are read side by side, after the EUR/USD trade where one is needed.
- **A venue that asks for a pause gets it.** After a `429`, or a refusal with `Retry-After`, it is not asked again for that time,
  at least 60 seconds and at most a day.
- **Bitstamp is asked for its last minute of trades,** because its next longer list is of an hour. A minute without a trade is
  no quote. In a quiet hour it therefore drops out sooner than the staleness bound says.

## Dollars

The three venues have no BTC/USD market of use: Bitvavo has none, and Binance's last trade was 22 minutes old on 2026-12-30. So a venue's price in USD is its last BTC/EUR trade times the last
EUR/USD trade at Kraken, exactly, and rounded down after the fifth decimal place, which never undercharges
([D-206](decisions.md#d-206-an-account-billed-in-usd-and-a-dollar-price-that-three-venues-share)).

**The three prices are then not independent in one part: they share that one trade.** The median cannot see an error in it. The limit is `usd_per_eur`: a `reference` that the operator states
and a band around it. A trade outside the band gives no price at any venue, and sales stop. **An error inside the band goes through:** with 500 bps, every price can be wrong by 5%.

- **The reference** is the EUR/USD price of the day on which it is set. EUR/USD moves some percent in a month, so look at it once a month.
- **The band** is the most that you accept to lose on a wrong trade, and at least what the pair moves between two of these looks.
- **The staleness bound** has its own value, because this pair trades apart from bitcoin. Take the longest gap between two trades in a quiet night of a weekend, and add the time between passes for each pass that may fail.
  51,000 of Kraken's public trades between 24 and 28 December 2026, a holiday and a weekend, had no gap over 45 seconds between them, so 300 seconds leave room for four passes. `engine --watch-rates` over a weekend shows the age at each pass.
- **A price lasts** until the first of its two trades is too old.

## Example configuration

For an account billed in USD. For one billed in EUR, state `EUR` in place of `USD` and leave `usd_per_eur` out.

```json
"rates": {"sources": ["kraken", "bitvavo", "binance"],
          "cadence_seconds": 60, "staleness_seconds": 120, "deviation_band_bps": 200,
          "usd_per_eur": {"reference": "1.06", "band_bps": 500, "staleness_seconds": 300},
          "currencies": {"USD": {"window_seconds": 900, "quorum": 3, "minor_scale": 2, "haircut_bps": 100}}}
```

The haircut of 1% is an example and not a recommendation.

The [cluster package](kubernetes.md) states `"staleness_seconds": 300` and the rest as here: measured on the live venues, 120 lost the rate 14 times and 300 never.

| Setting | Reason |
|---|---|
| A pass every 60 seconds | Three requests a minute, and a fourth for USD, far below the public limits |
| 120 seconds of staleness | Drops a venue whose trades stop. It leaves little room: with a last trade 40 seconds old, an accepted price lasts 80 seconds, so one failed pass already ends the rate until the next good one. |
| A band of 2% | Wider than the usual spread between venues, and narrow enough to drop a broken book |
| A window of 15 minutes | About 15 passes. The rate is their lower median, so one bad pass does not move it, and a real move is followed within about 8 minutes. |

**With three sources, one failure stops new sales until it returns.** The quorum is three, so no pass is accepted while one
venue is silent, stale or outside the band. Running machines keep running and **are not charged** for that time (LDG-64), and an
outage that reaches `max_rate_outage_seconds` cancels them. **Five sources tolerate two failures.** The number of sources must be odd.

## What it does not catch

- **All venues wrong together.** A median cannot see it. The order budgets and the stop lever are the limit.
- **The price of bitcoin between a charge and its conversion.** Each increment is charged at the rate of its own time, so a
  customer pays the provider's price plus margin and haircut. The provider's bill is due later, in its own currency. If bitcoin falls by 10% before
  the satoshis are converted, 10% of their value is lost. Convert often, or set the haircut for it.
