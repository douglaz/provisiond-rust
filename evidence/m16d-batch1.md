# Checklist demonstrations, batch 1

M16d serves the P1 scenario batches. The checklist pin is
`8f897bb3120968b3a75e4e5c24d4d30b14b2d4cc`.
The evidence compiler recorded eleven simulator scenarios on clean commit
`f7204f4e39943e3777f48f5176951ece03720960` using PostgreSQL 18.6 and Rust 1.97.1.
All eleven exited 0. The run began
`2026-12-24T09:16:13Z` and finished `2026-12-24T09:33:17Z` in UTC.
The compiler manifest SHA-256 is
`0ccc7002d0c13437e580f77d6061e9999d212b01a2c22eb3e5e0dfc742210b39`.

| Compiler scenario | Result | Exit | Wall s |
|---|---|---:|---:|
| `channel_search_reconciliation` | pass | 0 | 91.782 |
| `offline_release_and_migrations` | pass | 0 | 98.762 |
| `operation_retention` | pass | 0 | 136.419 |
| `operator_operation_retention` | pass | 0 | 78.222 |
| `operator_replay_after_retirement` | pass | 0 | 84.341 |
| `operator_resolution_and_pagination` | pass | 0 | 101.351 |
| `retired_create_target` | pass | 0 | 77.902 |
| `retired_delete_target` | pass | 0 | 82.472 |
| `startup_generation_fence` | pass | 0 | 84.327 |
| `termination_episodes` | pass | 0 | 91.894 |
| `unrecorded_account_inventory` | pass | 0 | 96.030 |

The run supports 13 of 213 required items in full. Thirty items remain partial by name,
114 remain partial through a cited requirement and 56 have no recorded run.
[Current checklist counts](../docs/open-items.md).

## CNF-21

| Clause | Witness |
|---|---|
| Same key and byte-equivalent body twice | `w6_f2` sends the same serialized resolution request again while its receipt is live. |
| Responses identical and one operation | The replay body equals the first response and the tenant's operation query returns only the original ID after the replay and conflict probes. |

## CNF-22

| Clause | Witness |
|---|---|
| Same key with a different body returns 409 | `w6_f2` changes the evidence reference while keeping the principal, key and target fixed. It requires HTTP 409 with `idempotency_mismatch`. |
| No second operation | The immediate operation inventory still contains only the original operation. |

## CNF-24

| Clause | Witness |
|---|---|
| JSON member order alone does not cause conflict | `w6_f2` reverses the two members of the original body under the same key and requires HTTP 200 with the original response. |

## CNF-25

| Clause | Witness |
|---|---|
| Two sends of retry under the same key | `w6_episodes` drives a provider-refused delete into a stalled episode and sends the same retry request twice while the worker is stopped. |
| One attempt and identical episode view | Both responses match. The episode's operation inventory contains the failed attempt and exactly one fresh attempt. |

## CNF-32

| Clause | Witness |
|---|---|
| Ambiguous mutation is never retried by the system | `w6_channels` loses the reply after external acceptance. Across restart, incomplete and complete correlator searches, commitment release, same-key client replay and eventual attachment, the simulator journal counts exactly one order request and one acceptance. |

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
| Resolution and evidence are write-once | `w6_operator` snapshots the stored operation after a successful resolution and compares it after a second proposed decision. The first resolution, principal, time and evidence are preserved. |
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

Each temporary fault was applied to an isolated fixture. The named assertion was reached
with harness exit 1. The faults were removed for the recorded passing scenarios.

| Witness | Deliberate fault | Assertion reached |
|---|---|---|
| `w6_f2` | Changed the stored fingerprint before the reordered replay | Equivalent bodies must return the stored response. |
| `w6_f2` | Inserted an extra operation in the same tenant | Replay and mismatch leave one operation. |
| `w6_episodes` | Changed the stored episode view | Same-key retry must return the original view. |
| `w6_episodes` | Inserted an extra attempt on the episode | Retry enqueues exactly one attempt. |
| `w6_operator` | Repeated the first page, and separately omitted the status filter | Both selected pages must carry their distinct unresolved rows. |
| `w6_operator` | Overwrote stored resolution evidence after the second request | The first decision and its evidence stay intact. |
| `ledger-append-only` | Disabled the ledger guard for update, and separately for delete | The attempted mutation of the existing credit must fail. |
