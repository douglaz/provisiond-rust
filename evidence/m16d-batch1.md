# Checklist demonstrations, batch 1

M16d serves the P1 scenario batches. The checklist pin is
`8f897bb3120968b3a75e4e5c24d4d30b14b2d4cc`.
The evidence compiler recorded 12 simulator scenarios on clean commit
`73452d33bec212fe6ef94ac1f076241b54dcf8f1` using PostgreSQL 18.6 and Rust 1.97.1.
All 12 exited 0. The run began
`2026-12-24T09:56:32Z` and finished `2026-12-24T10:20:30Z` in UTC.
The [compiler manifest](runs/m16d-batch1/manifest.json) and the record of each scenario are in
`evidence/runs/m16d-batch1/`. The manifest SHA-256 is
`de476246594943f4e89c1fe0addecf9a6c2ecc22b8111a6c5ddc5213e55a61ff`.

| Compiler scenario | Result | Exit | Wall s |
|---|---|---:|---:|
| `ambiguous_delete_reconciliation` | pass | 0 | 118.888 |
| `channel_search_reconciliation` | pass | 0 | 103.802 |
| `offline_release_and_migrations` | pass | 0 | 125.370 |
| `operation_retention` | pass | 0 | 171.297 |
| `operator_operation_retention` | pass | 0 | 129.103 |
| `operator_replay_after_retirement` | pass | 0 | 103.429 |
| `operator_resolution_and_pagination` | pass | 0 | 119.961 |
| `retired_create_target` | pass | 0 | 126.073 |
| `retired_delete_target` | pass | 0 | 113.026 |
| `startup_generation_fence` | pass | 0 | 118.825 |
| `termination_episodes` | pass | 0 | 100.537 |
| `unrecorded_account_inventory` | pass | 0 | 105.954 |

The run supports 9 of 213 required items in full. Thirty-four items remain partial by name,
114 remain partial through a cited requirement and 56 have no recorded run.
[Current checklist counts](../docs/open-items.md).

## CNF-21

CNF-21 remains partial. The recorded witness replays one operator resolution, which creates no new
operation. The item also holds for a customer's create, which has its own admission path.

| Clause | Witness |
|---|---|
| Same key and byte-equivalent body twice | `w6_f2` sends the same serialized resolution request again while its receipt is live. |
| Responses identical and one operation | The replay body equals the first response and the tenant's operation query returns only the original ID after the replay and conflict probes. |

## CNF-22

CNF-22 remains partial. The witness covers an operator resolution only. On the create path
`W4-wire-auth` requires the 409, but no recorded assertion there counts the operations afterwards.

| Clause | Witness |
|---|---|
| Same key with a different body returns 409 | `w6_f2` changes the evidence reference while keeping the principal, key and target fixed. It requires HTTP 409 with `idempotency_mismatch`. |
| No second operation | The immediate operation inventory still contains only the original operation. |

## CNF-24

CNF-24 remains partial. The witness covers an operator resolution only. The create path has a
reordered replay after settlement in the workflow case, which is not part of this recording.

| Clause | Witness |
|---|---|
| JSON member order alone does not cause conflict | `w6_f2` reverses the two members of the original body under the same key and requires HTTP 200 with the original response. |

## CNF-25

| Clause | Witness |
|---|---|
| Two sends of retry under the same key | `w6_episodes` drives a provider-refused delete into a stalled episode and sends the same retry request twice while the worker is stopped. |
| One attempt and identical episode view | Both responses match. The episode's operation inventory contains the failed attempt and exactly one fresh attempt. |

## CNF-32

CNF-32 remains partial.

| Mutation | Witness or gap |
|---|---|
| Simulator create | `w6_channels` loses the reply after external acceptance. The independent simulator journal counts exactly one order request after the loss and again after restart, incomplete and complete correlator searches, commitment release, same-key client replay and attachment. The count includes refused requests and the journal separately records one acceptance. |
| Simulator machine delete | `w6_delete_evidence` records the dropped reply after acceptance, waits for `needs_reconciliation`, restarts the engine and waits for read-based resolution. Across the isolated arm the provider receives exactly one delete request and accepts exactly one. The request count includes refusals and any request carrying a different operation ID. |
| Key upload | `W4-temporary-key-ownership` counts the exact request sequence for an upload whose reply is dropped. It sees one `/keys` request and no order. The pay-first `test_unbound_key_upload_reconciles_without_ordering` counts one key POST and no order after a malformed upload reply. |
| Key delete | `test_cnf387_lost_delete_reply_and_stale_listing` checks one provider deletion outcome and one engine attempt across a dropped reply and a later complete pass. Its provider count uses deletion outcomes. It does not count every received request including refusals. |
| Pay-first order and machine delete | The client test `prv5_lost_order_reply_is_ambiguous_and_only_sent_once` counts one order through connection loss. `test_delete_acceptance_survives_recording_errors` counts one delete at the injected response status after the worker fails to record evidence. It does not count all delete requests across lost reply and restart. |
| Pay-first renewal disable and invoice creation | No counted failure scenario was found for a lost reply to the renewal-disable PATCH. `test_internal_pilot_paid_loss_without_invoice_reply` counts one invoice-creation GET at the injected 503 status. It does not count all responses for that mutation. |
| Simulated rail invoice cancellation | `w4_watch_expiry` covers the settlement winning a cancellation race. The fixture does not drop the cancellation reply or count cancellation requests across that fault. |

## CNF-35

| Clause | Witness |
|---|---|
| List operations filtered to `needs_reconciliation` | `w6_operator` produces real unresolved operations through lost provider replies. Subsequent iterations leave a resolved operation between the unresolved seed and the newest unresolved operation, exercising the status filter against a settled row. |
| Pagination | With limit one it receives the new unresolved ID, follows the cursor and receives the older unresolved seed. Each row has the requested status. |

## CNF-88

| Clause | Witness |
|---|---|
| An account-wide pass reports an unrecorded machine | `w6_account` places three independent unrecorded resources in the fixture account and waits for its `unrecorded_provider_resource` event for a fixture machine. |
| No tenant attachment | The store query over all tenants finds no local machine using any of the three fixture identities. |

## CNF-89

| Clause | Witness |
|---|---|
| Resolution columns are write-once | After the API refusal, `w6_operator` issues four separate SQL updates on the resolved row as the schema-owning migration role. The updates change `resolution`, `resolved_at`, `resolved_by` and `resolution_evidence` individually. Each returns the `resolution evidence is write-once` error and leaves the complete row unchanged. |
| A second resolution of the same record is refused | The second request uses a new idempotency key, a different valid decision and different evidence. It receives HTTP 409. The fixture includes absent, abandoned and observed first resolutions. |

## CNF-93

| Clause | Witness |
|---|---|
| Storage rejects update and delete | The core migration case's `ledger-append-only` test attempts both SQL commands as the schema-owning migration role against a retained credit. Each fails with the append-only trigger's error. |

## CNF-103

| Clause | Witness |
|---|---|
| Ledger entries survive retention | `W4-retention-max-stored-deadline-and-permanent-refusal` snapshots complete ledger rows before expiry and again after real housekeeping deletes the settled operation. The snapshots match, including the debits from that operation. |

## CNF-109

| Clause | Witness |
|---|---|
| Reuse after operation retirement is refused or returns the original | `W4-retention-max-stored-deadline-and-permanent-refusal` waits for physical removal and reuses the original create key and body. The API returns HTTP 410 and audits the refusal against the original operation and machine. |
| No repeat mutation | The full protected store and simulator snapshots are unchanged. The original receipts remain. |

## CNF-158

| Clause | Witness |
|---|---|
| After the retention horizon, operation reads return `gone` | `W4-retention-logical-cutoff-detail-list-replay` observes HTTP 410 and `gone` with the physical row still held. `w6_f2`, `w6_g1_create` and `w6_g1_delete` read the retired identity with status 410 and verify its stored horizon. |
| Published observability and idempotency horizons are equal | The documented local policy publishes one 86,400-second replay, readability and receipt horizon, matching both defaults in `tests/postgres/workflow.py`. The W4 rehearsal uses a 30-second test horizon, reads the receipt's database deadline, and requires the same deadline in the detail and replay error, including with the housekeeping delete held. `w6_e1` verifies the retired horizon matches the receipt deadline for the entire reclaimed set. [Local policy](../docs/scope.md#local-funding-and-provisioning-subset). |

## CNF-368

| Clause | Witness |
|---|---|
| With no engine holding the startup lock, an out-of-pool session with both timeouts disabled holds the generation for share and claims a queued operation without committing | Core `generation`, passing record `ENG-01`, finishes the preceding engines before opening the dedicated test session. `Store::test_generation_holder` sets both timeouts to zero and takes `FOR SHARE` before the claim. The probe reports the expected claimed ID. |
| The new engine's generation write waits | The test observes the advancing connection blocked on the PostgreSQL lock and checks the generation remains unchanged. |
| Commit frees the writer and the sweep classifies the claimed operation | The holder receives synchronous acknowledgement, the successor completes startup and the claimed create without an order marker is `failed`, the OPS-15 state for this fixture. |

## Assertion sensitivity

Each temporary fault was applied to an isolated fixture. Every control reached its named
assertion and the harness exited 1. The passing scenarios ran with the ordinary fixtures.

| Witness | Deliberate fault | Assertion reached |
|---|---|---|
| `w6_f2` | Changed the stored fingerprint before the reordered replay | Equivalent bodies must return the stored response. |
| `w6_f2` | Inserted an extra operation in the same tenant | Replay and mismatch leave one operation. |
| `w6_episodes` | Changed the stored episode view | Same-key retry must return the original view. |
| `w6_episodes` | Inserted an extra attempt on the episode | Retry enqueues exactly one attempt. |
| `w6_operator` | Repeated the first page, and separately omitted the status filter | Both selected pages must carry their distinct unresolved rows. |
| `w6_operator` | Overwrote stored resolution evidence after the second request | The first decision and its evidence stay intact. |
| `w6_operator` | Disabled `resolution_retained` in the fixture database | The direct update to `resolution` succeeded and the storage refusal assertion failed. |
| `w6_channels` | Sent a second order request after the reply was dropped. The provider refused it. | The request count was two while the acceptance count was still one. |
| `w6_delete_evidence` | Sent a second delete request after the lost-reply arm restarted. The provider refused it. | The request count was two while the acceptance count was still one. |
| `ledger-append-only` | Disabled the ledger guard for update, and separately for delete | The attempted mutation of the existing credit must fail. |
