# The rate window, time without a rate, and dates that follow the rate

Stage served is M16e of P1, part 2. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md).
The choices are in [D-130](../docs/decisions.md#d-130-the-rate-window-and-time-without-a-rate).

The [current recording](runs/real-provider-purchase/manifest.json) repeats every scenario of this page. The
manifest in commit `95fce64` records 59 passing scenarios on clean commit
`967013e8758d98451bd53e9d1a0bc68877315ec7`: the 49 of the previous recording, repeated because one
manifest covers all whole items, and ten more. The run started at `2026-12-26T05:39:25Z` and finished
at `2026-12-26T06:23:38Z` with PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`494dce3a81f9a769c69c37cbfde83898909a3d5f5045e41bae90bf533f17117a`. The previous recording is
in commit `7a5b4b8`.

CNF-99, CNF-218, CNF-308 and CNF-319 are new as whole items. CNF-275 is partial: its last clause has no
code to run.

**No real exchange-rate source exists.** Every pass here reads the simulator, which only test builds
contain. "Stamped rows" are observations that the case writes with chosen times, because the outages in
the checklist last for hours. The engine's own meter, sweep, worker and pass then read them. For the same
reason a case may move a stored history back in time instead of waiting.

## CNF-99

| Clause | Witness |
|---|---|
| One poisoned pass among honest ones, below, above and between; a print carried by half the window | `w6_rate_replay`: one real pass over four stamped windows gives 102, 104, 101.5 and the print. The unit test `ldg58_ldg59_the_window_gives_its_lower_median_or_no_rate` repeats the poisoned shapes with the print first, in the middle and last. |
| A window with no fresh observation; a thin window | `w6_rate_passes`: a purchase is refused `rate_unavailable`. The first two passes of an empty window give no rate. |
| A window of exactly three passes never drops the rate | `w6_rate_passes`: eight real passes at a third of the window's length. The rate holds at every hundredth of a second between them, while only two observations are inside the window at some of those instants. |
| A silent feed ends the rate without a pass | `w6_rate_passes`: the outage starts at the newest `observed_at` plus its bound. Creates are refused. `w6_runway_rate`: a machine without a rate keeps its date and is not cancelled. |
| Two subjects, one start; the view's deadline; a machine without a record has the same; a rate gives null; no row stores a deadline | `w6_rate_passes` and `w6_rate_replay`, whose third machine is quarantined |
| The worker opens no row past the deadline | `w6_outage_worker`, `bound_quarantined` |
| A thin window's outage starts at the pass that found it thin; an open row is preserved | `w6_rate_replay`, `thin_start` |
| The clocks cross inside one outage; independent of the other machine | `w6_rate_replay`, `crossing` and `crossing_alone` |
| A restart does not move the deadline and a changed maximum does | `w6_rate_replay` restarts the engine with the same and with another maximum. No row changes. |
| Stamped rows preserve the outage across settings changes; either order, or one machine alone | `w6_rate_replay`, `settings` and `settings_alone` |
| A larger window cannot end a thin verdict; a second thin pass closes nothing | `w6_rate_replay`, `larger_window` and `thin_again`; `w6_rate_passes` loads a larger window, bound and quorum in an outage |
| Setting changes alone change nothing; an older row accepted later; pruning, then a first posting | `w6_rate_replay`, `stamped_bounds`, `late_older_row` and the pruning at its end |
| Acceptance-time replay: a late acceptance, a late thin verdict, a tied and a stepped-back clock, a row accepted inside an increment | `w6_rate_replay`, `accepted_late`, `accepted_late_alone`, `thin_accepted_late`, `tied_acceptance`, `accepted_inside`. `w6_rate_passes`: a real pass whose clock is behind the last acceptance is stamped with that acceptance's time. |
| Pruning and restart change no replayed answer | `w6_rate_replay` compares the rate, its presence and the outage's start at every boundary before and after. `w6_outage_grace` does the same for the rate time of an open restore. |
| Quorum changes acceptance, not replay | `w6_rate_passes`: with a quorum of five, three sources accept nothing and the rows stay. Five accept one. |
| Two concurrent postings of one subject open one row | `test_two_postings_of_one_subject_open_one_outage`: a tick and the exit's posting wait for the same lock, both begun with no rate and no row. One row starts at the replayed instant and both postings move its mark. |
| A sub-quorum pass with a fresh window | `w6_rate_passes`: a purchase is priced, no outage opens and no row is written. The next accepting pass gives a rate. |
| An observation ageing out in an increment | `w6_rate_replay`, `aged_out`: the charge is at 104 until the pass that gives 106 |
| A date that passes with a steady rate is routed at the next sweep | `w6_outage_worker`: seven cancellations. `w6_exhaustion` shows the same with dates that pass by themselves. |
| A gone machine is not routed again, with or without a rate; a live one is, quarantined, unrecorded or with a scheduled end | `w6_outage_worker`, `bound_live`, `bound_quarantined`, `bound_scheduled`, and two whole sweeps over four gone machines |
| The restore edge | `w7_grace`: the end is step (3) plus the interval; a claim before step (3) defers and one after it waits for the end. An extension is admitted inside the grace and its attempt closes the episode as `funded`. A machine fenced before is refused `cancellation_committed`, and its retry waits for the end. `w6_outage_grace` repeats it with the history lost. |

## CNF-218

| Clause | Witness |
|---|---|
| Extended after the cancellation was queued: kept, a new date, no fence, and a second extension | `w6_outage_worker`, `extended` |
| The same for `rate_outage_bound` when the rate returns before the claim; and for a price cut alone | `returned`, `cut` |
| The rate returns after the claim and before the fence transaction | `between`: kept, without touching the outage record |
| It returns after that transaction read no rate and before its conditional write | `raced`, `raced_unrecorded`: a real pass accepts while the worker's statement is held. The write finds the row closed and the machine is kept. `raced_late`: after the write, the pass waits for the worker, and the machine is cancelled. |
| A fresh outage, for an exhausted attempt and a late-attach one | `fresh`; `w6_late_no_rate` for the second. Each waits a second at a time with no fence, call or settlement. |
| Claimed with a rate that is lost before the transaction | `lost` |
| The rate returns before the deadline: kept or cancelled | `fresh_funded`, `fresh` |
| A suspension joins; the machine is recorded gone | `suspended`, `gone` |
| The deadline passes, with and without a record; the maximum is lowered | `bound_recorded`, `bound_live`, `lowered` |
| Restore grace: no outage; one over the whole grace; history lost; a thin return | `w7_grace`; `w6_outage_grace`, `returned`, `history_lost`, `thin_return`, `returned_done` |
| An extension and a price cut inside the remaining grace | `returned_funded`, `returned_cut` |
| Part spent, then flapping; the sum of the segments | `part_spent`, `part_done`, `flapped`, `flapped_done` |
| Prune and restart; another subject's record changes nothing | The measure of four waiting machines is equal before and after. `w7_paused` for the second. |
| Settings changed during the incident | `accepted_late`: only the time since the acceptance counts |
| A return between claim and fence transaction, and before the conditional write | `between`, `raced`, `raced_recorded` of `w6_outage_grace`: each defers with its grace unspent |
| A new outage's bound after a paused deferral, with and without a record | Four machines, two with a record. None is cancelled before the new bound, all are after it. |
| A suspension after a paused deferral, with and without a rate; a historical reason | `suspended_rated`, `suspended_unrated`; `part_spent` still waits |
| Close refused between the bound and the next claim | `w7_close_outage`, `claimed`. The worker is held for the length of the close, so the next claim comes later than one short delay. |
| New routing after the bound | `w7_close_outage`, `routed` |
| No return through disposition | `w7_close_outage`: close is refused before disposition, and while one machine is left. A refused provider call leaves its machine fenced, and that is enough. Then the close succeeds with the grace unspent. |
| The bound while the grace is unfinished; a deadline before the original end | `bound`; `w6_late_no_rate`, `restore` |
| The rate returns with an inherited fence: the extension is refused, and a retry observes its grace | `w6_outage_grace`, `fenced` and `retried`: both extensions are refused `cancellation_committed`. The system's attempt waits with its fence unchanged while the grace is unspent. An operator's retry of that fence is past the restore's end and proceeds (OPS-41 step 2). `w7_grace`: before that end a retry waits for it. |

A pay-first machine is outside the bound, because its period is paid.
`test_internal_pilot_eur_keep_retains_runway` ages its currency's outage past the bound. The machine gets
no cancellation and no deadline, and no alarm is raised. The rest of that rule is under
[CNF-184](price-and-check-ages.md#cnf-184).

## CNF-275

| Clause | Witness |
|---|---|
| The interval is stated apart from the billing period | `rederivation_seconds`, required at startup: `engine_refuses_invalid_intervals_and_rate_settings` |
| No live machine's date is older than the interval | `w6_runway_rate` samples the oldest date for three intervals |
| `PRV-13c`: a cancellation date a week out stays on the exception branch | **Missing.** That branch does not exist here. Only an offer that can be cancelled at once is sellable, so no machine reaches it (LDG-63). |

## CNF-308

| Clause | Witness |
|---|---|
| Attachment with no rate: no commitment, unchanged balance, three native records without a rate or seconds | `w6_late_no_rate`, in each of its six arms |
| All or none | The same, stopped at three of its statements |
| It waits before the bound, and an extension is refused by the rate gate | `extended`, `unfunded`, `bound` |
| The first tick opens a row from the attachment and charges nothing | Each arm |
| The rate returns: extended first, or not | `extended` is kept with a new reservation and date. `unfunded` is cancelled, its date equal to the instant it was derived. |
| The same with a rate present at attachment | `w6_late_attach`: the mark is the attachment's instant in every arm, `kept` is extended and stays, `insufficient` is cancelled |
| A machine whose first unit was debited | `w6_runway_rate`, `aborted_ahead` |
| The opening rates stay null | Compared at the end of every arm |
| Through the bound; attached after it; suspended; under an open restore | `bound`, `after_bound`, `suspended`, `restore` |
| Attach and close, in both orders | `w7_attachment_order` |
| Fenced, gone, or its grace spent: each permits the close | `w7_attachment_order` for the fence. `w7_close_outage` closes with machines fenced, gone, and one alive whose currency had its interval. |

## CNF-319

| Clause | Witness |
|---|---|
| Re-derivation, extension, abort and keep, with the mark ahead | `w6_runway_rate`: each writes the mark plus ten seconds |
| The same with the mark behind, and before any seed | Each writes now plus ten seconds |
| An attachment's mark is never read | The unseeded machines have such a row, a day ahead |
| The keep leaves commitment and balance | Compared around the request |
| The sweep does not route the machine whose paid mark lies ahead | Three whole sweeps |

`w6_runway_rate` also raises the rate under a running machine: its cancellation completes while part of
its reservation is left, and the operator records no deficiency.
