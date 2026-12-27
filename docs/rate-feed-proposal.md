# Rate-feed proposal (for sign-off; nothing is built)

**Status:** proposal only. No code, configuration or dependency in this repository implements it. The
rules it relies on (the window, the quorum, the outage and its bound) are built against a simulator with
stated parameters and none of the numbers below
([D-130](decisions.md#d-130-the-rate-window-and-time-without-a-rate)).
The owner signs off, amends or rejects it before any ingestion work starts.

## Problem

Customer prices are in satoshis. Providers bill in their own currency, here EUR. The customer
rate window (LDG-58) holds no EUR observation today, so EUR offers are sold only through the
capped internal pilot. That pilot uses the provider's own exchange rate, recorded with the
order and never entering the customer window (OVR-20). A customer EUR sale path needs a BTC/EUR
rate that meets LDG-58 to LDG-61. This page proposes its sources and limits.

## What the specification already fixes

- **LDG-58:** each pass takes the median of an odd number of at least three independent sources.
  Sources may not share a venue, an operator or an upstream feed. The rate in force is the lower
  median of the accepted pass observations inside the window. Each accepting pass stamps its
  window verdict on its observation row: a rate, or null when the window is thin.
- **LDG-59:** every source has a staleness bound, one duration for the deployment. A stale source
  is excluded. A pass below the quorum accepts nothing, and the rate never falls back to a last
  known value. The same bound applies to the window's newest observation, using the bound stamped
  on that observation's own row, and is tested continuously: the instant that observation is older
  than its bound there is no rate, whether or not a pass has run. Fewer than three observations in
  the window, tested at the pass that computes the rate, is also no rate. When the window yields
  no rate, that currency is in a rate outage.
- **LDG-60:** a source outside the deviation band around the median is excluded and counts
  against the quorum. Repeated exclusion is shown to the operator.
- **LDG-61:** the source set is fixed at deployment. No API, tenant input or database write can
  change it.
- **LDG-64:** during an outage, machines keep running, usage is metered in the native currency
  and absorbed by the operator, and nothing is billed later at a different rate.

## Candidate sources

The target is five independent sources: spot BTC/EUR order books, each with its own operator and
matching engine, read through the venue's public, unauthenticated endpoints. At sign-off, each must be
confirmed to share no venue, operator or upstream feed with another source (LDG-58).

The venues were read once by hand on 2026-12-27, about 02:17 UTC on a Sunday, a quiet hour. "Stale" is
the share of the sampled time in which the venue's last trade was more than 120 s old. Depth is the
smaller side of the book within 2% of its middle.

| Venue | Stale | Sample | Depth | Result |
|---|---:|---:|---:|---|
| Kraken | 0% | 2.0 h | EUR 5.4 million | Candidate |
| Coinbase Exchange | 0% | 2.3 h | EUR 3.3 million | Candidate only with written consent, see below |
| Bitvavo | 0% | 1.5 h | EUR 2.7 million | Candidate |
| Bitstamp | 13.5% | 24 h | EUR 2.1 million | Candidate; drops out for minutes in quiet hours |
| Binance | 0% | 1.0 h | EUR 56 thousand | Candidate for the fifth place; a thin book |
| OKX | 17.5% | 3.7 h | EUR 154 thousand | Reserve; whether its European book is its own is not confirmed |
| Bybit EU | 83% | 9.2 h | EUR 5.0 million | Rejected: trades too rarely |
| Bitfinex | 88% | 57 h | EUR 7 thousand | Rejected: trades too rarely and has no depth |
| Gemini | 100% | one read | not read | Rejected: the last trade was 13 days old, at 73,800 against a market near 46,000 |
| One Trading, the former Bitpanda exchange | | one read | | Rejected: the market is closed |

One short sample shows which venues cannot serve. It does not prove the others: a longer measurement
belongs to the build.

**What counts as the quote and its time.** Use the last trade's price with that trade's own time. A
ticker's own time is not enough: Bitstamp's and Gemini's tickers carry the time of the reply, so
Gemini's 13-day-old price looked current. Kraken's ticker carries no time, and its public trades do.

**Terms of use are the open point.** A free, public endpoint is not permission to price sales with it:

- **Coinbase:** its market data terms (2026-08-07) limit use to personal or research purposes. Without
  written consent they forbid an application for other end users, use in an index or a fair-value price,
  and use to determine an amount payable under a financial contract.
- **Bitstamp:** its API page directs companies that use the data commercially to a signed data licence.
- **Kraken:** its European terms forbid automated extraction in general, while its developer pages offer
  a public market data API. Which of the two governs this use is not stated: ask.
- **Bitvavo, Binance:** the terms pages could not be read by a plain request. To be read by a person.

No source is confirmed until its venue permits this use in writing or its terms plainly allow it.

Five gives an odd count, and the quorum still holds with two sources out. If fewer than five
candidates are confirmed, this proposal is amended before sign-off, with a confirmed replacement
or a smaller set whose quorum and tolerance are restated. Aggregators and price
indexes (for example, index APIs that average venues) are excluded: they share upstream feeds
with the venues above, so counting one as a separate source would break independence.

**Reserve route: BTC/USD converted to EUR.** If too few BTC/EUR venues permit this use, a pass can take
BTC/USD prices and convert them with the European Central Bank's euro reference rate. It widens the
choice of venues, and the ECB allows free use when it is named as the source. In one read on
2026-12-27, Gemini's BTC/USD at 49,188 and the reference rate of 1.0695 from 2026-12-24 gave EUR 45,992,
0.04% from Kraken's book. One read on a quiet Sunday shows that it works, not how far it can drift.

It is the reserve and not the first choice for three reasons:

- The reference rate is published once per working day, so over a weekend or a holiday it is days old.
  It needs an age limit of its own, and an extra margin for the euro's movement in between.
- Every converted price would share that one rate. LDG-58 counts sources as independent only without a
  shared upstream feed, so this route needs a specification change first.
- It does not settle the terms of use: a venue's terms cover its BTC/USD data as well.

A first pilot does not wait for this. Offers priced in BTC need no rate, and the capped internal pilot
uses the provider's own rate (OVR-20).

## Proposed limits

| Setting | Proposal | Reason |
|---|---|---|
| Poll interval | 60 s per source, all sources in the same pass | Matches the engine's periodic passes; well inside public rate limits |
| Staleness bound per source | 120 s from the time of the venue's last trade | A source is excluded once the venue timestamp is older than 120 s, so a venue whose timestamps stop advancing drops out |
| Quorum per pass | 3 of 5 live, in-band sources | LDG-58's minimum; tolerates two outages |
| Deviation band | 2% from the pass median | Wider than normal cross-venue spread, narrow enough to drop a broken or manipulated book |
| Window length | 15 min | At the proposed cadence a full window spans about 15 passes; while most accepted observations are sound, the lower median stays within their range |
| Outage start | At time `t`, consider only rows with `accepted_at ≤ t`. An outage starts when no applicable row exists (including at startup), the newest applicable observation by `observed_at` is older than its own stamped bound (120 s here), or the applicable row with the greatest `acceptance_order` has a null (thin) verdict | LDG-58 and LDG-59. Freshness is tested continuously. How long an outage may last stays each account's `max_rate_outage_seconds` (LDG-64), unchanged |
| Outage end | At the first `accepted_at` during the outage when the applicable row with the greatest `acceptance_order` has a non-null verdict and the newest applicable observation by `observed_at` is within its own stamped bound. The same `accepted_at ≤ t` rule applies, including all rows with that timestamp | LDG-58 and LDG-59. Acceptance leaves an observation's age unchanged |

All of these are deployment configuration, read at startup and never changed at runtime
(LDG-61, OVR-19).

## Failure behaviour

- **One or two sources stale, failing or out of band:** each is excluded with a recorded reason.
  An exclusion repeated over five passes in a row is raised to the operator (LDG-60). LDG-58
  needs an odd count, so each pass narrows its sources by one fixed rule:
  1. Exclude stale and failing sources and record why. If fewer than three eligible sources
     remain, the pass accepts nothing.
  2. Form an odd-sized candidate set from the eligible sources: if their count is even,
     temporarily leave out the one latest in the deployment's fixed source order.
  3. Take the candidate set's median. Test every eligible source against it, including one left
     out in step 2. Exclude every source more than the deviation band from that median, record
     each as a band exclusion, and if any was excluded, return to step 1 with the sources that
     remain.
  4. Once no eligible source is outside the band, accept the candidate set's median: an odd
     count of at least three, every eligible source within the band of the accepted median.

  Each return to step 1 removes at least one source, so a pass always ends. A source left out
  only to make the count odd is recorded as a parity adjustment. A parity adjustment alone is
  not an exclusion under LDG-60 and does not count towards repeated-exclusion alerts; a band
  exclusion always does.
- **Fewer than three remain:** the pass accepts nothing. The rate in force holds only while the
  window still yields one: the newest accepted observation must still be inside its stamped
  120 s bound. Nothing halts yet.
- **The window yields no rate:** EUR enters a rate outage under LDG-64 at the start boundary in
  the table above. Older accepted observations still inside the 15-minute window do not delay
  it, and no pass needs to run for it to start. It ends only at the end boundary in the same
  table. New EUR sales are refused, existing machines keep running, and their native cost is an
  operator deficiency. Nothing falls back to an older rate.
- **All sources agree on a wrong price** (a common upstream error): this is outside what a median
  can catch. The pilot's per-invoice and window ceilings stay as the backstop, and the operator
  can pull the stop lever.
- **Source set changes** (a venue closes or fails independence): a new release with a new fixed
  set, never a runtime edit.

## Running cost

- **Fees:** the endpoints are free at this poll rate. A commercial data licence may cost money; no
  price is known yet.
- **Traffic:** five HTTPS requests a minute, about 7,200 a day, a few kilobytes each: under
  100 MB a month.
- **Compute and storage:** one pass a minute in the existing engine. One STO-49 observation row
  per accepted pass is about 525,600 rows a year, plus per-source exclusion records.
- **Operator time:** reviewing repeated-exclusion alerts, and a release when a venue changes its
  endpoint or closes. Estimate a few hours a quarter.

## Out of scope here

The build itself: fetching, parsing, recording, exclusion alerts, the customer EUR sale path,
and the tests that would prove LDG-58 to LDG-61 and LDG-64. Each needs its own milestone after
sign-off.
