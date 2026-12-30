# Local tests against PostgreSQL

How to run the harness that starts real PostgreSQL servers, from one drill to the full suite. The
quick repository gate, `nix develop --command bash tools/check.sh`, needs none of this setup.
Everything here runs against simulators on loopback, except [deposits on real
nodes](#deposits-on-real-nodes) and [purchases from the real provider
software](#a-purchase-from-the-real-provider-software), which run their own regtest network there.

Some paragraphs describe one stage's recorded run and its limits at that time. [Scope](scope.md) and
the [conformance map](conformance-map.md) hold the current status.

## Before you start

Run inside a systemd unit capped with `MemoryMax=16G`, `MemorySwapMax=0` and
`OOMPolicy=continue`. Export `PROVISIOND_HARNESS_UNIT` with that unit's name and
`PROVISIOND_HARNESS_ROOT` with a private absolute directory outside `/tmp`; [the
harness](../tests/postgres/harness.py) checks both before it starts anything. Export `TMPDIR` with
the path of an existing private directory outside `/tmp` as well. Choose a free port allocation and keep new evidence
under the private harness root so a drill does not overwrite the recorded acceptance manifests.

Every journey also checks the host before it boots. This covers the smoke journey in the
[blocking tier](#blocking-tier) and the multi-provider journey in the iteration check and the full
suite:

- `ss` (from iproute2) must be on `PATH`. The development shell does not supply it, so the host must;
  without it the journey fails before it starts anything.
- `/` must have at least 60 GiB free, wherever the harness root lives. With less, the journey refuses
  to start.
- The selected port allocation must be free. Journeys normally wait for a one-minute load at or
  below 24. On a capped host designated for busy runs, set `PROVISIOND_HARNESS_ALLOW_BUSY_HOST=1`
  to start regardless of CPU load. The port, storage and journey deadline checks still apply.

### Where the harness root lives

The project runs both the per-iteration check and the full suite with the private harness root on
memory-backed storage (for example a tmpfs). The harness does not enforce this: it accepts any
absolute private directory outside `/tmp`, so the storage is the caller's choice of
`PROVISIOND_HARNESS_ROOT`.

- **Per-iteration check:** memory-backed at three workers is the standing way to run it
  ([D-85](decisions.md#d-85-the-per-iteration-check-runs-on-memory-backed-storage-at-three-workers)).
  The recorded runs (seed 20261124) took 388.3 and 463.5 seconds. D-85 has the figures, including
  the slower runs on a disk, and what is lost.
- **Full suite before each pull request:** also memory-backed
  ([D-86](decisions.md#d-86-the-full-suite-before-each-pull-request-also-runs-on-memory-backed-storage)).
  Its three recorded runs at `--jobs 1` passed all twelve phases in 1530.2, 1413.0 and 1420.2
  seconds, where two runs with the root on a disk the same day failed. D-86 has the figures and
  what is given up.

Neither check now meets a real disk's flush latency before anything is published. Memory-backed
storage does not survive a restart: copy the evidence to durable storage before removing such a
root.

## Bootstrap and restore drill

```sh
PROVISIOND_HARNESS_PORT_BASE=25500 nix develop --command python3 tests/postgres/harness.py --phase w1 --seed 20261105 --evidence "$PROVISIOND_HARNESS_ROOT/w1.json"
```

This single foreground command creates fresh private directories under the owned harness
root, checks its entire ten-port slot before starting any server, bootstraps one primary and one authenticated
synchronous standby, rebuilds the standby, verifies a physical backup, restores a post-backup
fixture from archived WAL, explicitly promotes with components stopped, and tears down.
Its exit status includes assertions and cleanup. Raw logs remain outside git; the optional
`--evidence` path receives a sanitized manifest, with the harness root and checkout written as
`<run-dir>` and `<repo>`. The cgroup, cap and required port-allocation checks refuse execution outside an
isolated test allocation. See [scope](scope.md) for limits.

## Connection checks

The store connection/destination spike is exercised with:

```sh
PROVISIOND_HARNESS_PORT_BASE=25500 nix develop --command python3 tests/postgres/harness.py --phase checks --seed 20261105 --evidence "$PROVISIOND_HARNESS_ROOT/checks.json"
```

It uses the actual Rust client and ordinary bounded pools. The opt-in `store-probe` example is
an orchestration fixture; the default gate compiles it without starting PostgreSQL. Credentials
are generated per invocation and stay outside git. [Recorded results](../evidence/r2-final-checks.json)
separate real server faults from focused identity-predicate fixtures.

## Blocking tier

Start the non-blocking warm-up in a capped unit when the packet begins. Run it again when
the checkout or its build outputs change. Use the same private `CARGO_TARGET_DIR` for both
commands. The warm-up also compiles the oracle of [the books](#the-books-against-the-model), about four minutes the first time:

```sh
nix develop --command bash tools/warm.sh
PROVISIOND_HARNESS_PORT_BASE=25500 bash tools/blocking.sh
```

The blocking tier runs the complete Rust gate, the Python unit tests and `journey_smoke`
with prepared artifacts. Missing or stale outputs produce an immediate error naming the
warm-up command. A compiler attempt also fails the check. Run the blocking script in the
capped unit with Bash, Python 3, and Nix available. It starts the offline Nix development
shell under the same 120-second deadline as the checks and reports from script entry. When
launching through a queue, pass the first request's Unix timestamp in
`PROVISIOND_BLOCKING_REQUESTED` so queue time counts too.
In the recorded development runs, cold warm-up took 137.9 seconds and warm blocking took
36.3 seconds end to end.

## Module edges and the routing table

`tools/check.sh` runs three checks of [D-131](decisions.md#d-131-the-credential-boundary-in-the-code):

- `python3 -B tools/boundary.py` reads every file under `src/` and fails on an edge, an export, a
  visibility or a module that its closed lists do not name. It then plants each violation it knows in
  memory and fails if one is accepted. A new top-level module, periodic component or exported `engine`
  name is added to its lists in the same change, after a look at the requirement the list names.
  In the layer `core` it also refuses a provider's name and any number or constant that is not listed
  ([D-150](decisions.md#d-150-the-terms-of-a-provider-leave-core)).
- `python3 -B tools/boundary_compile.py` compiles the lines of `tools/boundary_cases.json`: each forbidden
  line must give its stated compiler error, and its twin must compile. It checks all of them in a few
  compiler runs and changes no file of the checkout.
- The unit tests of `src/api/routes.rs` and `src/api/pacing.rs` compare the routing table, the conflict
  reasons and the closed lists with `tools/pinned_surface.json`. They fail when the pin moves,
  until `python3 -B tools/pinned_surface.py SPECIFICATION_CHECKOUT --write` has made the extract again.
  Read its diff.

`tests/postgres/test_boundary_gate.py` runs the same checks as tests, so that a recording can hold them.

Every reply that any PostgreSQL case receives from the service passes `wire_rules` (`workflow.py`): the
answer's status, the operation view's fields, the pace and the conflict reason. When a case ends,
`audit_trail` checks the records of every API process of the run, and no read may have asked for a write
transaction. A defect control is exempt from the audit check, because it breaks the product on purpose.

## Journeys

Smoke boots the default binaries, enrols and funds a simulated tenant, settles one order,
deletes it and verifies cleanup. The full journey
adds a lost order reply followed by engine reconciliation, an API restart and ledger and
commitment checks. It runs separately against the committed candidate:

```sh
PROVISIOND_HARNESS_PORT_BASE=25500 nix develop --command python3 tests/postgres/harness.py --phase journey --case journey_full --jobs 1
```

Use `--phase controls --case journey_controls --jobs 1` to check the journey's sensitivity.
Each journey writes a manifest under its private root. An optional `--evidence` path should be
fresh and outside the checkout.

## Deposits on real nodes

`--phase regtest` starts `bitcoind` and three LND nodes with [network.py](../tools/regtest/network.py), one
PostgreSQL pair and one API, and runs seven cases on them. No other suite includes it. It takes about a
minute after its build, and needs the development shell and twenty free ports:

```sh
PROVISIOND_HARNESS_PORT_BASE=25900 nix develop --command python3 tests/postgres/harness.py --phase regtest --jobs 1
```

| `--case` | What it shows |
|---|---|
| `regtest_payments` | Either rail or both, below, at and above the amount and below the on-chain floor; no shared destination |
| `regtest_depth` | No credit for an unconfirmed payment, below the depth or from a replaced block; a replacement credits its own value |
| `regtest_expiry` | The node refuses an expired invoice, and a late payment on the chain is credited |
| `regtest_restarts` | The API killed between settlement and credit, payments while it is down, lost positions, and LND killed during a payment |
| `regtest_unreachable` | A node that hangs or is gone: no deposit, no wait beyond the bound, reads and a deletion go on, recovery without help |
| `regtest_permissions` | Each forbidden call refused by the nodes, and each wrong configuration refused by the service |
| `regtest_halt` | The engine's halt from the real holdings cancels an invoice at the node; a payment that wins the race is credited |

After each case the nodes' own records must equal the ledger, payment by payment and in total.

**Where the real nodes differ from the simulated rail.** The first difference is corrected in the simulator;
the others are the driver's to handle, or do not reach the service.

| Real node | Simulated rail |
|---|---|
| LND settles an invoice for any larger amount (ten times was tried) and never for less | It settled for less. It now refuses that, and the older cases underpay on the chain |
| LND gives a settled invoice, an unknown one and any other failure one and the same refusal of a cancellation | Its reply names the settlement; the driver asks LND for its record and builds that reply |
| LND tells each settlement once, in order, from an index; for index 0 it repeats nothing | It answers every poll with everything it holds |
| An invoice that expired is `CANCELED` at LND, and cancelling it again succeeds | It cancels only on request, and refuses a payment after the expiry |
| LND sends no byte, not even a status line, on a subscription without an event | Every request has a reply |
| LND's local balance leaves out the coins in open payments | It counts them within the local balance; the driver adds them |
| A payment on the chain carries its block's time, and none before it is in a block | Each payment carries the time the test gives |
| A paid AMP invoice is `SETTLED` with index 0, and its payment uses an index that LND shows for no invoice | It has no such invoice. The driver leaves it out and goes past the missing index |
| `bitcoind` does not relay a taproot output below 330 sats | It accepts any amount, and older cases use 55 to 66 sats |

To exercise the shared gRPC rail and invitation enrolment, run `--phase regtest --case regtest_lightning --jobs 1`.
It uses its own real regtest nodes and PostgreSQL pair. The [client API notes](client-funding.md) describe
the payment cases. The focused run is separate from the dual-rail regtest inventory.

## A purchase from the real provider software

`--phase purchase` adds the real LNVPS software to that network: the pinned public source, unchanged, in one
virtual machine that also runs the machines it sells
([D-136](decisions.md#d-136-a-whole-purchase-from-the-real-provider-software-in-regtest)). The provider's own LND joins
the network, and a separate payer pays its invoices from the operator's LND. No other suite includes it. It needs KVM
with nested virtualization, 8 GB of memory and twenty free ports. Build the virtual machine once, then run the cases:

```sh
nix develop --command python3 tools/regtest/provider.py build
PROVISIOND_HARNESS_PORT_BASE=25900 nix develop --command python3 tests/postgres/harness.py --phase purchase --jobs 1
```

They take about 13 minutes, because the provider's invoice is good for ten. One case alone takes one or two.

| `--case` | What it shows |
|---|---|
| `purchase_whole` | Deposit, order, the payer's refusals (limit, payee, hash, an invoice replaced or withdrawn after the approval, another operation for a paid hash), one payment for three approvals, delivery, SSH with the customer's key only, no way out, deletion |
| `purchase_credit` | Two purchases: the provider keeps the unused time as its own credit, and no later order uses it |
| `purchase_crash` | The engine killed after the payment and before the delivery: the paid machine is reported until an operator settles the order from the provider's record, with one machine, one payment and one charge |
| `purchase_outage` | A deletion while the provider's software is stopped: the engine does not repeat it, an operator resolves it from the provider's record, the customer asks again, and the provider deletes once |
| `purchase_unpaid` | Nobody pays: an operator ends the order once the provider's record shows the invoice expired, the reserve is released and the provider has no machine |

Each case ends with a comparison of four records to the millisatoshi: the ledger, the operator's LND, the provider's
database and the hypervisor's list of machines. The solvency check runs on the nodes' real balances throughout and must
be complete each time.

**Where the real software differs from our driver's expectations and from its stand-in** (`lnvps_database` in
[test_lnvps_journey.py](../tests/postgres/test_lnvps_journey.py)):

| Real LNVPS software | What was here |
|---|---|
| It lists an order as a machine from the moment it is accepted, unpaid | **Defect, corrected.** The engine reported each order as a machine that nobody recorded, and the solvency check stayed incomplete until the delivery. It now leaves out an order at work or unpaid, and still reports a paid one whose create stopped. The stand-in listed only delivered machines; it now lists every order |
| A deletion adds a paid entry of the type `Refund` to the order's payments, with an empty invoice | **Defect, corrected.** An order whose machine was deleted before its cost was booked showed an unknown payment, and its cost could never be booked. The stand-in had no such entry; it now adds one |
| A machine that is being made has the state `creating`, its paid expiry, and no address for some seconds | The stand-in showed it as running with neither. Corrected |
| The subscription becomes active, with an expiry, at the payment | It stayed inactive in the stand-in. Corrected |
| It refuses to delete an SSH key in use with 400, and an error's body is `{"error": …}` | The stand-in gave 409 and `{"data": null}`. Corrected; the driver reads neither |
| It takes an unpaid order away an hour after it was made, with its subscription and payments (404) | The stand-in keeps it. An order whose expiry nobody read in that hour cannot end by itself (`pvr-dlzb`) |
| Each request for an invoice makes another one | The stand-in repeats the first. The driver asks once, and the cases count the requests |
| An order for an unknown SSH key ends in 500; a request without a signature in 403 | Not modelled. The driver sends neither |
| The same SSH key can be registered twice, under two numbers | Not modelled. The driver registers one key for an order and removes it by its number |
| After an accepted deletion the machine still reads as running for about a second, then 404 | As expected: only the 404 counts |
| It offers nothing while the hypervisor cannot take another machine | The stand-in always offers |
| It states no transfer limit for a plan without one | The offer is hidden until the operator declares the bound in the account's descriptor |
| It does not use the customer's hostname: the guest is called `VM1` | Not shown to the customer as a difference (`pvr-zyu5`) |

## The cluster package

```sh
nix build .#kubernetes-test --print-build-logs && cat result/report.json
```

It starts two virtual machines without any other network: a single-node k3s with the images of `deploy/kubernetes/`, and a machine with the regtest
Lightning network, the provider's stand-in and the customers. It runs the command blocks of [the document](kubernetes.md) and of [the page on the token](provider-token.md) as they are written, from the first
deployment to a restore, with a journey of a customer between them. `report.json` has each step with its result and time. It needs `/dev/kvm`, 8 GiB of memory and
about 20 minutes. The service in it is the build with the test hooks, and the profile is `local-simulator`. The released image only
shows there that it starts, reads the database and refuses a wrong configuration.

A block with the mark `sh` in that document is executed by this test, and one with the mark `text` is not.

## Iteration check

Run `tools/iteration.sh` and `tools/postgres.sh` detached against the exact candidate. Both
remain required before merge. The iteration check runs the quick checks, Python units, W7,
controls and the `journey_multi_provider` journey:

```sh
PROVISIOND_HARNESS_PORT_BASE=25500 nix develop --command bash tools/iteration.sh --jobs 3 --seed 20261113 --evidence "$PROVISIOND_HARNESS_ROOT/iteration.json"
```

The unit tests, which include every journey, run through `tests/postgres/suite.py`. Each test that starts
databases is a process of its own; any other test module, and a module that writes one report on all its
tests, is one process. At most `--jobs` of them run at once, each with its own harness root and its own share
of the port bank, at least 20 ports a worker. The command fails unless the tests that ran are exactly the ones
that discovery finds; `python3 tests/postgres/suite.py --list` prints those. It leaves each part's output, and
`suite.json` with every part's tests, exit and time, in a `suite-*` folder under the harness root.

`--phase iteration` selects W7, controls and the journey phase in one harness invocation. W7 and
controls share the workers; `journey_multi_provider` runs by itself after them. `tools/iteration.sh`
adds the quick checks and Python units, reports every exit and elapsed time, and returns the
first nonzero exit. It performs no automatic rerun.

Keep the harness root on [memory-backed storage](#where-the-harness-root-lives), the project's
standing way to run this check at three workers (D-85).

A known
checkout-deadline or timing-window failure gets one explicitly recorded rerun. The full suite
still runs once before the PR, with the recorded rerun rule if needed, and may take longer than
20 minutes. Both commands require the capped unit, private root and TMPDIR described above; use
a private `CARGO_TARGET_DIR`.

## Full suite

Run the complete database, transactional-core and defect-control inventory before publication from fresh private directories:

```sh
PROVISIOND_HARNESS_PORT_BASE=25500 nix develop --command bash tools/postgres.sh --jobs 1 --seed 20261113 --evidence "$PROVISIOND_HARNESS_ROOT/acceptance.json"
```

The full suite uses `--jobs N` (default 6, accepted range 1–50), with a single global worker
bound across phases, W6 cases, W7 children and controls. Choose a ten-port-aligned base in 25500–25990
that leaves room for all workers below the exclusive `PROVISIOND_HARNESS_PORT_LIMIT`, which
defaults to 26000. Set disjoint ranges for concurrent suites so each can rotate among free
ten-port slots. Base 25500 supports up to 50 workers at the default limit. Every allocation
checks all ten ports. The harness refuses if 25500–25999 overlaps the kernel's
configured ephemeral range; it does not change that range. Mutable resources are isolated and
selected timing-sensitive histories run exclusively. Before publication use 2–3 workers or
serial execution; the final recorded run used `--jobs 1`.

The aggregate manifest retains absolute paths in its child-command records. Redact identifying
paths before sharing or committing it.

The full suite performs bootstrap, replication loss/rebuild, physical backup/archive restore, connection and
destination checks, sent-COMMIT cancellation/retention, warnings, lost replies, backend crash,
primary restart, residual-backend and bounded-process-stop fixtures, retained-object deadline
closure, caller-runtime shutdown, constructor cancellation/deadlines, the transactional core,
the complete HTTP funding/create workflow, a default-feature workflow, W5 interruption scenarios,
W7 recovery scenarios, forty-four defect controls, the `journey_multi_provider` journey (run by itself
after the other phases), and cleanup. The parent accepts a failing control only with its
exact exit code and intended assertion after observed fault activation. A scenario/setup/cleanup failure makes the command
non-zero. The aggregate manifest requires all twelve phases (W1, checks, commits, regressions, corrections,
core, workflow, W5, W6, W7, controls, journey). The default-feature check, `default-workflow`, is not
a phase of its own there: its result is recorded under `workflow` as `default_workflow`, and its failure
fails that phase. Each phase, and `default-workflow`, writes its own sanitized manifest and retains raw
evidence under the private harness root.

## Recording evidence

`python3 tools/evidence_compiler.py run --scenario ID` runs scenarios of `tools/evidence_scenarios.json` on a
clean commit and writes their records and one manifest under `evidence/runs/`. It needs the same three
`PROVISIOND_HARNESS_*` variables as the harness. `--jobs N` runs N scenarios at a time, each with its own
share of the ports up to 25999. Each builds about 3 GB below `PROVISIOND_HARNESS_ROOT`, which counts as
memory when that is memory-backed: three at a time fit in 16 GB with `CARGO_INCREMENTAL=0`. If one scenario
is refused, no manifest is written. The scenario `purchase_real_provider` also needs the virtual machine that
[its section](#a-purchase-from-the-real-provider-software) builds, in the checkout that records.

## The books against the model

Every case built on `Workflow` ends by replaying what its database recorded through the specification's model of
the books ([D-141](decisions.md#d-141-the-recorded-books-are-replayed-through-the-specifications-model) says which row becomes which
event, and what is not covered). That includes the W5, W6 and W7 cases and the restart, metering and solvency journeys.
The runner builds the oracle with the service; by hand it is `lake build oracle` in `lean/`, about four minutes the first time.

- A case fails with the first row that the model cannot write and the reason. Its history stays in
  `books-history.json` under the case's folder. `oracle.translate` turns that file into the input of `oracle replay`.
- The `books_replayed` event of the case's manifest counts the rows that were covered and, by reason, those that were not.
  Rows not covered are not a pass ([recorded counts](../evidence/books-model.md)). A write of a test's own to a money table is noted by a trigger that the harness installs
  (`tests/postgres/rate_fixture.sql`), so it is never taken for the product's.
- `books_retained` compares the acknowledged history with the promoted one in every W7 case that promotes. After
  the lossy restore it must refuse.
- `w6_late_attach` shows that the replay can refuse. In a copy of its own history it changes an amount, a commitment's owner, a
  mark, a stop and a released reserve, one at a time, and each is refused at its row (`books_refusals`).

### What the store refuses, and what it cannot

Each part of the model's invariant that one row or one key can state is a constraint. Migration 0026 added those marked
**new**; `ill_formed` in `tests/postgres/w6.py` breaks each of them once and reads its name in the refusal. "Replay" is the oracle.

| Part of the invariant | What holds it |
| --- | --- |
| `TenantWf.noDupCommitments` | Primary key; one open commitment for a machine (`commitment_machine_open`) |
| `TenantWf.reservedNonneg` | `reserved_sats>=0`. **New:** a closed commitment holds nothing |
| `TenantWf.availableEq`, `availableNonneg` | Several rows: the balance less every open reserve. The ledger's code under the tenant's lock, and the replay |
| `BooksWf.noDupTenants` | Primary key of `tenants` |
| `BooksWf.balance` | One entry: `balance_after>=0`, unique `(tenant_id,seq)`. **New:** a payment and its credit have one tenant and one amount; credits add and debits subtract. The running sum: the ledger audit and the replay |
| `BooksWf.postingsWf` | **New:** a clamped part is above zero. That customer and operator parts add up to the computed debit needs two rows: the replay |
| Whose commitment pays (`Obligation`) | **New:** a debit names a commitment, of its own tenant; a machine's commitment is its tenant's. That it is its order's: the replay |
| `SnapOk.noDupMachines`, `uniqueKey` | Primary key; unique `(provider_account,external_id)` |
| `SnapOk.meter` | `credit_den>0`. **New:** the customer's rate is not negative. The credit's range is **not** a constraint: LDG-72 quarantines a meter with a bad credit and keeps the row, and a constraint would refuse the upgrade instead |
| `SnapOk.gap`, `clipped`, `gapNoRow`, `row` | Need the provider's own counters. The meter's code; the replay checks the marks against the recorded stop |
| `SnapOk.split` | **New:** an outage's seconds are those between its ends, and a subject has one open outage. That outages do not overlap each other or charged time: the replay |
| `SnapOk.fees`, `unpaid`, `uncarried`, `orders`, `terminated` | Need rows of several tables and the provider's side. Code, and the replay for the fees that were booked |
| `SnapOk.gone` | **New:** a gone machine has no fence. That its mark reached its stop: the replay |
| `RunwayOk.marked` | Compares with the clock, which a constraint cannot read |
| `RunwayOk.backed`, `spent`, `creates` | Several rows. The sweep and the worker's fence transaction |
| `StateWf.stands` | One open episode for a machine (`episode_open`). **New:** a fence is an episode of the same machine. That it is open: the replay |
| `StateWf.rows`, `snaps`, `acksRecord` | Compare two moments of one store: `books_retained` |
| `StateWf.world`, `calls`, `facts`, `parked`, `sent`, `covered` | The provider's side and the calls to it. Not stored; the journeys |
| `StateWf.passed`, `heldStopped` | One open incident (`recovery_one_open`). The rest is the recovery code; not replayed |

## Focused phases and cases

### Commits, regressions and W5

The `commits` and `regressions` phases can also run alone with the same harness options.
`--phase w5` runs the complete interruption inventory; `--phase w5 --case w5_claim_reply`
selects one boundary with the same allocation options. `--phase controls --case w5_controls`
runs the five W5 sensitivity controls and the direct release-assertion probe. Focused manifests
do not satisfy the complete 26-selector W5 inventory. The [W5 report](../evidence/w5/report.md)
records the final ten-phase run, protected
unchanged-runtime regressions, and completion-only COMMIT accounting. One checked, dedicated
read-only engine observer attributes actual SyncRep spans; missing evidence stays charged.
Observer loss can cause a conservative exhaustion exit, while a live transport withholding a
COMMIT reply forever causes no accounting exit. Original stop bounds remain independent.
This is selected historical W5 coverage, with the known limits in D-37–D-39.
[W6](../evidence/w6/report.md) adds simulator reconciliation and deletion; deployment-wide saturation
remains deferred to W8; local recovery incidents are described in
[recovery](recovery.md).
The protected unchanged-runtime comparisons are reproducible in the same private allocation with
`nix develop --command python3 tests/postgres/w5_baseline.py --evidence <private-baseline-manifest>`.
The runner exports the fixed base, overlays fixtures only and verifies runtime/dependency hashes
before and after; it creates no branch or tag and leaves this checkout untouched.
For a focused regression, use `--phase regressions --case session`, `--case transaction`,
`--case runtime`, or `--case cancelled` (a read call or destination attempt dropped mid-flight). [Fresh acceptance and red/green results](../evidence/r2.md) distinguish the
historical suites from coverage of both corrected lifetime defects. This local TCP spike disables
TLS and runs no product components on a promoted/restored history. It demonstrates only the
implemented subset. DB-10 saturation remains not run (W8).

### Corrections and transactional core

Focused commands use `--phase corrections --case verify_cancel`, `--phase core --case migrations`,
`--case money`, `--case claims`, `--case generation`, `--case stops` or `--case external`.
The additional core cases are `claim_cancel`, `defer_cancel`, `licensing_stop`, `outcome_stop`, `replacement_outcome`, `deadline`,
`lock_observers`, `terminal_zero`, `terminal_capacity`, `loss_stop`, `queued_claim`, `displaced_record`, `surface`, `predispatch` and `startup`. They exercise caller cancellation,
licensing SQL/retry/COMMIT stops, returned outcomes, actual autonomous deadline exits, concurrent
lock observers, terminal guard refusals and capacity reuse, user stops after detected loss,
engine-only methods, live dispatch position and real engine startup. Queued-entry checks hold the
component mutex and pool separately across detection. Displaced-record checks withhold the
original COMMIT reply past its deadline, including a later observer and lock loss. The concurrent
observer check compares the earlier exact deadline/identity after fan-out registration.
The replacement-outcome case holds A's verified return across B's claim, verifies A's own
zero-row record and B's refusal without its own result, then settles B's distinct result once.
Queued waits require one pending attempt with no precommit retry and actual checked-entry
refusal. `--case queued_claim_pool --defect queued_claim_pool` isolates the pool defect;
the canonical controls include both queued entry and pool windows.
`--phase controls` runs all forty-four required defects. Each defect requires its exact phase/case;
unknown or mismatched selectors exit nonzero before setup. The canonical command includes every
control and accepts only its intended assertion failure after activation and successful cleanup.
ENG-05 simulator reconciliation is recorded in W6. DB-10 deployment-wide saturation remains
`not run` for W8. W5 demonstrates ENG-07's named create-record replication-freeze arm.
[Historical W3 acceptance](../evidence/w3.md) retains its original tested source. The
[defer cancellation supplement](../evidence/defer/report.md) records its seven-phase run,
27 negative controls, original-runtime reproduction and claim-specific capacity return.

### Customer workflow

The focused keyed-retention regression is `--phase workflow --case w4_retention`; its four
checks also run in the complete workflow phase. The [retention supplement](../evidence/retention-horizon/report.md)
records the unchanged-baseline failure, fixed outcomes and tested limits.

[W4 local workflow evidence](../evidence/w4/report.md) records the nine-phase acceptance run,
30 activated sensitivity controls, 32 original-runtime regression arms and three tooling regressions
(startup cleanup, concurrent simulator resource retention and search during creation). The focused preflight case is
`--phase workflow --case w4_preflight`; its
`w4_restart_error` and `w4_stop_error` selectors isolate the existing restart and survived-stop arms.
These cases check complete operation errors through authenticated detail and list HTTP reads.
`--phase w6 --case w6_kill_before_order` interrupts a create on both sides of its licence, and
`w6_failure_before_order` records a failure or a stop there. Both read the error and the operation view.
The `--phase workflow --case w4_simulator` selector forces two separate-process HTTP orders through
overlapping acceptance/allocation, checks their four effect stages, and retains both resources through
simulator restart and durable replay. It also holds an active search iterator while another order
creates its resource, then checks both HTTP responses and live/replayed search/get associations.
Search filters a snapshot copied under the existing simulator lock. The complete runner includes both cases.
This is a simulator-only pre-conformance subset; the report identifies the tested source and limits.

The focused `--phase workflow --case w4_expiry` selector uses default-feature binaries to
exercise deletion of a pending tenant after successful authentication and before request
serialization. It checks the exact 401 refusal, service and periodic-task liveness, session/lock
release, no invented business effects, valid deposits and replay/suspension ordering. The same
case runs in the complete workflow. [Expiry evidence](../evidence/expiry/report.md) records the
original-runtime red and fixed-runtime green.

The focused `--phase workflow --case w4_lock_dispatch` selector runs the real executable with an
active worker and a claim held in PostgreSQL `SyncRep`, then loses only the lifetime-lock session.
It also checks late and empty claim replies during the original record drain. Lock observation
continues independently of dispatch, with sent transactions retained until their reply, transport
death or process exit. The `--case w4_search_error` selector checks seven accepted verification
failures, retained provider identifiers in stored errors and authenticated detail/list reads,
open reserves and unchanged evidence across ordinary restart. Identifiers remain evidence for an
unresolved outcome. Both selectors run in the complete canonical workflow.

The `--phase workflow --case w4_verify_stop` selector checks survived cancellation during an
accepted create's pending search and confirming get. Use `w4_search_stop` or `w4_get_stop` to
isolate either window. Only the exact idle lifetime-lock session is terminated; the provider
request stays held through acknowledged cut-off recording and autonomous engine exit. Stored
errors and authenticated detail/list reads retain learned identifiers, accepted knowledge,
frozen terms and the open reserve across ordinary successor startup, with no second purchase.
Both windows also run in the complete canonical workflow. These are additional checks of the
existing identifier correction, with no new runtime defect established.

### Reconciliation and deletion (W6)

`--phase w6` runs every required case by itself, at most `--jobs` at a time. Each case has its own cluster,
ports and folder, so no case can depend on another and the order does not matter. `--order reversed` starts
them backwards. `w6_default_hooks` starts last, waits for every worker slot and runs alone. A failed case
stops no other. Each case writes its manifest next to the phase's, and the phase passes only if every case
ran once, passed and cleaned up. A focused `--case` cannot satisfy aggregate acceptance.
`--phase controls --case w6_controls` runs the four new exact-assertion controls. The
[W6 report](../evidence/w6/report.md) records the final eleven-phase command, unchanged-base
regressions, source protection and explicit limits.
