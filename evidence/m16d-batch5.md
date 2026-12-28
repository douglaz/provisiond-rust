# M16d scenario batch 5

Stage served is M16d of P1. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/d0b97194366c17f3a0867c493d80725b7286a304/10-conformance-checklist.md).
[D-143](../docs/decisions.md#d-143-one-tenants-cancellations-are-decided-in-turn) records what changed in the product.

The catalogue declares the runs of this page. Their recording follows on the commit that holds them.

CNF-1, CNF-2, CNF-8, CNF-10, CNF-11, CNF-14, CNF-15, CNF-19, CNF-23, CNF-27, CNF-79, CNF-85, CNF-86, CNF-90,
CNF-97, CNF-125, CNF-155, CNF-166, CNF-169, CNF-174, CNF-189, CNF-197 and CNF-274 are new as whole items.

## CNF-1

| Clause | Witness |
|---|---|
| CI builds the project | The workflow runs by itself on each pull request. No step of it is conditional, and none may fail. |
| From a clean checkout | `test_cnf1_cnf2_ci_steps_and_lint_gate` clones the commit into an empty folder with a build folder of its own, and runs each step of the workflow there as it is written |
| No network-dependent manual step | No step needs a hand. The test gives them no package from the network either: cargo is offline, and Nix may not substitute. |

## CNF-2

| Clause | Witness |
|---|---|
| The declared gate passes on the declared source | `tools/check.sh`, the last step of the workflow, passes in the clone. It lints every target and feature. |
| With warnings as errors there are none | The same lint fails once an unused function is added to the clone |

## CNF-8

| Clause | Witness |
|---|---|
| Every write endpoint | `w6_unauthenticated_writes` takes the writes from the pinned list of routes, on the customer's and on the operator's listener |
| Rejected before a validation error can be observed | A body with an unknown field, one with wrong values and one that does not parse get the same answer, without a credential and with an unknown one. With a good credential the first two are refused for what they hold. |
| An enrolment | Its admission token is the credential. Without a good one every body gets `invalid admission token`. The body that does not parse got the parser's answer before this change. |
| Asking for an admission token | It needs no credential, and answers nothing but the token |

## CNF-10

| Clause | Witness |
|---|---|
| `1/../../other/endpoint` reaches the intended path, or is rejected | `test_cnf10_cnf11_cnf14_stored_ids_and_catalogue_secrets` stores it as a machine's identifier. Two account passes refuse it. |
| Asserted on the constructed address | The provider's own list of requested paths has none that it did not have before. The same holds for an encoded slash, two dots alone and a trailing space. |

## CNF-11

| Clause | Witness |
|---|---|
| `?` injects no query | `1?admin=true`, in the same test: no new address |
| `#` does not truncate the path | `1#fragment`: no new address |

## CNF-14

| Clause | Witness |
|---|---|
| The seven keys, inside objects and arrays, are redacted before storage | `test_cnf10_cnf11_cnf14_stored_ids_and_catalogue_secrets` puts them at three depths of the provider's catalogue. The stored offer has `[redacted]` for each and keeps the plain values beside them. |
| Nowhere else | A dump of the whole store and the logs of both services do not hold the value |

## CNF-15

| Clause | Witness |
|---|---|
| A successful reply that the driver cannot interpret | `test_cnf15_a_success_that_cannot_be_read`: the order is answered `200` with an identifier that is no number |
| Redacted before it reaches the operation's error | The error names the status and says that the data is invalid. The secrets of the reply, one of them in plain text under no telling key, are not in it, in the customer's view, in the store or in a log. |

## CNF-19

| Clause | Witness |
|---|---|
| A create without the declared capability is refused, with the driver's own flag permissive | `w6_offer_kinds`: `allow_orders` is true throughout |
| One listing with a virtual and a bare metal offer, and each declaration in turn | The other kind is refused `unsupported` with the missing capability, before the collected tail: with an old listing and with an unhealthy account as well. The declared kind passes. |
| An offer that is absent, or no listing at all | `offer_not_sellable`, with an unhealthy account named first. Cap and balance are not checked, nothing is written and the provider is not asked. |
| The declared kind with an old listing | The stale listing is the only refusal |
| The capability is removed before the claim | Refused by the kind that the operation kept, before the offers are read |
| That kind is missing or wrong | `incomplete_record`, before any request to the provider |
| The live offer has the other kind | Refused after the list alone was read, with a price that would be refused too. The commitment and the exclusion are released. |
| The live offer is absent | The same refusal and the same release |

## CNF-23

| Clause | Witness |
|---|---|
| Two tenants | `w6_one_key`: two machines are bought under one key. A repeat finds its own, though the bodies differ. |
| A tenant and an operator, and two operators | Two operators each retry an episode under that key: four requests, four records |
| Neither can observe the other | The histories, machines and balance of each tenant do not name the other's operations, and reading them is `not_found` |
| No internal error | No reply of the run has a status of 500 or more |

## CNF-27

| Clause | Witness |
|---|---|
| The second operation of one machine is put back and runs after the first | The `claims` case, `atomic-claim-machine-index`: it is `queued` again with its number unchanged, and is claimed once the first has ended |
| By the store's refusal | PostgreSQL's log has one violation of `operation_machine_running` |
| The defer of an old execution changes no row | `ENG-04`: the second execution stays `running` |
| Without the claim's number the same write changes the row | The product's own statement, with and without that term: no row, and one |

## CNF-79

| Clause | Witness |
|---|---|
| The state of the limits is not kept | `w6_no_caller_address`: four limits by address refuse a caller, and another address keeps its own allowance |
| No address reaches the store or the logs | The caller has an address of its own. A dump of the whole store, the output of both API processes and PostgreSQL's logs do not have it. |

## CNF-85

| Clause | Witness |
|---|---|
| Resolution performs no mutation | `w6_positive`: from the lost reply to the settlement the provider's journal has readings only. `test_cnf15_a_success_that_cannot_be_read`: four sweeps send the hosted provider `GET` requests only. |
| A driver whose search mutates fails | With one key deletion planted before the search, `w6_positive` fails on the journal |

## CNF-86

| Clause | Witness |
|---|---|
| A sweep attaches nothing while the operation runs | `w6_running_create` holds the order's reply after the resource exists. Three complete account passes and three sweeps see the resource. No machine, entry or search follows. |
| Its own execution attaches it | After the reply, with the same identifier |

## CNF-90

| Clause | Witness |
|---|---|
| The identifier is recorded when the provider returned one | `w4_provider_ambiguity`: the order's reply came and the reading after it failed. The operation is uncertain and keeps the identifier. |
| Resolution succeeds without it, by the correlator | `w6_positive`: the reply is lost. Nothing stored before the search names an identifier of the provider, and the machine is attached. |

## CNF-97

| Clause | Witness |
|---|---|
| No sequence of concurrent operations makes a balance negative | `w6_busy_tenant`: two buyers, two extenders, a deleter, a payer and the meter work on one tenant for as long as their requests last, and together ask for far more than there is. Each kind succeeds at times, and creates and extensions are also refused for the balance. |
| At any time | No snapshot of the store or answer of the API shows a balance, or a balance less its reservations, below zero. Every entry's own balance is the sum of those before it, and never negative. |

## CNF-125

| Clause | Witness |
|---|---|
| The four things that a pending tenant reaches | `w6_pending_surface`: a deposit, its own deposit, the handle, and the revocation right after the enrolment |
| Every other endpoint answers `not_activated` | Each row of the pinned list of routes: after the enrolment, after a payment below the minimum, and with the credential that the revocation gave |
| It sees what became of money below the minimum | The credit is in its deposit while it is pending. Another tenant's deposit is `not_found`. |

## CNF-155

| Clause | Witness |
|---|---|
| A tenant that has paid sees `active` on the handle, with no create tried | `w6_pending_surface`: the second payment completes the minimum. The tenant has no operation and no commitment then. |
| One that has not reaches the list only | As for CNF-125 |

## CNF-166

| Clause | Witness |
|---|---|
| No bound, a declared later one, a reported later one | `w6_sale_terms`: withheld from the listing. A create with the known identifier is refused with `offer_not_sellable`, with cap and balance not checked, nothing written and the provider not asked. |
| A bound no later than today is sold | Today's and an earlier one. Both reserve the same. |
| The earliest date adds nothing to what is protected, before and after a shorter date is read | The machine's date is moved back a month. Two derivations later the protected amount, the date and the commitment are the same. |
| An offer that was never listed | Refused the same way, and without a cap in the request only the balance is named as not checked |
| A listing older than its age | `w6_offer_kinds`: refused `provider`, retryable, as the only refusal, with nothing written and the provider not asked |
| A higher price inside the age | `w4_price`: admitted at the stored price, and the claim fails with `price_moved` |
| Each account is read within every interval with no request | `w4_listing_fresh` starts with an empty table |
| Not with a credential that was refused | `w4_listing_stop`: no read is scheduled, also after a restart |
| `read_at` is the instant of the dispatch | `w4_listing_publication` holds a reply for half a second. The stored instant is before the request reached the provider. |
| Two reads that end in reverse order | The product's own statement publishes the earlier read last and changes nothing. Without its condition it would replace the row. |
| A read that fails | The row is unchanged |

## CNF-169

| Clause | Witness |
|---|---|
| The date is derived with the protected amount subtracted | `w6_runway_rate` derives it again by hand for each writer of the date |
| The exhaustion path is taken while the rest covers the wind-down at the current rate | The price rises fifty times under a running machine. At the instant of the cancellation the rest covers the wind-down at the new price. |
| At that moment, and not at the end | The ledger up to the cancellation's own time is compared. The sweep that finds the date comes a moment after it. That moment is paid from the ten seconds of margin in the allowance (PRV-13b), and the test allows no more. |

## CNF-174

| Clause | Witness |
|---|---|
| The bearer token is compared with a stored hash, in constant time | `w6_enrolment_secrets`: the store has the hash. The test also reads that the comparison is the constant-time one, because no run can show it. |
| The raw token is in no log line, address or operation record | Not in a dump of the whole store, nor in the logs of both services and PostgreSQL, after a deposit, a purchase and a revocation |
| An unknown or malformed one fails before the body is parsed | Fourteen of them, with a body that does not parse, all get the same `authentication` answer. The exact token gets the parser's. |

## CNF-189

| Clause | Witness |
|---|---|
| The reply carries both secrets once | `w6_enrolment_secrets`: the same request again is refused and carries neither |
| They are stored hashed only | As for CNF-174 |
| Both work from that moment | A deposit is made and a revocation succeeds while the tenant is pending |
| The poll returns neither | Its whole answer is the status |
| Nothing is lost with the reply | The tenant has no entry in the ledger |

## CNF-197

| Clause | Witness |
|---|---|
| The sweep resolves with no worker | `w6_positive`: the claim's number is still that of the worker that is gone |
| An operator does | `w6_multiple`: the resolution succeeds while no engine runs, and the claim's number stays |
| Their guard is another one | With the worker's guard, a running operation, planted into the resolution, neither case ends |
| A worker's write against an operation that something else moved affects no row | `ENG-04`, a part of the `claims` case: the second execution has the operation, and the first one's writes find nothing |
| A worker's repeat of its own write affects one row and changes nothing | In the same case the revision and the time of the change stay. Without the branch for a repeat the case fails. |

## CNF-274

| Clause | Witness |
|---|---|
| The rate goes up between two increments | `w6_rate_moves`: 48 satoshis for four minutes, then 96 for the next four |
| It goes up inside one | The increment splits at the acceptance: 48 and 72 |
| The same move, then a kill before the tick | The process accepts both prices itself and is killed. The restart finds a third. The time is charged at the first two, split at the recorded instant. |
| Observed before a posting and accepted after it | Until the acceptance the old rate holds, and a restart repeats nothing. The entry keeps the time of the observation. |
| It goes down | 72, then 12: a smaller debit, never one that gives back |
| The clamp | 25 satoshis are due and 20 reserved. The entry has 20, a loss of `clamp_overflow` has 5, and the credit is that of the whole 25. `w6_exit` shows the same for the last posting of a machine, with the native cost divided. |

## Still partial or open

Each clause below has no run. The rest of these items was not looked at again.

| Item | What is missing |
|---|---|
| CNF-32 | The release of an attachment, and the power call, are not built |
| CNF-130 | "The service makes no request" after a deposit's expiry: the simulated rail reads each watched invoice once more, because one can be paid until its last moment |
| CNF-152 | Nothing in the product closes an ordering channel for a second tenant (PRV-40) |
| CNF-171 | The top-up of a scheduled cancellation (LDG-63) is not built |
| CNF-176 | One pinned example has three dots for a value. All 59 pass the parser, in the unit test `the_pinned_examples_are_valid_input`. |
| CNF-236 | The run with an attachment |
| CNF-271 | A cancellation that the provider only schedules is not built |
| CNF-275 | The exception branch of PRV-13c is not built |
| CNF-316 | A delayed first total: settlement writes it in its own transaction |

## Each clause broken once

Each defect below was built into a copy of the product, and the case failed on it for the reason named. The
unchanged copy passed every case.

| Defect | Case | What failed |
|---|---|---|
| The enrolment parses its body first, as before | `w6_unauthenticated_writes` | The body that does not parse has another answer |
| A pending tenant may read | `w6_pending_surface` | A listing answers |
| A key is looked up without its principal | `w6_one_key` | The second tenant gets `idempotency_mismatch` |
| The address, or the token, is traced | `w6_no_caller_address`, `w6_enrolment_secrets` | The value is found in the API's log |
| The body is parsed before the token is judged | `w6_enrolment_secrets` | The wrong credentials get the parser's answer |
| The capability is not checked | `w6_offer_kinds` | The create is admitted |
| Any bound is sellable | `w6_sale_terms` | An offer without a bound is listed |
| The account pass takes over a running create | `w6_running_create` | A machine exists before the order's reply |
| The search deletes a key first | `w6_positive` | The deletion is in the journal |
| The identifier of a reply is dropped | `w4_provider_ambiguity` | The operation lacks it |
| The balance is not checked at a create | `w6_busy_tenant` | No create is refused for the balance: the store refuses the row, and the request ends as an internal error |
| The unique index is dropped | `claims` | Both operations of one machine run |
| `read_at` is taken when the reply has come | `w4_listing_publication` | It is later than the request |
| A whole increment has the rate of its end | `w6_rate_moves` | One debit instead of two |
| Next to nothing is protected at the new price | `w6_runway_rate` | The rest at the cancellation is too small |
| The resolution has the worker's guard | `w6_positive`, `w6_multiple` | The operation stays uncertain |
| A settled write cannot be repeated | `claims` | The repeat finds no row |
| A tenant's cancellations are decided together, as before | `w6_outage_worker` | Both are running |
| A stored identifier is not checked | `test_cnf10_cnf11_cnf14_stored_ids_and_catalogue_secrets` | Another address is asked for |
| The catalogue is stored as it is read | the same | The secrets are in the offer |
| The reply's text is put into the error | `test_cnf15_a_success_that_cannot_be_read` | The secret is in the operation |
| A warning in the committed source | `test_cnf1_cnf2_ci_steps_and_lint_gate` | The last step of the workflow |
| A pinned example that no write accepts | `the_pinned_examples_are_valid_input` | The validator of the extension |
