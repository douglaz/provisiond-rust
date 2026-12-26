# Checklist demonstrations, batch 2

M16d serves the P1 scenario batches. The checklist pin is
`8f897bb3120968b3a75e4e5c24d4d30b14b2d4cc`.

The batch 2 manifest in commit `e5b1719` records 25 passing scenarios on clean commit
`098508473604b5a02377d2f0ea90b874815544a7`. The [current recording](runs/m16e-credential-boundary/manifest.json)
repeats all 25 scenarios.
The batch 2 run began at `2026-12-24T13:45:15Z` and finished at `2026-12-24T14:18:58Z` using 18.6 for PostgreSQL and Rust 1.97.1. The manifest SHA-256 is
`488b982992a15c51518a60d03ef9e05698f033b685b5575099354d64a66d6bdd`.
The batch adds 18 whole items and keeps the original nine whole.

| Required items | Before | After |
|---|---:|---:|
| Whole | 9 | 27 |
| Named partial | 34 | 33 |
| Cited partial | 114 | 104 |
| Open | 56 | 49 |
| Total | 213 | 213 |

| Recorded scenario | Exit | Wall s |
|---|---:|---:|
| `termination_episodes` | 0 | 88.528 |
| `operator_resolution_and_pagination` | 0 | 99.116 |
| `unrecorded_account_inventory` | 0 | 89.014 |
| `offline_release_and_migrations` | 0 | 94.744 |
| `operation_retention` | 0 | 141.026 |
| `operator_replay_after_retirement` | 0 | 91.032 |
| `retired_create_target` | 0 | 97.054 |
| `retired_delete_target` | 0 | 98.434 |
| `operator_operation_retention` | 0 | 100.206 |
| `startup_generation_fence` | 0 | 98.094 |
| `create_admission_receipts` | 0 | 99.037 |
| `operator_listener_hiding` | 0 | 97.301 |
| `caller_deletion` | 0 | 91.784 |
| `single_row_claim_race` | 0 | 76.438 |
| `startup_error_preservation` | 0 | 69.767 |
| `process_restart_before_claim` | 0 | 68.556 |
| `concurrent_customer_admission` | 0 | 67.395 |
| `customer_balance_read` | 0 | 66.704 |
| `lost_create_reply_advice` | 0 | 68.457 |
| `credential_replacement_receipts` | 0 | 68.913 |
| `channel_search_reconciliation` | 0 | 69.884 |
| `ambiguous_delete_reconciliation` | 0 | 77.073 |
| `pay_first_lost_mutation_replies` | 0 | 90.517 |
| `pay_first_lost_invoice_reply` | 0 | 6.176 |
| `lost_key_delete_reply` | 0 | 6.979 |

## CNF-7

| Clause | Witness |
|---|---|
| Non-admin customer header is ignored | `W4-wire-auth` sends the other tenant's header while using a spending bearer. The returned account is the authenticated tenant's account, and the two accounts differ. |
| Non-admin operator header is ignored | `w6_f2` presents a different tenant's header with the second operator's token and recovers the same receipt on the original authorized target. The receipt and business state stay identical. |

## CNF-9

| Clause | Witness |
|---|---|
| Retry and both episode reads return 404 to a tenant | `W4-complete-operator-hiding` sends tenant-authenticated POST retry, GET episode and GET episode list requests as active and pending callers. It requires HTTP 404 with `not_found` for each plain and query-qualified route. `w6_episodes` also sends all three tenant-bearer requests on the operator listener against a retained episode. |

## CNF-21

| Clause | Witness |
|---|---|
| Same key and byte-equivalent create body replay identically | `W4-create-admission-replay` freezes the JSON bytes and compares both 202 bodies while the engine is stopped. The complete tenant operation-ID query returns exactly the first ID. |
| Operator resolution replay | `w6_f2` repeats the same serialized resolution request while its receipt is live. The response is identical and the tenant still has only the original operation. |
| Other supported customer requests | `w6_delete` compares the queued delete response with its replay and reads exactly one delete operation. The deposit fixture checks equality of the mint response and its live replay. Create, delete and deposit share the fingerprint comparison in `State::receipt`. Recovery revocation follows the one-time credential replacement contract. |

## CNF-22

CNF-22 remains partial. The recorded set exercises create and resolution. A change to a live
deposit amount, episode retry reason, keep reference, or account status or billing record still
needs an independent mismatch witness.

| Clause | Witness |
|---|---|
| Same key with a different valid create body returns 409 | `W4-create-admission-replay` changes the hostname and observes HTTP 409 with `idempotency_mismatch`. A subsequent store read returns exactly the original operation. |
| Operator resolution with a different body returns 409 | `w6_f2` changes the resolution payload under the live key and checks HTTP 409 and unchanged operations. |
| Related customer requests | Deposit and delete use the same fingerprint refusal before their mutations. A delete's acknowledgement is its sole valid body member. `W4-wire-auth` separately checks that a changed request target conflicts. |

## CNF-24

| Clause | Witness |
|---|---|
| JSON member order alone changes | `W4-create-admission-replay` reverses the create object's members and serializes with the same spacing. The response replays against one operation. A deposit or delete request has a single permitted member. |
| Operator receipts remain canonical | `w6_f2` changes member order on a live resolution. It also repeats account status and billing records with reversed members against their shared operator receipt lookup. |

## CNF-26

| Clause | Witness |
|---|---|
| Two workers race one pending operation and one wins | `single-queued-claim-race` uses the two joined real Rust claims from the core probe. The first claim number belongs to the only queued ID and the other worker receives no claim. |

## CNF-30

| Clause | Witness |
|---|---|
| Startup leaves existing error intact | `w6_startup` writes the fixture error after interrupting a running create, then starts a fresh engine. The complete error equals the seeded error in the unmarked failure and marked unresolved branches. The provider remains held until after the check. |

## CNF-32

CNF-32 remains partial. The [batch 1 table](m16d-batch1.md#cnf-32) describes the baseline.

| Path | Witness or missing clause |
|---|---|
| Simulator create and delete | `w6_channels` and `w6_delete_evidence` count every received order or delete independently of its outcome through loss and reconciliation. |
| Temporary key upload | `W4-temporary-key-ownership` records the simulator registration request after reply loss. `test_cnf303_unbound_registrations_are_kept_and_reported` observes no duplicate registration or order over restart. |
| Temporary key delete | `test_cnf387_lost_delete_reply_and_stale_listing` counts received deletes following the dropped acknowledgement and a complete fresh listing. The stale-listing arm later sends another delete when the provider still advertises the absent registration. |
| Pay-first order, machine delete and key upload | `test_cut_off_mutation_reply` holds the reply at receipt or at a partial body, loses the process, and counts requests at the upstream HTTP parser through complete passes on the successor. |
| Pay-first renewal disable and invoice creation | The same cut-off case proves the side effects occurred before the held replies and counts every request through restart. `test_internal_pilot_paid_loss_without_invoice_reply` also expects a single received invoice request across all statuses during later resolution. |
| Rail invoice cancellation | A disposable rail control recorded two cancellation requests and one effect. The first request cancelled the fixture invoice and its reply was dropped. The watcher sent a second cancellation request before recording the flag. See `pvr-a6ct`. |

## CNF-33

| Clause | Witness |
|---|---|
| Full process restart between enqueue and claim | `w5_process_death` kills the API with the admission COMMIT waiting for synchronous acknowledgement. The committed operation is present with status `queued` and claim number zero before the successor runs. |
| Correct execution | The successor API replays the original operation. The engine succeeds with that ID and exactly one provider order. |

## CNF-59

| Clause | Witness |
|---|---|
| Deleted machine is tombstoned | `w6_delete` reads the retained machine row after the provider's gone outcome and checks `state=deleted`, a stopped meter and closed commitments. |
| Referencing operations still resolve | The customer's detail and list, original receipt and operator detail resolve to the same successful deletion. A later deletion of the already-gone machine settles without a mutation. |

## CNF-74

| Clause | Witness |
|---|---|
| Operator-only routes, especially retry, stay off the customer listener | `W4-complete-operator-hiding` enumerates the closed list and checks exact 404 on active and pending tokens, with and without query strings. Customer provider and offer projections remain scoped. The shared provider list omits operator status. |
| Hiding holds across methods | The case tests method-specific routes and OPTIONS and sees no customer CORS, business transaction, receipt or provider effect. |

## CNF-95

| Clause | Witness |
|---|---|
| A create with exactly one satoshi missing is refused | `W4-one-satoshi-short` uses the remaining balance after one genuine reservation. It compares the available and required satoshis returned in the refusal. |
| No provider call is made | The case counts received provider requests and queries the tenant's operation IDs before and after refusal. |

## CNF-107

| Clause | Witness |
|---|---|
| External identity is unique regardless of tenant or record path | `provider-machine-identity-unique` inserts a retained tombstone in a disposable transaction and then attempts a duplicate with the original tenant and, independently, with a different tenant. Both direct writes as the schema-owning role hit the account/external identity unique constraint. |

## CNF-110

| Clause | Witness |
|---|---|
| The failed attempt, including its error, stays byte-identical | `w6_episodes` captures every column serialized by PostgreSQL from a genuinely failed attempt with an error. It compares the full row before enqueue, after enqueue, and after execution of the fresh attempt. |
| Retry creates a distinct attempt carrying its stated reason | With the engine stopped the new ID differs from the failed ID and the queued operator attempt's `request` exactly equals the supplied reason body. |
| Ordinary settlement purges the live request | The engine settles the retry and the request column becomes SQL NULL. The reason is absent from the summaries, episode response, operation view and API/engine events. |

## CNF-150

| Clause | Witness |
|---|---|
| Balance, available and committed amounts are readable without a buying attempt | `W4-balance-one-snapshot` reads 115 sats of balance and available funds with zero committed before requesting a create. It compares the held snapshot's totals to its commitment rows and then reads the live reservation after a separate admitted create. |

## CNF-154

| Clause | Witness |
|---|---|
| Unresolved operation says retryable false | `W4-dropped-reply` independently observes the provider's acceptance and dropped reply, then checks both `retryable` fields on the unresolved operation. |
| Fresh keys are described as a second purchase | The [customer API guide](../docs/local-prototype.md#customer-api) states that a fresh create key requests a second purchase and points the caller to same-key replay. |

## CNF-163

CNF-163 remains partial. The two creates are sent together, but nothing holds the first inside its
transaction while the second arrives, so the case could pass without them overlapping in the store.
A witness that observes the second waiting on the tenant's lock is still needed.

| Clause | Witness |
|---|---|
| Two concurrent creates on one balance get one commitment and one insufficient-balance refusal | `W4-single-commitment-under-load` sends simultaneous HTTP creates under distinct keys. It observes 202 and 402, checks the exact error kind, and reads precisely one commitment of 80 sats. The balance cannot cover two such commitments. |

## CNF-178

| Clause | Witness |
|---|---|
| Reused key conflicts at a different target | `w6_g1_delete` sends the same body and key against another target and requires 409 with mismatch. `W4-wire-auth` observes the customer create target mismatch. |
| Duplicate JSON member is refused | `W4-wire-auth` sends a duplicate known `amount_sats` member with identical valid values and requires HTTP 400. |
| Integer above 2^53 is refused | The same case sends `9007199254740993` at the known amount field and requires HTTP 400. |

## CNF-190

| Clause | Witness |
|---|---|
| Recovery bearer revokes old spending bearer and issues a usable successor | `w7_credentials` uses the recovery bearer to obtain new generations, checks the replaced spending bearer is refused and checks the successor can read the balance. |
| Spending bearer cannot revoke itself | A spending bearer receives 401 on a valid revocation body and the stored credential generation stays unchanged. The malformed-body control also receives 401 before request validation. |

## CNF-196

| Clause | Witness |
|---|---|
| Enrolment ignores repeated idempotency header | The two signups in `W4-independent-signups` use fresh admission tokens with the same idempotency header. The handles, spending credentials and recovery credentials each differ. |

## CNF-203

| Clause | Witness |
|---|---|
| Replayed revocation returns 409 | `w7_credentials` checks the repeated recovery key both after a normal reply and after an acknowledged response is lost. |
| Receipt table contains no issued bearer | The case checks every idempotency record for the known fixture bearer's value and returns only the absence predicate. |

## Sensitivity controls

The controls used disposable PostgreSQL and loopback external fixtures. The missing retry reason
failed on unfixed code. The live create receipt checks each failed when an extra operation was
inserted after the response. The rail control failed on a second received cancellation request after
the first effect and lost reply.

| Clause | Deliberate break that reached the intended failure |
|---|---|
| CNF-9 | An operator-listener response exposed the authentication kind. |
| CNF-21, CNF-22, CNF-24 | A second create row was inserted after each receipt probe. A separate control inserted a second delete row, and another changed the retained operator fingerprint before reordered replay. |
| CNF-26, CNF-30, CNF-33 | The claim fixture returned two winners, the restarted row received a replacement error, and the operation surviving process death was given a claim number. |
| CNF-74, CNF-95 | The customer projection exposed operator status, and a provider read was sent during the one-satoshi-short case. |
| CNF-107 | Removing the unique constraint in the disposable schema let a duplicate external identity insert succeed. |
| CNF-110 | The unfixed reason was missing. Separate controls removed the seed error, reused the failed attempt ID, changed the pending state or failed row, retained the request after settlement, and copied the reason into the summary. |
| CNF-150 | The funded balance read reported zero. |
| CNF-163, CNF-178 | An extra commitment was inserted, and invalid JSON was replaced with a valid single amount member. |
| CNF-190, CNF-196, CNF-203 | The valid revoke probe used a recovery bearer, the second signup returned a duplicate handle, and a synthetic bearer was inserted into the receipt table. |

The archival test failed with the loopback-address masking removed. The passing test retained
the exact command-argument checks across the masked representation.

The pay-first request-count control sent a refused second order. The invoice count control sent a
second request that received a different status. A refused second key deletion also failed its count.
Two separate cutoff fixtures removed the renewal and invoice effects and reached their effect assertions.
