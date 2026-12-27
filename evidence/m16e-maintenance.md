# Maintenance after the periodic meter, the rate window and the credential boundary

Stage served is M16e of P1, after its first three parts. The choice is in
[D-132](../docs/decisions.md#d-132-a-charge-never-passes-an-unwritten-reading).

The [current recording](runs/real-provider-purchase/manifest.json) repeats every scenario of this page. The
manifest in commit `76c0994` records 66 passing scenarios on clean commit
`ba974cc1ee5697792a1d6748a1f75f672f56be21`: the same 66 as the previous recording, repeated because
product code changed. The run started at `2026-12-26T18:37:23Z` and finished at `2026-12-26T19:15:09Z` with
PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`99060fe6a94d9a6f038fe9050c87c9be288786cb71967ede1f2abaff27e391d6`. The previous recording is in commit
`8214b97`. No item's state changes.

## A charge past the reading that stopped the meter

`w6_gone_observation` holds the write of a reading that shows a machine gone while ticks run, then compares
the last debit with the recorded stop (LDG-38, LDG-74).

| Code under test | Result |
|---|---|
| Without the hold on charges | expected negative demonstration: a delete's machine is debited past its stop |
| Without the hold for the account sweep's direct read | expected negative demonstration: a debit ends 3.4 seconds after the stop |
| With the old instant of an account's termination | expected negative demonstration: a debit ends after the stop |
| The finished code | pass for a delete, a delete whose engine is killed, the account sweep and a terminated account |

The case is not in the catalog: LDG-38 and LDG-74 stay `implemented` in the
[conformance map](../docs/conformance-map.md).

## Two postings of one subject in one outage

`test_two_postings_of_one_subject_open_one_outage` now starts the outage before the delete is sent. In the
old order a tick no longer reaches into the outage, and the test passed with a defect planted in the exit
that ignores an open outage row. In the new order that defect fails it.
