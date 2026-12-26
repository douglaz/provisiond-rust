# M16d scenario batch 3

Stage served is M16d of P1. The clause tables refer to the [pinned checklist](https://github.com/douglaz/provisiond/blob/8f897bb3120968b3a75e4e5c24d4d30b14b2d4cc/10-conformance-checklist.md).

The batch 3 manifest in commit `f4a571c` records 32 passing scenarios, including all 25 from
batch 2, on clean commit `df312dfffbe1153d5962d30c92b2fe529b8c9ca3`. The
[current recording](runs/m16e-credential-boundary/manifest.json) repeats all 32 at the present pin. The
batch 3 run started at `2026-12-24T16:59:38Z` and finished at `2026-12-24T17:39:54Z` with PostgreSQL 18.6 and Rust 1.97.1.
The manifest SHA-256 is `685b9e1e33e3df92aa8203d06ff12f98efc855406fabb7dbadb141e8fca70ccd`.

The 19 additional whole items bring the required-item count to 46 of 213.

## CNF-3

| Clause | Witness |
|---|---|
| The suite fails when a test is deliberately broken by hand | A disposable run of `w4_concurrent_admission` changed the expected second reserve from 80 to 81. The harness exited 1 at the balance assertion after reaching the lock witness. Restoring the assertion gives the passing `W4-single-commitment-under-load` case. |

## CNF-22

| Clause | Witness |
|---|---|
| Same customer create key and different valid body | `W4-create-admission-replay` changes the hostname, requires 409 with `idempotency_mismatch` and reads only the original operation. |
| Same deposit key and changed amount | `W4-deposit-changed-amount-conflict` changes the amount and requires the same 409 reason with identical destinations and receipts. |
| Same resolution key and different body | `w6_f2` changes the reference, requires the exact 409 reason and reads only the original operation. |
| Same account-status or billing key and different body | `w6_f2` changes the status or the billing amount and provider reference. Both requests return the exact 409 reason and leave the status or billing rows, operations and receipts unchanged. |
| Same episode key and different retry reason or keep reference | `w6_episodes` changes each valid body, requires the exact 409 reason and compares the attempts, episode and fence before and after. |

The delete and recovery-revocation bodies each have one valid semantic value. The changed-target cases are recorded separately.

## CNF-62

| Clause | Witness |
|---|---|
| Audit destination is separate from the operation store | `w6_f2` checks the shipped service's append-to-file stdout setting and observes the customer and operator audit records on the live API's separately captured stdout. Both are still there after PostgreSQL housekeeping retires the operation. The retained business rows contain neither audit record. |

## CNF-76

| Clause | Witness |
|---|---|
| Missing, expired, unknown and spent admission tokens receive indistinguishable invalid-request responses | `CNF-76-enrolment-token-refusals` waits until an unused token expires, spends a separate token and uses an unexpired token issued by the preceding API process as the well-formed unknown. It compares all four observed HTTP statuses, bodies and headers after removing the request correlation and transport date, and checks that the spent probe precedes expiry. |
| Successful enrolment gives an immediately usable credential | The next authenticated request uses the returned spending credential to obtain a deposit. |

## CNF-84

| Clause | Witness |
|---|---|
| Exact match attaches the correct provider resource | `w6_positive` compares the attached external identity with the order's resource and the recorded correlator with the resource's exact value. `w6_channels` also exercises cross-channel candidate union and deduplication. |
| Heuristic-only match remains unresolved | `w6_conflicting` returns a resource for the same name, offer and creation window with the correlator member absent, and checks that the operation stays unresolved with no attached resource. Wrong correlator, failed direct read and wrong-account results independently leave it unresolved. |

## CNF-87

| Clause | Witness |
|---|---|
| The negative window elapses before a full release | `w6_late_attach` observes an incomplete search inside the window, holding 43 of 115 sats, then ages the recorded wait end past 60 seconds. The same commitment has zero reserved sats and 115 available after release. |
| The operation stays unresolved and the sweep keeps searching | The operation and exclusion survive the release with no attachment or ledger entry. A later sweep sends a new search and obtains the match that leads to attachment. |

## CNF-96

| Clause | Witness |
|---|---|
| Commitment insert and operation enqueue are atomic at process death | `CNF-96-admission-atomic-after-process-death` pauses the returned commitment INSERT before the operation INSERT, kills the API and waits for the PostgreSQL session to disappear. No commitment, operation or receipt survives. The same request succeeds once after the API restarts. |

## CNF-106

| Clause | Witness |
|---|---|
| Setup at cost and machine time at the customer price, including the first unit | `W4-native-price-coverage` checks 20 sats of setup, 11 for the first billing unit, the stored customer rate of 11 sats per hour, and a 43-sat commitment including the requested hour and all wind-down time. |
| Provider-cost reserve under-commits by the margin | Independent rational arithmetic for the same duration produces 41 sats at provider cost. A request with that cap is refused and reports 43 required. |

## CNF-163

| Clause | Witness |
|---|---|
| Distinct concurrent creates against one tenant contend on its serialization lock | `W4-single-commitment-under-load` uses independent request pools and holds the first commitment INSERT reply before COMMIT. It observes the second PostgreSQL backend blocked by the first on the exact tenant advisory lock, with both requests still in flight. |
| Balance can fund exactly one, which leaves one commitment and an insufficient-balance refusal | After release, the first create returns 202. The second returns 402 `insufficient_balance`, with 35 available and 80 required. PostgreSQL holds one 80-sat commitment. |
| Sensitivity to lock removal | Replacing the tenant-lock SQL in a disposable run made the harness exit 1 at the tenant-lock assertion while the first INSERT reply was held. Restoring the SQL passed the same scenario. |

## CNF-164

| Clause | Witness |
|---|---|
| Late match after release attaches to the tenant | `w6_late_attach` observes the release before returning the match and checks the resulting machine's tenant and provider identity. |
| Attachment goes through ordinary exhaustion, with no unpaid adoption or invisible destruction | With cleanup held before dispatch, the customer's operation view and the stored episode identify the system cleanup, and the provider resource still exists. The released create has no customer ledger debit and no prepaid first-unit mark. Where a rate permits the cancellation to proceed, the recorded cleanup succeeds and the provider resource disappears. While there is no rate, the resource has a recorded cleanup that waits, and no delete is sent. When the rate returns, the cleanup succeeds. |

## CNF-165

| Clause | Witness |
|---|---|
| Multiple exact matches remain unattached and the operator sees all candidates | `w6_multiple` compares the exact two candidates with the operator GET and checks that the unresolved create still has no attached machine or debit. |
| The recorded decision names the kept candidate and gives the basis for dismissing the other | Independent fixture reads find one resource and confirm the other identity absent. The resolution attaches the kept identity and stores its identity and the opaque reference to that rationale. The scenario records the linked decision. |

## CNF-168

| Clause | Witness |
|---|---|
| Fixed commitment re-derives runway in both directions and the next machine read shows the new date | `w6_meter_edges` lowers and raises the conversion rate around the original rate. Each real re-derivation changes the date in the expected direction, leaves the stored commitment untouched and is followed by a machine GET equal to the stored date. |

## CNF-199

| Clause | Witness |
|---|---|
| Available is insufficient but positive, and no replacement commitment opens | `w6_late_attach` leaves 22 sats available and sets over two and a half hours of wind-down at 11 sats per hour. The held cancellation and the final state contain only the original, already closed commitment. |
| Deficiency carries the entire wind-down at native cost | The deficiency is three native minor units, the rounded full native cost. The fixture's shortfall would round to one native minor unit. |
| Cancellation still executes without driving available negative | Cancellation removes the resource. Available is 22 before settlement, at the held cancellation, and after completion, with no new customer ledger debit. |

## CNF-259

| Clause | Witness |
|---|---|
| Customer create replays after a stored request purge | `CNF-259-settled-create-receipt` checks the request is null and the digest remains, returns the same settled view for the original and reversed member order, then refuses a valid changed hostname with 409 and identical operation ids and fingerprint. |
| Customer delete uses the same receipt after its payload has been purged | `w6_delete` repeats the only valid body for the retained result, including a stored historical result, and refuses a changed target under the same key with 409 and identical operation ids. |
| Operator resolution replays its settled result after purge | `w6_f2` compares identical and canonically reordered create resolutions, and rejects a changed body with no second operation. `w6_operator` drives a real ambiguous delete to an operator resolution, checks its request is null, replays the result and rejects a changed reference without changing its rows. |
| Retry receipt remains bound to its original episode after the attempt purges its input | `w6_episodes` replays the original retry response and refuses a changed reason after the new attempt settles and purges the payload, leaving the same attempt rows. |

## CNF-327

| Clause | Witness |
|---|---|
| Nonretryable operation retains a provider rate-limit hint and its related details | `CNF-327-operation-and-read-retryability` uses an accepted create with a throttled verification read. Both views retain `retryable: false`, `retry_after_ms: 1000`, the accepted flag, operation kind and learned provider identifiers. |
| Interval expiry repeats no mutation, and an independent GET throttle leaves the outcome unchanged | The API exhausts its own read budget while the engine can run reconciliation reads. The operation GET returns a distinct retryable HTTP 429 with `Retry-After`. After both intervals the same stored operation returns. The provider's received requests since restart are resolution reads and the resource and key inventories are unchanged. |

## CNF-345

| Clause | Witness |
|---|---|
| Missing, zero, negative and noninteger minima refuse startup | `CNF-345-activation-minimum-during-outage` observes each API exit with a diagnostic naming the minimum before the listener serves. |
| A positive minimum starts and restarts during a rate outage without being valued | Both starts succeed with the USD rate unavailable, with no query fetching that rate and no provider offer fetch. |
| Two below-minimum credits reach the threshold cumulatively and activate once | A 60-sat credit leaves the tenant pending. A further 55 reaches the stated 115-sat minimum exactly and activates it. The 55-sat payment is below the disclosed 70-sat on-chain floor and credits at face value. Replays leave the two ledger credits and the activation timestamp unchanged. |

## CNF-359

| Clause | Witness |
|---|---|
| The exact step 8 marker survives payload purge at both transitions | `CNF-359-order-marker-survives-purge` holds step 9 before dispatch and reads the marker and live payload for each create. After one succeeds and the other enters `needs_reconciliation`, independent PostgreSQL reads find the identical marker and a null request in each row. |

## CNF-364

| Clause | Witness |
|---|---|
| Fully licensed resource create holds its exclusion before claim | `CNF-364-claim-list-offers-capability` checks the account, channel and offer on the queued operation's exclusion, with both capabilities, ordering permission and the purchase acknowledgment enabled. |
| Remove only the listing capability while unclaimed; the underlying handler still answers | The fixture changes just `list_offers`, independently reads the sellable offer and then starts the engine. |
| Step 4 refusal with exact public error and no external request or customer debit | The worker reaches steps 1 through 4 and settles failed. Detail and list show `unsupported`, the account and `list_offers`, and false retryability in the view and error. Their exact details omit the two admission-only fields. The full 43-sat reserve and exclusion are released, with all 115 sats available, no ledger debit and no received request for the operation. |

## CNF-369

| Clause | Witness |
|---|---|
| Held generation session outlasts the timeout | `ENG-01` holds a generation share lock and an uncommitted claim. The engine executable exits 1 with a startup timeout alarm. The generation and visible queued claim number remain unchanged and the original session commits. |
| Independently invalid startup bounds | Missing, zero, negative, non-finite, 400, 600 and 1500 microseconds, and the out-of-range whole-millisecond value each refuse in a fresh engine attempt before a database connection or external entry. The original generation and queued row survive each invocation. |
| Exact one-millisecond minimum | The startup probe reads back both advance-transaction timeouts at exactly one millisecond. |
