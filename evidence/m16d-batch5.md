# M16d scenario batch 5

Stage served is M16d of P1. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/10-conformance-checklist.md).
[D-143](../docs/decisions.md#d-143-one-tenants-cancellations-are-decided-in-turn) and
[D-145](../docs/decisions.md#d-145-no-floating-point-the-tenants-identifier-and-an-absence-that-is-recorded) record what changed in
the product.

The [current recording](runs/m16d-batch6/manifest.json) repeats every scenario of this page. The
manifest in commit `bdd8327` binds 99 passing scenarios to clean commit
`8d90c2b0808d6118b7496a7f1470452d158f595e`: the 73 of the previous recording, repeated because product code and
the pinned specification changed, and 26 more. The run started at `2026-12-28T21:26:09Z` and finished at
`2026-12-28T23:18:53Z` with PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`60db9493e469465225b9668d7dea0ae498cb6dfe3a9af6c0a67d07e09eaf9ed4`. The previous recording is
in commit `748ab99`.

CNF-1, CNF-2, CNF-8, CNF-10, CNF-11, CNF-14, CNF-15, CNF-19, CNF-23, CNF-27, CNF-79, CNF-85, CNF-86, CNF-90,
CNF-97, CNF-125, CNF-155, CNF-166, CNF-169, CNF-174, CNF-189, CNF-197 and CNF-274 are new as whole items. So are, in a
second group after them, CNF-78, CNF-91, CNF-179, CNF-237, CNF-242, CNF-247, CNF-286, CNF-292, CNF-324,
CNF-325, CNF-343 and CNF-377, which was added after the sort, and CNF-130 and CNF-176 by the text that the pin now has.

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

## CNF-78

| Clause | Witness |
|---|---|
| No action outside the allowlist | `w6_pending_surface`: every row of the pinned surface but four answers `not_activated`, before a payment and after one |
| Pending until the credited sum reaches the minimum | One payment of 60 satoshis leaves the tenant pending at a minimum of 100. A second one activates it. |

## CNF-91

| Clause | Witness |
|---|---|
| No floating-point type in a money path | The build has none anywhere. `clippy.toml` refuses `f32`, `f64` and the conversions into them, in every target. The one exception is the refusal of such a number in a request. |
| At the type level | `test_cnf1_cnf2_ci_steps_and_lint_gate` adds a function to the ledger that returns `f64`, and the lint fails with `use of a disallowed type` |
| The store | No migration and no statement of the source names a floating-point type. The search finds four planted ones. |
| The node of the operator | bitcoind writes an amount with eight places. The driver reads its digits: a unit test has every length, and the regtest deposits run through it. |

## CNF-179

| Clause | Witness |
|---|---|
| `observed`, `absent`, `abandoned` on a create | `w6_operator`: each is taken once and its repeat gets the same answer |
| `applied`, `not_applied`, `abandoned` on a delete | The same case. What did not happen releases nothing. |
| A form of the other kind is refused | `applied` and `not_applied` on a create, `absent` and `observed` on a delete: `400`, and the operation stays as it was |
| `absent` releases the commitment | It is closed with nothing reserved |
| A customer gets `404` | On both listeners for the resolution, and for the retry of an episode |

## CNF-237

| Clause | Witness |
|---|---|
| No read before the window is over | `w6_slow_delete`: the sweeps go on, and the first resolution read of the delete comes after the window |
| The machine as it was, read inside the window | The account pass reads it. The operation stays uncertain and the meter runs. |
| A read of the absence is not undone | A pass reads it gone, and the resolution read after the window shows it again. The delete ends as applied, at the instant of the absence. |
| The machine still there after the window | `not_applied`, and it is kept and metered |
| A sample wider than the declaration | Another delete of twelve seconds widens the window of one. No second delete is sent, and the declaration stays. |

## CNF-242

| Clause | Witness |
|---|---|
| Minting is refused `halted` | Both solvency tests, with the gate in the error |
| Unsettled invoices are cancelled, and a payment against one fails with the funds intact | `regtest_halt`: the payer's node gets a refusal, and its balance is what it was |
| A payment on the chain is credited | `test_open_outage_cost_neither_starts_nor_hides_a_halt`: 55 satoshis to an address given out before the halt |
| The deposit before, in and after it | `gate` is null, `solvency`, null. `cancelled` is false, true, true. `expired` is false throughout, and the rest of the reply is the same. |
| An expiry without a halt | Another deposit has `expired: true` and `cancelled: false` |

## CNF-247

| Clause | Witness |
|---|---|
| Made by the server | `w6_identifiers`: four field names for one are refused, and headers with one change nothing |
| Stated entropy | 122 bits of the system's random source ([D-145](../docs/decisions.md#d-145-no-floating-point-the-tenants-identifier-and-an-absence-that-is-recorded)) |
| Never twice, also after its tenant was deleted | A signup with 60 satoshis expires and is deleted. Its identifier, its deposit and its entry stay. The store refuses the identifier again to each role, and refuses to forget it. |
| Of the generator, not by samples | The one statement that gives an identifier out takes a fresh random one |

## CNF-286

| Clause | Witness |
|---|---|
| An order that succeeded and a resource that is gone | `w6_empty`, three times: the search finds the order, and the direct read finds nothing |
| Not resolved as observed | `absent`: no machine, no meter, no entry, and the commitment is closed |

## CNF-292

| Clause | Witness |
|---|---|
| A row for the late create | `w6_slow_listing`: the listing shows a create after more than five seconds, at a declared window of one. The row has the instant of the order and that of the read. |
| The next create waits as long | Its reply is held past the deadline of the call. The first read comes no sooner than the observed window after that deadline. |
| No restart, and the declaration stays | The same process, and the same descriptor |

## CNF-343

| Clause | Witness |
|---|---|
| Two tenants, two replicas, one offer | `w6_one_in_flight`: both creates have read the open offer when they ask for the account together. One is admitted. |
| The other gets a plain conflict | `409`, `state`, not retryable, no refusals, no `Retry-After`. It has no operation, commitment, receipt or entry. |
| The claim lasts | The engine is killed after the commit of step 8. Creates of both tenants lose on both replicas before the kill, after it, and while the restarted engine cannot tell the outcome. |
| The settlement releases it | After it a create is admitted. Each of these creates has a listing of that moment. |
| A product of a catalogue | The same two creates are both admitted |
| The end of the account | It is recorded on one replica while a create on the other has read the account healthy. The create is refused. |
| Extension against cancellation | `w6_interrupted_cancellation` has both orders |

## CNF-377

| Clause | Witness |
|---|---|
| The bound and its disclosure | `w6_throttled`: the offer has `{"throttled_no_overage_gb": 500}`, and says that traffic above it is throttled and costs nothing more |
| Of the account, and of the offer under a null entry | Both |
| Zero, negative and fractional | The service does not start on an account that declares one. An offer that reports one is not listed and not sold. |
| Unlimited | Still `"unlimited"`, with no text |

## CNF-324

| Clause | Witness |
|---|---|
| Zero, one and many matches on every channel | `w6_one_match`: two channels are declared, and the worker searches both after each accepted reply. None, two on one channel, and one on each leave the create uncertain, without a machine or an entry. |
| A failed and a non-authoritative search | On the second channel, with the match found on the first: uncertain |
| A failed confirming read, inside the visibility window | One that fails and one that finds nothing: uncertain. CNF-286 has the later reads. |
| One that is confirmed | The create succeeds by itself. Each uncertain one succeeds later, on the resource of its one order. |
| No automatic attachment of duplicates | The passes find the two again, after the window, and attach neither |
| A matched order in progress | Ten minutes later, at a negative window of one, the reservation is whole and nothing is resolved |
| A negative search | The reservation is released in full at its window, and the passes go on searching both channels. A complete search that finds nothing then ends the create as absent. |

## CNF-325

| Clause | Witness |
|---|---|
| Accepted, and the direct read or the search fails | `w6_unconfirmed`: the reply arrives, and the error says `accepted` |
| No debit yet, both reserved, both parked | 43 satoshis stay reserved, there is no entry, and the record has the native cost of the fee and of the unit |
| Observed with the reservation open | Two debits and their decrements, the machine, the end of the operation and of what it parks. The engine is killed before the first debit and before each decrement, and nothing of it remains. |
| Observed after the negative window | Two deficiencies, no debit. What the tenant has available changes only by the wind-down reservation, and that pays for neither. |
| Absent, by evidence | Without evidence there is no deficiency. The fee alone, the unit alone and both each record what the provider charged. |
| Abandoned | Both deficiencies, and the balance is whole |
| No unit | Nothing is parked for it. Observed has one debit and no reference, absent and abandoned have the deficiency of the fee alone. |

## CNF-130

| Clause | Witness |
|---|---|
| No request, no subscription and no entry after the expiry | `w4_watch_expiry`: neither the address nor the invoice of an expired deposit is in a read, in the running process or after a restart |
| A set that stays bounded | 60 deposits, minted as fast as four a second allow, each with a life of two seconds: no read has more than sixteen, and the last read has none |
| A late payment that is reported without such work | `regtest_expiry`: one read covers the wallet. A payment to an expired address, and one made before the expiry while both processes were down, are each credited once, and neither expiry moves. |
| A rail that is asked about each address | `w4_watch_expiry`: it is asked about neither, and neither payment is credited |
| The one read that closes the watch | An invoice is paid in its last moment, after its last ordinary read. It is credited once, one read follows the expiry, and no other does. An invoice that expired while no process ran is not asked for. |

## CNF-176

| Clause | Witness |
|---|---|
| Every example against the actual parser | `test_the_examples_of_the_contract_are_valid_input`: the 59 examples come from the pinned text by its hash. Each passes `wire::parse`, and the five bodies of writes with a validator of their own pass that too. |
| No placeholder | None has three dots |

## Still partial or open

Each clause below has no run. The rest of these items was not looked at again.

| Item | What is missing |
|---|---|
| CNF-32 | The release of an attachment, and the power call, are not built |
| CNF-152 | Nothing in the product closes an ordering channel for a second tenant (PRV-40) |
| CNF-171 | The top-up of a scheduled cancellation (LDG-63) is not built |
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
| A function that returns `f64` | `test_cnf1_cnf2_ci_steps_and_lint_gate` | The lint |
| Any form settles a delete | `w6_operator` | `absent` meets the store's guard instead of the validation |
| No visibility window | `w6_slow_delete` | A read inside the window ends the delete |
| A later read undoes the recorded absence, as before | `w6_slow_delete` | The delete ends as not applied, with the machine gone |
| Only the declared window counts | `w6_slow_listing` | The first read comes after 1.7 seconds, and the observed window is 6.8 |
| A cancelled deposit counts as expired | `test_funded_halt_needs_every_stress_input_to_clear` | `expired` in the halt |
| The caller's value becomes the identifier | `w6_identifiers` | The two tenants have the identifier that was asked for |
| The order's record is taken for the resource | `w6_empty` | A machine is attached |
| An absent create keeps its commitment | `w6_empty` | It is still open |
| The claim on a resource offer is not tested | `w6_one_in_flight` | Both creates are admitted |
| A claim for every offer | `w6_one_in_flight` | One of the two creates of a catalogue product is refused |
| The account's state is not tested at admission | `w6_one_in_flight` | The create of a terminated account is admitted |
| A limit of zero is one | `w6_throttled` | The service starts with it |
| The limit is not told | `w6_throttled` | The offer says `unlimited` |
| Only the first channel is searched at the settlement | `w6_one_match` | The second is not asked |
| The first of several matches is taken | `w6_one_match` | A create with two matches succeeds |
| The search's record is taken for the resource | `w6_one_match` | A create whose resource is gone succeeds |
| An order in progress counts as nothing found | `w6_one_match` | It is resolved as absent |
| An accepted order gives up its reservation | `w6_unconfirmed` | It is closed before the resolution |
| An open reservation counts as released | `w6_unconfirmed` | Two deficiencies instead of two debits |
| Evidence of one charge counts for both | `w6_unconfirmed` | Two deficiencies instead of one |
| A pinned example that no write accepts | `the_pinned_examples_are_valid_input` | The validator of the extension |
