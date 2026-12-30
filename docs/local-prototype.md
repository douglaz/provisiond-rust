# Local prototype

How the `api`, `engine` and `migrate` binaries start, what they need, and what the simulated customer
and operator listeners do. Everything runs on loopback against simulators, or for deposits against
[regtest nodes](regtest.md); no real provider account or funds may be used.

Some paragraphs describe one stage's work and its limits at that time. [Scope](scope.md) holds the
current status, the [runbook](runbook.md) covers day-to-day operation, and
[local tests](testing.md) covers the harness.

## Startup and settings

The API validates its required loopback API/rail addresses before readiness, owns its periodic and
request tasks, and exits nonzero on a failed required background component after bounded cleanup.
Sent COMMITs retain their existing process ownership through reply, transport death or process exit.
The [W4 evidence](../evidence/w4/report.md) records actual-value funding, operator hiding, startup and
lifecycle regressions alongside the complete local workflow. Verified creates retain the confirming
provider read time across later constraint I/O and settlement retries; their billing seed still uses
the billable creation instant. Worker preflight reads retry store failures within the existing bound,
retain their running claim and reserve, and exit nonzero on exhaustion. W6 adds non-mutating
reconciliation of create/delete uncertainty and account-wide simulator observations.

The named `local-simulator` profile uses D-6's provisional settings. Configure
`PROVISIOND_PROFILE=local-simulator`, `PROVISIOND_DATABASE_URL` (private, never committed),
`PROVISIOND_STANDBY_NAME`, `PROVISIOND_STANDBY_ROLE` and `PROVISIOND_STANDBY_ADDRESS`.
The startup-lock keepalives explicitly share the local pooled values (idle 2 s, interval 1 s,
count 2), validated and observed on the dedicated session; D-6 remains Open for production.
Engine startup also requires `PROVISIOND_STARTUP_WAIT_MS`, an integer in 1..2147483647;
its local worker count is `PROVISIOND_WORKERS` (default 3), at least 2 with an account that is paid first
([D-142](decisions.md#d-142-one-order-machine-invoice-or-payment-that-cannot-go-on-stops-no-other)). Startup budgets its pools, lock,
dedicated observer, transient generation session and check-message connection (D-119). Each API
replica uses eight ordinary connections: three read and four write checkouts and its
check-message connection.
These are local fixture values,
not a production deployment configuration.

`api` and `engine`, `--check-schema` included, also require `LEAN_ABORT_ON_PANIC=1` in their
environment and refuse to start without it, before they open PostgreSQL. It makes a panic in the
compiled Lean guard end the process instead of returning a default value. The development shell
sets it; [release step 1](release.md) covers installed units.

`api --check-schema` and `engine --check-schema` perform the real compatibility check and exit 0
only for a supported database. Ordinary `api` also requires a local parameter file
(`PROVISIOND_LOCAL_PARAMETERS`), an explicit loopback listener (`PROVISIOND_API_LISTEN`) and
exactly one rail for deposits: the independent rail simulator (`PROVISIOND_RAIL_SIMULATOR`), or a file
with the settings of the regtest nodes (`PROVISIOND_RAIL_NODES`, see [release](release.md)). Ordinary `engine` requires the
independent provider simulator (`PROVISIOND_PROVIDER_SIMULATOR`) and also loads the local parameter
file (`PROVISIOND_LOCAL_PARAMETERS`), refusing a missing or invalid one before it takes its startup
lock. It then advances the generation,
performs the ordinary restart pass, dispatches queued creates/deletes, reconciles evidence and
monitors its lifetime lock.
Missing local configuration refuses startup. Only the isolated test profile is supported.

## Database bootstrap and migration

Bootstrap roles and the narrow observer before migration. The isolated harness creates roles
with fresh credentials, then applies [privileges.sql](../tests/postgres/privileges.sql) as its bootstrap
administrator. That file gives the migrator USAGE/EXECUTE on the observer and ownership of the empty
`provisiond` schema, without statistics/admin membership. The migration never needs an undocumented
preparatory database command. This bootstrap fixture is not a production deployment package.

Follow the numbered [offline release procedure](release.md) to stop/mask all components,
disable every application login and drain its PostgreSQL sessions before running the installed
`migrate`. `PROVISIOND_APPLICATION_ROLES` must name all application login roles; migration refuses
LOGIN roles or any residual backend before DDL. Only acknowledged migration completion permits
new components to start. This release requires schema 26 and shared-row semantics 5 with the
declared contract and rollback guards. The runner accepts exact historical prefixes for upgrade. No down-migration
or CONCURRENTLY statement is used. Lock retries are bounded; failed acquisition exits immediately
with release/stage/reason/SQLSTATE. For connection exhaustion, including loss of observer access,
follow [saturation recovery on unchanged history](recovery.md#saturation-recovery-on-unchanged-history).

## Customer API

The customer subset supports enrolment token issuance, enrolment and status; deposit creation and
detail; assigned providers and offers; create, runway extension and acknowledged delete; machine and operation list/detail;
balance and optional commitments; and customer OPTIONS. Recovery-token replacement is supported by `POST /v1/recovery/revoke`; other customer
mutations remain unsupported. Operator-only routes stay hidden on this listener, including preflight. Fleet callers should poll `GET /v1/operations?terminal=false`, plus balance and machines,
at the server's advertised cadence. Use the same idempotency key after a lost reply, within the
[retention horizon](#operation-replay-and-retention): once a settled operation expires, a matching
replay returns `410 gone`. Reissuing a create under a fresh idempotency key requests a second
purchase. When the operation is in `needs_reconciliation`, wait for reconciliation to search the
retained evidence.

### The end of a machine's runway

The engine charges each machine at its account's cadence, powered off included, and takes the charge
from the balance reserved for that machine. `runway_until` in the machine view says how long the
reservation lasts at the current rate, less what the cancellation itself needs. The engine works it out
again when the rate changes: no live machine's date is older than `rederivation_seconds`.

**When that date passes, the machine is cancelled and its disk is destroyed**, without a warning. Only a Hetzner
Cloud account can state [a runway grace](hetzner.md#when-the-paid-time-is-over) before that. The cancellation is an ordinary delete operation with `requested_by` `system`
and `system_reason` `exhausted`, visible in the operation list. If the machine turns out to be funded when
that operation runs, as after an extension, it settles `succeeded` with
`{"no_mutation_required": true}`, the machine stays and `runway_until` is worked out again.

**While the machine's currency has no rate, that cancellation waits** ([LDG-65](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/12-billing-and-ledger.md#L1713)).
Use in that time is not charged, then or later. When a rate returns, the machine's date is worked out
again at that rate and the machine is cancelled if it has passed.

**The wait has a limit** ([LDG-64](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/12-billing-and-ledger.md#L1583)).
Each offer states it as `max_rate_outage_seconds`, which is `null` for a prepaid term. While there is no rate, `rate_outage_deadline` in the
machine view is the start of the outage plus that limit, and it is `null` otherwise. If the store no longer knows when
the outage started, it counts from the time through which the machine was last charged. When that instant
passes without a rate, every machine priced in the currency is cancelled, whatever its runway, with
`system_reason` `rate_outage_bound`. A machine sold for a prepaid term is the exception: its price does
not depend on a later rate, so it has no such deadline. The [customer terms](customer-terms.md) state the
same.

### Extending a runway

`POST /v1/machines/{id}/actions/extend-runway` ([WIR-24](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/13-wire-contract.md#L843)) reserves more
balance for a machine and calls no provider:

```json
{"additional_seconds": 604800, "max_commitment_sats": 90000}
```

It reserves the added time at the current rate, rounded up. `max_commitment_sats` is optional and
refuses the request if the reservation would be larger. If the machine has no reservation, as after
some late deliveries, the new one also covers the cost of cancelling it. The reply is `200` with the
updated machine view. It is synchronous: the reservation, `runway_until` and the stored reply commit
together, and the same `Idempotency-Key` returns that reply and reserves nothing again.

| Refusal | Reply |
|---|---|
| The cancellation has committed | `409 conflict`, `reason: cancellation_committed` |
| New purchases are halted | `503 halted`, `gate: solvency` |
| The last solvency check is too old | `503 halted`, `gate: solvency_check_stale` |
| No rate for the currency | `503 halted`, `gate: rate_unavailable` |
| The cap is too low | `400 invalid_request`, with `required_sats` |
| The balance is too low | `402 insufficient_balance`, with `available_sats` and `required_sats` |

`details.refusals` lists every one that applies, in this order, and the first is the headline.
`details.not_checked` lists the cap and balance checks that need the missing rate. A refusal stores
nothing, so the same key can be sent again. A machine whose meter has stopped or is quarantined
answers `409 conflict`, `reason: state`. A prepaid-term account answers `501 unsupported`: its
machines end on a paid date that satoshis do not move.

### Simulated deposits

Deposits expose only literal `TEST/SIMULATOR/NONPAYABLE` destinations. They are not Bitcoin
addresses or Lightning invoices and must never receive real funds. Both simulated destinations can
credit one deposit, each by its own payment identity and actual settled value. Credits below the
cumulative activation threshold leave enrolment pending. There are no refunds; orphan recovery
requires an operator workflow outside this prototype. Lightning expiry/cancellation and the continued
payability of an on-chain destination are distinct; the local disclosures describe watching and halt
limits. Healthy account assignment occurs atomically at activation; later assignment sweeps are deferred.

### Local parameters

The complete local parameter and descriptor fixtures live in
[workflow.py](../tests/postgres/workflow.py). They disclose admission delay, expiry/finality, pending
capacity, traffic budgets, durable principal ceilings, retention, floors, confirmation depth, margin,
conversion and sequential wind-down inputs. Configuration validation admits the three fleet reads at
the finest advertised cadence. These fixture settings do not settle production capacities or D-6.

The API and the engine require every ceiling to be stated: `created_limit`, `spend_limit`,
`destroyed_limit` and the five of the [operator's verbs](runbook.md#operator-ceilings).

The engine also requires `rederivation_seconds` and the `rates` block ([D-130](decisions.md#d-130-the-rate-window-and-time-without-a-rate)):

```json
{"rederivation_seconds": 3600,
 "rates": {"sources": [], "staleness_seconds": 3600, "deviation_band_bps": 500, "cadence_seconds": 300,
           "currencies": {"USD": {"window_seconds": 86400, "quorum": 3, "minor_scale": 2, "haircut_bps": 0}}}}
```

Every value must be stated and none has a default. **With `sources` empty** the engine
writes one `rate_sources_absent` line at startup, there is no rate, and purchases in a billed currency are
refused. An ordinary build knows the venues of the [rate feed](rate-feed-proposal.md), which price EUR and USD alone, and
does not start with any other name. A test build also has a simulator that reads a local file, and asks a
stand-in on the loopback interface in place of a venue. The numbers above are the test
fixture's and recommend nothing. The [runbook](runbook.md#the-exchange-rate) explains each one.

### Operation replay and retention

STO-33/API-11 operation replay and readability share one **86400-second** local fixture
horizon, measured from receipt admission's database transaction timestamp. Both configuration
names, `retention_seconds` and `receipt_seconds`, must express that same positive duration.
Each operation uses the latest stored expiry among all receipts resolving to it; changing
configuration or replaying a key never renews or shortens an existing receipt. Queued, running
and `needs_reconciliation` operations remain readable, listed and replayable beyond expiry.
Once settled and expired, detail and matching-key replay return non-retryable `410 gone`,
and collections omit the operation, independently of the physical sweep. A late settlement
receives no new horizon. `details.retained_until` renders the stored deadline at wire second
precision; comparisons use the full database timestamp, so formatting never cuts an unexpired
receipt short. Receipts and fingerprints refuse reuse permanently: a changed body conflicts,
and a matching post-horizon key cannot purchase again. Read machines and balance after `gone`.
Deposit receipts use the same configured duration, so the fixture's 86400 seconds keep their
one-day lifetime. This fixture chooses no production
horizon; historical bodies already deleted by the old sweep cannot be reconstructed.

## Reconciliation and deletion

Automatic create resolution searches every
configured ordering channel and directly confirms exact identity/account attribution. Unknown,
partial and duplicate evidence remains unresolved. The original commitment and resource-offer
exclusion have separate lifetimes; a late attach records deficiencies, a floor-or-deficiency and
queued cleanup atomically.

Only simulator immediate destroy with no surviving billable attachments is supported. A gone reply
settles at its observation instant; acceptance alone requires later non-mutating evidence. Caller,
late-attach and already-queued suspension cleanup share the worker. Ordered funding/fence decisions
precede capability/marker/provider dispatch. With no rate a funding decision waits, without a fence or a
call. The bound on that wait, suspension fan-out and scheduled cancellation are not implemented.
Supported recovery incidents continue using their persisted progress; legacy incidents refuse startup.

Demonstrating no duplicate purchase for the supported traces is not a proof of exactly-once execution by an arbitrary provider. External uncertainty remains part of the product model. [S5] [S10]

### Restarts, cleanup and credential failures

The W6 continuation adds nine activated regression groups. Startup persists a stable negative-window
origin; local money expiry runs independently of visibility and credential health. Interrupted
cleanup episodes become uncertain in the startup transaction. Operator resolutions consume a durable
principal allowance (`operator_resolution_limit`, stated, per `ceiling_seconds`) after keyed replay; resolve/retry/keep emit safe correlated decision events.
Operator operation detail uses the shared retention horizon, including retained episode identities.
The offline schema-2 upgrade fills the supported old cleanup target, and the delete worker repeats
caller/API-field validation before fencing or dispatch. Production allowance selection remains open.

The remaining W6 repairs retain a single exact match's original commitment while its confirming
read fails, including incomplete rereads and ordinary restart. Schema-2 failed/unresolved cleanup
attempts become stalled/uncertain with retained targets. Automatically settled cleanup and retry
attempts retain scoped `410 gone` identities after housekeeping removes them, using the configured
horizon. Ordinary create search/get/constraint authentication failures stop that credential;
confirmed creates still settle with a null constraint date. Authenticated early operator refusals
emit safe correlated events before key, target, body, override or rate validation exits.

The final W6 repair also covers preflight offers, temporary-key registration, ordering, eligible
pre-acceptance key cleanup and deletion credential failures. Each rejection stops that credential
durably; queued work makes no later provider call and healthy accounts continue. Generic refusal
fixtures use provider/400 errors; the secret-redaction fixture keeps its authentication fault on an
independent account. Non-clamp deficiencies store SQL/JSON null in `clamped_sats`, retaining native
cost and opening-rate provenance; actual clamps retain their exact satoshi remainder.
Retirement carries the grouped maximum receipt horizon into the atomic delete/identity insert.
The canonical `w6_e1` activates a due backlog; the three `w4_retention_scale` shapes and default
`w4_retention_reads` remain separate supplemental checks. The [W6 report](../evidence/w6/report.md)
records 52 groups, protected baseline reds and final validation. Minimal retired identities remain
permanent; eventual retired-history read scaling remains deferred.

### Deficiency rates and retired operations

Exit clamp deficiencies record the current opening rate independently of the historical rate
that prices elapsed usage. An opening without a current rate stays null after rates return.
Operator resolve receipts remain reachable after physical operation retirement: an identical
expired replay returns `410 gone` with the retained horizon; a valid changed fingerprint returns
`409 idempotency_mismatch`. Retained identities authorize receipt decisions only, never a new
resolution. The actual operation kind and machine identity survive retirement independently of
prior operator receipts, so normally completed customer creates and deletes retain cross-target
key conflicts and strict per-kind validation. See the [opening-rate and retention regressions](../evidence/w6/opening-retention-regressions.json)
and [retained-target regressions](../evidence/w6/retained-target-regressions.json).

## Operator listener

The optional separate loopback operator listener uses `PROVISIOND_OPERATOR_LISTEN` and
`PROVISIOND_OPERATOR_AUTHORITY`. The latter names a private JSON file such as
`[{"principal":"local-operator","token_env":"PROVISIOND_OPERATOR_TOKEN","admin":true}]`;
provide a distinct token of at least 24 bytes through that environment variable. Tokens are held as
hashes and cannot coincide with customer/recovery credentials. This local authority is not a
production credential-management design. Supported routes are operation list/detail/resolve, episode
list/detail, stalled-episode retry and keep, and a provider account's status and billing. Resolver identity, evidence and principal-scoped
receipts commit together; exact-key replay repeats no effects. Retry creates a fresh delete attempt;
keep clears the stalled episode's fence without buying runway or moving money, so a machine that is
still out of runway is cancelled again by the next pass.
