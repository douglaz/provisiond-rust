# The recorded books against the model

What [D-141](../docs/decisions.md#d-141-the-recorded-books-are-replayed-through-the-specifications-model) added and what
its runs showed. [Testing](../docs/testing.md#the-books-against-the-model) says how to read a refusal, and lists each
part of the model's invariant with the constraint, the replay or the code that holds it.

The [current recording](runs/m16d-batch5/manifest.json) repeats every scenario of this page. The
manifest in commit `748ab99` binds 73 passing scenarios to clean commit
`5601ac03aaeb96fc80219a57f8a8540b8a473e41`: those of the previous recording, repeated because product code, the store
and the pinned specification changed. The run started at `2026-12-28T13:36:56Z` and finished at `2026-12-28T14:50:09Z` with
PostgreSQL 18.6. The manifest SHA-256 is `18b5a762cde90b977f30b6ce0d809901c801eee6c39489a57ac3a8c72b04690d`. The previous
recording is in commit `86f52f1`.

No item became whole by the replay. CNF-88 and CNF-121 are whole again: the pinned text of both grew, and this
recording holds the runs of the added clauses ([CNF-88](m16d-batch1.md#cnf-88), [CNF-121](regtest-deposits.md)).

## What was replayed

The recording holds 179 histories, one for each case that ends with a replay. The model accepted all of them.

| Rows covered | Number |
|---|---|
| Ledger entries | 1503 |
| Commitments | 468 |
| Meter totals | 290 |
| Machines | 283 |
| Operator deficiencies | 279 |
| Cancellation episodes | 161 |
| Extensions | 14 |

| Not covered, and why | Number |
|---|---|
| Written or set by a test: ledger entries | 2005 |
| Written or set by a test: reserves 181, marks 86, fences or episodes 21, deficiencies 10, commitments 2 | 300 |
| Rows that a test copied in from an older release | 24 |
| Recovery incidents | 48 |
| Quarantined meters | 16 |
| A late attach's wind-down cost | 10 |
| Pay-first losses, or ones whose order is retired | 8 |
| The amount a commitment opened with, where no row keeps it | 4 |
| Machines without a meter | 2 |

**No row that the service wrote was refused.** Every refusal met on the way was an error of the export. The replay found
no product defect.

## The replay can refuse

`w6_late_attach` ends with its own history, accepted. Five copies of it follow, each with one stored value changed:

| Changed in the copy | Refused at | Reason given |
|---|---|---|
| One sat more on a debit | That ledger entry | "the entry states a balance of 114, the model has 113" |
| A commitment's owner | That commitment | "LDG-39: the commitment's tenant is not its order's" |
| A mark one second earlier | That mark | "LDG-38: the time to this mark was charged before" |
| The meter's stop one second later | That machine | "LDG-38: the machine's stop is 1000000 microseconds after its last mark" |
| One sat left on a closed commitment | That commitment | "LDG-32: a closed commitment still holds 1 sat" |

`w7_lossy` restores a store that lost acknowledged commits on purpose. The comparison of the two histories refused in its
three restores, and accepted in the 40 other promotions.

## What the store refuses

The same case tries one write against each of the 12 rules that migration 0026 added, and reads the constraint's name in
the refusal: `commitment_closed_holds_nothing`, `commitment_machine_same_tenant`, `machine_customer_rate`,
`ledger_commitment_same_tenant`, `ledger_debit_has_commitment`, `ledger_sign`, `payment_credited_exactly`,
`deficiency_clamp_positive`, `deficiency_outage_seconds`, `rate_outage_one_open`, `machine_fence_own_episode` and
`machine_gone_unfenced`. The migration's other four constraints are keys that these
foreign keys need.

## Limits

- The oracle takes prices as they were computed. It checks who bears a debit, not the conversion.
- A row that the model has no event for is counted as not covered and shows nothing.
- Recovery incidents, a running machine's mark against the present, and the provider's own side are not replayed.
