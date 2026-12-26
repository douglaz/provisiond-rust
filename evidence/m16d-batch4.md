# M16d scenario batch 4

Stage served is M16d of P1. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md).

The [current recording](runs/m16e-credential-boundary/manifest.json) repeats every scenario of this page. The
manifest in commit `7a5b4b8` records 49 passing scenarios on clean commit
`713ec74919d9e8bbf51dd2a8fff48a4ff62bf0a4`: the 41 of the previous recording, repeated because one
manifest covers all whole items, and eight more. The run started at `2026-12-25T19:40:27Z` and finished
at `2026-12-25T20:20:13Z` with PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`0f9bfb9af952b0d40b58785f9d1b9b6f992bc7817f785eb90bdec862d62e7e23`. The previous recording is
in commit `e0df855`.

CNF-159, CNF-160, CNF-161, CNF-162, CNF-211, CNF-212, CNF-216, CNF-235, CNF-262, CNF-291, CNF-304,
CNF-309, CNF-315 and CNF-317 are new as whole items, which makes 65 of the 204 required first. CNF-316
is partial. No product code changed.

The simulated offer reserves 20 satoshis for the setup fee, 11 for the prepaid unit and 12 for use. The
meter cases price use at exactly a fifth of a satoshi a second. "Stopped at" a statement means that the
engine is killed when it sends it, and that everything the case reads is then as it was before.

## CNF-159

| Clause | Witness |
|---|---|
| Exhaustion produces an operation the tenant can see, by the system and for `exhausted` | `w6_exhausted_history` buys a machine with a tenant's whole balance. The tenant's own history lists the `delete_machine` with `requested_by` `system` and `system_reason` `exhausted`. |
| It holds the machine (OPS-8) | A second cancellation is admitted meanwhile and stays queued |
| It can end in `needs_reconciliation` like any cancel | The provider accepts the delete and drops the reply. The history shows `needs_reconciliation` with the same author and reason. |
| The history contains the event before the machine shows it gone | The entry is read while the machine's own view still says `running` |

## CNF-160

| Clause | Witness |
|---|---|
| The same debit twice moves the balance once | `w6_increments` closes the connection after the commit of an increment and before its reply. The tick is repeated and one entry exists. |
| The debit and its decrement are one transaction | Stopped at the decrement: no debit, no decrement and no total |
| A replay of an increment that rounds to nothing moves nothing | Four seconds with a credit of 4/5 post no entry. The repeat, and a restart after it, leave the credit, the mark and the losses equal. |
| The same for a posted increment whose replay would round to nothing | Two seconds post one satoshi and a credit of 3/5, and the same comparison holds |

## CNF-161

| Clause | Witness |
|---|---|
| A powered-off machine is billed for a whole period | `w6_increments` waits until the machine is recorded `stopped`, then lets the meter charge the whole previous month: its seconds times the rate, exactly |
| From 10:00 to an effective date of 10:04 with no tick, the gone write posts 48 and marks 10:04 | The meter is held. The delete posts one debit of 48 and ends with the mark at 10:04 and the commitment closed. |
| With a tick that already closed at 10:04, the gone write changes nothing | The entries, the credit, the mark and the losses after the delete equal those after the tick |
| Acceptance posts no future consumption | A cancellation takes effect in half an hour. Its acceptance changes nothing in the books, and the gone observation charges up to its own instant only. |

## CNF-162

| Clause | Witness |
|---|---|
| Each charge is debited as its own kind when an accepted order settles | `w6_accepted`: `setup_fee_debit` 20 and `first_unit_debit` 11 |
| Each with its decrement in one transaction | Stopped at the first and at the second decrement, when the worker settles and when the sweep does |
| Released in full on rejection and on absence | `w6_unsettled`: the balance returns to the whole credit with no entry and no loss |
| Charged for a matched order whose machine is gone: two losses in the resolution's transaction | The provider shows both charges. Stopped at the second loss, neither exists and the commitment is open. |
| Held through `needs_reconciliation` | Both amounts stay parked and 43 satoshis stay reserved |
| `available` is never negative | Every balance that these cases read is checked |

## CNF-211

| Clause | Witness |
|---|---|
| Observed while the commitment is open: two entries of their own kinds, and the commitment decremented by both | `w6_accepted` resolves a lost order. The commitment goes from 43 to 12 with the two entries, and the second decrement is stopped at once. |
| Observed after the release: the customer is debited nothing | `w6_unsettled` releases the commitment after the negative window, then resolves the create as observed. The ledger stays empty. |
| Two losses, `unrecoverable_setup_fee` and `unrecoverable_first_unit` | Both name the machine, with their own keys |
| The parked obligations are cleared in the same transaction | Nothing is parked afterwards. Stopped at the second loss, the operation, the commitment and the machine are unchanged. |
| The wind-down commitment is not decremented | It is still at its first version, and the balance is the credit less that reservation alone |

## CNF-212

| Clause | Witness |
|---|---|
| Two sweeps over one exhausted machine open one episode and enqueue one cancellation | `w6_exhausted_history` counts two complete sweeps while the machine is out of runway. The open episode and the list of cancellations stay the same. |
| The refusal of a second episode is the store's | A direct insert fails on `episode_open` |

## CNF-216

| Clause | Witness |
|---|---|
| The boundary is the first instant of the month for every tenant and machine | `w6_increments` splits two machines of two tenants there |
| A straddling increment closes at the boundary and each period posts its part with its own credit | 31 seconds on each side cost 7 satoshis each, with 4/5 of credit left in each period |
| The new period starts from no credit | One increment of 62 seconds would cost 13. The second part would cost 6 with the credit of the first. |
| A loss whose window straddles the boundary | `w6_meter_edges`: 30 seconds on each side without a rate are one loss of 60 seconds at its native cost, and each period has its own total |

## CNF-235

| Clause | Witness |
|---|---|
| The reads for each posting are constant over a period | `w6_increments` meters one month in twelve increments, behind two thousand earlier entries of the same tenant. PostgreSQL's own plans give the rows each statement read. The last eleven postings read the same rows, fewer than 200 each. |
| The total and the entry commit together | Stopped at the total: no entry, no decrement and no total |
| A debit that rounds to nothing commits the total alone | Four seconds with a credit of 4/5 move the mark and the credit, with no entry |
| A debit that clamps to nothing commits the total and its loss together | With nothing reserved, one loss of 48 satoshis is recorded. Stopped at the total, neither exists. |

## CNF-262

| Clause | Witness |
|---|---|
| Of two concurrent adjustments one succeeds, and the other's write on `version` applies to nothing | `w6_increments` holds a tick at its decrement and commits another adjustment of the row. A second write from the same version updates no row. |
| It is retried or refused | The whole tick is made again. It debits the 5 satoshis that the other adjustment left, and the operator carries 43. |

## CNF-291

| Clause | Witness |
|---|---|
| The store refuses a second open episode | `w6_retained_episode` inserts one directly, before and after retention |
| The first attempt fails and passes its retention horizon | The provider refuses the delete. The operation is aged and housekeeping deletes its row. |
| The episode is still `stalled` and the machine's fence still holds its id | Both are read after the row is gone |
| An extension is still refused `conflict` | The customer's request returns 409 with the fence as its reason |
| A retry enqueues a second attempt of the same episode | The new operation has the same `episode_id`. It deletes the machine and closes the episode. |

## CNF-304

| Clause | Witness |
|---|---|
| With the mark at 10:00 and a meter that reads the machine again at 10:30, the half hour alone is charged | `w6_increments` charges 09:00 to 10:00, restarts, and then posts 360 satoshis for the half hour |
| Under the key of the increment that ends at 10:30, with the mark there | Both are compared |
| Neither wrong build passes | With the start moved back an hour, and with the increment discarded, the case fails |

## CNF-309

| Clause | Witness |
|---|---|
| An invoice, a payment and a void: `200`, with no operation, provider call, balance or commitment change | `w6_billing_records` compares the operations, the ledger, the commitments and the provider's journal before and after, with one open commitment |
| The row and its receipt commit together | For each kind the API is killed when it sends the receipt: neither exists |
| A lost response is replayed exactly | For each kind the API is killed after the commit. The same request returns the stored body, and there is one row. |
| Another body under the key: `idempotency_mismatch` | For each kind |
| The same reference under a fresh key, also concurrently and after its void: `conflict`, `state` | One row in each case |
| A correction with its own reference, and the original one in `operator_ref` | Accepted |
| Customers see `404` on both listeners, and the public one serves neither route nor CORS headers | Both routes, with a customer credential on both listeners, and with an operator's or none on the public one |
| While the pool is halted and without a rate | The whole case runs that way |
| A second void: `conflict`. A void of a void, or of another account or currency: `invalid_request` | Each stores nothing |
| Originals stay identical and the store refuses a change | An update, a delete and a truncation, as two roles |
| The pinned fixtures, a positive payment, a zero invoice and a negative credit note | Accepted with their own amounts |
| Invalid combinations and payments that are not positive | Every field of each kind that must be present, or null, is refused by name |

## CNF-315

| Clause | Witness |
|---|---|
| The commitment holds the unit at the customer's rate and the fee at cost | `w6_reservation`: 11 satoshis for an hour that costs the operator 10, and 20 for the fee |
| Stopped between the commitment and the order | No order is sent, and the next start releases the reservation |
| A balance short of the unit alone is refused before any provider call | The refusal names both amounts, stores no operation and leaves the provider's journal as it was |
| A floor-priced unit is the floor with the margin | 55 satoshis for a floor of 50 |
| A unit of nothing: no seconds, or no price, and no floor | The commitment has no term for it and the uncertain order parks nothing for it |

## CNF-316

| Clause | Witness |
|---|---|
| The rate moves between the create and the acceptance, and the authorized amount is debited as `first_unit_debit` | `w6_accepted` doubles the rate while the order is held. The debits stay 20 and 11 at the old rate. |
| Debit and decrement are one transaction, and `available` does not move | Stopped at each decrement, and equal before and after |
| Stopped between debit, decrement, reference and first total: all or none, and no duplicate after | Stopped at each of the four, then settled once |
| Settled by the worker and by resolution | Both |
| A machine that lives seconds has paid the whole unit and no use | Its delete adds no entry |
| A unit of nothing: no entry, no reference and no loss | `w6_reservation`, for both ways a unit can be nothing |
| A delayed first total after the operation is purged | Not run. Settlement writes the first total itself, so nothing can delay it without a change to the product. |

## CNF-317

| Clause | Witness |
|---|---|
| Rejection and absence release both in full | `w6_unsettled`: the balance rises by the 43 satoshis reserved |
| An uncertain order parks both, each with its native amount and its satoshis | 2 and 1 cents, 20 and 11 satoshis. With a floor, 5 cents and 55 satoshis. |
| Observed before the release: two entries against the commitment | `w6_accepted` |
| Observed after it: two losses with their own keys, and the wind-down untouched | `w6_unsettled` |
| The unit's native cost includes the floor and not the margin | 5 cents for a floor of 0.05, abandoned |
| The rate of a loss is the one in force when it opened | The rate doubles after the order. Each loss has the new one. A loss without a rate is CNF-308's. |
| No absorbed seconds, the operation's provider account, and the operation as subject where there is no machine | Compared for each loss |
| Both in the resolution's transaction | Stopped at the second loss, for an absent create and for one observed after its release |
| The provider shows the fee, the unit, or both | `w6_empty` runs the three and records exactly those losses |
| Abandoned: both losses, and nothing stays parked | `w6_unsettled` |
| No row debits the available balance | It returns to the whole credit in each, less only the wind-down where a machine exists |

## Each clause broken once

Each defect below was built into a copy of the product or its schema, and the case that shows the clause
failed on it. The unchanged copy passed every case.

| Defect | Case |
|---|---|
| The credit is dropped, the mark does not move, a new month reads the old credit, a month is not split | `w6_increments` |
| A cancelled machine is charged past its date, a stopped one is not charged | `w6_increments` |
| The debit, its decrement and the total commit apart; a total is skipped for a debit of nothing; a clamp records no loss | `w6_increments` |
| Every posting sums the ledger; an increment starts an hour early, or is discarded | `w6_increments` |
| The unit ignores the floor, or is missing from the commitment; an interrupted create is queued again | `w6_reservation` |
| The amount is converted again, or posted as use; the decrement, the reference and the first total commit apart | `w6_accepted` |
| A refusal or an absence keeps the reservation, or it is released too early; the two losses commit apart, or as one | `w6_unsettled` |
| A loss has the wrong cost or the old rate, follows the other charge's evidence, or is missing when abandoned | `w6_unsettled` |
| A second episode opens for each sweep, or the store admits one; the cancellation does not hold the machine, hides its reason, or cannot end uncertain | `w6_exhausted_history` |
| The fence goes with the attempt, or a retry is no attempt of the episode | `w6_retained_episode` |
| The row and the receipt commit apart; a changed body is accepted; a halted pool refuses; a commitment changes | `w6_billing_records` |
| A reference is taken twice; any target or a second void is accepted; a payment of nothing is accepted; a row can be deleted | `w6_billing_records` |
