# Periodic metering, the end of a runway and extensions

Stage served is M16e of P1, part 1. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md).
The choices are in [D-126](../docs/decisions.md#d-126-the-periodic-meter),
[D-127](../docs/decisions.md#d-127-the-end-of-a-runway) and
[D-128](../docs/decisions.md#d-128-extend-runway).

The [current recording](runs/real-provider-purchase/manifest.json) repeats every scenario of this page. The
manifest in commit `e0df855` records 41 passing scenarios on clean commit
`cf803715f1a058d072740b0aacaacfee81bb30c8`: the 34 of the previous recording, repeated because
every machine is now metered, and seven more. The run started at `2026-12-25T13:48:23Z` and finished
at `2026-12-25T15:01:43Z` with PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`6492778bac804c0b72b738e01d69b7f4c4a18b8f9a3bfbaea0554f445291025c`. The previous recording is
in commit `52e5f48`.

CNF-100, CNF-260, CNF-299 and CNF-307 are new as whole items. CNF-198, CNF-236 and CNF-312 stay
partial.

## CNF-100

| Clause | Witness |
|---|---|
| With a rate in force the machine is cancelled and its disk destroyed | `w6_exhaustion` sells a running and a stopped machine 40 seconds of runway. Each is ended by a system cancellation for `exhausted` with one provider delete, and leaves the provider's list. No earlier cancellation reached the provider. |
| The books balance | The debits and the operator's excess equal the exact price of the time from the prepaid unit to the stop, less the outage. The commitments are closed at 0 and the balance is the credit less the debits. |
| Without a rate it waits | The date passes while the currency has no rate. Two complete passes open no episode. When the rate returns, the first cancellation finds the uncharged seconds still funded, writes a new date and calls no provider (OPS-41). A later one does the same while a whole satoshi is left at the last mark. The last ends the machine. Each date lies in the future when it is written, at least one satoshi's time after the mark, and the next cancellation comes no earlier. |
| The terms and the API documentation state the destruction and the outage wait | [Customer terms](../docs/customer-terms.md) and [API guide](../docs/local-prototype.md#the-end-of-a-machines-runway) |

## CNF-198

| Clause | Witness |
|---|---|
| Every increment is posted at a cadence that subdivides the period | `test_ticks_restart_and_exit_charge_each_second_once` ticks each second across a restart and an exit. Every key is distinct, and the sum equals one increment over the whole span. |
| Two billable attachments do not collide | Not run. No attachment can be sold. |

## CNF-236

| Clause | Witness |
|---|---|
| (a) The credit stays in range | The table test `ldg38_increments_follow_the_lean_recurrence_at_any_cadence` |
| (b) An out-of-range credit is caught from its own row | `test_one_subject_never_stops_another` and `test_a_quarantined_machine_leaves_without_a_charge` |
| (c) A wrong credit in range costs at most one satoshi | The same table test starts from a wrong credit and compares the sums |
| (d) The mark is checked one-sidedly | A mark ahead of every entry passes the audit. A mark one second behind an entry fails it. |
| Quarantine stops that machine's charges and no other's | A neighbour's mark moves while the broken machines' debits, commitments and marks stay |
| A quarantined delete, for both faults: with a rate, in an outage, and with a row already open | `test_a_quarantined_machine_leaves_without_a_charge`: six deletes complete and post nothing. Only the row that was already open receives the stop. |
| Restart keeps a machine's quarantine | [Restart evidence](m16b.md) |
| The same for an attachment | Not run |

## CNF-260

| Clause | Witness |
|---|---|
| The store refuses a second open commitment from an extension | `w6_extension_refusals` holds an extension that found no commitment, opens one beside it and lets it go on. The request fails and the other commitment is unchanged. |
| From a wind-down and from a create | The two statements those paths write are refused by `commitment_machine_open` |

## CNF-299

| Clause | Witness |
|---|---|
| A new key is refused `overloaded` before any transaction, with no receipt, while a read succeeds | `W4-overload-new-and-lost-reply-old-key`, `w5_retained_checkouts` and `STO-55-api-periodic-writes-reserved` |
| The same key succeeds later as a first send, and a key whose reply was lost returns its operation | `W4-overload-new-and-lost-reply-old-key` |
| The alarm fires when the meter is more than one interval behind | `test_ticks_restart_and_exit_charge_each_second_once`: none while the meter keeps up, and one after a stop longer than two cadences |

## CNF-307

| Clause | Witness |
|---|---|
| Each fault alone and in combination, for an extension | `w6_extension_refusals`: fence, solvency halt, old check and rate in all 16 states, with and without a cap, for a price the balance covers and one it does not |
| The same for a create | Four account states, the offer sellable or not, the channel open or closed, solvency halt, old check and rate (each alone and all three), with and without a cap, at both prices |
| Order, headline, retryability, pacing, skipped checks and their reasons | One function compares each whole reply with the expected list |
| Nothing is written and no provider is called | Seven tables and the provider's journal are equal before and after |
| Earlier refusals come first and carry no list | Authentication, ownership, body, key, suspension and ceiling, each with both gates closed. A deposit keeps its shape. |
| The guards still hold | A fence, and an unhealthy account, that land after the snapshot are refused by the conditional write |
| The same key is admitted after the faults clear | One create and one extension. Three equal extension requests reserve once. |
| A subordinate entry's longer delay never replaces the headline's | Shown with a closed channel under an account or offer headline. The delays of the three gates are one constant, so they cannot differ. |

## CNF-312

| Clause | Witness |
|---|---|
| Interrupted before the fence by a kill, and by a stop the engine survives | `w6_interrupted_cancellation` drives both prefixes for each of three orders. Every one ends `failed` and `stalled`, with no fence, no marker and no provider call. |
| Order A: extend, then retry | The retry closes the episode as `funded` and calls no provider. The added reservation stays. |
| Order B: the fence commits, then an extension | The extension is refused `cancellation_committed` and moves no money. The provider is called. |
| Suspended, with a null fence and a favourable rate | The provider is called. The tenant's status is set in the database. |
| Fenced and undispatched, and fenced with a provider refusal | A favourable rate changes nothing: the retry calls the provider |
| The suspension fan-out | Not run. Suspending a tenant has no route. |
