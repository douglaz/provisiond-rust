# The credential boundary and what operators do on the record

Stage served is M16e of P1, part 3. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/d0b97194366c17f3a0867c493d80725b7286a304/10-conformance-checklist.md).
The choices are in [D-131](../docs/decisions.md#d-131-the-credential-boundary-in-the-code).

The [current recording](runs/m16d-batch6/manifest.json) repeats every scenario of this page. The
manifest in commit `8214b97` records 66 passing scenarios on clean commit
`bb219894d279dfa65da1263de324193b70e37cb8`: the 59 of the previous recording, repeated because one
manifest covers all whole items, and seven more. The run started at `2026-12-26T13:26:04Z` and finished
at `2026-12-26T14:01:15Z` with PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`b3ae0e82c465ff895f89e613c59c6f2e784e9ba45a12de058f28a134809f70d3`. The previous recording is
in commit `95fce64`.

CNF-58, CNF-60, CNF-61, CNF-71, CNF-72, CNF-73, CNF-81, CNF-102, CNF-104, CNF-142, CNF-151, CNF-153,
CNF-157 and CNF-173 are new as whole items. CNF-248, CNF-251 and CNF-253 are partial, and CNF-149 was until the [sixth batch](m16d-batch6.md#cnf-149). Each
table below says what is missing.

"Every case" is the whole PostgreSQL suite. Every reply of the service in it passes `wire_rules`, and
every case ends with `audit_trail`, both in [workflow.py](../tests/postgres/workflow.py).

## Tests that failed first

Before the change, 14 of 15 forbidden lines compiled, among them `api` and `ledger` naming a driver, the
credential's owner and the function that reads the signing key. Afterwards ten defects were planted in
the finished code, in three builds, and each was caught by the check meant for it in a case of its own:

| Planted defect | Caught by |
|---|---|
| An operator limit that is not applied | `w6_r4` |
| `Retry-After` from the provider's error and not from the operation's pace | `wire_rules` |
| A conflict reason outside the list | `wire_rules` |
| A delivered provider credential that is not noticed | `w4_api_startup` |
| An unrecognized status that is answered; one the engine's start passes over | `w4_redaction` |
| A COMMIT sent without its record | `w6_r8` |
| The stored request in an operation view | `wire_rules` |
| A payer's address in a ledger key | `w4_redaction` |
| A read that asks for a write transaction | the end of the case |

A synchronous route that the pinned tables do not list made both route tests fail. One defect was found in
the old code by the new rule: after a throttled provider call, `Retry-After` differed from
`poll_after_ms`. No red run exists for CNF-142, whose property is that a path does not exist.

## CNF-71

| Clause | Witness |
|---|---|
| Neither `api` nor `ledger` can name a driver, the credential's owner or the function that reads the key | `test_the_compiler_refuses_each_forbidden_edge`: six forbidden lines, each with its stated compiler error |
| The refusal is about that line | Each has a twin: an allowed line in the same place that must compile |
| Reached only through a trait that does not expose it | `api` names the trait `Enqueue` and plain values; the source check reads its signatures for credential types |

## CNF-72

| Clause | Witness |
|---|---|
| A new import, a re-export or a wider visibility fails the gate | `test_the_source_check_refuses_each_planted_change`: 42 planted changes, among them grouped, renamed and relative imports, paths that start with `::`, `pub use`, `pub(crate) use` and a public alias |
| It fails closed as the code grows | A new top-level file, macro, `#[path]`, `include!`, glob or renamed module fails until its list names it |
| It runs in CI | `tools/check.sh` runs it first, and CI runs that script |

## CNF-73

| Clause | Witness |
|---|---|
| `api` holds no provider credential | The compile cases of CNF-71 |
| `engine` holds no customer credential and no rail material | The compiler refuses `engine` and a driver that name `api::auth` or `api::funding`. The source check refuses the customers' digest columns in `engine`. |
| It writes ledger entries through `ledger`, in a transaction it was given | `Transaction` cannot be built outside `store`; the settlement of [CNF-251](#cnf-251) |

## CNF-251

| Clause | Witness |
|---|---|
| `api` does not depend on the drivers, and on `engine` only through the trait and values without a credential type | The compile cases, and the plants of the rules `edge`, `export` and `signature` |
| `engine` does not depend on `api` | The compile cases: the library has no such module |
| `ledger` depends on core and `store` only; `api` and `engine` depend on it | The allowed edges of `tools/boundary.py`, the ledger's compile cases and the plants of an edge upwards |
| The terminal write is one transaction in a worker; killed between its parts, none is found | `w6_accepted`: killed before the fee's debit with the machine row sent, and before the decrement with both sent. Machines, ledger and commitments are unchanged. After a restart the accepted order lands once, without a second order. |
| Only `store` opens a transaction, and the others take it as a parameter | Three compile cases, and the plants of the rule `transaction` |
| **Each component of `OVR-17`'s table is in its module** | **Partial.** The check holds the module of every component that is built. The retention of abuse cases and machine addresses is not built. |

A second database client opened outside `store`, and a call from `ledger` to `Store::begin`, are refused
by the source check and not by the compiler.

## CNF-173

| Clause | Witness |
|---|---|
| The customer-facing module reads its environment at run time and finds no provider credential | `w4_api_startup`: the running API lists its own environment. The account's credential name is not in it, nor is its word in any value. |
| The reading can find one | The same start with the word under an unrelated name finds it |
| A credential delivered to the API | It refuses to start, for the environment, for a credential file and for a link whose target is not there, and names the setting without its value |

## CNF-61

| Clause | Witness |
|---|---|
| Every changing request has a record | Every case: each successful change on either listener has one record. `w7_credentials` (signup, deposit, credential replacement, create), `w6_delete`, `w6_extension_refusals`, `w6_r8` (resolve, retry, keep) and `w6_r4` (status, billing) |
| Correlation id, identity, operation id and kind, machine and outcome | `audit_trail` requires every field; `w7_credentials` and `w6_delete` compare the values, accepted, refused and replayed |
| The override's target, if any | Empty on the customer listener, where no override exists. `w6_r4`: an operator's record names the incident, the ceiling and the use |
| No change without a record | Every case: a landed change follows the same record written before its COMMIT. `w6_r8`: with an output that takes nothing, a deposit and a resolve answer `500` and nothing changes, and a read answers |

## CNF-253

| Clause | Witness |
|---|---|
| Resolutions, retries and status recordings past the limit are refused | `w6_r4`: each at its own limit, with no write, and a replay spends nothing. Keep and billing records too. |
| The override works and is recorded | `w6_r4`: the same uses then pass, and each record names the incident, the limit and the use. Another principal keeps its own limit. The API announces the override at its start. |
| Each verb emits an event with principal, target and reason | `w6_r4` for the five verbs |
| **Suspension and re-assignment ceilings** | **Missing: neither verb is built** |
| **Every operator-only verb end to end; a pending or a suspended target is admitted** | **Missing for attribution, suspension, the abuse verbs, restriction records and re-assignment: not built** |

## CNF-248

| Clause | Witness |
|---|---|
| The reasons are from the closed set, and present | Every case: `wire_rules` compares each `409`. `test_the_routing_table_is_the_pinned_surface` compares the code's list with the pinned one. |
| `idempotency_mismatch`, `credential_already_replaced` | `w7_credentials` |
| `state`, `cancellation_committed` | `w6_extension_refusals` |
| `signup_window_closed` | `w4_enrolment_limits_expiry` |
| `no_eligible_provider_account`, `ambiguous_offer_identifier` | `journey_multi_provider` |
| **`suspension_in_flight`, `case_closed`, `deposit_already_attributed`** | **Missing: the verbs that answer them are not built** |

## CNF-151

| Clause | Witness |
|---|---|
| Exactly the pinned endpoints are synchronous, read from the routing table | `test_the_routing_table_is_the_pinned_surface`: the table's synchronous rows equal `API-48`'s list, unbuilt rows included |
| Every other change answers `202` with an operation | Every case: `wire_rules` |
| A retry answers `200` with the episode view, its attempt visible through `current_operation_id` | `w6_episodes` |

## CNF-153

| Clause | Witness |
|---|---|
| Every unfinished operation has `poll_after_ms` and the same `Retry-After` | Every case: `wire_rules`, for one operation and for a list, whose pace is its earliest. `w4_drop_reply` reads a queued and an unresolved one. |
| The values differ by kind and by state | `test_the_pace_follows_the_kind_the_state_and_the_account` |
| The enrolment poll has no value derived from the delay | `w4_token_pacing` |

## CNF-149

| Clause | Witness |
|---|---|
| Every row of the surface table is a route, and every route is a row | `test_the_routing_table_is_the_pinned_surface`. The rows without a handler are named by the test. |
| `DOM-13`'s pairs against `WIR-20`; `WIR-10a`'s values; `WIR-35`'s two sets | The same test |
| Every endpoint that the requirements mandate is in the table | Since the pin moved, the table has the two attachment routes of `WIR-52`. The sixth batch adds [the comparison](m16d-batch6.md#cnf-149) with the requirement bodies. |

## CNF-157

| Clause | Witness |
|---|---|
| No `GET` takes a write transaction, asserted at the storage layer | `store::reading` marks the whole handling of a `GET`. `Store::write_session` refuses there and traces it. |
| Over the whole suite's traffic | Every case fails when one was traced. The recorded witness is `w4_operator_hiding`, whose reads cover both kinds of route on the customer listener; the whole recording and the full suite hold the same assertion. |

## CNF-58

| Clause | Witness |
|---|---|
| An unrecognized stored status is a hard error | `w4_redaction`: with the schema's own check removed, a status `paused` fails the detail and the list with `500`, and the engine's start stops and names the operation. The row keeps its value. A tenant with such a status is refused with `500` on a read and on a change, and is not taken for an active one. |

## CNF-60

| Clause | Witness |
|---|---|
| The view never holds the stored request | `w4_redaction`: a hostname that is in the stored payload is in no detail, list or replay, before and after settlement. Every case: a view has the pinned fields only and never the request's key. |

## CNF-81

| Clause | Witness |
|---|---|
| Only from the environment or a delivered file, each named by the configuration | `w4_api_startup` starts with both; the unit's own `LoadCredential=` line is checked by `tests/entry_points.rs` |
| No customer credential can become one | An issued spending token and an issued recovery credential each stop the start |
| A token from the environment authenticates; one start with both sources authenticates a token from each | One start answers `200` to both and `404` to a customer's token |
| Too short, or the same for two identities: refused from the environment, from files and across the two | Five starts, each naming the setting and never the token |
| One name in both sources | Its own start, refused |

## CNF-102

| Clause | Witness |
|---|---|
| No caller address, counterparty, preimage or token in the ledger | `w4_redaction`: every simulated settlement carries a payer, a preimage and a token. None is in any text of the ledger, nor is an invoice, a destination or the caller's address. Every key has a known shape. Payments, the setup fee and the first unit are covered. |
| The same for usage | `w6_increments` |

## CNF-104

| Clause | Witness |
|---|---|
| One function gives the customer's price | `pricing::rates`. A quote, an admission, the claim's recheck, an extension, the meter and a runway date all start from it, and nothing outside `pricing` can compute one, because the price is parsed there |
| No call site reads a provider's price string | The parser is private to `pricing`: a compile case in `engine` |

## CNF-142

| Clause | Witness |
|---|---|
| No API call or tenant input changes the source set | `w6_rate_passes`: a create, a deposit and an operator record that name sources are refused for that field, and no route takes them |
| No database write does | Rows that name two more sources, and one that excludes a real source, are written. The next two passes use the configured three and give the same rate. |
