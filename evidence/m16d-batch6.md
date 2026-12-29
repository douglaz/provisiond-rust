# M16d scenario batch 6

Stage served is M16d of P1. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/10-conformance-checklist.md).
[D-146](../docs/decisions.md#d-146-what-the-store-may-hold-about-a-person) to
[D-150](../docs/decisions.md#d-150-the-terms-of-a-provider-leave-core) record what changed in the product.

The [recorded manifest](runs/m16d-batch6/manifest.json) binds 121 passing scenarios to clean commit
`c5ee6d4364cb98d9e5738b05020d61518735be31`: the 99 of the previous recording, repeated because product code
changed, and 22 more. The run started at `2026-12-29T12:39:05Z` and finished at `2026-12-29T15:14:42Z`
with PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`91f9880136a2ae5908d3b05563a256c1b0ac5a1c7a9377d080a5dd31643398a0`. The previous recording is
in commit `bdd8327`.

CNF-18, CNF-55, CNF-56, CNF-70, CNF-80, CNF-82, CNF-144, CNF-149, CNF-188, CNF-191, CNF-217, CNF-220, CNF-284,
CNF-290, CNF-294, CNF-296, CNF-298, CNF-358, CNF-360, CNF-361, CNF-367, CNF-371 and CNF-373 are new as whole items.
For the rest of this page, the pilot's part is shown and the item stays partial.

## CNF-55

| Clause | Witness |
|---|---|
| Refused without the acknowledgement: omitted and `false` | `w6_ordering_off`: `400`, `invalid_request` with the field, not retryable. No row and no provider request. |
| Refused without the opt-in, with a new and an old listing, and with a balance too low | The same case: `501`, `unsupported` with the account and `provision_virtual`, not retryable, and no other refusal beside it. The provider list leaves the capability out. |
| The kind is kept | `request_summary` holds `machine_kind` |
| A replay of a create that was admitted before | Its stored result |
| Admitted, then switched off before the claim | `failed` at step 3 with the same error on both views, the commitment released, no debit, the hold on an offer that is one machine freed, and no provider request, not even for the offers. `test_stop_lever_refuses_queued_simulator_order` shows the same on the hosted provider. |
| The stored acknowledgement is removed before the claim | `failed` at step 3 with `/acknowledge_purchase`, and no provider request |
| With both, one order | The simulator records one order and one machine that costs money |

## CNF-70

| Clause | Witness |
|---|---|
| Where ceilings are enforced | [The runbook](../docs/runbook.md#operator-ceilings) says that the API enforces all eight itself, in the transaction that admits the request |
| What each integer is | Its two tables name each parameter and what it counts. The test fails when a ceiling is missing there, or when a start without one succeeds. |

## CNF-82

| Clause | Witness |
|---|---|
| The operation id where a free field exists | `W4-step8-acknowledgement` compares the correlator of the received `/order` request with the row as it was before the order |
| Otherwise the artifact of the operation | The hosted provider has no free field. `test_internal_pilot_payer_stop_and_cleanup` reads the row while the provider handles the order: it holds the registration of the key that the order names. |
| In the request that changes something, not in a later one | Both compare the received request, not a listing |

## CNF-149

| Clause | Witness |
|---|---|
| Every row of the surface table is a route, and every route is a row | `test_the_routing_table_is_the_pinned_surface`. Rows without a handler are named by the test. |
| Every endpoint that a requirement names is in the table, and every row has a requirement that names it | `tools/pinned_surface.py` takes the routes that the bodies of nine pinned files name outside the table. The test compares them with the routes, in both directions. A sentence that withdraws a route does not count. |
| The pairs of `DOM-13` against `WIR-20` | The same test |
| The values that requirements emit against `WIR-10a` | Each `requested_by: …` and `system_reason: …` of the text is in its enumeration |
| The two sets of `WIR-35` against the kinds that can wait for a resolution | They cover every kind but `refresh` and `suspend_tenant`, which never do |

## CNF-217

| Clause | Witness |
|---|---|
| It acquires no machine | `Harness.tenant_lock_traffic` reads every statement of every session when a case ends. The case fails when a claim is sent between the statement that takes a tenant's lock and the end of that transaction. A claim is what holds a machine. |
| It makes no provider call | `Component::external` refuses one while its component has a transaction, in every case. [CNF-298](../docs/conformance-map.md) has the run that provokes it. |
| It waits on no child operation | The only kind with children is `suspend_tenant`. This build admits none, and no claim takes one. |
| Over the traffic of the whole suite | The check is in the harness's own cleanup, so each case of each phase holds it. The recorded witness takes tenant locks and claims cancellations. |

## CNF-220

| Clause | Witness |
|---|---|
| The deployment states its longest hold | `hold_seconds`, one of the seven positive terms. An account without one is not sold. |
| `wind_down_cost` includes it | Without the term the same case ends with deficiencies |
| A cancellation against a machine that is held for so long | Another operation holds the machine for the eight seconds that the account states. The cancellation is not claimed before. All that is charged from its admission to the end of the machine fits in what was reserved, and no deficiency is recorded. Of the kinds that this build runs only a deletion holds a machine, so the holder is a row that the case writes. |

## CNF-358

| Clause | Witness |
|---|---|
| Both kinds of channel | An offer that is one machine, whose channel has a correlator, and a product of a catalogue whose channel has none. The first one stands for the auction channel. On both the order path uploads a key, so an early upload would show. |
| Killed in the read of the offers, after step 7, and with step 8 before its commit | `w6_kill_before_order`: the marker is null at each kill. After the restart: `failed`, an `internal` error that names the restart, retryable on the error and the view, the commitment released, no debit, the hold on the offer freed, and only the read of the offers at the provider. |
| With an error already recorded | It survives unchanged, and the view is not retryable |
| Killed after the commit, and after the order | The marker is unchanged, and the create waits for a resolution with its commitment open |
| The restore | `w7_step8_restore`: the backup is of a create that waits before step 8. The order goes through, the backup replaces the history, and both ends of the lost window are unknown with their reasons. The create waits for a resolution: after a start that was killed before its startup pass, and again when the freeze has lifted while the record is open. |

## CNF-360

| Clause | Witness |
|---|---|
| The reply of the commit is lost | `W4-step8-acknowledgement`: no key and no order before the repeat, and the whole row is the same after it |
| Another status, and another claim number | `w6_step8_guards`: no marker, no step 9, and the worker ends with the row as it was |
| The account changes after step 1: `credentials_rejected`, `account_unreachable`, `terminated`, on each channel | The same case: `failed`, `conflict` with `state` and retryable, or `account_terminated` and not retryable, on both views. The commitment is released, no marker is stored, and there is no key and no order. |
| Killed between the two halves of a restart's settlement | Neither is there. The next start commits both. |
| The guarded write takes no row | No money is released, and the ordinary write moves the create to `needs_reconciliation` |

## CNF-361

| Clause | Witness |
|---|---|
| Each of five errors in the read of the offers, on both channels | `failed` with that kind, retryable on both views, the commitment released, no debit, the hold on the offer freed, no key, no order and no search |
| A stop at each of steps 1 to 8, and after step 8 | `conflict` with `cut_off`. The one record lands before the exit. After step 8 the marker is set. |
| A stop while step 8 is in flight, and in its repeat after a refused and after a lost commit | The same, and no step 8 starts after the stop. The proxy sees each one. |
| Controls after step 9 has begun | A timeout of the key upload and of the order, and one with a marker that reads as null, all wait for a resolution. None has `never_sent`. |
| A failure between step 8 and step 9 | `failed` with the marker set. A restart there waits for a resolution: `w6_kill_before_order`. |
| The account ends between the lost reply and the repeat | `failed` with the marker of the first commit, `account_terminated` and not retryable |

## CNF-371

| Clause | Witness |
|---|---|
| One listed order has the create's fingerprint | The simulator holds one resource and one key of this create, and the reply was dropped |
| Unresolved, with escalation and no attachment | After two complete listings and a restart the create still waits, no machine exists, and no direct read was made. The startup summary names the operation, and an alarm the resource. |
| After the negative window | The commitment is closed, and the rest is unchanged |

## CNF-367

| Clause | Witness |
|---|---|
| A run for each write path of `OPS-50` | `w5_superseded` drives eleven paths: the startup pass, a create, a deletion, the passes for metering, runways, cancellations, open operations, one account, alarms and rates, and the refresh of the listings. An undisturbed run shows the transactions of each, and each kind of them that writes, or that permits a deletion at the provider, gets a run of its own. `w5_generation_record` has the record of a stop. |
| The generation moves without a second engine | One statement, while the first statement of the chosen transaction is on its way |
| It commits nothing | A digest of every table is the same afterwards |
| It logs "superseded" and exits non-zero | The alarm on standard error, and status 71 |
| No transaction repeats | No retry and no other transaction follows, and no provider request |

## CNF-56

| Clause | Witness |
|---|---|
| The settings on a freshly checked-out pooled connection | `fresh-pooled-settings-and-idle-check` reads ten settings, `synchronous_commit` and `synchronous_standby_names` among them, on a connection that the pool has just made. The migrations ran as another role, on another connection. |
| No walsender with the designated name, and two of them | `DB-05-zero` and `DB-05-duplicate`: the check of a new connection fails |
| A caught-up `pg_basebackup` walsender while the standby is stalled | `DB-05-non-designated`: its flush position is later than the one that the check needs. The connection is closed unused, and nothing falls back to it. |

## CNF-80

| Clause | Witness |
|---|---|
| No column identifies, locates or contacts a person | [The list](../tests/postgres/columns.txt) has every column of every table, and its head states the question that each one answered. `reviewed-columns` compares it with the migrated schema in both directions. |
| No column derives from the network path of the caller | The same list. `w6_no_caller_address` looks for the address and the forwarding headers of a caller in every table and every output ([CNF-81](../docs/conformance-map.md)). |
| A name or an address in a value that the specification asks for | The comment of an SSH key was the one that the service could remove, and it kept it until this batch. `w6_kill_before_order` sends a key with one and reads the stored request. |
| The carve-out for abuse statements | This schema has no such table, so nothing uses it |

## CNF-290

| Clause | Witness |
|---|---|
| Killed between a dispatch and its reply | `w5_accepted_lost`: `needs_reconciliation` after the restart |
| The late settled write of the old process | `w5_superseded` moves the generation while that write is on its way. It commits nothing, and the engine logs that it was superseded and exits with status 71. |
| A second engine while the first holds the lock | `second-engine-at-the-startup-lock`: no claim, no step and no new generation. It exits non-zero after the bound that it was given and not before. |
| The first one releases the lock | The second one was waiting, and starts |
| Ordinary loss of the connections | `engine-restarts-follow-the-deployed-policy`: each start fails with one connection and an alarm. The test is the supervisor here and takes the delay, the backoff and the limit from the deployed unit. The engine starts once the store answers. [The recorded deployment](w8/report.md) shows the unit itself. |
| A second claim against one machine | `atomic-claim-machine-index`: the index refuses it, and the `claim_number` of the refused operation is still zero |

## CNF-294

| Clause | Witness |
|---|---|
| The reply of a settled-state write is lost | `ENG-06`: the repeat reports its one row, `revision` and `updated_at` stay, the money is posted once, and the worker goes on. `ENG-04` repeats the settlement and compares the same columns. |
| The reply of a marker write is lost | `W4-step8-acknowledgement`: the whole row is the same after the repeat, and the create goes on to one order |
| The reply of a defer is lost | `defer-reply-and-settlement-timeout`: the repeat affects no row, and the same worker claims the next work |
| A server-side `statement_timeout` | The same case: the first try is cancelled by the server, and the one repeat finds the row `running` and settles it |
| The store refuses past the bound | `store-retry-lock-timeout-exhaustion` and `w5_accounting_failure_run`: one alarmed exit that is not zero, and no second provider call. The restart classifies the row. |
| A sent COMMIT waits for the standby longer than the bound, and its reply is lost | `w5_accounting_syncrep` and `w5_accounting_reply`: that wait is not charged, the checkout is kept until the reply is lost, and the retry goes on |
| A gap in the observation | `w5_accounting_mixed` and `w5_accounting_unavailable`: a gap is charged |
| Chargeable time past the bound | `w5_accounting_failure_run`: one alarmed exit on that attempt, one purchase and one settlement through the restart |
| The meter behind the lock of a tenant | `test_ticks_restart_and_exit_charge_each_second_once`: the pass repeats as a whole transaction, the engine leaves at the bound, and nothing was charged until the next start |
| The reply of a claim is lost | `ENG-03`: the engine exits and claims nothing more |
| The client deadline, and an abandoned connection | The store refuses to open with a client deadline under one of the server timeouts, so every run holds this. `precommit-abandon-failure-cancellation`: the next user gets another session. |

## CNF-296

| Clause | Witness |
|---|---|
| A read session that was checked before the stall goes on | `DB-01-independent-client-pools`, and in the real API `w5_retained_checkouts` |
| An engine write and an API write both wait in `SyncRep` | `w5_retained_checkouts`: both backends are in that wait at once |
| The alarm | The engine writes one line for each stall and goes on waiting. There was none until this batch ([D-147](../docs/decisions.md)). |
| A contending engine write | The charge of the meter waits for a tenant whose create waits for the standby. It is repeated whole, and the engine exits with an alarm at the bound. |
| Every write checkout waits, and the callers disconnect | `w5_retained_checkouts` with a write budget of one: the backend and the checkout stay, a further write is `overloaded`, and a read succeeds. The three `DB-02` records of `commit_lifecycle` show the same of the store library. |
| The funding request is sent again after the recovery | The same deposit and the same payment hash |
| The rail replays its settlement | Seen again after a restart of the API, and credited once |
| `synchronous_commit` on a fresh connection | [CNF-56](#cnf-56) |

## CNF-298

| Clause | Witness |
|---|---|
| Every periodic component and a full worker set | `w6_fleet`: 36 machines, where a batch has 32, and three workers that all wait for the provider. The meter, the rates, the solvency check, the runways, both cancellation sweeps, the offer listings, the account pass and the resolution pass all run meanwhile. The pool has its stated size. |
| No component waits for a second connection | No checkout waited, and no component asked for a transaction beside its own |
| No provider, rail or rescue-host call within a transaction | `Component::external` is the only way to such a call and refuses it while its component has one. `ENG-08` provokes the refusal for each of the three. |
| A transaction that is left open | `idle-transaction-ended-by-the-server`: the server ends it at `idle_in_transaction_session_timeout`, and its commit fails |
| An API replica runs no component of the ledger | The proxy sees the statements of the meter, the rates and the solvency verdict from sessions of the engine only |

## CNF-373

| Clause | Witness |
|---|---|
| The write checkouts are full, and no commit is reported | `w5_retained_checkouts` ([CNF-296](#cnf-296)): the caller gets no answer, and the commit counts only after the standby is back |
| A new request at the bound | The same case: `overloaded` before its transaction, with no receipt and no provider request |
| The client process exits and its backend stays | `DB-03`, and `w5_process_death` with the real API: the old backend still waits and belongs to no live pool |
| Replacements with their check held or refused | `w5_process_death`: two bounded attempts, each with its backoff, fail closed |
| The restart policy | `engine-restarts-follow-the-deployed-policy`: one connection for each start, a growing delay, an alarm each time, and no start after the limit |
| All connections are taken, those of an observer too | `w5_accounting_saturation`: no progress and no new observer, which counts as an outage. The 2000 ms checkout alarm is written. |
| No single `SyncRep` backend is cancelled | The recovery uses the control of the standby only. The proxy saw no cancel request, and the old backend finishes by itself. |
| A purchase that the provider accepted, whose reply was lost with the process | `w5_process_death`: it waits for a resolution with its commitment open, and the provider has one order |
| A recovery that replaces the history | None does here. [CNF-365](../docs/conformance-map.md) is the case that does. |

## CNF-18

| Clause | Witness |
|---|---|
| Each declared capability has a path, for each driver | One table for each of the two drivers. `test_msat_btc_order_keeps_its_own_cost_and_key_through_retention`: `list_offers`, `provision_virtual` and `delete_machine` of the hosted provider, by its own requests. `test_declared_offer_terms`: the same three of the simulator. `w6_offer_kinds`: `provision_bare_metal`, which only the simulator has. |
| Each implemented operation has its capability declared | The table has every operation of `DOM-10` that this build runs, and both tests compare it with the declaration in both directions |
| A declared ordering channel is searched | The simulator declares two, and both are listed. The one of the hosted provider is listed too. |
| Each channel has its own validated order budget | The table compares the budget of each channel. `dom16_disabled_account_keeps_read_and_delete_capabilities` refuses one without a positive limit. |
| A declared evidence source is read | The read of the machine after its delete |
| A declared surviving attachment kind is listed | Neither driver declares one, and both say so with an empty list |
| The other fields of `PRV-44` | The declared cancellation date is the one that was sold. The traffic bound and the billing unit reach the quote and the charge. The visibility window has its declared length and says that it is unmeasured. |
| A field with nothing to declare says so | The table compares each value and fails when a field is absent |

## CNF-284

| Clause | Witness |
|---|---|
| One attempt and an escalation | `w6_e2_order` counts the requests for a refusal in each kind of call |
| Concurrent reads | `w6_credential_stop`: two accounts share the credential. The resolution search, the account pass and the offer refresh all wait for the first reply. The provider received one request. Both rows read `credentials_rejected`, each account has its alarm, the third account goes on, and a delete fails without a request. |
| Prevented read of a create | `test_refusal_under_two_credentials` on the hosted provider: the account pass is refused while the accepted order waits for its next read. That read ends in the local error without a provider status. The create waits for a resolution with `accepted: true` and its commitment open. |
| Prevented read of a delete whose reply was lost | `w6_credential_stop`: the resolution pass had already taken the delete when the refusal came. The provider received no read for it, and its error, its evidence and its money did not change. |
| The stop is written once | The status rows are the same after two more passes |
| Restarts | Five restarts and a replaced credential send nothing. After `healthy` the passes complete. A second refused credential gives one more refusal. A kill between the refusal and its record gives one request at the next start. |
| The record over a stop | `account_unreachable` is refused, and `terminated` is accepted and stands |
| The four interleavings of the write | `terminated` during the write, a rollback with an operator record before the repeat, a lost acknowledgement with a later `healthy`, and a repeat of an engine that was superseded |
| Two different refused credentials | The second start of `test_refusal_under_two_credentials` presents another key. The stored row, both log events and the alarm differ only in times and identifiers. |

## CNF-191

| Clause | Witness |
|---|---|
| A freshly activated tenant has an account, recorded durably | `w6_late_assignment`: the row is written in the transaction that activates the tenant |
| Where no account is healthy | The tenant is active without one, and an event names it |
| Killed after `healthy` was recorded and before the assignment | The engine is held at the start of its pass, both accounts are recorded, and it is killed. Nothing is assigned. The next start assigns each waiting tenant, and nothing tells it to. |
| Successive tenants are spread | After each assignment the two accounts differ by one tenant at most, and so after the late ones |
| An account that is no longer healthy | Its tenants get the other one |

## CNF-188

| Clause | Witness |
|---|---|
| `account_unreachable` leaves the commitments open | `test_only_the_accounts_own_creates_wait`: the commitment of a delivered machine stays open |
| `credentials_rejected` leaves them open | `test_kill_after_the_payment_evidence`: the hosted provider refuses the credential while a paid order waits, and the order keeps its commitment |
| The carried exposure is an operator deficiency | Both tests read one `account_loss` record for each open commitment, with its subject, amount, currency and rate. A second loss adds none. The ledger is the same before and after. |
| Only a confirmed termination closes them | `test_only_the_accounts_own_creates_wait`: `terminated` closes each open commitment and reports their number |
| A create that is claimed meanwhile | It was admitted on a healthy account, and the first pass had completed. After the status it is claimed once, fails without a request and releases its own commitment. |
| The separate run with the pass held | A listing that fails holds the pass. The create is the oldest available operation, and a delete behind it is claimed. The create is still `queued` with claim number zero, and its commitment is open. |
| Against `SEC-46` itself | Each row of its table is one step here: `healthy` before the loss and after it, the two states that retain, and `terminated` |

## CNF-16

| Clause | Witness |
|---|---|
| No private key in a log line, a result or an error | `w6_enrolment_secrets` sends one in place of a public key. The refusal names the field alone. The logs of the services and of PostgreSQL and the whole store do not contain it. |
| A secret in a reply of the provider | [CNF-10 and CNF-14](../docs/conformance-map.md): `test_cnf10_cnf11_cnf14_stored_ids_and_catalogue_secrets` searches the same places |

The pilot part is shown. Not shown: a rescue password. This build has no rescue session.

## CNF-20

| Clause | Witness |
|---|---|
| A create of a kind that is not declared | `w6_offer_kinds`, at the request and at the claim, each with the account and the capability |
| A deletion that is not declared | The same case: `unsupported`, and no operation |
| A listing that is not declared | `journey_multi_provider`, and `CNF-364-claim-list-offers-capability` at the claim |
| The verbs that no driver has | `W4-complete-operator-hiding`: a power action and the abuse cases |
| Capabilities and the machine read work | `w6_offer_kinds` reads the machine on the account that declares only its listing. [CNF-18](#cnf-18) reads the capabilities. |

The pilot part is shown. Not shown: the refresh of a rescue session. This build has none.

## CNF-34

| Clause | Witness |
|---|---|
| The field of the caller | `w6_ordering_off` removes `acknowledge_purchase` from the stored request: `invalid_request` with `/acknowledge_purchase`, not retryable, the same on both reads |
| A field that the admission wrote | `W4-accepted-offer-record-validation`, five fields: `conflict` with `incomplete_record`, retryable, the same on the view |
| What a failed one leaves | Both: `failed`, no provider call, the commitment closed at 0 and no debit |
| A complete create | Both cases sell one under the same terms, and it is delivered |

The pilot part is shown. Not shown: the cases of an install.

## CNF-54

| Clause | Witness |
|---|---|
| A delete without the acknowledgement | `w6_delete`: `invalid_request`, and no operation |

The pilot part is shown. Not shown: an install.

## CNF-69

| Clause | Witness |
|---|---|
| A loop that acknowledges everything stops | `W4-durable-ceiling-restart`: three creates and three deletes past the limit, each refused |
| Kind and details | Both cases: `ceiling_exceeded` with the ceiling, the limit, the interval and the time to wait |
| After the fingerprint | A replay of the last accepted create and delete returns its stored result |
| Before any write | No operation, commitment or receipt is added |
| The spend ceiling | `W4-exhausted-spend-precedence` |
| A cancellation by the system | The tenant has spent its only destruction. The system still cancels the machine that the suspended tenant leaves, and the counter stays. |

The pilot part is shown. Not shown: the ceiling on imaging. No machine is imaged.

## CNF-257

| Clause | Witness |
|---|---|
| The recorded list, whatever the offer says now | `w6_operator`: the offer has another list when the operator attaches the machine. The machine has the one of the create. |
| The view always has the list | The same machine shows `[]`. The column cannot be null. |

The pilot part is shown. Not shown: the refusal of an install that names an absent strategy.

## CNF-279

| Clause | Witness |
|---|---|
| `applied` and `not_applied` for a delete whose reply was lost | `w6_operator`: both are accepted while the marker is set. `applied` closes the commitment, and `not_applied` changes no money. |
| Both refused on a create | The same case, `invalid_request` |
| A retry's marker starts unset, and that of the old attempt stays | `w6_episodes` reads the new row before its claim and compares the whole old row |
| The marker outlives the payload | `w6_operator`: the request is gone and the marker is the same |

The pilot part is shown. Not shown: an install, a rescue exit, a power action, reverse DNS and the release of an attachment.

## CNF-288

| Clause | Witness |
|---|---|
| No route back to `queued` | `w6_episodes` reads the source: two statements write that state, and each of them asks for `running`. The routes that a customer and an operator have are in [CNF-179](../docs/conformance-map.md) and [CNF-151](../docs/conformance-map.md). |
| What a restore does to a delete | `w7_step8_restore`: the delete had settled after the backup, so the restored row is queued. It runs again and succeeds, and the provider deleted one machine once. |
| `retry` on a stalled episode | `w6_episodes`: a new attempt in the same episode, and the failed row does not change |
| `retry` on another one | The same case, `conflict` with `state` |

The pilot part is shown. Not shown: an install, a rescue inventory, a power action, reverse DNS and a suspension.

## CNF-289

| Clause | Witness |
|---|---|
| The summary of a create after the purge | `w6_enrolment_secrets` buys a machine with its own hostname, key, user data and labels. The stored request is gone, and the summary has none of them. Its fields are exactly the listed ones. |

The pilot part is shown. Not shown: the summary of an install.

## CNF-354

| Clause | Witness |
|---|---|
| No path that the pilot sells leaves a billable attachment | `test_declared_offer_terms` and the hosted provider in [CNF-18](#cnf-18): both drivers declare an empty list of surviving attachments, and the test compares it with the table. A virtual machine is ordered with its address and is one subscription. |

The pilot part is shown. Not shown: the paths of other providers.

## CNF-31a

| Clause | Witness |
|---|---|
| A 4xx before acceptance is `failed` | `test_every_error_kind_of_a_create`: each kind on `/order` with `accepted: false` |
| A failure after acceptance waits for a resolution | The same case: every kind, a 4xx too, on each of the two reads that follow the order |
| A 5xx, a network error or a timeout after step 9 begins | The same case, with the acceptance known to be false and unknown |
| Except a request that never left | `test_never_left_create` |

The pilot part is shown. Not shown: the rows of an install.

## CNF-31b

| Clause | Witness |
|---|---|
| Every kind has a class for a create and a deletion | `test_every_error_kind_of_a_create` and `test_every_error_kind_of_a_deletion` send each kind of `DOM-17` that a driver can answer |
| The create on both sides of step 9 | The first of them: `/offers` before it, and `/order` and the two reads after it |
| The deletion before and after its marker | The second: an error of the engine before the marker is `failed`, and the same kinds after it follow the acceptance |
| With and without the statement that nothing left | `test_never_left_deletion`, `test_never_left_system_cancellation`, `test_never_left_create` and `test_never_left_pay_first_create`, each for `network` and `timeout` |
| What the statement does not change | `cnf31b_the_statement_settles_only_a_transport_failure_without_acceptance` |
| No failed operation is repeated by itself | Each case counts one request |

The pilot part is shown. Not shown: an install, a rescue inventory, a power action, reverse DNS and the release of an attachment.

## CNF-238

| Clause | Witness |
|---|---|
| The provider says that the machine is already gone | `test_delete_acceptance_survives_recording_errors`: the hosted provider answers the deletion with `404`. The operation succeeds, the machine is recorded as gone and the commitment closes at 0. |
| By the code and not by the text | The driver maps the status alone. The reply of the fixture has no message. |
| A machine that the store already knows as gone | `w6_delete`: success without a request |

The pilot part is shown. Not shown: a surviving attachment. No path that is sold has one ([CNF-354](#cnf-354)).

## CNF-245

| Clause | Witness |
|---|---|
| Pagination | `w6_account`: the simulator lists two machines to a page. The pass finds the third and later ones, and a listing that ends early records no absence. |
| Yields when it is rate limited | `test_only_the_accounts_own_creates_wait`: a throttled listing ends the pass |
| Does not delay the work of a caller | The same case: the create of another account and the deletion of this one finish meanwhile |
| Reads by the index of `STO-17` | `w6_account`: the index leads with the account |
| An unrecorded machine is only reported | `w6_account`: three of them, each named in an event and none attached or deleted |

The pilot part is shown. Not shown: the deletion of an imported image. No path imports one.

## CNF-303

| Clause | Witness |
|---|---|
| Kept while the operation is open | `test_cnf387_complete_pass_deletes_owned_keys_and_reports_the_rest`, and `test_internal_pilot_payer_stop_and_cleanup` on the hosted provider |
| Deleted by a complete pass once settled and bound | The same two |
| Kept and reported when nothing binds it | `test_cnf303_unbound_registrations_are_kept_and_reported` and `test_cnf303_kill_before_key_binding` |
| A failure before acceptance | `test_never_left_pay_first_create`: the key that was uploaded waits for the complete pass, which deletes it |

The pilot part is shown. Not shown: rescue keys, and the cases of Robot, Cloud and DigitalOcean.

## CNF-323

| Clause | Witness |
|---|---|
| A refused read after acceptance decides nothing | `test_every_error_kind_of_a_create` and `test_every_error_kind_of_a_deletion`: each kind on a read after the accepted mutation. The operation waits, is not retryable and sends no second mutation. |
| The search and the direct read of a create | Both are refused, one after the other |
| The answer that the goal is reached | [CNF-238](#cnf-238) |
| A rejection before acceptance, a transport failure, and an unknown acceptance | The same tables, with `test_never_left_create` and `test_never_left_deletion` for the statement that nothing left |
| A timeout while an accepted order is polled | The message warns that the order may still be pending, and it is there for no other kind |

The pilot part is shown. Not shown: an install, a rescue inventory, a power action, reverse DNS and the release of an attachment.

## CNF-362

| Clause | Witness |
|---|---|
| Stopped before the mutation | `w5_stop_record` for a create and `w6_interrupted_cancellation` for a deletion: `failed` with `cut_off` |
| Stopped after dispatch, before a status | `test_cut_off_mutation_reply` for the order and the deletion: it waits for a resolution, with the attempted kind and without an acceptance |
| Stopped after the status and within the body | The same case: `accepted: true` |
| The control on the key upload | The same case: no order is sent |
| The record is not cancelled by the stop | `test_stop_preserves_accepted_unrecorded_mutation` and `w4_live_stop` |
| Bound and later stop | `w5_stop_record` and `stop-record-exits` |

Shown for a create and a deletion. Not shown for the pilot: a record that meets only serialization failures until the bound, and each of the two bounds in turn the shorter one. Not shown: an install, a rescue inventory, a power action, reverse DNS and the release of an attachment.

## CNF-366

| Clause | Witness |
|---|---|
| (i) The loss during `execute` | `ENG-02`: a cut-off `conflict` for the create, by its row |
| (ii) The loss while a settlement repeats | `ENG-02`: the create succeeds and its money posts once |
| (iii) The loss while a stop record repeats | `ENG-02`: the record lands within its first bound |
| (v) The store refuses past the bound | `stop-record-exits` |
| No claim after the loss | `ENG-02`: the process ends with its status after the records |

Shown for a create in the cases (i) to (iii) and (v). Not shown for the pilot: a deletion in each case, a later stop after the loss (iv), and a create past its confirming read (vi). Not shown: an install, a rescue inventory, a power action, reverse DNS and the release of an attachment.

## CNF-144

| Clause | Witness |
|---|---|
| No module under `core` names a provider | `python3 -B tools/boundary.py` searches the whole text of each file of the layer, comments and unit tests too. The names are those of `08-provider-notes.md` and of each driver. |
| None branches on one | The same check refuses a read of `kind` on an account or an offer in this layer, and a path from `core` to the layer `terms`. What a driver declares is all that `pricing` reads. |
| No constant is a commercial term of a provider | Every number and every named constant in the code of `core` is on a list that says what it is: decimal places, satoshi conversions, statuses, field lengths and page sizes. Any other is refused, such as a month or an hour in seconds. |
| Asserted against the source | The check reads the files. `test_the_source_check_refuses_each_planted_change` runs it, with one planted line for each rule. On the source before this change it fails 25 times. |

## Still partial or open

`docs/open-items.md` lists every item that is not whole. For the twenty items that the first pilot needs in part, the
tables above are the pilot's part. Two of them still lack a clause there, named in their tables: CNF-362 and CNF-366.
These five need work or a decision, not a verb that the first pilot leaves out:

| Item | What is missing |
|---|---|
| CNF-57 | The backfill of a populated earlier release: there is no release before the first |
| CNF-175 | The reference client that accepts a reply with one more field: this repository ships none |
| CNF-241 | Both races on a `per_order_key` channel: the hosted channel declares `correlator: none` and uploads a key for each order |
| CNF-329 | The enforced cadence of the resolution read (`pvr-zady`) |
| CNF-365 | The certified upper endpoint of a loss (`loss_end_at`): nothing stores one |

## Each clause broken once

Each defect below was built into a copy of the product, and the case failed on it for the reason named. The
unchanged copy passed every case.

| Defect | Case | What failed |
|---|---|---|
| A restart ends a create without asking for its licence | `w6_kill_before_order` | The create with a licence does not wait for its resolution |
| The licence is not stored before the order | `w6_kill_before_order` | A commitment is given back for a create that may have ordered |
| The restart overwrites a stored error | `w6_kill_before_order` | The error is another |
| The settlement asks for no status, or for no claim number | `w6_step8_guards` | The settlement that came too late is not refused |
| The account is not checked again before the order | `w6_step8_guards` | The order is sent |
| A settlement in two transactions | `w6_step8_guards` | One of its writes survives alone |
| The commitment is released without the operation's row | `w6_step8_guards` | It is closed after a refused settlement |
| Every failure counts as sent, or none does | `w6_failure_before_order` | The create ends in the other status |
| Step 8 begins again after a stop | `w6_failure_before_order` | It is refused, and not left out |
| An order for a terminated account | `w6_failure_before_order` | It is sent |
| A machine is attached by its number alone | `w6_standard_channel` | The ledger has a debit |
| The switch is not read at step 3, or the acknowledgement not at admission | `w6_ordering_off` | The create goes on |
| The generation is not compared, or a superseded engine goes on | `w5_superseded` | It writes, or begins another transaction |
| A restored create counts as an ordinary restart | `w7_step8_restore` | It ends as failed, with its order at the provider |
| The repeat of step 8 writes the row again | `w4_ack` | The row has moved |
| The order carries another correlator | `w4_ack` | It is not the operation's identifier |
| The claim is taken inside the tenant's lock | `w4_ack` | The claim waits for the lock |
| The row does not name the order's key | `test_internal_pilot_payer_stop_and_cleanup` | The provider sees an order whose key the row does not hold |
| The hold is left out of the reserve | `w6_waiting_cancellation` | The reserve does not cover the wait |
| A route, or a word of a closed set, that no requirement has | `api::routes::tests` | The comparison with the pinned text |
| A ceiling that the runbook leaves out | `ceilings_have_no_default` | The runbook's table |
| Two reads of the pending subjects | `w6_bad_subject` | One subject is alarmed twice |
| A column that nobody reviewed | `migrations` | Its name |
| A key is stored with its comment | `w6_kill_before_order` | The comment is in the table |
| The start does not ask who holds the lock, or does not wait for it | `generation` | The second engine starts, or ends at once |
| A failed start is not alarmed | `generation` | The alarm |
| The meter has no connection of its own | `w6_fleet` | It waits for one |
| The API writes the verdict of funding | `w6_fleet` | The API's sessions run a component of the ledger |
| A longer idle bound | `external` | The transaction lives longer than declared |
| A stalled standby is not alarmed, is alarmed again, or is waited for without a bound | `w5_retained_checkouts` | The alarm, its number, the exit |
| A deposit is not replayed after its lost reply, or is credited again | `w5_retained_checkouts` | The replay, the credits |
| A repeated defer has no status guard | `claims` | It changes a row |
| A timeout of a statement is not repeated | `claims` | The command fails |
| A purchase of a dead process is given back | `w5_process_death` | The create does not wait for its resolution |
| The meter's stall has no bound | `test_ticks` | The engine goes on |
| A read that was prevented counts as evidence, or is sent | `w6_credential_stop` | The operation has evidence, the provider a request |
| The stop refuses to end for a terminated account | `w6_credential_stop` | The answer is `409` |
| The credential is in the event | `test_refusal_under_two_credentials` | The event has another form |
| Only the first channel is searched | `test_offer_journey` | The declaration does not match what was seen |
| A term is left out of the declaration, or a capability is not declared | `test_msat_btc` | Its name |
| A call budget is not validated | `dom16_disabled` | The configuration is accepted |
| No tenant is assigned later, all to one account, or an unhealthy account counts | `w6_late_assignment` | The assignments |
| The loss of an account records nothing, records again, or closes the commitment | `test_only_the_accounts_own_creates_wait` | The records, the commitment |
| A driver does not tell what it carries | `test_kill_after_the_payment` | The record |
| A raw key is logged | `w6_enrolment_secrets` | It is in the API's log |
| The view shows the offer of today | `w6_operator` | The strategies differ from the purchase |
| A resolution clears the time of the order | `w6_operator` | The time is gone |
| A defer writes `queued` from any status | `w6_episodes` | The statement has no status guard |
| Destructions have no ceiling, or the product's own count | `w4_ceilings` | One more is accepted, or the count is higher |
| The capability to delete is not checked | `w6_offer_kinds` | The deletion is admitted |
| A restored deletion of a machine that is gone is sent again | `w7_step8_restore` | The second deletion |
| The external identifier is unique across accounts | `w6_account` | The index |
| A machine that is gone is an error | `test_delete_acceptance_survives` | The deletion waits for a resolution |
| A term of the hosted provider in the core | `tools/boundary.py` | The name, the constant or the read of `kind` |
| A pass's assignment has a transaction of its own | `w5_settlement_blocked` | Its connection waits beside the blocked settlement |
