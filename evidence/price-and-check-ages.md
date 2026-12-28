# The age of a price, the start of every outage, and the age of the solvency check

The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/e26e3106375662dbfdf58d01515249eb7cb25639/10-conformance-checklist.md).
The choices are in
[D-139](../docs/decisions.md#d-139-ages-of-a-price-and-of-the-solvency-check-and-the-start-of-every-outage).

The [current recording](runs/m16d-batch5/manifest.json) repeats every scenario of this page. The
manifest in commit `86f52f1` binds 73 passing scenarios to clean commit
`9c11570fa86ea1c8d485de3f9aa6fefc4160ff23`: the 72 of the previous recording, repeated
because product code changed, and the pay-first case that CNF-184 names. The run started at `2026-12-28T03:11:25Z`
and finished at `2026-12-28T04:21:28Z` with PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`aa6c54de82ba0814024256bec5ce5248095669d20d5155f695b7451ff0d270f6`. The previous recording is
in commit `c883740`.

CNF-139 and CNF-390 are new as whole items. CNF-184 is new as a partial one. None of the three is among
the 204 items of [open items](../docs/open-items.md).

**No real exchange-rate source exists.** The quotes come from the simulator, which dates each one as the
case asks. The outages in the checklist last for hours, so `w6_rate_replay` and `w6_outage_worker` write
the stamped rows and the marks with chosen times. The engine's own meter, sweep, worker and pass read them.

## CNF-139

The checklist uses a bound of 120 seconds. The case uses one of 60 seconds, with quotes 0, 30 and 10
seconds old at the read.

| Clause | Witness |
|---|---|
| Every source removed for longer than the bound: no rate, and no fallback | `w6_rate_passes`: 60 seconds after the last quote a create is refused `rate_unavailable` |
| The row carries the bound less the age of its oldest counted quote | The stored bound equals the oldest counted quote's time plus 60 seconds, less `observed_at`, in whole seconds rounded down |
| A create is priced before that instant, and at it there is no rate | A create is admitted before it. The rate is present a millisecond before the instant and absent at it. |
| The outage starts there | Both machines' rows, their deadlines and the alarm give that instant |
| Outliers do not count | Two more sources, 45 seconds old and outside the band, are excluded and shorten nothing |
| A quote with no time, one dated after the read, and one as old as the bound | With three sources and a quorum of three, each is excluded as `stale` and the pass accepts nothing |

## CNF-184

This item stays partial. The last four rows say what is not shown.

| Clause | Witness |
|---|---|
| The window is never billed, and the native cost is the operator's | `w6_rate_replay`: each posting's charge and outage row, compared with the prices written from the checklist |
| The bound reaches a machine with no record | `w6_outage_worker`, `bound_live` |
| The maximum is lowered during an outage | `w6_outage_worker`, `lowered`: cancelled after the restart. `w6_rate_replay`: the deadline follows the setting. |
| The cap is per outage | `w6_outage_grace`: four machines get a new bound from a second outage |
| No start in history: the four deadlines and the alarm before any posting | `w6_rate_replay`, `no_history`, at the checklist's times: 16:00, 16:30, 17:00 and 15:00. The alarm's `started_at` is null. |
| Two postings, a thin observation and a restart move no deadline | The same history. A, B and C get rows from 10:00, 10:30 and 11:00, and D gets none. |
| The canceller enqueues each machine at its own deadline, and the worker uses the same instant | `w6_outage_worker`: `forgotten_mark` and `forgotten_row` are cancelled at the bound. `forgotten_early` is not enqueued before its own deadline, and `forgotten` waits until it. |
| A pay-first machine: null deadline, nothing enqueued, a queued cancellation still defers | `test_internal_pilot_eur_keep_retains_runway`, past the bound, with and without history |
| An `invoiced_later` machine is cancelled at the deadline | `w6_outage_worker`, in a run of its own |
| The maximum is raised while a `rate_outage_bound` attempt is queued | **Missing.** The worker reads the same deadline whatever the reason of the attempt. |
| A stopped machine is reported running again | **Missing.** No code path reports a machine stopped and running again. |
| An extension of a pay-first machine is refused `rate_unavailable` | **Missing.** It is refused `unsupported` before any gate (D-128). |
| The pay-first meter stops at its paid expiry in the same outage | **Missing** in this trace |

## CNF-390

| Clause | Witness |
|---|---|
| Inside the greatest age a deposit mints, and a create and an extension are admitted, with one balance unreadable | `test_an_old_check_stops_new_sales_and_nothing_else`, `covered` |
| Older: each is refused `503` `halted`, `solvency_check_stale`, retryable, with a pacing, and commits nothing | `old`: four tables have the same number of rows before and after |
| No halt; the deposit read keeps `gate: null`; the invoice stays, is paid and is credited; the meter posts; reads answer; a delete completes | The same case, while the three requests are refused |
| A check on a balance that an earlier check used does not move the time | Three whole sweeps while the program that reads the balances is stopped |
| A check held after its first read counts from before it | The second read takes 1.3 seconds and the greatest age is one second. The time advances twice, is always older than 1.3 seconds, and the requests stay refused. |
| A check inside the greatest age: the same keys succeed | `old`, sent again |
| A store with no counted check | `none`: refused, then admitted with the same keys |
| An incomplete check keeps sales open | One account undeclared and one currency without a rate, for longer than the greatest age: the time advances and all three requests are admitted |
| A halt committed after the create's snapshot does not refuse it, and the next check runs with its commitment open | `test_one_snapshot_orders_a_purchase_and_a_halt`: the create's snapshot query has answered when the halt commits |
| A create that waited for the tenant's lock sees the halt | The same case, with the lock held until the halt has committed: refused with gate `solvency` |

The refusal beside the other faults of a purchase is in [CNF-307](periodic-metering.md#cnf-307).

## Without the rules

Each rule was taken out of the program, its case was run and failed, and the rule was put back:

| Rule taken out | Failure |
|---|---|
| The stamp is the bound less the quote's age | `w6_rate_passes`: the stamp is 60 |
| A start without history | `w6_rate_replay`: no deadline where one is due. `w6_outage_worker`: the machine is never enqueued. |
| The bound spares a machine paid in advance | `test_internal_pilot_eur_keep_retains_runway`: the offer names a bound of 600 seconds |
| The greatest age of a check | `test_an_old_check_stops_new_sales_and_nothing_else`: the deposit answers 200 where 503 is due. `w6_extension_refusals`: an extension answers 200. |
| The snapshot follows the lock | `test_one_snapshot_orders_a_purchase_and_a_halt`: the second create answers 202 |
