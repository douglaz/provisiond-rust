# Implementation decisions

This file records implementation and operating choices the pinned specification
(`douglaz/provisiond@31745dc2cb094bfecced4445751dd963e530062e`) leaves open. A decision here never
creates or changes a provisiond requirement. If a choice turns out to need a requirement change, stop
the affected path and raise it against the specification instead.

Each entry names its basis. An evidence-based entry cites the commands, versions and recorded results
that settle it. An owner decision quotes the owner.

## Settled

### D-1. Implementation repository

**Decided 2026-11-05 by the owner.** Asked where the implementation code should live, the owner
answered **"provisiond-rust"**. The repository is `github.com/douglaz/provisiond-rust`, public, kept
separate from the specification repository. The owner named no visibility; public matches the
specification repository and can be changed by the owner. One bootstrap commit, then pull requests
only; merges need the owner.

Basis (implementation plan, section 9): "Keep specification and implementation ownership separate."

### D-2. Language and workspace layout

**Plan proposal, adopted for W0.** The specification is language-neutral. The implementation plan
proposes "Rust, with one small workspace", and describes that as "an engineering proposal, not a
requirement attributed to the repository". The workspace is a single Cargo package `provisiond` with
`api`, `engine` and `migrate` binaries. Module directories from the plan's proposed layout are added
when the work package that needs them starts, not as empty placeholders.

### D-3. PostgreSQL and physical bootstrap

**Measured 2026-11-05.** Use nixpkgs `postgresql_18` at
`aff8a0b28396750446e5537a96461bc4facdb287`: PostgreSQL 18.6 (`postgres --version`).
The complete tool/OS versions and command statuses are in [W1 evidence](../evidence/r2-final-w1.json).
`nix develop --command python3 tests/postgres/harness.py --phase w1 --seed 20261105 --evidence evidence/r2-final-w1.json`
exited 0: fresh bootstrap, loss and rebuild of the sole designated standby, verified
`pg_basebackup -X stream`, archived-WAL restore of a post-backup fixture, explicit promotion,
and cleanup all passed. Raw logs remain at the manifest's owned evidence path.

`initdb` creates the isolated administrator. A single-user, offline catalog initialization creates
only the SCRAM replication role before the primary first accepts connections; it leaves
`synchronous_commit=on`. No component schema, migration, financial state or incident exists at
that point. Every subsequent catalog and fixture write waits for `FIRST 1 (provisiond_sync)`.
The physical backup stream uses `bootstrap_backup`; the standby is explicitly configured as
`replicator` / `provisiond_sync` before it starts. No maintenance commit-mode exception is used.
An initial setup experiment attempting to demote the bootstrap superuser failed (PostgreSQL
refuses it); that approach is absent from the harness. Setup failures are not resilience passes.

Deployment must preserve exclusive credentials and data provenance, the designated role/name,
actual primary history, replication settings and exclusion of transaction pooling. The drill
retains the verified-backup chain, system identifiers, timeline observations and sampled flush
catch-up; equal positions or timeline labels alone do not establish record agreement. The harness
cannot prove these duties on another deployment. Promotion/restore is infrastructure-only, with
components stopped; STO-54 incident handling is not implemented.

### D-5. Narrow statistics function

**Measured 2026-11-05.** [The fixture grants](../tests/postgres/privileges.sql) use a
NOLOGIN `stats_reader` with `pg_read_all_stats`, owning only `store_guard.sample()`.
The VOLATILE SECURITY DEFINER function pins `search_path=pg_catalog`, has no arguments,
returns only the designated sender's seven necessary fields, and grants PUBLIC no execution.
`app` gets schema USAGE and function EXECUTE, with no owner membership or direct statistics grant.
Its destination table grants are separate. No function can perform an administrative mutation.
This is narrower than giving every application session `pg_read_all_stats`.

`nix develop --command python3 tests/postgres/harness.py --phase checks --seed 20261105 --evidence evidence/r2-final-checks.json`
exited 0. [Evidence](../evidence/r2-final-checks.json) records denied schema/function access, actual
NULL stats under SECURITY INVOKER, raw stats hidden from `app`, and refusals of file reading,
configuration reload, setting the owner role and creating an object in the protected schema.
A SQL adapter tests the wrong-role predicate separately from real topology faults; it is not
represented as a history or authentication proof. The real HBA rejects a different replication role.
The deployment still owns standby provenance and exclusive authentication; a name or numeric
flush comparison cannot establish history agreement.

### D-4. Rust client, ordinary pools and process-owned COMMITs

**Measured 2026-11-05.** Select `tokio-postgres 0.7.18`, `deadpool 0.12.3`, `tokio 1.54.1`
and `socket2 0.6.5` (exact transitive dependencies in Cargo.lock).
The fresh follow-up command
`nix develop --command bash tools/postgres.sh --evidence evidence/r2-final.json` exited 0,
including the complete prior inventory, original controls (42/43), and the new lifetime regressions.
[Follow-up evidence](../evidence/r2.md) records three intended assertion failures (exit 1 each)
against unchanged `acc410c` runtime source in a disposable checkout, then the same assertions
passing against the corrected source. The older command below passed its recorded cases but did
not exercise retained-object timeout closure or destruction of the initiating I/O runtime.

`Session::close` now taints and signals the supervised driver immediately on ordinary query,
transaction-execute or read-only-check deadline expiry, even while the caller retains the object.
No cancel request is sent. A caller that drops a read call or a `Store::destination` attempt
mid-flight also closes that session; the `cancelled` regression withholds the reply, drops the
caller, and checks the next checkout is a new backend. Against the pre-fix `043d8ae` store source
it fails for both arms ([red evidence](../evidence/r2-red-cancelled.json)) and passes in the full
command above. `Manager::create` constructs and authenticates TCP sockets through
`Process::run` on the supervisor's own reactor before use; moving only the driver cannot transfer
Tokio's reactor registration. Bounded construction is cancelled when its result receiver vanishes;
undelivered results are dropped. Measured authentication/admission cancellation and authentication
deadline fixtures show unused sockets closing and replacements passing admission. This retains
ordinary pools and the existing per-COMMIT ownership structure.

The actual Store regression destroys the initiating runtime after observed SyncRep while the
process survives: the original socket and checkout remain held, another write checkout is refused,
and restoring the standby produces the real acknowledged reply on that same connection. The
retained timeout fixtures observe client EOF separately from server state; the transaction's
independent idle timeout does not stand in for local closure. D-6 stays provisional/Open for W8.

`nix develop --command bash tools/postgres.sh --evidence evidence/r2-final.json`
exited 0, including both intended failing controls. [Recorded lifecycle evidence](../evidence/r2-final-commits.json)
shows request timeout/drop/worker cancellation retaining the original checkout and physical
transport through actual SyncRep, bounded checkout refusal, clean completion after catch-up,
real driver warnings and lost replies, new-session checks after backend crash and primary restart,
residual backends after process exit, and bounded whole-process stop. These supplement the
[connection/destination evidence](../evidence/r2-final-checks.json). The final combined command is
`nix develop --command bash tools/postgres.sh --evidence evidence/r2-final.json`; its recorded
phase statuses are in [the combined manifest](../evidence/r2-final.json).

Inspection of the installed driver's `connection.rs` (`poll_read`, `poll_message`, `poll_write`)
and `simple_query.rs` showed notices are separate messages, complete simple queries end at
ReadyForQuery, and dropped query futures can leave response draining active. `Session` explicitly
closes its supervised driver on pre-COMMIT discard. A small bounded TCP frame observer preserves
CommandComplete tags and ReadyForQuery status, which the driver's row-count-only query API hides;
fragmentation tests run without PostgreSQL. It records no authentication or row payloads. The
prototype supports one TCP endpoint with `sslmode=disable`; this is a local spike, not a production
TLS/deployment implementation. Kernel keepalive getters and server SHOW values verify both ends.

`Store::commit` synchronously registers ownership before possible dispatch. The retained process
thread drives a task set containing drivers and per-COMMIT owners; it observes outcomes even after
a receiver disappears. Owners retain the original deadpool object, and have no deadline or retry.
Panic guards abort before unwinding can release their checkout; dropping a live process supervisor
also aborts. Shutdown closes admission and drains; a bound expiry requires whole-process exit,
without claiming rollback. This is process lifecycle support, not product OPS-21 stop records.

On this PostgreSQL 18.6/C locale, deliberate isolated backend cancellation emitted severity
`WARNING`, SQLSTATE `01000`, primary message `canceling wait for synchronous replication due to
user request`, the specified replication DETAIL, and then apparent `COMMIT` completion. Any WARNING
associated with COMMIT is conservatively unresolved, even with that completion. Such sessions close.
Only a clean complete COMMIT reply with idle status acknowledges; explicit rollback or known
constraint/serialization/deadlock rejection with a complete idle reply is rejected. Other errors,
missing replies and transport death are unresolved. No component cancel packet was observed.
Eligible OPS-49 whole-transaction retries belong to the engine caller (D-12), never this owner.

### D-10. Store boundaries and local transport measurements

STO-7/STO-55 retain the existing driver, pools, protocol observer and process-owned COMMIT path.
Raw production caller SQL is absent; typed business statements and internal migration/advance
settings are the admitted surface. Pending setting verification observes receipt cancellation;
possible COMMIT dispatch begins an irrevocable owner that retains the original checkout and
component permit. The notice cap is 16 payloads per physical session, reset at BEGIN, with an
independent sticky warning bit scoped to the actual COMMIT attempt.

The provisional 250 ms whole-checkout bound remains unchanged, including cold construction,
authentication, settings and admission. A controlled cold-admission comparison changed only both
fixture proxy sockets' TCP_NODELAY values. The recorded first comparison retained all four samples
per mode: off, 252.59/252.51/252.65/250.80 ms (three refusals); on,
48.29/48.84/48.13/51.76 ms (all admitted). This supports enabling the option on the fixture sockets;
it does not establish Nagle/delayed ACK as the underlying mechanism. The command
`PROVISIOND_HARNESS_PORT_BASE=55430 nix develop --command python3 tests/postgres/harness.py --phase corrections --seed 20261106`
exited 0. Its raw record is `<run-dir>/corrections-4391fq37/manifest.json`; superseded experiments
stay outside git. The original verification-cancellation assertion ran against the pre-fix runtime
and exited 1 at the intended closure assertion (`<run-dir>/corrections-ln6f7bqj/manifest.json`),
then the same assertion passed after correction. The final committed-source run retained all four
samples in each mode: off, 213.51/214.58/211.85/252.19 ms (one refusal); on,
48.40/48.14/49.26/48.46 ms (all admitted). [Final corrections](../evidence/w3-final-corrections.json)
and [the twenty-six controls](../evidence/w3-final-controls.json) record the integrated green/red results.
The complete commands, statuses and source identity are below. D-6 remains Open for W8.

Measured environment: PostgreSQL 18.6, rustc 1.97.1, cargo 1.97.0, Python 3.14.7, Nix 2.34.9;
tokio-postgres 0.7.18, deadpool 0.12.3, tokio 1.54.1, socket2 0.6.5. Cargo.lock and final manifests
retain exact versions. No production timeout or outage bound is selected by this experiment.

### D-11. Offline schema and bootstrap representation

STO-12/STO-13 use one transactional migration, schema/semantic version 1/1, ordinary index builds,
no SQL splitting and no nontransactional migration. The fixed migration key is
`0x50524f564d494752`; the distinct startup key is `0x50524f5653544152`. Deployment bootstrap owns
the pre-migration observer boundary: `tests/postgres/privileges.sql` grants app and migrator only
schema USAGE/function EXECUTE, with the existing pinned SECURITY DEFINER search path, no owner
membership and no broad statistics grant. Bootstrap creates an empty schema owned by migrator.
DDL/history completion use the ordinary synchronous COMMIT owner. Reconnect after lock-timeout
retry is diagnosed separately from initial acquisition; a connection failure is never retried.

The first-slice schema uses UUID identities, bigint signed satoshis, check-constrained text states,
JSONB closed summaries and explicit reference columns. Partial unique indexes enforce one
non-yielded running operation and one open commitment per machine. Ledger and deposit history
have no tenant FK; retained triggers protect the generation, tenant identities, deposits and
append-only ledger. Payments link one nonnull unique credit per unique rail identity. Principal
scope alone owns request receipt uniqueness. This is not a claim of the entire logical schema.

[Final core evidence](../evidence/w3-final-core.json), REL-02, records fresh, no-op and concurrent
runners; atomic DDL failure; a lost reply after durable history completion; supported and
unsupported schema/semantics through both real binaries; and one-attempt initial/reconnect
refusal with distinct reasons. Complete integrated commands and statuses are below.

### D-12. Engine entry and local concurrency

OVR-9/OPS-15/47/50 and STO-55 use an engine handle that exposes only fenced components. Each
component owns one semaphore permit through transaction completion, including process-owned
COMMIT. A separate entry mutex serializes generation checks with fatal-latch observation. Every
ordinary engine transaction begins READ WRITE, then reads the singleton FOR SHARE first; this
also implements provider-licensing reads. PostgreSQL refuses FOR SHARE in READ ONLY mode; the
local app role has the required generation UPDATE privilege. API components omit the fence.

The generation advance has a dedicated admitted transaction containing the replacement and its
required SET LOCAL configuration, with a client floor covering the selected startup bound. Its
acknowledgment precedes the bounded, per-row ordinary restart pass. An open incident refuses the
unsupported recovery path. The local profile uses three worker write slots, one compatibility
read slot and a dedicated lock session; startup checks these limits against ordinary capacity.
Worker count can be stated through `PROVISIOND_WORKERS`. A worker semaphore reserves capacity
before claiming and retains it through execution and records; simultaneous callers cannot exceed
the declared count. The regression first observed four claims for three workers (exit 1 at the
intended assertion), then three claims and one pre-transaction refusal after the fix (exit 0).
[Final core evidence](../evidence/w3-final-core.json) includes that overlapping four-caller check.
The fixture startup wait is 500 ms,
Store-retry budget 2000 ms, Stop-record bound 1000 ms, migration lock timeout 500 ms and two
lock-timeout retries. These values extend the provisional fixture register; D-6 stays Open.

Worker outcomes and after-return settlement loops are process-owned. A first stop gives an
existing settlement its own absolute Stop-record deadline; loss does not reset an older record.
Store errors charge whole attempts and backoff; serialization failures retry immediately without
charging that budget. Sent-COMMIT standby waits are excluded from that budget. Stop-record expiry
requires process exit and cannot release a sent owner while keeping the engine alive. No claim
reply uncertainty is retried blind. Unsupported parent/install/rescue/recovery paths are not built.

### D-13. Monetary slice and simulator terms

LDG-35 uses transaction advisory locks on `(1347572814, hashtext(tenant_id))`, ordered by ascending
ASCII tenant identifier, without a live tenant row. Hash collisions can reduce concurrency; they
do not permit concurrent writes for the same tenant. LDG-70 reads indexed latest seq/balance_after;
a separate explicit audit recomputes prefixes and durably blocks new create admission on mismatch.
Repair/re-enable is an offline operator responsibility, not a replication-drift controller.

STO-23/27 and LDG-11 compose balance authorization, conditional resource exclusion, commitment,
operation and principal receipt. Resource claims have no expiry; known settlement releases them.
Receipts in this local fixture use a one-day horizon, not a selected production retention value.
STO-30/31 use payment identity rather than deposit/event identity, actual settled values and one
atomic credit/payment transaction. No reservation entry is posted. Verified-create settlement
repeats status, machine, setup/nonzero-unit debits, versioned commitment decrements, retained
snapshots/references and exclusion changes as one unit. Clamp overflow records the operator's
native-cost remainder; late attach and full metering remain unsupported. Every failed business
method makes its transaction uncommittable.

Offer and conversion inputs are simulator terms, not a first real provider/product decision.
The retained offer/charge shapes are closed; setup/unit conversion evidence is copied into debits.
The same component gate instruments provider, rail and rescue entries. No real providers, purchases
or funds are involved. [Final core evidence](../evidence/w3-final-core.json) records concurrent
payments/admissions, reverse-order tenant-lock inputs, multirow settlement replay, resource
exclusion, retained constraints and the durable audit halt. D-7, D-8 and D-9 are unchanged.

### D-14. Claim and stop ownership

OPS-49 claims now run under the existing process supervisor from reservation through
acknowledgment and worker registration. The caller holds a receipt; losing it leaves exactly one
registered worker and its original capacity, or fatal handling for an uncertain claim. No provider
entry follows an unlearned result. OPS-21 execution is registered before licensing, and its owner
covers the current transaction, retry loop and provider handoff. A stop permits the current sent
COMMIT to finish, prevents another licensing attempt/dispatch, then records. Stop registration
and actual simulator entry arbitrate under the worker lock. Create cut-offs use that live position;
ordinary restart alone keeps OPS-15's conservative `about_to_order_at` rule.

An execution publishes its final outcome before acknowledging termination; the stop record reads
that outcome afterward. Record deadline and observed result share one mutex. A supervisor watchdog
owns the first absolute deadline independently of `wait_records`, and the transaction loop checks
it before another attempt. Late completion cannot become timely acknowledgment. Expiry logs every
record not observed landed and exits the whole process nonzero, retaining sent-COMMIT ownership
until that exit. The Store-retry budget remains independent. Lock-loss observation alone is
serialized through fan-out and record completion; repeated observers cannot invent a later stop,
and an existing record keeps its first deadline. A real later stop retains its exit.

OPS-22 terminal completion distinguishes acknowledgment of the guarded effect (`Ok(true)`)
from acknowledgment of a zero-row refusal (`Ok(false)`). Both end that execution; only the former
is reported landed. The latter emits the observed guard refusal without asserting a restart.
Completion publishes the result and retires only the matching claim under the worker/record
locks. Records retain their original capacity permit while pending, including when a newer claim
replaces the registry entry; captured waiters retain their record result. Errors retain ownership
and the existing retry/deadline/exit handling. Four stop completions can reuse three slots.

OPS-21/47 detection stores its first monotonic timestamp and emits the loss log under the same
short mutex used by user-stop registration. Fan-out uses that timestamp for new records. A user
stop after detection exits as a later stop even before fan-out registers that worker; it never
waits on the observation mutex or repeats a sent record. An earlier record keeps its deadline
and identity through concurrent observers. Actual claims and the represented periodic admission
boundary refuse new work after detection. [Core evidence](../evidence/w3-final-core.json) and
[controls](../evidence/w3-final-controls.json) exercise both temporal orders. The three new
assertions first exited 1 on the original faulty completion/ordering logic at `f026454`, with
observation hooks only, then passed on final source. The red manifests retain that original
source identity as well as each final-source defect reproduction.

OPS-50's generation-first entry installs a private transaction capability only after the check.
Public claim/defer/reacquire/licensing/settlement methods require it before business SQL. API
admission/payment transactions remain unfenced. The exceptional held-generation fixture calls an
internal primitive only in the opt-in hooks build.

OVR-19's **Startup-lock connection keepalives** row explicitly shares the local pooled assignment:
client/server idle 2 s, interval 1 s, count 2. `StartupKeepalives` validates positive whole seconds
within PostgreSQL's signed range and a supported positive count before constructing the dedicated
transport. The shared session factory verifies client socket getters; a separate lock-session
observation checks all three server settings against that assignment. These are local-profile
values, not independently tunable production parameters. D-6 remains Open for W8.

Focused PostgreSQL commands for claim cancellation, licensing stops, returned-outcome publication,
unpolled deadlines, concurrent lock observers, live position and unfenced methods first exited 1
at their intended assertions on the supplied runtime logic, then exited 0 after correction.
`nix develop --command bash tools/check.sh` exited 0. The final committed-source gate, full
seven-phase acceptance and twenty-six targeted controls are recorded in [W3 acceptance](../evidence/w3.md).
The final manifests replace earlier W3 manifests; earlier passing inventory did not check these
ownership boundaries. Test-hook runtimes are identified as such; default-feature build validation
uses a separate target directory. No production policy or timing bound changed.

Concrete acceptance windows use only opt-in holds at claim registration, licensing retry/entry,
returned-outcome publication and lock-loss registration. Simulator external identities include the
operation ID to avoid cross-scenario collisions. Setup funding checks acknowledgment and permits
at most three API requests for the same payment identity after a recorded cold-checkout refusal;
this is a fixture replay, not an engine retry or an increased checkout bound. Other setup errors
fail. Fault tests retain their own assertions and do not use that replay to hide a fault.

### D-15. Claim dispatch arbitration and active record identity

**Measured 2026-11-06.** OPS-47 checked claim entry shares the loss-publication mutex after the
component-entry wait and the whole 250 ms pool acquisition. `Store::begin_checked` holds that
short guard only for the initial poll of BEGIN, then releases it before awaiting a reply.
Inspection of the locked tokio-postgres 0.7.18 `simple_query.rs::simple_query` and
`client.rs::simple_query` shows submission precedes the first response wait. No extra checkout
or blocking lock across store I/O is introduced. OPS-50's first generation statement and fatal
mismatch remain enforced. Ordinary record/settlement transactions remain permitted after loss.
Claims already dispatched can finish uncertain work; registration after detection attaches a
stop using the original loss timestamp. Refused queued entry is returned without another claim
attempt. There is still no production periodic scheduler.

OPS-21 active records are keyed by `(operation id, claim number)` independently of the current
worker map. Their results and original permits/deadlines survive worker replacement. New observers
and expiry use that active registry; expiry names operation and claim. Terminal success/refusal
removes the active entry, with captured observers retaining the result. Errors remain visible until
the required exit. Lock order is worker registry, active records, record state; no new lock crosses
an asynchronous store wait. Existing user-stop arbitration also takes the loss mutex under the
worker registry, before record access.

The focused real-PG commands `nix develop --command python3 tests/postgres/harness.py --phase core
--case <case> --seed 20261106 --evidence <raw-manifest>` exited 0 for `queued_claim`,
`displaced_record`, `lock_observers`, `terminal_zero` and `claim_cancel` after correction
(raw manifests under `<run-dir>/pending-green-i53_n1v2`). The first two safety assertions exited 1
on the faulty 916a46f runtime paths with observation hooks only. A deliberate post-registration
deadline reset exited 1 at the new comparison; it is a check-sensitivity control, not a newly
found runtime reset defect. [W3 acceptance](../evidence/w3.md) and the final core/three red manifests
record source hashes, intended assertions and successful cleanup. The final committed-source gate
and complete seven-phase command each exited 0, with 24 controls each exiting 1 as intended.
Versions remain PostgreSQL 18.6, rustc 1.97.1, tokio-postgres 0.7.18 and deadpool 0.12.3;
full version identity is in the final manifests. D-6/7/8/9 remain Open.

### Historical evidence basis for D-10 through D-15

**Measured 2026-11-06.** Tested implementation `6a2511abf38d2b9cb2377f6772bb599c85b4bb46`,
source-bundle SHA-256 `e9ac95f7c9d3b175679c3683c7f45672f3673a6973469dfe1d99c0c9dec9da1f`,
against the unchanged specification pin. The manifests recorded no source dirt. This historical run and its manifests remain in git
history. D-16 and the current acceptance report record the subsequent ownership correction and
fresh final validation; the current final manifests supersede those linked here.

- `nix develop --command bash tools/check.sh` exited **0** (format, lint and all
  unit/entry tests; no PostgreSQL started). [Gate record](../evidence/w3-gate.json) retains full-log
  hashes, default-feature binary build, port unit tests and invalid-selector refusals.
- `PROVISIOND_HARNESS_PORT_BASE=55430 nix develop --command bash tools/postgres.sh --seed 20261106 --evidence evidence/w3-final.json`
  exited **0**, all seven phases. [Aggregate](../evidence/w3-final.json) and
  [report](../evidence/w3.md) link every phase and each of twenty-four intended failing controls (exit 1).
  Cleanup passed for every positive and negative run. No real providers or funds were used.

Fixture transport/framing corrections preserve the 250 ms acquisition budget and
150 ms scheduling tolerance. D-14 separately records the runtime ownership corrections. The non-designated-backup test now distinguishes an
already-admitted fixed-target check from a separate cold admission, which must still refuse at
250 ms even with the backup sender ahead. A trace barrier precedes release of DB-06's post-read
fault. The busy-port fixture uses the allocation's own port and the harness's socket reuse mode.
Unused server slots remain bound without listening until needed, preventing this run's clients
from selecting those ports as ephemeral endpoints. These are isolated fixture mechanisms, not
host networking changes or a production connection-admission authority.

### D-16. Returned outcome ownership

**Measured 2026-11-06.** OPS-6/21/22 and STO-3 use one shared
`Arc<Mutex<Option<Outcome>>>` per claimed worker. Execution registration captures its claim,
component, termination acknowledgment and outcome cell together under the worker registry lock.
Execution publishes to that captured cell before setting its done flag. Stop registration captures
the same cell before a later claim can replace the worker; after termination it consumes that
cell's actual result under the original claim guard. A replacement owns a fresh empty cell.
The manual outcome setter checks the supplied claim, direct settlement rechecks its claim at
record registration, and stale direct writes do not borrow the replacement's component.
Provider handoff checks the captured execution identity under the existing stop-arbitration lock.
No lock crosses store I/O; cells expire with their execution/worker/record owners, without a
persistent table, execution-history registry or new supervisor. Existing deadlines and permits
remain unchanged.

`nix develop --command python3 tests/postgres/harness.py --phase core --case replacement_outcome
--seed 20261106 --evidence <run-dir>/outcome-correction/original-red.json` exited **1** at
`replacement claim must refuse settlement without its own outcome` on the unchanged `e9aec96`
runtime. All 15 runtime/migration file hashes match that commit; only four test fixtures changed,
so source dirt is recorded honestly. No runtime overlay was needed. PostgreSQL showed claim 3
`succeeded` with claim 1's external result after one simulator acceptance. Cleanup passed.
[The final publication control](../evidence/w3-red-replacement_outcome.json) retains that original
reproduction and the committed-source operation-only publication control (same assertion, exit 1).

Tested implementation `4f1fe6d5c40d39540ce0020a662c46bb81bd0f97`, source-bundle SHA-256
`987fcb89a2bf454a173c08396c97e19b0c9f84a68a49d1369ea9e158e09bc680`, has no source dirt.
`nix develop --command bash tools/check.sh` exited **0**.
`PROVISIOND_HARNESS_PORT_BASE=55430 nix develop --command bash tools/postgres.sh --seed 20261106 --evidence evidence/w3-final.json`
exited **0**, all seven phases: 80 positive entries, 26 intended assertion-failing controls
(exit 1 each), and successful cleanup in all 32 phase/control runs. The unchanged W2 negative
observations and deferred not-run entries remain separate. [Acceptance](../evidence/w3.md),
[aggregate](../evidence/w3-final.json), [gate](../evidence/w3-gate.json) and
[core](../evidence/w3-final-core.json) retain exact invocations/statuses, source identity and log hashes.

The new regression observes A's verified result at the actual stop-record handoff and acknowledged
zero-row refusal, unchanged B state/money/exclusion and retained capacity. B refuses settlement
without its own outcome, then makes its own distinguishable simulator call and atomically records
its machine/debits/commitment exactly once. Queued entry/pool acceptance now requires one original
pending attempt, no `claim_precommit_retry` or replacement attempt, and actual checked refusal;
the isolated pool admission control exits 1 at the intended forbidden-BEGIN assertion. Normal
lock-observer and deadline-reset runs require completed fan-out and a real post-registration read.
Only the explicitly selected pre-registration control keeps its earlier-snapshot fallback; both
observer controls exit 1 at their intended assertions. No runtime timing bound or retry policy changed.

Versions: PostgreSQL 18.6, rustc 1.97.1, cargo 1.97.0, Python 3.14.7, Nix 2.34.9;
tokio-postgres 0.7.18, deadpool 0.12.3 and tokio 1.54.1. The separate default-feature build exited 0;
runtime evidence uses `store-test-hooks`. Later documentation/evidence-only commits do not alter
these tested runtime/fixture files. D-6/7/8/9 remain Open.

### D-17. Process-owned defer completion

**Measured 2026-11-06.** OPS-8/6, STO-3/7/55 and OPS-49 use the existing
`Process::submit` supervisor for `Engine::defer`'s full transaction loop, completion and
claim-specific retirement. The waiter receives a `Result<bool>`; cancellation only drops that
receipt. The task captures the matching component and an independent clone of its original
worker permit before submission. Replacement of the operation-id entry cannot release that
permit before acknowledgment. Acknowledged true and false both retire only the original claim;
false remains a normal defer guard refusal, without settled-write fatal interpretation.
No transaction/retry, true-stop or generation-fence policy changes.

OPS-49/50 fatal completion exits independently of result delivery. A successful oneshot send is
not proof its receiver observed the result; a cancelled or indefinitely unpolled receiver cannot
suppress the already-required exit. The generation regression therefore observes actual exit 71,
supersession and no retries instead of requiring an API error reply before process exit.
The first canonical attempt on `35f8616` exited 1 when the old fixture waited for that reply;
its cleanup also failed because the fixture had not set the expected child status. That record
remains outside git and is summarized in [validation](../evidence/defer/validation.json).

The [original-runtime red](../evidence/defer/w3-red-defer_cancel.json) used unchanged base
`8d7e89110898ef8ad7addfc291adaa5bee7e8625`, with a fixture-only overlay. All 17
runtime/migration/dependency hashes match the base. It built, held the attributed real COMMIT
reply, joined caller cancellation, released the reply and observed durable queued state, then
exited 1 at the named capacity assertion; cleanup passed. The final manifest retains its exact
patch hash, complete source inventory, dirty state and separate log hashes alongside the final
focused control. Raw patches, builds and logs stay outside git.

Tested implementation `966751005c34721fecefedff7a210a390d657cb8`, source-bundle SHA-256
`9b5410a0395126ab6fc9c747fd8d29c81c2aaeb5e83331fb0642bfabdd920ce2`, had no source dirt. `nix develop --command bash tools/check.sh`
exited 0. `PROVISIOND_HARNESS_PORT_BASE=55430 nix develop --command bash tools/postgres.sh
--seed 20261106 --evidence <run-dir>/defer-repair/final-3/w3-defer-final.json` exited 0,
all seven phases: 81 positive entries and 27 intended failing controls (exit 1 each), with
successful final cleanup. Four cancelled defers reused three slots; stale true/false completion
retained the old permit until acknowledgment and preserved the newer worker and state. Cancelled
and live unpolled supersession receipts produced actual exit 71 with one refusal and no retry.
[Report](../evidence/defer/report.md), [aggregate](../evidence/defer/w3-defer-final.json) and
[validation](../evidence/defer/validation.json) preserve commands, source and stdout/stderr hashes.

Versions remain PostgreSQL 18.6, rustc 1.97.1, cargo 1.97.0, Python 3.14.7, Nix 2.34.9;
tokio-postgres 0.7.18, deadpool 0.12.3, tokio 1.54.1 and socket2 0.6.5. Runtime evidence
uses `store-test-hooks`. Prior W3 evidence still demonstrates its original commit; this is a
separate final supplement. ENG-05, ENG-07 and DB-10 remain not run; D-6/7/8/9 remain Open.

### D-18. Local customer service and simulator boundaries

**Measured 2026-11-08.** The `local-simulator` profile serves the customer subset listed in
`docs/scope.md` after compatibility checks. Authentication, strict I-JSON/JCS fingerprinting,
principal receipts, suspension and durable ceilings precede the ordered purchase tail. Failed
ordinary authentications consume bounded source-memory traffic allowances; successful principals
retain separate read/write budgets. Supported read configurations cover three fleet reads per
1000 ms advertised cadence, including partial windows. Token concurrency pacing is a constant
1000 ms independent of admission delay. No caller address is persisted.

The funding side ingests trusted simulator observations through `funding::credit`; customers cannot
credit themselves. One retained deposit accepts both payment identities and credits actual final
amounts once. Activation and one healthy assignable account are committed with the credit. Assignment
uses least-assigned count with account-name tie order under serialization. Activation still succeeds
when no healthy account exists, with a diagnostic and empty assignment; later assignment sweeps remain
deferred. Literal nonpayable TEST/SIMULATOR destinations, floors, expiry/finality and orphan limits
are disclosed. Concurrent simulator deliveries are serially ingested by one watcher; separate-client
core tests exercise concurrent payment transactions.

One virtual hourly simulator product, unlimited traffic, no billable attachments and a current-day
cancellation bound narrow the profile. Descriptors are immutable local configuration and must contain
no credentials. The API has no provider client, the engine has no rail/customer credential access,
and ledger code makes no external calls. The independent provider/rail processes keep fsync'd effect
records outside PostgreSQL. Only fully processed fixture delivery history is cleared between unrelated
fault windows; durable records remain. Dropped-order replies demonstrate unresolved reservation and
no resend, not automatic reconciliation or a complete cancellation workflow.

Ordinary fixture clients make at most three HTTP attempts for the same authenticated keyed
POST deposit/create after retryable checkout overload, honoring body and HTTP pacing with at most
one second of waiting per resend. Every replayed refusal and unchanged key/body digest is recorded.
Expected errors, reads, enrolment,
armed transport faults and defect builds remain direct; no engine startup or business-error retry
is added. Six fixture-only transport checks verify these guards; PostgreSQL workflow/control
assertions remain independent. This D-20-era fixture description is historical: D-71 supersedes
only the enrolment exclusion with the same finite three-attempt ordinary policy; its recorded run
and six checks retain their original scope and identity.

Core fixture admission setup mirrors the existing funding setup: at most three API requests with
the same frozen request/key, and only after a complete checkout-deadline refusal. Each refusal is
recorded. This adds no Store-internal retry, engine startup retry or target-fault retry; business
errors stop immediately.

### D-19. Accepted native coverage and settlement evidence

**Measured 2026-11-08.** `request_summary.offer.accepted_terms` retains the accepted offer, rate and
credential-free pricing descriptor. The API also retains the admitted reserve, setup/unit authorization
and conversion evidence. Before any driver read, step 3 recomputes their coherence with the accepted
offer, rate and descriptor, and checks frozen strategy, cancellation and hourly copies (OPS-23).
Twenty-six corruptions across four groups are refused before external reads. The worker compares
current native requirements, including component offsets and billing-unit floor, against the admitted
reserve at that accepted conversion basis. A native
shortfall refuses with `price_moved`; exchange movement alone never grows or refuses the commitment.
Pricing uses checked rational arithmetic, margin on machine time, one haircut/conversion on the native
sum and upward commitment rounding.

Settlement retains the authorized setup/unit satoshis. A clamped customer debit pairs with the same
commitment decrement, carrying `floor(native * customer_debit / computed_debit)`; the deficiency carries
the exact native remainder and never seizes available balance. It records the machine subject, provider
account, zero absorbed seconds and the actual opening rate, permanently null if unavailable. A nonzero
first-unit customer debit alone supplies the retained debit reference and paid-unit seed. Accepted
settlement and seed still commit without a current rate; runway re-derivation stops with null new
projection fields rather than using a stale rate or inventing exhaustion. Later metering/re-derivation
remains outside this slice.

### D-20. Separate acknowledged offline migrations

**Measured 2026-11-08.** `Store::migrate` applies one complete SQL program and its history row per
acknowledged transaction, including a fresh database. A lost reply after release 1 prevents speculative
release-2 execution; a later invocation reads durable history and continues. Each migration uses the
existing fixed advisory key and bounded lock-timeout retries. Failed initial/reconnect acquisition still
exits immediately. Components support exactly history `1/1,2/2`, checked before listener/startup lock.
Release 2 preserves release-1 identities, money, destinations and completion time, and backfills existing
machine-clamp subject evidence while preserving the renamed opening timestamp. Offline stop-everything
and no-down-migration rules remain unchanged.

The recorded local checkout setup refusals have no established cause. Ordinary API fixture setup may
make at most three separate, recorded deployment attempts after the process exits on an exact read-only
checkout refusal before listener/business/funding/external activity. Fault-armed, defect and negative
startup cases, and all engine startups, remain single invocations. No runtime timeout, checkout policy,
startup retry or production capacity is selected by this fixture handling. D-6/7/8/9 remain Open.


Physical fixture commands have an explicit 180 s setup bound, 60 s server readiness and pg_ctl
shutdown wait, with a 75 s shutdown command bound. Backup verification and synchronous durability
remain enabled. Observed setup fsync exceeded 20 s, checkpoint shutdown took 21.907 s, and one base
backup exceeded 45 s. Their cause is not established; these bounds select no application timeout,
production retry policy or pg_receivewal hardening. Earlier failed attempts remain failures.

**Recorded basis for D-18–D-20:** runtime/fixtures `e4b7a3c8b2595cc8e8d9a1687d16fb2000e1cba8`, specification
`ac37c7cae5d3ff746515137774a4cdd5a3531375`; PostgreSQL tools 18.6, Rust 1.97.1, Cargo 1.97.0,
Python 3.14.7 and Nix 2.34.9, nixpkgs `aff8a0b28396750446e5537a96461bc4facdb287`.
`nix develop --command bash tools/check.sh` exited 0.
`PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command bash tools/postgres.sh --seed 20261106
--evidence <run-dir>/final.json` exited 0. [Gate](../evidence/w4/gate.json),
[aggregate](../evidence/w4/final.json), [workflow](../evidence/w4/final-workflow.json),
[core](../evidence/w4/final-core.json), [controls](../evidence/w4/final-controls.json),
[original-runtime regressions](../evidence/w4/regressions.json) and
[source inventory](../evidence/w4/tested-source.json) hold versions, commands, observed results,
source hashes and cleanup. The final commands used the default Nix daemon with NIX_REMOTE/NIX_CONFIG
unset, as recorded
in [build environment](../evidence/w4/build-environment.json). The earlier read-only mode observations
remain historical. No host configuration was changed and no cause for earlier checkout refusals
is established. The [report](../evidence/w4/report.md) narrows every claim.

### D-21. Trusted payment values and bounded API task ownership

**Measured 2026-11-08.** LDG-47 credits the trusted final received amount on both rails, including
Lightning values above or below the retained deposit intent. Positive safe-integer bounds, finality,
destination/hash/outpoint binding, atomic payment/credit and payment-identity deduplication remain.
Cumulative activation and healthy assignment share the credit transaction. WIR-34 hiding covers its
closed method-scoped list and the existing dedicated operator namespaces; shared customer providers,
offers and abuse-case reads retain their customer behavior, including explicit unsupported outcomes.

The API validates its parameter file and positive-port loopback API/rail addresses after schema
compatibility and before binding/readiness. `--check-schema` is independent of unused service values.
Required watcher/housekeeping completion is selected alongside accepts; task errors and panics are
fatal diagnostics, never a silent dead component. Failure drops the listener, cancels/joins periodic
tasks, drains request handlers for one second, then cancels/joins the rest before dropping State/Store.
Process shutdown retains its existing one-second bound and safety guards. A sent COMMIT is never
cancelled with its receipt: after handler cancellation it still owns its checkout until completion,
transport death or process exit (STO-7/55). Unresolved work at the process bound exits 1 without an
ownership panic, with uncertainty retained. API components do not inherit OPS-49's engine retry loop.
A separate restart after configuration/capacity repair uses ordinary keyed requests/rail replay;
continuous availability or automatic repair is not claimed. D-6/7/8/9 remain Open.

**Recorded basis:** committed runtime/fixtures `e4b7a3c8b2595cc8e8d9a1687d16fb2000e1cba8`, specification
`ac37c7cae5d3ff746515137774a4cdd5a3531375`; PostgreSQL tools 18.6, Rust 1.97.1, Cargo 1.97.0,
Python 3.14.7, Nix 2.34.9, nixpkgs `aff8a0b28396750446e5537a96461bc4facdb287`.
`nix develop --command bash tools/check.sh` exited 0.
`PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command bash tools/postgres.sh --seed 20261106
--evidence <run-dir>/final.json` exited 0 across all nine phases, including the seven API/funding
regressions and three provider-observation arms.
[Gate](../evidence/w4/gate.json), [workflow](../evidence/w4/final-workflow.json),
[original-runtime reds](../evidence/w4/regressions.json), [source inventory](../evidence/w4/tested-source.json)
and [validation](../evidence/w4/validation.json) record versions, commands, exact hashes and cleanup.
The final commands used the default Nix daemon with NIX_REMOTE/NIX_CONFIG unset. The final
verification tree was clean in every phase; all runtime/fixture/tool/dependency hashes match the
commit. Later documentation/evidence-only commits preserve those operational hashes. A failed
earlier canonical run on `6c8a1be` found missing namespace-root hiding; it is retained
as fail. The follow-up focused route/unauthenticated checks and final canonical run exited 0. This
settles neither the earlier cold-checkout cause nor production parameter selection.

### D-22. Provider observation time and fixture executable identity

**Measured 2026-11-08.** WIR-11/STO-48 date state at the successful authoritative machine read.
The engine captures a UTC instant immediately after that read, before PRV-13c's constraint I/O,
and carries it in `Outcome::VerifiedCreateDetails`. OPS-21's shielded record and OPS-49's whole
transaction repeats retain that outcome. The atomic landed-order transaction writes its instant
with state using an explicit UTC timestamp, preserving PostgreSQL microsecond precision. Its
existing idempotent guard leaves an already-attached observation unchanged. No extra provider read
or persistent history is introduced. LDG-38's local billable-creation seed remains independent:
creation instant plus copied seconds for an actual nonzero customer first-unit debit, otherwise
creation instant. Debit reference, seed and high-water checks retain LDG-39's eligibility rules.

The startup fixture builds its default API in a separate target directory. Recorded build and
invocation hashes identify default versus `store-test-hooks` modes; later lifecycle cases keep
the original hook-enabled binary. The observation regression uses an operation-attributed hold
in the independent simulator after the confirming read, with finite 3/5-second driver call bounds.
It checks the persisted instant and second-precision HTTP view, a lost settlement acknowledgement
and actual whole-transaction repeat, a bounded constraint timeout, and a survived stop during
constraints. Machine, debit, commitment, seed and external-call counts remain stable on repeat.
No new runtime fault hook is needed. The separate default-feature workflow still proves that
environment variables cannot enable opt-in defects.

**Recorded basis:** committed runtime/fixtures `e4b7a3c8b2595cc8e8d9a1687d16fb2000e1cba8`, unchanged specification
pin; PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9,
tokio-postgres 0.7.18 (exact dependencies in the manifests).
`nix develop --command bash tools/check.sh` exited 0.
`PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command bash tools/postgres.sh --seed 20261106
--evidence <run-dir>/final.json` exited 0, all nine phases, 134 pass results and 30 recognized
intended-negative controls; cleanup passed. The pre-commit focused observation and regression
sequence commands each exited 0. The original `62333c6`-equivalent runtime at
`d62e1f4` exited 1 at the intended timestamp assertion after the attributed hold and real settlement
repeat; all 30 runtime/migration/dependency hashes match that original source. Six fixture-only
overlays are identified in [the red manifest](../evidence/w4/red-provider-observation.json).
[Final workflow](../evidence/w4/final-workflow.json), [validation](../evidence/w4/validation.json),
[source](../evidence/w4/tested-source.json) and [report](../evidence/w4/report.md) retain effective
build modes, commands/statuses and source/log hashes. Source was clean throughout final verification.
Earlier evidence's mixed API modes are recorded as a historical metadata limitation in validation;
the earlier lifecycle results are not reclassified as application failures. No application timing,
pricing, runway or accepted deployment policy changed; D-6/7/8/9 remain Open.

### D-23. Worker preflight retries and startup build ownership

**Measured 2026-11-08.** OPS-49 applies to the account/request, tenant-status and channel-closure
reads in OPS-43 steps 1–2. `Engine::preflight_value` repeats each complete autocommit SELECT,
including acquisition and new-session admission, releasing the session before backoff. It uses the
existing 2000 ms Store-retry budget. Serialization retries immediately without charging that budget;
constraint and fatal-generation errors retain their existing exception paths. OPS-21 cancellation
closes an in-flight read and prevents another attempt or later dispatch; the existing shielded
record classifies the pre-step-9 cut-off. Exhaustion logs the operation, claim, site and accounted
time and exits nonzero without producing a settled worker outcome. Provider calls, API semantics,
uncertain claims and the transaction/sent-COMMIT owners are unchanged. The supported dispatch path
has no other direct worker store reads after these checks; descriptor loading is startup work.

The independent PostgreSQL proxy closes only transports preparing the selected SELECT. Five
HTTP-enrolled/funded/admitted cases demonstrate recovery at all three sites, real engine exhaustion
and ordinary null-marker restart classification, and a survived stop during retry. While faulted,
the original running claim and 43-sat reserve persist with no provider request. Recovery performs
steps 1–9 once, one order, atomic settlement and unchanged keyed replay. The final exhaustion arm
observed 34 failed read transports, 2023 ms accounted against the 2000 ms bound and process exit 1,
with no debit or worker classification. These are local measurements, not an outage guarantee.

The separate default startup target is registered through `owned_extra_paths` before Cargo runs.
After child completion cleanup verifies the default executable was used and both targets are gone.
The original fixture fails that check with its startup target still present; earlier cleanup passes
covered only registered paths. Only the newly created reproducer's exact leftover target and private
source copy were removed after assertions. Historical invocation data was not cleaned.

**Recorded basis:** runtime/fixtures `36c9142a6870c10bac055b64d41f423d3f39cc99`, unchanged specification
pin; PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and tokio-postgres 0.7.18.
`nix develop --command bash tools/check.sh` exited 0.
`PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command bash tools/postgres.sh --seed 20261106
--evidence <run-dir>/final.json` exited 0 across all nine phases, with 139 pass results and
30 recognized intended-negative controls; cleanup passed. The pre-commit focused commands
`nix develop --command python3 tests/postgres/harness.py --phase workflow --case w4_preflight
--seed 20261106 --evidence <run-dir>/focused-preflight-final.json` and the same command with
`--case w4_api_startup --evidence <run-dir>/focused-startup.json` each exited 0.
The same two cases on an unchanged private `ca36547` runtime with five fixture-only overlays
each exited 1 at its intended assertion. [Runtime red](../evidence/w4/red-preflight-store.json),
[tooling red](../evidence/w4/red-startup-cleanup.json), [workflow](../evidence/w4/final-workflow.json),
[source](../evidence/w4/tested-source.json) and [validation](../evidence/w4/validation.json)
record exact identities, versions, commands/statuses and cleanup. All 54 operational paths match
the clean tested commit. D-6/7/8/9 remain Open; no production timing or deployment policy changed.

### D-24. Complete stored operation errors

**Measured 2026-11-08.** WIR-9/10b and DOM-17 require the four-field inner error on operation
reads. Both ordinary-restart producers now supply `details: {}`; survived-stop recording uses
`wire::Error::new` to supply a human-readable message alongside the existing conflict kind,
cut-off reason and retryability. OPS-16 still preserves existing errors verbatim. Classifier order,
markers, claim/generation guards, money, stop/retry bounds and API projections are unchanged.

`Workflow.operation_reads` checks authenticated HTTP detail and list responses before comparing
exact error keys, field types, nonempty messages and the retained view-level correlation identity.
The existing preflight exhaustion/restart and survived-stop arms are independently selectable;
the canonical workflow also checks the marked-create restart, ambiguous stop, ordinary business
and accepted-provider errors, and null-error successes. Their existing money and external-effect
assertions remain. These checks add no new fault scenario or service surface.

**Recorded basis:** committed runtime/fixtures `3eeac6fd677f37a4e11e525ba9acb8f2fc63a39f`, unchanged
specification pin; PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and
tokio-postgres 0.7.18. `nix develop --command bash tools/check.sh` exited 0.
`PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command bash tools/postgres.sh --seed 20261106
--evidence <run-dir>/final-complete.json` exited 0 across all nine phases: 139 pass results,
30 recognized intended-negative controls and successful cleanup. All 54 operational hashes match
the clean tested commit. The pre-commit `--phase workflow --case w4_preflight`,
`--case w4_live_stop` and complete `--phase workflow` commands each exited 0. On unchanged
`758649f` runtime, `--case w4_restart_error` and `--case w4_stop_error` each exited 1 at the
intended HTTP shape assertion, with both endpoint responses observed and cleanup passing.
All 31 runtime/migration/dependency/pin hashes match that original commit; only three fixtures
changed. The first corrected-source canonical attempt had a wrong test expectation for an
existing controlled network failure; its exit 1 and cleanup pass remain recorded as failure.
[Restart red](../evidence/w4/red-operation-restart.json), [stop red](../evidence/w4/red-operation-stop.json),
[workflow](../evidence/w4/final-workflow.json), [validation](../evidence/w4/validation.json),
[source](../evidence/w4/tested-source.json) and [report](../evidence/w4/report.md) retain exact
identities and logs. Earlier D-18–D-23 measurements retain their historical tested commits;
the linked final bundle now tests this correction. D-6/7/8/9 remain Open.

### D-25. Consistent reconciliation-pending retryability

**Measured 2026-11-08.** WIR-9b/API-51 require a reconciliation-pending operation and its error
to advise `retryable: false`. `Engine::restart_pass` now generates false in the ordinary branch
that moves a marked create to `needs_reconciliation`; its read-only refresh exception retains true.
The separate null-marker failed-create branch retains true, as OPS-15 requires. Both producers
retain their complete inner error and COALESCE preservation under OPS-16. No stored-error rewrite,
state transition, marker, claim/generation guard, revision/result, dispatch, accounting or timing
policy changed. D-24's earlier broad retryability preservation did not verify this equality; this
entry corrects that generated advice against the pinned contract.

`Workflow.operation_reads` requires every non-null error's boolean retryability to equal the
authoritative operation view and the expected case value, with false for `needs_reconciliation`.
The existing marked-create scenario observes the acknowledged step-8 marker while step 9 is held,
real process termination with signal 15 and unchanged running claim, then the successor's completed
one-row restart pass. Both authenticated HTTP endpoints show the same error/correlation and false
advice, with the original 43-sat reserve, no machine/debit and no key/order call. Null-marker restart
and worker-recorded failure still demonstrate failed/full-release/true advice. The selector
`--phase workflow --case w4_restart_error` now includes these existing arms as well as preflight
exhaustion; no new runtime fault or service route was introduced.

**Recorded basis:** committed runtime/fixtures `0d8f775e9871a0f3f6e5b8bb49f55cb6f9e5f18f`, unchanged
specification pin; PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and
tokio-postgres 0.7.18. `nix develop --command bash tools/check.sh` exited 0.
`PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command bash tools/postgres.sh --seed 20261106
--evidence <run-dir>/final-complete.json` exited 0 across all nine phases: 139 pass results,
30 recognized intended-negative controls and successful cleanup. All 54 operational hashes match
the clean tested commit. The pre-commit focused restart selector exited 0 on identical operational
bytes. On unchanged `8104047` runtime with only that workflow fixture overlaid, it exited 1 at the
intended HTTP retryability equality assertion after both actual responses and crash/restart were
observed; cleanup passed. All 31 runtime/migration/dependency/pin hashes match the original, and
the fixture hash matches the final commit. [Original-runtime red](../evidence/w4/red-restart-retryability.json),
[workflow](../evidence/w4/final-workflow.json), [source](../evidence/w4/tested-source.json),
[validation](../evidence/w4/validation.json) and [report](../evidence/w4/report.md) retain exact
identities, commands, log hashes, fault observations and limits. Earlier red identities remain;
there are 28 runtime regressions and one separate tooling regression. D-6/7/8/9 remain Open.

### D-26. Distinct durable simulator purchases

**Measured 2026-11-08.** The independent provider simulator derives each resource identity from
that order's returned acceptance event, whose sequence was allocated and fsync'd under the existing
lock. Reading a later shared sequence could give distinct accepted orders one resource ID and
lose one resource from both live state and replay. Inspection now copies a coherent locked snapshot.
Production runtime, migrations, dependencies, provider retries and accounting are unchanged;
all 31 corresponding hashes match the preceding implementation.

The explicit test-only `--concurrent-order-barrier` option overlaps two acceptances before either
allocation, then both allocations before either creation. Ordinary invocations have no barrier.
`nix develop --command python3 tests/postgres/harness.py --phase workflow --case w4_simulator
--seed 20261106 --evidence <run-dir>/focused.json` exited 0 before commit on the final fixture bytes.
Against the unchanged `06986ddeae79435f6b5499e638da5805f3c959ab` simulator with only scheduling and
inspection hooks overlaid, the same assertion driver exited 1 at the intended distinct-resource
assertion: two accepted commands returned one ID and retained one resource live and after restart.
Both processes were reaped and cleanup passed. This is a tooling regression, separate from the
28 application-runtime reds and 30 sensitivity controls. Exact sources, fixture/overlay hashes,
commands, independent events and statuses are in [the red](../evidence/w4/red-concurrent-simulator.json)
and [corrected evidence](../evidence/w4/simulator-concurrency.json).

On committed runtime/fixtures `ddd28b18aec830287ede2b5939d95b3d00d5e169`,
`nix develop --command bash tools/check.sh` exited 0 (12 Rust tests, fmt, clippy, spec-lock).
`PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command bash tools/postgres.sh --seed 20261106
--evidence <run-dir>/final-complete.json` exited 0 across all nine phases: 140 pass results,
30 recognized intended-negative controls, the normal funded HTTP create, dropped reply, concurrent
simulator replay and successful cleanup. All 55 operational hashes match the tested commit.
Versions were PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7 and Nix 2.34.9.
[Validation](../evidence/w4/validation.json) also preserves two earlier failed canonical attempts:
a resource-admission test received 202/503 instead of 202/409, then a duplicate pg_receivewal
process exceeded its existing 5-second shutdown wait. Both cleanups passed; neither failure is
acceptance or a new earned red. No policy or fixture was changed for either repeat. The cause of
the checkout refusal is unestablished; pg_receivewal wait hardening remains deferred.
[Tested source](../evidence/w4/tested-source.json) and [report](../evidence/w4/report.md) retain
identities and limits. D-6/7/8/9 remain Open.

### D-27. Coherent simulator search during creation

**Measured 2026-11-08.** PRV-26/OPS-27's supported verification path reads the independent
simulator while other orders can create resources. Search now copies resource values under the
existing lock and filters that detached tuple with the same account/channel/correlator predicate
and authoritative result. The resource values are never mutated after insertion. The lock covers
only the copy; it does not cover HTTP I/O or the test barrier. No application runtime, classifier,
provider retry, accounting, dependency, deployment profile or timing policy changed; all 31
runtime/migration/dependency/pin hashes match the preceding implementation.

The explicit test-only `--search-read-barrier` holds the iterator after its first value. A second
real loopback HTTP order accepts, creates and returns before that read resumes. Both calls then
complete within the existing finite test bounds, with exactly A returned by A's search, B found
by its own search/get, two distinct four-stage durable resources, no handler stderr and exact replay
after owned-process restart. Negative account/channel/correlator searches and the intentional
`search_throttle` reply remain exercised. The existing concurrent-order/replay and application
accepted/create/drop-reply arms remain in the complete runner.

Against `5c5124d1a24d2e4383ce6f052c9c20f964192d38`'s simulator with only the iterator scheduling
hooks overlaid, `nix develop --command python3 <run-dir>/search-probe.py
<run-dir>/original-with-search-barrier.py <run-dir>/red-search.json` exited 1 at the intended
HTTP-completion assertion, after observed iterator hold, B creation/return and resume.
`RemoteDisconnected` and `RuntimeError: dictionary changed size during iteration` were captured;
both resources survived live reads and replay, and cleanup passed. Original acceptance, allocation
and effect logic are unchanged. [The red](../evidence/w4/red-search-simulator.json) records exact
source/overlay/fixture/driver hashes, versions, commands and observations. This is a third tooling
regression, separate from the 28 application-runtime reds and 30 sensitivity controls.

With slot 55500, `nix develop --command python3 tests/postgres/harness.py --phase workflow
--case w4_simulator --seed 20261106 --evidence <run-dir>/focused.json` exited 0 before commit
on the final operational bytes. On committed runtime/fixtures
`01ccfab0bff3126289529a80caf83f870740eb12`, `nix develop --command bash tools/check.sh` exited 0
(12 Rust tests, fmt, clippy, spec-lock). `PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command
bash tools/postgres.sh --seed 20261106 --evidence <run-dir>/final-complete.json` exited 0 across
all nine phases: 141 pass results, 30 recognized intended-negative controls and successful cleanup.
The port unit command exited 0 with three tests. Versions were PostgreSQL 18.6, Rust 1.97.1,
Cargo 1.97.0, Python 3.14.7 and Nix 2.34.9. All 55 operational hashes match the clean tested commit.
[Search evidence](../evidence/w4/simulator-search.json), [validation](../evidence/w4/validation.json),
[tested source](../evidence/w4/tested-source.json) and [report](../evidence/w4/report.md) retain
identities, statuses and limits. Historical failed attempts remain fail; automatic reconciliation,
W3-E/pg_receivewal hardening and W5–W11 remain deferred. D-6/7/8/9 remain Open.

### D-28. Lock observation independent of executable dispatch

**Measured 2026-11-08.** OPS-47/21 use two pinned executable futures: ordinary dispatch and
serialized lock observation. Main polls both and observes either path's failure/completion.
Dispatch errors first join `Engine::observe_lock`, so a post-loss refusal cannot bypass pending
records. Main exits before dropping either pending future. Claim reservation, sent-COMMIT ownership,
late registration with the original loss timestamp, generation checks and the record registry remain
in their existing boundaries; no COMMIT deadline or new task framework was introduced.

`--phase workflow --case w4_lock_dispatch` establishes readiness and an active worker, attributes
an ordinary claim to its backend and COMMIT owner, observes a real `SyncRep` wait, then terminates
only the idle advisory-lock backend. A forwarded 57P01 and one new client driver-death event attribute
that loss while the claim transport stays separate. Loss is published, the represented worker is
stopped, no new claim attempt starts and the executable exits 71 with the original owner incomplete.
Two reply-only arms acknowledge a late or empty claim after loss while an older record remains
held. The process survives that completion and exits at the original record bound; the late claim
is registered/stopped under the original loss. These arms are distinct from SyncRep evidence.
The final observed exits were 976, 980 and 970 ms after the fixture observed driver death;
these are local observations, not a detection guarantee. Semaphore counts are inferred from the
unchanged ownership path and supplemented by existing core capacity tests, not sampled directly.

**Recorded basis:** runtime/fixtures `03516ef719334f1d7a2dd751b37953b84705edc5`, unchanged pin;
PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and tokio-postgres 0.7.18.
`nix develop --command bash tools/check.sh` exited 0. With slot 55500,
`nix develop --command bash tools/postgres.sh --seed 20261106 --evidence <run-dir>/final-complete.json`
exited 0 across all nine phases: 150 pass results, 30 recognized sensitivity controls, two other
expected negative demonstrations and four declared not-run results; cleanup passed. The focused
three-arm command exited 0 before commit. The same final assertion driver on unchanged `eace82c`
runtime with five fixture-only overlays exited 1 at the intended starvation assertion after actual
SyncRep and attributed lock-driver death; owned export/build/data cleanup passed.
[Original red](../evidence/w4/red-lock-dispatch.json), [workflow](../evidence/w4/final-workflow.json),
[source](../evidence/w4/tested-source.json) and [validation](../evidence/w4/validation.json) retain
exact identities, commands/statuses, observations and limits. D-6 remains Open; the full ENG-07
stop-record drill and automatic reconciliation remain deferred.

### D-29. Surviving identifiers on accepted verification failure

**Measured 2026-11-08.** OPS-13, PRV-5 and WIR-10b use a small in-memory collector around existing
settle-time verification. It copies only safe opaque `external_id` strings (nonempty, at most 128
bytes, ASCII alphanumeric or `_`, `-`, `:`), which includes the local simulator's resource IDs.
`error.details.provider_identifiers` groups sorted distinct strings by `order_reply`, `search` and
`get`. IDs from a non-authoritative or malformed read remain evidence even when that read cannot
verify a machine. Typed errors retain their kind and details; an untyped verification error becomes
a safe internal error with accepted knowledge and collected IDs before the Outcome handoff.
A stop during verification retains its cut-off conflict and evidence. Absorbed post-confirmation
constraint reads still return their verified outcome. Existing claim-guarded settlement performs
recursive redaction and persistence. No raw provider reply or executable request is copied.

`--phase workflow --case w4_search_error` checks seven branches: search throttle/network,
non-authoritative/many/malformed results, failed direct read and unconfirmed presence. Each exact
operation has one independent accepted/created/returned order. A separate real successful order
supplies distinct verification IDs for intentionally wrong/ambiguous reads. Acknowledged stored
errors and authenticated detail/list retain every learned ID, exact error shape, false advice,
correlation, actual failure kind and applicable retry/status details. Original offer/correlator/
setup/unit evidence, open 43-sat reserve, null result, no machine/debit and identical restart reads
are checked; the independent provider records no second purchase.

**Recorded basis for the seven ordinary branches:** same committed runtime, versions and full commands/statuses as D-28. The focused
seven-branch command exited 0 before commit. On unchanged `eace82c` runtime with only five fixture
overlays, the final driver exited 1 at the intended stored-ID assertion after actual acceptance,
verification throttle and acknowledged unresolved settlement; cleanup passed. All 31 original
runtime/migration/dependency/pin hashes match the Git objects. [Original red](../evidence/w4/red-provider-identifiers.json),
[workflow](../evidence/w4/final-workflow.json), [source](../evidence/w4/tested-source.json) and
[validation](../evidence/w4/validation.json) record exact hashes/diffs, builds, commands and outcomes.
Earlier reds and historical W1–W3 evidence retain their original source identities. D-6 remains Open.

**Additional cancellation coverage, measured 2026-11-08.** `verification_stop` independently holds
search after an accepted order reply, or get after successful search, then loses only the exact
idle lifetime-lock session. Both windows observe attributed transport death, unchanged generation,
acknowledged claim-guarded cut-off and autonomous nonzero exit while the provider request remains
held. Stored errors and authenticated detail/list preserve the learned identifiers, accepted
knowledge, attempted action, false advice and frozen terms, with the original open 43-sat reserve,
purged request, null result and no machine/debit. An ordinary successor retains those facts and
produces no second purchase. This exercises `ProviderIdentifiers::failure`'s existing
`ExecutionStopped` conversion and Outcome handoff; it establishes no new runtime defect.

The simulator records selected search IDs before sending the response that permits get. The real
held get then proves receipt. The short evidence write finishes before HTTP I/O, and additional
records remain limited to explicit holds. The current transport reads replies to EOF, after the
handler's evidence writes; no reachable search/get ordering failure is established. The per-account
simulator `call_seconds=5` allowance is finite and restored by fixture cleanup. The 1000 ms record,
startup/checkout/store/retry bounds, runtime and ownership remain unchanged.

The order-reply bookkeeping correction independently awaits the truthful `response_returned`
record, retaining all four exact order stages and matching resource IDs. Its causal comparison uses
`resource_created`, published before reply delivery, and the subsequent actual held verification
request. With the current Rust transport, `http::call` reads each reply to EOF. Python 3.14.7's
server closes the connection after the handler returns, including its `response_returned` write.
Thus the current engine cannot begin verification before that record. The revised fixture avoids
depending on this transport detail; it does not repair a reachable failure of the current client.
A controlled in-process probe of actual handler methods with stubbed reply delivery and extracted
assertion blocks produced creation 3, held search 5 and completion 6: both old assertions failed
and revised assertions passed (command exit 0). The stub removes the EOF dependency, so this is
a fixture-model observation, not a real HTTP/executable/PG regression or proof of reachability.
[Validation](../evidence/w4/validation.json) records command, hashes and scope. No simulator or
runtime edit was needed; the selected-search-ID to actual held-get proof remains.

On final fixture bytes, `nix develop --command python3 tests/postgres/harness.py --phase workflow
--case w4_verify_stop --seed 20261106 --evidence <run-dir>/order-evidence-t2_p9xbu/focused-verify-stop.json` exited 0
with slot 55500 and both windows passing. On committed runtime/fixtures
`6410302aef1b96cc2d83e9c0caad5fd6c404ff4b`, `nix develop --command bash tools/check.sh` exited 0
(12 Rust tests, fmt, clippy, spec-lock). `PROVISIOND_HARNESS_PORT_BASE=55500 nix develop --command
bash tools/postgres.sh --seed 20261106 --evidence <run-dir>/order-evidence-t2_p9xbu/final-complete.json`
exited 0 across all nine phases: 152 pass results, 30 recognized sensitivity controls, two other
expected negative demonstrations and four declared not-run entries; cleanup passed. Versions remain
PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7 and Nix 2.34.9. All 31 runtime inputs
match `03516ef`; all 56 operational hashes match the new clean execution commit.

The two [historical original-runtime stop reds](../evidence/w4/red-verification-stop.json) each
exited 1 at the intended stored-ID assertion after acknowledged cut-off, autonomous exit and
successful cleanup on unchanged `eace82c`. Their exact earlier fixture overlays are reconstructable;
the final simulator and driver ordering/read-completion differences are disclosed rather than relabeling those
executions. [Validation](../evidence/w4/validation.json) retains unsuccessful attempts, including
a cached gate test executable that embedded a removed target path. The final gate used a fresh
isolated target with `CARGO_BUILD_BUILD_DIR` unset. The canonical command used newly created private sequential
Cargo intermediates, fresh per-invocation targets and recorded executable hashes; the owned cache
was removed after all assertions. [Source](../evidence/w4/tested-source.json) and
[workflow](../evidence/w4/final-workflow.json) identify the final executions. No production choice
is settled; D-6 remains Open and the rail-history bounded-delivery limit remains deferred.

### D-30. Canonical provider status and independent caller pacing

**Measured 2026-11-11.** PRV-5/OPS-11 settle the status field: `details.status` is the driver's
retained upstream status. `Engine::execute_order` reads that field while preserving worker position,
known acceptance, reported error/advice and guarded settlement. A definitive provider/400 refusal
closes its original commitment at zero and removes its resource exclusion through the existing
LDG-35/STO-3 transaction, with no machine/setup/unit debit. Dispatched provider 500/no-status and
accepted-then-provider-400 guards retain their reserves and surviving errors across restart.

API-3/29/50 settle the separation: `State::handle` identifies a valid principal before checking the
failed-auth source allowance. Credential verification uses ordinary bounded checked read sessions;
there is no pre-database source-work cap. Authentication refusals still consume bounded in-memory
source budgets independent of token spelling. Principal read/write allowances, auth-before-body,
pending/suspended restrictions and replay ordering remain. No new admission mechanism is selected.

**Recorded basis:** runtime/fixtures `27a75ffe84c633178c6b90e2e856817f09bb1c8f`; unchanged specification
pin; PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and tokio-postgres 0.7.18.
`nix develop --command bash tools/check.sh` exited 0. `nix develop --command python3
tests/postgres/harness.py --phase workflow --seed 20261111 --evidence <run-dir>/workflow-final.json`
exited 0 with 73 pass entries. Focused `w4_provider_refusal`, `w4_mixed_pacing`,
`w4_provider_ambiguity`, default-feature `w4_expiry` and `--phase default-workflow` each exited 0.
The first two selectors on unchanged `17a40da` runtime, with identical final fixture overlays,
each exited 1 at its intended assertion after the actual provider error/source exhaustion.
All 31 baseline runtime/build inputs match Git. Six existing activated controls each exited 1
at their exact assertion; their runner exited 0. All cleanups passed. The mixed fixture uses
30 reads/two writes per 10000 ms, admitting the three-read cadence, and completes within one
window. These are test parameters, not production capacities.

[Report](../evidence/refusal-pacing/report.md), [source](../evidence/refusal-pacing/tested-source.json),
[validation](../evidence/refusal-pacing/validation.json) and [observations](../evidence/refusal-pacing/observations.json)
retain the exact final comparisons, features, binaries, commands/statuses and raw-log hashes.
Earlier W4/expiry evidence remains historical. No nine-phase run is claimed; D-6/7/8/9 remain Open.

### D-31. Provider reads use their separately priced deadline

**Measured 2026-11-11.** PRV-13b/OVR-19 give the mutating call and confirming read
separate sequential waits. `Client::call_entered` applies `read_seconds` to all four
existing GET routes (`/offers`, `/search`, `/get`, `/constraints`) and the separate
post-delete confirming GET. POSTs retain `call_seconds`; one-second fallbacks and
descriptor validation remain. The seven-term reserve formula is unchanged.

With admitted mutation/read terms of 5/1 seconds and the other terms one, the priced
sum remains 11 seconds. Accepted-create read expiry keeps the existing timeout,
accepted knowledge, false caller advice, safe identifiers, frozen terms and complete
43-sat open commitment through ordinary restart. There is no machine/debit, second
order or timeout-based absence/billing-stop inference. The test-only stop-cost
adapter retains network/accepted-true/false-retryability on failed confirmation.
PRV-13c still absorbs the post-confirmation constraint failure. No resolution
scheduler, production cancellation path or mutation retry is added.

Existing cancellation/observation fixtures explicitly price the former effective
three/five-second read allowance, preserving actual lock-loss and retained-outcome
faults. Application startup, checkout, store/retry and stop-record bounds stay fixed.

**Recorded basis:** runtime/fixtures `aa5c0bd8bc417a8c1c7b37fbae118ba0b83470d2`,
unchanged specification pin; PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7,
Nix 2.34.9 and tokio-postgres 0.7.18. The final exact `w4_read_deadline` fixture on
unchanged `8c961c81e0746d2e88ca4934b2ea927a4bbc89bf` plus seven fixture-only overlays
exited 1 at the intended timing assertion: confirming read still open after 3.002728 s,
priced allowance 1 s and scheduling tolerance 0.4 s. Baseline runtime/build inputs
all match Git. The identical focused fixed-source run exited 0; its recorded HEAD
predates the fix commit, with all 57 operational hashes matching that later commit.

On the clean fix commit, `nix develop --command python3 tests/postgres/harness.py
--phase workflow --seed 20261111 --evidence <run-dir>/workflow-final.json` exited 0
with 80 pass entries, repeating all seven new arms. Receipt-to-wait-end read times
were 1.000257–1.001037 s, including the separate delete-confirmation call; a delayed
mutation completed in 3.033655 s under its 5 s term. Focused default-feature
`w4_expiry`, `--phase default-workflow` and core `stops`, `licensing_stop`,
`outcome_stop`, `deadline` each exited 0. The unchanged canonical runner restricted
to nine affected controls exited 0; every child exited 1 at its exact assertion after
activation, with cleanup passing. `nix develop --command bash tools/check.sh` exited
0 after those checks. Credentials/data/targets were removed and all ten ports freed.

[Report](../evidence/read-deadline/report.md), [source](../evidence/read-deadline/tested-source.json),
[observations](../evidence/read-deadline/observations.json) and
[validation](../evidence/read-deadline/validation.json) retain commands, feature/binary
identities, raw-proof hashes, tolerances, outcomes and limits. Independent review
is not run in this implementation phase; acceptance is not asserted. Earlier evidence
is historical, no nine-phase run is claimed, and D-6/7/8/9 remain Open.

### D-32. One finite operation replay and readability horizon (STO-33 reading)

**Decided 2026-11-11 by the owner (owner pick 2026-11-11).** The retention repair stopped
before implementation because STO-33's "can refuse a reused key" could be read two ways
against STO-25's tombstone, which keeps refusing a key after its operation is removed:

- Reading A: refusal includes a permanent tombstone's refusal, so settled operations must
  stay readable without limit.
- Reading B, verbatim as put to the reading panel: "STO-33's horizon is the finite interval
  during which a same-key replay returns the existing operation (API-11's promise, given an
  explicit stated expiry as STO-25 permits). One finite number is both the replay horizon and
  the operation-readability horizon. After it, reading the operation answers `gone`, and the
  retained record keeps refusing the key for good, as STO-25's tombstone."

A five-reader panel read STO-33, STO-25, STO-14, STO-35, API-11, DOM-21 and CNF-158 at the
pin. Three readers picked B; two judged the text ambiguous and left the choice to the owner,
while calling B the stronger whole-text reading; none picked A. Three of five is below the
pre-accepted ratio, so the question went to the owner, who chose Reading B.

- Strongest argument for B: A makes STO-14's retention MUST, STO-25's tombstone, CNF-158's
  post-horizon `gone` and STO-33's own premise ("STO-25 makes idempotency records outlive"
  terminal operations) impossible to meet together; the only finite number left to state is
  API-11's replay expiry.
- Strongest argument against settling it from the text: STO-33 never says in so many words
  that refusal by a retained record or tombstone after the published replay expiry falls
  outside "can refuse a reused key"; B narrows that phrase by structure, not by wording.

**Spec clarification owed: STO-33 wording.** Its smallest form: STO-33's "can refuse a reused
key" excludes refusal by a retained record or tombstone after the published replay expiry.
The specification is read-only in this phase; the clarification is raised against it later.

### D-33. Admission-origin keyed retention with one logical cutoff

**Measured 2026-11-11.** D-32's owner ruling governs STO-33 and
STO-25. Keep both parameter names for compatibility but require equality at startup, in
addition to positive, timestamp-safe validation. The ordinary fixture uses 86400 seconds
for each: it preserves deposit receipt lifetime and extends the previous one-hour operation
readability promise to that same day. This selects no production horizon.

`CreateRequest::receipt_seconds` supplies admission's database transaction timestamp plus H
inside `Transaction::admit_create_inner`; operation and receipt remain atomic (STO-35).
`State::create` changes only the response snapshot, never expiry. For a receipted operation,
E is the maximum persisted expiry across every resolving operation receipt, across keys and
scopes. Existing deadlines survive configuration changes and replays. No terminal-age H is
added. `operation_history` supplies one statement snapshot and database observation time to
replay, detail and list. Unsettled operations remain available beyond E; settled operations
are logically removed at E. Detail and replay share `operation_result` and the same E.
Fingerprint mismatch still precedes expiry and deposit replay retains its same-session
post-read destination check.

Full database timestamps decide eligibility, with equality expired. `retained_until` uses
existing `wire_time` second precision, truncating less than one second for presentation only.
No comparison or deletion rounds down; every unexpired stored receipt protects its operation.
The probe and actual DELETE share `SETTLED_RETENTION`, including its all-receipt guard.
Receipts/fingerprints survive permanently; ledger, commitment financial history and episodes
are outside retention. GETs perform no writes. A queued/running/reconciliation-pending
operation never becomes gone merely because E passed. If it settles after E, retention
applies as soon as that settlement is visible, without another H; the caller may first see
gone instead of its final body. No reconciliation or settlement work is added for retention.

The original correlated work probe timed out on 20,000 settled operations and 200,000
operation receipts, stopping the actual API. The replacement `SETTLED_RETENTION` materializes
settled candidates, hash-joins resolving receipts, aggregates their maximum persisted expiry,
and joins once back to candidates. Probe and DELETE evaluate this same relation afresh.
Measured plans scan receipts once, with no candidate-by-live-receipt comparison loop.

The unchanged global read aggregate also reached its bound: at two million receipts the
actual detail, operation replay, list and deposit replay returned internal errors. With only
queued operations, 8 successful housekeeping probes and a live API isolate that read
failure. `operation_history` now selects IDs before aggregation: detail filters both inputs
by ID; keyed replay uses the selected receipt through a lateral relation; list filters existing
operations by tenant and retains every receipt resolving to those IDs. Tenant authorization
remains separate from the all-scope maximum. Deposit replay avoids operation-history work.

No index or migration was needed. On PostgreSQL 18.6 with ordinary planner settings and the
unchanged 1000 ms statement bound, no-work/mixed probe and DELETE execution times were
41.897–48.675 ms at 20k operations/200k receipts, 135.727–162.578 ms at 20k/1M, and
193.266–200.734 ms at 50k/1M (server EXPLAIN ANALYZE execution). The binary's observed
query-to-completion probe intervals reached 155.748 ms at 20k/200k, 519.500 ms at 20k/1M and
500.375 ms at 50k/1M, with no statement error. HTTP reads on these shapes took 4.01–178.24 ms; the separate 20k/2M queued-history
fixture took 4.39–165.53 ms. These are local observations, not a production capacity guarantee. Receipts have no
`resource_id` index, so housekeeping and read cost still grow with permanent receipt history,
and housekeeping shares the single read checkout (250 ms bound) with customer reads. A review
driver at 20k/1M with three concurrent detail readers made housekeeping miss that checkout and
the API exit 1, the documented checkout-exhaustion response; the same driver at 20k/200k kept the
API up. An index on the receipt resource id would raise that threshold; none is selected here.
The shapes separately increase permanent receipt history and existing operation count across
100 tenant identities. Receiptless rows keep the pre-existing terminal-age sweep fallback
and lack a permanent deletion identity, so their later not_found gap remains outside this
keyed repair. Bodies already deleted by the old sweep cannot be recovered. F3 retained rail
history and descriptor-at-startup deadline limits remain deferred. D-32's specification
wording clarification is still owed; the specification was not modified.

**Historical basis, superseded for final runtime validation:** runtime/fixtures
`684cbb21cce88f81c884115ceae1a4bbc5335b1b`, unchanged pin;
PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and tokio-postgres 0.7.18.
`nix develop --command bash tools/check.sh` exited 0. The identical final `w4_retention` fixture
on unchanged `8ea285a` exited 1 at SAME-KEY REPLAY EXPECTS EXISTING OPERATION, with the row
physically deleted but 25.304408 seconds of live receipt remaining. The fixed focused command
exited 0. Complete workflow exited 0 with 84 pass entries; default-feature expiry/default workflow,
four core stop/deadline commands and a nine-control subset recognizing parent each exited 0.
Each control child exited 1 at its exact assertion after activation and cleanup. Final core/control
runs capture actual executable hashes/features; no fault or application bound was widened.
[Report](../evidence/retention-horizon/report.md), [source](../evidence/retention-horizon/tested-source.json),
[validation](../evidence/retention-horizon/validation.json) and [observations](../evidence/retention-horizon/observations.json)
record timings, config/source/raw hashes, byte-identical overlays, sole allowed config-value
difference and cleanup. The retained [pre-review record](../evidence/retention-horizon/review.json)
is Implementer pre-review, not Run acceptance; it establishes no independent acceptance quorum.

**Current measured basis:** the [query-bound companion](../evidence/retention-horizon/query-bound/report.md)
binds final runtime/fixtures, exact commands and exits, actual plans/timings, unchanged-baseline
executable reds, final greens and cleanup. The one-second statement, two-second store-call and
250 ms checkout bounds, permanent receipts and task-failure handling remain unchanged. Independent
Run review is pending. No new nine-phase run is claimed.

### D-34. Distinguish definitely unsent claims and check exhaustion before another attempt

**Measured 2026-11-12.** OPS-49 distinguishes ordinary pre-COMMIT claim errors from uncertain
claim completion. `CommitOutcome::NotDispatched` carries the former without interpreting a
sent COMMIT's transport loss as rollback. `own_commit` closes a failed verification checkout and
releases its component permit before publishing this outcome. `Engine::claim_owned` may then
repeat the whole claim under the existing bound, charging the complete known-pre-dispatch
interval including owner handoff. Its external label remains `rejected`; this is a transaction
interface distinction for the retry decision, with startup ordering unchanged. Sent/unknown claim
completion still exits fatally before worker registration or provider work.

Both claim and worker transaction loops check charged exhaustion before beginning another
attempt. Their existing backoff cannot authorize another transaction after consuming the bound.
The two [unchanged-runtime reds](../evidence/w5/regressions.json) used fixture-only overlays on
`aceea4eea8382c8d3b6fa554706c54920999369c`, with protected runtime/migration/dependency hashes.
Both exited 1 at their intended assertions; the recognizing comparison exited 0. Their final
green selectors are `w5_claim_precommit` and `w5_backoff_budget`. The latter supplements the
real-binary scenarios with the actual runtime's defer primitive; claim-loop symmetry is source
inspection, not a separate claim-backoff red. D-36 and D-39 record the final accounting implementation and proof.

### D-35. Observe test boundaries without changing ordinary builds

**Measured 2026-11-12.** Narrow `store-test-hooks` controls expose handler disconnect/reply
loss and real engine stop-record boundaries. Checkout observation samples the owner's actual
retained pooled object and transport, rather than inferring ownership from a live backend.
An independent simulator hold separates acceptance from resource creation. Default builds
ignore the fault files and defect environment, demonstrated by `w5_default_hooks` with actual
executable hashes and one order per operation.

The W5 parent requires all twenty-six selectors and successful cleanup; a focused child cannot
satisfy that inventory. The five W5 controls require an activated unsafe observation, exit 1
at the exact assertion and cleanup, preserving all thirty earlier controls. A separate direct-helper
probe accepts zero outstanding checkouts and rejects retained counts one through three at its exact assertion; it
demonstrates fixture sensitivity and makes no claim of a runtime checkout leak. Trace readers parse
only complete newline-terminated byte records. An incomplete final UTF-8/JSON tail is an
`inconclusive` diagnostic and cannot establish application behavior; malformed complete records
still fail. The [final fixture tests](../evidence/w5/python-units.json) record exit 0 for the
complete-record and inventory assertions; the earlier parser correction is a fixture change,
not another runtime defect. Test control payloads are closed before atomic path
publication, avoiding consumption of an empty operation UUID. Expiry-session closure evidence
accepts either attributed proxy read direction before the same original deadline.

D-34/D-35's final measured basis is runtime/fixtures
`c7e71c803f7c10158636ff908856507713a608cb`, unchanged specification pin, PostgreSQL 18.6,
Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and tokio-postgres 0.7.18.
`nix develop --command bash tools/check.sh` exited 0 and
`nix develop --command bash tools/postgres.sh --seed 20261112 --evidence <raw-final-manifest>`
exited 0 with all ten phases, twenty-six W5 selectors and thirty-five expected negative controls,
plus the direct release-helper probe.
`nix develop --command python3 tests/postgres/w5_baseline.py --evidence <private-baseline-manifest>`
exited 0 after all three protected-base children exited 1 at their intended assertions.
[Validation](../evidence/w5/validation.json), [source](../evidence/w5/tested-source.json),
[baseline protection](../evidence/w5/source-baseline.json), [audit](../evidence/w5/audit.json)
and [report](../evidence/w5/report.md) retain commands, hashes, configuration, assertions and cleanup.
D-6 stays Open for W8.

### D-36. Attribute actual standby wait before closing OPS-49 accounting

**Measured 2026-11-12; settled by D-37/D-38 and the final proof below.** The historical
reproducer gated a real settlement's COMMIT reply after the server finished, observed the same
backend `idle:ClientRead` with healthy synchronous replication for 2197 ms, then severed only its
reply transport. The old runtime charged 21 ms against a 2000 ms bound, retried and remained alive.
Its exit 1 was at `OPS-49 non-standby COMMIT reply delay must consume retry budget`.
Money and one purchase remained intact: this demonstrated a budget violation, not duplicate debit.

The [canonical comparison](../evidence/w5/regressions.json) preserves that historical reproducer
and repeats the same final assertion driver against protected unchanged
`aceea4eea8382c8d3b6fa554706c54920999369c`: intended child exit 1, actual non-standby delay,
unsafe retry and cleanup. Protected source/dependency hashes are equal before/after, and driver
hashes match the final green. On `c7e71c803f7c10158636ff908856507713a608cb`, the
[complete final W5 phase](../evidence/w5/final-w5.json) exits 0: healthy post-COMMIT delay is
charged, real SyncRep is conservatively exempted, mixed intervals are separated, unavailable
observations charge time, a real observer failure closes an established matching run, checked
observation resumes, and original stop bounds still win. The skip-closure sensitivity fails its
internal invariant assertion after the open run is observed; separate completion arithmetic
and independent server samples establish the executed unobserved interval remains charged.
The exact commands, versions and exit statuses are in the preceding final basis and
[validation](../evidence/w5/validation.json). D-39 records precision, source-premise status and limits.
No specification, provider policy or production parameter was changed.

### D-37. Attribute sent-COMMIT standby wait with an observer on stock PostgreSQL

**Decided 2026-11-12 by the owner (owner pick 2026-11-12).** This settles D-36's design
question; W5 implements it with evidence. Asked how the engine tells actual standby wait from
other sent-COMMIT time, the owner chose **"A: stock database (Recommended)"**: stock PostgreSQL
with an application-side observer, in its observer re-establishment form.

- One dedicated, lifetime, read-only engine observer session, opened at startup through the
  existing checked `Store::dedicated()` path, outside every pool, counted in the startup capacity
  check and in a D-6 connection-budget row. The API process gets none.
- While a sent COMMIT is registered, the observer samples `pg_stat_activity` for its backend at
  a fixed period. The exempt span runs from the first to the last sample that matches the
  backend's pid and start time as `active`, waiting on `SyncRep`, running the store COMMIT.
  Everything else is charged, including missing or failed samples and identity mismatch.
- The engine charges the attempt's elapsed time, from attempt start to receipt delivery, minus
  that span. Sampling error only overcharges.
- Observer loss is logged loudly and the time no observer saw is charged. The engine then
  re-establishes the observer through the ordinary checked connection path within the existing
  bounds, with no pool or bound increase, so attribution resumes for later attempts.
- Attribution never changes the commit outcome, checkout or permit retention, or stop
  deadlines. No PostgreSQL change, no new privilege grant and no new build dependency.

A four-reader panel (the fifth seat was unavailable) stayed tied 2-2 after one consensus round:
two readers chose this form, two chose a patched PostgreSQL 18.6 build that meters the SyncRep
wait inside the server. The tie went to the owner.

- Strongest argument for the stock observer: no checked session can open while a standby stall
  lasts, so even exact server-side attribution would not change the outcome of the case that
  splits the panel, and a patched server would still need this charging rule once a primary
  restart erases its meter.
- Strongest argument for the patched server: it measures exactly the interval OPS-49 excludes
  (pinned `03-operation-lifecycle.md:1976-1977`, STO-7 `05-persistence.md:180-182`), while a lost
  observer charges real standby wait and can turn it into exhaustion.

**Known limit.** If the observer is lost during a standby stall and the COMMIT reply is then
lost, that standby time stays charged. The result is at most one alarmed engine exit on OPS-49's
ordinary exhaustion path, with no money loss.

### D-38. Charge sent-COMMIT time at completion only

**Decided 2026-11-12, accepted under the owner's 2026-11-05 panel rule (three of four readers).**
The engine charges a sent COMMIT's time to the OPS-49 retry bound when its receipt resolves: the
reply arrives, or keepalives find the transport dead. Accounting triggers no exit while a COMMIT
is still outstanding; TCP keepalives bound the difference. Three of four readers picked this;
one picked in-flight exhaustion, in which the receipt resolves early as unresolved once charged
time reaches the remaining budget and the engine takes its fatal exit. No narrowing or widening.

**Known limit.** A live transport that keeps answering keepalives but withholds the COMMIT reply
forever never triggers an accounting exit.

### D-39. Conservative matching runs and completion-only attempt arithmetic

**Measured 2026-11-12.** Implement D-37/D-38 on stock PostgreSQL 18.6 from D-3, with
no dependency or privilege change. `EngineDatabase::start` acquires the startup lock, opens one
read-only observer through `Store::dedicated()`, then advances generation as its first write.
The observer is outside all pools, separate from the lock and compatibility checkout. The API
gets none. Capacity checks include seven possible engine startup sessions: three worker checkouts,
one compatibility read, lock, observer and transient generation session; steady engine capacity is
six. The core run refuses both the formerly-fitting 18-worker configuration and 25 workers before
lock acquisition/work. The local ordinary capacity is 24 minus three reserved slots.

`own_commit` registers owner, pid, backend start and dispatch instant before first polling COMMIT,
then deregisters at completion. `Accounting::observe` samples one autocommit statement per fixed
20 ms period while registrations exist. Identity, `active`, `SyncRep` and exact store COMMIT text
must match. Choose the conservative unbroken-run adjustment: a failed/missing/nonmatching sample
or reconnect ends the run. Do not hold a span open through reconnect. Each run exempts
`max(0, last_sample_sent - first_sample_received)`. The engine charges attempt-start to receipt
delivery minus summed exemptions, once, including precommit verification, queueing, non-standby
reply delay and read-back; ordinary backoff is also charged. Serialization/constraint treatment,
claim uncertainty and startup exceptions remain unchanged.

Error/timeout/closure/missing visibility is logged at error level. Re-establishment uses the
ordinary checked construction path and existing connection/check bounds, with one observer and
no pool increase. Unobserved gaps remain charged. The [accounting evidence](../evidence/w5/accounting.json)
contains exact backend identities, first/last sample send/receive instants, run arithmetic, sample
counts/round trips, actual observer failures and passing checked replacement. The long-wait, mixed
and idle cases retain their
measured exemption and charge arithmetic there. `w5_accounting_failure_run` first establishes a
real matching run and independently observed settlement SyncRep, then terminates only its idle
observer. A test-only observation records the run endpoints before/after failure; the isolated
`w5_observer_run` defect skips only `end_run` and fails the closure assertion with a genuinely
open run. The ordinary run separately measures more than two seconds of unobserved SyncRep,
retains the sent checkout, restores the same standby and admits a checked replacement. Receipt
death charges that interval, causes the ordinary exhaustion exit, and preserves the full succeeded
state and one purchase through actual successor startup. These are fixture measurements; the
mutation proves the internal closure invariant rather than a second SyncRep wait on that COMMIT.

Normal sampling can only overcharge under the premise of one contiguous SyncRep wait per COMMIT;
edge error is approximately `2 × (period + sample round trip)` per uninterrupted run.
Lost/missing observations can overcharge much more. The PostgreSQL 18.6 source check of that
contiguous-wait premise is **unverified**: this run inspected no server source to establish it.
Executed real-server samples demonstrate the named histories, not every possible server schedule.
This selects measurement precision for the prototype, not production values or an outage bound.

The two accepted limits remain as D-37/D-38 state: observer loss during a standby stall followed
by lost COMMIT reply can cause one alarmed ordinary exhaustion exit without money loss; a live
transport answering keepalives while withholding the COMMIT reply forever causes no accounting
exit. No in-flight exhaustion, sent-COMMIT timeout or stop-bound extension was added.

Basis: final runtime/fixtures, versions, gate/full-suite/baseline exits 0 and evidence paths in
D-34/D-35's final measured basis above. [Source](../evidence/w5/tested-source.json) and
[validation](../evidence/w5/validation.json) bind the exact bytes and commands.

### D-40. Observe arbitration, original admissions and failed-attempt release

**Measured 2026-11-12.** The executable's second test stop calls real `record_stop` arbitration,
then captures deadline, record identity, error and fatal state, including the fatal return. The
isolated reset sensitivity changes the pending-deadline branch to reset and return success; its
child exits 1 at `OPS-21 later stop arbitration must preserve original absolute deadline`, after
observing the changed deadline and nonfatal return. The final unmutated create arms pass.
This is a fixture sensitivity correction, not an old-runtime deadline-reset defect.

Healthy designated history/identity/catch-up is independently asserted before each withheld
API/engine connection-check response. Cancelled admission requires its original owner's actual
Acknowledged classification, then identifies the original persisted receipt/operation before
replay. Process-death recovery identifies that original durable admission and residual completion
before restart/replay; it makes no posthumous application-acknowledgement claim.

Failed engine statements use an acknowledged ROLLBACK when transport permits, then release their
original checkout and component permit before backoff; transport failures discard the session.
Unique transaction identifiers associate retry, rollback command/reply, backend identity and
actual semaphore/pool observations. Contention records server ROLLBACK/idle acknowledgement;
severed settlement records independent backend absence. These observations supplement actual
pool/semaphore release, rather than treating a proxy closed flag as component ownership.
Provider outcome and confirming-read time remain outside the retry closure. The quiesced
single-operation fixtures now require exactly zero checked-out worker write connections as well
as the released component permit before backoff. The direct helper accepts actual release and
rejects otherwise-identical retained-checkout records; the original helper accepted count one.
Blocked settlement also executes ordinary successor startup for the same operation, asserting
complete durable snapshot, provider evidence and single-order preservation before its final trace.
[Release evidence](../evidence/w5/release-assertion.json) retains the direct comparison and real
PostgreSQL observations.

[Scenario assertions](../evidence/w5/scenario-assertions.json), [controls](../evidence/w5/final-controls.json),
[regressions](../evidence/w5/regressions.json) and the final measured basis above record exact
versions, commands/exits, driver/source identity and cleanup. API retry semantics, ordinary pool
bounds, money guards and the accepted deployment profile are unchanged.

### D-41. Delete the machine as W6's non-create mutation

**Settled 2026-11-12 by a four-reader implementation consultation, four of four** (the fifth seat
was unavailable). W6's non-create mutation is `delete_machine` on the local immediate-destroy
simulator profile, with no surviving billable attachments. It is implemented only after the create
reconciliation scenarios pass.

The first private pilot's scenarios end on a termination path, and only a delete ends provider
cost: a powered-off machine still bills (`LDG-37`), and `PRV-13b` requires an API path that stops
the cost. Power on/off was the alternative and was not chosen. The local profile narrows the
provider shape to `PRV-13`'s immediate destroy; it waives no rule the delete reaches. The scheduled
cancellation shape is not built.

### D-42. W6's delete covers every cleanup W6 makes reachable

**Decided 2026-11-12, accepted under the owner's 2026-11-05 panel rule (four of four readers;
the fifth seat was unavailable).** The delete worker runs the caller's delete and every
exposure-reducing cancellation W6 itself makes reachable, `OPS-36`'s late-attach cleanup included,
with `OPS-39`, `OPS-41`, `OPS-42`, `OPS-44` and `OPS-48` applied in full. All four readers rejected
a caller-only worker that leaves system deletes refused.

Reachability: a create whose reply is lost stays unresolved; once `OPS-33`'s bounded negative
window elapses its commitment is released while the operation stays open, and the account sweep
keeps searching (`03-operation-lifecycle.md:1735-1738`). A later exact correlator match is
`OPS-27`'s row 1, "`OPS-36` where it was already released" (`:570`), whose transaction attaches the
machine and enqueues its cleanup (`:663`). Refusing that cleanup leaves an attached, unfunded
machine billing with nothing to stop it; refusing the attach instead is the hole `OPS-36` closes
(`:716`).

Conditions, each four of four:

- **(a)** The late-attach cleanup runs with `OPS-42`'s fence column (`machines.destroy_committed`),
  `OPS-41`'s ordered decision in the `LDG-35` transaction that writes the fence, `OPS-48`'s episode
  states and close reasons as `STO-52` stores them, and `LDG-40`'s wind-down floor or `LDG-66`'s
  deficiency in the attach transaction.
- **(b)** `OPS-41`'s restore deferral is `not run`, owned by W7, and ordinary startup keeps refusing
  an open recovery incident. The exhaustion sweep and the suspension fan-out stay refused entry
  points, reported `not run`.

No narrowing or widening of an earlier owner pick.

### D-43. Stalled-episode retry and keep are built in W6

**Decided 2026-11-12, accepted under the owner's 2026-11-05 panel rule (three of four readers,
with the reader the rule requires in the majority; the fifth seat was unavailable).** `API-64`
retry and `API-68` keep are built for a stalled episode. A cleanup attempt that settles `failed` or
`not_applied` leaves its episode `stalled` (`OPS-48`), and these two operator routes are its only
exits; today both are hidden. One reader would have kept them refused. No narrowing or widening of
an earlier owner pick.

### D-44. No extend-runway for a late-attached machine

Superseded by [D-128](#d-128-extend-runway).

**Decided 2026-11-12 by the owner.** Asked whether W6 builds `LDG-62` extend-runway, which lets a
tenant fund an `OPS-36` late-attached machine and keep it, the owner chose **"Leave out
(Recommended)"**. The late-attach cleanup always runs. A four-reader panel stayed tied 2-2 after
one consensus round, so the question went to the owner.

**Known limit.** `OPS-36`'s survival path, in which the tenant extends the runway and the machine
is kept, is `not run`. W6 adds no extend-runway route.

### D-45. A queued suspension cleanup runs through the same worker

**Decided 2026-11-12 by the owner.** Asked how W6 treats a queued delete whose enqueue reason is
`tenant_suspended`, the owner chose **"Same worker"**. The cleanup worker runs every queued
exposure-reducing cancellation whatever its enqueue reason, including a queued `tenant_suspended`
attempt. `OPS-41`'s ordered decision handles it on the tenant's current state, by step 2 while the
tenant is still suspended. The suspension fan-out
enqueuer itself stays refused, `not run`. The panel had no majority on this point.

### D-46. The no-rate wait is not run

Superseded for step 4 by [D-127](#d-127-the-end-of-a-runway) and for step 5 by
[D-130](#d-130-the-rate-window-and-time-without-a-rate).

**Decided 2026-11-12 by the owner.** Asked whether W6 builds `OPS-41` steps 4-5, the branches
taken when the machine's currency has no rate, the owner chose **"Leave out (Recommended)"**.
Steps 4-5 are `not run`. If an attempt reaches the no-rate branch, it stops safely: it makes no
provider call and writes no fence, and the path is stopped and reported. Only fixtures write rates
in this profile. The panel had no majority on this point.

### D-47. A delete reply that reports gone settles the delete

**Decided 2026-11-12 by the owner.** Asked whether a delete reply that itself reports the machine
gone settles the delete, the owner chose **"Yes, reply settles (Recommended)"**. That reply is the
mutation endpoint's own report that the goal state holds, the strongest source `PRV-36` ranks
(`02-provider-contract.md:1147`). It settles the attempt `succeeded` and is the gone-write and
meter stop in the terminal transaction, at the reply's observation instant (`PRV-29`, `LDG-74`). A
read inside the visibility window that still shows the machine is no evidence (`:1172`) and does
not override it. Three of four readers chose this form, but the reader the owner's 2026-11-05 rule
requires was in the minority, so it went to the owner.

### D-48. An acceptance-only delete reply goes to reconciliation

**Decided 2026-11-12, accepted under the owner's 2026-11-05 panel rule (three of four readers,
with the reader the rule requires in the majority; the fifth seat was unavailable).** A successful
immediate-delete reply that reports acceptance but not that the machine is gone does not
establish absence (`PRV-29`, `02-provider-contract.md:480-485`). The attempt enters
`needs_reconciliation` as known acceptance, with no gone-write on the reply. `OPS-27`'s non-create
evidence path resolves it after the visibility window without repeating the delete: absent
resolves `applied` with the gone-write, and present past the window resolves `not_applied`.
`WIR-35` is the operator fallback. A reply that reports gone is D-47's case. One reader would have
settled every successful reply as gone. No narrowing or widening of an earlier owner pick.


### D-49. Local reconciliation evidence and independent lifetimes

**Demonstrated 2026-11-12; timing corrected 2026-11-13.** Schema/semantics 3 retains write-once resolution/evidence,
append-only provider observations and original pending terms. Timing is conservative: the persisted
wait end is a settlement-time upper bound for worker classification, or the first startup
classification timestamp for an interrupted running mutation. Previously unresolved rows with no
origin freeze their last updated_at once under tenant serialization, before evidence writes.
Evidence changes and later ordinary restarts cannot renew that origin. Sample start uses the
acknowledged licensing/write-start marker. These bounds are not a measurement of
the exact wire-dispatch instant. Independent simulator acceptance/allocation timestamps provide the
separate measured allocation basis. Resolution uses its own conditional
needs-reconciliation/write-once guard, separate from a worker's claim-number guard. Exact
all-channel union plus direct confirmation can land one machine; failed, partial and duplicate
evidence cannot. OPS-33 releases money independently of STO-58's exclusion. Late attach atomically
records unpaid seed, separate fee/unit deficiencies, floor-or-deficiency and cleanup.

The [W6 measurement](../evidence/w6/final-w6.json) records twenty ordinary simulator allocation
samples. Its negative window is ceiling(worst observed allocation) plus 59 conservative seconds,
60 seconds in the recorded run. The descriptor's one-second visibility declaration remains
explicitly unmeasured; stored request-to-observation samples widen the effective maximum and
surface declaration breaches. These are local simulator parameters, not another provider's bound.

### D-50. Isolated static operator authority

**Demonstrated 2026-11-12.** Optional loopback operator authority is loaded from a private
principal/environment-name/admin file; token values come from environment, are hashed and are
checked against customer/recovery credential digests. Customer routes hide operator verbs and
preflight without CORS. Supported synchronous per-kind decisions and stalled retry/keep retain
principal-scoped receipts, authenticated identity and evidence in the business transaction.
Operation enumeration supports intersecting status, origin, reason and terminal filters, with
principal/effective-tenant scoped pagination under OPS-26/API-23.
Operator observed attachment does no external I/O and stores a null constraint date. This is the
local authority boundary, not production credential custody.

### D-51. Immediate-destroy execution and reached exit accounting

**Demonstrated 2026-11-12.** D-41–D-48 are unchanged. Caller, late-attach and already-queued
suspension cleanup share the delete worker. The ordered current funding decision and conditional
open-episode fence share LDG-35; reason history and never-fenced operator origin do not create
step-2 authority. A gone reply settles at its observation instant; mere acceptance requires
non-mutating later evidence and never a second delete. Retry/keep and permanent episode closure
are exercised against real rows and concurrent requests.

Exit increments use durable fixture rate-acceptance history, UTC month splits and reduced exact
rounding credits. Clamp deficiencies retain their piece's valuation; rate-outage records remain
native-only and cover maximal spans. Offline migration audits key-derived one-sided high-water
and credit range. Subject quarantine alerts preserve the meter while admitting deletion and closure
of an already-open outage. Fixture inputs are not the general rate estimator or periodic meter.
No-rate cancellation steps 4–5 stop without fence/call; W7 incident work remains refused.

### D-52. W6 verification and evidence boundary

**Recorded 2026-11-13.** PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7,
Nix 2.34.9; tokio 1.54.1, tokio-postgres 0.7.18 and deadpool 0.12.3. Exact versions,
configuration, source inventory, full command/status proof and output hashes are in
[validation](../evidence/w6/validation.json). On its final committed operational source:

- `nix develop --command bash tools/check.sh`: exit 0.
- `nix develop --command bash tools/postgres.sh --seed 20261112 --evidence <private-evidence>/all.json`:
  exit 0, all eleven phases and 31 W6 groups.
- `nix develop --command python3 -m unittest discover -s tests/postgres -p 'test_*.py'`:
  exit 0, nine tests.

All 39 isolated controls exit 1 at recognized assertions after activation, with cleanup passing;
the four new W6 controls detect blind repeat, non-exact attachment, premature money release and
startup-pass skipping. Two separate unchanged-base regressions reproduce actual old worker/adapter
faults; their final drivers pass on the fixed source. All 32 protected base runtime/migration/
dependency hashes are unchanged before/after. Create reconciliation passed its focused checkpoint
before delete implementation began. Historical W4/W5 unresolved and accounting fixtures now hold
explicit provider/evidence boundaries; no retry bound, observer fault or original release assertion
was weakened. New evidence, source protection, cleanup and recursive redaction are recorded in
[report](../evidence/w6/report.md). D-6 remains Open for production/W8.

### D-53. Blocking reconciliation and operator repairs

**Demonstrated 2026-11-13.** The nine current-W6 regressions are recorded as `w6_r1` through
`w6_r9` in the [final W6 inventory](../evidence/w6/final-w6.json). Their unchanged-current-W6
reds protect 37 runtime, migration and dependency/configuration files. Each exits 1 at its intended
assertion; each corresponding final green passes with cleanup. These are distinct from the two
original review-base defects. [Validation](../evidence/w6/validation.json) records the exact versions,
commands, true exit statuses and source identity for the final fast gate, eleven-phase PostgreSQL
suite and nine Python units, all exit 0.

OPS-33 local expiry follows eligible pending evidence updates and precedes account enumeration.
It applies to healthy and unhealthy accounts even when PRV-36 forbids reading, retains positive
in-progress knowledge and releases only money. D-49's persisted origin prevents an evidence write
or ordinary successor from restarting the timer. The one-second unmeasured declaration and the
retained observed maximum keep their existing PRV-36/STO-53 meaning; the separately measured
negative window remains 60 seconds. Pass duration includes ordinary evidence I/O and is not a
production outage guarantee. Startup also applies OPS-48's current-open-episode transition in the
same serialized, generation-guarded transaction, without changing its actual fence or permanent close.

PRV-41 rejection is durable `credentials_rejected` status, with monitorable account/path evidence.
Every reached reconciliation provider call checks the current credential state, so a previously read
pending snapshot cannot issue remaining calls after rejection. Other accounts and local expiry
continue. A confirming read followed by failed constraint authentication still settles the confirmed
create with a null date under PRV-13c. Malformed successful keys replies and general throttle pacing
retain their deferred behavior.

SEC-39's provisional resolution allowance was `operator_resolution_limit` when supplied, otherwise
`created_limit` (100 in the ordinary local fixture), per `ceiling_seconds` (3600 locally). Since
[D-131](#d-131-the-credential-boundary-in-the-code) every operator verb states its own limit. A supplied
allowance must be a positive wire-safe integer. Principal serialization spans target tenants; replay
returns before allowance checks, and the consumed slot, resolution and receipt commit together.
The regression uses two slots in a stated 86400-second fixture interval and verifies exhaustion,
concurrency, another principal and actual API restart. This selects no production allowance or
incident-override policy. Retry retains its separate ceiling; keep gains none.

Structured resolve/retry/keep events name principal, effective tenant, target, correlation and safe
reason reference. Free-form retry reasons are hashed. Intent, acknowledged database commit,
unacknowledged commit uncertainty, refusal and replay are distinct outcomes. A retry's acknowledged
event names its fresh operation. Operator operation detail shares the existing logical expiry and
retained-receipt horizon; a retained episode supplies tenant scope for its retired current attempt.
Unknown and out-of-scope IDs remain hidden; no receipt horizon is extended.

OPS-2 retains the validated live caller-delete body, and OPS-23 repeats caller fields first, then
API-written target evidence, before the fence decision, capability, marker or provider call. System
cleanup and operator retries require no customer acknowledgment. The offline schema-2-to-3 program
fills only the supported empty-summary system cleanup shape from its matching tenant, machine,
account and open episode; unrelated malformed rows fail safely before dispatch. No operation is
re-enqueued, and no mutation success is inferred by the migration.

### D-54. Positive confirmation knowledge and remaining cleanup/operator repairs

**Demonstrated 2026-11-13.** On committed operational source
`16c4f1123167a063f14bd4594add60c045080143`, the fast gate, complete eleven-phase PostgreSQL
suite and nine Python harness units each exit 0. The final W6 inventory contains 40 groups and
all 39 sensitivity controls are recognized at their intended exit-1 assertions. Nine additional
reds use protected runtime/migration/dependency blobs from unchanged `5061fe3`; earlier reds keep
their original identities. Exact commands, whole-stream hashes, versions and proof references are in
[validation](../evidence/w6/validation.json), [new regression proof](../evidence/w6/continuation-regressions.json)
and the [report](../evidence/w6/report.md). Versions remain PostgreSQL 18.6, Rust 1.97.1,
Cargo 1.97.0, Python 3.14.7 and Nix 2.34.9, with locked dependency versions in the manifests.

OPS-27 positive single-match knowledge is retained in reconciliation evidence and checked by both
the expiry selection and guarded release write. Incomplete/failed rereads preserve it; later complete
evidence applies its existing resolution rule. Ordinary confirming-read failures and survived
cancellation retain the same knowledge. The isolated fixture crosses the measured 60-second negative
window, keeps the original 43 sats through ordinary successors, then records ordinary 20/11-sat
debits and a 12-sat running reserve, without a late deficiency or cleanup. PRV-36 samples and the
immutable clock origin retain their existing meaning. R2's in-progress arm now observes the retained
row before its controlled stop; its age and money assertions are unchanged.

The offline schema-2 upgrade preserves failed/unresolved cleanup outcomes as stalled/uncertain and
fills only their supported, ownership/account-checked retained target. It neither revives attempts
nor infers a provider call or fence. Schema 3 is unpublished until this final migration content is
released; discarded intermediate W6 test schemas are not a production upgrade line.

WIR-27/51 receiptless retirement uses an append-only identity table containing tenant, creation time
and the actual configured age horizon. A single DELETE/INSERT statement snapshot retains exactly
the removed set, in the housekeeping transaction. Logical reads use that same age rule; receipt-backed
operations retain the maximum stored receipt horizon. No synthetic receipt or request history is added.

The existing durable PRV-41 credential check/rejection path also covers ordinary create verification
search/get/constraint reads. Provider I/O keeps its existing deadline and stop arbitration; confirmed
constraint-read failure remains a successful null-date settlement. SEC-32/39 early-refusal events use
known safe principal/target/correlation and scoped metadata, with nulls before a safe lookup. Keys,
malformed body text and retry prose are never copied into these events. Existing intent, acknowledged,
replayed, refused and uncertain outcomes retain their meanings.

### D-55. Bounded retirement, terminal credentials and nullable deficiency fields

**Demonstrated 2026-11-13.** Final operational source `cb355b1124e584f49b337639a397846033e720b6`; PostgreSQL 18.6,
Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and tokio-postgres 0.7.18.
[Validation](../evidence/w6/validation.json) records exact commands, environments, true exits and
whole separate stdout/stderr hashes. `nix develop --command bash tools/check.sh`, the complete
`nix develop --command bash tools/postgres.sh --seed 20261112 --evidence <private-evidence>/all.json`
and nine Python units each exit 0. The canonical run contains all eleven phases, 47 W6 groups
and 39 recognized controls. [Protected reds](../evidence/w6/blocking-regressions.json) retain eleven
intended exit-1 assertions on unchanged `ac83e17`, with 37 protected runtime/migration/dependency
hashes and byte-identical final fixture drivers. Earlier reds keep their historical identities.

STO-14/25/33 retirement materializes the already grouped due set with its maximum all-scope receipt
expiry, then uses it for both deletion and identity insertion in one statement. Receiptless age
eligibility and its actual horizon remain unchanged. No index, statement-bound increase or task
failure-policy change is needed. The [supplemental matrix](../evidence/w6/retention-bounds.json)
records one receipt scan per plan, with mixed-purge execution 49.982, 144.978 and 195.318 ms at
20k/200k, 20k/1M and 50k/1M respectively, under statement_timeout=1000 ms. Each actual API
retirement removes the exact 991 IDs, retains their horizons and preserves financial history and
permanent receipts. The default 20k/2M read selector and ordinary retention selector also exit 0.
These local measurements select no production capacity. Canonical `w6_e1` independently activates
the due transaction; permanent retired identities and deferred eventual read scans are unchanged.

PRV-41 checks durable health before every remaining supported provider call. A local latch stops
new calls immediately while a rejection's status write completes; restart reads the durable stop.
Read-only and entered mutation calls share status/rejection handling while mutations acquire only
their existing external permit around I/O. Worker health reads honor cancellation and whole-store
retry rules; rejection recording retains the received fact without repeating I/O. Already in-flight
outcomes still classify normally. Generic order/delete refusal fixtures are non-authentication
provider/400 responses; the secret-redaction authentication fault uses an independent account.
No credential rotation, automatic health reset, general backoff or production status API is added.

STO-37 schema 3 drops only `clamped_sats`' inherited NOT NULL restriction and constrains it to be
present for clamp_overflow and null otherwise. Every reached W6 non-clamp producer writes null.
Native costs, per-record rates, absorbed windows, account/subject provenance, keys and money
atomicity are unchanged. Actual clamps keep their original direct satoshi remainder. Real charged
absence, abandoned estimates, late-attach floor-or-deficiency, reached no-rate exits, quarantine
closure and a lost-resolution COMMIT repeat cover the supported field contract. Earlier migration
files and W1–W5 evidence remain unchanged; discarded intermediate schema-3 prototypes are not an
upgrade line. D-41–D-48 and D-37/D-38 remain unchanged.

### D-56. Separate deficiency opening evidence and retain operator replay decisions

**Demonstrated 2026-11-13.** Operational source `a063df0c33f94e1228fb9e393bef93e966fd18cf`; PostgreSQL 18.6,
Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.34.9 and tokio-postgres 0.7.18.
The exact commands, environments, true exit statuses and whole separate stream hashes are in
[validation](../evidence/w6/validation.json). `nix develop --command bash tools/check.sh`,
`nix develop --command bash tools/postgres.sh --seed 20261112 --evidence <private-evidence>/all.json`
and `nix develop --command python3 -m unittest discover -s tests/postgres -p 'test_*.py'`
each exit 0. The canonical run includes eleven phases, 50 W6 groups and 39 recognized controls;
the three existing retention scale shapes, default retained reads and ordinary retention also exit 0.
[Three protected reds](../evidence/w6/opening-retention-regressions.json) fail their intended
assertions on unchanged `96c6001`, protecting all runtime/migration/dependency blobs before/after
with identical final fixture overlays. Earlier reds retain their historical identities.

LDG-66/STO-37 opening-rate columns describe the current condition at the deficiency insert.
`exit_deficiency` reads that condition in its producing statement; LDG-38 continues to price each
elapsed piece from the existing fixture history. An absent current rate yields null permanently;
an available different rate is recorded, while rate-outage rows always remain null. No schema,
native partition, money guard, rounding credit or high-water rule changes. Two real exits keep
historical 10/1 usage, 12 customer sats and 11 clamped sats with native remainder 2, while opening
fields are null or current 20/1. Rate return before an actually lost settlement reply, observed
whole-transaction retry, ordinary successor and keyed replay preserve those exact rows.

API-7/11/12/38 and STO-25/33 use the permanent retired identity's tenant for authorization and
the retained resolution response's kind for strict body validation. Principal/key fingerprint
checks still precede expiry. Matching operation receipts use the same all-scope maximum and
logical cutoff as GET, then return the exact stored response while readable or gone with its
retained horizon. Retired metadata cannot reach a new decision or ceiling write. The real
housekeeping regression proves 410 after physical deletion, 409 mismatch, actual effective-tenant
authorization, wrong-tenant/unknown-id privacy, principal isolation, canonical equivalence and
unchanged receipts, deadlines, money, machines, episodes, provider history and ceilings. An expired
operator receipt with another resolving receipt still live continues to replay without renewal.

D-32/D-33's finite horizon, D-37/D-38 and D-41–D-48 remain unchanged. No rate model,
incident, unsupported verb, provider, production policy or previously deferred repair is added.

### D-57. Retain strict validation metadata independently of receipt scope

**Demonstrated 2026-11-13.** Operational source `813c7130ab1c9f2b3ec752004b1847333a443441`;
PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7 and Nix 2.34.9, with locked
dependencies in [validation](../evidence/w6/validation.json). Retirement copies actual `kind` and
nullable `machine_id` beside the permanent tenant/id/time/horizon metadata in its existing atomic
bounded transaction. API-7/11 target authorization and WIR-35 validation therefore do not borrow
an operator receipt or infer kind from the submitted decision. The retired mutability barrier
remains before ceilings, resolution and receipt writes. No payload or previous result is invented.
The unpublished offline schema-3 release first ships this final content; the supported schema-2
upgrade and earlier migration meanings remain unchanged.

`nix develop --command bash tools/check.sh`, nine Python units, the complete
`nix develop --command bash tools/postgres.sh --seed 20261112 --evidence <private-evidence>/all.json`,
the three original retention scale shapes, retained reads and ordinary retention each exit 0.
All eleven phases, 52 W6 groups and 39 recognized controls are present. The command
`nix develop --command python3 tests/postgres/w6_blocking_baseline.py --retained-targets --evidence <private-evidence>/manifest.json`
exits 0 recognizing two exact child exits 1 on unchanged `ab014865`; both normally completed
customer targets have no operator receipt, return 409 while live, and incorrectly return 404 after
actual retirement on that baseline. The same drivers stay 409 on the final source, retain strict
validation/privacy/isolation and refuse fresh keys with full state and provider history unchanged.
[Regression proof](../evidence/w6/retained-target-regressions.json) binds protected hashes,
identical fixtures, activation, actual outcomes and cleanup. Existing F1/F2 and earlier reds remain
separate. D-32/D-33, D-37/D-38 and D-41–D-48 are unchanged; all deferred work remains deferred.

### D-7. Rehearsed local authority fencing and replacement bootstrap

**Measured 2026-11-14, provisional local rehearsal.** The [runbook](recovery.md) uses the
complete owned component inventory, PostgreSQL process stop, data-directory quarantine and a
retired launch identity. Existing sessions fail, new connections fail and ordinary relaunch of
that identity refuses. A promoted or physically restored authority receives a verified replacement
standby before incident acknowledgment. The old primary returns only through a fresh verified
standby rebuild. This settles the local mechanism; exclusive launcher/data ownership is a
precondition, and production fencing/separate failure domains are not demonstrated.

PostgreSQL/pg_basebackup/pg_verifybackup 18.6 use `pg_basebackup -X stream`, with `bootstrap_backup`
distinct from `provisiond_sync`, and no maintenance commit-mode exception or prerequisite incident
commit. The 2026-11-14 provisional selector exits are not published. Final serial selector
exits are recorded in the [W7 phase](../evidence/w7/canonical-w7.json); the
[lossless](../evidence/w7/scenario-w7_lossless.json) and
[ordinary restart/standby](../evidence/w7/scenario-w7_ordinary.json) scenarios and
[recovery report](../evidence/w7/report.md) delimit the actual observations. D-65 records the
final serial committed-source validation on 2026-11-18. This local automated rehearsal does not
discharge CNF-295's different-person/before-first-customer-payment obligations.

### D-58. Persist event progress while preserving the engine's first write

**Implemented and provisionally exercised 2026-11-14.** Offline schema/semantics 4 retains event
instant, predecessor, unknown reporting evidence, phase marks and original grace. Matching event
retries are acknowledged no-ops even after nonzero progress or loss of a host reporting file. New
promotions/restores supersede rather than inherit marks. The separate supervised pre-lock recovery
actor makes phase-1 writes; engine startup retains its own generation-only first transaction and
all later OPS-50 guards. Legacy prerequisites remain refused. Continuation/interruption and
supersession scenarios are retained in the final
[continuation](../evidence/w7/scenario-w7_continuation.json),
[interruptions](../evidence/w7/scenario-w7_interruptions.json) and
[supersession](../evidence/w7/scenario-w7_supersession.json) manifests. Final per-file hashes
are in the [source inventory](../evidence/w7/source-inventory.json), and selector exits are in
the [W7 phase](../evidence/w7/canonical-w7.json). The 2026-11-14 provisional exits are not
published; current arm limits are in the [report](../evidence/w7/report.md).
No startup-generation write moves into incident establishment.

### D-59. Share stamped simulator rate input across current and historical decisions

**Implemented and provisionally exercised 2026-11-14.** The existing controlled `rates` input
retains one `fixture_rate_history` row atomically. Schema 4 adds acceptance order/time, observation
and freshness-bound stamps and the held verdict to that same retained row; `rate_observations`
is an updatable projection, not another independently fed history. Per-currency allocation is
serialized and acceptance time never moves behind its predecessor. `current_rates`, exit pricing
and paused-grace spans select this common as-of state, including equal acceptance timestamps,
older late observations and newest-observation freshness. Missing history supplies no rate-present
time. Existing fixture price/source metadata stays separate from its controlled acceptance clock.

These are supplied complete simulator verdicts with a 3600-second fixture freshness stamp, not
production source quorum/window estimation. Historical probes explicitly supply their tested
stamps. Runtime grants allow append/read, not rewriting historical settings; no pruner is added.
A real supported input update now suffices for outage/return without a second manual USD history.
The four candidate regressions and exact-span/live-worker checks are recorded in the
[report](../evidence/w7/report.md). D-6 production tuning, D-46 and general metering remain unchanged.

### D-60. Preserve unknown possible-loss bounds without a reporting hold

**Implemented and provisionally exercised 2026-11-14.** The local host has no independently
certified source/event clock-error and matching continuous-prefix evidence. Endpoint-certificate
ingestion is not implemented. Supplied timestamp/LSN objects are reported as unsupported invalid
certificate input, never finite bounds. Absent, unreadable or malformed reporting files produce
diagnostics and incident-keyed unknown reasons without delaying otherwise valid recovery. A
matching continuation uses persisted evidence unchanged. Independently certified known lower/upper
and lagging-standby arms remain operator-owned `not run`; the event time never fills either bound.
The final [reporting](../evidence/w7/scenario-w7_reporting.json) and
[acknowledgment](../evidence/w7/scenario-w7_reporting_progress.json) manifests hold the observed
reporting arms; the [W7 phase](../evidence/w7/canonical-w7.json) records their selector exits.
The 2026-11-14 provisional exits are not published. See the [report](../evidence/w7/report.md)
for limits.

### D-61. Recovery-only replacement stores a key decision, never a bearer response

**Implemented and provisionally exercised 2026-11-14.** API-56/WIR-38 uses the recovery credential,
authenticates before validation and serializes replacements under LDG-35. Pending/suspended tenants
can replace; ordinary and operator powers remain separate. The digest and issued generation change
atomically with a principal-key/fingerprint decision. No live token response is stored. Concurrent
revocations expose increasing generations with only the latest live; a lost acknowledged response
is recoverable through a fresh recovery key, while the used key returns credential_already_replaced.
The [credential scenario](../evidence/w7/report.md) records actual lost delivery, replay refusal,
concurrent generation ordering and unchanged money. Incident step 3 invalidates once; marked
continuation preserves a token reissued afterward.

### D-62. Parent disposition outlives its settled operation

**Implemented and provisionally exercised 2026-11-14.** `recovery_waiting_parents` retains a UUID
identity and disposition, without an operation-lifetime foreign key. Historical parent cancellation
through the recovery entry settles the operation; real API housekeeping retires it after the
freeze/receipt horizon while retaining incident disposition, minimal retired identity and key
refusal. The inherited-candidate FK failure and fixed-source service trace are in the
[regression evidence](../evidence/w7/regressions.json). No parent admission/fan-out worker is added.
D-32/D-33 and financial-history retention remain unchanged.

### D-63. Recovery validation remains arm-specific and provisional

**Recorded 2026-11-14.** Toolchain: PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7,
Nix 2.34.9; dependency versions, actual command exits, features and per-source hashes are in
[validation](../evidence/w7/validation.json). The [report](../evidence/w7/report.md) distinguishes
four inherited-candidate regressions from five isolated sensitivity controls. No new runtime
defect on the unchanged review base is asserted, and a missing old recovery binary/schema is
not treated as a valid red. Tests on this candidate tree are provisional; final committed-source
verification and independent acceptance are `not run`. D-41–D-57, D-32/D-33 and D-37/D-38 remain
unchanged. D-6 stays open for W8; no real provider, funds or production platform is authorized.

### D-64. Separate settled-history replay from active watches and observe phase acknowledgment

**Implemented and provisionally exercised 2026-11-14.** STO-54(3) requires both STO-32's
unexpired watch query and STO-31's replay. Recovery resolves historical rail observations through
STO-29's retained destination bindings without an expiry filter, then reuses the ordinary finality,
identity, actual-value and atomic payment/ledger path. Missing bindings remain unresolved; replay
creates neither destinations nor lost entitlement. No subscription is added for expired deposits.

With PostgreSQL 18.6 and the D-63 toolchain, `--phase w7 --case w7_expired_replay --seed 20261113`
exited 1 at the intended pre-mark credit assertion on protected inherited runtime, then 0 after
the correction. A retained expired deposit receives Lightning 31 and on-chain 23, alongside a live
Lightning 46; the balance is 215 including the original 115. Ordinary watching is held. Proxy gates
observe credit before the step-3 mark/listener and an interrupted successor replays without a
second credit. A marked successor preserves the completed incident and replacement token.

STO-54(2)'s post-COMMIT acknowledgment trace is distinct from the ordinary restart-pass trace and
quarantine preparation. The reporting fixture waits for that acknowledgment and the persisted mark
before stopping. `--phase w7 --case w7_reporting_progress --seed 20261113` exited 0 with both a
pre-mark command gate and a committed-reply delivery gate activated: a primary-visible step 2
alone did not release the waiter. This is a scheduling-boundary demonstration, not an old-runtime
regression claim. The 2026-11-14 provisional commands and exits are not published. Final
per-file hashes are in the [source inventory](../evidence/w7/source-inventory.json), versions
and top-level commands in [validation](../evidence/w7/validation.json), selector exits in the
[W7 phase](../evidence/w7/canonical-w7.json), and observations in the
[expired replay](../evidence/w7/scenario-w7_expired_replay.json),
[reporting progress](../evidence/w7/scenario-w7_reporting_progress.json) and
[candidate-red](../evidence/w7/regressions.json) manifests. At the provisional date, final
committed-source acceptance is `not run`.

### D-65. Final committed-source recovery validation

**Measured 2026-11-18.** The serial pre-publication run on
`f302686a210f3b77decd169699314c1490a9cacc` used PostgreSQL 18.6, Rust 1.97.1,
Cargo 1.97.0, Python 3.14.7 and Nix 2.34.9. Commands and observed exits/wall times:

| Command | Exit | Wall seconds |
|---|---:|---:|
| `nix develop --command bash tools/check.sh` | 0 | 54.122 |
| `nix develop --command python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | 0 | 2.799 |
| `nix develop --command bash tools/postgres.sh --jobs 1 --seed 20261113 --evidence <private-evidence>/canonical.json` | 0 | 1744.391 |

Total 1801.614 seconds; harness port base was 25500. Private evidence paths use
`<private-evidence>/<file>`; the final parent is published separately as
[canonical.json](../evidence/w7/canonical.json). The [validation](../evidence/w7/validation.json),
[coverage comparison](../evidence/w7/coverage.json), [source inventory](../evidence/w7/source-inventory.json)
and [report](../evidence/w7/report.md) record the twelve phases, 21 W7 children, 44 controls
at their exact activated assertions, five actual historical candidate reds, cleanup and source
identity. Operational paths matched committed HEAD before and after; documentation/evidence
remained dirty and were finalized afterward without changing executable inputs. The final
96-file operational map is `dcaa24c27ed739129fcf66bcbd4e4af706d69bd7de8643e26c49522b1c299060`.

The preceding three-worker run on this same commit exited 1 after 755.081 seconds: W6
`delete_classification` lost its engine on a post-startup checkout deadline; W7
`w7_interruptions` and control `w6_skip_startup` saw retryable enrolment 503 responses,
"store checkout unavailable". It remains a failure. The serial run is its one recorded rerun
under the known timing-class rule. [Prior failures](../evidence/w7/prior-failure.json) retain
all earlier failures separately; no host-load cause, production resilience or erased failure
is inferred. The second Run's private raw proof was deleted from the host before finalization;
its accepted identity remains provable from the committed source map. Historical D-63 remains
unchanged; this entry supplies the final five-regression count and committed-source result.
D-64's provisional "final committed-source acceptance is `not run`" is superseded by D-65.
D-6 and production capacity remain open, including engine/API survival of a brief post-startup
connection-check timeout. At that W7 run the fixture customer client did not honour enrolment's
retryable 503; that fixture limitation is superseded by D-71. The original failures remain failures;
D-71's local CONFIGURATION recovery observation does not select general production availability.

### D-66. Recovery result output and optional diagnostics

**Implemented in `f5018aa` and `06b7636`, measured 2026-11-18.** Successful `establish`,
`prepare`, `parent` and `close` print exactly one incident JSON result row on stdout; `report`
prints the open row or `null`, and `--check-schema` prints no result. Plain errors and
reporting-input notices use stderr. Internal JSON traces are quiet by default;
`PROVISIOND_RECOVERY_LOG` appends unchanged JSON lines to a diagnostic file and an unopenable
path refuses before work. The engine-supervised `prepare` child keeps its trace stream in
the engine log without a result row; a configured diagnostic file receives the same events.

An unset reporting variable or nonexistent file records `reporting_input: "absent"`,
`invalid_certificate_input: false`, unknown endpoints and the plain STO-54 notice. Unreadable
or malformed supplied input is recorded as malformed; it does not establish finite loss
bounds or add a reporting hold. This preserves STO-54's unknown/no-extra-hold semantics.
The [runbook](recovery.md), [final validation](../evidence/w7/validation.json) and
[live journey](../evidence/w7/live-journey.json) record the committed contract: the 16-step
journey on `06b7636` exited 0 in 55.7 seconds; all 16 recovery calls returned one row and
only the two establishes emitted their expected plain notices.

### D-67. Invocation-local builds, bounded workers and isolated listener slots

**Implemented in `66cec39`, refined in `fbbfc01`, measured 2026-11-18.**
`tests/postgres/runner.py` builds the hook-enabled, default and protected-candidate variants
once per invocation, sequentially, then shares immutable binaries. One global worker bound
covers phases, W7 children and controls (`--jobs`, default 6, accepted 1–50). Each worker owns
its directories, credentials and ten ports. Selected timing-sensitive histories, including
W6 default hooks and the non-exact control, hold every worker token exclusively.

The listener range is 25500–25999, with ten-aligned bases 25500–25990; the base must leave
room for every worker. Idle slots and stopped listeners retain port reservations. A guard
reads the kernel ephemeral range and refuses any overlap; no kernel setting is changed.
The first six-worker complete pass took 801.8 seconds for the canonical command and 851.1
seconds including quick checks/units; later failed runs remain recorded. The final serial
run took 1744.391 seconds for canonical with peak sampled memory 4186673152 bytes.
[Phase/build measurements](../evidence/w7/phase-metrics.json) and the
[validation record](../evidence/w7/report.md) separate these source-bound invocations.
No production admission, pool or availability setting follows from fixture scheduling.

### D-68. Shape-based fixture deployment attempts amend the historical startup rule

**Implemented in `66cec39`, extended in `fbbfc01`.** This amends D-20's statement that
all engine startups remain single invocations. The fixture permits at most three separate
ordinary deployment attempts for a cold whole-checkout refusal before admission. For API
startup, no listener, business mutation, credit or other external work may have begun;
an empty read-only rail-history replay is eligible by shape. Engine eligibility requires
no admitted session or generation/business work; an admission target and standby-check
observations while waiting for the designated peer remain pre-admission. These checks use
event shape, never a scenario name. Armed faults, defect builds and negative startup probes
are excluded. An admitted/post-startup engine exit is excluded.

Every failed start is recorded first, with its actual exit and both stream hashes, before
re-reserving ports or attempting another deployment. The product's 250 ms checkout and all
other bounds are unchanged. This is fixture deployment handling, not an in-process startup
retry or a production guarantee. The [report](../evidence/w7/report.md) and
[prior failures](../evidence/w7/prior-failure.json) preserve the refusals that motivated it;
D-20's historical text, D-32/D-33, D-37/D-38 and D-41–D-57 stay unchanged.

### D-69. Separate iteration checks from the full pre-publication suite

**Selected and measured 2026-11-18.** The decision is **"Split it (Recommended)"**: each
iteration runs the quick checks plus the W7 tests and controls (~11 min); a failure of this
known timing kind (checkout-deadline / timing-window class) gets one rerun, and the rerun
is recorded; before the PR the full suite runs once with fewer tests at a time (2-3 workers
or serial), taking longer than 20 min.

`tools/iteration.sh` runs the quick gate, Python units and `--phase iteration` (W7 plus
controls), reports every command's actual exit/time and returns the first nonzero exit.
It performs no automatic rerun. Its single measured invocation exited 0 in 475.484 seconds
(32 s quick gate, 2 s units, 440 s phase set; whole-second step measurements), with 21 W7
children, all 44 controls and five candidate reds. Both earlier acceptance runs on `fbbfc01`
passed that iteration subset; only the first passed all twelve phases (811.067 s canonical).
The second full run failed W6 `w6_episode_order` on the known checkout-deadline class and
is retained as a failure.

`tools/postgres.sh --jobs N` runs all twelve phases before publication. The final recorded
full run used `--jobs 1`, following the one recorded three-worker failure described in D-65.
[Iteration measurements](../evidence/w7/iteration-validation.json) and
[final validation](../evidence/w7/validation.json) keep the two scopes distinct. The full
suite's duration is accepted here; neither coverage nor assertions are removed.
D-85 runs this iteration check with its harness root on memory-backed storage at three workers,
while the full suite keeps its root on a disk. D-86 later moved the full suite's root to
memory-backed storage as well.

### D-70. Offline release declarations and bounded local saturation policy

**Measured local prototype (2026-11-23); completed canonical result fail, separate focused W5 pass.** STO-12/13,
STO-7/55, OPS-47/49/21, OVR-18/19 and ADR-0048 own these choices. Schema/semantics 5 records
stop order, contract flag and oldest admissible semantics on each history row. Historical 1–4
are conservatively contract steps with floors equal to their semantics. The initial
about_to_order_at release's no-rollback restriction remains: backfill means potentially dispatched.
Schema 5's attachment ownership tightening is a contract with floor 5. API, engine and recovery
accept only 5..=5/semantics 5 and the exact declaration set; migrate accepts exact historical
prefixes 0–4 as inputs plus declared 5 for no-op. No concurrent index is used. An older schema-4
binary must refuse 5; there is no down migration.

The mandatory `PROVISIOND_APPLICATION_ROLES` lists comma-separated exact deployment login
identities (local `app`). Each migrate transaction, before DDL, checks existing NOLOGIN roles
and zero backends across the primary using only pg_roles.rolcanlogin and pg_stat_activity session
user/count. PostgreSQL 18's public-view documentation confirms this visibility; the [recorded local journey](../evidence/w8/live.json) exercised the offline release. Final canonical core passed on b1b0c721; overall canonical failed
on the separate W5 fixture allowlist (F27). No bootstrap privilege change is proposed. The operator
owns a complete role/launcher inventory and freezes role changes through the offline procedure.
Migration lock timeout/retries remain 500 ms/two retries; connection failures get no retry.
Authentication diagnostics retain SQLSTATE and the server's exact message without formatting
connection configurations. Commit uncertainty and earlier completed versions survive failures.

For pvr-kin, the API's existing request path maps failed whole checkout (waiting/create/check,
250 ms) to retryable 503 overloaded with retry_after_ms=250; it starts no business transaction,
creates no refusal receipt and does not exit merely because a request had no checkout. Housekeeping
freeze/probe read failures and transaction-entry failures (including checkout, connection and
connection-check failures) trace a skipped tick and try again after one second. Errors after
transaction entry, including an unacknowledged COMMIT, still end the service under the existing
ownership policy; the supervisor handles that exit. Clients resend identical bytes and the same key,
honour both retry_after_ms and Retry-After, and use a finite attempt budget (historical W8 local
journey: at most four attempts).
Enrolment overload is equally retryable; the server does not implement a client retry loop.
At D-70 publication the targeted post-admission checkout/configuration failure/recovery and paced
enrolment retry were not run. D-71 records the checkout-only admission correction, paced enrolment
recovery and the post-admission CONFIGURATION failure/recovery arm. Separate startup acquisition
failure is now demonstrated only for D-72's [engine-only local arm](../evidence/startup/live.json);
general successful startup and C14 supervisor bounds alone do not demonstrate it.
Historical W8 results below retain their original scope and identities.

An engine already admitted and advanced must survive a brief failed startup checkout/check.
The restart-pass/quarantine acquisitions now repeat begin (no business statement or sent COMMIT
exists yet), with 10 ms backoff within the existing monotonic 2000 ms Store-retry budget.
Dispatcher configuration reads use a complete fenced transaction under the same existing loop.
Workers, claims and periodic reconciliation retain their existing whole-transaction retry rules;
no provider call is repeated, generation refusal is fatal immediately, and a lost claim reply
still exits without a blind retry. Sustained exhaustion raises a stderr JSON alarm and exits for
the supervisor. Sent COMMIT ownership, standby-wait accounting and the 1000 ms Stop-record bound
are unchanged. Initial pre-lock connection failure remains a failed deployment invocation.

Observer reconnects back off from 20 ms to 1 s within the same 2000 ms Store-retry bound.
Sustained failure alarms at 2000 ms. Exhaustion retains the process and owned sent COMMIT until its reply or dead transport resolves; completion accounting precedes the deferred fatal exit. [Historical RED/GREEN and final focused W5](../evidence/w8/regressions.json) record this ordering.
Final canonical W5 did not reach this assertion; current GREEN is the single separate unchanged-source
W5 invocation on b1b0c721 (exit 0 / 137.348692 seconds). Exhaustion does not release the checkout or prove rollback.

Read/write checkout failure streaks alarm independently after 2000 ms without a successful
checkout on that pool; a timer only observes state, never reconnects. Fatal component exits alarm
immediately (0 ms threshold), including startup database refusal. Each event has event=alarm,
component, readable message, threshold_ms and operator_action_required. Systemd 260 templates
retain these on stderr in the journal; stdout events append to per-instance files under
`%h/.local/state/provisiond/` so event volume cannot suppress those alarms through journald's
per-user rate limit. Event-file rotation and retention are deployment-owned; no rotation is shipped.
The local restart policy is four total starts, no automatic
counter reset, 1 s initial delay, three exponential steps to 8 s, 16 GiB MemoryMax, no swap and
5 s stop allowance. StartLimitIntervalSec=infinity requires operator reset after recovery; failed
units must remain loaded. Counters are not durable across manager restart/unload. Production
alert routing and independent liveness/standby monitoring remain operator obligations.

The numbered release and saturation runbooks use stop/mask, disabled login/zero backends before
migration, out-of-band process/log inspection, standby restoration and fast primary shutdown when
needed. They preserve uncertainty and restart only after real connection/read checks on unchanged
history. A promotion or history replacement still enters STO-54 incident recovery.

pvr-7tx keeps the safe provider-ID union apart from the latest search verdict; money flags keep
their prior meanings. pvr-ggy's shared landed-order writer rejects a different operation's external
identity, including same-tenant conflicts, before fee/unit debits. The operator receives conflict
with reason external_id_attached. [Live](../evidence/w8/live.json) and [historical regression](../evidence/w8/regressions.json) evidence now exist. Tests are restored. Both the first canonical (exit 1 / 1678.641406 seconds) and final canonical (exit 1 /
1844.113252 seconds) failed; [validation](../evidence/w8/validation.json) retains them. Final canonical
W6 passed both `w6_c1` and `w6_attachment_conflict` on clean b1b0c721; [regressions](../evidence/w8/regressions.json)
binds their current GREEN separately from historical RED fixture identities. The final canonical
W5 P2 fixture refusal F27 remains a failure despite the separate W5 pass. No owner policy changed.
The live D17/D18 functional cases were not reachable and remain not run; suite proofs own those fixes. Compilation alone is not conformance evidence.

### D-71. Release enrolment admission only after typed pre-BEGIN checkout refusal

**Measured local prototype (2026-11-24).** [STO-55](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/05-persistence.md#L291)
and [DOM-17](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/01-domain-model.md#L700)
require the advertised retry to be safe and sensible. [API-33](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/04-api-contract.md#L371),
[API-40](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/04-api-contract.md#L815)
and [WIR-12](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/13-wire-contract.md#L450)
retain atomic single use, admission-before-body-validation and no enrolment idempotency replay.
The [R1 diagnostic](../evidence/kin/r1.json) on c5045df confirmed a P1 in D-70/W8/D-6's supported
retry: 503 overloaded/retryable with 250 ms body / 1 s header, then identical unexpired request
400 after 1.081186978 seconds in the same process; fresh code 200. R1 is an expected negative
demonstration, exit 0 / 10.105560480 seconds, not successful live acceptance.

`Admission::consume` still reserves the nonce atomically. Its `ConsumedAdmission` has no release
on drop. Only `ConsumedAdmission::release_after_checkout_refusal`, called by the API enrol path
for typed `CheckoutRefused` from `Store::begin_checked` before BEGIN submission, releases that
request's reservation. Success, other validation failures, cancellation and all failures from
BEGIN onward keep the code spent. No replay route, durable idempotency, automatic service retry
or policy for other enrolment refusals is added; those separate hypotheses remain follow-ups.

The [live run](../evidence/kin/live.json) uses default release binaries at 5deadfa and private
driver b82d0d0: accept-i3-b pass, exit 0 / 10.065245687 seconds, actual 503→identical-body 200
after 1.077288216 seconds, then used-code 400 before expiry, one account, no refusal receipt and
same API process. The targeted script performs exactly one busy send and one paced resend, then
a separate used-code check; unexpected replies/transport errors stop it. It has no automatic
four-attempt loop. `Workflow.request` now includes ordinary enrolment in its existing finite
three-attempt policy, freezing bytes and honouring both hints. Expected errors, armed gates and
defect controls remain direct. D-18's D-20-era fixture text and D-65's W7 exclusion are historical
and superseded only on that point. W8's separate four-attempt journey remains historical.

After generation advance and restart-pass, the live engine saw configuration lock timeout 55P03,
acknowledged rollback and one whole-transaction retry spent 500 ms under the existing 2000 ms bound,
then acknowledged configuration COMMIT and 71 ordinary claim polls in one second, same PID and
invocation, no restart or repeated external call. This measures only `Engine::configuration`'s
post-admission CONFIGURATION recovery arm under
[OPS-49](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/03-operation-lifecycle.md#L1968);
[OPS-47](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/03-operation-lifecycle.md#L135)
and [OPS-21](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/03-operation-lifecycle.md#L1836)
constraints remain unchanged. D-72 separately records the later [startup acquisition recovery](../evidence/startup/live.json)
in an empty local database; pvr-kin's engine result remains limited to CONFIGURATION recovery. The first candidate
setup attempt accept-i2-a remains inconclusive, exit 1 / 0.241099419 seconds, both arms not run.

[Regressions](../evidence/kin/regressions.json) record baseline red exit 1 / 51.024309556 seconds
at the intended retry-should-200 assertion (actual 400), green exit 0 / 60.319961566 seconds
(503→200→400), and seven client checks exit 0 / 1.516944277 seconds. The shared workflow registry
runs `w4_round2.enrolment_retry` in canonical workflow: actual
`W4-enrolment-pre-BEGIN-busy-retry` pass once among 85 pass rows.
[Validation](../evidence/kin/validation.json) on clean 70d86db records first iteration fail
(exit 1 / 554.955759231 seconds), exactly one D-69 timing-class rerun pass
(exit 0 / 509.967890345 seconds), and one serial canonical pass (exit 0 / 1831.510351548 seconds),
all twelve phase processes passing; 274 pass, two expected negative demonstrations, five not run
outside controls. The first launch selected 25900 rather than documented 25500: a controlled pure
unit comparison establishes the preexisting port-unit assumption only. It does not establish the
independent W7 checkout timing cause or prove that changing ports cured it. The first failure is
retained. All historical W8 failed canonicals and the separate focused W5 result remain unchanged.

The [report](../evidence/kin/report.md) records exact commands, versions, source/runtime/test-byte
bindings, cleanup and filed P2/P3 follow-ups. No production tuning, dispatch, purchase, funds,
outage guarantee, automatic failover, history change or accepted-profile change is selected.

### D-72. Observed startup recovery after a short refusal of new connections

**Measured local prototype (2026-11-24), engine-only local policy observation.**
D-70 selected `Engine::begin_startup`'s bounded acquisition retry as a local startup policy,
reusing the existing [OPS-49](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/03-operation-lifecycle.md#L1968)
retry bound. OPS-49 mandates retries for worker and periodic-engine store calls; this startup
observation does not demonstrate that mandate. The policy remains within unchanged
[OPS-47](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/03-operation-lifecycle.md#L135)
and [STO-55](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/05-persistence.md#L291)
constraints. This supersedes only the current startup-acquisition `not run` statements in
D-70/D-71/D-6; their historical W8 and pvr-kin identities, outcomes and failure counts stay intact.

The [recorded live run](../evidence/startup/live.json), `startup-a1`, passed on its first attempt:
driver exit 0 / 8.655418857 seconds including verified cleanup, launcher exit 0, no rerun.
It used clean detached default master dc772365e46f8160caaccdff691cc31d28383c75 and private
driver ba722c9731abc25a519b823fb930260d45aaecae. The actual build was
`nix develop <build source> --command cargo build --release --locked --bins`, with `<build source>` a clean checkout of that master commit,
exit 0 / 60.203742645 seconds, default features. The [report](../evidence/startup/report.md)
records the exact live command, versions, installed binary hashes, one 43-file runtime map
and SHA-256 bindings to retained private artifacts. No runtime change or product defect was established.

A preopened operator transaction held the generation row until the engine held its startup lock
and dedicated generation session. A planned short loss of new connections used native role
`CONNECTION LIMIT 0`, keeping existing sessions alive. Generation COMMIT on backend 1606928 at
20:14:04.464 UTC preceded native `53300: too many connections for role "app"` at .467 and .481.
The early application name was unknown; attribution rests on this engine being the sole app actor
in the fresh empty owned database and retries occurring after generation advance but before
restart-pass completion. The cold ordinary write pool retried with spent values 2 and 16 ms;
exactly one generation advance and one restart pass completed. The original role limit -1 was
restored after 47.515952 ms of restriction, 16.109659 ms after the first observed refusal.
These intervals use driver observations; native log timestamps are server times, not trace receipt times.

Startup-lock, observer and generation sessions were distinct; the first two survived the refusal.
The same engine PID 1606891, start time 239292593 and InvocationID
`d114c7a61daa4628bf50baf107ba864d` continued with NRestarts 0 and Restart `no`.
Native configuration SELECT then COMMIT at 20:14:04.544 UTC preceded 53 ordinary polls spanning
1.025000095 seconds, during 1.089068815 seconds of observation. Source/build/install/driver inputs
matched again at the end. Cleanup recorded no errors or surviving children, stopped owned units
and PostgreSQL nodes, and removed owned data.

The 500 ms startup wait, 2000 ms Store-retry budget and 10 ms backoff remain unchanged, as do sent-COMMIT
ownership, generation fencing and OPS-21. Provider/rail requests and purchase/payment state stayed
zero; operations, providers and tenants stayed empty. This demonstrates only local startup recovery,
with no repeat-provider proof, production tuning, general availability or whole OPS-47/49/21 claim.
Primary shutdown fallback and all other existing limits remain unchanged. The [required validation](../evidence/startup/validation.json) ran against clean master dc772365, whose runtime, test, tool, migration and deployment bytes match this publication. The first iteration passed, exit 0 / 546.696320233 seconds, at port base 25500 with no rerun. The first serial canonical invocation failed, exit 1 / 2044.788749327 seconds: all twelve phase processes completed, ten passed; core and controls failed. Core stopped before its planned generation-reply check. Its engine_start probe met a pre-lock checkout deadline; the later planned reply event never occurred. Core also recorded a failed cleanup verdict for the unexpected exit 71. The intended check and later core arms are not run, never pass; P2 pvr-wlm tracks the fixture investigation. Controls rejected w6_non_exact at a different assertion from its required no-attachment assertion, with passing child cleanup; P2 pvr-aqm tracks that investigation. W5 and W6 passed in this invocation. The first failed result is retained. No product correction or pvr-31s change is claimed.

On 2026-11-25, the owner requested one additional full canonical invocation on clean master dc772365e46f8160caaccdff691cc31d28383c75. All 110 operational files matched the first invocation. The command, serial jobs setting, seed 20261124 and port base 25500 were unchanged. The additional invocation exited 1 in 2038.233505776 seconds: all twelve phases completed, eleven passed, and controls failed. Core passed, including the planned generation-advance reply check; probe 158 acquired the startup lock and reported the expected unacknowledged-generation result after the planned reply loss. Core cleanup passed. The earlier pre-lock checkout deadline did not repeat; pvr-wlm remains open, with no cause or correction established. The w6_non_exact control repeated the unlabelled pending() status assertion at w6.py:31, called from conflicting() at line 153. Its no-attachment assertion at line 152 was reached and passed; it did not produce the intended negative failure. Child cleanup passed. The other 43 controls and five candidate regressions remained recognized expected negative demonstrations; release-helper sensitivity results were unchanged. No other scenario verdict changed. The first failed invocation, exit 1 in 2044.788749327 seconds with ten passing phases, remains retained. No product code, check, production bound or configuration was changed, and pvr-31s was not continued.

Immediately before launch at 2026-11-25T00:14:31.760783Z, load averages (1/5/15 minutes) were 0.70/0.82/0.71, MemAvailable was 49074276 kB, and free space on / was 163757268992 bytes (152.511 GiB). Immediately after exit at 2026-11-25T00:48:30.229962Z, the readings were 4.80/2.55/2.72, 48550768 kB and 149339873280 bytes (139.084 GiB). These are endpoint observations on a shared machine, not evidence of a cause for either failure.

The attribution-only correction separately ran the iteration check on the same unchanged operational bytes: exit 0 / 575.560000174 seconds at port base 25500, first attempt, no rerun. That attribution correction did not rerun the canonical suite. The original failed result is retained; the later owner-ordered rerun is recorded separately. See [validation](../evidence/startup/validation.json).

The documents, evidence and tracker update recording the owner-ordered second canonical result ran the iteration check on unchanged operational bytes: exit 1 / 602.379761834 seconds at port base 25500, first attempt, no timing-class rerun. W7 passed; controls failed only for the older pvr-aqm variant, whose child exited 0 without the intended negative failure. The recognizer correctly rejected it; owned cleanup passed. This is not a demonstrated checkout-deadline or timing-window failure, so no timing-class rerun was used. Both full canonical results remain recorded separately above; no third full canonical invocation occurred. See [validation](../evidence/startup/validation.json).

### D-73. The shipped units pass the database address as a systemd credential

**Owner decision 2026-11-29 (pvr-w6nq), implementation choices local.** On a systemd 262 user
manager, an environment file whose `PROVISIOND_DATABASE_URL` value is not valid UTF-8 is refused
before the component starts (unit result `resources`), and systemd's own warning
`<file>:<line>: invalid UTF-8 value for key PROVISIOND_DATABASE_URL: '<value>', ignoring.` repeats
the value, with each invalid byte shown as U+FFFD, on every start. The owner chose to move the
address out of the environment file. Each shipped unit now loads
`LoadCredential=database-url:%h/.config/provisiond/%i-<component>-database-url`, and
`entry::database_url` reads `$CREDENTIALS_DIRECTORY/database-url` when it exists.

- `LoadCredential=ID:PATH` dates from systemd 247, and the systemd 262 manual documents
  `$CREDENTIALS_DIRECTORY` for user services as well as system services. The units already need
  254 for `RestartSteps=` and `RestartMaxDelaySec=`, so the minimum is unchanged. With an absolute
  path, a missing file is fatal (`status=243/CREDENTIALS`), so the shipped units never start
  without the credential.
- A credential that is present decides alone. If the environment also sets the address, startup
  refuses with a fixed message naming the setting and the credential. A silent choice would leave
  the secret in the file systemd parses, and the two sources could disagree.
- With no credentials directory, or no `database-url` in it, the environment setting is read as
  before. This covers development, tests and the shell-sourced `APP_ENV`/`MIGRATOR_ENV` commands
  in `docs/release.md`. Under a unit, the recovery child the engine starts inherits the credentials
  directory and reads the same credential.
- A read or decode failure names the credential and the setting, never any part of the value
  (SEC-3). One trailing newline is dropped, because editors usually add one.
- Operator tokens stay in the environment.
  [API-4](https://github.com/douglaz/provisiond/blob/ac37c7cae5d3ff746515137774a4cdd5a3531375/04-api-contract.md#L133)
  says they "MUST be supplied through the
  environment, named — not valued — by the configuration", and the units cannot name a credential
  for an operator-chosen `token_env`.

### D-74. Provider reads that miss their bound are traced; simulator reads skip the journal fsync

**Measured 2026-11-29 (pvr-rjtp, pvr-apuu).** Three W6 stops had a simulator read refused at the
engine's 1 s read bound although the simulator journalled its answer within milliseconds, and the
records could not say where the second went. No pinned clause governs trace fields; OVR-19 owns the
deadline and is unchanged, as are the bound, the refusal and every retry and resolution rule.

- `Client::call` (`src/provider.rs`) adds one trace event, `provider_read_failed`, when a GET read's
  transport fails or misses its bound: path, operation, account, channel, resolution flag, the wire
  kind, the client's own error (`timeout`, `connect_refused`, `reset`, `eof`, `io`,
  `invalid_reply`), the bound, the send and give-up times (wall-clock microseconds) and the elapsed
  time. Identifiers only; never a request body or credential. No existing trace line changes.
- The provider simulator writes `timing.jsonl` beside `effects.jsonl`: per request, its accept,
  handler start, each journal write (lock asked, held, written, synced), each reply write and its
  close, so one read's stamps lie end to end with the engine's. `effects.jsonl` keeps its stages,
  order and fields. A `/control` `late_read` delays one named read at `receive`, `journal` or
  `reply`; it is off unless a test arms it, and the product binaries have no such path.
- Under disk load in the run's own unit (CPU spinners, small fsync writers and large unsynced
  writers), a W6 `/constraints` read was refused at 1.005 s: the simulator accepted it 0.2 ms after
  the engine sent it, then spent 294 ms and 2,856 ms writing its `request_received` and
  `read_only` lines (open, write, flush and fsync, one interval each), with no lock wait. Under a
  lighter mix (load average 34-51 on 32 cores) every read over 100 ms, worst 416 ms, was likewise
  its own journal writes. So a GET's journal lines, which no startup replays, are now flushed but
  not fsynced; other lines are fsynced when the lock's outermost hold ends (an order's
  `resource_created` and `/control` lines are written inside a wider hold), still written in
  sequence order under it; and `/inspect` parses the log after releasing the lock instead of under
  it. Under the lighter mix the slowest read then took 9 ms. That comparison, with the fsync the
  only cost removed from a GET's journal write, is the evidence that the fsync took the time. A
  fsynced line's timing entry now also stamps the fsync call's start (`fsync_started_ns`), so from
  then to `synced_ns` is the fsync alone.
- `w6_read_stamps` is the regression case: one withheld and three delayed `/offers` reads are
  refused at the bound, and the stamps name the segment that took the time. On master with only the
  case added it fails at the engine-record assertion.

### D-75. Test waits that depend on the engine's own delay follow it, under one absolute limit

**Measured 2026-11-30 (pvr-8y4k, pvr-lr4r, pvr-jp4o, pvr-5rl).** Four test waits could fail a correct
run: a fixed wait or pass count fell short when the engine's own delay had legitimately grown or a pass
had legitimately skipped the operation. PRV-36 (the effective window is `max(declared, max(observed))`
and no resolution read precedes it), STO-53 (samples are append-only, so a window only widens),
OPS-33 and STO-54 own those delays and are unchanged, as is everything under `src/`.

- `w6_episode_order`: the wait for the suspended tenant's delete to become failed re-reads the
  account's current effective window on every poll and allows 20 s after the later of its start and
  the current eligible instant (never less than the earlier 20 s), with 180 s as its one limit.
- `w6_channels`: the pass cutoff counts an account pass only when that pass traced a search of the
  operation; the 120 s liveness guard and engine-exit stop are kept. The scenario sets the
  operation's wait end just before the two-channel engine start, so setup time no longer counts
  against OPS-33's 60 s; after eligibility the margin is still 60 s minus the effective window.
- `w7_lossy`: the second-pass wait ends 20 s after the later of the first read and each read's current
  `absence_not_before`, with the 180 s limit from the first read kept.
- One forced case per site, by test setup alone: `w6_episode_order_wide_window` (a 30 s sample before
  the step), `w6_channels_skipped_passes` (an incomplete first search, then a sample that makes the
  next passes skip it), `w6_channels_aged_wait_end` (wait end aged 61 s after `lost()`) and
  `w7_lossy_widened` (a sample 30 s past the window after the first pass). The three forced W6 cases run
  on their own provider account, since a sample, theirs or one their operations record, stays for the
  rest of the phase. Each case then removes its account's status row: assignment, pending reads,
  OPS-33 and account passes all require that row and only the account's insert trigger creates it, so
  a later case that resets every account's flags (as `w6_r5` does) cannot reach it. The whole W6 phase
  (`--jobs 1 --seed 20261124`) then exited 0 in 645 s.
- Focused runs, `python3 tests/postgres/harness.py --phase w6|w7 --case CASE` in a capped unit at port
  base 25500, 2026-11-30: on master `e9fb168` with only the forced cases and their setup added, each
  forced case exited 1 at its site (the 20 s `wait_status`, "two later passes searched it again" after
  one search, `commitment=closed`, the lossy fixture's `eventually`); with the change, the four forced
  cases and the plain `w6_episode_order`, `w6_channels` and `w7_lossy` each exited 0. The forced cases
  took 51 to 119 s each as focused runs, harness setup included. Raw records stay outside the
  repository.

### D-76. The checks phase stops its replication receivers with a repeated SIGTERM under one limit

**Measured 2026-11-30 (pvr-7evs).** The DB-05 duplicate-name step (`replication_negatives`) sent
its isolated `pg_receivewal --no-loop --synchronous` one SIGTERM after the "got 2" refusal and
waited 5 s; in full suites the receiver was sometimes still there. This is a test-fixture stop; no
pinned clause governs it, and the DB-05 refusal, its "got 2" assertion and the product are unchanged.

- Cause, by a controlled comparison on PostgreSQL 18.6: with every receiver fsync delayed 1 s by
  fault injection and SIGTERM sent during the fsync that follows a write, one SIGTERM was acted on
  only when the receiver's next `select` returned, at its 10 s status interval or when the server
  next sent data (exits after 12.99 s, 13.79 s and 3.82 s); one SIGTERM per second ended that wait
  (4.07 s, three times, the rest being the stop's own delayed fsyncs). Natural captures under disk
  load in the run's own unit (12 loaded checks phases) matched it twice: at 5 s the receiver slept
  in `pselect6` with no signal pending, had logged nothing, its sender had everything flushed, and
  it exited after 8.15 s and 13.92 s. Slow fsyncs come from ordered-data writeback on this ext4
  host; that they caused the earlier suite failures is a reading, not measured there. With the
  repeat in place, in three of eight loaded checks phases the duplicate receiver ignored the first
  SIGTERM and exited 64 ms after the second.
- `stop_receiver` (`tests/postgres/scenarios.py`) sends SIGTERM once a second until the receiver
  exits, under one absolute limit of 60 s (`RECEIVER_STOP_LIMIT_SECONDS`, the harness's own
  `postgres_stop_wait_seconds`). A receiver still present after 5 s has its state recorded
  (`/proc` status, wait channel, syscall and I/O, its TCP connection and queues, its log tail, and
  the primary's `pg_stat_replication` and `pg_stat_activity` rows for its name); one still present
  at the limit, or seen to exit only after it, fails the step with every recorded state. Nothing
  kills it there; cleanup's
  existing terminate-then-kill runs only after the failure. The non-designated step's
  `bootstrap_backup` receiver used the same one-SIGTERM, 5 s pattern and shares the weakness, so it
  uses the same stop.
- `--phase checks --case receiver_slow_exit` is the regression case: test setup holds the
  duplicate receiver stopped (SIGSTOP) for 8 s across its SIGTERM, so it exits past the old 5 s;
  the step still sees the refusal, records the stopped state and passes under the limit, and the
  case checks that no hold, process, sender or slot remains. It does not reproduce the `select`
  race itself, which needs fsync fault injection. The full suite's checks phase does not run it.
  On master with only the hold and the case added it fails at the 5 s wait with `TimeoutExpired`.

### D-77. The two D-75 window waits accept no success from a poll that ended after their limit

**Measured 2026-12-01 (pvr-ytnq).** `window_wait` (`tests/postgres/w6_edges.py`) and the W7 lossy
second-pass wait (`later_pass` in `tests/postgres/w7.py`) checked their absolute limit only before a
poll started. A poll begun just inside it ran under the harness's fixed 12 s psql timeout, and a
success it returned was accepted even when it ended after the limit, so a run too slow for the
limit could pass. This is test code only; no pinned clause changes and nothing under `src/` does.

- Each poll now gets the time left to the limit as its psql timeout (`Harness.sql` takes an
  optional `timeout`, default 12 s, so every other caller is unchanged), and the limit is checked
  again after each poll, before its result is judged. A wait past its limit fails with its
  existing message and records the limit applied and when its last poll began and ended
  (`w6_window_wait_limit`, `w7_lossy_wait_limit`). The 180 s limits, the 20 s allowance and every
  W6 and STO-54 assertion and message are kept; `harness.eventually` is unchanged.
- Forcing, test setup only (`late_poll`, `tests/postgres/w6_forced_waits.py`): each wait runs
  with a 5 s limit passed through its own `cap` (the ordinary cases keep 180 s), and its first
  poll begins inside that limit and reads the awaited success, already recorded, twice. First,
  through the harness proxy (`Harness.sql` takes an optional `port`; the statement then connects
  in plaintext, as the components do through the proxy), whose reply is held until 8 s: the wait
  must fail with its limit message well before 8 s, which only the remaining-time timeout does.
  Then the reply comes at once but the poll returns at 6 s (the wait's statements only): the wait
  must refuse it, which only the re-check does, and must have given that poll no more than the time
  left as its psql timeout. The gate, the held connection and its server
  session are gone before the case goes on. `w6_window_wait_late_poll` awaits a delete's success
  on its own provider account, retired afterwards as in D-75; `w7_lossy_late_poll` runs
  `w7_lossy` and then the same second-pass wait again. A wait that returns fails the case with
  "the wait accepted a success its poll returned after the 5 s limit".
- Runs, 2026-12-01, each the packet driver in its own capped unit at port base 25500 running
  `python3 tests/postgres/harness.py --phase w6|w7 --case CASE --seed 20261124` one case at a time:
  - Base `52f5a26` plus only the forcing hook and the two cases (`--expect failing`): driver exit
    0 in 95.3 s; both forced cases exited 1 with that message, the held poll returning the success
    at 8.0 s (15.7 s and 42.0 s per case, harness setup included).
  - This change with the re-check removed: both forced cases exited 1 with that message at the
    second forcing (the poll returned at 6.0 s and was accepted). With the remaining-time timeout
    replaced by the old fixed 12 s: both exited 1 with "the limit did not end the held poll" (the
    wait took 8.0 s). With each poll given one second more than the time left: both exited 1 with
    "a poll was given more than the time left to the limit".
  - This change (passing mode): driver exit 0 in 276.6 s. The forced cases exited 0 (18.2 s and
    46.5 s): each wait failed with its limit message at 5.06 s and 5.00 s when the timeout ended the
    held poll, and at 6.00 s when the late poll returned. `w6_episode_order`,
    `w6_episode_order_wide_window`, `w7_lossy` and `w7_lossy_widened` exited 0 (16.7 s, 45.1 s,
    34.4 s and 67.3 s), their waits accepting successes seen at 1.1 s, 30.1 s, 10.6 s and 41.9 s.
  - The tested test files are those of this commit. Raw records are kept outside the repository,
    in the packet's development-run folders `dev/10-hook-failing`, `dev/5-no-recheck`,
    `dev/6-no-timeout`, `dev/9-plus-one` and `dev/11-candidate-passing`.
- Added suite time: about 18 s in the W6 phase and one exclusive W7 child of about 47 s (it runs
  alone, like `w7_lossy`), measured as focused runs with harness setup.

### D-78. The W6 incomplete-channel step requires its engine's search of the incomplete proof

**Measured 2026-12-01 (pvr-4fyf).** In `w6_channels` the step after the two-channel check posts a
proof whose `alternate` channel is incomplete, ages the operation's wait end by 61 s, starts an
engine, waits for the commitment to close and asserts the operation is unresolved. OPS-33 closes
the commitment once 60 s have passed since wait end, with no read
(`src/engine/reconciliation.rs:284-294`), while PRV-36 skips the read as long as the operation's age
is inside the account's effective window (`reconciliation.rs:509-512`; the window, line 265, is the
wider of the declared one and the longest recorded sample, and samples are append-only, STO-53).
So both assertions could pass with no search of the incomplete proof. This is test code only; no
pinned clause changes and nothing under `src/` does.

- The step reads the trace of the engine it started, in order, up to that engine's first
  `account_pass_complete` for the operation's account (the pass that closed the commitment, which
  traces its account passes only after its OPS-33 step), and requires a `resolution_search` of the
  operation whose evidence is not authoritative with no matches, with no refused read of its
  `orders` channel since the engine's previous search of it. Because that evidence names no channel
  (and a search that read none has the same shape), the alternate read must also show: the engine
  traced a refused read of the `alternate` channel since that previous search, or the provider
  simulator's journal holds a non-authoritative reply to a resolution search of the operation after
  the incomplete proof was posted and before the commitment's `closed_at` (under this proof only the
  `alternate` reply is non-authoritative; later passes search the operation again). That engine starts after the proof is posted and is the only one running
  then; searches by earlier engines are not read. Without one the step fails with "the commitment
  closed with no search of the incomplete-channel proof by the engine started for this step". It
  records the search it relied on (`w6_incomplete_channel_search`). The closed-commitment wait (the
  harness's 20 s `eventually`), the unresolved assertion and every other W6 assertion are kept; no
  wait was added, because the search precedes the close in the same pass.
- Nothing bounds the window, so the step now ages the wait end by the larger of 61 s and the
  account's current effective window plus 1 s (rounded up), read with the engine's own expression
  just before the engine starts. The engine computes the window once per pass, before that pass's
  searches, so a sample another operation records later in the pass cannot cause the skip. In the
  three full W6 phases recorded by the pvr-ytnq tests-back runs, the step's account (`sim-a`) had a
  widest sample of 5.5 s, 5.8 s and 5.0 s there, while `sim-b` reached 121 to 134 s later in the
  same phases.
- Forcing, test setup only: `wider_window` (`tests/postgres/w6.py`) records, after the step has
  aged the wait end and before its engine starts, one sample 60 s longer than the operation's age,
  and the forcing ends the scenario after the step. `w6_channels_unsearched_close`
  (`tests/postgres/w6_forced_waits.py`) runs it on its own provider account, retired afterwards as
  in D-75, with the account's one-channel descriptor written back. It checks that the step's engine
  traced no search of the operation and the commitment closed, then requires the step's failure
  with its message. The operation stays unresolved with its commitment closed on the retired
  account, where no pending read, OPS-33 step or account pass reaches it.
- Runs, 2026-12-01, each the packet driver in its own capped unit at port base 25500 running
  `python3 tests/postgres/harness.py --phase w6 --case CASE --seed 20261124` one case at a time,
  with Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1 and cargo 1.97.0:
  - Base `723ce04` plus only the forcing hook and the forced case (`--expect failing`): driver exit
    0 in 90.8 s; the forced case exited 1 with "the incomplete-channel step passed with no search
    of the incomplete proof by its engine" (19.2 s), its record showing no search of the operation
    by the step's engine and the commitment closed.
  - This change (passing mode): driver exit 0 in 167.6 s. `w6_channels_unsearched_close` exited 0
    (13.5 s), the step having failed with its message with no search traced; `w6_channels`,
    `w6_channels_skipped_passes` and `w6_channels_aged_wait_end` exited 0 (17.3 s, 52.6 s and
    37.2 s), each step relying on an incomplete search (not authoritative, no matches) at an age of
    61 s, with the simulator's non-authoritative reply for the operation after the proof and before
    the close.
  - This change with a 90 s sample recorded on the account before the step reads the window
    (development copy only): the same four cases exited 0, the steps ageing the wait end by 91 and
    92 s and the three plain ones relying on an incomplete search.
  - The tested test files are those of this commit. Raw records are kept outside the repository,
    in the packet's development-run folders `dev/12-hook-failing`, `dev/13-candidate-passing` and
    `dev/11-wide-before`.
- Added suite time: one W6 case of about 11-19 s as a focused run with harness setup. It does not wait
  out the 60 s negative window: like the ordinary step, it ages the wait end.

### D-79. Operator tokens may come from a credential file, and the shipped API unit delivers them so

**Owner decision 2026-12-02 (pvr-vu57), implementation choices local.** Asked whether the move of
the pin and the code change should be one packet, the owner answered "Q12: A, with the mechanical
re-pin as its own commit inside the same PR". The pin moved to `9481150`, where
[API-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L135)
lets an operator token come "through the environment or as a credential file that the deployment's
supervisor delivers to the process without parsing its content, and in either case named — not
valued — by the configuration", says "Each token MUST come from exactly one source: a name present in
both MUST fail startup", and applies the floor and the duplicate check "whichever source each came
from". The reason, measured on a systemd 262 user manager before the amendment: systemd parses the
API's environment file before provisiond starts and repeats a refused line in its journal, token
included, for a value that is not valid UTF-8 and for an assignment whose name is not valid. This
supersedes D-73's last bullet: one fixed unit line can carry operator-chosen names.

- **Unit.** `deploy/systemd/provisiond-api@.service` adds
  `LoadCredential=operator-tokens:%h/.config/provisiond/%i-api-operator-tokens/`. With a directory,
  systemd delivers each file in it as the credential `operator-tokens_<file name>`, unparsed; the
  file name is the entry's `token_env`. A missing directory fails the start with
  `status=243/CREDENTIALS`, so `docs/release.md` has the operator create it, empty when the listener
  is off. The environment-file comment no longer says the unit holds no credentials.
- **Source.** For each authority entry, `operator::token` reads
  `$CREDENTIALS_DIRECTORY/operator-tokens_<token_env>` when it exists, else the environment setting,
  as D-73 does for the database address. A name present in both refuses startup before the file's
  content is judged, also when the file cannot be read or the environment value is not text (the
  amended text; the drafting notes' outline judged the file first). With no credentials directory,
  or no such file, the environment is read as before.
- **Floor and duplicates.** The 24-byte floor applies to the token as used, after the newline rule.
  The duplicate check compares digests across every entry, whichever source each came from; the
  refusal names both settings, and one setting named by two entries has its own message.
- **Newline.** One trailing `\n` in a file is not part of the token (D-73's rule for the address; an
  editor adds the newline). The HTTP parser trims white space from the end of a header value
  (`http::read`), so a file token that still ends with white space, a second newline or a `\r`
  included, could never authenticate: it refuses startup by name instead. White space at the start
  survives after `Bearer ` and stays part of the token. An environment value is used as it
  is, as before, so a deployment that starts today still starts.
- **Unnamed token file.** A credential `operator-tokens_<name>` whose name is not the setting name of
  an entry refuses startup, naming the file, so a misspelt file name is not left silently unused.
  Other credentials, such as `database-url`, are not judged. Nothing is read when the operator
  listener is off.
- **Name before path.** `token_env` becomes part of a path only when it is a setting name (ASCII
  letters, digits and `_`, not starting with a digit), which rules out `/`, `.` and `..`. Any other
  name cannot name a credential file and is read from the environment as before, with or without a
  credentials directory, so such a deployment keeps working; a token file under such a name is
  never read and is refused as unnamed.
- **File cases.** An empty file fails the floor. A file that is not valid UTF-8 is refused as "not
  valid UTF-8 text" and never decoded lossily, because the token arrives in an HTTP header (D-73's
  choice for the address). An unreadable file is refused with the error kind only. A token in
  neither source is refused as `missing operator token <name>` (it was the unnamed
  `environment variable not found`).
- **Messages (SEC-3).** Each names the setting and, for a file, the credential, never any part of a
  token: `credential operator-tokens_<name> (<name>) is not valid UTF-8 text`, `... cannot be read:
  <kind>`, `... ends with white space, which no request can carry`, `credential <file>
  matches no operator authority entry's setting name; ...`, `<name> is set in the environment and as
  credential operator-tokens_<name>; remove it from the environment file`, `operator token <name> is
  shorter than 24 bytes`, `operator tokens <a> and
  <b> are the same token`, `operator token <name> is named by more than one authority entry`,
  `duplicate operator principal <principal>`, and the environment's unchanged `<name> is not valid
  UTF-8 text`. The token is dropped once hashed; only its digest is kept (SEC-2).
- **Unchanged.** Provider credentials stay environment-only (OVR-7, SEC-1). The authority file format,
  the operator listener and every earlier refusal are unchanged.
- **Release notes.** `docs/release.md` gives the token directory and the move of existing tokens:
  remove every token line from every environment file systemd parses for the API, malformed lines
  included, before the first start of the new release; search the journal for the two systemd
  messages and replace every token they exposed, restarting each API that started with it; mind
  journal retention and forwarding; remove old values from what a restart or rollback reads again.
- **Tests.** Ten unit tests in `api::operator::tests` (each source alone, a mixed start, a name in
  both, duplicates across and within sources, the floor from each source, the newline rule, bytes that
  are not text, the file and name cases, an unnamed token file), each refusal checked to hold no
  piece of an invented value, no U+FFFD and no escape; `shipped_api_unit_passes_operator_tokens_as_credentials`;
  and two arms of `w4_round2.startup` that start the real binary with a credentials directory and
  check its captured stdout and stderr for the invented words and the invalid bytes.
- **Runs, 2026-12-02,** on base `f49e5ef` plus this change before commit (the tested files are those
  of this change), Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo 1.97.0 and a
  systemd 262 user manager. systemd 260, the version the unit's profile names: not run.
  - `nix develop --command bash tools/check.sh` exited 0, on the move of the pin alone and on the
    whole change; `cargo test --locked --lib api::operator::tests` exited 0 (ten tests).
  - `python3 tests/postgres/harness.py --phase workflow --case w4_api_startup --seed 20261202`
    exited 0 in 67.5 s, and in 68.8 s and 52.2 s after the review's repairs; both credential arms
    recorded no exposed value. The same command on the base with only the new arms added exited 1
    at the arm's own assertion (`credential-not-text`): the base ignores the credential file and
    fails on the missing setting instead.
  - With each of six rules broken in turn (the both-sources check moved after the read, the value
    added to the not-text message, the newline rule removed, the white-space check, the unnamed-file
    check and the name check disabled), its unit test failed at its assertion.
  - Every existing case that starts the API with operator tokens: `--phase controls --case
    w6_controls` and `--case w7_controls` (`--jobs 2`) exited 0 in 127.3 s and 160.8 s after the
    repairs (131.2 s and 161.3 s before). `--phase w6` exited 0 in 822.6 s.
    `--phase w7` at the default six jobs exited 1 twice, in 359.6 s (`w7_interruptions`: "fault never
    activated: store COMMIT"; `w7_lossy_late_poll`: the recovery binary's whole pool checkout
    deadline elapsed) and in 453.3 s (17 cases, nearly all that same checkout deadline in the API,
    engine or recovery, with the machine's load average near 39 from unrelated jobs). Both first
    failures exited 0 as focused cases, and `--phase w7 --jobs 1` exited 0 in 550.5 s. No failure
    involved an operator token; the two default-jobs results are recorded as failed and
    inconclusive, not as passes.
  - The packet's live driver, which starts the shipped unit's copy as a user unit, exited 0 in
    failing mode on the base in 22.4 s (the made-up token was in the started unit's log), and in
    passing mode on this change in 147.7 s with all 62 checks held: tokens from files, from the
    environment and from both in one start authenticate; a name in both, a duplicate across sources,
    a short token and bytes that are not text each refuse the start by name; no form of any made-up
    token was in the started units' logs, their events or the run's files; nothing was left behind.
    A run stopped after 50 s cleaned up and failed its verdict; a run that was not its unit's main
    process started nothing, signalled nothing and failed.
  - Raw records are kept outside the repository, in the packet's run folders `f1` to `f6`, `c1`,
    `red1`, `mutations` to `mutations-3` and the driver folders `d9` to `d12`.
- Added iteration time: about one second (ten unit tests and one unit-file test in
  `tools/check.sh`); the `w4_round2.startup` arms run in the workflow phase, not in the iteration
  check, and add about 0.2 s there.

### D-80. A file token with a line break is refused, and only an absolute credentials directory counts

**Owner decision 2026-12-02 (pvr-yy3j, with pvr-qe54 folded in), implementation choices local.**
Two follow-ups of D-79's review. D-79's decisions stand; this record says what changed in the code.

- **A line break in a file token (pvr-yy3j).** After the one-trailing-newline rule and the
  white-space check, `operator::token` refuses a file token that holds CR or LF anywhere, at its
  start or inside it, with `credential operator-tokens_<name> (<name>) holds a line break, which no
  request can carry`. That message names the setting and the credential, never any part of the
  token (SEC-3). The reason: a request carries the token in `Authorization: Bearer <token>`
  ([API-3](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L84)),
  `http::read` ends a header line at CR LF, and an HTTP field value may hold neither CR nor LF, so
  such a token loaded but its operator could never authenticate, and nothing said why. A file
  that ends in CR LF is refused by the white-space check as before, with the same message. White
  space at the start, a leading space included, stays part of the token.
  - D-79's "Newline" bullet names only trailing white space as refused, and its "Messages" list
    lacks this message. Both now hold with this refusal added.
  - Environment tokens are unchanged. [API-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L135)
    requires the one-source rule, the floor and the duplicate check from both sources, and nothing
    about line breaks. D-79 keeps an environment value as it is so that a deployment that starts
    today still starts.
- **An empty or relative `CREDENTIALS_DIRECTORY` (pvr-qe54).** `entry::credentials_directory` is
  now the one rule for both credential readers, `entry::database_url` and `Authority::load`. It
  returns the directory only when the value is an absolute path. An empty or relative value is
  treated as unset, so the database address and every operator token are read from the
  environment as before. The check that refuses a token file no entry names runs only with that
  same directory.
  - Before, both readers joined their file name onto any value. An empty value made them read
    `./database-url` and `./operator-tokens_<name>` from the working directory. The unnamed-file
    check then listed an empty path, got "not found" and passed.
  - The choice: API-4 allows a credential file "that the deployment's supervisor delivers", and
    D-73 and D-79 read the credential "when it exists" and the environment otherwise. Neither text
    forces refusing the value or ignoring it, so this follows the bead's acceptance: treated as
    unset.
  - systemd only ever sets an absolute path, so the shipped units behave exactly as before.
  - D-79's "Source" bullet (and D-73's matching sentence) say the file under
    `$CREDENTIALS_DIRECTORY` is read "when it exists". That now holds only for an absolute value.
- **Tests.** Two tests in `api::operator::tests`:
  - `a_file_token_holding_a_line_break_is_refused`: a leading CR LF, an inner CR LF, a lone inner
    CR and a lone inner LF, plus a leading CR and a leading LF. Each is refused by that message,
    which holds no piece of the invented token. A trailing CR LF keeps its white-space refusal. A
    well-formed token and one with a leading space still load, and an environment token is used as
    it is.
  - `an_empty_or_relative_credentials_directory_is_unset`, in both `api::operator::tests` and
    `entry::tests`: the real `Authority::load` or `database_url` runs in a child process of the
    test binary (`entry::child`). The child's working directory holds a token file, a token file
    no entry names, or a `database-url`, at the top and under `credentials/`. The values tried are
    `""`, `credentials` and `./credentials`, each with and without the environment setting. The
    child must read the environment, or refuse the setting as missing. A control with an absolute
    directory must read its file.
  - The entry test also checks the rule on `""`, relative values, an unset value and an absolute
    path.
- **Runs, 2026-12-02,** on base `a403cf7` plus this change before commit (the tested files are
  those of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1,
  cargo 1.97.0 and a systemd 262 user manager.
  - `nix develop --command bash tools/check.sh` exited 0 in 39.8 s. Rerun after the last edit to
    `docs/release.md`, which `tests/entry_points.rs` reads, it exited 0 in 13.4 s with the build
    already done.
  - `cargo test --locked --lib api::operator::tests` exited 0 (twelve tests), and
    `cargo test --locked --lib entry::tests` exited 0 (three tests).
  - The base with only the three new tests added exited 101. Each test failed at its own
    assertion:
    - the line-break test: "startup must be refused", because the base loads a leading CR LF;
    - the operator test: the base read the working directory's token file and refused it as also
      set in the environment;
    - the entry test: the base read the working directory's `database-url` and refused it as also
      set in the environment.
  - `python3 tests/postgres/harness.py --phase workflow --case w4_api_startup --seed 20261202`
    exited 0 in 55.3 s.
  - The packet's live driver ran each mode against the shipped API unit's user-unit copy:
    - failing mode on the base exited 0 in 54.2 s (33.4 s on an earlier copy of the driver). The
      base started with a CR LF token file, and a request with that token was refused. With
      `CREDENTIALS_DIRECTORY` empty, the base read a token file in the unit's working directory
      and accepted its token.
    - passing mode on this change exited 0 in 264.6 s, with all 103 checks held:
      - a token file with CR LF before the token, or in the middle of it, refused the start by
        name;
      - with `CREDENTIALS_DIRECTORY` empty or relative and no environment token, the start was
        refused as `missing operator token TOKEN_A`;
      - a token file ending in a space and a newline was still refused by the white-space rule;
      - with it empty or relative and an environment token, only the environment token
        authenticated, and the working directory's tokens were refused;
      - with it empty or relative, a `database-url` in the working directory was not read, and the
        API started with the environment's address;
      - every step of D-79's passing journey still held;
      - no form of any made-up value was in the started units' logs or the run's files;
      - nothing was left behind.
    - The driver's added unit template differs from the shipped unit only by dropping its
      `LoadCredential=` lines and setting `WorkingDirectory=`.
    - The recorded runs. The driver is not a file of this repository. Each run was its own capped
      user unit of the service manager (systemd 262), whose command was
      `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode and
      `python3 -I <driver> <candidate checkout> <out>` in passing mode. In those commands:
      - `<driver>` is the packet's driver, sha256
        `063bc77d3d582942371581461f78e3557932ecdf4c797c3bfa220d16bd072010`;
      - `<base checkout>` is a clean checkout of `a403cf7`;
      - `<candidate checkout>` is a clean checkout of `5577a05`, the commit that holds this change;
      - `<out>` is a new run folder, where the run writes `summary.json`.

      The runs:
      - `b1`: failing mode on `a403cf7`, started 2026-12-02T17:27:54Z. Unit exit 0, verdict pass,
        4 checks, 28.5 s.
      - `a1`: passing mode on `5577a05`, started 2026-12-02T17:28:26Z, the first and only recorded
        run. Unit exit 0, verdict pass, 103 checks, 243.5 s.

      Their raw records, the summaries included, are kept outside the repository, like the other raw
      logs, in the packet's run folders `b1` and `a1`.
  - Raw records are kept outside the repository, in the packet's run folders `u1-operator`,
    `u1-entry`, `c2-check`, `c3-check`, `red1`, `f1` and the driver folders `d1` to `d4`.
- Added iteration time: under one second. The three new unit tests run in `tools/check.sh`, and
  each child process finishes in milliseconds. No harness case was added.

### D-81. The attachment-conflict refusal carries the listed reason state

**Project decision 2026-12-02 (pvr-ogl2).** The question was whether the 409 reason of this
refusal is fixed in the code, by returning a reason the specification already lists, or by
amending the specification's list. The recorded answer: "Q20 = A. Return the listed generic reason
state for this 409 and update the one test; no spec change." The pin and the specification are
unchanged.

- **What changed.** When an operation's outcome names a provider machine whose external id is
  already attached to another create, `Transaction::land_create` (`src/store/business.rs`) refuses
  with `conflict` and `details` `{"reason":"state"}`. Before, the reason was
  `external_id_attached`, which the `conflict` row of
  [WIR-9a](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L126)
  does not list; `"state"` is one of the values it lists. Nothing else about the refusal changed:
  - the kind stays `conflict`, the status 409 and `retryable` false;
  - no `details` key was added;
  - the message stays "external id is already attached to another operation", which holds no
    credential, key, signed URL or provider response
    ([API-25](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L1253));
  - the guard is unchanged: no fee or unit debit, no partial attachment, and the first create
    keeps its machine.
- **Where it reaches a caller.** The operator route `POST /v1/operations/{id}/actions/resolve`
  propagates the store's refusal as it is (`src/api/operator.rs`); only its comment changed. The
  engine's settlement path and automatic reconciliation (`src/store/reconciliation.rs`) call the
  same `land_create`. No code reads this reason: the engine and the API tell store refusals apart
  by type and `kind` only, so no other code needed a change and no distinction had to be kept by
  other means. What pvr-0b0 describes on the engine paths is unchanged.
- **What a caller loses and keeps.** Software can no longer tell from `details` that the refusal
  was about an identity that belongs to another create; the reason is the same generic `state` as
  other state conflicts. It keeps the 409 `conflict`, `retryable` false, the plain message for a
  person, and an unchanged state: reading both operations shows the first one attached to the
  machine and the second still unresolved, and no ledger entry was added. A repeat of the same call
  gets the same refusal.
- **Records of their day.** D-70's sentence that the operator receives reason
  `external_id_attached` was true when written and is replaced by this record. The committed
  evidence under `evidence/w8/` that holds the old value is a record of its runs and is unchanged.
  In the conformance map, the LDG-32/OPS-27 row keeps that evidence and points to a separate
  WIR-9a row, `implemented`, which names the focused run `f1` as the one that shows `state`.
- **Test.** `tests/postgres/w6_continuation.py`, case `w6_attachment_conflict`: each refused
  attempt, in the same-tenant and the other-tenant scope, must be 409 with kind `conflict` and
  `details` exactly `{"reason":"state"}`; it still requires unchanged state, no new debit and no
  stored receipt. Its `w8_operator_attachment_conflict_observed` event records the wire value
  `state`. No other harness case reaches this refusal. The two other cases that make an operator
  observed resolution name the operation's own machine: `w6_operator` (`tests/postgres/w6.py`)
  expects 200, and its repeat with a new key gets the route's own `conflict` `state` refusal
  ("request conflicts with stored state") because the operation is already resolved; the W7 case
  (`tests/postgres/w7.py`) expects 200.
- **Runs, 2026-12-02,** on base `ee11ca2` plus this change before commit (the tested files are
  those of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1,
  cargo 1.97.0 and a systemd 262 user manager.
  - `nix develop --command bash tools/check.sh` exited 0 in 35.0 s on the code and test change
    (`c1-check`), and exited 0 again in 13.1 s, with the build already done, on the whole change
    with these records (`c5-check`). It reads neither `docs/decisions.md` nor
    `docs/conformance-map.md`.
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base checkout>`, exited 0
    in 0.1 s. It checks `spec-lock.json` and the pin constants against the pin, that every pinned
    citation in `docs/conformance-map.md` and `docs/decisions.md` lands on an existing line, that
    WIR-9a's `conflict` row lists `state` and not `external_id_attached`, and that no file under
    `src/` or `tests/postgres/` holds the old value. `python3 -m py_compile` on the changed harness file
    exited 0.
  - `cargo test --locked --lib api::operator::tests` exited 0 (twelve tests), and
    `cargo test --locked --lib store::` exited 0 (four tests; `src/store/business.rs` has none).
    `cargo build --bins --locked` exited 0.
  - `python3 tests/postgres/harness.py --phase w6 --case w6_attachment_conflict --seed 20261202`,
    in its own capped user unit with port base 25500, exited 0 in 49.2 s: both scopes, two
    attempts each, reason `state`.
  - The same command on the base with only the test change applied exited 1 in 48.9 s, at the
    changed assertion: the reply was 409 `conflict` with reason `external_id_attached`.
  - The live driver checks the operator's journey over HTTP, reading the listed reasons from
    WIR-9a's `conflict` row at the pin. The driver is not a file of this repository. Each run is its
    own capped user unit of the service manager, whose command is
    `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode and
    `python3 -I <driver> <candidate checkout> <out>` in passing mode, where `<driver>` is the
    packet's driver and `<out>` a new run folder that receives `summary.json`. In passing mode the
    driver also requires the attachment message and `retryable` false, because the route's own
    `conflict` `state` refusal differs from this one only in its message. Development runs on this
    change before commit, with driver sha256
    `a6efb331261e9720a2a3122b2a3888f4848c7d19e60fcc55bdc923c0c3cd7d74`:
    - failing mode on the base: verdict pass, 5 checks, 10.6 s (`d10`);
    - passing mode on this change: verdict pass, 9 checks, 11.4 s (`d11`);
    - passing mode on the base: verdict fail, 9 checks with one failed, the reason check, 10.6 s
      (`d12`), which shows the check can fail;
    - passing mode stopped 8 s in, during the harness's own cleanup: verdict fail on the stop
      signal and the interrupted cleanup, and no process, listener or file of the run left behind
      (`d13`, 10.1 s). An earlier copy of the driver stopped the same way mid-journey also failed
      and left nothing (`d9`).
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing
    mode on a clean checkout of the commit that holds this change). They are made after this record
    was written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `c1-check`, `c5-check`, `p6-pincheck`, `y3-pycompile`, `k1-build`,
    `u1-operator`, `u1-store`, `f1`, `red1`, the driver folders `d10` to `d13` (earlier development
    runs `d1` to `d9` used earlier copies of the driver), and `b1` and `a1`.
- Added iteration time: none measurable. No case or test was added; the changed assertion compares
  values the existing case already reads.

### D-82. Three replies say what the wire contract requires

**Project decision 2026-12-03 (pvr-2ha, pvr-a7dp, pvr-kryj).** The question was whether to start the
fixes with one small packet for the three self-contained reply defects. The recorded answer: "one
bounded packet for pvr-2ha, pvr-a7dp and pvr-kryj", on the conditions that "the live test stays
strictly local or simulator-only, with zero spend, no real provider account and no deploy", and "If
the exact reply field or the runway-date formula for any of the three turns out under-specified,
split that one out and ask rather than guess." None was split: for each, the pinned text fixes the
field, the value or the formula. The pin and the specification are unchanged; no migration.

- **pvr-2ha, the signup reply.** The `store_both_secrets` disclosure of `POST /v1/enrol`
  (`State::handle`, `src/api/mod.rs`) said "Revocation is outside this prototype.", while
  `POST /v1/recovery/revoke` is implemented
  ([API-56](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L587)).
  [API-37](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L547)
  says the instruction "MUST be stated correctly at issuance", and
  [API-55](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L564)
  what it must say. Its text is now the text of
  [WIR-12](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L450)'s
  fixture for that code, word for word: "These are shown once. Store the recovery credential where
  your everyday agent cannot reach it; it is the only thing that can revoke a stolen token." The
  codes, their order, the other two disclosures and the rest of the reply are unchanged. Those two
  texts were read against what this service does and neither is false here: re-attribution of a
  below-minimum credit is not supported (`docs/scope.md`) and the `signup_expiry` text says so.
- **pvr-a7dp, the expired operator replay.** An operator who replays
  `POST /v1/episodes/{id}/actions/retry` or `keep` under the same key after that receipt's
  `expires_at` got 410 `gone` with empty `details` (`src/api/operator.rs`).
  [WIR-9a](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L126)'s
  `gone` row (line 140 at the pin) requires `retained_until`, and
  [DOM-21](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/01-domain-model.md#L645)
  says the safe reaction is to read machines and balance. The refusal now carries
  `{"retained_until": ...}` set to that receipt's own `expires_at`, the horizon the refusal tests,
  rendered by `provisiond.wire_time` as the customer receipt path and the operation branch do.
  Status 410, kind `gone`, `retryable` false, the message and the precedence of the fingerprint
  mismatch (checked first) are unchanged. **Which callers reach this line:** only the episode
  verbs `retry` and `keep`. An operation `resolve` replay takes the operation branch above it,
  which already renders `retained_until` from the operation's retained history, so no other entity
  needed the key.
- **pvr-kryj, the runway date.** `earliest_runway_until` (`BALANCE_TOTALS`, `src/api/mod.rs`) took
  the minimum only over machines in `running`, `stopped` or `cancellation_scheduled`.
  [WIR-16](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L625)
  says the minimum non-null `runway_until` over all non-deleted billable machines;
  [LDG-37](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L512)
  names `stopped` and `cancellation_scheduled` billable, and
  [LDG-74](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L537)
  says a `failed` machine does not stop the meter. The set is now `running`, `stopped`,
  `cancellation_scheduled` and `failed`. Deleted machines stay out, a null date is still ignored
  and the result is still `null` when there is none; no other state's treatment changed. The
  `commitments` listing and the three totals are unchanged (pvr-7gf4 stays open). This prototype
  has no recurring meter (`docs/scope.md`), but its exit settlement (`exit_increment`,
  `src/store/deletion.rs`) bills the elapsed time without reading the state, so a machine left in
  `unknown` by an operator `observed` resolution, or in another state the provider reports, holds
  a runway date and is billed at exit while this view leaves its date out. Which of those states
  are billable is LDG-37's item for the deployment to define; it is recorded for a decision and
  left unchanged here.
- **Tests,** one focused assertion per defect, each in the nearest existing case:
  - `tests/postgres/w7.py`, case `w7_credentials`: the signup reply's first disclosure equals
    `store_both_secrets` with the fixture's text; the case then revokes with the recovery
    credential.
  - `tests/postgres/w6.py`, case `w6_episodes` (the same function also runs in `w6_r8`): the two
    receipts' `expires_at` are moved one and two minutes into the past (so they differ), and the
    replay of `retry` and of
    `keep` under its key is 410 `gone` with `details` exactly `{"retained_until": ...}` equal to
    that `expires_at`; the case's existing check that commitments and ledger are unchanged follows.
  - `tests/postgres/w4_regressions.py`, case `w4_balance_snapshot`: after the create succeeds,
    two rows copied from the created machine (new id and external id) are added, one `failed` an
    hour earlier and one `deleted` two hours earlier; the balance's `earliest_runway_until` must
    equal the failed machine's view's `runway_until`.
- **Runs, 2026-12-03,** on base `cb21e3b` plus this change before commit (the tested files are
  those of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1,
  cargo 1.97.0 and a systemd 262 user manager.
  - `nix develop --command bash tools/check.sh` exited 0 in 42.4 s on the code and test change
    (`c1-check`), and exited 0 again, with the build already done, on the whole change with these
    records (`c5-check`, its time in the packet's records). It reads neither `docs/decisions.md`
    nor `docs/conformance-map.md`.
  - `cargo test --locked --lib api::` exited 0 in 6.0 s (twelve tests, all in
    `api::operator::tests`; `src/api/mod.rs` has none). `cargo build --bins --locked` exited 0 in
    7.0 s. `python3 -m py_compile` on the three changed harness files exited 0 (`y5-pycompile`).
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base checkout>`, exited 0.
    It checks `spec-lock.json` and the pin constants against the pin, that every pinned citation in
    `docs/conformance-map.md` and `docs/decisions.md` lands on an existing line, that the enrolment
    reply and the W7 assertion carry WIR-12's fixture text read from the pin and no file under
    `src/` or `tests/postgres/` holds the old sentence, that WIR-9a's `gone` row names
    `retained_until` and the operator replay sets it, and that `BALANCE_TOTALS`'s state set is
    exactly the four states above.
  - The focused cases, each `python3 tests/postgres/harness.py --phase <phase> --case <case>
    --seed 20261202` in a capped user unit with port base 25500, on this change: `w4_balance_snapshot`
    exited 0 in 116.7 s, `w7_credentials` exited 0 in 99.7 s (run `f2`); `w6_episodes` exited 0 in
    119.5 s and `w6_r8` exited 0 in 120.4 s (run `f4`, the current test copy; earlier copies, one
    whose two receipts could share a horizon and one that asserted each verb in turn, passed both
    in `f2` and `f3`).
  - The same commands on the base with only the test changes applied each exited 1 at the new
    assertion: `w4_balance_snapshot` in 100.6 s with `earliest_runway_until` the running machine's
    date, an hour after the failed machine's; `w7_credentials` in 86.0 s at the disclosure
    comparison (run `red1`); `w6_episodes` in 107.4 s with both the `retry` and the `keep`
    replay's `gone` holding empty `details` (run `red3`, the current test copy; `red1` and `red2`,
    with the earlier copies, stopped at `retry`).
  - The live driver checks the caller's journey over HTTP: the signup text against WIR-12's fixture
    read from the pinned specification, then a real revocation (the old token refused, the
    replacement reading the balance); the expired `retry` and `keep` replays; the balance with a
    failed and a deleted machine; and that the balance totals, the ledger, the machine states, the
    operations and the episode, each read completely, are the same before and after those replays
    and reads. It sets up
    the failed machine through the provider simulator's controls and the engine's account pass, and
    moves the two receipts' horizons and the deleted machine's stored date in the database the run
    started. The driver is not a file of this repository. Each run is its own capped user unit of
    the service manager, whose command is
    `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode and
    `python3 -I <driver> <candidate checkout> <out>` in passing mode, where `<driver>` is the
    packet's driver and `<out>` a new run folder that receives `summary.json`. A run removes the
    build output and harness bytecode it made in a checkout that had none (a path already there,
    a dangling link included, is left alone), and fails if any other new untracked or ignored file
    is left in the checkout, compared file by file; a build output directory the checkout already
    had is its build cache, which the run's build updates, and is left out of that comparison.
    Development runs on this change before commit, with driver sha256
    `bd28baa614d3d726e9220ee4ddfad766691f30120b54f6b7d202a00ee46079e4`:
    - failing mode on the base, from a checkout with no build output: verdict pass, 11 checks,
      101.5 s, and the checkout clean afterwards (`d20`);
    - passing mode on this change: verdict pass, 13 checks, 62.3 s (`d21`);
    - passing mode on the base: verdict fail, 13 checks with four failed (the signup text, both
      replays' `details`, the runway date), 82.5 s (`d22`), which shows the checks can fail;
    - passing mode on this change with a stray file created 20 s in inside the checkout's existing
      ignored bytecode directory: verdict fail on cleanup, the file named in `files_left`, 88.5 s
      (`d23`), which shows that check can fail;
    - failing mode on the base starting with a dangling link where the bytecode directory would be:
      verdict pass, 11 checks, 124.6 s, and the link still in place afterwards (`d24`);
    - passing mode on the base stopped 50 s in, during the harness's setup: verdict fail on the stop
      signal, and no process, listener or file of the run left behind, the checkout clean
      (`d25`, 53.8 s).
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing
    mode on a clean checkout of the commit that holds this change). They are made after this record
    was written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `c1-check`, `c5-check`, `p4-pincheck`, `y5-pycompile`, `k1-build`, `u1-api`, `f2`,
    `f4`, `red1`, `red3`, the driver folders `d20` to `d25` (earlier development runs `d1` to `d19`
    used earlier copies of the driver), and `b1` and `a1`.
- **Added iteration time.** The iteration check runs the W7 phase and the controls; of the three
  assertions only the one in `w7_credentials` is in it, a comparison of a value the case already
  reads: no measurable time. The W6 and W4 assertions are outside the iteration check; they add the
  two replays to `w6_episodes` and `w6_r8`, and one engine pass, two inserts and three reads to
  `w4_balance_snapshot`.

### D-83. Every changing customer request leaves one audit record

**Project decisions 2026-12-03 (pvr-jehj).** Where the record goes: "customer requests get the same
structured output line the operator routes already print", and it "must cover both succeeded and
refused changing customer requests, including" the overloaded create refusal and the solvency-halt
refusals, "with tokens and secrets redacted". Which requests: "follow the operator rule; identified
callers get one record whatever the outcome, signups get a record naming the created tenant with
identity empty, wrong or missing tokens keep only the generic access line", and "the scope document
should also name the edge case" of "a refused signup (no caller identity and no created tenant
yet), which stays on the generic access line like a wrong token". The work: "one packet for
pvr-jehj", "record written in the one shared customer-request path, live test local and
simulator-only with no spend and no deploy", and "make the shared hook handle the two special cases
cleanly without leaking secrets, signup (the tenant id exists only after the handler succeeds;
refused signups stay on the generic access line) and replays (reliably tagged replayed rather than
succeeded), each with a test." The pin and the specification are unchanged; no migration, no new
dependency.

- **The requirement.**
  [SEC-32](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L292)
  asks every mutating request for a record with the correlation id, tenant, authenticated identity,
  whether an admin override was used and to which tenant, operation id, operation kind, target
  machine and outcome;
  [SEC-33](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L296)
  a destination separate from the operation store;
  [SEC-34](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L299)
  that the operation log is not that record. Before this change only the operator routes printed
  one (`operator_decision`, `src/api/operator.rs`); a customer request left `http_business_begin`
  (tenant and key digest, admitted writes only) and the generic `http_response` line.
- **One emission point.** `connection` (`src/api/mod.rs`), which every customer request passes
  through and which prints `http_response`, makes a per-request context (`api::audit::Audit`) and
  prints its record, at most once, just before the access line; and, in the test-hook build only,
  in the arm that cancels a handler on a client disconnect, which prints no access line. No route
  prints it. The handler only fills the context: `State::handle` when the spending token
  identifies the caller, when a delete's machine is known to be the caller's, when a record under
  the request's key is found (in `State::receipt`, with a matching operation receipt's operation id,
  and under the tenant lock for a key a revocation used or a concurrent request stored), with the
  create's or delete's operation id before the COMMIT, "COMMIT handed to the store" once the store
  takes it, and the store's observed result after it; the signup branch after its COMMIT is
  acknowledged, with the tenant it created; `State::revoke` when the recovery credential identifies
  the caller, on a replay, and around its COMMIT. A route added later is printed by the same
  `connection` code once its caller is identified, even before it marks anything.
- **The event.** One JSON line on the API process's standard output, `{"event":"customer_audit",
  "correlation_id", "principal", "credential", "credential_generation", "tenant", "admin_override",
  "verb", "operation_id", "operation_kind", "machine_id", "outcome", "status", "error_kind"}`. Field
  names are the operator record's where the meaning is the same (`correlation_id`, `principal`,
  `tenant`, `admin_override`, `verb`, `operation_id`, `operation_kind`, `machine_id`, `outcome`,
  `error_kind`). `principal` is the tenant id of the identified caller, `credential` is `spending`
  or `recovery` and `credential_generation` the spending token's generation (`null` for the
  recovery credential); all three are `null` for a signup. `admin_override` is always `null`: the
  customer listener has no override. `verb` names the request: `signup`, `revoke`, `deposit`,
  `create`, `delete`, or `null` for any other method and path. `operation_kind` is `create` or
  `delete` for those verbs and `null` otherwise; `operation_id` is the operation a create or delete
  wrote or replayed, `null` when there is none; `machine_id` is a delete's machine once it is known
  to be the caller's, or the machine a replayed create's operation reached, `null` otherwise.
  `status` is the reply's status and `error_kind` its error kind (`null` on success). A field with
  nothing truthful to hold is `null`. **Telling the two records apart:** the event name,
  `customer_audit` against `operator_decision`; a customer
  record also carries `credential` and `status`, and only the customer listener prints it, while
  `operator_decision` lines come only from the operator listener, whose verbs are `resolve`, `keep`
  and `retry`.
- **Outcome words.** `accepted`: a create or delete whose COMMIT was acknowledged (the operation is
  queued). `succeeded`: any other write whose COMMIT was acknowledged (signup, deposit, revocation),
  also when a later read for the reply fails. `refused`: nothing was written: no COMMIT was handed
  to the store, or the store reports it was never dispatched or was rolled back or refused by the
  server (`CommitOutcome::NotDispatched` or `Rejected`). `replayed`: a record under the request's
  key already existed, so nothing new was written; the stored reply (`status` 200 or 202,
  `error_kind` `null`, even when the replayed operation view carries the operation's own error), a
  refusal as gone (`gone`), or a refusal as mismatched or belonging to a revocation (`conflict`); a
  matching create or delete replay names its operation, and the machine its operation row names
  (live, or retired after its retention), also when it is refused as gone. A create or delete
  recorded `refused` because the store proved its COMMIT wrote nothing names no operation. `uncertain`: the COMMIT was handed to the store and neither its
  acknowledgement nor a refusal that proves nothing was written was observed. `cancelled`: a handler
  cancelled before any COMMIT, reachable only through the test-hook build's cancellation control.
  A replay is never `succeeded` or `accepted`. `error_kind` is read from the reply only when its
  status is 400 or more.
- **Routes, read from the router (`State::handle`).** The customer methods that are not reads:
  `POST /v1/enrol/token` (an admission token; no tenant and no identity, so no record),
  `POST /v1/enrol` (signup), `POST /v1/recovery/revoke` (revocation), `POST /v1/deposits`,
  `POST /v1/machines` (create) and `POST /v1/machines/{id}/actions/delete`. The handler treats every
  method but GET as a changing request and refuses any other method or path an identified caller
  sends; that refusal is recorded with `verb` `null`. Operator paths on the customer listener are
  refused before authentication, and preflight `OPTIONS` never reaches the handler; neither has a
  record.
- **Who gets a record.** An identified caller gets exactly one, whatever the outcome: accepted or
  succeeded; refused (invalid request, conflict, not found, not activated, suspended, rate or ceiling
  refusals after identification, the solvency-halt refusals of deposit and create, the `overloaded`
  refusal when no write checkout is free, an internal failure before COMMIT); replayed; uncertain.
  A signup gets one naming the tenant the reply returns, with no identity, only when its handler
  succeeded. These keep only the generic access line: a wrong or missing token; a revocation whose
  recovery credential names no tenant; a refused signup (no caller identity and no created tenant
  yet), including one whose COMMIT was not acknowledged; the admission-token request; and a request
  refused before its token could be checked, for example `overloaded` at the read that checks it.
  `docs/scope.md` names these cases, the destination and the limit below.
- **Nothing secret.** The context holds identifiers and progress only; the record reads only the
  reply's status, error kind and, for a create or delete, its operation and machine ids. No spending
  token, recovery credential, admission token, raw idempotency key, request body, invoice or address
  ([SEC-3](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L34),
  [DOM-6](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/01-domain-model.md#L91)).
  Two queries change: the token check also returns the credential's generation, and the receipt
  lookup also returns a matching operation receipt's operation id and the machine its operation row
  names, live or retired. The record's `correlation_id` is the request's: since D-87 a caller's id
  that could be a secret is not adopted, and the request's generated id stands in its place.
- **Destination and its limit.** Standard output, which the shipped unit appends to its events file:
  outside the database, which is what SEC-33 names, but on the same host and owned by the service's
  account. The line is printed after the transaction ends, not in the same step as the change: a
  process that dies, or abandons requests at shutdown, between the change and the print loses the
  record while the change stands. To be settled before any real deployment (`docs/scope.md`).
- **Readings recorded, not guessed.** What "authenticated identity" is for a customer, `null` for
  the operation fields of requests that are not operations, the outcome words, and the
  unidentified-caller cases are recorded with the readings and minimal cases in the packet's
  findings file, kept outside the repository; the choices are the ones above.
- **Tests,** in the existing harness cases, each assertion on the request's own correlation id
  (exactly one access line and exactly one record, or none):
  - `src/api/audit.rs`: five unit tests (the verbs, the outcome table, the store's COMMIT results
    for a create, its operation id present and `null` when nothing was written, and a
    replay of a failed operation's view, no record for a read, an unidentified caller or a refused
    signup, and the record's fields).
  - `tests/postgres/w4_retention.py`, case `w4_retention`: once the settled create's operation is
    retired, its replay refused as gone is `replayed` with its operation and the machine its retired
    row keeps.
  - `tests/postgres/w7.py`, case `w7_credentials`: the signup's record (its tenant, no identity);
    an unknown admission token's refused signup, a wrong-token create and a spending token sent to
    the revocation route have none; the revocations in request order (refused invalid body,
    succeeded, replayed refusal, the two concurrent and the suspended tenant's succeeded, the one
    whose reply was lost succeeded, its replay replayed, then succeeded); the tenant's deposits
    (succeeded, a replay answered 200, a replay refused as gone after its receipt's `expires_at` is
    moved into the past in the run's database, a key a revocation used refused as mismatched: all
    three `replayed`); no correlation id with two records; no deposit invoice or address in a
    record; and none of the run's tokens, credentials, idempotency keys, its wrong bearer or its
    unknown admission token in any line any API process of the run printed, stdout and stderr.
  - `tests/postgres/w6.py`, case `w6_delete`: the create `accepted` with its operation id and no
    machine; the delete refused for its body (machine named), refused as not found (no machine);
    the delete `accepted`, its replay `replayed` naming the same operation, the second delete
    `accepted`; then, its receipt's horizon moved into the past in the run's database, the same
    replay refused as gone, `replayed` with its operation and machine.
  - `tests/postgres/workflow.py`, case `w4_overload`: the create and the deposit refused
    `overloaded` while the write checkout is held, each with its record; the create whose reply was
    lost after its COMMIT was sent `uncertain` with its operation id; the old-key create refused while
    the read checkout is held, before its token is checked, has none; its later answer `replayed`.
  - `tests/postgres/workflow.py`, case `w4_halt`: the deposit's and the create's solvency-halt
    refusals, each `refused` with `error_kind` `halted`; the case now funds a second tenant first.
- **Runs, 2026-12-03,** on base `40a2aac` plus this change before commit (the tested files are those
  of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo
  1.97.0 and a systemd 262 user manager.
  - `nix develop --command bash tools/check.sh` exited 0 in 36.2 s on the first copy of the code
    and test change (`c1-check`), and on this change (`c5-check`, 17.5 s). It reads neither
    `docs/decisions.md` nor `docs/conformance-map.md`.
  - `cargo test --locked --lib api::` exited 0 (seventeen tests: the five new `api::audit::tests` and
    the twelve `api::operator::tests`; `u4-api`). `cargo build --bins --locked` exited 0
    (`k4-build`). `python3 -m py_compile` on the four changed harness files exited 0
    (`y4-pycompile`).
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base checkout>`, exited 0.
    It checks `spec-lock.json` and the pin constants against the pin, that every pinned citation in
    `docs/conformance-map.md` and `docs/decisions.md` lands on an existing line, that SEC-32's line
    names the eight fields, that the record is printed only in `connection` and named only in
    `src/api/audit.rs`, that `src/api/operator.rs` is unchanged, and that this record names each
    changing customer route.
  - The focused cases, each `python3 tests/postgres/harness.py --phase <phase> --case <case> --seed
    20261203` in a capped user unit with port base 25500 and its harness root on the plain disk, on
    this change: `w7_credentials` exited 0 in 125.2 s, `w4_halt` in 85.0 s, `w4_overload` in
    107.7 s, `w6_delete` in 55.9 s and `w4_retention` in 111.2 s (run `f4`, while other work on the
    host kept its load between 13 and 37). Earlier copies of the change passed the first four in
    runs `f1` and `f2` (in `f1`, an earlier copy of the `w4_overload` assertion also matched the
    tenant's signup record and failed, a fault of the test, not of the service) and `f3` (54.8 s,
    52.9 s, 55.6 s and 53.7 s, at a load near 6).
  - The same commands on the base with only the test changes applied each exited 1 at a new
    assertion, with the request's one access line and no record (run `red1`): `w7_credentials` in
    53.1 s (no signup record), `w4_halt` in 58.5 s (the deposit's solvency-halt refusal),
    `w4_overload` in 63.7 s (the create refused `overloaded`), `w6_delete` in 52.4 s (the create).
    `w6_delete` with its current test on the first copy of the change, which did not name a gone
    replay's operation, exited 1 in 58.7 s at that assertion, `operation_id` `null` (run `red2`).
    `w4_retention` with its current test on the second copy, which read a replay's machine from the
    live view only, exited 1 in 148.5 s at the new assertion, `machine_id` `null` (run `red3`).
  - The live driver makes the customer's journey over HTTP against the checkout's own harness and
    reads the lines the API processes it started printed: a signup, a funding deposit settled through
    the rail simulator, a deposit, a create and its replay under the same key, the engine run to the
    machine, a delete and a revocation; then an invalid create, a wrong-token create and a signup
    with the spent admission token; then one operator call, an invalid resolution, whose
    `operator_decision` line must have the base's field set. In both modes it requires each reply's
    status and shape, the replay naming the same operation, the tenant's two operations and single
    115-sat credit, its ledger entries in order equal to the base's (each entry's kind, amount and
    references, the journey's ids named by their role), and its balance read equal to the base's
    reply and to its ledger. In failing mode no request has an audit line; in passing mode each
    identified request has exactly one, holding exactly the fourteen fields with the expected values
    and JSON types, the
    unidentified ones none, no correlation id has two, and none of the run's secrets appears in any
    line an API process printed. The driver is not a file of this repository. Each run is its own
    capped user unit of the service manager, whose command is
    `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode and
    `python3 -I <driver> <candidate checkout> <out>` in passing mode, where `<driver>` is the
    packet's driver and `<out>` a new run folder that receives `summary.json`; one deadline of
    1200 s bounds the run, and its cleanup runs also on a timeout or a stop. Development runs on this
    change before commit, with the current driver:
    - failing mode on the base, from a checkout with no build output: verdict pass, 24 checks,
      76.4 s, the checkout clean afterwards (`d13`);
    - passing mode on this change: verdict pass, 27 checks, 67.8 s (`d14`);
    - passing mode on the base: verdict fail, 27 checks with ten failed (every expected record
      missing), 93.9 s (`d15`), which shows the checks can fail;
    - passing mode on this change stopped 32 s in: verdict fail on the stop signal, and no process,
      listener or file of the run left behind (`d16`, 33.9 s).
    Earlier copies of the driver gave the same verdicts on earlier copies of the change (`d1` to
    `d12`; `d5` to `d8` in 67.2 s, 50.8 s, 59.8 s and 37.3 s at a lower host load).
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing
    mode on a clean checkout of the commit that holds this change). They are made after this record
    was written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `c1-check`, `c5-check`, `p7-pincheck`, `y4-pycompile`, `k4-build`, `u4-api`, `f1`
    to `f4`, `red1` to `red3`, the driver folders `d1` to `d16`, and `b1` and `a1`.
- **Added iteration time.** The iteration check runs the W7 phase and the controls; of the four
  cases only `w7_credentials` is in it. Its additions are three requests, one SQL update and scans of
  the run's own API output, which ran in 54.8 s in all at a load near 6 (run `f3`); their share was
  not measured separately and is estimated at under a second, within the case's run-to-run spread.
  `w4_halt` (one more funded tenant and one create), `w4_overload` and `w6_delete` (reads of the API
  output only) are outside the iteration check, and so is `w4_retention` (one more replay).

### D-84. An ordinary successful delete stores and returns `{}`

**Project decisions 2026-12-03 (pvr-t5jj).** The shape: "Change the code so an ordinary successful
delete stores and returns {}, update the test that records {"gone": true}, leave the "no change was
needed" result untouched, and put the clause disagreement on the spec-notes list." And: "besides
confirming no internal caller reads gone from the stored operation result (as opposed to the
provider reply), make sure deserializers and replay paths still accept any existing {"gone": true}
rows if an older database is ever read." The work: "The delete-result fix (pvr-t5jj) runs as its own
small packet right after the audit packet merges, under the same conditions: local and
simulator-only, no spend, no deploy, and an under-specified point means ask." The pin and the
specification are unchanged; no migration, no backfill, no new dependency.

- **The clause.**
  [WIR-10b](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L305)
  gives a succeeded operation's `result` per kind, and for `delete_machine` it is `{}` (line 326 at
  the pin). The gone path (`Transaction::settle_delete_gone`, `src/store/deletion.rs`) settled the
  delete `succeeded` with the stored result `{"gone": true}`, and the operation view
  (`provisiond.operation_views`, `migrations/0002-local-service.sql`, unchanged by
  `migrations/0004-recovery.sql` for this kind) passes a delete's stored result through, so the
  customer's detail and listing, the replay under the same key and the operator's detail all showed
  `{"gone": true}`.
- **What changed.** That one stored value: `settle_delete_gone` now settles with `{}`. No view,
  serializer or reader rewrites a value. The provider's gone reply still decides the outcome
  (`run_delete`, `src/engine/deletion.rs`); it is no longer repeated in the stored result.
- **Unchanged: the no-mutation result.**
  [OPS-41](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/03-operation-lifecycle.md#L1012)'s
  first step asks for "a result recording that no mutation was required" (line 1123 at the pin), and
  the code stores `{"no_mutation_required": true}` for those cases in its three places
  (`delete_decision`). Read strictly, WIR-10b would make that `{}` too; that is the clause
  disagreement the decisions above put on the spec-notes list, and this change leaves the value, its
  assertion in `w7.py` and its writers as they were.
- **No stored-result reader of `gone`.** Every read of a `gone` field or name in `src/`, in the SQL
  of `migrations/` and in the test tooling the product depends on (the provider simulator, the
  harness proxy, the harness clients), at this change:
  - the provider's reply: `src/provider.rs:152-153` (the `/delete` reply's `gone`, reported as
    `{"gone":true,"confirmed":true,"accepted":true}`); `src/engine/deletion.rs:111` (`result["gone"]`
    of that reply, which yields `Outcome::DeleteGone`); `src/engine.rs:1267`
    (`test_simulator_stop_cost`, built only with `store-test-hooks`, the reply of its own `/delete`
    call); `src/engine/reconciliation.rs:427,435` (a `gone` flag from a provider `/get` read that
    finds the resource absent); `tests/postgres/simulator.py:361,367-368` (the simulator writes the
    reply `{"gone": true}` and records `gone` in its own event);
  - the stored result: none. The one writer of `{"gone": true}` was
    `src/store/deletion.rs` (`settle_delete_gone`), which now writes `{}`. The only other code that
    touches a stored `result` as a whole is `settle_inner`'s guard (`src/store/business.rs:400`,
    `result IS NOT DISTINCT FROM $4`), which compares the stored value with the one the same settle
    call writes, reads no field, and is reached only for a re-settle under the same claim number; a
    claim is taken only from `queued` (`src/store/business.rs:340`), so a row a different build
    settled is never settled again. The views (`migrations/0002-local-service.sql:54`) pass the
    stored result through for every kind but a succeeded create;
  - something else: `src/store/deletion.rs:53-54` (the machine row's state `deleted`, OPS-41 step
    1); the names `settle_delete_gone` and `record_gone` (`src/store/deletion.rs:188,213,240`,
    `src/store/reconciliation.rs:79`, `src/engine.rs:1191`, `src/engine/reconciliation.rs:435`); the
    `gone` error kind of a receipt or operation past its retention (`src/api/mod.rs:56,396`,
    `src/api/operator.rs:535`, `src/wire.rs:47`); the episode close reason `resource_gone`
    (`migrations/0003-reconciliation.sql:74`, `src/store/deletion.rs:252`); the simulator's fault
    mode `delete_gone_stale` (`tests/postgres/simulator.py:331,363`); and comments
    (`src/store/deletion.rs:1,199,239`, `src/api/mod.rs:374,383`, `src/api/audit.rs:23`,
    `src/api/operator.rs:532`, `tests/postgres/proxy.py:74,163`, `tests/postgres/client.rs:302`).
- **Rows stored before this change.** A database may hold succeeded delete operations whose stored
  result is `{"gone": true}`. They are not rewritten (no migration, no backfill) and keep the result
  they were stored with: their detail, listing row, replay under the same key and operator detail
  answer with `{"gone": true}`, because the views pass the stored value through and no reader parses
  it (the API returns the view's JSON as it is). That is acceptable today: no deployment of this
  service exists, so no such row exists outside test databases, and
  [WIR-2](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L28)
  has clients ignore unknown response fields. A replay under the same key returns the existing
  operation
  ([API-11](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L1008),
  [WIR-27](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L856)),
  so it shows whatever that row holds.
- **Tests,** all in the existing case `w6_delete` (`caller_delete`, `tests/postgres/w6.py`), with no
  new case, scenario file or engine start:
  - the succeeded delete's result is exactly `{}` in the customer's detail and listing row, in the
    replay under the same key and in the operator's detail, each naming the operation as
    `succeeded`, and its stored result is `{}`;
  - the already-gone delete keeps its assertions (no write marker, no provider mutation) and its
    stored result is `{"no_mutation_required": true}`;
  - a row stored before this change: the succeeded delete's stored result is set to
    `{"gone": true}` by SQL (as the harness writes fixture rows), and the same four reads answer for
    it, `succeeded`, with `{"gone": true}`.
  The frozen W7 baseline under `tests/postgres/fixtures/w7/` is an earlier build's source that W7's
  candidate checks compile on their own; it is not this build and is unchanged, as are the evidence
  files under `evidence/`.
- **Runs, 2026-12-03,** on base `9fb6018` plus this change before commit (the tested files are
  those of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1,
  cargo 1.97.0 and a systemd 262 user manager.
  - `nix develop --command bash tools/check.sh` exited 0 in 28.3 s on the code and test change
    (`c1-check`), and exited 0 again on the whole change with these records (`c3-check`; also
    `c2-check` on an earlier copy of the records).
  - `cargo test --locked --lib store::` exited 0 in 6.0 s (four tests, in `store::component` and
    `store::transport`; `src/store/deletion.rs` has none) (`u1-store`). `cargo build --bins --locked`
    exited 0 in 15.1 s (`k1-build`). `python3 -m py_compile tests/postgres/w6.py` exited 0
    (`y2-pycompile`).
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base checkout>`, exited 0
    (`p3-pincheck`). It checks `spec-lock.json` and the pin constants against the pin, that every
    pinned citation in `docs/conformance-map.md` and `docs/decisions.md` lands on an existing line, that
    WIR-10b's line at the pin gives `delete_machine` `{}` and OPS-41's first step asks for a
    no-mutation result, that the gone success settles with `{}` and the no-mutation result is
    stored in exactly its three places, and that nothing changed under `migrations/`, `evidence/`,
    `tests/postgres/fixtures/`, the pin or the cargo files.
  - The focused case, `python3 tests/postgres/harness.py --phase w6 --case w6_delete --seed
    20261203` in a capped user unit with port base 25500, exited 0 in 54.1 s on this change (run
    `f2`).
  - The same command on the base with only the test change applied exited 1 in 89.5 s at the new
    assertion on the four reads, each showing `"result": {"gone": true}` (run `red1`).
  - The live driver makes the customer's journey over HTTP against the checkout's own harness: a
    signup, a deposit settled through the rail simulator to activation, a create run to its
    machine, a delete run to its end, then the customer's detail and listing row of the delete, its
    replay under the same key and the operator's detail; then a second delete of the same machine
    under a new key, run to its end and read the same way. In failing mode it requires the first
    delete's result to be `{"gone": true}` in those four reads; in passing mode it requires `{}`
    exactly in all four, the second delete's result to be the base's
    (`{"no_mutation_required": true}`) in all four, and no `gone` field inside any `result` of any
    reply (scanned last, over every reply of the journey). In both modes it requires each reply's
    status (every request of the journey is recorded), every read of either delete with `result`
    set aside to equal the base's field by field (per-run ids and times by their role or shape),
    the machine deleted with its meter stopped, the tenant's three operations, every column of the
    commitments and ledger entries of the tenant, the machine or a journey operation, in order,
    equal to the base's (per-run ids by role, also inside strings such as keys, and times by shape;
    stored text is escaped first, so no stored value can pass for a placeholder), and its balance
    read equal to the base's.
    Every comparison is made as JSON, types included, so `1` does not pass for `true`. The driver
    is not a file of this repository. Each run is its own capped user unit of the service manager,
    whose command is `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode
    and `python3 -I <driver> <candidate checkout> <out>` in passing mode, where `<driver>` is the
    packet's driver and `<out>` a new run folder that receives `summary.json`; one deadline of
    1200 s bounds the run, and its cleanup runs also on a timeout or a stop. Development runs on
    this change before commit, with the current driver:
    - failing mode on the base, from a checkout with no build output: verdict pass, 15 checks,
      61.4 s, the checkout clean afterwards (`d15`);
    - passing mode on this change: verdict pass, 17 checks, 60.2 s (`d16`);
    - passing mode on the base: verdict fail, 17 checks with two failed (the first delete's `{}` in
      the four reads, and a `gone` field inside a `result`), 59.1 s (`d17`), which shows the checks
      can fail;
    - passing mode on this change stopped 30 s in, during the harness's setup: verdict fail on the
      stop signal, and no process, listener or file of the run left behind (`d18`, 34.8 s).
    The failing-mode runs on the base `d1` and `d10` read the base values the driver compares with;
    earlier copies of the driver gave the same verdicts in `d2` to `d9` and `d11` to `d14` (`d9`
    stopped during the harness's cleanup, with nothing left behind).
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing
    mode on a clean checkout of the commit that holds this change). They are made after this record
    was written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `c1-check` to `c3-check`, `u1-store`, `k1-build`, `y1-pycompile`, `y2-pycompile`,
    `p1-pincheck` to `p3-pincheck`, `f2`, `red1`, the driver folders `d1` to `d18`, and `b1` and
    `a1`.
- **Added iteration time.** None: the iteration check runs the W7 phase and the controls, and
  `w6_delete` is in neither. The case itself gains four reads and one replay after the delete, and one
  SQL update with the same reads and replay again: about a second, within its run-to-run spread
  (54.1 s in `f2`).

### D-85. The per-iteration check runs on memory-backed storage at three workers

**Project decisions 2026-11-14 and 2026-12-04, measured 2026-12-04.** The rule, 2026-11-14: "Test
suite or similar processes that run during iterations should not take more than 20min. If it takes
more than that then the process should be optimized to try to reduce that value without disabling
important tests. If even after optimization it takes more than that then process should halt and a
proposal should be made to reorganize the suite and the process". On the reorganization proposal,
2026-12-04: "test databases in memory for the per-iteration check only, full suite before each PR
stays on disk, adopted only at 900 s or less with the same cases." After the trial, the same day:
"Adopt the in-memory per-iteration check as the standing way, at three workers [...] The full suite
before each PR stays on disk. Record it in the decision record with the figures." On the scheduling
changes tried before the trial, the same day: ship documents only; the scheduling code is not merged.
The pin, the code, the tests and the evidence files are unchanged.

- **The problem.** The per-iteration check (`tools/iteration.sh`, D-69) went over its 20-minute
  limit (1200 s) when other work shared the machine. Base runs of 2026-12-03 that went over it kept no
  evidence files, so every figure here comes from the runs of 2026-12-04 in the table below. Among
  them, the scheduling candidate took 1504.0 s on the disk under heavy outside load (`c2`).
- **Where the time goes.** In `base1` (base code, disk, three workers, 782.8 s): `tools/check.sh`
  59 s, the Python units 3 s, the harness's `--phase iteration` 720 s. Inside the harness, three
  serial builds took 72.7 s; then the W7 phase (611.9 s) and the controls phase (646.6 s) ran side by
  side under one bound of three worker tokens. Summed over the 72 worker children (23 W7 cases, 44
  controls, five candidate reds): cluster bootstrap (initdb, primary start, base backup, standby
  start and catch-up) 483.0 s, later base backups 137.9 s, later server starts 96.9 s, teardown
  137.1 s, and the cases' own work and waits 417.4 s, about a third of the 1272.3 s. Setup that
  writes and flushes whole data directories is most of the work.
- **What the slowdown follows: synced writes on a shared disk, not processor time.** Every run but
  `it1` sampled system and unit pressure (PSI) and timed an 8 KiB write plus fsync on the harness
  root's storage, every 5 s.
  - Processor: the machine has 32 processors. On the disk the run's unit used 0.58 to 1.02 of them on
    average, and its tasks waited for a processor at most 0.11% of the time in any sampled run.
  - Disk: in `base1`, the 43 bootstraps that ran while system IO pressure averaged under 5% took 2.9
    to 6.4 s (median 4.2 s); the seven that ran at 15% or more took up to 34.9 s (median 21.8 s). In
    `c2` the same split gave a median of 3.3 s under 5% and 29.2 s (up to 89.8 s) at 15% or more, with
    fsync probes up to 2641.97 ms.
  - Storage changed, nothing else: `tb1` (disk) and `tm1` (memory) ran back to back on the same
    clean base checkout at three workers. They took 743.8 s and 388.3 s, the harness step 663 s and
    333 s. The memory run did the same work in about half the time, with its unit using 1.46
    processors on average against 0.93.
- **What was tried inside the test tooling, and why it is not adopted.** An earlier change to
  `tests/` and `tools/` reworked the scheduling: the historical candidate build beside the other
  builds, the children that run alone queued after the ordinary ones under `--phase iteration`, and
  the controls and candidate reds in one pool. Worker token use rose from 87.2% (`base1`) to 98.5%
  (`c3`) and 98.4% (`c4`). On the disk at three workers it took 1504.0 s (`c2`), 638.8 s (`c3`) and
  660.4 s (`c4`): 0.82 and 0.84 of `base1` on quieter stretches of another sitting, and over the limit
  under heavy outside load. `c2` and `c3` each stopped one child. More workers did not help on the
  disk: they add synced writes to the same disk. The runs at six (`d1`, 1186.1 s) and four workers
  (`d2`, 872.8 s; `c1`, 1026.2 s) each stopped one child; in `d1` system IO pressure reached 52.11%
  and 65 of its 72 bootstraps ran at 15% or more, with a median of 36.0 s and up to 85.4 s. The
  scheduling changes are not adopted: with the harness root in memory the unchanged code is well
  inside the limit, their gain was measured only on the disk, two of their three runs at three
  workers failed, and they change the runner the full suite also uses. They were not measured on
  memory-backed storage.
- **The decision.** The per-iteration check runs with its harness root (`PROVISIOND_HARNESS_ROOT`)
  on memory-backed storage (for example a tmpfs), at three workers (`--jobs 3`; the harness default
  is six, D-67). The full suite before each pull request (`tools/postgres.sh`) keeps its harness root
  on a disk, so real flush latency is still exercised before anything is published. (D-86 later
  moved the full suite's harness root to memory-backed storage as well.) The memory-backed
  runs met the 900 s bar with the same cases (388.3 s and 463.5 s at three workers). The repository's
  code is unchanged by this decision: the storage is the caller's choice of
  `PROVISIOND_HARNESS_ROOT`, which must still be an absolute private directory outside `/tmp`. The
  recorded runs kept their build output and `TMPDIR` on the disk.
- **The figures.** Each run is one whole `tools/iteration.sh --jobs N --seed 20261124` in its own
  capped unit on 2026-12-04, with the harness root on the storage named. "Base" is `6e146f5`. Each
  stopped child was refused at the whole pool checkout deadline. The tools were Nix 2.35.6, Python
  3.14.7, PostgreSQL 18.6, rustc 1.97.1 and cargo 1.97.0, as the `versions` field of each run's W7
  phase manifest and control manifests records them, the same in every run.

  | Run | Code | Storage | Workers | Exit | Seconds | Stopped child |
  |---|---|---|---:|---:|---:|---|
  | `base1` | base | disk | 3 | 0 | 782.8 | |
  | `d1` | scheduling, first variant | disk | 6 | 1 | 1186.1 | control `w7_finite_guess` |
  | `d2` | scheduling, second variant | disk | 4 | 1 | 872.8 | `w7_lossy` |
  | `c1` | scheduling candidate | disk | 4 | 1 | 1026.2 | control `w7_retry_reset` |
  | `c2` | scheduling candidate | disk | 3 | 1 | 1504.0 | control `w7_retry_reset` |
  | `c3` | scheduling candidate | disk | 3 | 1 | 638.8 | `w7_attachment_order` |
  | `c4` | scheduling candidate | disk | 3 | 0 | 660.4 | |
  | `tb1` | base | disk | 3 | 1 | 743.8 | `w7_interruptions` |
  | `tm1` | base | memory | 3 | 0 | 388.3 | |
  | `tm2` | base | memory | 6 | 0 | 316.8 | |
  | `it1` | base | memory | 3 | 0 | 463.5 | |

  Peak memory of the memory-backed runs (the unit's cgroup peak, which counts the files on
  memory-backed storage as well as processes and page cache): 6613417984 bytes (6.61 GB) in `tm1`,
  7777488896 bytes (7.78 GB) in `tm2` and 6247464960 bytes (6.25 GB) in `it1`; `tb1` on the disk
  peaked at 4589158400 bytes (4.59 GB). Compared with `base1`'s evidence files, every run executed the
  same 23 W7 children, 44 controls, five candidate reds and four release probes, each exactly once;
  the only differences are the stopped children above.

  Each run's parent manifest (`iteration.json`, written by the harness's `--evidence` option) has
  this sha256:

  | Run | sha256 of `iteration.json` |
  |---|---|
  | `base1` | `04fe2474939f5ac3956ab9803a5edc6d71f37e236128f423042b0d830a076176` |
  | `d1` | `368e6985210568eeb758523be21c8b9e194dcdc0adc88b47f647b8ce9ae5d412` |
  | `d2` | `fdedf3b8e8fa8ba65bbc0ddc01f5ae1f7fa8fcb490b856260a95cb5d7c126c1f` |
  | `c1` | `2aa83dda2459f37eba173a1d859a4d1289d78fe4cd3207a2539b4d15197e8694` |
  | `c2` | `842fa701ac0c7b4e09ace4f116fb017f976e91f38d62aa03df3eb2979dacfa64` |
  | `c3` | `d622ed8e4775d168ba74639659c5c53f4307195ebc836abd806066e4b8133988` |
  | `c4` | `dceca9ac67c0ac963e9bc8840c3efd3d9905e276c1bcf38e62350ddffa587247` |
  | `tb1` | `67e149eb4c6caa564792506be8bfef14a162df499279874394076b994a414708` |
  | `tm1` | `e0b774bddebba78e63074c46dad70880a29c7058593eb4e325dcfbf3314c6568` |
  | `tm2` | `e5947bf5f4bc15b0aedb20aad9cd5596c41cbfd208d0c337acfe1426ebedcf4d` |
  | `it1` | `72c0f4686e52cca05cdfee317e250b79ffca8760fadf609120618500cf4ccaa7` |

  Raw records are kept outside the repository, in the project's durable records folder on the
  machine that ran the runs, in the packet's run folders `base1`, `d1`, `d2`, `c1` to `c4`, `tb1`,
  `tm1`, `tm2` and `it1`: each run's harness root (the parent manifest above, the phase manifests it
  names and the raw logs) and its run record (launch line, start and end times with exit status,
  memory peak, pressure samples for every run but `it1`, and the check's own output), with the
  inventory comparisons against `base1`. On a project decision of 2026-12-04 ("Delete nothing.
  Record it in D-85 at the next documents change."), every file of the eleven harness roots (24,404
  files, and one sampler probe file beside them: 24,405 in all; the roots hold no database files,
  which the harness removes when a case ends) was copied from the disk where the runs had left them,
  the memory-backed roots included, into that records folder and compared equal file by file.
  Nothing was deleted; the first copies expire with that machine's routine cleanup.
- **What is lost, and what is not measured.**
  - The per-iteration check no longer meets the disk's flush latency. Every stopped child above came
    on the disk; with the root in memory, failures of the checkout-deadline kinds show up mainly in the
    full suite, which keeps D-69's one recorded rerun. Three passing memory-backed runs are too few to
    say those failures cannot happen in memory. (Since D-86 the full suite runs on memory-backed
    storage too, so neither check meets the disk's flush latency.)
  - The run folder needs memory. The unit's peak, which counts the folder's files together with its
    processes and page cache, reached 6.61 GB at three workers (`tm1`) and 7.78 GB at six (`tm2`),
    against the unit's 16G cap. The folder's own size was not recorded.
  - Not measured: the scheduling candidate on memory-backed storage, and a memory-backed run while
    the disk is very busy. System IO pressure reached 7.24% in `tm1` and 18.89% in `tm2` (`it1` took
    no pressure samples), against 44.0% in `c2`; builds and `tools/check.sh` still write to the disk.
- **What the caller must do.** Memory-backed storage does not survive a restart. Copy the run's
  evidence (the manifests and raw logs under the harness root) to durable storage before removing
  the folder, and remove it once copied so it stops holding memory. The recorded memory-backed run
  folders were copied to a disk and then removed.

### D-86. The full suite before each pull request also runs on memory-backed storage

**Project decisions 2026-12-04, measured 2026-12-04.** After the full suite failed twice on the
disk: "measure first." On the measurement's proposal, after one full-suite run on memory-backed
storage had passed: "Run the full suite in memory twice more, one after the other, on the same terms
[...] clean master, sampler beside it, 16G cap [...] Adopt both parts (standing permission and the
D-85 documents packet) only on 3 of 3 passes; on any failure stop, adopt nothing, and report." All
three runs passed, so the decision is taken. This entry extends D-85 from the per-iteration check to
the full suite. The pin, the code, the tests and the evidence files are unchanged.

- **The problem.** On 2026-12-04 the full suite (`tools/postgres.sh --jobs 1 --seed 20261124`, harness
  root on the disk) did not pass. `full1` exited 1 after 1966.9 s with 10 of 12 phases passed (W6 and
  controls failed); `full2`, the one recorded rerun D-69 allows, exited 1 after 2042.6 s with 10 of 12
  passed (W6 and W7 failed). W6 alone on the disk (`w6a`) exited 1 after 417.6 s; the same phase on
  memory-backed storage (`w6m1`) exited 0 after 647.5 s. These four runs used `49123db`, whose files
  under `src/`, `tests/`, `tools/` and `migrations/` are the same as those of the master commit the
  later runs used, `114907b`. The five stops:
  - `full1`, W6 `w6_channels_skipped_passes`: no process ended. The case widens a window by 25 s and
    needs two skipped reconciliation passes inside it; the disk slowed one pass to about 18 s, with
    COMMITs held up to 3.1 s, so only one fitted.
  - `full1`, controls, candidate red `w7_caller_grace`: the engine exited at the Store-retry bound
    in the case's setup. Two COMMITs stayed in flight for 1.84 s, waiting on the primary's WAL flush
    and on the designated standby's; meanwhile every new connection failed its new-connection check,
    with the standby's flush behind the target, at the 250 ms pool checkout bound until the 2000 ms
    bound was spent.
  - `full2`, W6 `w6_c4_search`: the same, with two COMMITs waiting on the standby's flush for 1.98 s
    and five checkout attempts failed.
  - `full2`, W7 `w7_lossy_late_poll`: the engine exited after one pre-COMMIT call met its 2000 ms
    client call deadline, which by itself spends the whole 2000 ms Store-retry bound. The server's
    session was idle inside the transaction, waiting for the engine, until its own idle-in-transaction
    timeout ended it. Why the engine was late is not explained.
  - `w6a`, W6 `w6_episode_order`: the API refused one of two racing requests `overloaded` (503) at
    its 250 ms checkout bound, because the other held the API's one write checkout through a
    synchronous COMMIT; the case expected 200 and 409.
- **What each stop is.** Three are the engine or API doing what the specification requires once a
  local-profile bound is reached. The two engine exits at the Store-retry bound through failed
  checkouts follow OPS-49: on exhausting its bound "the engine MUST exit non-zero into its
  supervisor", and "Ordinary checkout, connection and connection-check failures are store errors for
  this loop. They consume the same bound" (pinned `03-operation-lifecycle.md:1972-1974`, `:1987-1988`);
  the check that kept failing is STO-7's new-connection check, under which "A check that errors,
  cannot see a standby's position, or has not passed is a failed connection attempt" (pinned
  `05-persistence.md:214-221`). The 503 follows STO-55: "A request that obtains no connection within
  a stated checkout bound (`OVR-19`) is refused `overloaded` (`DOM-17`, HTTP 503, `retryable: true`,
  `retry_after_ms`)" (pinned `05-persistence.md:312-314`). In both engine exits the last retry
  record left about 961 ms of the 2000 ms Store-retry bound in `w6_c4_search` (1039 ms charged) and
  about 1223 ms in `w7_caller_grace` (777 ms charged). The engine then charged a 10 ms backoff sleep
  and one more checkout attempt, bounded at 250 ms, both as measured elapsed time, and exited with
  the bound spent: so at least that much wall time passed in those two steps together, far more
  than their bounds. Why is not established. The fourth stop
  (`w6_channels_skipped_passes`) ended no process: the engine skipped the operation while PRV-36's
  effective visibility window, "`max(declared, max(observed))`", exceeded its age, as the case forces
  (pinned `02-provider-contract.md:1165-1170`), but a 25 s window in the test itself was too short
  for passes slowed by the disk. The fifth (`w7_lossy_late_poll`) is not explained: the
  exit follows OPS-49 once the 2000 ms bound is spent, but the server was waiting for the engine, and
  why the engine was late is not known. The bounds involved (pool checkout 250 ms, Store-retry
  2000 ms, client call 2000 ms) are the local profile's own values (D-6), not the specification's:
  it requires the pool checkout and Store-retry bounds to be stated (OVR-19, pinned
  `00-overview.md:420,437`) and the client deadline to be no shorter than the server-side timeouts
  (STO-7, OPS-49), and fixes none of these values.
- **What was measured.** W6 alone, `python3 tests/postgres/harness.py --phase w6 --seed 20261124`,
  on clean `114907b`, one run at a time, alternating disk and memory-backed storage, each in its own
  capped unit with a sampler beside it. Every second the sampler timed two 8 KiB synced writes
  (overwrite plus fdatasync, append plus fsync) on the disk and read the disk's counters. The run
  labels are those of the run records; `d1` and `d2` here are not D-85's runs of those names. `warm`
  ran first and compiled the build, so its result counts and its time does not; `x1ts` and `x2ts`
  are labelled experiments from an instrumented copy of the code and are not runs of master. Every
  run exited 0: in each, 60 W6 scenarios passed and `OPS-41-no-rate-steps-4-5` is `not run`, by
  design, as in every W6 run. No stop was reproduced. The sampler takes one sample a second, or
  fewer while a probe is slow, so the probe counts below are samples, not seconds.

  | Run | Storage | Exit | Seconds | Unit memory peak (bytes) | Samples with a probe ≥200 ms / ≥1 s | Longest probe (ms) | Longest COMMIT (ms) | COMMITs ≥1 s |
  |---|---|---:|---:|---:|---|---:|---:|---:|
  | `warm` | memory | 0 | 642.9 | 4386304000 | 56 / 10 | 6737.8 | 202 | 0 |
  | `d1` | disk | 0 | 769.4 | 2329432064 | 44 / 5 | 3727.9 | 4480 | 19 |
  | `m1` | memory | 0 | 622.4 | 4432031744 | 0 / 0 | 27.2 | 141 | 0 |
  | `d2` | disk | 0 | 659.8 | 2862813184 | 0 / 0 | 56.5 | 140 | 0 |
  | `m2` | memory | 0 | 658.7 | 4415668224 | 0 / 0 | 46.9 | 141 | 0 |
  | `d3` | disk | 0 | 682.3 | 2243719168 | 0 / 0 | 37.5 | 280 | 0 |
  | `m3` | memory | 0 | 635.0 | 4397047808 | 0 / 0 | 38.8 | 141 | 0 |
  | `d4` | disk | 0 | 743.9 | 2418274304 | 12 / 1 | 1380.1 | 1280 | 3 |
  | `m4` | memory | 0 | 632.3 | 4432896000 | 10 / 0 | 797.2 | 160 | 0 |
  | `d5` | disk | 0 | 709.7 | 2977116160 | 0 / 0 | 151.1 | 380 | 0 |
  | `m5` | memory | 0 | 607.5 | 4637532160 | 0 / 0 | 33.5 | 140 | 0 |
  | `x1ts` | disk, experiment | 0 | 771.3 | 4139417600 | 0 / 0 | 152.8 | 420 | 0 |
  | `x2ts` | disk, experiment | 0 | 695.3 | 3890372608 | 3 / 0 | 346.3 | 821 | 0 |

  - What the disk did beside each: only `d1` among the disk runs ran beside sustained outside load
    (other writers averaged 61.9 MiB/s); `d4` started quiet and met one burst; `d2`, `d3` and `d5`
    ran beside a quiet disk. Of the memory runs, `warm` ran beside the same outside load and `m4` met
    one burst.
  - COMMIT waits (the engine's commit observer samples each sent COMMIT every 20 ms): in memory no
    COMMIT stayed visible for 250 ms or more in any of the six runs, beside a quiet or a busy disk
    alike; the longest was 140 to 202 ms. Beside a quiet disk the longest COMMIT in a run of master
    was 140 to 380 ms; the instrumented experiment `x1ts` saw 420 ms. Beside the bursts `d1` held 110
    COMMITs for 250 ms or more, 19 for 1 s or more and 3 for 2 s or more, the longest 4480 ms; `d4`
    held 3 for 1 s or more.
  - Coincidence: each of `d1`'s 19 COMMITs of 1 s or more, and each of `d4`'s three, had a probe of
    100 ms or more within 1 s of it, against 55 of the 788 and 16 of the 767 one-second intervals
    that hold a sample in the whole sampler record of `d1` and of `d4` (each run plus the sampling
    just before and after it). In the windows around `d1`'s three worst waits the run's own share of
    the device's writes was at most 0.6%; over the whole of `d1` its share was 7.01%.
  - The near miss: in `d1` one engine's new connections failed their check at the 250 ms checkout
    bound four times in a row, spending 1038 ms of the 2000 ms Store-retry bound, before the standby
    caught up and the fifth attempt was admitted: the mechanism of the two engine exits above.
  - Limits: no stop was reproduced, so these runs measure the conditions and one near miss, not a
    stop rate, and only one disk run (`d1`) ran beside sustained outside load.
- **The decision.** The full suite before each pull request (`tools/postgres.sh`) runs with its
  harness root (`PROVISIOND_HARNESS_ROOT`) on memory-backed storage (for example a tmpfs), as the
  per-iteration check does (D-85); the recorded runs used `--jobs 1`. This replaces D-85's statement
  that the full suite keeps its harness root on a disk. The repository's code is unchanged by this decision: the storage
  is the caller's choice of `PROVISIOND_HARNESS_ROOT`, which must still be an absolute private
  directory outside `/tmp`. The suite still takes longer than 20 minutes, as D-69 accepts.
- **The figures.** Each full-suite run is one whole `tools/postgres.sh --jobs 1 --seed 20261124` in
  its own capped unit on 2026-12-04. The memory-backed runs ran clean `114907b`, one after the other,
  each with the sampler beside it, and kept `TMPDIR` and the caller's `CARGO_TARGET_DIR` on the disk;
  the harness builds the component executables under its own root. At `--jobs 1` the suite
  runs one child at a time in every phase, so the memory a full run needs is its live clusters plus
  the run folder as it grows over twelve phases. The unit's peak counts the folder's files together
  with its processes and page cache.

  | Run | Storage | Exit | Seconds | Phases passed | W6 phase s | Unit memory peak (bytes) | Run folder at the end (bytes) |
  |---|---|---:|---:|---:|---:|---:|---:|
  | `full1` | disk | 1 | 1966.9 | 10 of 12 | 376.1 | not recorded | not recorded |
  | `full2` | disk | 1 | 2042.6 | 10 of 12 | 608.5 | not recorded | not recorded |
  | `fm1` | memory | 0 | 1530.2 | 12 of 12 | 582.6 | 6334746624 | 1558673658 |
  | `fm2` | memory | 0 | 1413.0 | 12 of 12 | 542.7 | 6408089600 | 1596830164 |
  | `fm3` | memory | 0 | 1420.2 | 12 of 12 | 542.9 | 6277828608 | 1592327802 |

  - Memory beside the runs: the unit peaked at 6.28 to 6.41 GB against its 16G cap, and its memory
    events recorded no OOM and no hit of the cap in any run. The machine's available memory went
    from 20.57 GiB at the start to a lowest 15.60 GiB in `fm1`, from 19.26 to 15.36 GiB in `fm2` and
    from 20.48 to 15.40 GiB in `fm3`; its free swap fell by at most 1.51, 2.38 and 1.10 GiB.
  - The disk beside the runs: `fm1` ran beside bursts, 53 samples with a probe of 200 ms or more, 10
    of 1 s or more, the longest 2952.4 ms, and system IO pressure (full, 10 s average) up to 23.9%;
    the run itself wrote 23.7 MiB to the disk. `fm2` and `fm3` ran beside a quiet disk: no probe
    reached 200 ms (longest 27.6 and 25.7 ms). `full1` and `full2` ran without a sampler, so what
    the disk did beside them was not recorded.
  - Tools: Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1 and cargo 1.97.0, as the
    `versions` field records them in each full-suite run's eleven phase manifests other than
    controls and in its 44 control manifests (the controls phase manifest has no `versions` field),
    and in each W6 run's phase manifest; the same in every run.

  Each cited run's parent manifest (the file the `--evidence` option wrote: `postgres.json` for a
  full-suite run, `phase-w6.json` for a W6 run) has this sha256:

  | Run | sha256 of the parent manifest |
  |---|---|
  | `full1` | `7c8318ecf9ab85ae9144b361b7561a3a122f2c40203e112dff0371c749bea4f7` |
  | `full2` | `ff9feff1f1794a5c831ec7027decac502195dd1d3f28b56fc2f3510da67ac67a` |
  | `w6a` | `247cb24385bea56a2928e0f704b709783c508f62f4735f018b866a40d912acba` |
  | `w6m1` | `2e2da64f7068b816a247b72f4f4aff8e96a41ce36d5323b0e859bedab950fa09` |
  | `warm` | `7fd9dfff75f064a4f45d92c03aee04ac6a89243d31943ff07f05583f7ed38af4` |
  | `d1` | `07084a71684f49dfee46bc5173792a0d610475cbd69dbcee152bf119e1eea6c1` |
  | `d2` | `76b1658afc8543165ef501901369b6c043a74111caed6862cae14bbb4a77ee6c` |
  | `d3` | `37dd666615287496da244ec745d5aa8361a0a11dd17bf1cc3e6d9ebe45d8e5ae` |
  | `d4` | `75cc9ead4b7e85647f25fd0d956d93a2bd4850c0bc2c187e7a0cb4424ea18246` |
  | `d5` | `b6feef30d92ba51a30038b3c3b79a8b326d946e69fe076536d909fedc94074e1` |
  | `m1` | `efaedb6a8136f7bb24795e2d8fb4279bdfc3555daecd01e7c13b335a4d986b6c` |
  | `m2` | `8fd826090ef734a2e17a31dc5d720c3ea5112d7eb76534c6f12b53e67f75a40b` |
  | `m3` | `0e8aaff0000c35cee0cffaa811caa7ee9d29e66da46e7930e480776138ca504a` |
  | `m4` | `e6f7cabbcf350c0e5e5ad2566715d2663d5551a342d301f28e01574e3f223f39` |
  | `m5` | `85e8399cfbb63c47f428d7e6e5e11f90289283f20f174dfdef9d3134577516fc` |
  | `x1ts` | `a83acc813d39f58458ef2faa398877b07538b98db74785971e4286006b94aac8` |
  | `x2ts` | `de1d957bd608a1c441aa75d2047a96ff09a30ff2b1c5a412dc69b752a5ec545d` |
  | `fm1` | `449545009e4430bbc062595760e3009bb8512b9ec60dfc56dc5d999b10e46011` |
  | `fm2` | `aaffb19ee1dc3946dd212f1964bbb3a9eb21691db025fc83299857197ce55ca4` |
  | `fm3` | `dacb42ddb2850c70d1d40e171a4d6c560968cbbf6b279b98758cb78fcab8b4f9` |

  Raw records are kept outside the repository, in the project's durable records folder on the
  machine that ran the runs. For every cited run it holds the run record (its exit status and time;
  for every run after the morning also its launch line and the unit's memory peak; for the runs
  with a sampler the sampler's file), the parent manifest above and the whole harness root, raw logs
  and engine traces included. The roots of `fm2` and `fm3` were copied there by the runs
  themselves, straight from memory-backed storage. Every other root was copied whole from its first
  copy on that machine's disk and compared equal file by file (only empty folders were not
  reproduced); nothing was deleted, and those first copies expire with the machine's routine
  cleanup.
- **What is given up, and what is not known.**
  - Neither check now meets a real disk's flush latency before anything is published.
    `tools/check.sh` and the caller's build output still write to the disk; the test databases do not.
  - The other eleven phases were not examined for cases whose meaning depends on real synced writes;
    the measurement examined W6 only.
  - A memory-backed root also moves the components' trace logs and executables off the disk, so these
    runs do not separate the databases from those.
  - Whether the engine blocks on its own synchronous trace writes during multi-second disk stalls is
    open. The two instrumented experiments met no such stall; memory-backed storage would hide it.
  - The fifth stop (`w7_lossy_late_poll`) is unexplained, and so is where the last 961 and 1223 ms
    of the Store-retry bound went in the two engine exits.
  - Three passing full-suite runs are few: they do not show that the morning's stops cannot happen
    on memory-backed storage.
- **What the caller must do.** As D-85 says: memory-backed storage does not survive a restart. Copy
  the run's evidence (the manifests and raw logs under the harness root) to durable storage before
  removing the folder, and remove it once copied so it stops holding memory. The three recorded
  full-suite folders were copied to a disk and then removed from memory.

### D-87. A caller's correlation id that could be a secret is not adopted

**Project decision 2026-12-05 (pvr-lrqk).** "Do pvr-3nhi (the machine path in public text) now, then
pvr-lrqk (secrets reaching the logs) as the packet after it." The defect: the API used any printable
`X-Correlation-Id` of up to 128 bytes verbatim as the request's correlation id, so a caller that sent
its own spending token, recovery credential or idempotency key as that id got the value back in the
reply and printed in every line about the request, the `customer_audit` record of D-83 included. The
pin and the specification are unchanged; no migration, no new dependency.

- **The clauses.**
  [WIR-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L51):
  "A request MAY supply its own correlation id as `X-Correlation-Id`; the server adopts it or
  generates one (`API-28`)" (line 55 at the pin), which gives the server the choice this record uses.
  [API-28](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L1276):
  the identifier, "generated if absent", "MUST appear in the operation record and in every log line
  emitted while handling the request"; the operations table's
  [`correlation_id`](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L573)
  column says the same.
  [SEC-32](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L292)
  puts it in every audit record.
  [SEC-3](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L34):
  "No credential … may appear in a log line, an operation result, an error message, or a stored
  metadata blob." No pinned clause requires a refusal for a correlation id, so the request is not
  refused for it.
- **The rule.** The caller's `X-Correlation-Id` is adopted only when, as before, it is printable
  ASCII of at most 128 bytes, and in addition it:
  - does not contain `pvd_` in any letter case at any position (the stem of every credential the
    service issues, below);
  - does not contain a credential the request carries: its bearer (the `Authorization` value after
    its scheme, or the whole value when it has none: a spending token, a recovery credential or an
    operator token, whichever listener), its `Idempotency-Key`, and on the customer listener's
    signup route (`POST /v1/enrol`) the body's top-level `admission_token`;
  - shares no piece of 16 bytes or more with the bearer or the admission token. A piece counts
    because an issued credential is a public stem and 64 hex characters: the hex alone, or most of
    it, is as good as the whole. The idempotency key is the caller's own text, often with a date or
    a service name in it, so only the whole key counts and an id that shares part of it is still
    adopted;
  - on that signup route, comes with a body the handler's strict parser (`wire::parse`) accepts; a
    body it refuses (not JSON, or a duplicated member, which the handler refuses before consuming
    the token) declines the value, so a token hidden by a duplicate is never compared away.
    (Superseded for the signup body by D-88: the body is scanned, not parsed, and a refused body
    declines only a value that shares a 16-byte piece with it or contains a token it carries.)

  An empty credential compares as absent. Otherwise the request gets a generated id (a version-4
  UUID) exactly as when the header is absent, and goes on as it would have: same status, same body
  apart from the id, same stored effects. The declined value is only compared: it is never used as
  the correlation id, so it reaches none of the id's sinks (the reply header, an error body, an
  operation's `correlation_id` and every line and record that names the request), nothing prints a
  digest of it in place of the id, and no line says an id was replaced. When the declined value is itself the request's
  idempotency key, the key's own sinks are those of any key and are unchanged: the operation view
  returns it to the caller in `idempotency_key`, it is stored as the key, and `http_business_begin`
  prints its digest (D-83).
- **One decision point.** `api::correlation::adopted` (`src/api/correlation.rs`), called once in
  `connection` (`src/api/mod.rs`), which serves the customer and the operator listener. `http::read`
  has already read the whole request, the body included, and nothing about the request has been
  printed or stored yet: the admission token in a signup's body is known before the first line that
  could carry the id, without a second decision. Every line, reply header, error body, audit record
  and operations row takes the id from that one value.
  [API-7](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L172)
  bars an unauthenticated caller from making the server do parsing work, so no other body is read
  here: only the customer listener's signup route's, which has no authentication and whose handler
  parses the same body with the same parser anyway (WIR-12), at any size the HTTP reader accepts.
  The operator listener authenticates first, so no body of it is read here. The signup body is
  parsed here before the handler's per-source rate check; the work is the handler's own parse,
  bounded by the 2 MiB body limit, and only when a correlation id is sent and passes the checks
  above. (Since D-88 it is not parsed here: at most four linear scans, and the handler's one
  parse after its rate check.)
- **Credential forms recognised.** Issued by the service: spending tokens `pvd_s_` and recovery
  credentials `pvd_r_` (`auth::secret`; [API-55](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L564),
  [WIR-12](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L450),
  [WIR-38](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L501)),
  and admission tokens `pvd_a_` (`Admission::issue`;
  [WIR-49](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L418)).
  Accepted but not issued: operator tokens
  ([API-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L135)),
  which have a 24-byte floor and no prefix, so only the bearer rule covers one, when the request
  carries it. Page cursors are signed but are not credentials and are not covered.
- **Unchanged.** The header is read under its name in any case (header names are folded by
  `http::read`, which also trims surrounding white space). A value over 128 bytes or with a byte
  outside printable ASCII (a space, a control or a non-ASCII byte) is not adopted and the request
  gets a generated id, as before. An empty value passes both rules and is adopted as the empty
  string, as before. An ordinary id is adopted and echoed exactly as before. An issued admission
  token is 146 bytes, so the 128-byte limit already kept a whole one out before this change.
- **Limits** (the packet's findings file, kept outside the repository, gives the readings). A secret
  with no recognisable form that the request does not itself carry is adopted and printed: a
  password of another system, or another operator's token sent on a request that does not carry it.
  Nothing in the request marks such a value, and the pinned text does not settle whether SEC-3 asks
  for more than this; an exact digest comparison against the configured operator tokens would be
  possible and is not done. A piece shorter than 16 bytes of the bearer or the admission token, and
  any part short of the whole of the idempotency key, is adopted. Operation rows written before this change keep the correlation id they stored, which a read
  or a replay of that operation still returns; there is no migration here. A client that sends the
  same value as its idempotency key and its correlation id now gets a generated id; WIR-4 allows
  that.
  (Note, 2026-12-07: D-92 records that no stored row needs that repair, and the condition under which
  that decision is re-opened.)
- **Tests.**
  - `src/api/correlation.rs`: nine unit tests (an ordinary id adopted as sent; the printable rule
    and the limit unchanged, the empty value included; the request's bearer, spending, recovery or
    operator, equal or inside, with and without a scheme; the idempotency key, equal or inside; a
    signup body's admission token, its first and its last 128 bytes, also in a padded body, and a
    signup body the strict parser refuses (not JSON, empty, a duplicated member) declining the value;
    no body read on another route or on the operator listener; a piece of 16 bytes or more of the
    bearer declined, 15 bytes adopted, a part of the idempotency key adopted; a value with each
    prefix in either case; empty credentials refuse nothing).
  - `tests/postgres/w7.py`, case `w7_credentials`, new step `correlation_secrets`: a fresh tenant,
    funded, sends as its correlation id its spending token (a create), its idempotency key (a create),
    a key inside a longer value (a deposit), its spending token's hex without the stem (a deposit),
    made-up `pvd_s_` (a deposit), `pvd_r_` (a balance read) and `pvd_a_` (an admission-token request)
    values, a whole admission token and its first and its last 128 bytes (signups), the last 128
    bytes of a token sent in a body with the member duplicated (a refused signup), its recovery
    credential (a revocation), and, on the operator listener, an operator token alone and inside a
    longer value (resolutions); every value is made up for the run. For each it requires a generated
    id, different from the value, in the reply header and in the body (required where the body is an
    operation view or an error), and the value in no reply header or body (a create's body names its own key in
    `idempotency_key` by design, left out of the scan), in no line the API process printed, and in no
    row of `operations`, `idempotency_records`, `credential_replacements`, `deposits`,
    `tenant_identities`, `tenants` or `enrolments` (without the columns that hold a request's key).
    It then requires each request's status, a create's body equal to an ordinary create's apart from
    its ids, key and times, the generated id in the create's operations row, one access line and the
    expected audit record (or none for the reads, the admission-token request and the refused
    signup), the revocation's generation 1, and the two operator decisions equal
    apart from their ids. An ordinary UUID is adopted and echoed in the header, the body, the
    operations row and the audit record. The case's existing check that none of the run's secrets is
    printed now covers every value sent.
- **Runs, 2026-12-05,** on base `79df133` plus this change before commit (the tested files are those
  of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo
  1.97.0 and a systemd 262 user manager.
  - `nix develop --command cargo test --locked --lib api::` exited 0 on this change (twenty-six
    tests: the nine `api::correlation::tests`, the five `api::audit::tests` and the twelve
    `api::operator::tests`; `u5-api`, 5.5 s); on earlier copies `u2-api` to `u4-api` exited 0 and
    `u1-api` exited 101 on a unit test that wrongly expected an empty value to be declined.
  - `nix develop --command bash tools/check.sh` exited 0 in 45.7 s on this change (`c4-check`), and
    on earlier copies (`c1-check` to `c3-check`). `python3 -m py_compile tests/postgres/w7.py`
    exited 0.
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base commit> <base checkout>`,
    exited 0 on this change (`p6-pincheck`). It checks `spec-lock.json` and the pin constants
    against the pin, that every pinned citation in `docs/conformance-map.md` and
    `docs/decisions.md` lands on an existing line, that the header is read only in
    `src/api/correlation.rs` and the decision called only once, in `connection`, that this record
    names the three prefixes, and that `src/api/operator.rs` and `src/api/audit.rs` are unchanged.
    On earlier copies `p1-pincheck` exited 1 on a test comment the public-text pattern refuses,
    reworded since, and `p2-pincheck` to `p5-pincheck` exited 0.
  - The focused case, `python3 tests/postgres/harness.py --phase w7 --case w7_credentials --seed
    20261205` in a capped user unit with port base 25500 and its harness root on the plain disk,
    exited 0 in 58.5 s on this change (`f6`). Earlier copies passed in `f3` (45.0 s), `f4`
    (46.5 s) and `f5` (53.6 s); `f1` stopped before the harness started (the launch named the unit
    without its `.service` suffix) and `f2` exited 1 in 45.5 s on a fault of the first copy of the
    test (a duplicated keyword argument), not of the service. The unchanged case on the base took
    45.1 s (`base1`).
  - The same command on the base with only the test change applied exited 1 in 54.5 s at the new
    assertion, naming thirteen of the fourteen cases as adopted, returned, printed or stored (run
    `red3`): every case but the whole admission token, which the base's length limit already kept
    out. Earlier copies of the test did the same with ten of eleven (`red1`, 47.0 s) and twelve of
    thirteen (`red2`, 60.8 s).
  - The cargo commands of these runs used a cargo home of the packet's own, offline, whose crate
    registry links the user's existing one: the user's cargo package-cache lock was held for over 40
    minutes by an unrelated process the packet did not own. Nothing was fetched.
  - The live driver makes the customer's journey over HTTP against the checkout's own harness and
    reads the lines the API process it started printed: a signup funded to activation through the
    rail simulator, then a create with a fresh UUID as its id; creates whose id is the spending
    token, the create's own idempotency key and the spending token inside a longer value; a
    revocation whose id is its recovery credential; and a create whose id is a made-up `pvd_s_`
    value. In failing mode it requires each of the last five replies to echo the value sent and some
    line the API printed to contain it. In passing mode it requires a generated id in its place in
    the header, the body (required in a create's reply) and the request's lines; the values in no
    reply and no line; none of the run's secrets in any header or body of those replies or of the
    final balance read (but for a create's own `idempotency_key` and the revocation's replacement
    `spending_token`) nor in anything the API printed, read after the last request and again after
    the API stopped; and the first id echoed as sent. In both modes it requires each reply's status,
    the creates' bodies equal apart from their ids, key and times and each naming its own key, one
    access line and one audit record per request with its verb and outcome, the revocation's
    generation 1, and the tenant's five queued operations, its single 1000-sat credit and a balance
    read that matches its ledger. The driver is not a file of this repository. Each run is its own
    capped user unit, whose command is `python3 -I <driver> <base checkout> <out> --expect failing`
    in failing mode and `python3 -I <driver> <candidate checkout> <out>` in passing mode, where
    `<driver>` is the packet's driver and `<out>` a new run folder that receives `summary.json`; one
    deadline of 1200 s bounds the run, and its cleanup runs also on a timeout or a stop. Development
    runs on this change before commit, with the current driver:
    - failing mode on the base, from a checkout with no build output: verdict pass, 21 checks,
      49.4 s, the checkout clean afterwards (`d8`);
    - passing mode on this change: verdict pass, 29 checks, 53.3 s (`d9`);
    - passing mode on the base: verdict fail, 29 checks with thirteen failed (each of the five values
      echoed and printed, and the run's secrets in replies and in the output), 65.3 s (`d10`), which
      shows the checks can fail;
    - with the first copy of the driver, passing mode stopped 32 s in: verdict fail on the stop
      signal, and no process, listener or file of the run left behind (`d4`, 36.9 s); the stop and
      cleanup code is unchanged since. Earlier copies of the driver gave the same verdicts as `d8` to
      `d10` (`d1` to `d3`, `d5` to `d7`).
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing mode
    on a clean checkout of the commit that holds this change). They are made after this record was
    written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `u1-api` to `u5-api`, `c1-check` to `c4-check`, `p1-pincheck` to `p6-pincheck`,
    `f1` to `f6`, `base1`, `red1` to `red3`, the driver folders `d1` to `d10`, and `b1` and `a1`.
- **Added iteration time.** The per-iteration check runs the W7 phase, and `w7_credentials` is in it.
  The new step is its only addition: one signup funded through the simulator, eighteen requests,
  seven row reads and the scans. In `f6` it took at most 1.3 s of the case (from the last event
  before it to its own last event); the case's wall time (45.0 to 58.5 s across `f3` to `f6`,
  against 45.1 s for the unchanged case in `base1`) is dominated by setup and varies with host
  load. The per-iteration check stays under its 20-minute limit by the same margin as before.

### D-88. The signup body is scanned, not parsed, for the correlation-id decision

**Project decision 2026-12-06 (pvr-jlid, pvr-hf92).** "Do pvr-jlid and pvr-hf92 together as the next
packet, then pvr-864l as the packet after it." Both were left open at D-87's last review round. The
defects, on the customer signup route (`POST /v1/enrol`) at the base `61b619c`: D-87's decision read the
body with the handler's strict parser (`wire::parse`) and declined the caller's id whenever that parser
refused the body, so an ordinary id such as `trace-1` on an empty body, a body that is not JSON, a
duplicated member, a fraction or an out-of-range integer was replaced by a generated id where the code
before D-87 echoed it (pvr-jlid); and that parse ran before `State::handle` applied the per-source signup
allowance, at any size up to the 2 MiB body limit, so a source past its allowance still cost a full
strict parse per request and a request within it was parsed twice (pvr-hf92). The pin and the
specification are unchanged; no migration, no new dependency.

- **The clauses.**
  [WIR-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L51):
  "the server adopts it or generates one (`API-28`)".
  [API-28](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L1276):
  the identifier "MUST appear in the operation record and in every log line emitted while handling the
  request".
  [SEC-3](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L34):
  "No credential … may appear in a log line".
  [WIR-12](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L450)
  gives the body, `{"admission_token": "pvd_a_…"}`, and
  [WIR-49](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L418)
  the token's form.
  [API-36](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L534):
  "Enrolment MUST be rate-limited".
  [API-7](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L172):
  an unauthenticated caller "MUST NOT be able to make the server do parsing or policy work"; its
  enrolment bullet ([API-7](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L839))
  names enrolment's defences (the admission token, API-36's rate limit, API-41's ceiling). No pinned
  clause orders the rate limit before parsing.
- **The requirements, in priority order** (the packet's brief; where two cannot both hold, the
  higher wins):
  1. No secret adopted: on a signup, a caller's id that is, contains, or shares a piece of 16 bytes or
     more with the admission token the body carries is not adopted, whatever the body's shape. Every
     other rule of D-87 is unchanged (the credential stem, the bearer, the idempotency key, the
     printable rule, the 128-byte limit, the operator listener).
  2. Bounded work before the allowance: before the per-source signup allowance admits the request, the
     decision does no JSON parse of the body, and no request is strictly parsed twice.
  3. An ordinary id is adopted: an id that shares nothing with a secret is adopted and echoed on a
     signup whose body the handler refuses, on a signup the allowance refuses, and on a well-formed
     signup, as on any other route.
- **What changed.** `api::correlation::adopted` no longer parses the signup body. It asks
  `api::correlation::carries`, which reads the body's bytes in at most four linear passes, builds no
  JSON value and allocates nothing. The handler is unchanged: the allowance, then its one strict parse.
  - Pass 1: a 16-byte piece of the id anywhere in the body declines it, whatever the body's shape: in
    the body as written, and, when the body holds a backslash, in two readings with JSON escapes
    decoded wherever they stand, inside or outside a string and under any quoting: one with every
    escape (`\uXXXX` with surrogate pairs joined, and the one-character escapes, as a JSON string is
    read), one with `\uXXXX` alone and every other backslash kept as written. Each reading counts,
    because decoding can also hide text: a stray backslash before a token's `b` reads as a backspace,
    and with a `\u` escape inside the same piece neither the written nor the fully decoded body holds
    it. The characters of an issued token can be spelled only as themselves or as `\uXXXX`, so the
    `\u`-only reading shows them whatever surrounds them. (Note, 2026-12-06: this sentence claims more
    than the scan did. A `\u` written just before a token's hex digits is taken with four of them as
    one escape by both decoded readings, so with a second escape inside the same 16-byte piece no
    reading held the piece (pvr-93xq). D-89 replaces the two decoded readings by every reading.) So a token is found in the
    member the handler consumes, in each duplicate of it, in an array or object under it, in another
    member, quoted alone, in a body that is not JSON (single quotes, a form, a bare token, an open
    string), plain or escaped.
  - Pass 2, D-87's whole comparison: the text of every string that follows a string spelling
    `admission_token` and a colon (JSON white space between), each occurrence, decoded as the strict
    parser decodes it (escapes, surrogate pairs, UTF-8), declines an id that contains it whole after
    `str::trim`. It adds only tokens shorter than a piece; an issued token is 146 bytes. On a body the
    strict parser accepts with only the member, the passes give D-87's answer (a unit test
    compares them).
  - Bound: at most four passes over the body (as written; the two decoded readings, only when it
    holds a backslash; the members), each a fixed number of byte reads per byte (a backslash reads at most twelve bytes
    ahead, for a `\u` escape and the low surrogate after it; pass 2 skips a string to its closing quote
    once it can be neither the member's name nor a token short enough to compare); memory beyond the
    body is fixed at about 10 KiB on the stack (the id's at most 113 pieces of 16 bytes, an 8 KiB
    filter on their last two bytes, one token's first 128 bytes and a few counters), whatever the
    body's size or shape. (D-89, 2026-12-06: at most three passes since, with their own bound.)
  - Under the test-hook build only (`store-test-hooks`), `wire::parse` counts its calls and, when the
    control file `count-strict-parses` exists, `connection` prints a `test_strict_parses` line with the
    count a request caused, under its decided id. An ordinary build has neither.
- **Where a lower requirement gives way.** Two narrow cases, each shown by a unit test:
  - An ordinary id of 16 bytes or more of which 16 bytes occur in the signup body, as written or in
    either decoded reading (a caller that copied its own id into the body), is declined: requirement 1 wins over 3,
    because a token may stand anywhere in a body the handler refuses. A body without the id's own
    text, which is every body of requirement 3's cases, declines nothing this way.
  - A carried token is compared whole at any length, as in D-87: a body whose member is short text
    (`"x"`, say, as a made-up duplicate) declines any id containing that text. An issued token is 146
    bytes, so no id of at most 128 bytes contains one.
  - An empty body carries no token: only the rules that do not read the body can decline an id there.
- **One decision point, unchanged.** `adopted` is still called once in `connection`, after the whole
  request is read and before anything about it is printed or stored; the allowance is not moved, so
  nothing new happens between the read and the decision, and a request the allowance refuses has had
  the same decision as any other.
- **Cost** (the unit test `the_decision_on_a_body_at_the_limit_against_the_strict_parse`, in run
  `u20-cost-release`, whose command, `nix develop --command cargo test --release --locked --lib
  api::correlation -- --nocapture`, ran all fourteen unit tests optimized and printed the figures;
  each figure the fastest of three timings, on a host under a load of 30 to 49 from other work). On
  bodies of 2 MiB (2 097 151 or 2 097 152 bytes, the 184 006-member body 2 097 130), the decision for
  an ordinary id, which reads the whole body, against the strict parse it replaces, each pair from the
  same case:
  - padded with white space to the limit (the token first): 2.77 ms against 2.94 ms;
  - white space before the member: 2.12 ms against 3.02 ms;
  - a long string in another member, before the token: 5.03 ms against 2.52 ms;
  - white space, then the token: 2.13 ms against 2.87 ms;
  - another member's text, then the token: 5.84 ms against 2.52 ms;
  - 184 006 small members: 9.47 ms against 82.34 ms;
  - an open string of `\u` escapes, then the token (not JSON, so all four passes): 9.33 ms against
    8.66 ms.

  The decision is slower than the parse in the two cases with a long string (2.0 and 2.3 times),
  about equal on escapes, and faster in four, by almost nine times on many members, where the parse
  builds a map. Earlier copies measured on the same host varied by up to four times between runs of
  one case (`u17-cost-release` read one case in 14.0 ms that the next run read in 3.6 ms), so the
  figures are of this order, not exact. A token piece is declined where pass 1 meets it (1.2 µs when
  the token comes first). The parse also allocates a copy of the body and a value for each member;
  the decision allocates nothing.
- **Limits** (the packet's findings file, kept outside the repository, gives the readings). What D-87
  states as its limits still holds. The handler's own strict parse of a signup body admitted by the
  allowance is not changed. A 16-byte piece of the id anywhere in the body declines it, as above. The
  `test_strict_parses` count is exact only while requests do not overlap, as in the focused case that
  reads it; it can only over-count.
- **Tests.**
  - `src/api/correlation.rs`, fourteen unit tests (D-87's nine, one changed, and five new): every body
    shape (well-formed; the member twice, the token first or second; padded to the limit with white
    space, before the member and inside another member; not JSON: cut short, single quotes, a form,
    the token alone; a fraction; an out-of-range integer; the token written with `\u` escapes; the
    member's name and the token's hex escaped; escaped and not JSON; nested in another member; the
    member's value an array or an object; the token alone, quoted; in another member, also beside a
    `NaN`; escaped in single quotes; the token's hex unquoted) with a 16-byte piece of the token, its
    hex and its last 128 bytes declined, and `trace-1`, a UUID and `x` adopted, and an empty body; the
    case where requirement 1 wins (the id's own text in the body, also escaped); a stray backslash
    before an unquoted token, or before it in a string, also with a `\u` escape inside the piece,
    hiding none of it; the agreement with D-87 on
    accepted bodies; and the cost test above. D-87's test now expects an ordinary id adopted
    on a refused body.
  - `tests/postgres/w7.py`, case `w7_credentials`, step `correlation_secrets`, every case it had kept,
    and added: the last 128 bytes of a token on a signup padded to 2 000 000 bytes (declined); an
    ordinary id on five refused signup bodies, each carrying a live token (empty, cut short, a
    duplicated member, a fraction, an out-of-range integer), each echoed in the header, the body and
    one access line, with no audit record and the same error as the same body with no id; then, with
    the API restarted at an allowance of one signup a minute and the control file present, a signup
    within the allowance (one strict parse, echoed, audited) and, past it, an ordinary id on a
    well-formed body and on a 2 MiB body (each echoed, 429, the same error as with no id but for the
    retry delay), an id with 40 bytes of its body's token and the last 128 bytes of an issued token in
    a body with the member twice (each declined as the other secret cases are); each request past the
    allowance caused no strict parse. The API is then restarted with the ordinary parameters. The
    count cannot pass while the decision parses: any parse in the decision is counted in the same line,
    and on the base each of those requests counts one (run `red1` below).
- **Runs, 2026-12-06,** on base `61b619c` plus this change before commit (the tested files are those
  of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo
  1.97.0 and a systemd 262 user manager. Every cargo command used a cargo home of the packet's own,
  offline, whose crate registry links the user's existing one, as in D-87; nothing was fetched.
  - `nix develop --command bash tools/check.sh` exited 0 in 96.9 s on this change (`c7-check`); it
    runs every unit test, these fourteen included. On earlier copies `c2-check`, `c4-check`,
    `c5-check` and `c6-check` exited 0; `c1-check` and `c3-check` exited 1 at `cargo fmt --check` on this change's own
    lines, formatted with `rustfmt` each time; nothing else changed between them and the next run.
  - `nix develop --command cargo test --locked --lib api::correlation` exited 0 (fourteen tests;
    `u19-api`, 14.7 s with its build), and the fourteen passed again in the optimized cost run
    below. Earlier copies: `u1-api`, `u4-api`, `u7-api`, `u11-api` and `u14-api` exited 0,
    `u6-api` exited 101 on a compile error of an intermediate copy. `python3 -m py_compile
    tests/postgres/w7.py` exited 0.
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base commit> <base checkout>`,
    exited 0 (`p8-pincheck`). Beside D-87's checks (the lock, the pin constants, every pinned
    citation, the public-text and path scans, the header read in one module and the decision called
    once, in `connection`), it checks that `src/api/correlation.rs` outside its tests names no parser,
    that this record cites WIR-4, WIR-12, API-7, API-28, API-36 and SEC-3 at the pin, and that D-87
    points here. `p1-pincheck` exited 1 on its own pattern, which matched `copy_from_slice`
    (narrowed); `p2-pincheck` to `p7-pincheck` exited 0 on earlier copies of the records.
  - The cost figures above come from `u20-cost-release` (its command above, exit 0, 16.8 s with its
    build). Earlier copies of the decision or of the test measured otherwise and were replaced:
    `u2-cost-debug` (unoptimized), and `u3-cost-release` to `u18-cost-release`, all optimized (those
    named `-api` ran the unit tests unoptimized; `u18-cost-release` ran the cost test alone).
  - The focused case, `python3 tests/postgres/harness.py --phase w7 --case w7_credentials --seed
    20261205` in a capped user unit with port base 25500 and its harness root on the plain disk,
    exited 0 in 104.7 s on this change (`f7`, host load 28). On earlier copies `f3` (111.4 s), `f4`
    (84.1 s), `f5` (75.2 s) and `f6` (97.8 s) exited 0. `f1` exited 1 on a fault of the first copy of the test (it
    required a correlation id in a successful signup's body, which has none); `f2` exited 1 at a
    deposit of the case's earlier steps refused `overloaded` (503) at the checkout bound under host
    load 31, a stop of a kind D-86 records, and `f3` is its one rerun. Another project's listeners in
    the port range delayed `f5` and the driver runs below; nothing of theirs was touched.
  - Red runs, in a clone of the base with only the test changes applied (the focused case, the
    test-hook counter and its line, and the unit-test module with a test-only shim mapping `carries`
    to the base's decision): the unit tests exited 101 with five of fourteen failing at their own
    assertions (`red-unit4`, this change's tests, five of fourteen: an ordinary id not adopted on a
    refused body, on a body with a stray backslash, nor in the cost test's escaped body, and an id
    found in another member of a JSON body adopted); the agreement test passed there, as it should.
    `red-unit` to `red-unit3`, with the tests of earlier copies, did the same (four of thirteen,
    then five of fourteen). The focused case exited 1 in 109.5 s at the new assertion, naming ten problems
    (`red1`): the five ordinary ids on refused bodies replaced, and the strict parses counted as two
    for the admitted signup and one for each of the four signups past the allowance.
  - The live driver makes the caller's journey over HTTP against the checkout's own harness, with a
    signup allowance of 30 writes per source per 10 minutes, and reads the lines the API process it
    started printed. Each signup is sent with its `X-Correlation-Id` and once more with none: a
    well-formed signup with a fresh UUID; five refused bodies, each carrying a live token, with their
    own ordinary ids (empty, cut short, a duplicated member, a fraction, an out-of-range integer); a
    well-formed signup whose id carries 16 bytes of its token; the member twice, a made-up value and an
    issued token in either order, with the token's last 128 bytes as the id; a signup padded with
    1.1 MB of white space whose id carries 40 bytes of its token; then signups with no id until the
    allowance answers 429, and past it an ordinary id and an id with a piece of its body's token. In
    failing mode it requires each of the five refused bodies' ids to be replaced, the token-carrying
    ids before the allowance declined, and no 16-byte piece of any of the run's admission tokens in a
    reply of the journey or a line the API printed. In passing mode it requires the ordinary ids
    echoed in the header, the error body and the access line, every token-carrying id declined (a
    generated id, the same in the body, the id sent in no reply and no line), no token piece in a
    reply, and neither any of the run's secrets nor any token piece in anything the API printed, read
    after the last request and again after the API stopped (in failing mode the token-piece scan is
    repeated after the API stopped too). In both modes it requires each status equal to the expected
    one and to the same request's with no id; a refusal's whole body the same apart from its
    correlation id (and a 429's retry delay, which both replies must carry as a positive integer) and
    holding only the error; a successful
    signup's body with the same members, status and disclosures; one access line per request; and one
    audit record for each successful signup and none for a refused one. The driver is not a file of
    this repository. Each run is its own capped user unit, whose command is
    `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode and
    `python3 -I <driver> <candidate checkout> <out>` in passing mode, where `<driver>` is the packet's
    driver and `<out>` a new run folder that receives `summary.json`; one deadline of 1200 s bounds the
    run, and its cleanup runs also on a timeout or a stop. Development runs on this change before
    commit, with the current driver:
    - failing mode on the base, from a checkout with no build output: verdict pass, 51 checks,
      96.9 s, the checkout clean afterwards (`d7`);
    - passing mode on this change: verdict pass, 58 checks, 109.5 s (`d10`; the driver is the same
      as in `d7` and `d9`, which do not run this change's code);
    - passing mode on the base: verdict fail, 5 of 58 checks failed (the five ordinary ids on refused
      bodies replaced), 55.5 s (`d9`), which shows the checks can fail.

    Earlier copies of the driver, or of this change, gave the same three verdicts (`d1` to `d6`,
    `d8`).
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing mode
    on a clean checkout of the commit that holds this change). They are made after this record was
    written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `u1-api` to `u20-cost-release`, `c1-check` to `c7-check`, `p1-pincheck` to
    `p8-pincheck`, `f1` to `f7`, `red-unit` to `red-unit4`, `red1`, the driver folders `d1` to `d10`,
    and `b1` and `a1`.
- **Added iteration time.** The per-iteration check runs the W7 phase, and `w7_credentials` is in it.
  The step now takes 2.5 s of the case in `f7` (2.1 to 2.5 s in `f3` to `f6`; from the last event of
  the step before it to its own last event), against at most 1.3 s for D-87's step: about one second
  more, for two API restarts, seventeen more signups (one of 2 MB, one of 2 MiB) and six token
  requests. The case's wall time (75.2 to 111.4 s here, against 45.0 to 58.5 s in D-87's runs on a
  less loaded host) is dominated by building and setup. The per-iteration check stays under its
  20-minute limit.

### D-89. The signup scan follows every reading of the body's escapes

**Project decision 2026-12-06 (pvr-93xq).** "pvr-93xq stays open at P1 and is your very next packet,
ahead of pvr-864l." The defect, left open at priority 1 at D-88's last review round, at the base
`6c0a0f4`: in D-88's two decoded readings a `\u` written just before an admission token's hex digits
is taken with the first four of them as one `\uXXXX` escape. With a second `\u` escape inside the same
16-byte piece, the body as written does not hold the piece (the second escape splits it), neither
decoded reading holds it (each took the piece's first four digits), and the member comparison does
not either, so an id equal to that piece was adopted, echoed and printed on a signup the handler
refuses without consuming the token. The same was shown with the token written outside a string. A
reading recorded with D-88, that no JSON reading of such a body carries the token, was not accepted as
a reason to leave it: the id is adopted, echoed and printed on a body the server refuses, which is
wrong behaviour on a reachable path. D-88 had already repaired two neighbours of the same family (a
stray backslash before a token, also with a `\u` escape inside the piece), so this record states the
family and closes it. The pin and the specification are unchanged; no migration, no new dependency.

- **The clauses.**
  [WIR-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L51):
  "the server adopts it or generates one (`API-28`)".
  [API-28](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L1276):
  the identifier "MUST appear in the operation record and in every log line emitted while handling the
  request".
  [SEC-3](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L34):
  "No credential … may appear in a log line".
  [WIR-12](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L450)
  gives the signup body and
  [WIR-49](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L418)
  the token ("a keyed authenticator over its issue instant and a server-chosen nonce").
  [API-36](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L534):
  "Enrolment MUST be rate-limited".
  [API-7](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L172):
  an unauthenticated caller "MUST NOT be able to make the server do parsing or policy work". No pinned
  clause says what a signup body carries when its escapes can be read more than one way, or when it
  is not JSON (the packet's findings file, kept outside the repository, gives the readings); this
  record takes every reading below, as the decision above requires.
- **The requirements,** D-88's three, unchanged and in their order: no secret adopted; bounded work
  before the allowance; an ordinary id adopted. This record repairs a hole in the first without giving
  up the second.
- **The property.** Read the signup body's bytes left to right, and at each backslash either take it
  for itself (one byte; the bytes after it are then read on their own, so a backslash after it makes
  its own choice) or, where it starts a JSON escape, decode that escape as a JSON string decodes it: a
  `\u` only with four hex digits after it, as one UTF-16 unit, and `\b`, `\f`, `\n`, `\r`, `\t`, `\"`,
  `\\` and `\/`. For every such reading, if 16 consecutive bytes of the caller's id occur in the bytes
  the reading gives, the id is declined. This holds inside or outside a string, under any quoting and
  in any body shape. D-88's three readings are three of these (every backslash for itself; every
  escape decoded, left to right; `\u` escapes alone decoded); the defect was a fourth, which takes the
  stray `\u` for itself and decodes the second escape. The property is stated per backslash, not per
  escape sequence, so that a backslash taken for itself leaves the next one free: D-88's `\u`-only
  reading did that (the first backslash of `\\u0074` for itself, then `\u0074` decoded), and a family
  stated per sequence would not hold that reading and would adopt ids D-88 declines. The id is
  printable ASCII (D-87), so a decoded character outside ASCII, a surrogate pair joined or not, or a
  lone surrogate, can be no part of a piece.
- **How the scan meets it.** `api::correlation::carries` reads the body in at most three passes:
  - Pass 1, `written`, unchanged: a 16-byte piece of the id in the body as written (the reading that
    takes every backslash for itself), and whether the body holds a backslash. Without one there is
    no other reading and pass 2 does not run.
  - Pass 2, `readings`, new, in place of D-88's two decoded readings: every reading at once. Every
    reading can reach every byte (a backslash for itself, then the next byte), so the readings at a
    byte differ only in what they gave before it. One set of lanes, one per prefix of the id, keeps
    what matters of all of them: lane `j` is the longest run, shorter than 16 bytes, that ends what
    some reading arriving at this byte has given and equals the last bytes of the id's first `j`
    bytes. Each byte given updates every lane at once: a run grows into the next lane where the id's
    next byte is that byte, and ends everywhere else. At a backslash that starts an escape, the
    readings that decode it give its character from the same lanes and land two or six bytes on, where
    their lanes join those of the readings arriving there by the bytes in between, lane by lane, the
    longer run kept: a longer run serves every continuation that a shorter run ending in the same lane
    serves. A run that reaches 16 bytes is a piece of the id that some reading gives, and the id is
    declined. A decoded character outside ASCII gives one byte no id holds, which ends every run as
    its UTF-8 bytes would.
  - Pass 3, `Members`, unchanged: D-87's whole comparison of every `admission_token` member's string.
- **Bound.** At most three passes over the body (four in D-88), none of them a JSON parse. Pass 2
  reads each byte once and at most six bytes ahead at a backslash; per byte it updates the lanes once
  for the byte for itself and once more at a backslash that starts an escape, and joins at most two
  sets of lanes; it never tries a choice one by one. Its lanes have a fixed width of 128, the longest
  id, whatever the id's length, so its work is linear in the body with that width as the constant
  factor. Memory beyond the body is fixed: pass 2 adds about 1.5 KiB on the stack (two sets of lanes,
  eight sets waiting for escapes that land ahead, the id padded to 128 bytes and its mask) beside
  D-88's 10 KiB. Nothing is allocated.
- **Cost** (run `u9-cost-release`: `nix develop --command cargo test --release --locked --lib
  api::correlation -- --nocapture --test-threads=1`, all seventeen unit tests optimized, one at a time,
  host load 17 to 20 from other work; each figure the fastest of three timings). The decision for an
  ordinary id reads the whole body; beside it the strict parse of the same body, and in brackets
  D-88's figures for the same case (`u20-cost-release`, host load 30 to 49):
  - padded with white space to the limit (2 097 152 bytes): 2.12 ms against 3.27 ms (D-88: 2.77 ms
    against 2.94 ms);
  - white space before the member: 2.11 ms against 2.72 ms (2.12 against 3.02);
  - a long string in another member, before the token (2 097 151 bytes): 4.36 ms against 2.40 ms
    (5.03 against 2.52);
  - white space, then the token: 2.11 ms against 2.70 ms (2.13 against 2.87);
  - another member's text, then the token: 4.35 ms against 2.39 ms (5.84 against 2.52);
  - 184 006 small members (2 097 130 bytes): 9.19 ms against 94.82 ms (9.47 against 82.34);
  - an open string of `\u` escapes, then the token (2 097 147 bytes, not JSON, so all three passes):
    26.82 ms against 5.47 ms (9.33 against 8.66).

  The worst bodies for pass 2, new in this record, each with a 128-byte id whose runs reach 15 bytes
  and never 16, so every byte updates all the lanes and nothing ends early:
  - every byte a backslash (2 097 152 bytes; each starts a `\\` escape, so each byte has two lane
    updates and two joins): 66.49 ms against a strict parse of 1.57 ms;
  - `\u0061` escapes back to back in a string (2 097 152 bytes): 25.94 ms against 5.31 ms;
  - `\u005c` (a backslash) escapes back to back (2 097 150 bytes): 31.72 ms against 1.59 ms.

  Pass 2 costs more than D-88's two readings on bodies full of escapes: about three times on the
  `\u` body, and up to about 40 times the strict parse of the same body on the backslash body. The
  worst figure, 66 ms, stays below the strict parse's own worst body of the same size measured here
  (95 ms for 184 006 members), which a source within its allowance can already ask for. A body
  without a backslash costs what it cost in D-88. The parallel run of the same tests
  (`u8-cost-release`, without `--test-threads=1`) gave the worst bodies 50.50, 19.68 and 23.47 ms;
  figures of one case varied between runs on this host by up to three times (a long string in
  another member: 12.56 ms there, 4.36 ms here), so they are of this order, not exact.
- **What is newly declined.** An id is now declined when 16 of its bytes occur only in a reading
  that takes one backslash for itself and decodes another escape within the same 16 bytes; D-88's
  three readings never mixed choices that way. The smallest examples (unit test
  `a_piece_of_a_reading_that_mixes_choices_is_declined`): on the 21-byte body `\u0061\u0062cdefghijk`,
  the ids `\u0061bcdefghijk` (the first escape for itself, the second decoded) and `a\u0062cdefghijk`
  (the other way round); and on `\u0061bcdefghijk\u006c` the id `u0061bcdefghijkl`, which holds no
  backslash. Each shares 16 bytes with a reading of its body, the case D-88 states where requirement
  1 wins over requirement 3, and each is still adopted on the same text written plainly. A body
  without the id's own text declines nothing new: every id of D-88's unit tests and focused case that
  D-88 adopts is adopted. Escaped backslash text (pvr-kdew, a separate open bead, not repaired here)
  now declines a few more ids than in D-88: on `{"note":"\\u0074race\/request-01"}`, whose JSON text
  is `\u0074race/request-01`, the id `trace/request-01` is declined, from the reading that takes the
  first backslash for itself and decodes both `\u0074` and `\/`; D-88 adopted it.
- **Limits** (the packet's findings file gives the readings). What D-87 and D-88 state as their limits
  still holds. A piece of a token that no reading of the body holds is adopted: an id that straddles a
  `\u` written into the token, which every reading holds as written or as the escape it starts (the
  strict parser decodes it too), or a token split by any other byte; that is D-87's limit for a secret
  the request does not carry. The property protects only what a reading of the body gives; it does
  not decode a token twice (a `\u` escape whose digits are themselves written with escapes is not
  an escape in any reading, nor for the strict parser). Nor does it fold letter case: a token whose
  signature is written in upper-case hex, which `Admission::consume` accepts (the open bead
  pvr-s51b), is matched by no pass, since every pass compares bytes exactly, as in D-87 and D-88, so
  an id holding a lower-case piece of it is adopted; that request does carry the token.
  (Note, 2026-12-06: D-91 closes pvr-s51b. `consume` now accepts a signature only as issued, in
  lower-case hex, so such a request carries nothing the server accepts as a token and is refused; an
  id holding a lower-case piece of it is still adopted, which D-91 records as an instance of D-87's
  limit.)
- **Corrected sentences.** The comment in `src/api/correlation.rs` and D-88's sentence that the
  `\u`-only reading shows a token's characters, with nothing around them able to hide one, claimed
  more than the scan did. The comment is replaced with the property above; D-88's sentence keeps its words, followed by a
  dated note pointing here, and D-88's bound by a pointer to the three passes.
- **One decision point, unchanged.** `adopted` is still called once in `connection`; every other rule
  of D-87 and D-88 is unchanged.
- **Tests.**
  - `src/api/correlation.rs`, seventeen unit tests (D-88's fourteen, kept and passing, and three new):
    - `a_stray_escape_before_a_tokens_hex_hides_none_of_it`: the bead's case (a stray `\u` before a
      made-up token's signature, a `\u` escape of its fifth character, the id the signature's first
      16 bytes: declined; `trace-1` adopted) and the pull request's example outside a string; then
      864 neighbours: the stray before each of the four digit groups of a piece at the start of the
      token's secret text (its nonce), in its middle (the signature's start) and at its end; a stray
      `\u`, an upper-case `\U` (no JSON escape: its backslash stands for itself in every reading, and
      the piece is still found by the reading that decodes the second escape), or a stray `\n`,
      `\"`, `\\` or `\/`; then a `\u` escape of the piece's fifth or last byte, or one of those
      two-character escapes written inside the piece; in a string and outside one. In each, every
      16-byte piece of the token that some reading gives is declined (and where the second escape is
      the token's own character, the piece after the stray is one of them), and `trace-1` and a UUID
      are adopted;
    - `a_piece_of_a_reading_that_mixes_choices_is_declined`: the newly declined examples above;
    - `every_token_piece_some_reading_gives_is_declined`, the property over generated bodies with a
      fixed-seed generator in the test (no new dependency): 600 bodies, each a made-up token whose
      characters are written as themselves or as `\u` escapes in either case, with stray backslashes,
      stray `\u` and `\U` and stray two-character escapes at one of five densities, in one of five
      body shapes. A reference in the test follows every choice at every backslash one by one and
      shares no code with pass 2. Every one of the 78 600 token pieces is tried: the 14 280 that some
      reading gives are each declined, every eighth of those one byte short and ended by `~` (which no
      reading gives) is adopted, and five ordinary ids are adopted on every body. It takes 0.43 s
      optimized (`u9-cost-release`) and 10.3 s unoptimized (`u7-api`).
    - The cost test also times the three worst bodies above; unoptimized (the repository's check) it
      times each body once and runs the worst ones at a sixteenth of the limit, which checks the same
      answers.
  - `tests/postgres/w7.py`, case `w7_credentials`, step `correlation_secrets`, every case it had kept,
    and added: the bead's case (a stray `\u` before an issued token's signature and a `\u` escape of
    its fifth character, in a string) and the same outside a string, each with the signature's first
    16 bytes as the id, on a body the handler refuses (400) without consuming the token; each is
    declined like the other secret cases (a generated id, the same in the error body, the id in no
    reply, no line the API printed and no row) and has no audit record.
- **Runs, 2026-12-06,** on base `6c0a0f4` plus this change before commit (the tested files are those
  of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo
  1.97.0 and a systemd 262 user manager. Every cargo command used a cargo home of the packet's own,
  offline, whose crate registry links the user's existing one, as in D-87; nothing was fetched.
  - `nix develop --command bash tools/check.sh` exited 0 on this change (`c4-check`, on the tree as
    committed; `c1-check` to `c3-check` on the same code before the records were finished); in
    `c1-check`
    its library tests, these seventeen among them, took 12.83 s, against 11.60 s for the base's fifty
    in the same command on the base (`c0-base-check`, exit 0, 39.3 s).
  - `nix develop --command cargo test --locked --lib api::correlation` exited 0 (seventeen tests;
    `u7-api`, 14.4 s with its build); earlier copies: `u2-api` and `u6-api` exited 0, `u1-api` exited
    101 on two assertions of the first copy of the new tests, written the wrong way round. `python3 -m
    py_compile tests/postgres/w7.py` exited 0.
  - The cost figures come from `u9-cost-release` (exit 0, 1.8 s); `u8-cost-release` ran the same
    without `--test-threads=1` (exit 0). `u3-cost-release` to `u5-cost-release` measured earlier copies
    of pass 2: the first, whose lane update the compiler did not vectorize, took 453 ms on the
    backslash body, and was replaced.
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base commit> <base checkout>`,
    exited 0 (`p5-pincheck`, on the tree as committed; `p2-pincheck` to `p4-pincheck` exited 0 on
    earlier copies of this record, and `p1-pincheck` exited 1 on an earlier copy that quoted the
    corrected phrase).
    Beside D-88's checks, it checks that this record cites WIR-4, WIR-12, WIR-49, API-7, API-28,
    API-36 and SEC-3 at the pin, that D-88 points here after its corrected sentence, and that neither
    `src/api/correlation.rs` nor this record repeats that sentence.
  - The focused case, `python3 tests/postgres/harness.py --phase w7 --case w7_credentials --seed
    20261205` in a capped user unit with port base 25500 and its harness root on the plain disk,
    exited 0 in 92.8 s on this change (`f1`, host load 18).
  - Red runs, in a clone of the base with only the test changes applied (the focused case, and the
    unit-test module after the base's code): the unit tests exited 101 with three of seventeen failing
    at their own assertions (`red-unit1`: the bead's case adopted; an id of a reading that mixes
    choices adopted; a token piece that a reading gives adopted in the property test); the fourteen of
    D-88 passed there. The focused case exited 1 in 62.4 s at the new assertion, naming exactly the
    two new cases as adopted, returned and printed (`red1`).
  - The live driver makes the caller's journey over HTTP against the checkout's own harness, with a
    signup allowance of 40 writes per source per 10 minutes, and reads the lines the API process it
    started printed. Each signup is sent with its `X-Correlation-Id` and once more with none: a
    well-formed signup with a fresh UUID; five refused bodies, each carrying a live token, with their
    own ordinary ids; a well-formed signup whose id carries 16 bytes of its token; the bead's case in
    a string and outside one, the stray `\u` four digits further in, and `\n` in place of the stray
    `\u`, each with the piece as its id; an ordinary id on each of those four bodies; then signups
    with no id until the allowance answers 429, and past it an ordinary id and the bead's body and id.
    In failing mode it requires the bead's case to be adopted, echoed and printed (the defect). In
    passing mode it requires every token-carrying id declined (a generated id, the same in the body,
    the id sent in no reply and no line), the ordinary ids echoed in the header, the error body and
    the access line, no 16-byte token piece in any reply (the signups that exhaust the allowance
    included), and neither any of the run's secrets nor any token piece in anything the API printed,
    read after the last request and again after the API stopped. In both modes it requires each
    status equal to the expected one and to the same request's with no id, a refusal's whole body the
    same apart from its correlation id (and a 429's retry delay) and holding only WIR-9's error object
    (kind, message, retryable, details), a successful signup's body with the same members, and, for
    each request and for the same request with no id, its own access line (no line under its id that
    no reply of the run accounts for) and one audit record for a successful signup and none for a
    refused one; the signups with no id that exhaust the allowance are checked the same way and kept
    in its record. Its record replaces every secret and every 16-byte piece of the run's tokens before
    it is written. The driver is not a file
    of this repository. Each run is its own capped user unit, whose command is `python3 -I <driver>
    <base checkout> <out> --expect failing` in failing mode and `python3 -I <driver> <candidate
    checkout> <out>` in passing mode, where `<driver>` is the packet's driver and `<out>` a new run
    folder that receives `summary.json`; one deadline of 1200 s bounds the run, and its cleanup runs
    also on a timeout or a stop. Development runs on this change before commit, with the current
    driver:
    - failing mode on the base, from a checkout with no build output: verdict pass, 63 checks, 69.5 s,
      the checkout clean afterwards (`d10`);
    - passing mode on this change: verdict pass, 90 checks, 84.4 s (`d9`);
    - passing mode on the base: verdict fail, 13 of 90 checks failed (the pieces in steps 4, 5, the
      first neighbour and past the allowance adopted, echoed and printed), 79.1 s (`d11`), which shows
      the checks can fail.

    Earlier copies of the driver gave the same three verdicts (`d3` to `d8`; `d1`, passing mode on
    this change, too); `d2` (failing mode on the base) failed on a fault of the first copy, which
    counted two access lines for one request where the base adopts the same id twice.
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing mode
    on a clean checkout of the commit that holds this change). They are made after this record was
    written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `u1-api` to `u9-cost-release`, `c0-base-check` to `c4-check`, `p1-pincheck` to
    `p5-pincheck`, `f1`,
    `red-unit1`, `red1`, the driver folders `d1` to `d11`, and `b1` and `a1`.
- **Added iteration time.** The per-iteration check runs the repository's check and the W7 phase,
  `w7_credentials` included. The check's library tests took 1.2 s longer than the base's in the same
  command (12.83 s against 11.60 s); the longest new test, the property test, runs beside the others.
  The focused case's step gains two signups of a few milliseconds each. The per-iteration check stays
  under its 20-minute limit.

### D-90. The operator's possible-loss report input is redacted where the report is built

**Project decision 2026-12-06 (pvr-864l).** "Do pvr-jlid and pvr-hf92 together as the next packet,
then pvr-864l as the packet after it." The defect, at the base `7e3e55c`: establishing a recovery
incident kept the operator's lower and upper unknown-reason strings and any `reporting_input` value
verbatim (`recovery::reporting_evidence`), stored them in the incident row, and the recovery tool
printed the incident and put it in the `recovery_loss_report` trace (and the engine and the API in
their `recovery_startup_decision` lines), with no redaction step; only the evidence reference was
restricted to a safe syntax. An operator whose report input holds a credential had it stored and
printed in the clear. The pin and the specification are unchanged; no migration, no new dependency.

- **The clauses.**
  [SEC-3](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L34):
  "No credential … may appear in a log line, an operation result, an error message, or a stored
  metadata blob. Redaction (`DOM-6`) MUST be applied on the write path, so that a later change to
  the read path cannot expose what was stored in the clear."
  [SEC-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L39)
  applies redaction to provider responses, successful or not.
  [DOM-6](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/01-domain-model.md#L91):
  a key whose lowercased form contains `password`, `secret` or `private_key`, or equals `token`,
  `api_key`, `authorization` or `credential`, has its value replaced with a redaction marker,
  "recursively through objects and arrays. This list is a floor, not a ceiling."
  [STO-54](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L1689)
  defines the possible-loss report, its "incident-keyed evidence references" and unknown endpoints,
  and "Continuations reuse the persisted endpoints and evidence unchanged";
  [STO-56](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L1504)
  the incident row, whose `history_evidence_ref` "identifies retained evidence or the unknown-endpoint
  reason" (line 1539 at the pin). No pinned clause requires the operator's text to be kept verbatim:
  what the establishing transaction persists, redacted, is what continuations reuse unchanged.
- **One place.** `recovery::reporting_evidence` (`src/recovery.rs`) is where the report's evidence
  is built, once, from the operator's reporting file, before the row is inserted; the recovery tool's
  output, the `recovery_loss_report` trace, the engine's and the API's startup lines and any database
  error about the insert all take the report from that value or from the row. The operator-supplied
  fields on this path and what each gets:
  - `lower_unknown_reason`, `upper_unknown_reason` (kept): the text rule below;
  - `reporting_input` (kept, any JSON): DOM-6's key rule, then the text rule on every string value
    and every object key, recursively through objects and arrays;
  - `reference` (kept, also as `history_evidence_ref`): unchanged when it is safe as before (ASCII
    letters, digits and `-_/.:`, 1 to 256 bytes) and holds no credential form; otherwise, as before
    for an unsafe reference, `unknown/<incident id>`. It is never partly rewritten;
  - `lower`, `upper`, `incident_id` of the file (not kept): they only decide the boolean
    `invalid_certificate_input`, computed from the input as before; any other member is not read;
  - outside the file, the event and predecessor ids (UUIDs, refused before the report is built, the
    refusal naming at most one character), the interval and gap (integers) and the expected restore
    instant (compared, not kept; a value the database cannot read is repeated in its refusal, which
    is preexisting and outside this record: a follow-up of the packet).
- **The key rule** is the repository's existing one, `wire::redact` (`src/wire.rs`), used unchanged:
  its marker `[redacted]` replaces the value of any key DOM-6's list matches, in any letter case,
  at any depth, inside arrays too. The rule is not written a second time.
- **The text rule**, `wire::redact_text`: each credential in a form the service issues (D-87: spending
  tokens `pvd_s_` and recovery credentials `pvd_r_`, both the stem and 64 hex characters, and
  admission tokens `pvd_a_<unix time>.<64 hex>.<64 hex>`) is replaced by `[redacted]`, in any letter
  case and also when cut short: `pvd_s_` or `pvd_r_` with its hex part, and `pvd_a_` with its digits,
  `.` and nonce part, then `.` and its signature part when the nonce is whole. A hex part counts
  with at least 16 hex digits (D-87's 16-byte piece) and ends at the issued 64. Only those bytes are
  replaced; what follows is kept (`.checkpoint`, or `failed` right after a whole token's 64
  digits), and `pvd_` that starts no such form (`pvd_backups`, `pvd_s_backup`, `pvd_a_2026`,
  `pvd_s_` followed by a space) is ordinary text, kept byte for byte. The stem constant is the one
  D-87's decision uses, now kept in `src/wire.rs`. The
  repository's redaction of provider responses (`wire::redact` at `provider.rs` and in stored
  results and errors) recognises no form in text, so there is none to add from it. A key that held a
  credential form and now equals another key of its object gets the smallest free suffix ` (2)`,
  ` (3)` …, in the order of the original keys, so no value is lost; keys without a credential form
  keep their text.
- **Unchanged.** The incident's meaning: its lower and upper bounds (still null here), the unknown
  reasons' presence and order (the defaults when a reason is absent or empty are the same text), the
  evidence reference, the report's members and structure, and every field that is not
  operator-supplied (`incident_id`, `finite_duration_established`, `invalid_certificate_input`,
  `certificate_support`, step marks, supersession, times). A report with no credential key and no
  credential form is built byte for byte as before. A matching continuation still reuses the
  retained row unchanged. Nothing stores or prints a digest, a length or a signature of the clear
  input; the test harness's own hash of the tool's output covers what the tool printed, which is
  the redacted row. The recovery tool, the engine, the API and the migrations are unchanged.
- **Limits** (the packet's findings file, kept outside the repository, gives the readings). Not
  recognised, and kept as supplied: a secret of another system written in free text with no
  recognisable form (a database password, a cloud key, a signed URL); an operator token (accepted,
  [API-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L135),
  but with no prefix, and the recovery tool holds no operator token to compare with); an issued
  credential's hex written without its stem, or fewer than 16 of its hex digits after the stem;
  a credential in another encoding; and a value under a
  key DOM-6's floor does not list (`spending_token`, `apikey`), unless the value is in an issued
  form. The pinned text does not settle whether SEC-3 asks for more. A reference that holds a
  credential form loses the whole reference (the incident's own `unknown/` one stands in), not only
  the credential, because a reference with a marker in it no longer names anything. Incident rows
  established before this change keep what they stored and are printed as stored; there is no
  migration here (a follow-up of the packet).
- **Tests.**
  - `src/recovery.rs`, nine unit tests of the evidence builder, with secrets made up for each run
    (`auth::secret`): a credential-keyed value at the top level, nested in an object and inside an
    array (two depths); keys in another letter case; credential forms inside string values (all three
    forms, upper case included, a token cut short, and the bytes after each kept: a full stop,
    `.checkpoint`, `_tail`); a credential form inside each reason string; keys holding credential
    forms renamed without losing a value; a reference holding a credential form replaced by the
    fallback; and an input with none of these, but with `pvd_` that starts no form in a reason, a
    value, a key and the reference, built byte for byte as the code before this change builds it.
  - `tests/postgres/w7.py`, case `w7_reporting`, new last step `reporting_redaction`: one more
    promotion and incident established through the real recovery tool with a reporting file whose
    `reporting_input` holds made-up secrets under `token`, a nested `db_password`, an array's
    `credential` and `Authorization`, whose reasons each hold a made-up spending token (one in upper
    case), and whose JSON holds a made-up recovery credential inside an ordinary string; then the
    recovery runs on (prepare, engine, API) and the processes stop. It requires that none of the
    seven secrets is in any incident row or in any file of the run's root but the operator's own
    input files: the recovery tool's output and error streams and its trace logs, every engine's and
    API's output, the database servers' logs, the harness's command log and events. It then requires
    the stored report to equal the supplied one with the marker in place of each secret, the tool's
    establish output and every `recovery_loss_report` trace of the incident to carry that report,
    unknown bounds and step 3 reached. Secrets are reported by position only.
- **Runs, 2026-12-06,** on base `7e3e55c` plus this change before commit (the tested files are those
  of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo
  1.97.0 and a systemd 262 user manager. Each command ran in a capped user unit.
  - `nix develop --command cargo test --locked --lib -- recovery:: wire:: api::correlation::` exited
    0 in 50.5 s (thirty tests: the nine new `recovery::tests`, the four `wire::tests` and the
    seventeen `api::correlation::tests`; `u3-units`). Earlier copies of the change passed it too
    (`u1-units`, `u2-units`).
  - `nix develop --command bash tools/check.sh` exited 0 in 44.1 s (`c3-check`; on earlier copies
    `c1-check` and `c2-check`). `python3 -m py_compile tests/postgres/w7.py` exited 0.
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base commit> <base checkout>`,
    exited 0 on this text (`p8-pincheck`) and on every earlier copy but the first (`p2-pincheck` to
    `p7-pincheck`); `p1-pincheck` exited 1 on a blank line this change removes in
    `src/api/correlation.rs`, which the check now treats as it treats a comment. It checks
    `spec-lock.json` and the pin constants against the pin, that every pinned citation in
    `docs/conformance-map.md` and `docs/decisions.md` lands on an existing line (and, in this record,
    on the requirement its link names), that DOM-6's key list is written once in `src/` and the text
    redaction is called outside `src/wire.rs` only inside `reporting_evidence`, that the recovery
    tool, `src/api/operator.rs` and `src/api/audit.rs` are unchanged and `src/api/correlation.rs`
    changes only where its stem comes from, the public-text rules, and that this record names the
    three prefixes and the marker.
  - The focused case, `python3 tests/postgres/harness.py --phase w7 --case w7_reporting --seed
    20261206` in a capped user unit with port base 25500 and its harness root on the plain disk,
    exited 0 in 116.8 s on this change (`f3`); the new step took 3.9 s of it (from the step before's
    last event to its own), with nothing found in the 107 places it read. Earlier copies passed in
    110.0 s (`f1`, step 4.1 s) and 148.8 s (`f2`, step 3.7 s).
  - On the base with only the test changes applied (the new step and the unit-test module, nothing
    else): the unit tests exited 101 with eight of the nine failing at their own assertions, each
    showing the clear value where the marker was expected, and the byte-for-byte test passing
    (`red3-units`, 31.2 s; `red1-units` and `red2-units` the same with earlier copies of the unit
    tests); the focused case exited 1 in 112.7 s at the new step's first assertion, naming all seven
    secrets in the incident rows, the tool's establish and prepare output, its trace log, the
    engine's and the API's output, the command log and the harness events (`red1`; the focused step
    has not changed since).
  - The live driver runs the operator's journey against the checkout's own harness: three times a
    promotion, a replacement standby and the real recovery tool's `establish` with a reporting file,
    then `prepare`, the engine and the API: an ordinary report, with `pvd_` that starts no
    credential form (`pvd_s_backup`, `pvd_a_2026`) in a reason, a value, a key and its reference, and
    values of each JSON type; one whose `reporting_input` holds made-up secrets under credential keys
    (top level, nested, in an array, two keys in other letter cases); and one whose reasons hold
    made-up spending tokens (each case) and whose JSON holds a made-up recovery credential in an
    ordinary string, once followed directly by `failed`. It reads the incident rows, the output and
    error streams of every `recovery` command, the tool's trace logs and the output of every engine
    and API the run started. In failing mode it requires each secret of reports 2 and 3 in the clear
    in that incident's row, in what the tool printed for it and in its `recovery_loss_report` trace.
    In passing mode it requires none of the secrets in any row, any tool output or any trace line,
    and reports 2 and 3 stored, printed and traced as supplied with the marker in place of each
    secret. In both modes it requires report 1's operator fields exactly as supplied, type for type
    (what the base keeps), and traced as stored; what the tool printed for each report's `establish`
    and `prepare`, as the raw bytes it wrote, to be exactly the incident row as the database held it
    right after each command, as the tool renders JSON; every `recovery`
    command to exit 0; each incident's state and non-operator fields equal to report 1's; and the
    supersession chain. Its record replaces every secret before it is written. The driver is not a
    file of this repository. Each run is its own capped user unit, whose command is
    `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode and
    `python3 -I <driver> <candidate checkout> <out>` in passing mode, where `<driver>` is the packet's
    driver and `<out>` a new run folder that receives `summary.json`; one deadline of 1200 s bounds
    the run, build included, and its cleanup runs also on a timeout or a stop. Development runs on
    this change before commit, with the current driver:
    - passing mode on this change: verdict pass, 21 checks, 222.4 s (`d12`);
    - failing mode on the base, from a checkout with no build output: verdict pass, 22 checks,
      198.9 s, the checkout clean afterwards (`d13`);
    - passing mode on the base: verdict fail, 7 of 21 checks failed (reports 2 and 3 stored, printed
      and traced in the clear, and the secrets in the rows, the tool's output and the trace lines),
      175.5 s (`d14`), which shows the checks can fail.

    Earlier copies of the driver gave the same verdicts (`d1` to `d3`, `d5`, `d7` to `d11`; the copy
    before `d12` compared the raw bytes of the `establish` output only). `d4` (passing mode) failed on
    a fault of its copy of the driver, which
    compared the tool's output with the database's own text of the row instead of the tool's
    rendering of it. `d6` (failing mode on the base) passed every check but is not counted: another
    project's processes were listening inside the run's port range when its cleanup checked.
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing mode
    on a clean checkout of the commit that holds this change). They are made after this record was
    written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `u1-units` to `u3-units`, `c1-check` to `c3-check`, `p1-pincheck` to `p8-pincheck`,
    `f1` to `f3`, `red1-units` to `red3-units`, `red1`, the driver folders `d1` to `d14`, and `b1`
    and `a1`.
- **Added iteration time.** The per-iteration check runs the repository's check and the W7 phase,
  `w7_reporting` included. The check gains the nine unit tests, which the test runner reports as
  finishing at once (0.00 s in `red3-units`). The focused case gains one promotion, one establishment
  and one recovery pass, 3.9 s in `f3` (3.7 to 4.1 s across `f1` to `f3`). The per-iteration check
  stays under its 20-minute limit.

### D-91. An admission token is accepted only in the spelling it was issued in

**Project decision 2026-12-06 (pvr-s51b).** "Run pvr-s51b (accept lower-case signatures only) as the
packet right after pvr-864l, ahead of pvr-q3xj." The defect, at the base `b4e883b`: an admission token
is `pvd_a_{time}.{nonce}.{signature}`, and `Admission::issue` writes the signature as 64 lower-case hex
characters, but `Admission::consume` decoded it two characters at a time with
`u8::from_str_radix(.., 16)`, which also reads upper-case hex and a leading plus sign (`+f` as `0f`).
A signup whose body wrote an issued token's signature in upper case, one letter of it in upper case, or
a `+` for the leading zero of a two-character group was accepted and spent the token. The
correlation-id scan (`api::correlation::carries`) compares bytes exactly, so an id equal to a
lower-case 16-byte piece of such a signature was adopted, echoed and printed on a request that carried
a token the server accepted. The pin and the specification are unchanged; no migration, no new
dependency.

- **The clauses.**
  [API-32](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L365):
  the signup "carries an admission token (`API-33`, `WIR-49`)".
  [API-33](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L384):
  "`POST /v1/enrol` without a valid, unexpired, unused token is refused. The token MUST be a keyed
  authenticator over its issue instant and a server-chosen nonce" (lines 409 to 411 at the pin).
  [WIR-49](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L418)
  says the same of the token it issues.
  [WIR-12](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L450):
  "absent, expired, unknown or already spent is `invalid_request`, and the message MUST NOT say which".
  [API-7](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L839),
  its enrolment bullet: "The admission token MUST be checked before any other validation of the body".
  [API-36](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L534):
  the nonce set is held in memory only, unchanged here.
  [SEC-3](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L34):
  "No credential … may appear in a log line". No pinned clause prescribes the signature's letter case
  or requires a respelled token to be accepted; the token is the authenticator the server wrote. The
  readings the pinned text leaves open are in the packet's findings file, kept outside the
  repository, and under **Limits** below.
- **The rule.** `Admission::consume` accepts a token only when its signature is exactly what `issue`
  writes for the same data: 64 bytes, each `0` to `9` or `a` to `f`. Any other signature (upper-case
  hex, a `+` or a `-`, a space, a non-ASCII character of the same byte length, anything else
  `from_str_radix` tolerated or not) is refused with the same `invalid_request` error, "invalid
  admission token", that an unknown, expired or spent token gets (WIR-12: the message does not say
  which). The check runs before the MAC is checked and before the spent-nonce set is touched, so the
  refusal consumes nothing: the token as issued stays valid and is accepted afterwards, once. One
  spelling per credential: the other credentials compare the exact bytes they are given, with one
  older exception in how a header value is trimmed (below).
- **Every part of the token, after this change.** The token is read in `consume` (`src/auth.rs`):

  | Part | How it is read | Second spelling accepted | Unit test case |
  |---|---|---|---|
  | Stem `pvd_a_` | `strip_prefix`, exact bytes | none | the stem in upper case, one letter of it in upper case, a space before it |
  | Time | the text before the first `.`, read by `parse::<i64>`, which reads `+t` and `0t` as `t` | none: the MAC is over the data (`{time}.{nonce}`) as written, so a `+`, a leading zero or a space fails it | a `+` before the time, a leading zero, a space before it |
  | Nonce | the text between the first and the last `.`, 64 bytes, under the MAC as written | none | the nonce in upper case, a space after it |
  | Signature | the text after the last `.`: 64 bytes of `0`-`9` and `a`-`f` (new), then decoded and verified | none (before this change: upper-case hex and a leading `+`) | wholly in upper case, one letter in upper case, a `+` or a `-` for the leading zero of a group, a space, a leading space, a non-ASCII character of the same byte length |
  | Separators | `rsplit_once('.')` for the signature, `split_once('.')` for the time | none: a second dot, a comma for a dot, or anything after the signature becomes part of the nonce or the signature and fails its length, its alphabet or the MAC; nothing is ignored | a second dot before the nonce, a comma for the first dot, a space, a line break or one more hex digit after the signature, a tail after another dot, the token twice |

  The signup body is a JSON text, and the handler gives `consume` the decoded value of its
  `admission_token` string; a `\u` escape is JSON's way of writing the same value, not a spelling the
  token accepts, and the value must still be the issued bytes.
- **The other credentials.** Each is compared by a digest of the exact bytes of the header value it
  is read from, and none is changed here:
  - spending token: `State::authenticate` (`src/api/mod.rs:232`) takes the `Authorization` value after
    the exact prefix `Bearer `, and looks up and compares in constant time the SHA-256 digest of those
    bytes against the tenant's stored digest;
  - recovery credential: `State::revoke` (`src/api/mod.rs:259`), the same, against the stored
    recovery digest;
  - operator token: `Authority::authenticate` (`src/api/operator.rs:40`), the same, against the
    digest of each configured token.

  `http::read` (`src/http.rs:44-50`) folds header names, refuses a duplicated header and trims white
  space around a header value (D-79 already refuses an operator token that ends with white space).
  Space and horizontal tab there are HTTP's framing of the value. But the header block is decoded as
  UTF-8 (`src/http.rs:31`) and trimmed with `str::trim`, which removes every character with the
  Unicode `White_Space` property. That includes U+00A0, U+3000, vertical tab, form feed, and a bare
  carriage return or line feed inside the header line. So each of the three credentials has a second
  accepted spelling: the credential followed, or the whole value preceded, by such a character.
  `Authorization: Bearer <token>` followed by U+00A0 authenticates as the token. This is older code,
  and the task leaves it unrepaired. It is recorded as a follow-up of the packet, with its smallest fix
  (trim space and horizontal tab only). The correlation-id decision compares ids against the same
  trimmed value, so it prints nothing new. The admission token is not affected: it is read from the
  JSON body, which is not trimmed. The scheme is matched exactly (`Bearer `), so `bearer `
  authenticates nothing; that is one spelling fewer, not one more, and is not changed here.
- **Unchanged.** `issue`, the token's form and its length (146 bytes); a token as issued is accepted
  exactly as before, with the same statuses, one consumption, the same expiry and capacity rules and
  API-33's order (expiry judged after waiting for the spent lock); the refusal's error; the order of
  checks in the signup handler (the allowance, the strict parse, then `consume` before any other
  validation of the body). The correlation-id scan (`src/api/correlation.rs`) is not changed, nor any
  other rule of D-87, D-88 or D-89.
- **What remains, and why it is D-87's limit.** A signup whose token's signature is written in upper
  case is now refused and the token stays valid. An id equal to a lower-case 16-byte piece of that
  signature is still not found by the scan, which compares bytes exactly, and is still adopted, echoed
  and printed, now on a refused signup. Example (focused case, run `f1`): a body
  `{"admission_token":"pvd_a_<time>.<nonce>.<SIGNATURE IN UPPER CASE>"}` with the first lower-case
  16 bytes of the signature that hold a letter as its `X-Correlation-Id` is refused 400 with the
  invalid-token error and no audit record; the reply's `X-Correlation-Id` and error body carry the id
  sent, the API's access line prints it, and no row stores it; the token as issued is then accepted.
  This is an instance of D-87's stated limit, a secret with no recognisable form that the request does
  not itself carry: the refused body carries nothing the server accepts as a token. The same holder can
  send the same piece as the id of a request with an empty body and have it adopted and printed, today
  and before this change. The repair's shape was settled by the project's standing procedure for such
  questions before the change was written, choosing among `consume` alone (this record), `consume` and
  a scan that folds hex letter case, and the scan alone. The reasons recorded for this shape:
  - It removes the cause. With one spelling per credential, as the spending and recovery tokens
    already have in the bytes they are compared on (the header trimming above aside, which the scan
    shares), every exact-byte comparison the scan makes is right by construction, and the reason
    D-89 gave for this gap ("that request does carry the token") no longer holds.
  - Folding letter case in the scan would not close the gap: the token's holder can already have a
    lower-case piece printed through any request with an empty body, which no fold stops; a fold
    would still miss the `+` spelling; it would also decline ordinary ids that match unrelated body
    text only after folding; and it would make the signup scan differ from the exact comparison of
    spending and recovery tokens (`shares`), break the unit test that compares `carries` with that
    comparison, and require D-89's property and cost figures to be measured again.
  - Against it: the piece printed now belongs to a token that is still valid. Only the token's holder
    can cause that, and the holder can already do it through any request. A client that by mistake
    writes its signature in upper case while sending a lower-case piece of it as its id still gets the
    piece echoed and printed, which a fold would have blocked.
- **Limits** (the packet's findings file, kept outside the repository, gives the readings).
  - What D-87, D-88 and D-89 state as their limits still holds, and the case above is one of D-87's.
  - API-33 does not define "valid" beyond the authenticator. This record reads a valid token as the
    string the server issued, not any text some decoder turns into a correct authenticator, a reading
    without a limit. The pinned text does not settle it either way.
  - WIR-49's and WIR-12's fixture token (`pvd_a_` and 40 characters in both letter cases, no dots)
    differs from the form this repository issues; that form is older than this record and unchanged.
    If the fixture fixes an alphabet with both cases, letter case is significant in the token, which
    is what an exact comparison does.
  - The one case-insensitive hex comparison in the pinned text, DOM-14's image digest, is not about a
    credential and does not apply.
- **Tests.**
  - `src/auth.rs`, two unit tests beside the five of API-33 (kept and passing):
    `s51b_signature_accepted_only_as_issued` (sixteen issued tokens accepted, each signature 64
    lower-case hex characters; then each of the signature cases in the table, each on a fresh issued
    token, refused with exactly the error `pvd_a_1.2.3` gets, after which the token as issued is
    accepted once and then refused as used; for the upper-case, one-letter and `+` cases the test first
    shows that the code before this change read the spelling as the issued signature) and
    `s51b_every_part_of_the_token_has_one_spelling` (the stem, time, nonce and separator cases in the
    table, the same way; the two time cases are first shown to be read by `parse::<i64>` as the issued
    number). Every case is tried before the assertion, which names each case that failed.
  - `tests/postgres/w7.py`, case `w7_credentials`, step `correlation_secrets`, every case it had kept,
    and added: a signup whose token's signature is written in upper case with an ordinary id (400, the
    id echoed in the header, the error body and one access line, the same reply as the same body with
    no id, no audit record), then the same token as issued with an ordinary id (200, one audit record);
    and the same respelling of another token with an id equal to a lower-case 16-byte piece of its
    signature (400 with the error a made-up token gets, no audit record), then that token as issued
    (200, one audit record). What the reply, the lines and the rows show for that id is recorded in the
    event `w7_correlation_respelled_observed` and required of nothing. The new assertion, on the
    refusals and on the tokens staying valid, runs before the step's assertion on ordinary ids.
    (2026-12-07: the case's evidence holds no piece of a token: it records that request's access line
    and audit records as counts, and the harness archives its trace lines with the adopted id
    withheld.)
- **Runs, 2026-12-06,** on base `b4e883b` plus this change before commit (the tested files are those
  of this change). The tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo
  1.97.0 and a systemd 262 user manager. Every command ran in its own capped user unit; every cargo
  command used a cargo home of the packet's own, offline, whose crate registry links the user's
  existing one, as in D-87; nothing was fetched.
  - `nix develop --command cargo test --locked --lib auth:: -- --nocapture` exited 0 (seven tests;
    `u2-auth`, 17.6 s with its build); `u1-auth` exited 0 on the first copy of the two new tests, which
    stopped at the first case that failed and were rewritten to try every case.
  - `nix develop --command bash tools/check.sh` exited 0 in 46.1 s (`c1-check`, 64 library tests);
    the same command on the base exited 0 in 50.2 s (`c0-base-check`, 62 library tests).
    `python3 -m py_compile tests/postgres/w7.py` exited 0.
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base commit> <base checkout>`,
    exited 0 (`p6-pincheck`, on this record as it stands; `p2-pincheck` to `p5-pincheck` exited 0 on
    earlier copies). Beside D-89's checks of the lock, the pin constants, every pinned
    citation and the public text, it checks that this record cites API-32, API-33, API-36, WIR-12,
    WIR-49 and SEC-3 at the pin, that D-89 keeps every line it had and points here, that D-87, D-88
    and D-90 are unchanged, that `src/api/correlation.rs`, `src/api/mod.rs`, `src/api/operator.rs`,
    `src/api/audit.rs`, `src/wire.rs` and `src/http.rs` are unchanged, and that `Admission::issue` is.
    `p1-pincheck` exited 1 on an earlier copy of D-89's note, which had changed the line before it,
    and on D-88's pattern `wire::` in `src/api/correlation.rs`, which the base already matches with
    D-90's import of a constant; the pattern is narrowed to `wire::parse`.
  - The focused case, `python3 tests/postgres/harness.py --phase w7 --case w7_credentials --seed
    20261205` in a capped user unit with port base 25500 and its harness root on the plain disk,
    exited 0 in 97.0 s on this change (`f1`, host load 19).
  - Red runs, in a clone of the base with only the test changes applied (the focused case, and the
    unit-test module after the base's code): the unit tests exited 101 with one of seven failing at its
    own assertion (`red-unit2`: `s51b_signature_accepted_only_as_issued`, naming exactly the
    upper-case, one-letter and `+` cases as accepted and spending the token; the other cases and the
    test of the other parts passed there, as they should); `red-unit1`, with the first copy of the
    tests, failed at the first of those cases. The focused case exited 1 in 88.7 s at the new
    assertion (`red1`): the respelled signups answered 200 and both tokens as issued then 400.
  - The live driver makes the caller's journey over HTTP against the checkout's own harness, with a
    signup allowance of 200 writes per source per 10 minutes, and reads the lines the API process it
    started printed. Each signup is sent with its `X-Correlation-Id` and once more with none (where the
    request spends or respells a token, the same request with a second token of its own): a token as
    issued with a fresh UUID; a token as issued whose id is a 16-byte piece of its signature; a made-up
    token, for the invalid-token error; a signature wholly in upper case; the same with a lower-case
    16-byte piece of it as the id; one letter in upper case; a `+` for the leading zero of a group
    (tokens are asked for until one has such a group, at most 40); and after each of those four, the
    same token as issued. In failing mode it requires the four respellings accepted (200, a tenant, one
    audit record), the upper-case piece echoed and printed, and each token as issued then refused. In
    passing mode it requires the four respellings refused with 400 and the very error the made-up token
    gets, with no audit record; each token as issued then accepted with its audit record; the first id
    echoed and the piece of a token as issued replaced by a generated id that is in no reply and no
    line; none of the run's secrets in anything the API printed; and no 16-byte piece of any token it
    sent, in either letter case, in any reply or line, but that case's own id in its own reply and as
    the correlation id of its own access line, both only when its reply's `X-Correlation-Id` is that
    id, read after the last request and again after the API stopped. It records what that id got and requires nothing of
    it. In both modes it requires each status equal to the expected one and to the same request's with
    no id, a refusal's whole body the same apart from its correlation id, which every refusal must carry
    equal to its reply's `X-Correlation-Id`, and holding only WIR-9's error object, a successful
    signup's body with the same members and, in both replies, a spending token and a recovery
    credential whose digests are the ones the reply's tenant row stores (read only) and which
    authenticate through their own HTTP paths with nothing changed (a balance read with the spending
    token refused `not_activated`, as for any pending tenant; a revocation with the recovery
    credential and a body the handler refuses, refused `invalid_request`), each request's own access
    line, one audit record for a
    successful signup and none for a refused one, and every ordinary id echoed in the header, the error
    body and the access line. Its record replaces every secret and every 16-byte piece of every token it
    sent, in either letter case, before it is written. The driver is not a file of this repository.
    Each run is its own capped user unit, whose command is `python3 -I <driver> <base checkout> <out>
    --expect failing` in failing mode and `python3 -I <driver> <candidate checkout> <out>` in passing
    mode, where `<driver>` is the packet's driver and `<out>` a new run folder that receives
    `summary.json`; one deadline of 1200 s bounds the run, and its cleanup runs also on a timeout or a
    stop. Development runs on this change before commit, with the current driver:
    - failing mode on the base: verdict pass, 58 checks, 65.6 s (`d11`);
    - passing mode on this change: verdict pass, 64 checks, 58.3 s (`d10`; each of the twelve
      credential probes refused `not_activated` and `invalid_request`);
    - passing mode on the base: verdict fail, 41 of 64 checks failed (each respelling accepted with
      its audit record, each token as issued then refused, and the upper-case case's id printed on an
      accepted request), 90.4 s (`d12`), which shows the checks can fail.

    Earlier copies of the driver gave the same three verdicts.
    - The first (`d1` to `d3`) did not yet require the two secrets in a successful signup's replies,
      and allowed that case's own id in every reply and line.
    - The second (`d4` to `d6`) required the secrets by their form only, and allowed the id in every
      line under it.
    - The third (`d7` to `d9`) did not yet send the secrets to their own paths, and allowed the id in
      its access line whether or not the reply had adopted it.

    No run made the probes meet a credential that fails; that they can fail rests on the two
    handlers' code cited above.
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing mode
    on a clean checkout of the commit that holds this change). They are made after this record was
    written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's
    run folders `u1-auth` and `u2-auth`, `c0-base-check` and `c1-check`, `p1-pincheck` to
    `p6-pincheck`, `f1`,
    `red-unit1`, `red-unit2`, `red1`, the driver folders `d1` to `d12`, and `b1` and `a1`.
- **Added iteration time.** The per-iteration check runs the repository's check and the W7 phase,
  `w7_credentials` included. The check gains the two unit tests; its library tests took 13.02 s in
  `c1-check` against 11.73 s for the base's in `c0-base-check`, a difference within what host load moves
  (the five API-33 tests' waits dominate both). The focused case gains five signups, one signup with a
  made-up token and two token requests (one more, at most twenty more, for each issued token whose
  signature's first 16 bytes hold no letter, about one run in two thousand), each held 50 ms by the
  test parameters' admission delay. It was not timed on its own; by that bound it adds a fraction of a
  second, and at most about 1.1 s of admission delay. The per-iteration check stays under its 20-minute limit.

### D-92. No stored row needs the pre-D-87 correlation-id redaction while no kept database predates D-87

**Project decision 2026-12-07 (pvr-q3xj).** "Record the short decision: no deployment exists, and a
new one starts from an empty database, so no stored row needs the redaction. Close pvr-q3xj with it,
docs and tracker only, no migration. Make the record state the condition plainly, so it is re-opened
if a deployment ever runs a pre-D-87 build against kept data. pvr-1kth stays open on its own merits."
The pin and the specification are unchanged; no code, no migration, no test.

- **The case.** Before D-87 (commit `61b619c`, whose base is `79df133`) the API adopted any printable
  `X-Correlation-Id` of up to 128 bytes, a caller's own spending token, recovery credential or
  idempotency key included, and stored it in `provisiond.operations.correlation_id`
  (`migrations/0001-core.sql:50`). The operation view returns that column
  (`provisiond.operation_views`, `migrations/0002-local-service.sql:56`), so a detail read, a listing
  and a matching replay of an operation written by such a build still return the stored id; D-87
  changed only what is adopted from then on, and its limits state this case. The view, id included,
  is also copied into a receipt's stored response: a customer's create (`src/api/mod.rs:1056`) and
  delete (`src/api/operator.rs:792`) and an operator's resolution (`src/api/operator.rs:641`), which
  an operator's replay under the same key returns as stored (`src/api/operator.rs:542-544`).
- **The facts it rests on.**
  - No deployment exists. The repository states that it is "a reduced internal prototype, not a
    conforming service" that "must not be exposed as a public provisiond service, pointed at real
    provider accounts, or given real funds" (`docs/scope.md:7-8`), and lists separate-host deployment
    rehearsal and production operator runbooks as not attempted (`docs/scope.md:18`). That no build
    has ever been deployed with data that is kept is the project's statement: a repository cannot
    show an absence.
  - Every run of the service so far is a local test run whose database the run creates and removes.
    The repository shows how: each harness invocation makes a new private root
    (`tests/postgres/harness.py:92`), bootstraps its own primary and standby there from `initdb`
    (D-3), and after its assertions removes the data directories it registered
    (`tests/postgres/harness.py:484-493`); the recorded W8 local release journey, which ran an older
    build and then a newer one against one database, checked afterwards that its owned data was gone
    (`evidence/w8/live.json`, `cleanup`). A run whose cleanup fails leaves its directories for
    inspection (`tests/postgres/harness.py:491`), and no later run opens them. That no other run
    exists is the project's statement.
  - A new deployment starts from an empty database built by the current migrations: `initdb` leaves no
    component schema or row (D-3), and `migrate` builds the schema on a fresh database (D-20). So no
    row written by a build before D-87 exists, or will be carried into a new deployment.
- **The decision.** No migration and no redaction step is written. pvr-q3xj is closed by this
  record, as its acceptance allows: "a recorded decision says no deployed data needs the repair".
- **The condition: when this decision is re-opened.** It holds only while no database that is kept
  (served, copied, or restored from a backup) has ever been written by a build before D-87. A build
  before D-87 is one whose source does not hold D-87's rule: `79df133`, the base of the change that
  introduced D-87 as the bead and D-87 give it, and every commit before it. A build of a commit that
  contains `61b619c`, D-87 as merged (`git merge-base --is-ancestor 61b619c <commit>` succeeds), is
  not one. For a build of any other commit, such as `e6628e0`, the change's own commit before it was
  merged, tell by its source: D-87 introduced `src/api/correlation.rs`, which `79df133` does not have
  (`git cat-file -e <commit>:src/api/correlation.rs` fails without it); a build without it, or whose
  commit is not known, counts as before D-87. **If a deployment ever runs such a build against data
  that is kept, or is found to have run one, this decision is re-opened, and the repair below is owed
  before that data is served again by any build.** How to tell:
  - by the build: the commit of every build that has written to the database, from the deployment's
    own records. The service cannot tell: D-87 added no migration, so the schema history (`1/1` to
    `5/5`) and every binary's schema check are the same before and after it
    ([release procedure](release.md), steps 5 and 6);
  - by the rows: an id the D-87 rule declines by its credential stem, found read-only with
    `position('pvd_' in lower(correlation_id)) > 0` on `provisiond.operations`, or
    `position('pvd_' in lower(response_body->>'correlation_id')) > 0` on
    `provisiond.idempotency_records`. No build since D-87 stores such an id, so any row that matches
    was written before it. Finding none does not show that no such build ran: an id that holds a
    secret without the stem looks like any other.
- **The repair that would then be owed** (from pvr-q3xj; a description only, nothing of it is
  written). A one-time redaction under D-20's rules for separate acknowledged offline migrations
  (applied by `migrate` with every component stopped, one acknowledged transaction with its history
  row, forward only; STO-13) of every stored correlation id that the D-87 rule would decline by the
  service's credential stem (`pvd_` in any letter case, at any position): in
  `provisiond.operations.correlation_id` and in the receipt copies above, in
  `provisiond.idempotency_records.response_body` (rows there may be updated, never deleted:
  `migrations/0002-local-service.sql:40`). The replacement value is the repair's to choose. Its
  verification, from the bead: a row seeded with a correlation id that carries the spending-token stem
  is read, listed and replayed without it (an operator's replay of a resolution receipt included).
  Its limit: an id without the stem (an issued credential's hex alone, a piece of a bearer, a secret
  of another system) cannot be recognised from the row, because the request it came with is not
  stored, and it stays. Lines the older build printed with the id (its events files and journal,
  D-83's audit lines) are not rows, and the repair does not reach them.
- **Not decided here.** Incident rows established before D-90, which may hold the operator's report
  input in the clear (pvr-1kth), stay an open follow-up on their own merits.
- **Sources.** The project decision above, 2026-12-07; the bead pvr-q3xj and its acceptance, quoted
  above; and the pinned clauses as they stand.
  [SEC-3](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/07-security-requirements.md#L34):
  "No credential … may appear in a log line, an operation result, an error message, or a stored
  metadata blob. Redaction (`DOM-6`) MUST be applied on the write path".
  [API-28](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L1276)
  and [WIR-4](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/13-wire-contract.md#L51),
  D-87's clauses: the id is in the operation record, and the server adopts the caller's or generates
  one. [STO-13](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L1604):
  every release is offline and its migrations forward-only, by `migrate`, which the repair above
  would follow. No pinned clause requires rows already stored to be rewritten whatever the deployment
  state (the packet's findings file, kept outside the repository, gives the reading).

### D-93. Each pool sets aside one checkout for every periodic component that draws from it

**Project decision 2026-12-07 (pvr-x13z).** "Size the pools as STO-55 says: workers or requests plus
one per background pass. Include the test showing a background pass gets a connection while every
worker holds one, plus the usual live test. One bounded product packet". The defect, at the base
`66c7b76`: `src/entry.rs` built the engine's store with a write pool of the worker count and a read
pool of one, and every other process's store with one and one; the engine's reconciliation loop ran
beside the workers on the same write pool, and the API's housekeeping and funding watcher beside its
requests on the same read and write pools, with no checkout counted for them. With every worker
holding its checkout, a reconciliation pass was refused at the checkout bound until the Store-retry
bound was spent, and the engine stopped; a housekeeping or funding-watcher pass holding the API's one
write checkout made a customer's write request answer `overloaded`. The pin and the specification are
unchanged; no migration, no new dependency, no new setting.

- **The clauses.**
  [STO-55](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L291):
  "The engine's pool holds one connection per worker plus one per periodic component that runs in the
  engine process (`OVR-17`); each `api` replica's pool holds one per admitted request plus one per
  periodic component on its rows; `OPS-47`'s lock connection is outside both. Pool sizing reserves
  consumer checkouts within a running process"; a component "MUST NOT hold two transactions at once
  and MUST NOT hold a transaction open across a provider, rail or rescue-host call"; "The deployment
  MUST state the engine's worker count and each replica's read and write request concurrency
  (`OVR-19`); the pools are sized from them"
  ([line 307](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L307));
  and its first list item, "The pool is `api`'s concurrency bound, and a refusal happens before any
  transaction"
  ([line 310](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L310)).
  [OVR-17](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L272)
  names the components without a caller and assigns each a module; "A module is not a process"
  ([line 320](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L320)).
  [OVR-18](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L341):
  "Sustained database unavailability and connection exhaustion MUST be alarmed (`STO-55`)".
  [OVR-19](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L366)
  registers the engine worker count, the API's read and write request concurrency, the pool checkout
  bound and the connection-exhaustion alarm threshold
  ([lines 435 to 439](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L435)).
  [OPS-47](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/03-operation-lifecycle.md#L135):
  the startup lock is taken "on a connection outside the pool"
  ([line 146](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/03-operation-lifecycle.md#L146)).
  [DOM-17](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/01-domain-model.md#L700)
  with its `overloaded` row
  ([line 643](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/01-domain-model.md#L643)):
  "The replica obtained no store connection within the checkout bound; refused before any
  transaction", 503.
  [STO-7](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L169)
  sets the store timeouts, which this record does not change.
- **The consumers of each pool** (file and line at this record's change):

  | Process (store) | Pool | Consumer | Kind | Where |
  |---|---|---|---|---|
  | engine (`entry::local_engine_store`) | write | the workers: claim, execution and record transactions, one at a time per worker | stated: worker count, `PROVISIOND_WORKERS`, default 3 | `src/engine.rs:106` (worker permits), `src/engine.rs:541` (claim) |
  | engine | write | the reconciliation loop: OPS-27's resolution sweep, OPS-33's negative release and OPS-32's account sweep, one transaction at a time; its reads are inside those transactions | periodic (one) | `src/bin/engine.rs:71`, `src/engine/reconciliation.rs:251`, `:256` |
  | engine | read | the workers' preflight reads (D-12's one compatibility read checkout, shared, with retries) | stated: 1 | `src/engine/dispatch.rs:34`, `:52` |
  | engine | read | none periodic: the reconciliation loop does not read through it | - | - |
  | engine | neither | OPS-15's startup pass and the recovery quarantine: once, in `Engine::start`, before the dispatch and reconciliation loops start | not periodic; uses the workers' share | `src/engine.rs:94` |
  | engine | neither | OPS-47's startup lock, the commit observer and the generation advance: dedicated sessions made by the pool's connection manager outside both pools | outside the pools | `src/store/component.rs:226`, `:273`, `:306`, `:318`; `src/store/mod.rs:1004` |
  | API (`entry::local_api_store`) | read | requests: authentication and every read (`Store::value`, `destination_value`) | stated: 1 | `src/api/mod.rs:239` |
  | API | write | requests: every write transaction (`Component::begin`) | stated: 1 | `src/api/mod.rs:309`, `:483`, `:670` |
  | API | read and write | housekeeping: API-34's time-to-live sweep and STO-14's retention; a freeze read and a work probe, then one transaction | periodic (one) | `src/api/mod.rs:1689`, `:1694`, `:1705`, `:1715` |
  | API | read and write | the funding watcher: the settlement watcher (STO-30 to STO-32) and the halted-invoice cancellation; a binding or invoice read, then one transaction per credit or cancellation | periodic (one) | `src/api/funding.rs:103`, `:47`, `:82`, `:227`, `:243` |
  | API | neither | startup work before the listener (the recovery decision, the rail replay, the operator credential check) | not periodic; uses the requests' share | `src/api/mod.rs:1383` onwards |
  | migrate, recovery, test probes (`entry::local_store`, `Store::new`) | read, write | one-shot work; no periodic component runs in them | stated: 1 and 1 | `src/bin/migrate.rs:12`, `src/bin/recovery.rs:61` |

  OVR-17's other components (the meter, rate derivation and re-derivation, provider billing recording,
  the solvency check, the exhaustion sweep, LDG-64's canceller, the offer-listing refresh and
  STO-42/43's retention) are not built in this prototype; the offer-listing refresh is `pvr-e0vd`.
- **The sizes.** `src/entry.rs` states the local profile's numbers where the profile is defined:
  `DEFAULT_WORKERS` 3, `ENGINE_READS` 1, `API_READ_REQUESTS` 1 and `API_WRITE_REQUESTS` 1, and lists the
  periodic components each process runs with the pools they draw from (`ENGINE_PERIODIC`,
  `API_PERIODIC`). `entry::pool_sizes` computes each pool as the stated number plus one per listed
  component that draws from it:

  | Process | Read pool | Write pool | Before |
  |---|---|---|---|
  | engine, `PROVISIOND_WORKERS` unset | 1 (1 + 0) | 4 (3 workers + 1) | 1 and 3 |
  | engine, `PROVISIOND_WORKERS=n` | 1 | n + 1 | 1 and n |
  | API | 3 (1 request + 2) | 3 (1 request + 2) | 1 and 1 |
  | migrate, recovery, test probes | 1 | 1 | 1 and 1 |

  The engine's startup check against `max_connections` (`src/store/component.rs:276`) adds its pools'
  sizes as before: 1 + 4 + 3 = 8 at three workers (7 before). The local connection budget of D-6 becomes
  engine 7 steady and 8 at startup, API 6, against 21 ordinary connections (24 less 3 reserved); with the
  offline migrator and its waiting runner (2) that is 16, leaving 5 for operator, fixture and
  replication-test headroom. D-6's table keeps its measured values as the record of its day; these
  replace its pool rows for the local profile.
- **The mechanism: a reservation inside one ordinary bounded pool.** Each pool (`store::Partition`) is
  one deadpool pool of `stated + periodic` connections and two semaphores, the stated share and the
  periodic share. A store handle checks out for one of the two: the ordinary handle
  (`Store::sized`, `Store::new`) for workers, requests, startup and tools; the periodic handle
  (`Store::periodic`, `EngineDatabase::periodic_component`) for the periodic components. A checkout
  first takes a permit of its handle's share, within the checkout bound, then a connection from the
  pool; the permit travels with the connection (`store::Checkout`) and is released after the
  connection returns to the pool or is discarded, including a sent COMMIT's retained checkout. So the
  ordinary consumers together never hold more than the stated concurrency, the periodic components
  never more than their reservation, and the pool never more than the sum: neither share can take the
  other's connections. The request after the stated number waits for its share and is refused at the
  same 250 ms bound before any BEGIN. The message names either the slot wait or the whole checkout
  deadline, depending on which expires first. The API answers either with `overloaded`. Housekeeping and the
  funding watcher get their periodic handles in `api::serve`, which refuses to start on a store that
  reserves fewer checkouts than the API's periodic components need; the engine's reconciliation pass
  uses the engine's periodic component. Rejected:
  - Enlarging the pools alone: a worker or request could take the added connection, and the API would
    answer `overloaded` only at three requests in flight instead of one.
  - Separate pools or dedicated sessions per periodic component: they meet the arithmetic, but each
    pool would no longer be sized as STO-55 states, the D-70 failure streaks and connection-budget
    check would have to count more pools, and dedicated sessions blur what is outside the pools, which
    STO-55 keeps for OPS-47's lock connection.
  - A new setting for the reservation: not needed; the sizes follow from the stated numbers and the
    profile's component list.
  - A priority queue in front of the pool: deadpool has none, and a waiting periodic component would
    still compete with requests for the same slots.
  All of it stays inside the accepted profile: ordinary bounded pools in each process, no external
  connection admission, no transaction pooling.
- **The alarm.** The D-70 failure streak per pool and its 2000 ms threshold and message are unchanged.
  One rule is added so that a reservation cannot hide what the alarm reported before it existed: in a
  streak in which an ordinary consumer was refused, a reserved checkout's success ends the streak only
  when the stated share has a free permit at that moment (`store::Streak`). While every stated
  checkout stays taken, refusals for 2000 ms with no ordinary success still alarm, as they did when
  the periodic components were refused with them; once the stated share frees, any success ends the
  streak, as any success did before, so a brief refused request whose hold ends is not alarmed (the
  first copy of this rule let only an ordinary success end such a streak, and the live driver's
  passing run `d6` printed an alarm after a 0.3 s read hold that the base does not print). And a
  streak in which a reserved checkout succeeded while the stated share was exhausted does not alarm
  at the threshold if the share has freed by then (`Streak::alarms`): on the base that component
  would have been refused too and retried, and succeeded, once the hold ended. Such a streak is then
  ended, as that success would have ended it, so the next failure starts a new streak and its own
  alarm timer (round 2's copy left it open, and later failures started no timer until a success). A
  streak of periodic failures alone ends on any success, as before.
- **Housekeeping's lock waits.** With its reserved checkout, housekeeping's transaction can now run
  beside a request's: a signup takes the same advisory lock (`src/api/mod.rs:502`) and holds it
  through its COMMIT, including the standby wait. On the base the one write checkout kept the two
  apart and the same schedule was a skipped tick at checkout; with the reservation housekeeping would
  wait 500 ms on the lock and its error would end the API (D-70: errors after transaction entry end the
  service). So a lock wait (SQLSTATE 55P03) or a deadlock (40P01) before housekeeping's COMMIT now skips
  the tick (`housekeeping_tick_skipped`, stage `transaction_lock`): the failed transaction's session
  is discarded and no COMMIT was sent. Every other error after transaction entry still ends the
  service as D-70 states; D-70's own text is not changed. On the signup's side (housekeeping is that
  lock's only other holder), the signup has obtained its connection, so the lock wait is answered as
  any failure after the checkout: 500 `internal`, retryable. DOM-17 and STO-55 keep `overloaded` for a
  request refused before any transaction (review round 2's copy answered `overloaded` here, and round
  3 found that against them). Its admission token is released, as the base's checkout refusal
  released it in the same schedule: the failed lock statement is the transaction's first, the session
  is discarded and no COMMIT is sent, so nothing was written. This narrows D-71's "all failures from
  BEGIN onward keep the code spent" for this one case, where nothing can have been written; D-71's
  own text is not changed.
- **STO-55's rule, read for the periodic components** (the rule that makes the arithmetic true, read
  only, nothing repaired): each holds at most one checkout at a time. The reconciliation loop's
  transactions go through one fenced component whose single permit allows one transaction at a time
  and refuses a provider call while it holds one (`Component::begin_entry`, `Component::external`,
  `src/store/component.rs`); it reads only inside its transactions. Housekeeping's freeze read and
  work probe each return their checkout before its one transaction begins, and it calls no provider or
  rail. The funding watcher makes its rail calls (`GET /settlements`, `POST /cancel`) through the same
  component permit with no transaction open, returns each read's checkout before its transaction
  begins, and holds one transaction at a time. No periodic component was found holding two checkouts
  or one across a provider, rail or rescue-host call, so the sizes count one checkout per component.
- **Unchanged.** The worker count setting and its default; the request concurrency (one read, one
  write per API replica); the checkout bound (250 ms) and every store timeout (statement 1000 ms, lock
  500 ms, idle transaction 1000 ms, call 2000 ms, check 3000 ms); the Store-retry budget (2000 ms); the
  alarm's threshold and message; every status and body of a request that is served or refused today,
  the `overloaded` refusal's included; the one read and one write checkout of migrate, recovery and
  the test tools, none of which runs a periodic component.
- **Limits** (the packet's findings file, kept outside the repository, gives the readings).
  - STO-55 speaks of one pool per replica; this repository has a read and a write pool. A component
    counts against each pool it draws from: housekeeping and the funding watcher read and write, so
    each API pool reserves two; the reconciliation loop writes only, so the engine's read pool reserves
    none. The pinned text does not settle which pool a component "on its rows" counts against.
  - The engine's read pool stays at D-12's one compatibility checkout for its workers' preflight reads;
    whether STO-55 asks for one per worker there is not settled here and not changed.
  - A loop that runs several of OVR-17's components one after another holds one checkout at a time and
    is counted once. When another listed component is built as its own loop, it adds its own entry to
    the profile's list.
  - Whether a refused request budget with a working reservation is "connection exhaustion" in OVR-18's
    sense is not settled; the alarm keeps firing in every case it fired before.
  - The reservation bounds checkouts inside one process. Residual backends and deployment-wide
    exhaustion are as STO-55 and D-70 already state.
  - The engine's components take one entry mutex (D-12's `Fence::entry`) across checkout, BEGIN and the
    generation read (`src/store/component.rs:82`). A worker whose entry waits, for its share or for that
    read's reply, delays the reconciliation pass's entry by as long; the reconciliation pass's own
    checkout bound starts after the mutex, so it is delayed, not refused. The mutex is older than this
    record and unchanged.
  - A request that meets a periodic component's lock now waits for it (up to the 500 ms lock timeout)
    where on the base it was refused `overloaded` at the checkout; the request after the stated number
    is refused as before. Past the lock timeout, on the per-tenant lock (1347572814) that the funding
    watcher and housekeeping hold through their COMMIT, the request is answered 500 `internal`
    (retryable) where the base answered 503 `overloaded`: that lock is also held by the engine in
    another process, where the base already answers 500 after the same wait, and the request cannot
    tell whose lock it met. The project decided on 2026-12-07 to keep this as a limit. STO-55 makes
    `overloaded` the answer to a request that obtains no connection within the checkout bound, before
    any transaction begins, and requires the sizing that now gives the request its connection; the
    base's 503 here came only from the pool being one connection short. A request that times out on a
    lock it meets after obtaining its connection is answered as on the base whoever holds the lock:
    500 `internal`, retryable (`as_error`, `src/api/mod.rs:101-115`, maps only a pool checkout error to
    `overloaded`). The candidate adds no new answer: one more holder can produce an existing one, and
    only when a periodic component's COMMIT is held past the lock timeout. So the stated concurrency
    and the `overloaded` answer at it are unchanged, and a request that now obtains its connection is
    answered as any request that holds one. Whether a lock timeout should be answered 500 at all is
    older than this record and left open. The signup's lock, held only by housekeeping, is repaired
    above.
- **Tests.**
  - `src/entry.rs`, unit test `pool_sizes_follow_the_stated_numbers`: the stated numbers, and the
    sizes of the engine (default and five workers), the API, a process without periodic components and
    a component that only reads.
  - `src/store/mod.rs`, unit tests `the_two_shares_reserve_their_checkouts` (with every permit of one
    share held, that share's handle is refused at the checkout bound while the other share's handle
    reaches the backend, for the read and the write pool, both ways; a store
    with nothing set aside has no periodic handle) and
    `a_reserved_success_ends_an_ordinary_refusal_streak_only_once_the_share_frees`.
  - `tests/postgres/w4_pools.py`, seven focused cases of the workflow phase, run as
    `python3 tests/postgres/harness.py --phase workflow --case <case>`; each API case tries every check
    before it asserts and names each check that failed:
    - `w4_pools_engine_periodic`: with the worker count's engine write checkouts held (the core
      probe's existing `pool_fill`), one more ordinary checkout is refused at the bound (passes on the
      base too), and a real reconciliation pass completes with no retry (fails on the base);
    - `w4_pools_engine_workers`: with a reconciliation pass held in its first transaction's COMMIT,
      every worker's checkout is obtained (fails on the base);
    - both engine cases first give any machine row without a meter seed the seed the product writes
      with every machine (`src/store/business.rs`, in the machine's own transaction): in the whole
      workflow phase they share the database with every earlier case, and `w4_balance_snapshot` copies
      a machine row by SQL without one, which the real reconciliation pass, reading all of it, met as
      "billable machine must have a seed" and stopped (see the runs);
    - `w4_pools_api_write`: with the stated write request held, one more is refused `overloaded`
      with no BEGIN forwarded (passes on the base too), and the funding watcher credits a settled
      deposit and housekeeping deletes an expired signup while it is held (fails on the base);
    - `w4_pools_api_read`: with the stated read request held, one more is refused `overloaded` (passes
      on the base too), and housekeeping's and the funding watcher's reads are forwarded with no skipped
      tick (fails on the base);
    - `w4_pools_api_served_write` and `w4_pools_api_served_read`: with housekeeping, then also the
      funding watcher, holding a write (read) checkout, a customer's write (read) request is served
      (fails on the base);
    - `w4_pools_housekeeping_lock`: with the harness's own database session holding the advisory lock
      a signup takes, for 2.5 s, housekeeping's tick with work is skipped at `transaction_lock` while
      the lock is held, the API process stays, and the pass completes once the lock is free; a signup
      sent while the lock is held is answered 500 `internal`, retryable, and its admission token is
      accepted once the lock is free (fails on the base, where housekeeping meets the same lock; fails
      on this change with the lock-wait skip disabled, where the API stops, and with the token's
      release disabled, at its token check).
    The core probe gains four commands (`dispatcher`, `reconcile`, `reconcile_start`,
    `reconcile_join`) that run the real reconciliation pass; they use only interfaces the base already
    has. `tests/postgres/w5_accounting.py` pins the engine's startup session count; its number changes
    from 7 to 8 and nothing else.
  - `tests/postgres/w4_round2.py`, case `w4_api_checkout` (D-70's skipped tick), changes its fault
    only. It produced housekeeping's checkout failure by holding the one customer read; with
    housekeeping's read checkout reserved, a held request no longer reaches it (`w4_pools_api_read`
    states that), and the case failed at its own assertion. Now the case sets the proxy to refuse every
    new transport, closes every pooled transport of the API, and requires, after that moment, a refused
    connection and a housekeeping tick skipped at `freeze_read` whose error is the refused connection
    (`pool checkout/create/check`, then `connect authentication`, beside the two contexts it accepted
    before); then, with the refusal lifted, the same API process, two later housekeeping reads
    completed, a balance read equal to the one taken before the fault, and no fatal lifecycle or alarm,
    all as before. The assertions that described the old sharing (the held customer read still owning
    the checkout at the skipped tick, the `pool_checkout_waiting` line) are gone, and no customer read
    is held during the fault. Product code is not changed for it. The case passes on this change and on
    the base, whose shared checkout the same fault reaches; on a copy of this change with the fault
    step removed it fails at its skipped-tick assertion.
- **Runs, 2026-12-07,** on base `66c7b76` plus this change before commit (the tested files are those
  of this change after review rounds 1 to 3's repairs; earlier copies are named where their runs
  are). The
  tools were Nix 2.35.6, Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo 1.97.0 and a systemd 262
  user manager. Every command ran in its own capped user unit; every cargo command used a cargo home of
  the packet's own, offline, whose crate registry links the user's existing one, as in D-87; nothing was
  fetched.
  - `nix develop --command bash tools/check.sh` exited 0 in 67.2 s (`gate8`, after the test repair) and
    in 22.9 s (`gate7`, 67 library tests); the
    same command on the base exited 0 in 51.8 s (`gate0-base`, 64 library tests). On earlier copies
    `gate1` and `gate3` to `gate6` exited 0, and `gate2` exited 1 at `cargo fmt --check` on one
    expression, which `cargo fmt` then rewrapped.
  - `nix develop --command cargo test --locked --all-features --lib -- entry:: store::` exited 0 (ten
    tests, `unit4`; `unit1` to `unit3` on earlier copies).
  - `python3 -m py_compile` on the changed and new test files exited 0.
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base commit> <base checkout>`,
    exited 0 on this record as it stands (`p15-pincheck`), and on earlier copies (`p1-pincheck` to
    `p8-pincheck`, `p10-pincheck` to `p14-pincheck`); `p9-pincheck` exited 1 on a copy in which a text replacement had
    also changed a line of D-90, since restored. Beside
    the checks of D-91's copy (the lock, the pin constants, every pinned citation, the public text and
    the allowed paths), it checks that this record is one record after D-92 and before D-6's, that
    `docs/decisions.md` changes nowhere else, that D-6, D-12, D-70 and D-87 to D-92 are unchanged, that
    this record cites STO-55, OVR-17, OVR-18, OVR-19, OPS-47, DOM-17 and STO-7 at the pin, and that
    `docs/scope.md` changes in its pool-size sentence only.
  - The full suite on the committed candidate (the project's run, in memory) failed in the workflow
    phase at `w4_pools_engine_periodic`'s reconciliation assertion: the pass obtained its reserved
    checkout, then retried until the Store-retry bound on "billable machine must have a seed", for the
    `failed` copy `w4_balance_snapshot` had inserted by SQL just before; no product path writes a machine
    without its seed. The cases after it in the phase (`w4_pools_engine_workers` to
    `w4_pools_housekeeping_lock`, and `w4_retention`) did not run there. With the repair above, the
    whole workflow phase, `python3 tests/postgres/harness.py --phase workflow --seed 20261207` on disk in
    a capped user unit, exited 0 in 303.6 s (`j1`): the setup seeded the two copied rows, the pass
    completed with no retry, and every case of the phase ran. The same command on the committed
    candidate before the repair, on disk (`j0`), exited 1 after 217.5 s in `w4_preflight`, earlier in
    the phase, at an engine startup checkout deadline of D-86's disk-timing class, before the new
    cases ran. The two repaired cases exited 0 focused (`j2`) and 1 at their own assertions on the base
    with this change's test files (`red8`, the pass refused at the pool checkout).
  - Focused cases, `python3 tests/postgres/harness.py --phase <phase> --case <case> --seed 20261207`,
    each in one capped user unit with port base 25500 and its harness root on the plain disk, the two
    build variants built once per unit and reused by each case as the harness's own phases reuse them:
    - on this change (`f7`): the seven new cases exited 0 (9.3 to 31.0 s each, host load about 25),
      and so did the sixteen existing cases that exercise saturation, `overloaded` refusals, checkout failures and the
      periodic components: `w4_overload`, `w4_api_checkout`, `w4_api_idle`, `w4_api_startup`,
      `w4_enrolment_retry`, `w4_settlement`, `w4_retention`, `w4_api_commit`, `w4_expiry`,
      `corrections`/`checkout`, `core`/`queued_claim_pool`, `terminal_capacity`, `claims`,
      `w5`/`w5_retained_checkouts`, `w5_accounting_reply` and `w6`/`w6_positive` (11.2 to 66.1 s);
    - on earlier copies (`f3` to `f6`) the same cases passed, but `w4_api_checkout` with its old fault,
      which exited 1 at its held-read assertion in `f3`; with its new fault it exited 0 on this change
      (`g1`, 18.0 s) and on the base with this change's test files (`g0-base`, 14.3 s: the same refused
      connection skips the same tick there), and 1 at its skipped-tick assertion on a copy of this change
      with the fault step removed (`red2`, 30.5 s);
    - on the base (`b0`), the sixteen existing cases, `w4_api_checkout` with its old fault, exited 0.
  - Red runs. In a clone of the base with only the test changes applied (`red3`), each of the seven new
    cases exited 1 at its own new assertion, naming every check that failed, after the checks that pass
    on the base too had passed there (the extra worker checkout and the extra write and read request
    refused at the bound and `overloaded`): the reconciliation pass refused until the Store-retry bound
    and the probe's engine stopped; the third worker checkout refused beside a held reconciliation pass;
    neither the credit nor the deletion while the write request was held (both named); neither
    housekeeping's nor the funding watcher's read while the read request was held (both named); each
    write and read request refused and the funding watcher refused beside a held housekeeping pass (all
    named); and housekeeping's lock wait stopping the API. `red1` ran the first copy of the six cases,
    which stopped at the first failed check. On a copy of this change with housekeeping's lock-wait skip
    disabled (`red4`), `w4_pools_housekeeping_lock` exited 1 at its own assertion: the API stopped with
    "housekeeping failed". With only the signup's token release disabled (`red7`), it exited 1 at
    exactly its token check; on this change it exited 0 (`h3`). (`red6` and `h2` ran round 2's copy,
    which answered the signup `overloaded`.)
  - Checkout-deadline lines of D-86's kinds, as an observation only, in the processes' outputs of the
    sixteen existing cases: `f7`, `f6`, `f5`, `f3` and `b0` printed the same counts case by case (3 checkout-deadline
    lines in `corrections`/`checkout` and 5 Store-retry exhaustions in `w5_accounting_reply`, both of
    which provoke them), apart from `w4_api_checkout`'s old intended failure, printed by the base only;
    `f4` printed 2 more checkout-deadline lines in `w5_retained_checkouts`, which passed (its standby
    pause refuses new connections). `w4_api_checkout`'s new fault prints a refused connection, not a
    deadline. Among the new cases, `f7` printed one housekeeping `freeze_read` checkout deadline in
    `w4_pools_api_served_write`, which passed: a new read connection took longer than 250 ms to make
    and check at a host load of about 25; with the reservation a periodic read can need a connection of
    its own where it used to wait for the shared one. No claim is made about the full suite.
  - The live driver starts the checkout's real engine and API on its own harness and holds checkouts
    with the harness's transport gates only (a statement stopped before it is sent, then that
    session's COMMIT reply withheld, so the transaction commits and its owner keeps its checkout; a
    read by its reply, under the 2000 ms call bound). Step 1: three creates queued, each engine worker
    held in its order licensing transaction, then 4 s of watching the reconciliation loop's first
    statement and the engine's lines. Step 2: one write request held; one more write request; an
    expired signup (set by the driver's own database session) and a settled deposit for housekeeping
    and the funding watcher. Step 3: housekeeping held in its delete; a customer's write request.
    Step 4: one more read request while one is held. Step 5: the held requests and creates end (in
    failing mode after the driver starts the engine again, as its supervisor would), and an ordinary
    deposit, balance read and signup are answered. In failing mode it requires no reconciliation
    statement while the workers are held and the engine printing the refusal, neither periodic write
    while the request is held with a refused checkout printed, step 3's request refused `overloaded`,
    and no held create left `running` after the restart; in passing mode two reconciliation passes on
    other sessions with no retry, refusal or exit, the credit and the deletion while the request is
    held, step 3's request served with a deposit, the creates succeeded, and no secret of the run or
    16-byte piece of a token or credential it was issued in a line the API or engine printed. A credit
    is the deposit's payment row and its ledger entry, read by the driver. In both modes the extra write
    and read requests are refused `overloaded` (503, `retryable`, `retry_after_ms` 250, Retry-After 1)
    with no BEGIN forwarded; every request outside the holds gets its status and the body it had before
    any hold, ids, times, credentials and derived destinations normalised, and a balance read the
    ledger's last balance and the open commitments as the driver reads them; and each hold window
    prints only the alarms its mode expects, each tied to a refusal the driver saw in that window (none
    in step 4, nor in steps 1 and 3 in passing mode). Known gaps, left at the review cap as follow-ups:
    a create reply is checked for master's members, `queued` and `create_machine`, not its values; the
    harness client's own requests (the signups inside its enrolment helper, the providers read) are not
    compared with master's; the step 2 and 3 alarm checks cannot tell a read-pool alarm, or one printed
    before the refusal, from the refused write's; and a duplicate credit still in flight at the credit
    check is not seen. The driver is not a file of this repository. Each
    run is its own capped user unit, whose command is
    `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode and
    `python3 -I <driver> <candidate checkout> <out>` in passing mode, where `<driver>` is the packet's
    driver and `<out>` a new run folder that receives `summary.json`; one deadline of 1200 s bounds the
    run, and its cleanup runs also on a timeout or a stop. Development runs with the current driver:
    - failing mode on the base: verdict pass, 34 checks, 102.1 s (`d19`);
    - passing mode on this change: verdict pass, 36 checks, 117.5 s (`d18`; no alarm in any window);
    - passing mode on the base: verdict fail, 8 of 36 checks failed (the reconciliation refused and the
      engine stopped with its alarms, the creates left running, neither periodic write during the hold,
      step 3's request answered 503 with the API's alarm), 140.2 s (`d20`);
    - failing mode on this change: verdict fail, 6 of 34 checks failed, 168.1 s (`d21`).
    The round 2 driver gave the same verdicts (`d14` to `d17`).
    With the driver of review round 1 (`d9` to `d12`, the same verdicts), a passing run on a copy of
    this change with the first copy of the alarm rule (`red5`) failed 1 of 31 checks, the step 4
    window's API alarm, 134.2 s (`d13`).
    Earlier copies of the driver held the create licensing statement, which orders do not send (`d1`,
    `d2`), waited for the two periodic writes one after the other past the held request's 8 s client
    timeout in failing mode (`d4`), and compared member names only and allowed any alarm in a hold
    window (`d3`, `d5` to `d8`, with the same verdicts; `d6` passed while printing the step 4 alarm the
    current driver refuses); the round 1 driver (`d9` to `d13`) compared replies within the run only,
    accepted any engine alarm in failing step 1, any create state but `running` after the restart, and
    any credit linked to its deposit; the round 2 driver (`d14` to `d17`) did not compare the
    admission-token, funding-deposit and credit-target replies with master's nor the create replies'
    members, counted an API
    alarm printed before the refused request, and accepted a second ledger entry for the deposit.
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing mode on
    a clean checkout of the commit that holds this change). They are made after this record was
    written and were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's run
    folders `gate0-base`, `gate1` to `gate8`, `unit1` to `unit4`, `p1-pincheck` to `p15-pincheck`, `f1`
    to `f7`, `g1`, `g0-base`, `h1` to `h3`, `j0` to `j2`, `b0`, `red1` to `red8`, the driver folders `d1` to `d21`,
    and `b1` and `a1`.
- **Added iteration time.** The per-iteration check runs the repository's check and the W7 and
  controls phases; it gains the three unit tests (the library tests took 11.70 s in `gate7`, 16.49 s
  in `gate5` and 18.86 s in `gate6` against
  13.03 s for the base's in `gate0-base`, with the host's load at about 25; the tests themselves take
  under half a second, `unit2`) and nothing else: the seven focused cases belong to the workflow phase,
  which only the full suite runs, where they add about 106 s (the whole phase took 303.6 s on disk in
  `j1`). The per-iteration check stays under its
  20-minute limit.
- **`w4_api_checkout`'s fault.** The project chose, on 2026-12-07, to keep the case and change only
  its fault (above) rather than drop its fault half or stop reserving housekeeping's read checkout.
  D-70's sentence that housekeeping's checkout, connection and connection-check failures trace a
  skipped tick still holds and is what the case shows. D-33's sentence that "housekeeping shares the
  single read checkout (250 ms bound) with customer reads" describes the base; after this record
  housekeeping reads through its reserved checkout. D-33 is not rewritten.

### D-94. The engine refreshes each account's stored offer listing

**Project decision 2026-12-07 (pvr-e0vd).** "Yes, start pvr-e0vd", as one bounded packet, simulator only,
with the usual live test. The defect, at the base `0f77767`: admission reads the account's stored listing
and refuses a create when there is none or when its `read_at` is older than the profile's listing age,
and nothing under `src/` wrote `provisiond.offer_listings`; the tests wrote the row by SQL, and a service
left running refused every create once the listing aged out. No migration (the table, its key and the
application role's insert and update grant exist since migration 0002), no new dependency, no change to
the pin.

- **The clauses.**
  [OPS-51](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/03-operation-lifecycle.md#L2062):
  "A refresh pass MUST read every account declaring `list_offers` at least once per stated offer-listing
  refresh interval, except while that credential is subject to the authentication stop", quoting
  [PRV-41](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/02-provider-contract.md#L1268):
  "A driver MUST therefore treat an `authentication` failure as terminal for that credential, MUST NOT
  re-attempt it on a schedule, and MUST surface it for an operator (`OPS-26`)".
  [STO-60](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L702):
  "`read_at` is the dispatch instant of the successful driver List offers call. Every successful driver
  List offers read MUST publish its complete result to the account's row, replacing an existing row only
  when the incoming `read_at` is later. A failed read MUST leave the row unchanged. The read's caller
  publishes the result, outside the driver read", with
  [PRV-50](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/02-provider-contract.md#L122)
  ("The driver's List offers MUST be read-only under `PRV-12`'s guarantee") and
  [PRV-12](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/02-provider-contract.md#L228).
  [OVR-17](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L272)
  places the "Offer-listing refresh (`OPS-51`)" in "`engine`, running in the engine process" and points to
  [OPS-50](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/03-operation-lifecycle.md#L2042)
  ([its row](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L300)).
  [OVR-19](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L366)
  registers "Offer-listing refresh interval | `OPS-51` | finite, positive duration, shorter than the
  offer-listing age | yes"
  ([line 397](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L397))
  beside the offer-listing age of
  [API-7](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L172)
  ([line 396](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L396)),
  and "Startup MUST validate every startup-validated row and refuse to run on a missing or out-of-range
  value". API-7's stale-listing refusal
  ([line 292](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L292))
  applies "If the tail has collected no refusal".
  [STO-55](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L291)
  sizes the engine's pool with "one per periodic component that runs in the engine process" and forbids a
  component to "hold two transactions at once" or "a transaction open across a provider, rail or
  rescue-host call".
  [OPS-26](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/03-operation-lifecycle.md#L2136)
  is the operator surface PRV-41 names.
- **What the pass reads and publishes, and when** (`src/engine/listing.rs`, `Engine::refresh_listings`,
  run by the engine's loop `refresh_listings` in `src/bin/engine.rs`). It reads every account of the
  engine's configured catalog whose descriptor declares `list_offers`, one at a time, through the
  driver's List offers (the simulator's `/offers`, a request that carries no operation). For each account
  due: a generation-checked transaction reads the account's durable status; the call is made with no
  transaction open and no checkout held; `read_at` is the engine's clock immediately before the call is
  sent (microseconds); a reply that is a JSON array is the complete result and is published in its own
  generation-checked transaction, `INSERT … ON CONFLICT (provider_account) DO UPDATE … WHERE
  offer_listings.read_at < EXCLUDED.read_at`, so a stored row is replaced only by a later read in the same
  statement that compares them. A failed call (any error, the read bound's timeout included) or a reply
  that is not an array publishes nothing and is printed (`offer_listing_read_failed`, `row_unchanged`).
  - **When.** Each account is read again half a refresh interval after its previous read was dispatched,
    whether that read succeeded, failed or was skipped for the stop (`ListingRefresh::period`,
    `ListingSchedule`); no failed read is retried sooner. The pass's first tick runs as soon as the engine
    has started, beside the dispatch and reconciliation loops: one transaction reads every stored
    `read_at`; an account with no row, or a row half an interval old or older, is read at once, and one
    read less than half an interval ago by an earlier engine process is read half an interval after that
    read. So a fresh service has a listing within one call per account, not after an interval, and a
    restarted engine does not read every account again at each start.
- **The authentication stop** (packet findings F1). This base records the stop for every driver call in
  `Engine::credential_result` (D-53, D-55): an in-process latch that stops new calls at once, the durable
  status `credentials_rejected` that keeps the stop across restarts, and the engine line
  `provider_credentials_rejected` with the account, the path and `scheduled_retry: false`. The pass uses
  the same means: its List offers result goes through `credential_result`, so an `authentication` failure
  on List offers is recorded and printed as on any other call, and before each read it checks the latch
  and the durable status and does not read a `credentials_rejected` (or `terminated`) account
  (`offer_listing_read_skipped`, `scheduled_retry: false`). Admission already refuses a create on an
  account whose status is not `healthy` (409 `conflict`, `state`), before the listing's age is looked at.
- **The setting.** `listing_refresh_seconds` in the local profile (`PROVISIOND_LOCAL_PARAMETERS`), beside
  `listing_age_seconds`, in whole seconds as the listing age is stated: required, a positive integer no
  larger than the profile's other values may be, and shorter than the listing age (`local::Parameters::new`,
  `ListingRefresh::from_profile`). The engine now loads and validates the same profile the API does, after
  `--check-schema` and its startup-wait setting and before the pre-lock recovery check, the startup lock
  and the generation advance; a profile without the value, or with zero, a negative, a fraction, text, a
  value JSON cannot hold, one equal to or longer than the listing age, refuses to start, printing the
  setting's name and the engine's existing startup alarm. The API validates it too, as it validates every
  value of the profile. The local fixture profile (`tests/postgres/workflow.py`) states 1800 s beside its
  3600 s listing age: a read every 900 s keeps a stored listing at most about 900 s old after each
  successful read and about 1800 s after one failed read, inside the age admission enforces; and in the
  suite an engine start reads only rows 900 s old or older, which no existing case leaves before an
  engine start within a phase. The live driver states 30 s and 10 s.
- **Its place in the pools (D-93).** `src/entry.rs` lists the component in `ENGINE_PERIODIC` as
  "offer-listing refresh", drawing from the write pool only (its status and stored-listing reads are inside
  its transactions), so the sizes follow by construction:

  | Process | Read pool | Write pool | Before |
  |---|---|---|---|
  | engine, `PROVISIOND_WORKERS` unset | 1 (1 + 0) | 5 (3 workers + 2) | 1 and 4 |
  | engine, `PROVISIOND_WORKERS=n` | 1 | n + 2 | 1 and n + 1 |
  | API, migrate, recovery, test probes | unchanged | unchanged | |

  D-93's consumers table gains one row:

  | Process (store) | Pool | Consumer | Kind | Where |
  |---|---|---|---|---|
  | engine | write | the offer-listing refresh: the stored-listing read on its first tick, then per due account a status read and, after a successful call, the publication, one transaction at a time; no transaction or checkout across the List offers call | periodic (one) | `src/bin/engine.rs:92`, `src/engine/listing.rs:155`, `:214`, `:234`, `:265` |

  It holds at most one checkout at a time: its transactions run one after another through one fenced
  periodic component whose permit is held by an open transaction and refused to the external call while
  one is open (`Component::begin_entry`, `Component::external`, `Client::call`). The engine's startup check
  against `max_connections` adds its pools as before: 1 + 5 + 3 = 9 at three workers (8 before); the local
  budget of D-93 becomes engine 8 steady and 9 at startup, API 6, against 21 ordinary connections, 17 with
  the offline migrator and its waiting runner, leaving 4 for operator, fixture and replication-test headroom.
- **OPS-50**, as the reconciliation loop honours it: every transaction of the pass is begun by the fenced
  periodic component (`EngineDatabase::periodic_component`), whose first statement reads `STO-59`'s row
  `FOR SHARE` and compares it with the engine's own generation, exiting on a mismatch
  (`src/store/component.rs:108`); the status read that licenses each List offers call is such a
  transaction; the pass checks `ensure_new_work` at each tick that has an account due and before each
  account (`src/engine/listing.rs:144`, `:180`), so after a detected lock loss it begins nothing (a tick
  with nothing due touches neither the store nor the lock observation); a store error past
  the Store-retry bound makes the engine fatal, and the loop's error ends the engine through the same lock
  observation and exit as the reconciliation loop's (`src/bin/engine.rs:92`).
- **Unchanged.** What admission and dispatch read from the row and every refusal they answer (no listing
  and an old listing: 502 `provider` "stored offer listing too old"; a missing capability; an account that
  is not healthy), with the same statuses and bodies; the listing age; the reconciliation, dispatch and
  observation loops and their intervals; the worker count; the checkout bound and every store timeout; the
  alarm; every other request's status and body. The simulator is unchanged: the cases and the live driver
  use its existing `offers`, `authentication_fault`, `deadline_delay` and `hold-offers` controls and its
  journal.
- **Existing cases the pass can reach** (every engine the suite starts now runs it). The pass reads an
  account at an engine start only if its stored row is half an interval (900 s with the fixture's profile)
  old or missing, and again only 900 s later; a refresh call carries no operation.
  - Cases that write the listing by SQL and depend on the row as written: the workflow phase's main flow
    (`worker_refusals`, the zero-unit create, `admission_refusals`' stale and fresh rows), `w4_price`,
    `w4_settlement`, `w4_stop_cost`, and W6's `dedicated_account` cases (`w6_r5`, `w6_c4_*`,
    `w6_e2_*`); W6's legacy cases (`w6_c2_failed`, `w6_c2_unresolved`) rebuild the schema with an account
    and no listing. Each writes the row fresh (or the fixture did at setup) and changes the simulator's
    offers away from the row before an engine start; the pass would publish the simulator's offers only for
    a row 900 s old, so these rows stay as written. The legacy cases' account, with no row, is read once at
    the engine's start and gets the simulator's offers; they create nothing on it and assert nothing about
    its listing. Kept by: the fixture profile's value (1800 s). Shown by their runs below, with no refresh
    call in their simulator journals except the legacy cases' one read per engine start.
  - Cases that count the engine's sessions, BEGINs or statements: `w5_accounting` pins the engine's startup
    session count, which is its pool sizes plus three; it changes from 8 to 9 and nothing else (as D-93
    changed it from 7 to 8), its other assertions unchanged. W5's supersession cases (no BEGIN after the
    generation moved) and `w4_pools_*` (no BEGIN before an `overloaded` refusal, with the engine stopped)
    count forwarded statements after a marker; the pass begins nothing after a supersession (its
    component's generation check exits first) and runs no transaction between an engine's first tick and
    its next due read. Kept by: construction, and the fixture profile; shown by their runs below.
  - Cases that count the simulator's calls: they filter the journal by the operation (the refresh's calls
    carry none) or by account. The PRV-41 cases (`w6_r5`, `w6_c4_*`, `w6_e2_*`) require no call to the
    rejected account after its rejection and later calls to the other: the pass's latch and durable stop
    keep the first, and with fresh rows it makes no call at their engine starts; `w4_round2`'s busy
    enrolment requires the whole journal unchanged while the engine is stopped. Kept by: the stop (the
    candidate's own means) and the fixture profile; shown by their runs below.
  - Engine starts outside the workflow fixture: `core.py`'s startup contracts (the oversized worker
    budget must be refused at the capacity check), `ownership.py`'s supported startup, and every engine
    `core.binary()` runs (`ownership.py`'s refusals of unsupported schemas, W7's legacy recovery incident,
    each asserting the refusal that follows the profile) now pass the fixture's profile
    (`core.engine_profile`), and the workflow fixture passes its own profile to every engine it starts
    (`Workflow.start`); the missing-startup-wait case passes none and is still refused at that setting,
    which the engine reads first. Assertions unchanged.
  - Two pinned numbers follow from the pool sizes by construction and change by the one reserved checkout,
    as D-93's did: `entry::tests::pool_sizes_follow_the_stated_numbers` (the engine's write pool 3 + 2, and
    the component list) and `w5_accounting`'s startup sessions (9). The packet's brief asked for no
    assertion changed; these two are the sizes the brief's item 4 makes follow.
- **Limits** (the packet's findings file, kept outside the repository, gives the readings).
  - One account at a time: a held or slow provider delays the next account's read by up to the read
    bound (`read_seconds`, 1 s locally). The gap between two published reads of an account stays within
    the interval while the listing accounts' read bounds and transactions together stay under half an
    interval; two failed reads in a row leave a gap of one and a half intervals.
  - `read_at` is the engine's clock and admission compares it with the database's; a deployment whose
    clocks differ shifts the listing's apparent age by the difference. A stored `read_at` in the future
    (a clock set ahead, a hand-written row) defers the next read and, as STO-60 says, is not replaced
    until a read dispatched after it.
  - The catalog is read once at the engine's start, as the reconciliation loop's: an account configured
    later is refreshed after the next engine start.
  - The pass skips `terminated` accounts as well as stopped credentials (findings F2): `terminated` is
    written once and refused by admission and dispatch whatever its listing; it reads `account_unreachable`
    accounts.
  - The operator sees the stop as for every other driver call: the engine's event line and the status
    row; no operator route lists account status (D-55).
  - Other successful List offers reads still publish nothing: the worker's re-read before ordering and
    recovery's step 1 (STO-60's "Every successful driver List offers read"); older than this record, left
    as a follow-up.
  - The live test's step 7 asks for the stale-listing refusal on the stopped account once its listing ages
    out; admission answers that account's create with the refusal for an account that is not healthy,
    which precedes the listing's age (API-7's tail), as on the base for any authentication failure. The
    driver checks the 409; the difference is the packet's findings F8.
  - The engine now requires `PROVISIOND_LOCAL_PARAMETERS`. `README.md`'s list of what an ordinary engine
    requires (outside this change's paths) and the release runbook's list of the engine's settings
    (`docs/release.md`, left unchanged by this bounded change) do not name it yet; a follow-up.
- **Tests.**
  - `src/engine/listing.rs`, unit tests `the_interval_is_the_profiles_and_a_read_is_due_every_half_interval`,
    `the_first_pass_follows_the_stored_listing` and `each_attempt_is_followed_by_the_next_a_period_later`
    (the schedule: half the interval, the first tick from the stored ages, a `read_at` in the future, every
    attempt followed by the next a period later, the sleep, a period beyond the clock's range);
    `src/local.rs`, `the_refresh_interval_is_stated_positive_finite_and_shorter_than_the_listing_age`
    (missing, 0, -1, 1.5, 1e300, text, null, beyond 2^53, equal, longer; 1, 1800 and 3599 valid);
    `src/entry.rs`, `pool_sizes_follow_the_stated_numbers` (the component list and the engine's 3 + 2).
  - `tests/postgres/w4_listing.py`, six focused cases of the workflow phase, run as
    `python3 tests/postgres/harness.py --phase workflow --case <case>`; the four that run the real
    engine set short values through the profile and observe the rows through the harness's own session,
    the simulator's journal (a refresh call carries no operation) and the engine's lines:
    - `w4_listing_fresh` (the bead's acceptance): with the table emptied and nothing written to it,
      listing age 6 s and interval 4 s, both accounts have a row read after the engine's start within the
      interval, a create is admitted, `read_at` advances with no gap over 5 s, a create is admitted more
      than the listing age after the first row, both creates succeed;
    - `w4_listing_publication` (STO-60): a read later than the stored row replaces it; with a stored
      `read_at` an hour ahead, the next read of that account is made and leaves the row unchanged
      (`offer_listing_not_replaced`) while the other account's row is replaced; one refresh call withheld
      past the 1 s read bound (the simulator's `deadline_delay`) fails at the bound and the row stays as it
      was until that account's next read, which replaces it;
    - `w4_listing_stop`: with List offers for one account answered `authentication`, that account's
      refresh call is rejected once, no call of any kind reaches it for three intervals while the other
      is read and published, its status is `credentials_rejected` and the engine printed the stop; after a
      restart with the fault removed it is still not read;
    - `w4_listing_setting`: profiles without the value, with 0, -1, `"Infinity"`, a JSON `Infinity`, 1.5,
      3600 (equal) and 7200 (longer) each stop the engine before its startup lock, the generation unchanged,
      the refusal naming the setting (but the unparsable file's); a valid 5 s interval starts the engine
      and its pass;
    - `w4_listing_pool_workers` (core probe): with the worker count's write checkouts held, one more is
      refused at the bound and the refresh pass (`listing_refresh`) publishes both accounts with no retry;
    - `w4_listing_pool_held` (core probe): while the simulator holds the refresh's List offers reply
      (`hold-offers`), both reserved periodic checkouts are free and no application session is in a
      transaction; the same observation shows one taken while a reconciliation pass is held in its
      COMMIT; the pass publishes once the reply is released.
    The core probe gains `listing_refresh`, `listing_refresh_start`, `listing_refresh_join` and
    `periodic_free` (`Engine::test_periodic_free`, under the test-hooks feature), and the case list of
    `tests/postgres/harness.py` the six names.
- **Runs, 2026-12-07,** on base `0f77767` plus this change before commit. Tools: Nix 2.35.6, Python
  3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo 1.97.0, systemd 262, each command in its own capped user unit
  with the packet's own offline cargo home; nothing was fetched. Focused and whole-phase runs used port base
  25500 and a harness root on the plain disk, seed 20261207; the host's one-minute load was 5 to 45.
  - `nix develop --command bash tools/check.sh` exited 0 in 34.1 s (`gate3`, 76 library and unit tests);
    `gate2` exited 0 on the copy before the idle-tick change and `gate1` exited 1 at `cargo fmt --check`,
    which `cargo fmt` rewrapped. `nix develop --command cargo test --locked --all-features --lib -- entry::
    store:: engine:: local::` exited 0 (14 tests, `unit2`; `unit1` on the earlier copy).
    `nix develop --command cargo build --bins --locked` exited 0 (`build1`). `python3 -m py_compile` on
    the changed and new test files exited 0.
  - The packet's pin and conformance check, a script kept outside the repository, run as
    `python3 -I <pincheck> <specification clone> <candidate checkout> <base commit> <base checkout>`: it
    checks the lock, the pin constants, every pinned citation, the public text and the allowed paths, that
    this record is one record after D-93 and before D-6's and the only change to this file, that D-6, D-12,
    D-53, D-55, D-70 and D-87 to D-93 are unchanged, that this record cites OPS-51, STO-60, OVR-17, OVR-19,
    STO-55, OPS-50, PRV-41 and PRV-50 at the pin, that `docs/scope.md` changes only in lines about the
    stored listing, and that `src/api/`, `src/engine/dispatch.rs`, `src/pricing.rs`, the migrations and the
    simulator are unchanged. It exited 0 on this record as it stands (`p4-pincheck`; `p1-pincheck` to `p3-pincheck` on copies before review rounds 1 to 3).
  - Focused cases on this change: the six new cases exited 0 (9.4 to 28.3 s each, `f6`, with the
    precondition below; 15.9 to 38.2 s in `f4` before it); the W6 cases of the list above (`w6_r5`,
    `w6_c4_search`, `w6_c4_get`, `w6_c4_constraints`, `w6_e2_offers`, `w6_e2_keys`, `w6_e2_order`,
    `w6_e2_key_cleanup`, `w6_e2_delete`, `w6_c2_failed`, `w6_c2_unresolved`, `w6_read_stamps`) exited 0
    (13.1 to 58.8 s, `f4`). Their simulator journals hold no List offers call without an operation but the
    legacy cases' (one and two, at an engine start on a schema rebuilt with no listing). `f1` and `f2` ran
    the same cases on the copy before the idle-tick change, with the same results.
  - Whole phases on disk (`python3 tests/postgres/harness.py --phase <phase> --seed 20261207`):
    - workflow (holds the new cases) exited 0 in 302.4 s on the current test files (`f9`), every case of
      the phase run, the six new ones among them, and in 314.4 s before review round 1's edit of
      `w4_listing_pool_held` (`f7`). Its earlier runs: `f6` exited 1 in 186.7 s in `w4_preflight`, before the new cases,
      where the core probe's one dispatch claimed a delete an earlier case had left queued instead of the
      iteration's create, so the case's gate on that create's tenant read never activated (no refresh call
      or publication anywhere in that run); `f7` was its one rerun. `f5` exited 1 at the new cases' own
      precondition, which required exactly two listing accounts where an earlier case of the phase leaves a
      third (`sim-secret-error`, its credential stopped); the precondition now requires the fixture's two
      among them, and publication is compared on the two. `f4` exited 1 in `w4_enrolment_retry`, before the
      new cases and with the engine stopped, where the paced resend met the API's 250 ms checkout deadline
      again at a host load of 45; `f2` (the copy before the idle-tick change) exited 1 in
      `w4_read_deadline`, before the new cases, where the simulator journalled the delayed order's
      acceptance 1.1 s and its resource 2.6 s after the delay and the engine's 5 s call bound expired; both
      are stops of D-86's disk-timing kinds.
    - W5 (holds `w5_accounting`) exited 0 in 154.3 s and core (holds the changed engine starts) in 107.9 s
      (`f4`); on the earlier copy W5 exited 0 in 142.9 s and core exited 1 in `ownership.startup`, whose
      engine started through `core.binary()` had no profile and was refused before the schema check it
      asserts, which `core.binary()` now gives it (`f2`).
    - W7 (no case added or changed; run because every engine start now reads the profile): inconclusive.
      `f4` exited 1 in 763.2 s with 20 of 23 children passed: `w7_supersession` and `w7_lossy_widened`
      stopped where the `recovery` binary met its pool checkout deadline, and `w7_paused` where a harness
      `psql` command timed out after 12 s; its rerun `f5` exited 1 in 807.2 s with 22 of 23 passed,
      `w7_close` stopped where the `recovery` binary met the same deadline. These are D-86's kinds, in a
      binary this change does not touch, with the engine stopped; no engine of either run had a listing
      due or published one, and `w7_legacy_upgrade` (whose engine `core.binary()` now gives the profile)
      passed in both. Not rerun again; the per-iteration check runs W7 in memory (D-85), which only the
      project runs.
  - Red runs. In a clone of the base with only the test changes applied, but the core probe's (the
    probe's new commands call the pass, which the base does not have, and the invocation builds every
    example), each of the six new cases exited 1 at its own assertion: `w4_listing_fresh`,
    `w4_listing_publication`, `w4_listing_stop`, `w4_listing_setting` (every variant started the base's
    engine, which advanced the generation) and `w4_listing_pool_workers` (`red2`), and
    `w4_listing_pool_held` at its first, the refresh read never reaching the provider (`red3`, after the
    case read the probe's replies without requiring them; in `red2` it stopped at the probe's reply to the
    unknown `periodic_free`). `red1` ran an earlier test copy with `red2`'s results. On this change the six
    exited 0 again after those edits (`f8`, 16.4 to 40.1 s).
  - The live driver (the packet's, not a file of this repository) starts the checkout's own harness with
    a profile of listing age 30 s and refresh interval 10 s, skips the fixture's insert of the listing rows
    and drives the API over HTTP; it reads the rows, the simulator's journal and the processes' lines with
    its own database session and the harness's controls. Each run is its own capped user unit, whose
    command is `python3 -I <driver> <base checkout> <out> --expect failing` in failing mode and
    `python3 -I <driver> <candidate checkout> <out>` in passing mode, where `<driver>` is the packet's
    driver and `<out>` a new run folder that receives `summary.json`; one deadline of 1200 s bounds the
    run, and its cleanup runs also on a timeout or a stop. In failing mode the driver writes one row per
    account by SQL just before the engine starts and requires the first create admitted, no List offers
    call and an unmoved `read_at` while the listing age passes, and the next create refused with the
    stale-listing refusal (502, whole body); in passing mode it requires steps 1 to 7 of the packet's live
    test (the rows within one interval of the start, observed within it by the database's clock and tied
    to refresh calls; creates admitted at the start and past the listing age, each with master's whole
    reply including its reserve and priced from the row read just before; both rows at every sample and no
    gap between two `read_at` values and no row age, at any sample or at the window's end, over 12 s; the
    offer withdrawn and listed again, the rows following within an interval and a create refused by the
    withdrawn listing with master's not-sellable refusal; a withheld call leaving the row as it was before
    the fault until the next read, which must hold a second offer listed for that account only after the
    failure, from a call whose whole reply the simulator's own timing record shows delivered; the
    authentication stop with the other account still read and the stopped account's create refused 409 as
    an account that is not healthy); in both, every signup, admission token, funding deposit and providers
    reply equals master's whole reply on its first send (an exact `overloaded` refusal is resent so the
    journey goes on, but fails the run), no alarm line is printed, and in passing mode no secret of the
    run is in a line the processes printed. Development runs with the current driver: failing mode on the
    base, verdict pass, 17 checks, 80.3 s (`d19`); passing mode on this change, verdict pass, 38 checks,
    139.0 s (`d20`); passing mode on the base, verdict fail, 16 of 31 checks failed (no row, every create
    refused as not sellable, no refresh call), 141.0 s (`d21`); failing mode on this change, verdict fail,
    2 of 17 (the refresh calls in step 3 and the admitted create after the listing age), 77.7 s (`d22`).
    Earlier copies: `d1` stopped at a 7-character idempotency key; `d2` captured master's create reply,
    which the driver holds; `d3` to `d6` gave the same verdicts with the copy before review round 1; with
    round 1's repairs `d7` and `d10` gave the same verdicts, `d8` failed one check where step 7's create
    met the API's checkout bound (503 `overloaded`, host load 24) and `d9` stopped at an `overloaded`
    signup, which led to the resend; `d11` to `d18` (the copies before review rounds 2 and 3's repairs)
    gave the same verdicts as `d19` to `d22`.
  - The recorded runs are `b1` (failing mode on a clean checkout of the base) and `a1` (passing mode on a
    clean checkout of the commit that holds this change). They are made after this record was written and
    were not run when it was written.
  - Raw records, the driver's summaries included, are kept outside the repository, in the packet's run
    folders `gate1` to `gate3`, `unit1`, `unit2`, `build1`, `p1-pincheck` to `p4-pincheck`, `f1` to `f9`, `red1` to `red3`, the driver folders `d1` to
    `d22`, and `b1` and `a1`.
- **Added iteration time.** The per-iteration check runs the repository's check and the W7 and controls
  phases. It gains five unit tests (under half a second together) and, in each engine the W7 and controls
  phases start, the pass's first tick: one read transaction, and a List offers call per account only where
  the stored listing is 900 s old or missing, which no W7 case's engine met (`f4`: no publication in any
  W7 child). The six new cases belong to the workflow phase, which only the full suite runs, where they add
  about 2.5 minutes (`f4`: 140.6 s together, each with its own harness setup). The per-iteration check
  stays under its 20-minute limit.

### D-6 provisional W2 parameters — measured local prototype

D-6 is **settled for the measured local prototype only**. The [live journey](../evidence/w8/live.json)
exited 0 in 170.318 seconds. [Validation](../evidence/w8/validation.json) records Nix 2.35.6,
Python 3.14.7, PostgreSQL 18.6, rustc 1.97.1, cargo 1.97.0 and canonical systemd 262 (templates
260). Iteration exit 0 / 855.070254 seconds includes fast gate exit 0 and 50 Python tests exit 0,
at 18574b3 plus the exact reviewed patch, then committed byte-identically as b1b0c721.
Canonical ran clean b1b0c721 once: exit 1 / 1844.113252 seconds, 11 of 12 phases pass, sole W5
fixture failure F27. Separate unchanged-source W5 exited 0 / 137.348692 seconds. The first failed
canonical and all prior failures remain recorded. Complete commands, counts and private raw hashes
are linked there; no single green all-phase invocation is claimed. The 104-file operational map
b19007e2 remains equal after metadata writes and runtime bytes equal aa1ad12. The evidence
identifies the tested commit separately from publication metadata and embeds no circular publication hash.
D-71 adds measured paced enrolment recovery and post-admission CONFIGURATION recovery;
D-72 adds the separate [engine-only local startup acquisition recovery](../evidence/startup/live.json).
Historical W8 results above are unchanged;
[pvr-kin validation](../evidence/kin/validation.json) separately records the later runs.
OVR-19 store-timeout rows are statement 1000 ms,
lock 500 ms, idle transaction 1000 ms, client pre-COMMIT call/connect 2000 ms, read-only check
3000 ms, and checkout 250 ms. Pooled TCP keepalives are idle 2 s, interval 1 s, count 2 on
both client and server. Isolation is read committed; search path is `pg_catalog,fixture`;
`synchronous_commit=on`. The W2 store fixture has one read and one write checkout. The local primary's
`max_connections=24` with three reserved slots accommodates two store sessions plus bootstrap,
fixture/observer and replication-test headroom; it is not a product capacity budget. W3 adds
three engine worker write slots, one compatibility read slot and a dedicated startup-lock session;
W5 adds one dedicated read-only observer and includes the transient generation-advance session
in startup capacity checking. W3 did not implement a periodic scheduler. W4 adds local create dispatch polling; general
maintenance/reconciliation remains deferred. The Store-retry bound is 2000 ms. Production capacity, retry policy, alarm thresholds and restart policy remain unselected; the separate production row remains open.
The lifecycle fixture uses a 1000 ms stop bound and exits unresolved at that bound; two complete
read/check attempts are allowed for a broken destination-read session. These are test values,
not outage guarantees.

| OVR-19 owning row | Requirement | Measured local fixture value |
|---|---|---|
| Store timeouts | STO-7, STO-55 | statement 1000 ms; lock 500 ms; idle transaction 1000 ms |
| API read/write concurrency | STO-55 | one checkout in each ordinary pool |
| Engine worker concurrency | STO-55 | three retained worker permits and three write checkouts; one compatibility read checkout; startup lock and one read-only accounting observer outside pools |
| Startup wait / Store retry | OPS-15; OPS-49 worker/periodic retry; D-70/D-72 local startup policy | 500 ms / 2000 ms; backoff 10 ms; D-71 [configuration evidence](../evidence/kin/live.json): actual 55P03, rollback, one whole-transaction retry spent 500 ms, acknowledged COMMIT and 71 polls in 1 s without restart; D-72 [startup evidence](../evidence/startup/live.json): native 53300 after generation COMMIT, startup checkout retries spent 2/16 ms, role limit restored after 47.515952 ms restriction / 16.109659 ms after first observation, one restart pass and configuration COMMIT, 53 polls spanning 1.025000095 s in the same process; empty local startup arm only, reusing the existing bound without demonstrating OPS-49's worker/periodic mandate |
| Pool checkout bound | STO-55 | 250 ms; request refusal 503 overloaded, retryable, retry_after_ms=250; no business transaction or refusal receipt |
| Local customer resend | STO-55, DOM-17, API-33/40, WIR-12 | D-71: request checkout 250 ms; body hint 250 ms / header 1 s; [live](../evidence/kin/live.json) actual resend delay 1.077288216 s, 503→200; targeted script exactly two sends (one resend), plus separate used-code 400 check; ordinary fixture budget 3; historical W8 client budget 4 remains historical, not a measured loop in this targeted run; no production selection |
| Connection-exhaustion alarm threshold | STO-55, OVR-18 | D-70: independent read/write failure streak 2000 ms; fatal service/startup failure immediate (0 ms) |
| Supervisor restart guarantee | STO-55, OPS-47, OVR-18 | D-70: four total starts, interval infinity, delay 1 s, three steps to 8 s; operator reset after recovery |
| Ordinary OS resources | STO-55 | D-70: per-unit MemoryMax=16G, MemorySwapMax=0, stop allowance 5 s |
| Startup-lock connection keepalives | OPS-47, OVR-19 | explicit local assignment sharing pooled values; client/server idle 2 s, interval 1 s, count 2; validated and observed on lock session |
| Pooled-connection keepalives | STO-7 | client/server idle 2 s, interval 1 s, count 2 |
| Stop-record bound | OPS-21 | 1000 ms in lifecycle and W3 worker record fixtures |
| W6 reconciliation scheduling | ENG-05, OPS-32/33 | one-second delay between supervised passes on ordinary admitted pools; pass duration includes evidence I/O; no outage bound or general maintenance scheduler; production policy remains open |
| Connection budget | STO-55 | local max 24, reserved 3 (21 ordinary); engine 6 steady / 7 startup; API 2; offline migrator plus waiting runner 2 with components stopped; remaining operator/fixture/replication headroom, no residual-backend upper bound |

Client call/connect 2000 ms and check 3000 ms are implementation bounds obeying STO-7/OPS-49's
server-timeout floor. The store owner has no commit deadline. D-6 selects no production retry,
reconnect or alarm policy; local full-capacity and unchanged-history recovery arms are recorded in W8; primary shutdown fallback remains not run.

Evidence commands, versions, observed exits and timing are in [validation](../evidence/w8/validation.json), [live](../evidence/w8/live.json) and [regressions](../evidence/w8/regressions.json). These observations settle no production tuning or owner preference.



### D-95. Local outage exposure worksheet

The project's recorded decision of 2026-12-08 is "Start W11". The implementation and
validation plan's work package is "Measure operational exposure and set pilot limits".
This record covers the worksheet. Operator acceptance remains open under D-9.

The [worksheet](exposure.md) uses [sourced inputs](../evidence/w11/inputs.json) and writes
[machine-readable results](../evidence/w11/exposure.json). Synthetic inputs describe the fleet,
attached volume, billing clocks, fee timing, effective stops, normal cancellation schedule,
four stress durations and customer workload. Repository inputs supply the simulator offer
terms and local profile values. Measured inputs cite committed W7/W8 observations. The
calculator evaluates `gross_running_cost(T) = sum(hourly_rate_i * T) + applicable_fixed_fees`
under the billing rules, then `incremental_outage_cost(T) = outage_scenario_cost(T) -
normal_control_scenario_cost(T)`. Customer counts and durations are reported separately.

The model expresses elapsed time, started whole units, a first-unit native floor, one-time fees,
an accepted effective cancellation and independently billable attachments. The larger-exposure
assumptions use whole units from hour zero, count fees and the entire prepaid first unit once
in both schedules even for a stop at onset, and keep a surviving volume billable until its own confirmed stop. A
positive first-unit floor raises that unit's price without crediting later usage. An alternative
provider contract might apply the floor to total usage. For example, six hours for the large
machine would run to 18 cents under that alternative instead of the selected 20 cents. A
zero-length first unit buys no time, so its floor adds to the elapsed charge. The simulated
contracts supply no billing-grid phase,
attachment price or actual fee timing. An undocumented grid can yield higher charges. The
normal baseline explicitly assumes the earlier effective stops are permitted. The calculator
keeps exact native fractions and rounds up to whole minor units once for each currency and
displayed amount, subtracting the exact normal cost before rounding the incremental cost.

Sources at pin `948115098169b1c6ca88ce00671d3088d4061d1e` are
[OVR-18/19](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/00-overview.md#L341),
[STO-7](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L169),
[STO-54](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L1689),
[ADR-0048](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/docs/adr/0048-one-designated-standby-offline-releases-and-recovery-on-every-promotion.md),
[PRV-44](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/02-provider-contract.md#L79),
[PRV-13/13a](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/02-provider-contract.md#L252),
[PRV-31/13c](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/02-provider-contract.md#L604),
[PRV-45](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/02-provider-contract.md#L703),
[LDG-38](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L661),
[LDG-39](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L1220),
[LDG-75](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L2096)
and [OPS-27](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/03-operation-lifecycle.md#L556).
These clauses own durability, provider terms and actual invoice and ledger accounting.

[W7](../evidence/w7/report.md) contributes one rebuild observation for each of intact,
lossless-promotion and lossy-restore histories, including time to the sampled flush check.
It also shows a scripted acknowledgment, a refusal without a replacement standby, and
both observed and unresolved provider outcomes. Ambiguity ends for worksheet purposes at
an authoritative, durable disposition under OPS-27. [W8](../evidence/w8/report.md) adds one
timed same-history restoration step with a successful original create. Both nodes ran on one
machine. The missing measures are failure-to-detection, failure-to-first-safe-write, rebuild
by data size, pure WAL catch-up, human acknowledgment, and full ambiguity and customer-wait
durations. No additional harness case ran. The no-peer endpoint remains unknown. There is no
separate-host result, production cost, pilot threshold or recovery guarantee in these observations.

Local validation used base `5251e626400f17718c41d9a82b46e983f938444f` with the worksheet changes
in the worktree. The Python checks used 3.14.10. The offline gate used Nix 2.35.6, rustc 1.97.1,
Cargo 1.97.0, Clippy 0.1.97, rustfmt 1.9.0 and Python 3.14.7 in the pinned shell. Historical
PostgreSQL evidence used 18.6. Raw check logs are outside the repository.

| Command | Observed exit |
|---|---:|
| `python3 -m py_compile tools/exposure.py tools/test_exposure.py <driver>` | 0 |
| `python3 -m unittest discover -s tools -p test_exposure.py` | 0 |
| `python3 tools/exposure.py evidence/w11/inputs.json` | 0 |
| `python3 tools/exposure.py evidence/w11/inputs.json --check-page docs/exposure.md` | 0 |
| `nix develop --offline --command bash tools/check.sh` (offline Cargo with a private Cargo home) | 0 |

Recorded live run names are `b1` and `a1`. Run `python3 -I <driver> <base-checkout> <run-folder>/b1
--expect failing` and `python3 -I <driver> <candidate-checkout> <run-folder>/a1` under the capped
launcher. The raw records stay outside the repository. The recorded runs follow candidate handoff.

The operator's later answers are in [D-96](#d-96-operator-answers-on-the-exposure-worksheet).

### D-96. Operator answers on the exposure worksheet

The source is the operator's recorded answers of 2026-12-08. The implementation and
validation plan's acceptance line is “Exposure limits, escalation ownership, and runbooks
are accepted by the operator.” These answers settle part of that work.

- **Maximum initial fleet and resource count.** One small machine with no attached volume,
  until a recovery and cancellation rehearsal has run on separate hosts. This is an upper limit.
- **When to stop new admission.** Stop new admission on loss of the designated standby, or
  whenever safe writes cannot be verified. Resume only once a verified standby is back. Keep
  growth paused while any provider cleanup or exposure cannot be bounded.
- **Escalation ownership.** Open until a pilot is proposed. The operator chose no person,
  role or contact.
- **Acceptable exposure.** Open until a pilot is proposed. The operator chose no figure
  and no rule for setting one.
- **Runbooks.** The operator accepts the [recovery](recovery.md) and [release](release.md)
  procedures as written for a first one-machine pilot. No person has followed those procedures,
  and they have not been run on separate hosts. The acceptance records no rehearsal.

D-9 stays open for escalation ownership and acceptable exposure. These answers permit no
pilot or fleet growth. The project's recorded decision of 2026-12-01 requires the specification's
full conformance checklist before the implementation touches any real provider account. The first
real provider path and spending limit remain open under D-8.

Local validation used base `5b65fe4f91460bc3044d8c85528bfc3f3050d99e` with the documentation
changes in the worktree, Python 3.14.10 and `cmp` 3.12.

| Command | Observed exit |
|---|---:|
| `python3 -m py_compile <driver>` | 0 |
| `python3 tools/exposure.py evidence/w11/inputs.json --check-page docs/exposure.md` | 0 |
| `python3 tools/exposure.py evidence/w11/inputs.json --output <result-copy>` | 0 |
| `cmp <result-copy> evidence/w11/exposure.json` | 0 |
| `python3 -m unittest discover -s tools -p test_exposure.py` | 0 |

The live driver is stored outside the repository. The runs used the driver with SHA-256
`1640acbf66a53857bb883b41bc6121fae12ebbe8504791b4857c488825c5e501` in capped systemd 262
user units. In these commands, `<driver>` is that script, `<base-checkout>` is the clean
base checkout, `<candidate-checkout>` is the clean clone of the tested commit, and `<out>`
is the external directory that holds the named runs. Each unit's working directory was
the checkout passed to the driver.

```sh
python3 -I <driver> <base-checkout> <out>/b1/r --base <base-checkout> --expect failing
python3 -I <driver> <candidate-checkout> <out>/a1/r --base <base-checkout>
python3 -I <driver> <candidate-checkout> <out>/s1/r --base <base-checkout> --self-check
```

| Run | Start time (UTC) | Tested commit | Unit exit | Verdict | Checks | Findings | Driver wall time (s) |
|---|---|---|---:|---|---:|---|---:|
| `b1` | `2026-12-10T01:05:48Z` | `5b65fe4f91460bc3044d8c85528bfc3f3050d99e` | 0 | expected negative demonstration | 11 | One expected finding, the old pending form | 0.239064 |
| `a1` | `2026-12-10T01:05:52Z` | `39065d5c6511749f1695b20c31c2dfea1a061ba3` | 0 | pass | 16 | None | 0.178895 |
| `s1` | `2026-12-10T01:05:54Z` | `39065d5c6511749f1695b20c31c2dfea1a061ba3` | 0 | pass | 16 | None. All 44 alterations failed only their intended checks. | 10.254165 |

The raw records are kept outside the repository under the run names `b1`, `a1` and `s1`.
Each run directory holds `r/summary.json` and `unit/exit`.

### D-97. Meter audit quarantine uses the operator alarm

The recorded decision of 2026-12-10 is “the existing operator alarm line”, emitted at
the audit and at each engine and API start while any machine stays quarantined.
[LDG-72](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L1145)
requires the deployment to alert on a failed audit.

Recovery preparation and migration 0003 report the committed quarantine records after
synchronous acknowledgment. Retrying either command reports the retained quarantines if
the audit already committed, including after loss of the commit reply. Startups report the
same records. Each alarm includes the machine ID and the individual failed checks found in
retained billing evidence. If that evidence no longer identifies a failed check, the alarm
prints the stored audit reason. Startup first reads those stored records, so a failed
ledger lookup for a more specific reason still emits the retained alarm and permits service
startup. The journal is the operator channel for both service starts and operator commands.
See the [recovery runbook](recovery.md#saturation-recovery-on-unchanged-history).

Local validation used PostgreSQL 18.6, Nix 2.35.6, Rust 1.97.1, Cargo 1.97.0 and Python
3.14.7. The offline quick gate `nix develop --offline --command bash tools/check.sh`
exited 0 with a private, offline Cargo home. The focused run
`nix develop --offline --command python3 tests/postgres/harness.py --phase w7 --case
w7_meter_audit_alarms --jobs 1 --seed 20261106 --evidence <run>/evidence.json` exited 0 on
the candidate and 1 at the alarm assertion on the base with the test applied. Each failed
audit path was exercised with a range failure and a mark behind a retained debit, with a
normal commit and a retry after the committed transaction's reply was dropped. The
recovery retry emitted the retained alarm when its detailed ledger read was refused. A
healthy restore emitted no meter alarm. The local evidence paths within packet 50te are
`checks/gate-r3/out`, `checks/green4/evidence.json` and `checks/red3/evidence.json`.
The local operator journey records startup reminders in `live/devc5/summary.json`.

### D-98. An ordinary settlement request carries both destinations from each unexpired deposit

Use one watch set for the loopback adapter. Each ordinary request carries separate address and
invoice lists derived by the same expiry query. Two empty lists ask for zero observations. A request
without a watch set requests retained history for incident recovery. The simulator selects from
observations by rail and destination and returns them in their original order. Ordinary requests
see the current state of each on-chain output, including repeat deliveries of that state.
The watcher checks returned observations against the watch set it asked for. The expiry
boundary comes from [LDG-54/55/57](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L1660)
and [STO-32](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L1120).
A final settlement observed in a request already in flight can still credit after the deadline.
Write a sighting before attempting credit. Keep the outpoint, deposit and received amount for a
mined on-chain observation made while the destination was watched. Requery that outpoint for
current depth, including on restart. A lookup miss leaves the current state unknown. A spent
output, replacement, reorg or backend outage can each cause a miss, so the sighting stays pending.
The simulator tracks the latest
observation for that outpoint and cannot link a replacement with a different ID. Credit requires
the stated depth and a matching outpoint, destination and amount. A final invoice observation
survives a refused credit as well. On a transient first-write failure, the running watcher keeps
the admitted receipt in a bounded retry queue. It retries capture after expiry without reopening
the watch. A separate periodic component takes one batch at a time and uses its own write
checkout. The active watcher can derive its set and commit credits on its existing read and write
reservations. The retry component performs no rail calls. An on-chain retry registers the
outpoint and its binding. Credit still requires a fresh report of sufficient depth. If the API
exits before any database write lands, that
receipt can be lost at expiry. Retained history remains available to incident recovery.
[LDG-48/51](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L1703)

Each local API replica now has three read and four write checkouts. The stated request
concurrency stays one on each pool. The third periodic write checkout is for the settlement
sighting retry under [STO-55](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L291).
With its store's check-message connection (D-119), each API replica uses eight ordinary
connections: three read and four write checkouts and the message connection. With three workers,
the engine's D-94 budget is nine steady (six pool checkouts, the lock, the observer and the
message connection) and ten at startup, with the transient startup advance. Running components
therefore use eighteen of the local profile's twenty-one ordinary slots, leaving three for
operator, fixture and replication-test headroom. The offline migrator and its waiting runner
count four, one session and one message connection each; the offline release procedure stops
every component before they run, so they are budgeted against the same twenty-one with no
component running rather than added to the eighteen. A message connection's backend that
outlives its client is a residual backend outside these counts (D-119).

Exclude zero-confirmation broadcasts from durable capture. A mint or an unmined broadcast
allocates no follow row. Each row represents one mined output, including when a single transaction
creates several. Mining capacity over a bounded arrival window limits the outputs, independent of
the number of free mints. Drop rows from the follow set when the payment row exists or when the
deposit's configured maximum finality window ends, and delete those rows on the ordinary loop.
That same window guards pending-tenant reaping, and the deposit binding survives deletion.
[API-34](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/04-api-contract.md#L470)

Include the invoice through the deposit's expiry even if it has settled or been cancelled.
LDG-54 ties both rails to the same expiry. LDG-20 requires credit when a Lightning payment settles
concurrently with cancellation. The cancellation path targets unsettled invoices on unexpired
deposits and returns a known settlement with a refused cancellation. The watcher can therefore
credit it if the expiry passed during the call. Schema 6 adds the specified expiry index and
the implementation's pending settlement table offline, with shared-row semantics and rollback
floor 5.
[LDG-20](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/12-billing-and-ledger.md#L2236)
and [STO-13](https://github.com/douglaz/provisiond/blob/948115098169b1c6ca88ce00671d3088d4061d1e/05-persistence.md#L1604)
govern cancellation and release order.

Local validation used PostgreSQL 18.6, Nix 2.35.6, Rust 1.97.1, Cargo 1.97.0 and Python
3.14.7. With a private offline Cargo home the quick gate
`nix develop --offline --command bash tools/check.sh` exited 0. The focused command
`nix develop --offline --command python3 tests/postgres/harness.py --phase workflow
--case w4_watch_expiry --jobs 1 --seed 20261212 --evidence <run>/g5.json` exited 0.
Packet evidence `runs/followfull/g5.json` records the exact settlement requests, restarts,
a lookup miss, retirement at the finality bound, a final credit retry across expiry and restart,
a settled cancellation race and successful cleanup. With the same focused command
and a distinct evidence path per run, the base product with the new test and rail instrumentation
and a copy with the expiry predicate removed each exited 1 at the ordinary request assertion.
Removing the outpoint lookup or final receipt capture, or ignoring the settlement in a cancel
reply, also failed their intended assertions. Packet evidence is in
`runs/followfull/gate.out` and `runs/followred`, with a command result and manifest for each
control.

The same focused command with `runs/r3main/g7.json` exited 0 after disconnecting the first
sighting write before transmission on both rails. It also refused a credit, dropped the
output to zero confirmations and observed no credit until depth returned. The controls in
`runs/r3red/r3-first-write/` and `runs/r3red/r3-stale-depth/` exited 1 at those assertions.
The disposable current and baseline journeys with the same simulator are recorded in
`live/r3dev/summary.json` and `live/r3base/summary.json`.

### D-99. W6 controls for channel coverage after a lost reply

CNF-281 at the pin (`10-conformance-checklist.md:2114`) says “Order on one channel, resolve with
a driver configured to query only the other, and assert the outcome is **not** resolved-absent.
A driver that declares more than one channel and searches one fails.” PRV-38
(`02-provider-contract.md:1196`) requires the union “over every ordering channel the driver can
order through.” OPS-27 (`03-operation-lifecycle.md:556`) leaves the create unresolved when any
search cannot be made authoritative. OPS-33 (`03-operation-lifecycle.md:1735`) releases the
commitment after the negative window while the operation stays open.

- `w6_one_channel` reads only the first declared channel. The union step must fail at
  “resolution searches every declared channel,” with simulator journal entries for the union
  engine's searches of the operation naming only `orders`.
- `w6_incomplete_complete` treats the authority flag on a channel reply as true while preserving
  the resource-array check and read-error handling. The incomplete step must fail at “incomplete
  channel cannot establish absence,” with a non-authoritative `alternate` reply in the journal
  and an engine trace corroborating the stored absent resolution. Both switches use
  `test_defect` and are inert in the default build.
- With ordinary behavior, `w6_channels` checks that the released commitment still has a
  pending create and exactly one order. The same body and key return the original operation
  (API-11, `04-api-contract.md:1008`), with no additional order request through the later
  observed resolution. The forced unsearched close still checks the original no-search message.

The literal CNF-281 probe changes the account's declared channel and channel list to
`alternate` before the resolving engine starts. The original order and its accepted terms
both say `orders`. In the scratch run with no injected defect, the operation was aged 61 s,
`alternate` returned a complete empty result, and the engine committed `absent`. The simulator
still had the original resource, with no attached machine in the store. The probe is kept
outside the candidate in packet e1lr at `scratch/cnf281-reconfigured.patch`
(SHA-256 `feed327014ecca209f6d2e0dbfdd40ed681882fad38c4a832ee7240f25068634`).
The product repair was subsequently authorized in Q77 (D-100).

Development runs on 2026-12-12 used Nix 2.35.6, rustc 1.97.1, cargo 1.97.0, Python 3.14.7
and PostgreSQL 18.6. Each command ran through
`sh /var/tmp/provisiond-manager/packet-e1lr/tools/cargoenv.sh nix develop --offline --command`.
Times include shell setup, builds and cleanup. Paths in the evidence column are relative to packet
e1lr, outside the repository. Harness commands received
`--evidence` with the corresponding path. The probe and its final compilation ran in `scratch/cnf281`.

| Command in the development shell | Exit | Wall (s) | Result | Evidence |
|---|---:|---:|---|---|
| `python3 -m py_compile tests/postgres/controls.py tests/postgres/harness.py tests/postgres/simulator.py tests/postgres/w6.py /var/tmp/provisiond-manager/packet-e1lr/scratch/cnf281/tests/postgres/w6.py` | 0 | 1.07 | pass | `runs/pycompile` |
| `bash tools/check.sh` | 0 | 39.76 | pass, including the test-hooks build | `runs/gate` |
| `python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | 0 | 2.83 | pass | `runs/unit` |
| `python3 -m py_compile tests/postgres/w6.py` | 0 | 0.75 | pass | `runs/probecompile` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 73.10 | fail, CNF-281 false absence | `runs/probe/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 0 | 88.14 | pass | `runs/channels/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_skipped_passes --jobs 1` | 0 | 137.00 | pass | `runs/skipped/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_aged_wait_end --jobs 1` | 0 | 94.46 | pass | `runs/aged/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_unsearched_close --jobs 1` | 0 | 86.95 | pass, including refusal with the no-search message | `runs/unsearched/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_one_channel` | 1 | 76.05 | expected negative demonstration | `runs/one-channel/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_incomplete_complete` | 1 | 94.07 | expected negative demonstration | `runs/incomplete/evidence.json` |
| `python3 tests/postgres/harness.py --phase controls --case w6_controls --jobs 1` | 0 | 204.80 | pass, all six controls recognized | `runs/controls/evidence.json` |

The one-channel run's elapsed time uses its unit and exit record timestamps because its timing
line was malformed. All focused runs recorded successful cleanup.

### D-100. The order licence records the channel required for automatic resolution

**2026-12-12, Q77.** The recorded decision was “A: fix in this packet (Recommended)”.
The option shown called for searching the order's own channel or leaving resolution to the
operator, within the same $120 list and 12-hour caps. The resolver still searches the full
declared channel union when it can.

At pin `948115098169b1c6ca88ce00671d3088d4061d1e`:

- CNF-281 (`10-conformance-checklist.md:2114`) says “Order on one channel, resolve with a driver
  configured to query only the other, and assert the outcome is **not** resolved-absent.”
- PRV-38 (`02-provider-contract.md:1196`) says “The union MUST also be taken over every ordering
  channel the driver can order through”.
- OPS-27 (`03-operation-lifecycle.md:556`) requires “every ordering channel the driver reaches”
  and leaves any search that “cannot be made authoritative” unresolved. Its separate
  matched-and-gone route still requires the direct confirming read and the visibility window.
- OPS-33 (`03-operation-lifecycle.md:1735`) says “Once a bounded negative window has elapsed,
  the commitment MUST be closed and released in full even though the operation remains open”.
  The qualification for a known in-progress order still applies.

`license_order` records the channel used by the engine's order request in
`request_summary.correlator.channel`, in the same transaction as the correlator and the
`about_to_order_at` marker. The existing summary schema holds that field within
`correlator`. There is no migration or backfill. The admission snapshot holds the channel
known when the customer submitted the request, which can differ from the dispatcher's
channel. A repeated licence under the same claim must retain the originally licensed channel.

The resolver requires a search covering that recorded channel in addition to its ordinary
authority checks. If the record is missing on an older row or the driver can no longer query
the channel, the create stays open for operator resolution and the existing OPS-33 release
applies to the unresolved negative search. The guard also applies before the resolver uses
the separate OPS-27 matched-resource confirmation path.

Coverage of the licensed channel gates settlement. An in-progress report or a positive
single match awaiting confirmation still protects the commitment under OPS-27 and
OPS-33. The W6 case includes older rows with each kind of positive evidence and checks
the commitment after the negative window.

A later complete listing showing two distinct matches supersedes the earlier
single-match flag under OPS-27, even when the licensed channel is unknown.
The expired commitment then releases while the duplicate stays open for the
operator. An uncovered empty listing preserves the earlier positive evidence.

Two distinct exact matches from authoritative replies establish a duplicate
even if another channel fails or returns incomplete evidence. This can clear
a retained single-match flag without making the search authoritative for
settlement. The resolver records the channels that reported in-progress
matches. A complete search with confirming evidence clears earlier progress
only for source channels it actually covers. An authoritative duplicate can
clear progress on a covered source when the licensed channel is unavailable.
Older in-progress records without a source clear only when the search covers
the licensed channel and confirms delivery. A partial reread preserves known
progress, and fresh progress continues to protect the commitment.

The focused `w6_channels_reconfigured` case verifies reconfiguration and the missing
field on older rows. In the first Q77 run, a scratch patch removed the coverage guard
to restore the old current-catalogue verdict. That patch is in packet e1lr at
`scratch/cnf281-current-catalogue.patch`, SHA-256
`965028d5c75c5f1ceeb082bc2952015c6cecea348814cdcef41286de1fd933fe`.

Q77 development runs on 2026-12-12 used the same versions and development shell listed in
D-99. All focused commands exercised the deployed binaries against PostgreSQL and the local
simulators, with port base 25500 and an explicit `--evidence` path for each manifest. The
intentional negative run used `scratch/cnf281-defect`; all other commands used the candidate
worktree. Times include setup and cleanup.

| Command in the development shell | Exit | Wall (s) | Result | Logs |
|---|---:|---:|---|---|
| `python3 -m py_compile tests/postgres/controls.py tests/postgres/harness.py tests/postgres/simulator.py tests/postgres/w6.py` | 0 | 1.30 | pass | `runs/q77-compile` |
| `bash tools/check.sh` | 0 | 30.24 | pass, 76 Rust tests and the test-hooks build | `runs/q77-gate` |
| `python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | 0 | 2.73 | pass, 64 Python tests | `runs/q77-unit` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 0 | 85.20 | pass, reconfigured and legacy arms | `runs/q77-probe/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 58.76 | expected negative demonstration, complete other-channel listing | `runs/q77-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 0 | 69.50 | pass, two-channel union and same-key replay | `runs/q77-channels/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_skipped_passes --jobs 1` | 0 | 84.46 | pass | `runs/q77-skipped/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_aged_wait_end --jobs 1` | 0 | 81.58 | pass | `runs/q77-aged/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_unsearched_close --jobs 1` | 0 | 59.07 | pass, expected no-search refusal | `runs/q77-unsearched/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_one_channel` | 1 | 53.12 | expected negative demonstration, one channel searched | `runs/q77-one/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_incomplete_complete` | 1 | 67.95 | expected negative demonstration, incomplete listing counted as complete | `runs/q77-incomplete/evidence.json` |
| `python3 tests/postgres/harness.py --phase controls --case w6_controls --jobs 1` | 0 | 160.88 | pass, six expected negative demonstrations | `runs/q77-controls/evidence.json` |

The W6 control group recorded all six intended failures as expected negative demonstrations: `w6_blind_repeat` (7.46 s), `w6_non_exact` (8.68 s), `w6_release_timeout` (8.89 s), `w6_skip_startup` (10.73 s), `w6_one_channel` (9.57 s), `w6_incomplete_complete` (11.19 s).

The passing literal arm ordered once on `orders`, found only a complete empty `alternate`
listing after the window, left the create open and released its commitment. The legacy-shaped
arm also left the create open with the commitment released, despite a complete empty search of
`orders`. The provider still had the original resource in both arms. The scratch run observed
the resource still present and failed at “CNF-281 other-channel search cannot establish absence”
after recording `absent`. All focused manifests recorded passing cleanup.

The second candidate's development runs on 2026-12-12 used the same versions and
development shell listed in D-99. All focused commands used local PostgreSQL and
simulators, with port base 25500 and an explicit `--evidence` path. The catalogue,
positive-evidence and cross-operation defects ran in separate patched scratch trees.
All other commands used the candidate worktree. Times include setup and cleanup.

| Command in the development shell | Exit | Wall (s) | Result | Logs |
|---|---:|---:|---|---|
| `python3 -m py_compile tests/postgres/controls.py tests/postgres/harness.py tests/postgres/simulator.py tests/postgres/w6.py` | 0 | 0.93 | pass | `runs/r2-compile` |
| `bash tools/check.sh` | 0 | 25.38 | pass, 76 Rust tests and the test-hooks build | `runs/r2-gate` |
| `python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | 0 | 2.64 | pass, 64 Python tests | `runs/r2-unit` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 0 | 109.52 | pass, reconfigured and all legacy arms | `runs/r2-probe/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 100.84 | expected negative demonstration, complete other-channel listing | `runs/r2-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 97.32 | expected negative demonstration, positive evidence discarded | `runs/r2-progress-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 1 | 103.71 | expected negative demonstration, order under a second operation ID | `runs/r2-cross-id-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 0 | 76.71 | pass, two-channel union and same-key replay | `runs/r2-channels/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_skipped_passes --jobs 1` | 0 | 129.67 | pass | `runs/r2-skipped/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_aged_wait_end --jobs 1` | 0 | 109.96 | pass | `runs/r2-aged/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_unsearched_close --jobs 1` | 0 | 101.83 | pass, expected no-search refusal | `runs/r2-unsearched/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_one_channel` | 1 | 111.04 | expected negative demonstration, one channel searched | `runs/r2-one/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_incomplete_complete` | 1 | 104.40 | expected negative demonstration, incomplete listing counted as complete | `runs/r2-incomplete/evidence.json` |
| `python3 tests/postgres/harness.py --phase controls --case w6_controls --jobs 1` | 0 | 225.54 | pass, six expected negative demonstrations | `runs/r2-controls/evidence.json` |

The W6 control group recorded all six intended failures as expected negative demonstrations: `w6_blind_repeat` (11.01 s), `w6_non_exact` (11.46 s), `w6_release_timeout` (8.81 s), `w6_skip_startup` (9.04 s), `w6_one_channel` (10.53 s), `w6_incomplete_complete` (12.19 s).

The complete empty listings left the reconfigured and legacy creates open with the
commitment released. A reported in-progress legacy order and an exact legacy match
each kept the original 43 sat commitment open, with settlement still left to the
operator. In scratch, restoring the old catalogue-only policy recreated false
absence. Discarding positive evidence recreated the premature release. Sending an
extra order to the simulator under a different operation ID triggered the
aggregate check “one order request through incomplete-channel recovery”. All
focused manifests recorded passing cleanup. The intentional patches are recorded
against the candidate source.

| Scratch patch in packet e1lr | SHA-256 |
|---|---|
| `scratch/cnf281-defect-r2.patch` | `0eb2ffe5179601c14a6ab89b640257a0f952f96d8dbbca0daee3d9a7f2aa29bd` |
| `scratch/cnf281-progress-defect.patch` | `57a879f29bb1b1c1a99e771ccdc98b8f45d02941c5e19ac1686157ba1a18f45b` |
| `scratch/cnf281-cross-id-defect.patch` | `a9dca2912e6403bc0ccad712edb1e3fe21d01201b002ec6db66b13699fe74a86` |

The third candidate's development runs on 2026-12-12 used the same versions and
development shell listed in D-99. All focused commands used local PostgreSQL and
simulators, with port base 25500 and an explicit `--evidence` path. The four
intentional defects ran in separate patched scratch trees.
All other commands used the candidate worktree. Times include setup and cleanup.
The initial catalogue-defect attempt exited during compilation because the
scratch patch removed a binding now used by the duplicate check. It produced no
scenario result. The corrected scratch patch treats the catalogue as covered.

| Command in the development shell | Exit | Wall (s) | Result | Logs |
|---|---:|---:|---|---|
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 38.46 | scratch build failed, scenario did not run | `runs/r3-defect` |
| `python3 -m py_compile tests/postgres/controls.py tests/postgres/harness.py tests/postgres/simulator.py tests/postgres/w6.py` | 0 | 1.47 | pass | `runs/r3-compile` |
| `bash tools/check.sh` | 0 | 42.06 | pass, 76 Rust tests and the test-hooks build | `runs/r3-gate` |
| `python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | 0 | 2.52 | pass, 64 Python tests | `runs/r3-unit` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 0 | 95.49 | pass, reconfigured and all legacy arms | `runs/r3-probe/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 122.24 | expected negative demonstration, complete other-channel listing | `runs/r3-catalogue-red/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 117.28 | expected negative demonstration, duplicate kept reserved | `runs/r3-duplicate-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 108.44 | expected negative demonstration, positive evidence discarded | `runs/r3-progress-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 1 | 116.70 | expected negative demonstration, order under a second operation ID | `runs/r3-cross-id-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 0 | 109.54 | pass, two-channel union and same-key replay | `runs/r3-channels/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_skipped_passes --jobs 1` | 0 | 117.11 | pass | `runs/r3-skipped/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_aged_wait_end --jobs 1` | 0 | 100.32 | pass | `runs/r3-aged/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_unsearched_close --jobs 1` | 0 | 108.09 | pass, expected no-search refusal | `runs/r3-unsearched/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_one_channel` | 1 | 88.42 | expected negative demonstration, one channel searched | `runs/r3-one/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_incomplete_complete` | 1 | 83.07 | expected negative demonstration, incomplete listing counted as complete | `runs/r3-incomplete/evidence.json` |
| `python3 tests/postgres/harness.py --phase controls --case w6_controls --jobs 1` | 0 | 255.08 | pass, six expected negative demonstrations | `runs/r3-controls/evidence.json` |

The W6 control group recorded all six intended failures as expected negative demonstrations: `w6_blind_repeat` (24.58 s), `w6_non_exact` (20.47 s), `w6_release_timeout` (13.96 s), `w6_skip_startup` (15.53 s), `w6_one_channel` (32.63 s), `w6_incomplete_complete` (19.69 s).

The complete empty listings left the reconfigured and legacy creates open with the
commitment released. A reported in-progress legacy order and an exact legacy match
each kept the original 43 sat commitment open, with settlement still left to the
operator. A later complete listing with two exact matches cleared the single-match
flag and let the expired commitment release without resolving the create.
In scratch, restoring the old catalogue-only policy recreated false absence.
Keeping the old single-match flag reproduced a commitment incorrectly left
open. Discarding positive evidence recreated the premature release. Sending an
extra order to the simulator under a different operation ID triggered the
aggregate check “one order request through incomplete-channel recovery”. All
focused manifests recorded passing cleanup. The intentional patches are recorded
against the candidate source.

| Scratch patch in packet e1lr | SHA-256 |
|---|---|
| `scratch/cnf281-catalogue-r3.patch` | `ccb074d615e029ddd495513851ec34ffa5a8d7dbad81af359a7b848209a7ad70` |
| `scratch/cnf281-duplicate-r3.patch` | `dba88592925fb2ad30b22dbeb48a4e83ef9e71ba6dfd9f5d0639dcda14b2e89a` |
| `scratch/cnf281-progress-r3.patch` | `3d1a1f038438e6ec171e49b50230c56b763de2e7f5657c17384770e46e536e43` |
| `scratch/cnf281-cross-id-r3.patch` | `a9dca2912e6403bc0ccad712edb1e3fe21d01201b002ec6db66b13699fe74a86` |

The additional funding repair's development runs used the same versions and
development shell listed in D-99. All focused commands used local PostgreSQL and
simulators, with port base 25500 and an explicit `--evidence` path. The six
intentional defects ran in separate patched scratch trees. All other commands
used the candidate worktree. Times include setup and cleanup.

| Command in the development shell | Exit | Wall (s) | Result | Logs |
|---|---:|---:|---|---|
| `python3 -m py_compile tests/postgres/controls.py tests/postgres/harness.py tests/postgres/simulator.py tests/postgres/w6.py` | 0 | 1.16 | pass | `runs/r4-compile` |
| `bash tools/check.sh` | 0 | 28.19 | pass, 76 Rust tests and the test-hooks build | `runs/r4-gate` |
| `python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | 0 | 3.02 | pass, 64 Python tests | `runs/r4-unit` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 0 | 136.71 | pass, reconfigured and all legacy arms | `runs/r4-probe/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 77.35 | expected negative demonstration, complete other-channel listing | `runs/r4-catalogue-red/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 94.89 | expected negative demonstration, duplicate kept stale progress | `runs/r4-old-progress-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 105.28 | expected negative demonstration, incomplete alternate protected a stale single match | `runs/r4-partial-duplicate-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 84.07 | expected negative demonstration, duplicate kept reserved | `runs/r4-duplicate-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 69.81 | expected negative demonstration, positive evidence discarded | `runs/r4-progress-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 1 | 62.79 | expected negative demonstration, order under a second operation ID | `runs/r4-cross-id-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 0 | 87.37 | pass, two-channel union and same-key replay | `runs/r4-channels/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_skipped_passes --jobs 1` | 0 | 103.09 | pass | `runs/r4-skipped/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_aged_wait_end --jobs 1` | 0 | 126.71 | pass | `runs/r4-aged/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_unsearched_close --jobs 1` | 0 | 104.65 | pass, expected no-search refusal | `runs/r4-unsearched/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_one_channel` | 1 | 71.66 | expected negative demonstration, one channel searched | `runs/r4-one/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_incomplete_complete` | 1 | 72.40 | expected negative demonstration, incomplete listing counted as complete | `runs/r4-incomplete/evidence.json` |
| `python3 tests/postgres/harness.py --phase controls --case w6_controls --jobs 1` | 0 | 201.59 | pass, six expected negative demonstrations | `runs/r4-controls/evidence.json` |

The W6 control group recorded all six intended failures as expected negative demonstrations: `w6_blind_repeat` (14.25 s), `w6_non_exact` (13.55 s), `w6_release_timeout` (14.28 s), `w6_skip_startup` (12.79 s), `w6_one_channel` (10.00 s), `w6_incomplete_complete` (11.27 s).

The complete empty listings left the reconfigured and legacy creates open with the
commitment released. A reported in-progress legacy order and an exact legacy match
each kept the original 43 sat commitment open, with settlement still left to the
operator. Two exact matches cleared a stale single-match flag even when the
alternate reply was incomplete. A later complete search for a legacy order
previously in progress cleared the stale progress flag on two confirmed
matches. Each duplicate stayed open for the operator with 0 reserved sats.
In scratch, restoring the old catalogue-only policy recreated false absence.
Keeping either stale flag reproduced a commitment incorrectly left open.
Discarding positive evidence recreated the premature release. Sending an
extra order to the simulator under a different operation ID triggered the
aggregate check “one order request through incomplete-channel recovery”. All
focused manifests recorded passing cleanup. The intentional patches are recorded
against the candidate source.

| Scratch patch in packet e1lr | SHA-256 |
|---|---|
| `scratch/cnf281-catalogue-r4.patch` | `71c76568da2fb22719abeaafbbc9f0042b7dbef172d0ddcac597ee22b8f9d23f` |
| `scratch/cnf281-old-progress-r4.patch` | `9f233439fb474b17b7a50d3fcdced9c9c1b2fd82c86d6426e3e291abc2b85860` |
| `scratch/cnf281-partial-duplicate-r4.patch` | `e71b31e51c8075b80998ec3ebc3adb1416fb0dbad318bf1e67ef044bce74c54a` |
| `scratch/cnf281-duplicate-r4.patch` | `662587dd230a97872d3b9fdac216fe1e6da0bc9a5ed19a9e78eaf0a26a3d1274` |
| `scratch/cnf281-progress-r4.patch` | `8b5c0fa74a254dc64c16cdfefa78371cc06a6f2f3f99c25f3faaaa7da6402772` |
| `scratch/cnf281-cross-id-r4.patch` | `c29ba5f948add7f4e2ade44e11f726a5025d60eaa3e17629fdbb9e7be2a05d9c` |

The channel-specific progress repair's development runs used the same versions and
development shell listed in D-99. All focused commands used local PostgreSQL and
simulators, with port base 25500 and an explicit `--evidence` path. The eight
intentional defects ran in separate patched scratch trees. All other commands
used the candidate worktree. Times include setup and cleanup.

| Command in the development shell | Exit | Wall (s) | Result | Logs |
|---|---:|---:|---|---|
| `python3 -m py_compile tests/postgres/controls.py tests/postgres/harness.py tests/postgres/simulator.py tests/postgres/w6.py` | 0 | 1.40 | pass | `runs/r5-compile` |
| `bash tools/check.sh` | 0 | 41.47 | pass, 76 Rust tests and the test-hooks build | `runs/r5-gate` |
| `python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | 0 | 2.67 | pass, 64 Python tests | `runs/r5-unit` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 0 | 146.70 | pass, reconfigured and all legacy arms | `runs/r5-probe/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 108.90 | expected negative demonstration, complete other-channel listing | `runs/r5-catalogue-red/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 112.20 | expected negative demonstration, known dispatch-channel progress lost | `runs/r5-unsearched-order-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 108.70 | expected negative demonstration, legacy progress source ignored | `runs/r5-unsearched-progress-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 106.67 | expected negative demonstration, duplicate kept stale progress | `runs/r5-old-progress-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 149.26 | expected negative demonstration, incomplete alternate protected a stale single match | `runs/r5-partial-duplicate-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 127.94 | expected negative demonstration, duplicate kept reserved | `runs/r5-duplicate-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 123.10 | expected negative demonstration, positive evidence discarded | `runs/r5-progress-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 1 | 94.95 | expected negative demonstration, order under a second operation ID | `runs/r5-cross-id-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 0 | 86.50 | pass, two-channel union and same-key replay | `runs/r5-channels/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_skipped_passes --jobs 1` | 0 | 116.38 | pass | `runs/r5-skipped/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_aged_wait_end --jobs 1` | 0 | 100.53 | pass | `runs/r5-aged/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_unsearched_close --jobs 1` | 0 | 83.23 | pass, expected no-search refusal | `runs/r5-unsearched/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_one_channel` | 1 | 97.76 | expected negative demonstration, one channel searched | `runs/r5-one/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_incomplete_complete` | 1 | 96.39 | expected negative demonstration, incomplete listing counted as complete | `runs/r5-incomplete/evidence.json` |
| `python3 tests/postgres/harness.py --phase controls --case w6_controls --jobs 1` | 0 | 362.58 | pass, six expected negative demonstrations | `runs/r5-controls/evidence.json` |

The W6 control group recorded all six intended failures as expected negative demonstrations: `w6_blind_repeat` (54.53 s), `w6_non_exact` (37.47 s), `w6_release_timeout` (30.82 s), `w6_skip_startup` (30.31 s), `w6_one_channel` (28.55 s), `w6_incomplete_complete` (31.83 s).

The complete empty listings left the reconfigured and legacy creates open with the
commitment released. A reported in-progress legacy order and an exact legacy match
each kept the original 43 sat commitment open, with settlement still left to the
operator. Two exact matches cleared a stale single-match flag even when the
alternate reply was incomplete. A later complete search for a legacy order
previously in progress cleared the stale progress flag on two confirmed
matches on the channel that had reported progress. Each of these duplicates
stayed open for the operator with 0 reserved sats. In both reconfigured
in-progress arms, `orders` supplied the progress report and a later complete
search on `alternate` supplied the duplicates. Each kept 43 sats reserved.
Scratch copies that ignored the source released the commitments too early.
In scratch, restoring the old catalogue-only policy recreated false absence.
Keeping either stale flag reproduced a commitment incorrectly left open.
Discarding positive evidence recreated the premature release. Sending an
extra order to the simulator under a different operation ID triggered the
aggregate check “one order request through incomplete-channel recovery”. All
focused manifests recorded passing cleanup. The intentional patches are recorded
against the candidate source.

| Scratch patch in packet e1lr | SHA-256 |
|---|---|
| `scratch/cnf281-catalogue-r5.patch` | `e08a9b161e122f6997f1f436f96c7e2b819c7bb28420f7f08c3c5be74f4af84c` |
| `scratch/cnf281-unsearched-order-r5.patch` | `9a4d30833b0a3ffe9e6684c32fd63fef6659f57a60edcd6dba550ebb1570405f` |
| `scratch/cnf281-unsearched-progress-r5.patch` | `b8d923bfd3c2d470429af4c24a253e0a32ff9fdd5595b5bda4ce316c6515a7b9` |
| `scratch/cnf281-old-progress-r5.patch` | `6d8186398c2c1438d8172c6fbd5bff2ea4cbddd10a4a07339cd9bcc01e35a80e` |
| `scratch/cnf281-partial-duplicate-r5.patch` | `85cb3f143c14f147c368a99bc37501080f6c49740bb6e7c0ff1a24187abf3c02` |
| `scratch/cnf281-duplicate-r5.patch` | `04ce4f0b3dcd83165d2901cf6aad36fb8962702759d6156ac5cf0190ab3836d2` |
| `scratch/cnf281-progress-r5.patch` | `13390aa59e787bb8a03aeaef2c2723b5dec2d8ea7ba4a70bb61b1b3fa1b4d669` |
| `scratch/cnf281-cross-id-r5.patch` | `c653b9c4d6a13d21e8f9a91b22c1510b02085161d5bccb6fdd588913fb1d9801` |

The subsequent OPS-33 repair clears progress from a covered source on an
authoritative duplicate listing even when the licensed channel is unsearched.
The `alternate-progress` arm in `w6_channels_reconfigured` licenses the order
on `orders` and obtains an authoritative in-progress report on `alternate`
after the negative window. The next authoritative `alternate` reply confirms
two distinct exact matches and reports no current progress. The repaired
resolver releases the 43-sat commitment and leaves the create open for the
operator. The simulator journal records one order request through both searches.
The scratch copy restores the old guard and leaves all 43 sats reserved. That run fails
the duplicate-release assertion after seeing the same evidence. The two
existing cases still retain 43 sats when the search omits the channel that
reported progress, with and without a recorded order channel.

The repair used the D-99 tool versions and development shell. The focused
commands used the simulator and PostgreSQL, port base 25500 and the evidence
paths shown below. Times include setup and cleanup. Only the expected
negative `r6-alternate-progress-defect` used a scratch copy of the prior
resolver with the new test. Its patch relative to the repaired source is
`scratch/cnf281-alternate-progress-r6.patch` in packet e1lr, SHA-256
`b3b62e3ea2bf18f490f1ff722e753db48775bcc9ffc941a2903f76b3bcdfaeaf`.

| Command in the development shell | Exit | Wall (s) | Result | Logs |
|---|---:|---:|---|---|
| `python3 -m py_compile tests/postgres/controls.py tests/postgres/harness.py tests/postgres/simulator.py tests/postgres/w6.py` | 0 | 1.35 | pass | `runs/r6-compile` |
| `bash tools/check.sh` | 0 | 31.67 | pass, 76 Rust tests and the test-hooks build | `runs/r6-gate` |
| `python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | 0 | 2.99 | pass, 64 Python tests | `runs/r6-unit` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 0 | 128.63 | pass, covered source releases and omitted source retains | `runs/r6-probe/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_reconfigured --jobs 1` | 1 | 147.32 | expected negative demonstration, stale alternate progress kept 43 sats | `runs/r6-alternate-progress-defect/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1` | 0 | 96.08 | pass, complete union and same-key replay | `runs/r6-channels/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_skipped_passes --jobs 1` | 0 | 126.13 | pass | `runs/r6-skipped/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_aged_wait_end --jobs 1` | 0 | 105.51 | pass | `runs/r6-aged/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels_unsearched_close --jobs 1` | 0 | 87.83 | pass, expected no-search refusal | `runs/r6-unsearched/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_one_channel` | 1 | 86.89 | expected negative demonstration, one channel searched | `runs/r6-one/evidence.json` |
| `python3 tests/postgres/harness.py --phase w6 --case w6_channels --jobs 1 --defect w6_incomplete_complete` | 1 | 97.20 | expected negative demonstration, incomplete reply counted as complete | `runs/r6-incomplete/evidence.json` |
| `python3 tests/postgres/harness.py --phase controls --case w6_controls --jobs 1` | 0 | 232.73 | pass, six expected negative demonstrations | `runs/r6-controls/evidence.json` |

The W6 control set verified these six intended failures and their activations: `w6_blind_repeat` (12.52 s), `w6_non_exact` (18.41 s), `w6_release_timeout` (8.97 s), `w6_skip_startup` (9.38 s), `w6_one_channel` (11.96 s), `w6_incomplete_complete` (15.03 s).

### D-101. Specification pin for the constrained pilot

**2026-12-13.** W9 follows the specification's constrained-pilot amendment. The pin moves from
`948115098169b1c6ca88ce00671d3088d4061d1e` to `d0847f7e2f809f80896b836a4e5635d4b21d2bf2`.
The owner made three recorded decisions.

- Q76 (2026-12-12), “E: limit what it can lose (Recommended)”. The option shown was “One machine,
  own account, your spending cap, pretend money. Proves spending limits, cleanup, credential and
  crash recovery first. Needs a spec change; offline test first ($120 cap).”
- Q80, “A: merge now (Recommended)”. The option shown was “merge now; then the new pin follows,
  and Q9/Q72 give way to it for this one pilot”.
- Q76-2 (2026-12-12), “provisiond first (Recommended)”. A script finding is P1 only if it misses a
  defect the packet must catch. The relayed instruction also includes a check that passes on
  master where it must fail. The other findings are P2 with no extra round.

The pin permits one constrained pilot after its gate is met and its record independently
reviewed, on the owner's recorded go-ahead. [ADR-0049](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/docs/adr/0049-one-constrained-pilot-is-bounded-by-what-it-can-lose.md#L35)
explains the choice. The conformance map records three W10 rows on the following basis.

- [OVR-20](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/00-overview.md#L364)
  requires one dedicated account, one machine, per-order approval within the stated cap, no
  customer money, and independent provider reads through confirmed cleanup. Before the first real
  call, the admission record must account for every waiting item under exactly one allowed reason,
  include the required worst case, and receive independent review. The [OVR-19 cap row](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/00-overview.md#L556)
  says `human` and `no` for startup validation, so the map folds it into the OVR-20 operator procedure.
  W10 owns admission and W11 owns the exposure figures. The stop procedure also depends on
  `allow_orders` and the OPS-43 claim refusal. The map marks OVR-20 `not implemented`.
- [CNF-374](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/10-conformance-checklist.md#L4887)
  is demonstrated last before the first real call and again after any change to the pilot
  configuration. It exercises the admission record and its waiting items, non-operator reachability,
  test-only deposit destinations, ordering enabled and disabled (including a queued create across
  restart), a withheld approval above the cap, and cleanup after late allocation or release. The
  existing API listener, simulated deposit and OPS-43 rows supply paths or fixtures. W10 must drive
  them with the pilot configuration and assertions. The CNF-374 row is `not implemented`.
- [API-57](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/04-api-contract.md#L642)
  exempts the pilot from distribution for the duration of [SEC-43's exception](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/07-security-requirements.md#L336),
  from go-ahead to pilot end or first customer. [SEC-55](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/07-security-requirements.md#L365)
  leaves its time bound standing. [RSC-44](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/06-rescue-install.md#L486)
  points to the same distribution exception because there are no other tenants' servers to reach.
  Those four changes need no code. The existing API-57 funding and assignment row keeps its status.
- [LDG-7](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/12-billing-and-ledger.md#L117)
  permits valueless test units for the pilot, excludes their balances from create, float and stress
  checks once it ends, allows closing postings and preserves LDG-75 native cost accrual. The pilot
  ledger stays out of deployments whose rails take funds of value. The prototype has no pilot-end
  state, so the pilot amendment is `not implemented` in W10.

The checklist preamble, F50, glossary, README and executive summary now point to the exception.
The lock records the new tree and blobs for README, checklist, API contract, ledger and overview.
It adds ADR-0049 because the map and this record cite it. `SPEC_COMMIT`, the harness's `SPEC` and
the three document pin declarations agree. The three living documents repin 529 existing links
(527 map, one scope, one exposure). Of these, 131 map anchors move to identical source text and
the 130 numeric labels that show those moved anchors advance with them. Existing status words,
historical decision citations, evidence, the W7 baseline and tracker text are preserved.

**W10 reading, not run.** [DOM-16](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/01-domain-model.md#L609)
requires the false flag to suppress the ordering capability. [CNF-55](https://github.com/douglaz/provisiond/blob/d0847f7e2f809f80896b836a4e5635d4b21d2bf2/10-conformance-checklist.md#L379)
requires a restart with only that flag changed and a refusal at OPS-43's step 3. At the base,
`pricing::validate_descriptor` refused a descriptor that declared `provision_virtual` with
`allow_orders` false (`src/pricing.rs:328`), and engine startup called it
(`src/engine/dispatch.rs:16`). A restart that changes only the flag may therefore fail at
startup, before the queued create reaches its claim. Neither DOM-16 nor CNF-55 had a map row at
the base. This repin makes the dependency visible for W10. The runtime path was not exercised.

Development was offline. Git 2.56.1 and Python 3.14.10 drove the local checks.
The development shell used Nix 2.35.6, rustc 1.97.1, cargo 1.97.0, Python 3.14.7 and
PostgreSQL 18.6. `PKT` denotes the packet's working folder.
The gate and focused cases ran in capped units via `PKT/tools/cargoenv.sh`. The focused runs used
port base 25500 and separate roots under the packet's harness folder.
The raw logs and manifests are under `PKT/runs/`. The exposure test needs `PYTHONPATH=tools`
to find the calculator. The calculator and test files were kept as they were.

| Command from the worktree | Exit | Wall (s) | Result |
|---|---:|---:|---|
| `python3 -I PKT/tools/check_pin.py PKT/spec --write` | 0 | 0.140 | recomputed lock, matches the measured hashes |
| `python3 -I PKT/tools/remap_links.py PKT/spec docs/conformance-map.md docs/scope.md docs/exposure.md` | 0 | 1.462 | remapped all three living files |
| `python3 -I PKT/tools/check_map.py --refresh-labels PKT/spec` | 0 | 0.048 | updated visible line numbers |
| `python3 -m unittest tools/test_exposure.py` | 1 | 0.064 | fail, default module path could not import exposure |
| `python3 -I PKT/tools/check_pin.py PKT/spec` | 0 | 0.149 | pass |
| `python3 -I PKT/tools/remap_links.py PKT/spec docs/conformance-map.md docs/scope.md docs/exposure.md --check` | 0 | 0.027 | pass |
| `python3 -I PKT/tools/check_map.py links PKT/spec` | 0 | 0.334 | pass |
| `python3 -I PKT/tools/check_map.py coverage PKT/spec` | 0 | 0.062 | pass |
| `python3 tools/exposure.py evidence/w11/inputs.json --check-page docs/exposure.md` | 0 | 0.076 | pass |
| `env PYTHONPATH=tools python3 -m unittest tools/test_exposure.py` | 0 | 0.776 | pass |
| `python3 -m py_compile tests/postgres/harness.py` | 0 | 0.266 | pass |
| `nix develop --offline --command bash tools/check.sh` | 0 | 56.037 | pass, 76 Rust tests including the pin check |
| `nix develop --offline --command python3 tests/postgres/harness.py --phase workflow --case w4_settlement --jobs 1 --evidence PKT/runs/settlement/manifest.json` | 0 | 79.271 | pass in the simulator |
| `nix develop --offline --command python3 tests/postgres/harness.py --phase workflow --case w4_read_deadline --jobs 1 --evidence PKT/runs/read-deadline/manifest.json` | 0 | 101.588 | pass in the simulator |
| `nix develop --offline --command python3 tests/postgres/harness.py --phase workflow --case w4_listing_setting --jobs 1 --evidence PKT/runs/listing-setting/manifest.json` | 0 | 89.098 | pass in the simulator |
| `python3 -I PKT/tools/check_manifests.py` | 0 | 0.065 | pass, three matching pins and successful cleanup |

The blocking smoke took 1.424 s. All three focused manifests record the new specification pin
and successful cleanup, with no listeners in the harness port range after the runs.
`w4_settlement` funds each tenant with one simulated Lightning payment and checks activation
before its settlement assertions. Two-rail funding and the distinct-account assertion are in
the unfiltered W4 workflow, which was not run here.

The citation check requires a Markdown link to OVR-20 in the scope paragraph. With that citation
pointed at the cap register in memory, the link check exited 0 in 0.258 s before the repair
and exited 1 in 0.178 s on the OVR-20 assertion after the repair. The intact
blocking smoke exited 0 in 1.228 s. With the correct link wrapped in inline code in memory,
the link check exited 0 in 0.221 s before checking the Markdown link itself and exited 1
in 0.215 s on the expected assertion afterward. The wrong anchor still exited 1 on that
assertion in 0.179 s.

### D-102. Shared journeys and a local blocking tier

Cargo builds the checkout's four deployed entry points and reports the executable paths.
The runner copies and hashes those files under the build lock. The existing two-node workflow
applies migrations and runs the API and engine against local provider and rail simulators.
A private `CARGO_TARGET_DIR` can retain Cargo's outputs in its `provisiond-journey` subdirectory.
The manifest compares the deployed hashes with the recorded build and re-derives the checkout
digest before publication.

Each case declares its ordered steps. A step's successful return completes its start/end
pair. The runner compares the whole sequence and checks owned paths, children, port reservations,
authentication material and assigned listeners after harness cleanup. It then verifies that the
invocation released its build output and port socket before publishing the verdict. Raw logs
and checked manifests stay under the private run root. One 20-minute deadline includes 90
seconds reserved for teardown and reporting. Host preflight waits for load at most 24 and a clear listener band
on 25500–25999, with a 60 GiB free-space floor on `/`.

The full case uses the ordinary create, lost-reply and delete fixtures. The Journey provider
drains queued connections and joins active handlers after the engine and API stop. The final
journal must include its drain marker and exactly one order through shutdown (OPS-12/27/29). A
snapshot after each product step checks ledger prefixes and balances (LDG-5/6, STO-22),
actual simulated payment credits (LDG-47, STO-30/31), setup and first-unit settlement
(LDG-39), and closure without usage debits on deletion within the prepaid hour (PRV-13,
LDG-32/38/74). The sensitivity runs exercise the skipped
step, retained path, proposed wrong digest and existing blind-repeat hook. Each child must
exit 1 at its named assertion with activation evidence and a checked teardown, including
removal of the deliberately retained path. The journey selectors are opt-in.

Define a new step and case in `tests/postgres/journey.py`. This case checks the caller's balance
after a settled order in the same fixture.

```python
def read_balance(journey):
    view = journey.workflow.request('GET', '/v1/balance', tenant=journey.tenant)
    return journey.check('balance_after_order', view['balance_sats'] == 84,
                         'journey balance after order differs from the expected charges')

CASES['journey_balance'] = (
    *COMMON, Journey.order_claim_settlement, read_balance, Journey.delete,
)
```

Run the new case with
`python3 tests/postgres/harness.py --phase journey --case journey_balance --jobs 1`
in a capped, private allocation. The case gets the same step inventory, deadline, build and
cleanup checks. A scenario can use `money_snapshot` and `appended_ledger` for its own
monetary transitions.

`tools/warm.sh` prepares the complete Rust gate cache and the four default smoke executables
under one advisory lock. Run it outside the blocking path at packet start and after a change
that invalidates its receipt. `bash tools/blocking.sh` starts the offline Nix development
shell under its deadline. Inside the shell it checks the source identity and recorded
outputs before running the Rust gate and Python units in parallel. Smoke follows them and
copies the prepared binaries. If the cache is stale or any command attempts to compile,
the tier exits non-zero and names the warm-up command. Smoke's service-manager query gets
the remaining work budget before the teardown reserve. The final report shows the checks'
status and elapsed time when reporting begins, including launch queue time when supplied
by the caller. The outer command bounds the write and measures elapsed time again before
returning its final status. A stalled report or spent budget produces the fixed deadline
error and a non-zero exit. The complete
iteration and PostgreSQL suites run detached against the exact candidate and remain
required before merge. Run the full journey separately against the committed candidate.

The blocking tier's split was measured independently under capped units. Cold
`bash tools/warm.sh` (`ww5`) exited 0 in 137.749 seconds (137.857 end to end). Warm
`bash tools/blocking.sh` (`wp5`) exited 0 in 36.219 seconds (36.303 end to end). With an older
checkout receipt in place, `bash tools/blocking.sh` (`bs5`) refused in 1.406 seconds
(1.480 end to end, exit 1). The handoff holds the repeat checks on the complete candidate.

Measured on Linux x86_64 with Nix 2.35.6, Python 3.14.7, Cargo 1.97.0, Rust 1.97.1 and
PostgreSQL 18.6. The runs used port base 25500, one harness worker, capped units, and the
packet-local offline Cargo environment. Each command below ran inside
`nix develop --offline --command sh PKT/tools/cargoenv.sh`. Cold means a fresh Cargo target
directory with the offline dependency registry already present. Warm reuses that target
directory and boots a fresh database pair. The blocking tier also reports its own wall time.

| Command | Run | Exit | Wall seconds |
|---|---|---:|---:|
| `python3 -m py_compile tests/postgres/controls.py tests/postgres/harness.py tests/postgres/journey.py tests/postgres/runner.py tests/postgres/w5.py tests/postgres/w6.py` | `p1` | 0 | 1.562 |
| `python3 -m unittest discover -s tests/postgres -p 'test_*.py'` | `u1` | 0 | 4.213 |
| `bash tools/check.sh` | `g0` | 0 | 63.575 |
| `python3 tests/postgres/harness.py --phase journey --case journey_smoke --jobs 1 --evidence RUN/s1/smoke.json` | `s1`, cold | 0 | 58.432 |
| `python3 tests/postgres/harness.py --phase journey --case journey_smoke --jobs 1 --evidence RUN/s2/smoke.json` | `s2`, warm | 0 | 11.064 |
| `python3 tests/postgres/harness.py --phase journey --case journey_full --jobs 1 --evidence RUN/f2/full.json` | `f2` | 0 | 14.306 |
| `python3 tests/postgres/harness.py --phase controls --case journey_controls --jobs 1 --evidence RUN/c1/controls.json` | `c1` | 0 | 49.687 |
| `python3 tests/postgres/harness.py --phase controls --case w6_controls --jobs 1 --evidence RUN/w0/controls.json` | `w0` | 0 | 213.058 |
| `bash tools/blocking.sh` before the warm-up split | `b0`, cold | 0 | 110.451 |
| `bash tools/blocking.sh` before the warm-up split | `b1`, warm | 0 | 26.003 |

The timings are in `PKT/runs/<run>/timing`. Here `PKT` is the packet folder and `RUN` is
`/var/tmp/provisiond-pgharness/journey`. Each of the four journey control children and six
W6 control children exited 1 at its intended assertion. The aggregate manifests record
the individual timings and evidence paths. The development measurements were collected
before this record was written. The complete candidate is checked again before review.

## Open


| ID | Choice | Where resolved | Required basis (implementation plan, section 9) | Status |
|---|---|---|---|---|
| D-6 production parameters | Production capacity, timeout, retry, alarm and restart selection | Future deployment | OVR-19 constraints and measured production deployment behavior | open; local prototype evidence selects no production policy |
| D-8 | First real provider path and spending limit | W10/W11 | "Current provider evidence and explicit operator approval." | open; needs the owner |
| D-9 | Fleet/exposure limits | W11 | "Stated assumptions and measured recovery, not arbitrary defaults." | open; fleet limit and admission stop rule decided; escalation ownership and acceptable exposure open until a pilot is proposed. [D-96](#d-96-operator-answers-on-the-exposure-worksheet) |

When an open entry is settled, move it to "Settled" with the exact versions, commands, exit statuses
and evidence paths that meet its basis. Preference, scope and cost questions go to the owner.

### Provisional recovery fixture parameters (production D-6 remains open)

| Fixture input | Requirement | Value / scope |
|---|---|---|
| Re-derivation interval | STO-54/56, OVR-19 | 3 seconds in the isolated recovery fixture only |
| Derivation skip | STO-54, OVR-19 | 10000 indices; demonstrated only against the fixture's independently recorded removed allocations |

Existing store, checkout, startup, stop-record, visibility and bootstrap bounds are unchanged.
No production recovery point, allocation-loss bound, capacities or alarms are selected.

### D-103. Loopback LNVPS client

**2026-12-13.** A1 follows the pay-first amendment at
`3e5fb4446a957ce8d9c55d9cc903dee1111b273e` ([PRV-51](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L242)). The adapter uses the user API at
`4da5d8a2a28a7dd72567e1cc1ecbc0b2c4191d1b`. The trial's order, boot and renewal replies provide
the recorded response shapes. The customer-facing engine has no path to this adapter.

- [PRV-44](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L96), [PRV-33](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L1178) and [PRV-40](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L1330). The
  synchronous declaration has one standard `pay_first` channel, no verified correlator and
  `offer_is_resource: false`. It reports 20 order requests per 3,600 seconds, the upstream
  `AccountAction::VmOrder` default in `lnvps_api_common/src/account_limit.rs`. This documents
  the provider limit. [PRV-4](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L25) and [DOM-16](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/01-domain-model.md#L609) keep
  `allow_orders` false and `list_offers` as the only capability. There are no declared mutation
  evidence sources or surviving attachments. Visibility is unmeasured with zero samples and no
  declared bound. Cancellation, traffic, billing and rescue fields with no declaration are null.
- [DOM-9](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/01-domain-model.md#L185), [PRV-13c](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L726) and [PRV-50](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L141).
  Standard region-scoped templates use the template id and numeric provider region id as strings.
  Prices are exact fixed-point strings from the primary cost plan. One BTC is 100 billion
  millisatoshis. The seeded integer 10,000,000 maps to `"0.0001"` BTC, and even one millisatoshi
  maps exactly to `"0.00000000001"` BTC. EUR, USD, GBP, CAD, CHF and AUD use cents. The adapter
  omits currencies with no declared scale, custom templates that require a separate configuration
  and price calculation, and intervals the `hour` and `month` contract cannot express. The
  standard order creates a line item with zero setup fee (`provisioner/vm.rs`). One hour
  has a billing unit of 3,600 seconds. A calendar month stays `month` with a null billing unit
  and null seconds. No customer rate, whole-satoshi first unit, runway or outage limit is
  available. Those values stay null and all entries stay unsellable. No image install strategy
  is declared. An omitted provider transfer allowance means `unlimited`. Where the provider
  reports an allowance, its raw GB value stays in metadata and the bound stays null while
  there is no headroom declaration or sale evidence.
- [DOM-7](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/01-domain-model.md#L114) and [PRV-12](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L313). Provider IDs stay
  distinct from engine UUIDs. The driver reports the provider's creation time, template region,
  address hosts in reported order and known PTRs. The engine owns tenant/UUID and update
  timestamps. LNVPS supplies no machine name. `running` and `stopped` map directly, and
  `creating` and `waitingforip` map to `provisioning`. The trial's no-expiry VM with a
  subscription, unallocated MAC, no addresses and unknown power state maps to `requested`.
  Other unmapped states are `unknown`. A response for another machine id fails the read.
  Expiry and subscription id stay available as separate provider records.
- [PRV-5](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L33), [PRV-6](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L60), [PRV-7](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L66) and [PRV-41](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L1365).
  Each operation has a ten-second deadline covering the first-contact wait, any contact request
  and the operation's own request. Connections use numeric HTTP loopback, at most 16 KiB of
  response headers and at most 2 MiB of body. HTTP/1.0 selects length or connection-close framing. IDs
  consist of decimal digits, which are unreserved path bytes. Error text from LNVPS is discarded.
  A known successful mutation stays accepted even if its response body fails validation.
  A lost response or a server error after a write leaves acceptance unknown where the upstream
  may already have applied the write. Each call sends once.
- NIP-98 uses the request's absolute URL and method, and hashes the exact JSON bytes on writes.
  A fresh random UUID v4 `nonce` tag changes the NIP-01 event id on same-second requests. The
  BIP-340 signature uses the 32-byte event id with the crate's raw Schnorr operation. The probe
  holds its throwaway key in memory. It records method, URL, event id, kind, tag names, matching
  body digest and reply status, and checks two identical authenticated reads both succeed with
  distinct ids. The SSH key replies give the key id and name. The probe also checks the signed
  request's body digest against the public key file to verify which key was sent. Server refusal
  of a replay is outside the exit criterion. The local lost-order reply stub checks unknown
  acceptance and one send.
- A2 takes account credential loading, engine wiring, the recorded create sequence and its
  paid-and-delivered predicate. It owns invoice validation, operator-led reconciliation and
  settlement. The independent payer stays outside the deployment. A3 owns lifecycle work.

**First contact.** Under [PRV-52](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L71), the client sends a dedicated signed `GET /api/v1/ssh-key`
before any other request on the same provider address and public signing key in each process.
The LNVPS handler calls `upsert_user` and only reads VM and SSH-key lists (`lnvps_api/src/api/routes.rs:153–156,1435–1456`,
`lnvps_db/src/mysql.rs:427–440,1401–1408,2784–2790`). The machine read also calls `upsert_user`
(`lnvps_api/src/api/routes.rs:3280–3283`), which finds the existing account after first contact.
Replay tracking and per-IP rate counts are request bookkeeping under PRV-12 and PRV-52.
[PRV-44](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L96)
requires the descriptor to declare provider ordering limits under
[PRV-40](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L1330).

Concurrent callers share the first successful contact. Failure stops the operation before its own
request, with `details.accepted: false`. A 404 from first contact maps to `provider` and retains
its HTTP status. The process retains a credential's authentication rejection, while a later
operation can make its own contact attempt after other failures. Probe step 2 shows the separate
request and its successful response. The engine and provider-record checks for CNF-376 remain
pending.

### D-104. LNVPS pay-first creates

[ADR-0050](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/docs/adr/0050-a-pay-first-order-is-paid-outside-the-engine.md)
sets the deployment boundary. [PRV-51](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L242)
owns the ordered steps and the paid-and-delivered condition.

Engine and operator recovery provider calls use the configured account's driver. An LNVPS account has an explicit loopback
`base_url`, `credential_name`, `image_id`, `network` and `allow_orders` along with the seven wind-down terms,
`margin_bps`, `max_rate_outage_seconds`, `negative_seconds` and `delivery_seconds`. The adapter projects
the driver's listing capability and, if orders are enabled, virtual provisioning capability and the
`pay_first` channel with `correlator: none`. The engine reads one 32-byte hex NIP-98 key with an optional
trailing newline at startup from the directory in D-79 and D-80. Use a dedicated provider account with
credit auto-apply disabled and no saved payment method. First contact is the separately signed SSH-key list
from D-103. A 401 stops the endpoint and signing key in the process. The account's status retains a digest
of the canonical endpoint and public key so the stop also applies across restarts and aliases. Simulator
configuration is needed only for simulator accounts. Recovery commits a rejected LNVPS credential before
checking another account or writing the preparation step mark.

The sale gate takes a one-month, standard BTC template with an exact micro-BTC price, zero setup, unlimited
traffic and a cancellation bound of today in the provider's UTC date. The deletion capability supplies the
cost stop under [PRV-31](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L696)
and [D-105](#d-105-pay-first-expiry-and-delete).
Hourly plans consume provider credit (upstream `lnvps_api/src/subscription/mod.rs:243–262` at
`4da5d8a2a28a7dd72567e1cc1ecbc0b2c4191d1b`). The monthly period and billing unit both use 2,678,400 seconds,
the 31-day upper bound, so one first unit costs one month. The provider's recorded expiry is the entitlement end
even in a shorter month. This is the reading tracked by the calendar-month period declaration follow-up.
The BTC conversion uses the unit identity of 100 sat per micro-BTC, with zero haircut and no feed. Its evidence
source `btc_unit_identity` uses the fixed timestamp `1970-01-01T00:00:00Z` for the timeless definition.

The engine uses [PRV-47](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L203)
to verify the configured image or null and the first OpenSSH ed25519 key before mutation. It registers that
public key under the operation ID. Release 7 adds `pay_first_steps` at shared-row semantics 5. The table retains
append-only, timestamped outcomes by operation ID, including the encoded invoice, and keeps the closed
[STO-50](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/05-persistence.md#L608)
`request_summary` shape. The migration adds the effective cancellation date to the machine row and its views.
The worker commits the unique `invoice_requested` mark before the single
`GET /api/v1/vm/{id}/renew` and settles only after recording payment and delivery. The amount comparison
uses the accepted native terms in exact millisatoshis. The decoder checks the Bech32 checksum and extracts the
network, amount, timestamp, payment hash and expiry from [BOLT11](https://github.com/lightning/bolts/blob/master/11-payment-encoding.md).
The decoder requires one description or description hash and a payment secret of the prescribed length. The
provider's payment listing supplies settlement evidence. The payer verifies the invoice separately. The delivery
deadline bounds the provider read itself. Durable store checks and recording use their normal transaction bounds.

For the current payer read, use [D-111](#d-111-retained-pay-first-attribution-millisatoshi-btc-and-the-pilot-flag)
and query `provisiond.pay_first_payable` on the authoritative primary with a bound operation UUID.
The historical query below has been superseded. The view enforces the current pilot flag and cap.
Approval and Lightning credentials belong to the external payer.

```sql
SELECT i.outcome
FROM provisiond.pay_first_steps i
JOIN provisiond.pay_first_steps p USING (operation_id)
JOIN provisiond.operations o ON o.id = i.operation_id
WHERE i.operation_id = $1::uuid AND i.step = 'invoice' AND p.step = 'payable'
  AND o.status IN ('running', 'needs_reconciliation') AND o.resolution IS NULL
  AND p.outcome->>'status' = 'payable'
  AND p.outcome->>'payment_hash' = i.outcome->'decoded'->>'payment_hash'
  AND (i.outcome->'decoded'->>'expires_at')::timestamptz > clock_timestamp()
  AND NOT EXISTS (SELECT 1 FROM provisiond.pay_first_steps s
                  WHERE s.operation_id = i.operation_id AND s.step = 'payment');
```

The payer's approval names the operation ID and payment hash. Before approving, check its payment record
for the same hash and preserve the approval and payer record under the operator's own reference. Before
resolving an unpaid order `absent`, inspect the retained `payment` or `resolution_read` with
`all_unpaid_expired` and the earlier `payment_listing` records. Check that the payer has no pending
or successful entry for the recorded hashes.
Put a reference to that evidence in
`operator_ref` on the existing [OPS-31](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/03-operation-lifecycle.md#L1440)
verb. The engine requires a complete, nonempty provider list with every invoice unpaid past its latest
expiry. The worker records a newly listed hash or extended expiry before its next poll. The retained
proof survives a later empty list or failed read. A later list that identifies a new hash or an
extended expiry keeps the retained proof if it already includes the hash and its read began strictly
after the newly known expiry. Otherwise it takes a fresh complete proof.
A complete unpaid listing can establish proof once its read starts after an earlier known expiry
that the provider no longer displays. The write-once resolution includes the proof used. If the
invoice was payable and its settlement is unknown, `abandoned` accepts the recorded invoice amount
as the operator's exposure and releases the customer commitment. A complete unpaid-expiry proof
releases it with zero loss. Evidence of delivery rules out recording a paid order as an undelivered loss.
For `observed`, the engine uses its own retained matching paid-invoice and delivered-machine evidence
and includes it on the write-once resolution row. The machine must have been within its paid period
when delivery was observed. Ordinary restarts leave the create in `needs_reconciliation` and the
operator selects its outcome. A delivered machine lands with `cancellation_scheduled`, the time it was
observed and the original provider expiry. The settlement and
[LDG-39](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/12-billing-and-ledger.md#L1227)
debit are atomic while the original commitment funds the debit. A recorded matching payment protects the
commitment through its delivery bound. The worker records changes in whether a matching paid VM is
provisioning. A provisioning match prevents negative release through incomplete and failed reads,
including a running VM with an address and no usable expiry. It also prevents an operator's paid
`absent` resolution after the delivery bound. A stopped or absent read clears that match.
Recorded delivery also prevents negative release.
[OPS-33](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/03-operation-lifecycle.md#L1742)
still releases the reservation when its bounded negative search elapses, including when an unpaid invoice is
still payable. The external payer record remains open and the LDG-39 clamp applies after release. Renewal is
already off and late attachment records the paid expiry as its scheduled end. Pay-first deficiencies use
millisatoshis with the one-sat-per-1,000-msat identity rate. For an undelivered paid order this is the known
amount paid.

The named specification follow-ups from the pay-first design review are reflected in these choices.

- **How a recorded invoice reaches the payer, and how the payer's record reaches the operator.** Use the
  operator's read-only store query and carry the external payer record by reference on resolution.
- **The encoded invoice is not among the recorded fields, and the persistence enumeration is not amended.**
  Retain it in the step table alongside the decoded fields.
- **The provider may apply account credit to the invoice request.** Starting with an empty, dedicated account
  isolated the A2 pilot. D-105 records the guard for accounts that have accumulated credit.
- **An abandoned paid order's deficiency uses the parked amounts, not the amount paid.** Record the exact
  paid invoice amount with its unit identity. Recognition under the payables estimate remains a specification
  follow-up.
- **Runway may extend past the paid period.** Keep the accepted reserve formula and record the paid expiry as
  the stop. D-105 records when the commitment closes.
- **A sweep may overwrite `cancellation_scheduled` with `stopped` during the provider's grace.** D-105
  keeps the scheduled state and records the provider's reading beside it.
- **No read for step 6 when no invoice was issued.** The absence arm stays closed without expiry evidence.
  The operator can abandon an order with no payable invoice through OPS-31.
- **OPS-27's automatic absent row versus step 6** and **the OPS-50 note implies an undefined gate on new creates.**
  This channel has no correlator. The existing operator verb resolves the attempt, with a new create needed
  for another order.
- **The currency refusal happens after acceptance, though it is known before ordering.** The sale and claim
  gates require a monthly BTC offer. The invoice decoder requires a Bitcoin prefix and the configured network.
- **The worker's own settlement is not stated to wait for payment** and **a machine read for the order resolves
  nothing.** Require paid-and-delivered evidence for worker settlement and for the operator's observed arm.

Development evidence used Rust 1.97.1, PostgreSQL 18.6 and `bech32` 0.11.1 with default features
disabled. The offline Cargo gate (`nix develop --command bash tools/check.sh` with the packet's Cargo
environment) exited 0 in 35.007 seconds, including the resolution cases, bounded delivery read, loopback
failure cases and BOLT11 vectors. The packet handoff records the run under `checks/r3-check/` and the
bounded blocking gate separately.
The A2 regtest journey passed on `b3ef208f0b987ffbdee7c9c163b576769696b5f0` on 2026-12-14.
It recorded first contact and the monthly offer, paid two recorded invoices through the external payer,
settled one delivered VM during the worker run, and resolved the other `observed` after an engine restart.
Each settlement posted one first-unit debit and retained its paid expiry. The A2 packet's
`manifest.json` records the run. [D-105](#d-105-pay-first-expiry-and-delete) records the A3 lifecycle run.

### D-105. Pay-first expiry and delete

**Status.** Implemented for the local profile. The A3 regtest smoke and full journey passed on
`90c156f552990726e223e7452f24ed2a2df2027a` on 2026-12-14. The A3 packet's `manifest.json` binds
the commit to the saved runs. The smoke exited 0 in 38.955 seconds and the full journey exited 0
in 201.125 seconds, as recorded in `live/smoke/summary.json` and `live/full/summary.json` with
the corresponding unit exits.

The full journey witnessed external payment and settlement for both orders, customer deletion with
a direct 404 and a provider credit record for D, and a refreshed provider stop for C while it remained
`cancellation_scheduled`. The commitment stayed open through C's grace and closed on a sweep's
confirming 404. The expiry substitute moved the provider record with both clocks unchanged. Step 8
matched one paid purchase per order and D's provider refund row to the account credit. The store unit
test covers the operator's `absent` after the delivery bound while a paid match is provisioning.

The provider basis is LNVPS `4da5d8a2a28a7dd72567e1cc1ecbc0b2c4191d1b` and the 2026-12-13
trial's `delete-1-response.json`, `delete-2-db-rows.txt` and `delete-3-account-credit.json`.
The trial observed a queued success response, a deleted VM and address row, and 9,999,902 msat of BTC
credit. The corresponding upstream reads are in `lnvps_api/src/api/routes.rs:1872–1928,3280–3291`
and `lnvps_api/src/api/credit.rs`. The A3 packet handoff records the local build and check evidence.

**Refresh and stop.** The existing account pass refreshes pay-first machines without a caller
([DOM-8](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/01-domain-model.md#L127),
[OPS-32](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/03-operation-lifecycle.md#L1631)).
Presence advances `state_observed_at` and records the read source, provider state and provider expiry
in `machines.metadata.provider_observation`. The machine stays `cancellation_scheduled`, including
through grace and while a queued delete is pending. This applies
[DOM-19](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/01-domain-model.md#L118)
to PRV-51's paid expiry and addresses the specification follow-up on a sweep writing `stopped` in grace.
An account-pass absence requires a complete listing, the effective visibility window and a direct 404.
The account pass uses the receipt time of that complete reply as the gone observation, as required by
[LDG-74](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/12-billing-and-ledger.md#L544).
The cadence is the engine's existing one-second wait between passes.

Settlement or `observed` writes the paid expiry once. Later differences remain readings and the commitment
size stays fixed under PRV-31. No path renews the period. On gone,
[LDG-38](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/12-billing-and-ledger.md#L668)
clips the exit to the earlier of that stored date and the observation in the tenant transaction.
An exit ending at or behind the mark leaves it and posted entries in place. Passing the date alone
triggers no exit write. The run uses a labelled provider-record move for the stop and grace expiry.
It uses the unit test for the stop boundary beyond the first-unit mark.

The specification follow-up **Runway may extend past the paid period** remains open. Keep the D-104
reserve formula, including the customer's requested runway, and clip billing at the stored expiry.
The reserve stays open through provider grace until confirmed gone. With no billable survivor,
[LDG-32](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/12-billing-and-ledger.md#L317)
releases the balance then. Upstream's grace tiers and stop are in
`lnvps_api_common/src/model.rs:357–381` and `lnvps_api/src/worker.rs:693–760` at the trial pin.

**Queued delete.** The LNVPS descriptor declares `delete_machine`, `stop_cost: true`,
`immediate_destroy` and an empty `surviving_attachments` under
[PRV-13](https://github.com/douglaz/provisiond/blob/3e5fb4446a957ce8d9c55d9cc903dee1111b273e/02-provider-contract.md#L340).
The sale gate requires both the capability and the cost stop. The driver sends one DELETE and treats its
404 as the goal-state acknowledgement. Both that and a queued success require a direct GET returning
404 with a complete HTTP reply to complete. The VM GET and DELETE use HTTP/1.1 with the connection
closed after the reply. Absence requires a well-formed HTTP/1.1 status line and complete, bounded framing.
`delete_seconds` is a positive account term, defaults to 30 seconds for existing
descriptors, and bounds the worker's confirmation reads after the delete response. At the bound, the
accepted attempt with no absence evidence goes to `needs_reconciliation`. A present read in automatic
resolution leaves the attempt open. A recorded 404 resolves `applied` after restart, including if the
credential has since been rejected. Refusals such as 409 use OPS-11's
ordinary path. The trial left registered SSH keys on the account and a non-billable provider
firewall filter. [D-106](#d-106-maintenance-after-the-pay-first-lifecycle) covers the later key sweep,
and [D-115](#d-115-store-backed-key-cleanup-and-the-offline-canary-drill) replaces its ownership rule.

**Credit.** After obtaining and recording the absent read, the engine reads
`GET /api/v1/account/credit` once. `pay_first_steps.provider_credit` records the balances in provider
minor units, `auto_apply`, read time and `refund: false`, or records a failed read. The request mark prevents
a second read when a restart loses the first read's outcome. No credit outcome changes the ledger,
provider cost, deficiency or tenant balance.

For the specification follow-up **The provider may apply account credit to the invoice request**, the
account's `auto_apply` must read back false after renewal reads off and before the one invoice request
under PRV-51 step 2. An enabled or unreadable setting refuses the invoice. The driver never changes
the account setting. The dedicated account and its opt-out remain operator controls during the
read-to-invoice window. If the setting changes in that window, upstream can settle a fully credit-funded
payment inside the invoice request (`lnvps_api/src/subscription/mod.rs:1562–1574,2150–2161,2339–2365`).

### D-106. Maintenance after the pay-first lifecycle

**2026-12-15.** The local prototype sets `account_sweep_seconds` to one second in
the engine profile (pvr-fvph). Startup validates the positive whole seconds before
taking the lifetime lock. The operation resolver keeps its one-second delay. The
two schedules share the existing periodic reservation, and operation evidence is
processed first when both are due. The sweep interval bounds the scheduled wait.
Provider reads and store work still take their own time.

The pay-first attachment transaction uses the existing system delete episode
when the tenant is suspended (pvr-7ku9). The loopback regression stops the engine
before operator resolution and checks the queued episode alongside the settled
create, its first-unit debit and the remaining commitment. The test-only
`claim_attempt_started` event now shares the lock-loss ordering guard
(pvr-yi6t). The existing checked-BEGIN guard still owns transaction admission.

The pinned LNVPS API declines deletion while an active VM references the key.
The account sweep can remove an unused registration with a matching operation tag,
key ID and durable account ownership. The loopback regression covers a pending
create, a key referenced by a running VM, a settled create with an unused key
and two registrations without matching evidence. pvr-tb4o stays open for keys
the provider keeps bound after settlement and keys whose ownership evidence was
lost. A supported key-detach operation or a specification decision about bound
keys is needed for the rest of PRV-9. [D-115](#d-115-store-backed-key-cleanup-and-the-offline-canary-drill) replaces this ownership rule with the
store binding of ADR-0056. [Pinned delete handler](https://github.com/LNVPS/api/blob/4da5d8a2a28a7dd72567e1cc1ecbc0b2c4191d1b/lnvps_api/src/api/routes.rs#L1405-L1426).

[OPS-49](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/03-operation-lifecycle.md#L1996) excludes observed synchronous standby wait from retry accounting and allows
unsampled wait to count. [STO-7](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/05-persistence.md#L180) excludes the standby wait from the store-call deadline
and keeps ownership of a sent COMMIT. The W5 observer failure fixture records a wait during
an observation gap and one ordinary alarmed retry-budget exit, followed by exactly one settlement.
D-37's stock PostgreSQL observer measures attributed intervals and charges the gaps. The
amendment merged in douglaz/provisiond#85 (`c9576e7`) settles pvr-5ejq. The repin to
`2be7224` closes the citation follow-up pvr-rpdq.
[Recorded accounting exercise](../evidence/w5/accounting.json).

The blocking tier runs Python units and one private PostgreSQL smoke. The
additional LNVPS PostgreSQL journey runs in the iteration tier (pvr-c9i0).
Under Rust 1.97.1, Cargo 1.97.0, PostgreSQL 18.6 and Python 3.14.7 in the offline
shell, two blocking runs before that routing change reached the smoke with
10.15 and 13.09 seconds of setup time left. Both exited 1 at the fixture deadline.
The blocking run after the routing change exited 0 in 94.205 seconds.
The maintenance run records are `suspend-quick`, `suspend-quick2` and
`suspend-quick3`.

The offline `python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py`
run triggered the PRV-9 assertion after two account sweeps on the unfixed driver
(exit 1 in 78.575 seconds, `key-red`). The repaired driver passed all four tests
(exit 0 in 65.182 seconds, `focused-green`). With
`python3 tests/postgres/harness.py --phase core --case queued_claim --jobs 1 --seed 20261124`,
the held claim owner reproduced the post-loss trace on the base (exit 1 in
127 seconds, `p1-red`). The repaired case exited 0 in 49.868 seconds and
`--phase w5 --case w5_lock_loss` exited 0 in 51.203 seconds with the same
seed and worker count (`focused-green`). These runs use the local fixtures.

The W5 retained-checkout fixture accepts any previously checked read session
(pvr-cb7g). Its write retention checks still require the original owner and
physical checkout. Two `--phase w5 --case w5_retained_checkouts --jobs 1
--seed 20261124` runs exited 0 with the corrected fixture. The
`w5-retained-checkouts-final1` and `w5-retained-checkouts-final2` manifests
record each case.

### D-107. Internal pilot preparation on loopback

**2026-12-16.** The configuration loader applies the per-account `allow_orders` flag before
validating the effective descriptor. When disabled, the descriptor keeps read and delete
capabilities and omits virtual ordering. Effective descriptors retained in accepted-price
records still use the existing validator. The API and engine share the loader. A create
admitted with ordering enabled and queued through restart fails at claim step 3. The existing
machine can still refresh and delete. [DOM-16](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/01-domain-model.md#L611),
[OPS-43 step 3](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/03-operation-lifecycle.md#L814),
[CNF-55](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/10-conformance-checklist.md#L379).

The specification moves from `3e5fb44` to `2be7224`. The lock records 20 checked source
blobs, SHA-256 hashes and byte counts. D-106 and the W5 map row cite the revised treatment
of unsampled standby wait and ordinary retry-budget exhaustion. [OPS-49](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/03-operation-lifecycle.md#L1996),
[STO-7](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/05-persistence.md#L180),
[CNF-294](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/10-conformance-checklist.md#L2051).

The fixture engine uses the provider's loopback NIP-98 signer. A simulated wallet in the
separate test controller uses a read-only PostgreSQL session and approval tied to the
operation and payment hash. It refused the same invoice before the payable record existed,
and a separate 9,999-sat budget refused it after recording. With a fixed 10,001-sat cap,
the wallet recorded a single simulated outgoing payment of 10,000 sat plus a 1-sat fee
and refused a replay. The provider received one order and issued one invoice. The test
exposed the delivered VM while the provider still reported the invoice unpaid and checked
for no recorded payment, attached machine or debit after an unpaid polling cycle. One
first-unit debit posted once the provider confirmed payment.

After restart with ordering disabled, the API refused a fresh create and the machine
refreshed. The operation-tagged SSH registration remained while the VM referenced it.
After the customer delete and a direct HTTP 404 from the provider fixture, an account
sweep deleted the registration once. The unrelated registrations in the paid-reserve
fixture survived. pvr-tb4o remains open for bound keys and missing ownership evidence.
The rehearsal covers selected pilot and pay-first assertions. Hosted facts, live payer
operation and full admission remain open. The preexisting gap in retained cost attribution
and order-only payables coverage remains open in pvr-17vs.
[STO-61](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/05-persistence.md#L641),
[LDG-75](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/12-billing-and-ledger.md#L2158).

[OVR-20](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/00-overview.md#L368),
[CNF-374](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/10-conformance-checklist.md#L4893),
[CNF-375](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/10-conformance-checklist.md#L4980),
[PRV-9](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L157).

With Rust 1.97.1, PostgreSQL 18.6 and Python 3.14.7, the recorded checks were:

- `nix --offline develop --command python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py -k test_stop_lever_refuses_queued_simulator_order`
  exited 1 in 71.205 seconds on the original runtime at API startup with the intended
  descriptor refusal. It exited 0 in 67.430 seconds after the stop-lever change. Both used
  the disk-backed PostgreSQL fixture.
- `nix --offline develop --command python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py`
  exited 0 in 34.839 seconds with seven tests and an isolated tmpfs PostgreSQL root.
- `nix --offline develop --command python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py -k test_internal_pilot_payer_stop_and_cleanup`
  exited 1 in 36.076 seconds at the unpaid assertion with a deliberately faulty worker that
  accepted delivery as payment evidence. The seven-test command above then exited 0 in
  57.845 seconds with the branch runtime, a fresh Cargo target and isolated tmpfs PostgreSQL.

### D-108. Hosted LNVPS catalogue and transport

**2026-12-17.** The client accepts HTTPS with the WebPKI trust roots and rustls
0.23.49, tokio-rustls 0.26.6, ring 0.17.14 and webpki-roots 1.0.12. It checks
the certificate against the parsed server name and signs the normalized origin
and request path with NIP-98. An explicit HTTPS port 443 is omitted from the
origin. Plain HTTP requires an explicit port on an IPv4 or IPv6 localhost
address. Both streams use the same bounded response parser. The existing
loopback credential fingerprint stays stable across restart. [PRV-5](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L33),
[PRV-7](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L66),
[PRV-12](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L343).

HTTP/1.1 success replies support bounded chunked framing, saved-method replies require an object with an array-valued `data` field, and optional quotes and rates share the listing deadline while preserving usable offers on failure.

The engine records whether the saved payment method list was empty after the
renewal readback and before the credit check. A non-empty or unreadable list
keeps the accepted unpaid order in reconciliation and prevents the invoice
request. The pinned upstream route is signed `GET /api/v1/payment-methods`
and the decision uses only list emptiness. The credit check still reads
`auto_apply: false` immediately before the one invoice request. [PRV-51](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L242),
[upstream route](https://github.com/LNVPS/api/blob/f22a6c2/lnvps_api/src/api/routes.rs#L95-L104),
[upstream read](https://github.com/LNVPS/api/blob/f22a6c2/lnvps_api/src/api/routes.rs#L648-L656).

An account declares `BTC` or `EUR` as its currency, with `BTC` as the
default. Optional `custom_offers` pin `id`, `name`, `pricing_id`, `cpu`,
`memory`, `disk`, `disk_type`, `disk_interface` and `transfer_gb`.
Memory and disk use bytes. Both optional address counts, `ip4_count`
and `ip6_count`, default to one.
Each identifier has the `custom:` prefix in the internal catalogue. The
driver checks the current monthly template and all resource bounds before
requesting the exact configuration's public quote. It records the price in
native units and the throttled traffic term as `throttled_no_overage_gb`.
The Step 0 quote returned 450 EUR minor units for the 500 GB configuration.
A separate public BTC-base rate read gives indicative EUR quotes an exact
cents-to-satoshis rational and provider observation time. The rate remains
catalogue metadata. If the rate is unavailable, the listing retains the
native quote without conversion metadata. The standalone
`lnvps-probe --public-catalog HTTPS_URL` reads templates, images, exchange
rates and a minimal monthly custom price without a signer. [DOM-9](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/01-domain-model.md#L187),
[PRV-50](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L141),
[LDG-4](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/12-billing-and-ledger.md#L42),
[upstream quote](https://github.com/LNVPS/api/blob/f22a6c2/lnvps_api/src/api/routes.rs#L1271-L1286).

**Sale remains gated.** With a EUR 4.50 offer and a BTC Lightning invoice,
PRV-51 step 3 requires currency equality and an amount cap in the accepted
native currency. A conversion alone cannot authorize this invoice. The
specification needs an explicit payment currency and conversion basis with
both native and payable amounts retained (pvr-6yt0). The 500 GB term
triggers a 10 Mbps throttle with zero overage charges, while PRV-44 defines
unlimited, allowance with headroom, and null. PRV-13b requires live evidence
before sale of allowance-bearing offers. The specification needs to define
admission evidence for a throttled term with zero overage charges (pvr-kxca).
LDG-58 also requires three independent sources and a retained rate window
for ledger conversion (pvr-zmks). Until those decisions are recorded,
custom and EUR offers are quote-only. A create for the cached custom offer
is refused before SSH key upload, order or invoice. The existing standard
BTC path keeps its admitted price and lifecycle. Its inherited micro-BTC
precision gap is pvr-c8g1. [PRV-51](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L242),
[PRV-44](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L96),
[PRV-13b](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/02-provider-contract.md#L448),
[LDG-58](https://github.com/douglaz/provisiond/blob/2be7224d83de08cdd40ace298cb7a60d77e960c5/12-billing-and-ledger.md#L1428),
[upstream throttle](https://github.com/LNVPS/api/blob/f22a6c2/lnvps_api_common/src/traffic.rs#L49-L69).

**Offline verification.** With Rust 1.97.1, Cargo 1.97.0, PostgreSQL 18.6 and
Python 3.14.7, `CARGO_NET_OFFLINE=true nix --offline develop --command bash tools/warm.sh`
on the transport candidate exited 0 in 102.363 seconds.
`CARGO_NET_OFFLINE=true nix --offline develop --command bash tools/blocking.sh`
exited 0 in 25.333 seconds. Its PostgreSQL smoke used a private tmpfs mount.
The TLS fixture used its own loopback CA and rejected both untrusted and
mismatched certificates. The saved-method route correction is pvr-litt.

The corrected catalogue candidate ran
`CARGO_NET_OFFLINE=true nix --offline develop --command python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py`
with nine passing tests in 45.947 seconds. The capped unit used a private tmpfs
PostgreSQL root and exited 0 in 52.098723635 seconds including the two focused
Rust invocations. Those invocations ran `cargo test --locked --lib indicative`
and `cargo test --locked --lib prv51_loopback_outcomes_are_recorded_before_the_next_call`.
Both exited 0. The hosted-shaped fixture checked the 450-cent quote, unsellable
offer, rate snapshot and absence of provider mutations. The BTC fixture checked
the capped external payer, stop lever, confirmed delete and SSH key cleanup.
Disabling the guard in a disposable checkout produced exit 101 at the intended
invoice-request assertion. Before boxing the TLS future, the PostgreSQL worker
aborted with stack overflow at the dispatch license boundary. The same targeted
journey passed after boxing the TLS state, and the standard payer and refusal
cases passed in the nine-test run (pvr-kke5).

The maintenance run used the same offline compiler and private tmpfs profile.
`python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py -k native_quote_survives_rate_outage`
exited 1 in 62.652 seconds on the original runtime after the rate endpoint
returned 503 and the native offer was missing. With the fix,
`python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py -k hosted_custom`
exited 0 in 19.457 seconds and covered both the indicative-rate and native-only
listing paths (pvr-1p8m).

### D-109. Capped internal pilot custom orders

An LNVPS account opts in with `"internal_pilot": {"max_invoice_sats": N}`.
`N` is a positive integer whose millisatoshi equivalent fits in `u64`. The
descriptor rejects missing or extra fields. Ordering also requires the account's
existing `allow_orders` switch. Without the opt-in, customer sale still requires
a decimal template ID, BTC and unlimited traffic.

The pilot uses the configured monthly offer and matching account currency. It
accepts unlimited or explicitly throttled, no-overage traffic. A custom order
reuses the exact configured quote parameters, with the image and registered SSH
key IDs, in the signed custom-template request. The worker checks that the custom
configuration still matches the accepted offer before dispatch. Both order paths
use the existing renewal readback, saved-method check (pvr-litt) and credit
opt-out check before the single invoice request.

For EUR the accepted terms retain the provider's observed cents-to-satoshis
rational. The customer price rounds up to whole satoshis. The invoice ceiling
uses the same whole-satoshi rounding on the quoted native amount before customer
margin. For example, a quote of 10,917.494… sats allows a 10,918-sat invoice
only when the operator ceiling also covers it. BTC keeps its exact conversion.
Before recording an invoice as payable, the engine applies the lowest of the
quote ceiling and the operator ceilings at admission and dispatch. The external
payer remains responsible for payment approval.

An observed EUR delivery after reserve release records the deficiency in cents
at the accepted conversion. Delete decisions and operator keep leave the paid
EUR machine's accepted rate, protection and runway in place.

This is an offline profile exercising selected PRV-51 and CNF-375 steps. The
multi-tenant requirements and specification follow-ups pvr-6yt0, pvr-kxca and
pvr-zmks retain their existing status. [Strict v1 requirements and follow-ups](#d-108-hosted-lnvps-catalogue-and-transport).

The two P2 regression tests reached their intended assertions on the original
parser and catalogue code, with exit status 101 for each targeted test. Both
targeted tests passed after the fixes. The `d109` descriptor and sellability
tests passed in the same offline run. The commands were
`cargo test --locked --lib prv5_rejects_chunked_no_content`,
`cargo test --locked --lib prv50_required_quote_times_out_before_first_attempt`
and `cargo test --locked --lib d109`, in the pinned development shell with
`CARGO_NET_OFFLINE=true`.

**Offline verification.** The EUR invoice ceiling candidate
`407fb94ca070739e0b263f7430ee656f35a78556` used Rust 1.97.1, Cargo 1.97.0,
PostgreSQL 18.6, Python 3.14.7 and Nix 2.35.6. The gates ran sequentially in
`nix --offline develop` with `CARGO_NET_OFFLINE=true` and a private PostgreSQL
tmpfs. `tools/check.sh` exited 0. `tools/iteration.sh --jobs 3 --seed 20261124`
exited 0, and both `w7` and `controls` passed with exit 0.
`tools/postgres.sh --jobs 1 --seed 20261124` exited 0. Each phase passed with
exit 0 (`w1`, `checks`, `commits`, `regressions`, `corrections`, `core`,
`workflow`, `default-workflow`, `w5`, `w6`, `w7` and `controls`).

### D-110. Hosted LNVPS invoice and traffic terms

**2026-12-17.** The specification moves from `2be7224` to `aa3e976`. The lock records 21
checked source blobs, adding [ADR-0053](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/docs/adr/0053-hosted-lnvps-eur-custom-offers-and-throttled-traffic.md).
Every conformance-map, scope and exposure link was remapped through unchanged text, including the
visible line labels. Earlier decisions keep the pin they were written against.

**Traffic bound.** A descriptor may carry a `traffic_bound` map from offer ID to a bound. A
non-null entry declares the bound. A null or missing entry defers to the offer's own value, which
keeps existing simulator and LNVPS declarations unchanged. Two differing non-null values stay
undeclared until pv-2s6 settles which source governs. A throttle is an object with one positive
integer `throttled_no_overage_gb` no larger than `u32`. Zero, negative, fractional and string
values declare nothing, and an invalid descriptor entry fails configuration. A throttled offer
sells only when the most recent evidence for that offer, dated no later than today, agrees on
the threshold, zero billed overage and zero post-pay traffic charges. Each evidence entry needs a
non-empty `reference`. The account's `traffic_evidence` list stands for the provider notes and
`internal_pilot.traffic_evidence` for the pilot admission record. Both lists participate in the date
check, and conflicting entries on the latest date withhold the offer. Allowance and headroom offers
stay unsold, as CNF-341 requires. The customer listing reports the declared bound and a
`traffic_disclosure` sentence for a throttle, null for an unlimited offer. The claim re-test reads
the current descriptor, so changed evidence refuses before key upload.
[PRV-44](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/02-provider-contract.md#L103), [PRV-13b](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/02-provider-contract.md#L477), [WIR-30](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/13-wire-contract.md#L1126).

**Pilot record and EUR basis.** `internal_pilot` now requires `max_invoice_sats`,
`dedicated_payer: true` and `operator_only: true`. The deployment cannot verify the payer wallet;
the operator states it in the record, and operator-only access remains the operator's
provider-account assignment. An optional `eur_rate` names `source: "lnvps_exchange_rate"`, a
positive `max_age_seconds`, the approved offer IDs and an approval reference. A converted quote
and acceptance require an observation no older than that bound and not in the future. Customer
sale itself no longer needs a current rate: the claim re-check, invoice ceiling and loss valuation
reuse the accepted rational. Without the pilot and an approval for the offer, an EUR LNVPS
offer is unsellable, so a lone provider rate never authorizes a customer EUR sale. The provider
rate stays in offer metadata and never enters `provisiond.rates`.
[OVR-20](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/00-overview.md#L499), [LDG-58](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/12-billing-and-ledger.md#L1439).

**Invoice ceiling.** The ceiling converts the period and setup that the OPS-43 claim re-check
accepted, at the accepted rate. The previous code used the admission price (pvr-nwle). A matching
BTC pair compares exact millisatoshis. An EUR price adds period and setup in cents and rounds up
once to a whole satoshi (`ceil-v1`), and requires the cap at both admission and dispatch. The
least of the ceiling and the caps governs. An unapproved pair, absent basis or missing cap is
known before the order, so the claim refuses with `offer_not_sellable` before key upload rather
than ordering and refusing the invoice. Network, amountless and amount refusals stay on the
recorded invoice. The preceding OPS-43 coverage check bounds the claim-rechecked price by the
existing commitment, which admission already bounded by any supplied `max_commitment_sats`.
The `invoice_requested` marker retains currency, scale, period and setup minor
units, the rational, its source and observation time, the approval reference, the rounding rule,
both caps, the ceiling and the payable limit. The payment step records its currency.
[PRV-51 step 3](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/02-provider-contract.md#L268), [STO-61](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/05-persistence.md#L641).

**Loss valuation.** When a confirmed payment has no customer debit after absent or abandoned
resolution, or after release before observed delivery, the loss is valued from the retained basis.
BTC keeps the paid millisatoshis with the `1/1000` opening rate. EUR divides the paid satoshis by
the accepted rational, rounds up once to a cent, and caps a payment within the ceiling at the
claimed period plus setup. The setup portion becomes `unrecoverable_setup_fee` and the remainder
`unrecoverable_first_unit`, each keyed by cause, provider account and invoice hash, or by the
operation after a lost invoice reply (pvr-6ngd). An observed delivery whose latest read could not
confirm the paid amount is valued at the recorded invoice amount (pvr-9l5t). The LNVPS
payment record carries no native charge, so the BTC fallback always applies. Routing fees stay in
the external payer's record. A BTC create recorded before the basis existed keeps the unit
identity. An EUR create without a retained rational records no deficiency, and its resolution
evidence keeps the paid millisatoshis for native-cost reconciliation.
Operation retention and order-only payables remain open in pvr-17vs.
[LDG-39](https://github.com/douglaz/provisiond/blob/aa3e976729b8d3744d2e253be969dadd8520fbc8/12-billing-and-ledger.md#L1297).

**Offline verification.** Rust 1.97.1, Cargo 1.97.0, PostgreSQL 18.6, Python 3.14.7 and
Nix 2.35.6 ran every command in `nix --offline develop` with `CARGO_NET_OFFLINE=true`.
`tools/check.sh` exited 0 on the base `e87af43` and on each commit of this change. Each
targeted unit test failed at its intended assertion with the guard removed in a disposable
edit, then passed: `cnf377_cnf378_throttle_is_typed_disclosed_and_evidence_gated` without the
billed-overage condition, `d109_custom_and_eur_require_the_pilot_and_proven_traffic_terms`
without the age bound, `cnf379_invoice_ceiling_uses_the_claimed_price_and_the_least_cap` with
the admission price (11,826,000 against 10,643,000 msat, pvr-nwle) and
`cnf380_ldg39_values_a_btc_payment_in_native_minor_units` without the ceiling cap (451 against
450 cents). `python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py` ran
16 tests with exit 0 in 716.136 seconds in a capped unit with a private harness root. That run
covered the journey assertions above. The loss-key fallback for a lost invoice reply (pvr-6ngd)
and the invoice-amount fallback for an unconfirmed observed payment (pvr-9l5t) have no journey
fixture, and their red runs were not performed.

The candidate `e9bccde1fbd51e8b0213323bed6619bef295fe16` then passed the full gates in sequence,
each in a capped unit. `tools/check.sh` exited 0. `tools/iteration.sh --jobs 3 --seed 20261124`
exited 0: the quick checks in 13 seconds, the Python units in 95 seconds and W7 with controls in
397 seconds. `tools/postgres.sh --jobs 1 --seed 20261124` exited 0, with every phase passing
(`w1`, `checks`, `commits`, `regressions`, `corrections`, `core`, `workflow`,
`default-workflow`, `w5`, `w6`, `w7` and `controls`). Both suites used a private memory-backed
harness root, mounted inside the run directory in an unprivileged user and mount namespace. Two
earlier iteration attempts on a disk-backed root failed W7 timing bounds (pvr-gw11), and a longer
root path first exceeded the Unix socket path limit in the Python units.

**Maintenance verification.** At the same toolchain versions and in the same offline mode,
`cargo test --locked --lib evidence_gated` and
`cargo test --locked --lib d109_custom_and_eur_require` each exited 101 on the build candidate
with their regression assertions added. An older favorable entry masked newer billed terms
(pvr-0lxe), and a future observation supplied a rate when the age was truncated to whole seconds
(pvr-b6c6). Both assertions pass in `bash tools/check.sh` after the fixes, including refusal
just past the freshness bound. The throttle journey verifies that newer billed terms remove the
offer from the listing, refuse a remembered ID and stop a queued create before provider mutation.

Two focused PostgreSQL journeys ran with
`PYTHONPATH=tests/postgres python3 -m unittest -v` and the methods
`test_lnvps_journey.LnvpsJourneyTests.test_internal_pilot_paid_loss_without_invoice_reply`
and `test_lnvps_journey.LnvpsJourneyTests.test_internal_pilot_eur_late_delivery_deficiency`.
The run reverting both fallbacks exited 1: resolution returned 500 when it required the missing
invoice hash (pvr-6ngd), and the incomplete payment read left zero deficiencies without the
invoice-amount fallback (pvr-9l5t). With the fallbacks restored, each journey passed and recorded
one 450-cent deficiency with no customer debit. The harness unit records are `maint-redloss`,
`maint-green3` (the observed-loss and claim cases) and `maint-green4` (the lost-reply case).
The lost-reply case shares the stale-rate fixture. W7 passed in the prescribed memory-backed
profile under D-85 and D-86, so the disk-root timing report was closed as environmental.

**PR #73 review fixes.** API-7 and WIR-30 use the active rate to withhold unpriceable quotes
and refuse direct creates with `offer_not_sellable`. This leaves the claim sale re-test
rate-independent. OPS-43 checks the current declared traffic bound against the accepted bound
for every offer before key upload or order. The OVR-20 pilot record must be an object, and
its EUR age limit must be a positive duration representable by `chrono::TimeDelta`. The five
conformance rows that cite only this decision are marked `implemented`.

On the original candidate, `cargo test --locked --lib cnf380_pilot_` exited 101 when the pilot
parser accepted positional input and an age above `i64::MAX`. The two focused
`test_lnvps_journey.py` tests for unpriceable EUR and standard-template traffic changes exited 1.
The €4.51 quote at 42283.123456789013 EUR/BTC returned 500 on both routes, and the 500-to-400 GB
change reached key upload and order despite changing the accepted bound. The same commands
exited 0 with the fixes (`units/pr73fix-cached-red` and `units/pr73fix-green`).

The flake shell could not initialize offline: `nix --offline develop` exited 1 because source
archives for its bootstrap toolchain were not in the local store and local builds were disabled.
Verification used a cached Nix shell for Python 3.14.7 and the build tools, with an installed
Rust 1.97.1 toolchain (rustc and Cargo 1.97.1, where the flake shell has Cargo 1.97.0) and the
PostgreSQL 18.6 package placed first on `PATH`, under Nix 2.35.6.
The run's `runs/notes.md` records the exact-commit results for `tools/check.sh`,
`tools/iteration.sh --jobs 3 --seed 20261124` and `tools/postgres.sh --jobs 1 --seed 20261124`
with their unit records.

### D-111. Retained pay-first attribution, millisatoshi BTC and the pilot flag

**2026-12-18.** The specification moves from `aa3e976` to `97849f7`. The lock still records 21
checked source blobs; `00-overview.md` and `05-persistence.md` changed. Every conformance-map,
scope and exposure link was remapped through unchanged text, including the visible line labels:
615 links, 86 of them shifted. The new pin names the fields of
[STO-61](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/05-persistence.md#L641)
that survive operation retention, registers `internal_pilot` and `max_invoice_sats` in
[OVR-19](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/00-overview.md#L700)
and states what disabling the pilot suspends in
[OVR-20](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/00-overview.md#L512).

**Millisatoshi unit (pvr-c8g1).** LNVPS BTC prices, reserves, invoice bases, ledger entries and
deficiencies use scale 11 with the identity rate `1/1000`, source `btc_unit_identity` and the
epoch observation time. A price of `0.00010000001` BTC is 10,000,001 msat: the offer sells, the
first unit debits 10,001 sats under the one `ceil-v1` rounding, and the invoice basis, payment
and loss carry the exact millisatoshis. A create admitted under the earlier micro-BTC identity
(scale 6, `100/1`) keeps its recorded rate through claim, invoice comparison, restart and
settlement; `pricing::btc_identity` accepts exactly these two definitions and nothing observed.
Stored micro-BTC rows are not rewritten. The cost views below read either unit as millisatoshis.
A BTC leg takes its accepted identity at exit metering, so it reads no exchange-rate
observation and opens no `rate_outage`.
[LDG-4](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/12-billing-and-ledger.md#L46),
[LDG-40](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/12-billing-and-ledger.md#L1365).

**Retained attribution (pvr-17vs).** Migration `0008-pay-first-attribution.sql` is additive at
semantics 5. `pay_first_orders` keeps each pay-first create's operation identifier, tenant,
provider account and native currency, written with the create's first step and never updated or
removed. The provider order, the request basis (claim-rechecked period and setup amounts, both
caps, the accepted rational with its source, observation time, approval and rounding rule), the
decoded invoice and the payment evidence were already retained in `pay_first_steps`. The view
`pay_first_attribution` joins them into one row per order. Ledger entries and deficiencies keep
their operation identifier without a foreign key, so the cost links also outlive the operation
row. The migration backfills existing creates from their operation rows, and creates already
retired from the provider account their key step recorded; a retired create whose steps name no
currency has a null currency.

**Order coverage.** `pay_first_order_costs` derives, at read time, each order's matched
first-unit and setup records: its ledger debits and its `unrecoverable_first_unit`,
`unrecoverable_setup_fee` and settlement clamp deficiencies, each with its UTC month. An order
is discharged when a confirmed payment covers its decoded invoice amount, when a provider read
lists that invoice itself as paid, or on any confirmed payment when the invoice reply was lost. `pay_first_uncovered_cost` sums the costs of orders
that are not discharged. A payment therefore removes only its own order's cost and covers no
other charge in the month. Nothing is stored for accrual. The monthly provider invoice stream
and the balance `B` are not implemented; these views are the pay-first term of that derivation.
[LDG-75](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/12-billing-and-ledger.md#L2169).

**Payment after resolution (pvr-t029).** This replaces the D-104 choice that `abandoned` accepts a payable
invoice's amount as the operator's exposure. A pay-first operator cost now comes only from a
confirmed payment. An abandonment whose invoice settlement is unknown releases the commitment
and records no deficiency. Any resolved or retired order with a requested invoice, no customer
debit or effective closure is an open exposure (`pay_first_open_exposures`). The reconciliation
pass processes pending-operation evidence and releases eligible commitments under OPS-33 before
settling exposures from retained evidence or reading the provider's payment listing for the
remainder on healthy accounts. A matching hash on an incomplete page confirms the recorded
invoice's amount while the aggregate paid amount remains unknown. Value the loss once from the
retained basis with the operation as its subject. A paid exposure closes only when its order
cost exists in `pay_first_order_costs`. Migration `0009-pay-first-evidence.sql` keeps orders with
an earlier paid marker and no booked cost visible for reconciliation. A retained unpaid-expiry
proof closes the exposure with reason `unpaid_expired` and no cost. A closed exposure is not read
again. No path debits the customer.
The first recorded split for a provider account and invoice hash stands: a later valuation of
the same invoice adds no component. An order that already has a matched cost record is closed
on payment without a second one.
[LDG-39](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/12-billing-and-ledger.md#L1297),
[LDG-67](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/12-billing-and-ledger.md#L1879).

**Key ownership (pvr-tb4o).** The account sweep binds a registration to its create through
`pay_first_orders`, the key ID in the create's key step and the VM in its order step, and
refuses while the operation is unsettled. This no longer depends on the operation row or on the
account echoed in the step. The provider still declines to delete a key that an active VM
references, so pvr-tb4o stays open. [D-115](#d-115-store-backed-key-cleanup-and-the-offline-canary-drill) replaces this binding: a pruned row now binds
nothing.
[PRV-9](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/02-provider-contract.md#L158).

**Pilot flag (pvr-k9ip, pvr-dt92).** The deployment encodes an enabled `internal_pilot` as the record that carries
its required `max_invoice_sats`. An omitted flag and a stated `false` are both off and state no
cap; startup refused the stated `false` before this change. A bare `true` is refused because it
states no cap. The payer's read is now the view `pay_first_payable`, which holds the earlier
recorded-invoice conditions and one more: an invoice whose basis records a pilot cap at admission
or dispatch is returned only while that account's stored `internal_pilot` passes the LNVPS adapter's
opt-in validation and its current `max_invoice_sats` admits the amount. An invalid record, a disabled
flag or a cap below a recorded invoice withholds the invoice at the next read, before any restart.
With the flag off, a new pilot order is refused as `offer_not_sellable`. Restoring a valid record
with a sufficient cap returns an unexpired and still-payable invoice. Provider payment evidence
recorded during reconciliation also withholds the invoice, including on a matching incomplete
page. The payer still needs fresh approval from the operator. The deployment grants the view to
the payer's read-only role. Migration `0009-pay-first-evidence.sql` preserves that grant as an
offline schema-9 contract step at semantics 5.

**Limits.** An exposure whose listing can be neither confirmed paid nor proven expired is read
on every reconciliation pass, with no backoff (pvr-i57p). A deficiency recorded as an estimate
by an earlier release stays in uncovered accrual after its invoice expires unpaid (pvr-yy0w). A
late-delivered pay-first machine has no first-unit debit, so its exit metering records a small
`clamp_overflow` beside the paid-period loss (pvr-v6do). The disable rule is enforced at the
handoff read; suspending approvals already given to the payer is outside the deployment.

**Offline verification.** Rust 1.97.1 (rustc and Cargo), PostgreSQL 18.6 and Python 3.14.10 ran
every command with `CARGO_NET_OFFLINE=true`, each in a capped unit. The flake shell could not
initialize offline, as in D-110, so the installed toolchain and the PostgreSQL package were
placed first on `PATH`. PostgreSQL journeys used a private memory-backed harness root under
D-85 and D-86. `tools/check.sh` exited 0 on the base `064634a` and on each code commit of this
change; the repin commit was checked together with the first of them.

Each regression failed at its intended assertion on a disposable edit that removed one change,
then passed with it:

| Removed in the disposable edit | Command or journey | Red result | Run |
|---|---|---|---|
| Scale 11 in the adapter | `cargo test --locked --lib dom9_and_prv12_trial_shapes` | exit 101, the 10,000,001 msat offer not sellable | `red-adapter` |
| Scale 11 in the adapter | `test_msat_btc_order_keeps_its_own_cost_and_key_through_retention` | exit 1, listed offer not sellable | `redb` |
| Micro-BTC identity at claim | `test_btc_create_admitted_in_micro_btc_settles_at_its_identity` | exit 1, no payable invoice within 20 s | `redb` |
| BTC identity at exit metering | `test_btc_late_delivery_loss_is_exact_and_opens_no_rate_outage` | exit 1, one `rate_outage` row | `redc` |
| No cost on unpaid abandonment | `cargo test --locked --lib prv51_resolution_requires` | exit 101 | `red-v1u` |
| No cost on unpaid abandonment | `test_late_payment_after_uncertain_abandonment_is_one_order_cost` | exit 1, 10,643,000 msat recorded at abandonment | `redv1` |
| Exposure reads | same journey | exit 1, no payment read after retention | `redb` |
| First-split guard | `test_first_recorded_split_stands_through_a_later_valuation` | exit 1, a second component of 10,000,001 msat | `redc` |
| Stated `false` accepted | `cargo test --locked --lib d109_pilot_descriptor_requires` | exit 101, `invalid LNVPS internal_pilot` | `red-d1` |
| Pilot condition in the handoff view | `test_disabling_the_pilot_withholds_the_payable_handoff` | exit 1, invoice returned with the pilot off | `redp` |
| Current-cap condition in the handoff view | same journey | exit 1, invoice returned under a cap of 10,642 sats | `redm` |
| Listed-invoice discharge | `test_btc_create_admitted_in_micro_btc_settles_at_its_identity` | exit 1, the paid order's cost not discharged | `redm` |

The journeys ran as
`python3 -m unittest discover -v -s tests/postgres -p test_lnvps_journey.py -k <name>`. The
key-ownership journey has no red run: the same journey also passes with the earlier ownership
query (`redk`, exit 0), because the worker echoes the account in the key step. The order
coverage views are new derivations with no earlier behaviour to fail. The whole file ran 23
tests with exit 0 in 197.709 seconds after the late-payment change (`jc2`), and the pilot and
view journeys passed afterwards (`jd2`, `jm`).

The journeys observe: a 10,000,001 msat order from listing to a 10,001-sat debit and exact
basis, invoice and payment; a paid order and an unpaid order of the same tenant, account,
currency and UTC month, where only the paid order is discharged and uncovered accrual equals
the unpaid order's cost; the same attribution, costs and accrual after the operation row is
pruned and the engine restarts; the pruned create's key deleted once after the VM returns 404,
with the key kept while the VM used it and two registrations without ownership evidence kept;
no BTC rate row and no `rate_outage`; a micro-BTC create settled at 100 micro-BTC and read as
10,000,000 msat; an unpaid abandonment with no deficiency, then, after pruning, a provider
payment valued once at 450 cents with no ledger change, unchanged through an engine restart,
with the second order of that month still accrued.

On the commit `456df80`, before the last view change, `tools/iteration.sh --jobs 3 --seed 20261124`
exited 0: the quick checks in 15 seconds, the Python units (88 tests) in 215 seconds and the
harness iteration phase in 466 seconds. The run's `runs/notes.md` records the exact-commit
results for `tools/check.sh`, that suite and `tools/postgres.sh --jobs 1 --seed 20261124` with
their unit records. One all-phases run on `2462053` exited 1 in the `workflow` phase and kept no
reason; the phase then passed alone four times and in a second all-phases run on that commit.
The cause is not established (pvr-f9tq).

### D-112. UTC pilot spend and invoice guards

[OVR-21](https://github.com/douglaz/provisiond/blob/369bdd13b869a51c243e6484405923493a43d9e8/00-overview.md#L613)
and [STO-61](https://github.com/douglaz/provisiond/blob/369bdd13b869a51c243e6484405923493a43d9e8/05-persistence.md#L641)
use an append-only decision table with a partial index for payable amounts. The account row
serializes decisions. The following reads at READ COMMITTED see the preceding committed
decision and use the current transaction's PostgreSQL start instant for UTC window membership.
Daily and monthly ceilings stop at the largest whole-satoshi amount representable as signed
64-bit millisatoshis. PostgreSQL sums use `numeric` to preserve exact amounts and carry.

Schema 10 is an offline contract step at semantics 5. It imports prior gross payable records
using their retained step recording instants. Earlier schemas did not preserve the transaction
start instant or a verified payee, so their invoices remain in the restricted history and
their handoffs are withheld. Existing payer grants survive the view replacement. Handing off a retained non-pilot
verdict during a later opt-in requires that opt-in to validate. Its invoice keeps the price
basis of the original verdict.

The deployment verifies canonical ECDSA signatures and compares recovered compressed keys with
the active account pin. Schema 11 establishes continuity from payment evidence, as described
below. The amount reader checks the pico-BTC representation before exact conversion to
millisatoshis. Both checks match the independent invoice reader at the tested boundaries.
Initial payer authorization still depends on the operator's independent verification
under PRV-51. The invoice gate allows at most 300 seconds of future clock skew and a lifetime
of at most 86,400 seconds. These bounds are fixed implementation choices. They add no
deployment parameters.

The focused tmpfs run used Rust and Cargo 1.97.1, PostgreSQL 18.6 and Python 3.14.10.
`bash tools/check.sh` exited 0. With `PYTHONPATH=tests/postgres`,
`python3 -m unittest -v test_lnvps_journey.PilotSpendTests test_lnvps_journey.LnvpsJourneyTests.test_invalid_pilot_record_withholds_the_payable_handoff`
exited 0 for nine tests in 121.127 seconds. The M11b build notes
(`runs/notes-build.md`) record the negative demonstrations and exact-commit gate receipts.

#### Confirmed payee continuity in schema 11

The offline schema 11 contract step uses shared-row semantics 5. The first confirmed payment
of a payable invoice seeds its account's pin from the recorded signing key. The append-only
`pay_first_payee_history` links the pin to the retained worker payment or the provider
resolution read that confirmed the invoice by hash. Account-row locks serialize initial pins,
rotations and payable decisions. The payer read uses the active pin even for previously
recorded verdicts. Before the first pin, independent verification by the external payer
still governs approval under PRV-51.

The upgrade retains schema 10 candidate keys as history and seeds active pins from the earliest
retained matching payment evidence for each account. Only a recorded invoice carrying a
verified key and a payable verdict can seed a pin. A subscription total alone cannot identify
the paid invoice.

To rotate, the operator suspends affected payer authorizations, accounts for in-flight payments
and independently verifies the replacement key. Using the schema owner, read the account's
current `sequence` from `provisiond.pay_first_active_payees` and call
`provisiond.advance_pay_first_payee(account, expected_sequence, replacement_key, evidence_ref)`.
The evidence reference identifies the operator's verification record. The function appends the
replacement and returns its sequence. A stale sequence is refused. After an uncertain commit,
inspect the active sequence and evidence reference before repeating the command. The payer
rechecks the authoritative handoff on any fresh authorization.

For reconciliation, provider-reported paid entries can supply legacy BOLT11 fields after
checksum, field structure and listing hash checks. The legacy path carries no payee key.
New invoice decisions still require canonical signature recovery. This preserves confirmed
subscription valuation under LDG-39 when older paid invoices used a legacy signature.

The three targeted PostgreSQL tests in `tests/postgres/test_lnvps_journey.py` failed on schema 10
and passed with schema 11. The tests cover recovery after an unpaid invoice with an unexpected
key, payee rotation while an invoice is awaiting payment, and reconciliation of a legacy paid
invoice.

### D-113. Multi-provider catalogue and create admission

ADR-0055 and API-69 use the existing LDG-35 tenant advisory lock. After replay,
suspension and the initial ceiling checks, a single PostgreSQL statement under
READ COMMITTED reads the candidate facts and purchase-tail inputs. The API uses
the configured descriptors for capabilities, driver kind and pricing. The
chosen account's conditional admission guards remain in force after collection.

Ranking uses the purchase-tail pricing formula with each candidate's effective
wind-down cost. The chosen account supplies the WIR-17 runway floor. A candidate
whose pricing calculation cannot produce a commitment sorts after priceable
accounts. When chosen, it receives that account's ordinary tail verdict.
The request fingerprint is taken before the selected account is filled into the
stored worker request. The operation, summary and views use the same account.

The WIR-29 catalogue uses WIR-30 row rendering for each assigned healthy account.
Both customer routes use the account's PRV-36 effective visibility from
STO-53 observations, as create admission does. The journey checks the widened
runway floor and admits a purchase at that floor using the quoted prices.
An account without a listing, listing capability or usable quote contributes no
offer rows. The per-account route retains its capability and rate responses.
The operator listener returns configured accounts with status.
The API uses its startup descriptors as the inventory for WIR-29 and WIR-30.
Named create authorization requires a loaded descriptor and a tenant assignment.
The admission snapshot checks the assignment again and compares the offer ID as a
JSON string. An ID that cannot occur in a stored listing follows API-7's absent-offer path.

With Rust 1.97.1 and PostgreSQL 18.7, the focused command
`python3 tests/postgres/harness.py --phase journey --case journey_multi_provider --jobs 1 --seed 20261124`
exited 0 with 50 recorded checks and six completed steps on the tested working
tree. The [sanitized run summary](../evidence/m12b/selection.json) records the
source digest, timings, catalogue and provider-effect counts.

### D-114. Operator billing, payables and reconciliation alarms

API-66/67, WIR-53/54, STO-57, STO-61, LDG-75 and CNF-385 at the pin. Migration 0012 (schema 12,
semantics 5) adds the append-only `provider_billing` rows, the `pay_first_invoice_payments`,
`provider_cost_records` and `pay_first_billing_orders` read views, `alarm_episodes` and the
`reconciliation_conditions` view, and replaces the `pay_first_attribution` view's discharge
column (same columns, grants kept). Nothing in it backfills: each view reads only evidence the
earlier migrations retain.

**Derivation in one place.** `src/payables.rs` derives `B`, accrual, accrued months, the invoice
true-up and the coverage check from one statement's facts (`payables::FACTS`). The billing read,
the record verb's true-up and the headroom alarm all use it, so they cannot disagree. A paid
pay-first order's first-unit and setup cost are excluded from accrual through
`pay_first_order_costs.discharged` (order-scoped, CNF-385), which now follows
`pay_first_invoice_payments`: only a confirmed full payment of the order's own invoice
discharges it, never the total a provider read lists across the order's subscription. That
payment counts whatever the invoice's payable verdict, so a refused invoice paid outside the
deployment is discharged when its decoded amount is known and paid in full; customer settlement
still requires a payable invoice. A closed
rate outage is split by UTC month with `pricing::outage_month_shares`, each share rounded up,
and both close writers store the sum of those shares (`pricing::outage_close_minor`), so the
read's apportionment adds back up to the stored `native_minor` (STO-37). A currency without a
current rate, or with an open outage, is omitted from coverage whatever the sign of its balance
(LDG-40); an invoice for a month an open outage touches returns `true_up_minor: null`. BTC costs
are millisatoshis under LDG-4.

**Choices the specification leaves open:**

- `held_sats` is an optional local-profile parameter read at startup by both services. Absent,
  the read reports `held_sats: 0` and the engine skips the headroom alarm. There is no other
  source of held satoshis in this prototype.
- *Replaced by D-124.* The LDG-20 stress leg is not implemented; it contributes 0 to `required_sats`, and the read
  reports `complete: false` whatever else it could value. LDG-75's right-hand side includes
  `stress_sats`, LDG-40 says the check evaluates "`LDG-20`'s stress" over the legs it can value,
  and WIR-54 makes `required_sats` "the check's right-hand side over valued terms, not assurance
  about omitted legs"; a check with the stress term missing is therefore incomplete, and
  reporting it complete would present headroom as assurance, which LDG-75 forbids. Computing
  the valued stress terms instead needs LDG-20's stress model (adverse rate, inaccessible venue,
  every balance consumed at maximum provider cost), which this change does not build
  (pvr-6x0m). `omitted_currencies` still lists only the currencies whose payables were not
  valued. Valuation saturates instead of wrapping, so a leg too large to encode fails the read
  and still exceeds any held amount for the alarm.
- No solvency check sets or lifts `funding_health.solvency_halt`. A payables shortfall raises
  `payables_headroom_shortfall` but does not halt top-ups or bill-increasing operations, which
  LDG-40 and LDG-20 require (CNF-311's halt arm). The halt's gates and the read's
  `halt_in_force` read the existing latch only. No solvency check existed before this change
  (scope: "solvency remain unimplemented"), and a lawful lift needs the stress leg; tracked as
  pvr-icn9 with pvr-6x0m.
- The float is the sum of each tenant's latest ledger `balance_after`.
- One advisory lock per provider account (class 1347572821) serializes recording for every
  currency of the account, which is stricter than WIR-53's per account and currency. Writers on
  two accounts do not share it; in the supported profile they still never overlap, because the
  one API instance has one write request connection (`entry::API_WRITE_REQUESTS`), so each
  record is validated against the deployment check including every earlier record.
- The record verb's wire-range refusal (next item) is relative to the one snapshot its
  transaction reads. The float, ledger costs, outage costs and pay-first discharge, which feed
  the same totals, have other writers (funding credits, the engine) that do not take the
  billing lock and are not refused on its account: LDG-20 and LDG-47/51 require crediting every
  payment that arrives, and API-66 asks serialization only of the reported true-up. Taking a
  lock shared with those writers would therefore still not bound their totals, so no
  coordination is attempted; a later commit can push a value out of range, and every read then
  fails closed (`500` `internal`, no number) until a void, credit or correction brings it back.
  The guarantee is therefore relative to the recording snapshot, chosen over coordinating those
  writers with the record verb, which could not bound their totals for the reason above. The
  runbook and scope state it.
- An account that is not configured is `400` `invalid_request` at `/provider_account`, for both
  routes; the route is operator-only, so naming the field leaks nothing to a customer.
- WIR-1a bounds every number the two routes return. The record verb refuses, with `400`
  `invalid_request` at `/amount_minor` (`/voids_row_id` for a void) and nothing stored, a row
  whose true-up would leave that range, or that moves any of the account's balances, accruals
  and accrued months or the deployment's `required_sats` and `headroom_sats` out of it or
  further out. Each value is compared before and after the row: one already out of range,
  which only cost records could cause, may stay or shrink, so a correcting row is admitted
  beside an unrelated overflow. A void is simulated with its target's canonical lowercase id,
  as read from PostgreSQL, and stored with that same id, so an upper-case target cannot pass the
  check as a no-op and then void the real row. A read whose aggregate is still out of range
  fails as an internal error rather than return a clamped or rounded amount.
- Only `POST` reaches record-billing; another method on its path is `501` `unsupported`.
- `provider_order` is the order step's `vm_id`. WIR-54's `payment` is the first confirmation of
  the order's recorded invoice in append order: the worker's paid `payment` step for that
  invoice's payment hash (its recorded amount and the instant after the paid page arrived), or a
  provider read that lists that invoice's own hash as paid, whether or not the invoice was
  payable. Such a read retains `invoice_payment` with the hash, the listed amount (the decoded
  invoice amount when the row carries none, null when neither has one) and `confirmed_at`, the
  instant the provider's reply arrived; later reads carry the first one forward and fill in an
  amount it lacked, keeping its `confirmed_at`. The view takes the confirmation instant from the
  first confirmation and the amount from the first that supplies one, so a confirmation with no
  amount is still reported (`amount_msat: null`, which WIR-54 otherwise uses for a
  non-Lightning payment; there is no other way to show a confirmed payment of unknown amount).
  Only a known positive invoice amount paid in full discharges. A read retained before reads
  kept `invoice_payment` counts only if it matched a payable invoice, confirmed at its
  `observed_at`. A read's paid total covers every payment on the subscription and is neither
  the order's payment nor its discharge.
- `conversion.observed_at` is the accepted observation instant at WIR-1's second precision.
- The six alarms share the `entry::alarm` line shape (`event: "alarm"`, `component`,
  `threshold_ms: 0`) plus a `name`, an `episode_id` and `details`. `alarm_episodes` keeps one
  row per condition and subject while it holds, with its payload; a pass deletes written rows
  whose condition cleared, so a recurrence alarms again. An unwritten row the pass saw clear is
  deleted, not marked, once its line is written, so a condition that returns before the next
  pass is a new episode rather than suppressed by the drained one. A pass commits its episodes, writes the
  line of each stored episode not yet written, by its stored id and whether or not its
  condition still holds, then marks it written: a stop between the two repeats the line after
  restart with the same `episode_id` (at least once, never lost), and a written episode is not
  repeated. The ledger audit alarm reads the `spending_health.ledger_valid` latch
  and never runs the audit.
- `provider_payment_unrecorded` has two triggers. (1) The order's latest decisive provider page
  lists a paid hash other than the order's invoice (`unlinked_paid`, positive evidence of an
  unlinked payment). Both paths retain it: a reconciliation read, and the worker's own polls,
  which keep `unlinked_paid` and `provider_complete` on the paid `payment` step and record a
  `payment_listing` whenever the set changes decisively, so an extra paid hash the worker saw
  before succeeding is not lost. A complete page without such a hash clears this trigger; an
  incomplete page without one decides nothing. The historical paid total does not decide it. A
  read retained before reads kept `unlinked_paid` decides by whether it matched the recorded
  invoice. (2) Any retained paid evidence (a read's `paid_seen`, or a paid `payment` step) on an
  order with no payable verdict, such as a refused invoice paid outside the deployment. That
  evidence is historical and the verdict is final, so a clean page never clears it; the
  operator resolves it from the runbook.
- Paid-undelivered needs the invoice's confirmed payment, the latest valid paid expiry retained
  for the order's machine, in append order, at or before now (a later shorter expiry replaces a
  longer one), and no qualifying delivery: a delivery observed before the expiry retained with
  that same evidence. The worker records each newly observed expiry at once with its machine
  (a `delivery_in_progress` step, with `paid_expiry`), so a stop before its final outcome loses
  none; each paid provider read retains its own as `paid_expiry` whether or not delivery
  qualified; a retained delivered machine's `expires` counts too. Only an instant the delivery
  check's RFC 3339 parser accepts is an expiry: both paths store it normalized, and the view
  orders and compares through `rfc3339_instant`, so a provider value such as `infinity` never
  replaces a passed expiry. A provider read that observes the machine delivered before its
  expiry retains `timely_delivery` (instant and expiry) whatever the payable verdict, while the
  `machine` that customer settlement uses is still kept only for a payable invoice's payment.
- A page `limit` that is a base-10 integer too large for 64 bits clamps like any other
  out-of-range integer, here and on the customer and operator collection routes. Any query
  value whose percent-encoding does not decode (`limit`, `cursor`, a state or status filter,
  the operation filters, `commitments`) is `invalid_request` at that field on those routes and
  the episode list, never the default page, page one or an unfiltered list.
- The WIR-30 customer catalogue carries no rate fields. The exact rational, source, observation
  and `ceil-v1` appear in the quote evidence, the accepted terms and the invoice basis.

**Evidence.** Rust 1.97.1 and PostgreSQL 18.6 or 18.7, offline, simulators on loopback only. Exact-commit
gate results for this change are reported with its pull request; this record names what each gate
runs and claims no other run.

- `bash tools/check.sh` runs the unit tests named here, including
  `prv51_eur_invoice_ceiling_mirrors_the_lean_model_over_1000_pairs` (1,054 price and rate pairs
  against `PayFirstPilot.priceCeilingMsat` and `ceilDiv`), the payables, outage-share, wire-range
  and validation tests in `src/payables.rs` and `src/api/billing.rs`.
- `bash tools/iteration.sh` runs `tests/postgres/test_billing_journey.py` (the clean BTC journey,
  invoice-only discharge, a refused invoice paid outside the deployment and its standing
  unrecorded-payment alarm, a refused amountless invoice whose amount arrives later, a refused
  paid invoice delivered before its expiry, the unlinked-payment alarm's recovery and
  recurrence through the provider workflow and its worker-path trigger, the paid expiry kept
  across a worker stop, replaced by a later shorter one and not replaced by `infinity`, the
  malformed limit, cursor and filter refusals, the void-case and wire-range refusals and the
  fail-closed read, and the planted alarm journey with a pending episode written after restart
  and its condition recurring right after) and the
  late-payment case in `tests/postgres/test_lnvps_journey.py`. `tools/postgres.sh` does not run that suite.
- CNF-385 is covered in part: the clean journey's paid and unpaid BTC orders and the retired EUR
  order's read after retention. Its two-EUR-order fixture with both cost references, the
  before-and-after-retention snapshot comparison and `limit=1` paging are not yet tested.

### D-115. Store-backed key cleanup and the offline canary drill

**2026-12-20.** [ADR-0056](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/docs/adr/0056-orphan-cleanup-reads-ownership-from-the-store.md),
[PRV-9](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/02-provider-contract.md#L158), [OPS-32](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/03-operation-lifecycle.md#L1817),
[DEF-6](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/09-known-defects.md#L100), [STO-50](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/05-persistence.md#L609),
[CNF-303](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/10-conformance-checklist.md#L3435), [CNF-386](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/10-conformance-checklist.md#L5308)
and [CNF-387](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/10-conformance-checklist.md#L5348) at the pin. The pinned Lean model is
`tools/formal/Provisiond/Cleanup.lean`. This replaces the key-ownership paragraphs of
[D-106](#d-106-maintenance-after-the-pay-first-lifecycle) and
[D-111](#d-111-retained-pay-first-attribution-millisatoshi-btc-and-the-pilot-flag): ownership no
longer comes from `pay_first_orders`, a key step or a tag, and a pruned operation row now binds
nothing.

**Where the binding is stored.** The create records the identifier the provider gave its key
registration in `operations.request_summary.temporary_key_ids`, an array, under its running claim
and before any order is sent (`Transaction::record_temporary_key`). The dispatcher records it from
an affirmative ownership acknowledgment on a driver with per-registration identifiers. The LNVPS
pay-first worker records it with its successful `ssh_key` step. A lost claim
stops the create with nothing ordered. STO-50 keeps `request_summary` a closed enumeration and
allows "any provider-side identifiers that were created". Migration 0013 (schema 13, semantics 5)
therefore re-creates `operations_request_summary_check` with `temporary_key_ids` added. It also adds
`provisiond.cleanup_reports`, keyed by account, resource kind and resource. Nothing is backfilled,
so a create settled before 0013 binds no key, and the sweep keeps and reports its key. That outcome
is lawful under PRV-9.

**The sweep.** `Engine::account_pass` lists the account's machines and then its keys before
starting direct reads. An incomplete machine listing or a throttle during the reads stops
further direct reads, absence writes and cleanup. The pass can still record machines it observed present. Confirmed
absences are held until the pass finishes its direct reads without throttling.

A throttled key listing stops the pass as above. If the key listing fails in any other way, or its
reply lacks `complete: true` or an array of key objects, the sweep leaves keys and their existing
reports alone. With a complete machine listing, it then continues with machine observations, direct
absence confirmation, meter stops under LDG-74 and unrecorded-machine reports. With a complete listing
of both resource kinds, the sweep computes its cleanup verdicts using `Cleanup.lean`'s ownership
and eligibility guards and the LNVPS attachment limit below:

- A key is bound only where its tag names an operation row on this account whose
  `temporary_key_ids` holds the listed registration's identifier. A tag alone, a fingerprint, a
  vanished row and a lost registration reply bind nothing.
- A bound key is eligible when its operation has succeeded or failed and no machine it produced reads
  `provisioning`. The machine is found by `machine_id`, or by an `operation_uuid` correlator equal to
  the operation id. Its state is read from the store and from this pass's listing.
- Otherwise a bound key is kept silently.
- Every unbound key is kept and reported, as is a listed machine that no `machines` row records.

A completed pass replaces the account's machine reports and replaces its key reports when the
key listing completed. The alarm pass raises `unowned_provider_key` or
`unrecorded_provider_resource` once per episode, with subject `account/kind/resource`, through the
existing `alarm_episodes` (D-114). A delete answered as already gone counts as success (OPS-11). A
delete that meets `rate_limited` ends that pass's deletions.

**Provider behavior and drill settlement**

- **Robot.** This prototype has no Robot driver. The simulator's `fingerprint_keys` mode stands in
  for a provider that names keys only by fingerprint. The simulator account declares
  `key_identity: fingerprint`. That provider property prevents binding on both the write and
  sweep paths, including when a reply puts the fingerprint in its `id` field.
- **LNVPS keys in use.** The pinned LNVPS API declines to delete a key that an active VM references.
  `lnvps::Client::ssh_key_usage` reports that use from the listing's `vms`, and a missing list counts
  as in use. The sweep does not send a delete for a bound key the provider reports in use. It keeps
  that key silently. The sweep can delete it on a complete pass when the provider's listing
  explicitly shows an empty `vms` list. The provider still refuses a delete if an attachment
  appeared after the listing.

  This departs from PRV-9's "MUST be deleted" for an eligible key whose machine is running, and
  only on LNVPS:
  - *Requirement:* PRV-9 eligibility after settlement.
  - *Reproducer:* the paid LNVPS journey keeps the key while the VM runs.
  - *Impact:* a registration lives as long as its VM. Sending the delete would change nothing,
    because the provider refuses it.
  - *Owner question:* Should PRV-9 defer eligibility while an LNVPS key is attached, or should
    the implementation detach the key so the sweep can delete it?

  pvr-tb4o tracks the open decision.
- **Kill paths in the drill.** CNF-386 lets each path "settle under its owning rules". After a kill,
  the create stays `needs_reconciliation`, because PRV-51 never re-sends an order or an invoice. The
  operator settles it with an `abandoned` resolution (OPS-15). The fixture then drops the unpaid
  order. The create ends `failed` with no debit and no deficiency, and a subsequent complete pass
  deletes the bound key.

**Initial evidence.** Rust 1.97.1 and PostgreSQL 18.7, all offline, with simulators on loopback only. The recorded
runs at `0f0cf41`, on a clean tree:

- `python3 -m unittest discover -v -s tests/postgres -p test_cleanup_journey.py` exited 0 in 40.639
  seconds with three tests, recorded in [cleanup journeys](../evidence/m14b/cleanup-journeys.json):
  - CNF-387's complete, interrupted, lost-reply, stale-listing and re-registration cases;
  - CNF-303's fingerprint-only, retention-removed and lost-reply registrations.
- With `key_bindings` patched back to binding by tag, and a vanished row read as settled, the two
  binding tests failed at their keep-and-report assertions, with exit 1 (expected negative
  demonstration). The patch was then reverted.
- `python3 -m unittest discover -v -s tests/postgres -p test_canary_drill.py` exited 0 with five paths,
  recorded in the [drill report](../evidence/m14b/canary-drill-report.json):
  - clean: one invoice, one rail submission, one `first_unit_debit`;
  - duplicate payer: one rail submission;
  - kill after order: no invoice;
  - kill after the invoice marker: one invoice request, unpaid;
  - ordering disabled while queued: no order and no key.

  Every path ends with empty fixture machine and key listings. On every path that registered a
  key, the sweep deleted it by the identifier the create recorded.
- The same run wrote the [admission-record draft](../evidence/m14b/admission-record-draft.json),
  which leaves the live items waiting. The hosted canary requires separate OVR-20 authorization.
  The current drill checks the delivered fixture's login, keeps a durable pending payment during
  the duplicate-payer path and records a pass only after fixture cleanup.

**Deferred CNF-303 arms.** pvr-jogr tracks these:
- rescue keys and begin-rescue error details;
- Robot's standard-channel operator attach;
- a Cloud or DigitalOcean machine whose correlator is read only through `correlator_value` after
  retention;
- the same-fingerprint retry refusal on a provider that refuses duplicates;
- a pre-acceptance failed owned deletion reported in error details.

### D-116. The startup wait, its summary and the recorded credential stop

**2026-12-20.** [ADR-0057](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/docs/adr/0057-creates-wait-for-their-accounts-first-complete-pass-after-a-start.md),
[OPS-15](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/03-operation-lifecycle.md#L377), [PRV-41](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/02-provider-contract.md#L1433),
[API-63](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/04-api-contract.md#L1512), [WIR-50](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/13-wire-contract.md#L1373),
[STO-47](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/05-persistence.md#L1324) and [PRV-51](https://github.com/douglaz/provisiond/blob/31745dc2cb094bfecced4445751dd963e530062e/02-provider-contract.md#L283) at the pin. This replaces the
credential digests of [D-106](#d-106-maintenance-after-the-pay-first-lifecycle) and the part of
[D-55](#d-55-bounded-retirement-terminal-credentials-and-nullable-deficiency-fields) that describes the stop.

**The startup wait.** `startup::Startup` holds the set of accounts on which a pass begun by this
process has completed. `Engine::claimable_creates` passes that set to the claim query, which leaves
out creates on any other account, so later work is claimed past them. Nothing is stored, nothing
times out and no setting controls it. The engine now starts its first resolution sweep and first
account passes at once instead of after one interval.

- *One loop per account.* The resolution sweep and each account's passes run in loops of their own and
  all begin at once, so a slow provider delays neither the sweep nor another account's first pass.
  Accounts that share a credential still take turns until the provider accepts it (PRV-41). The
  summary follows the last account's first pass, and an engine with no account logs it at once.
- *One checkout.* These loops count as one periodic component in STO-55 and D-94. Each waits on its
  own provider calls holding nothing, and their store transactions take turns, so together they hold
  at most one checkout. The pool sizes and the 250 ms checkout bound are unchanged.
- *Unanswered reads.* A direct read of a machine missing from the listing that fails, or that says
  neither present nor absent, leaves the pass incomplete. The pass then ends no wait, records no
  absence and is no recovery pass. Machines it already observed present keep that observation.
- *Windows.* Another loop can record a longer visibility sample while a pass or the sweep waits on
  the provider. The engine therefore rechecks the account's effective visibility window before
  recording a machine absence, a restore's second pass, or a sweep resolution of create `absent` or
  delete `applied` or `not_applied` (STO-53, STO-54, PRV-36). Each recheck is a read in the recording
  transaction after the provider reads; an absence's machine age and recovery gap come from one
  statement and one value of the window. The gap is still measured to the start of the pass, to its
  listing or to the start of the read. A recheck defers recording when the window it reads makes the
  evidence too early; a sample committed after that read is not seen, as if it arrived after the
  recording. A create whose machine was found settles whatever the window. A deferral weakens
  nothing stored: a deferred create keeps the earlier positive match and charge evidence, so a
  deferred empty search leaves that match in place for the negative-window release check (OPS-33).
  For an invoiced-later create resolved `absent` by the sweep, a setup fee or first-unit charge becomes
  a deficiency only when a direct read confirms the charged resource is gone (LDG-39, LDG-67). An empty
  search books neither deficiency. Charge observations stay with the provider resource that
  incurred them, even if a later search omits the flags. Older unkeyed flags are usable when the
  operation retained exactly one provider resource identity.
  A deferred delete records its attempt.
- *Keys.* On an account with temporary keys, a throttled key listing leaves the pass incomplete and
  the wait in force. Any other key-listing failure still lets OPS-32 complete the machine half of
  the pass, but does not end the wait and does not count as one of a recovery's passes (STO-54).
- *Partial replies.* A listing that is incomplete with no error of its own is reported as kind
  `provider`.

**The summary.** One `startup_summary` line on the engine's event stream, with OPS-15's six entries
and nothing else. The transaction reads the store after the generation check and appends the line
while it still holds that check's lock. The server ends a transaction that sits idle for a second,
and the lock with it, so the append is bounded at half of that: past the bound the process exits and
the line is never written late. Plain threads write and time it, because a blocked event stream can
hold every runtime thread.

OPS-15 "leaves out an account already recorded `terminated`". That is read as the wait for its pass and
the sixth entry. The first five list every matching row, including one on a terminated account,
since each still needs a person.

**The credential stop.** `credentials::Credential` is shared by every account configured with one
credential, compared in memory only. It serializes requests until the provider first accepts the
credential. A provider `401` sets the stop for the rest of the process. `provider::record_stop` then
writes `credentials_rejected` with `source: driver_observation` on each of those accounts in one
transaction, in identifier order, leaving `terminated` rows alone. A whole-transaction repeat writes
it again over whatever an operator recorded in between. Each provider call first reads the account's
row in a committed transaction, which is stricter than PRV-41's once per pass and per operation. A
request that has to wait for the credential's first answer makes that read after the wait, so a stop
or a status recorded meanwhile still prevents it. A request the
stop prevents is a local `authentication` error marked as not sent: no step, observation or
resolution is recorded from it. Where it is a later channel's search, what the channels before it
answered is still stored, as an incomplete search.

The process reads one credential per account once, at start (OVR-10c), so replacing it takes a
restart. A crash between the refusal and its record lets the next start ask once more, which PRV-41
now accepts. Migration 0014 (schema 14, semantics 5) replaces the stored digests with the recorded
status and drops the column. A digest does not say which other labels were configured with the refused
credential, so the migration fails closed: when any digest exists, every LNVPS account that is not
`terminated` is recorded `credentials_rejected`, and an operator records the unaffected ones `healthy`.

**Recording a status.** `POST /v1/provider-accounts/{account}/actions/record-status` is
implemented. `healthy` and `terminated` are accepted over a status the engine recorded, any other is
refused `409` `state`. `terminated` is write-once. In one transaction it records the account's
known machines gone, closes their episodes, releases their open commitments and those of
never-claimed queued creates, and fails those creates and eligible never-claimed cancellation
attempts. A potentially dispatched create retains its commitment at termination.

When such a create is later attached, the attachment opens the machine's cleanup episode, on a pay-first
account too. The attempt fails with `account_terminated` before OPS-41's funding test, which would
otherwise close the episode as funded, and the episode waits as `stalled` (API-63, OPS-48).

**Absent before any invoice.** PRV-51 step 6 resolves a create `absent` when no invoice of its order
can still settle. The engine's resolution read now also covers an order for which it never
requested an invoice, and then accepts a complete, empty invoice list. Once the request marker is
committed, an empty list proves nothing and is refused as before.

**What the journeys cannot show here**

- *An engine-settled create.* The pay-first channel declares `correlator: none`, so PRV-33 leaves an
  interrupted create to the operator, who resolves it `observed` from the retained evidence. CNF-388 asks for a
  channel with a verified correlator, on which kill points 2 and 3 settle with no operator action.
- *Power operations and tenant suspension.* Neither exists in this prototype. A delete stands for
  the power operation, and the suspension run is not done.
- *Two arms of CNF-284.* A pay-first resolution read that the stop prevents, and two accounts refused on
  distinct credentials, are not run.

**Evidence**, on loopback fixtures at `b8e80b3`, on a clean tree, with Rust 1.97.1 and
PostgreSQL 18.7:

Run both commands from the repository root inside the capped PostgreSQL harness user service.
Set `PROVISIOND_HARNESS_ROOT` to an absolute private run directory outside `/tmp` and
`PROVISIOND_HARNESS_UNIT` to the `.service` name of the unit running the command.

- [restart journeys](../evidence/m15b/restart-journey-report.json) reproduce with
  `python3 -m unittest discover -s tests/postgres -p test_restart_journey.py`. The recorded
  run exited 0 with 16 tests. The uninterrupted run, the five
  kill points, the startup wait and the summary pass, and so do the unanswered direct read, the slow
  account, the upgrade with a refused shared credential, a late attachment on each create channel, a
  window widened during a pass and during a sweep, twice in a row for a lost create, and an engine
  with no account;
- [startup and credential cases](../evidence/m15b/startup-cases.json): `w6_credential_stop`,
  `w6_prevented_search`, `w6_startup_summary` and `w7_lossy` pass;
- [canary drill](../evidence/m15b/canary-drill-report.json) reproduces with
  `python3 -m unittest discover -s tests/postgres -p test_canary_drill.py`. The recorded run
  exited 0 with five paths. The [cleanup journeys](../evidence/m15b/cleanup-journeys.json) also
  ran with the separate loops;
- [control](../evidence/m15b/wait-removed-control.json): with the wait removed in a scratch copy,
  8 of the 16 journey tests fail, an expected negative demonstration. Each first fails on the wait.

### D-117. Recovery close on an account terminated before the incident

[STO-56](https://github.com/douglaz/provisiond/blob/78fad27300ca2493804faa717ccc86c1f8c7c9a3/05-persistence.md#L1608)
allows a missing second pass for an account whose operator-recorded `terminated` status
was read from the restored store at incident establishment, with no outstanding recovery work.
Store that account set in `history_evidence.terminated_at_establishment` in the establishing
insert. A matching retry preserves the stored set. For an older incident without the set, see
[D-118](#d-118-attested-termination-evidence-for-incidents-without-a-snapshot).
At close, check for machines that are not gone, open commitments on
machines or operations, and unresolved creates that may have been dispatched. A create
quarantined by recovery remains potentially dispatched until resolved, including
when its stored dispatch marker is null or its commitment has been released. The prototype
has no separate billable attachments. The machine table lock orders late attachments with the
close. An account with a missing requirement is named in the refusal along with its unmet reason.
No pass mark or observation is written for a skipped account.

STO-47 uses the write-once `updated_at` for the termination recording instant. WIR-50 replays
the original receipt and refuses a fresh write. The schema 14 migration preserves
operator-recorded terminations. It initializes `updated_at` at migration for the legacy `provider` source that it converts to
`operator_record`. That timestamp is independent of the incident's account set.

On Rust 1.97.1 and PostgreSQL 18.7,
`python3 tests/postgres/harness.py --phase w7 --case w7_close_terminated --jobs 1 --seed 20261124`
exited 1 with the test on `7fc5d30` and 0 with the close fix. The fixture uses the status and
resolution operator verbs, promotes the standby and completes the other account's second pass.
The fixture also models a retained running create from before its dispatch marker. Recovery
quarantines it, then close refuses and names the account both before and after the OPS-33 sweep
releases its commitment. With this extension on `7be275c`, the case exited 1 because the second
close attempt succeeded. With the corrected guard, the same command exited 0.
After recorded absence, the close succeeds and the terminated account still has no pass mark.

With the same W7 command, an API kill after the termination COMMIT blocked its reply.
Disabling the receipt read made the replay return 409 and the case exited 1. The
original timestamp comparison also exited 1 when it let a backdated mid-incident
termination waive the pass. The corrected case exited 0. It compared the original
receipt and status after restart, and checked that repeating incident establishment
after the late termination preserved the account set and still blocked close.

### D-118. Attested termination evidence for incidents without a snapshot

[STO-56](https://github.com/douglaz/provisiond/blob/78fad27300ca2493804faa717ccc86c1f8c7c9a3/05-persistence.md#L1613)
allows an account-specific, operator-attested reference to retained evidence when the
incident predates establishment snapshots. The schema owner records the reference as a
string under `history_evidence.legacy_termination_evidence`, keyed by account, using the
[recovery procedure](recovery.md#grace-and-close). The reference attests that the termination was
present in the restored store at establishment. The runtime uses an existing snapshot
exclusively and applies the same current termination and outstanding work checks to a
legacy attestation.

On Rust 1.97.1 and PostgreSQL 18.7,
`python3 tests/postgres/harness.py --phase w7 --case w7_close_terminated --jobs 1 --seed 20261124`
exited 1 on the prior close implementation, which refused the attested incident for lack of
an establishment snapshot. It exited 0 with the new close path. The case also checks that
close refuses without evidence, that a stored snapshot takes precedence over an attestation,
and that no second pass is recorded for the terminated account.

Schema 15 adds an invoker trigger on recovery incident inserts and updates. A change to
the attestation map requires the schema owner's effective role and an open, supported
incident without a termination snapshot. The trigger permits additive nonblank references,
preserves the rest of the row, and freezes the establishment termination snapshot.
The existing recovery retention trigger prevents deletion and truncation. No backfill
is needed. Migration 0015 refuses a preexisting attestation key in any retained incident
and names an incident for inspection. The scan runs under the trigger installation lock
in the same transaction as schema completion. The procedure uses the guarded update
after migration. Close also requires the current terminated status to have operator provenance.

On Rust 1.97.1 and PostgreSQL 18.7, the W7 close case above exited 1 without the guard
after the test observed six invalid writes in rollback-only transactions. It exited 0
with schema 15. The successful owner update compares the full incident before and after,
apart from the new reference. The W7 case manifest records the result.

With Rust 1.97.1 and PostgreSQL 18.7,
`python3 tests/postgres/harness.py --phase core --case migrations --jobs 1 --seed 20261124`
exited 1 when the old migration completed on a schema 14 incident with the key.
With the migration check it exited 0 after verifying the refusal, unchanged schema
history and unchanged incident, followed by a successful upgrade of the clean fixture.

The guard and close share the same Unicode whitespace check. The W7 close case
above exited 1 when a tab-only reference passed both checks and exited 0 when
both refused it while the valid legacy reference still allowed close.

The W7 close case also checks an existing conflicting attestation alongside
an establishment snapshot. It exited 1 when a negative control gave the
attestation precedence. With the original predicate it exited 0 after close
identified the account absent from the snapshot both with the conflict and
after its removal.

### D-119. Connection checks complete a record cut at the flush target

[STO-7](https://github.com/douglaz/provisiond/blob/a0df897f4454f7357db58b19116d7177c866f6ee/05-persistence.md#L215)
admits a new connection only once the designated walsender reports a flush position at or
beyond the flush position the primary reports on that connection, and it repeats that check
after a deposit destination read
([line 260](https://github.com/douglaz/provisiond/blob/a0df897f4454f7357db58b19116d7177c866f6ee/05-persistence.md#L260)).
The primary's WAL writer flushes whole pages. When a record crosses a page boundary and its
tail is inserted but not yet flushed, the primary reports the boundary as its flush
position, the walsender reports that position as sent, and the designated standby reports
the end of the last whole record before it. On an otherwise idle primary nothing flushes
the tail within the 250 ms checkout bound, so the check could never pass and the checkout
was refused before `BEGIN`. Observed positions are below; why the standby's report stops at
the last whole record, rather than at the received page boundary, is not established here.

`Session::check` keeps its single target, sampled before any observation, and its
designated identity and synchronous streaming checks. When the first valid observation
falls short of the target it asks once for
`pg_logical_emit_message(false, 'provisiond', '', true)` and keeps polling. The message is
written on a separate connection that the store opens for it (`store::message`). That
connection is neither checked nor admitted, so it is kept narrow by construction: nothing
outside the module reaches its client, it sends no statement but that one message, and it
takes the store's statement timeout, `default_transaction_read_only = on` and the
application name `provisiond-check-message` as connection parameters. A store holds at most
one, through a one-permit slot taken before it connects and released after its client is
closed. The writer's own call bound (`call_bound`, 2 s in the fixture, against the 250 ms
checkout and 3 s check bounds) starts no later than taking the slot, before it traces or does
anything else, and does not end with the check. The slot (`message::Slot`) holds one writer; a
waiter reads the clock before it tries to take it, so a writer descheduled after taking it spends
its own bound and never gains a fresh one. The unit test
`a_stall_after_taking_the_slot_counts_against_the_deadline` stalls the writer's thread 500 ms
right after it takes the slot, against a 400 ms bound; with the clock read after taking a
semaphore permit the call ended after 902 ms, and with the clock read first it ends at the stall,
so a message connection can outlive the check and the checkout or read that started it by up
to that bound, holding the store's one budgeted message connection meanwhile. A writer still
waiting for the slot when its check ends returns without connecting. The check does not wait for it. The check's end and the message's dispatch exclude
each other, and the check's end never waits for the writer: both set one atomic flag, the
writer by a swap, so whichever comes first decides. Dispatch is the writer's claim: a claimed
message counts as dispatched, and a message not claimed when the check ends is never sent.
The writer's call bound stops it too. Tokio 1.54.1's `Timeout` polls the inner future
before its timer, so a writer resumed past its bound would claim, queue and write the message in
the one poll that resumes it. The call therefore runs under `within`, which reads the bound
before every poll and polls the call only before it. Inside one poll the writer reads the clock
before and after the swap and refuses at or after its bound, so a claim that goes on was made
before the bound, and reads it again before it queues the message and before every poll of the
connection (`before`). Inside one poll the connection can read and then write a queued request,
and authentication can write its answer to what it just read, so the socket itself
(`message::DeadlineStream`, wrapping the TCP stream given to `connect_raw`) refuses every read,
write, flush and shutdown at or after the bound, and the writer reports that refusal as the call
deadline. At or after the bound the writer drops its socket with nothing more sent, not even the
termination message, so a claimed message is never written after its writer's bound. The unit tests in `store::message::tests` use a fake
server that trusts the client and keeps every byte. `an_expired_call_claims_and_sends_nothing`
holds the writer after authentication past a 300 ms bound and asserts that nothing was claimed
and nothing reached the server; against the writer that read no clock around its claim it
failed with the claim made and the message's query received after the bound.
`a_claim_that_resumes_past_the_deadline_sends_nothing` stalls the writer's thread 500 ms after
the claim and the second clock read; against the writer that read the clock only around the
swap, the server received the query.
`a_deadline_passing_across_the_swap_sends_nothing` stalls it between the swap and the second
read; with that read removed, the server received the query.
`a_queued_message_is_never_written_past_the_deadline` stalls it inside the connection's first
poll after the message is queued, after the socket's deadline check for the read and before the
delegated read, so the query is still unwritten, and
`authentication_never_answers_past_the_deadline` stalls it right after authentication has read
a password request; with the socket's checks disabled the server received the query and the
password, and with them it receives nothing. A test-only pause, compiled only into unit tests,
makes these stalls, and each test fails unless the writer reached the end of its pause's path
and stalled there: a call that expires before that point does not pass.
After the claim, `simple_query_raw(...).now_or_never()` encodes the request and the client's
unbounded channel to its connection accepts it, without waiting for the network. Dispatch
promises nothing about the wire: the writer polls the connection afterwards, so the request can
reach the socket after the check has ended, and never if the connection fails, or the writer's
bound passes, first. A connection still
authenticating when the check ends finishes, then closes without dispatching, and a message
already dispatched is let finish. Closing never waits for the backend to exit, and not every
close sends PostgreSQL's termination message. After a reply, or with nothing dispatched, the
writer drops its client and drives the connection to its end, which sends it (tokio-postgres
0.7.18, `Connection::poll_write`); a failed dispatch or an error reply returns before that, and
the store's call bound drops the connection and its socket mid-attempt, so neither sends it.
So a backend can outlive its client after any close, longest when the call bound cuts off a
connection attempt or message, and can overlap the next message connection; STO-55's
residual-backend rule covers it, outside the budget's one message connection per store. The message is non-transactional,
assigns no transaction ID, writes no COMMIT record and changes no table; PostgreSQL 18.7
accepts it with `default_transaction_read_only = on` and `wal_level = replica`, and
`PUBLIC` may execute it. Its flush completes every record before it, including one the
target cut. It is never evidence: only a later walsender observation on the checked session
at or beyond the original target admits the connection. Valid observations that stay below
the target, as a paused standby's do, hold admission and destination exposure until the check
bound; an observation that finds no designated walsender or more than one, the wrong identity,
or a peer not streaming synchronously fails the check at once (the `ensure!`s in
`Session::check`), as it did before the message. An acknowledgement that arrives while the
message is being written admits as soon as it is observed. The writer runs
on its own thread with its own current-thread runtime, because authenticating a connection is
CPU work that would otherwise hold the runtime driving the check's timers, and so that dropping
the check's runtime neither stops the writer nor waits for it.

No check calls a trace sink. The shipped binaries trace with `println!`, so a caller inside a
trace holds stdout's lock, and a sink that stalls holds every other caller, in a poll the
checkout's timer cannot interrupt. Each `Process` therefore owns one trace writer thread
(`store::trace::Writer`), the only caller of its sink, fed by an unbounded queue whose send
never blocks; `Process::trace` hands events to it. A store given the process's trace shares
the writer, and a store given any other sink gives it a writer of its own. The binaries and
the store probes print every event, their own results included, through the process's trace,
so one process's events reach stdout in one order. `Process::shutdown` takes one deadline when
it starts, for the supervisor's drain and for every flush (`Writer::flush_until`), waits until
then for the writer to take every event traced before the stop, and fails at the deadline when
the sink stalls; `Process::exit`, which the binaries, probes and engine use to exit, waits at
most 500 ms for it. A store given any other sink registers its writer with its process, so
`Process::shutdown` waits for that writer too, against the same deadline, and releases its
handle only once every flush has succeeded. After a failed stop the handle stays registered,
and `Process::exit` waits for every registered writer within its one 500 ms bound
(`Process::flush_for_exit`, `Writer::flush_all_blocking`).
`a_failed_stop_leaves_the_store_writers_to_the_exit` gives a store five events and a sink that
waits for a gate before it takes 100 ms an event. Once the supervisor has run a task and the
sink is at its gate, it stops with a 1 s bound, so the empty supervisor's drain has the whole
bound and the flush always reaches it, and requires the flush's error, "trace output not written
at process stop bound". It joins a supervisor that a failed stop left in place before it asserts
anything: with a 1.2 s task on the supervisor the test now fails at that assertion, where without
the join it aborted the test binary. It then opens the gate and runs the
exit's flush: when the stop took the writers out of the registry, the flush found none and
returned with none of the five events written; now all five are written. Its earlier form
stopped with a 50 ms bound and accepted any error, so a drain slower than the bound returned
before the supervisor thread was taken and the dropped process aborted the test binary, as it
did with a 100 ms task on the supervisor. With a store sink that takes 20 ms an event,
`shutdown_writes_every_event_a_store_traced_to_its_own_sink` drops the store after 20 events
and stops the process: before the registration the stop returned `Ok` with none of them
written, and now all 20 are written first. With a store sink that stalls,
`shutdown_keeps_its_bound_on_a_stores_stalled_sink` stopped without error before the
registration and now fails at its 200 ms bound. OPS-15's startup append waits for its event to
be written (`Component::trace_written`), so its bound still covers the write, and it fails when
the writer never took the event, as when a sink that panics, like `println!` on a closed
stdout, has stopped it, so the summary is not remembered as logged.
`an_append_the_log_never_took_fails` appends through a store whose sink panics: before this the
append returned `Ok`. The earlier writer sent its
events to a task on the check's runtime, which called the sink there. With a sink that takes
one lock and holds it 1 s on each `check_message_*` event, whichever thread calls it,
`a_current_thread_check_never_waits_for_the_writers_sink` and
`a_multithreaded_check_never_waits_for_the_writers_sink` failed with a check step (a 20 ms
timer and one observation trace) of 1.0 s and 2.0 s; they pass within 250 ms, and every event
arrives unchanged and in order. `dropping_the_runtime_keeps_every_writer_event` drops a
current-thread runtime that never yielded after the writer started: the earlier writer's events
were all lost, and its writer panicked on the dropped runtime's timer; now both arrive. Other
stdout writers, such as `auth`'s, stay outside this path (pvr-l988). The supervised recovery
tool still exits at once when its parent's pipe closes, so its last queued lines can be lost
(pvr-z7cb).

The API waits for that writer before it is heard from. After `api_listening` and before
`api::serve` accepts a connection, and after each request's `http_response` line and before its
reply is sent, it awaits `Store::flush_trace_until` for at most 1 s (`TRACE_FLUSH_BOUND`). When that
wait succeeds, whoever has the reply finds the request's audit record (`SEC-32`) and access line
already written. When the bound expires or the writer has stopped, the reply is sent without them. `api::reply`, the end of `connection`, is the only place that sends a reply, on both
listeners. The wait is asynchronous and holds no checkout, and checkouts still never wait for
the output; an output that stalls delays each reply by the bound and does not withhold it.
Without the wait a reply could overtake its own lines: a `workflow` run failed at "one access
line and one audit record per request" with the audit record read and the access line not yet
written. With a sink that takes 50 ms an event,
`a_reply_follows_every_line_its_request_traced` failed before this change with none of its
request's three lines written when the reply ended, and
`a_stalled_output_delays_a_reply_only_by_the_flush_bound` failed because the reply did not wait
(2.98 ms); with the bound set to 60 s, the second failed at its 5 s limit.
`a_reply_follows_its_audit_record`, which calls `reply` with an identified caller, failed with
only the wait removed, with neither the audit record nor the access line written. All three pass
with the change.

The corrections arm `message_stalled_trace` stalls the real output, as `CNF-389` asks. With the
test defect `check_message_trace_stall`, the store probe's sink takes one lock and, before it
writes each `check_message_*` event, sleeps 350 ms, past the 250 ms checkout bound, and prints
a `sink_stalled` line naming the event. The arm cuts a record so the check must connect and
send its message, and sends `tx_begin` followed by `tx_drop`, so the transaction ends as soon
as the checkout returns, not after the stalled output prints its result. It asserts that the
check met the cut, that the checkout passed with the probe's `elapsed_ms`, read when
`store.begin()` returned and before the result reached the output, at most 250 ms, that the
message was written as in the cut arms (`message_written`), that `check_message_started`,
`check_message_connected` and `check_message_finished` were each written once, each right
after its stall, and that `check_target`, `check_observation` and `session_admitted` were
written. With `Writer::new`'s trace calling the sink directly on the caller's thread, a
temporary change never committed, the arm exited 1: the message connection's thread held the
sink through the stall on `check_message_started`, the check's next observation, made 33 ms
into the check, waited for it, and `tx_begin` was refused after 427 ms. With the writer,
`--case check_message` exited 0 with all seven arms, and the arm's checkout passed in 105 ms.
An earlier form of the arm rolled back only after the diagnostics were written; its checkout
passed in 123 ms, but the rollback met the session's 1 s idle-in-transaction timeout.

Because events are written after they happen, the check and message events carry `at_ns`, a
process-wide monotonic time in nanoseconds taken where the operation happens:
`check_observation` when its statement returns, `check_message_queued` just before the message
is queued, and `check_target`, `session_admitted`, `check_failed`, `destination_discarded`,
`check_message_started`, `check_message_connected`, the two hold events and
`check_message_finished` where they are traced. `every_writer_event_carries_its_time` requires it
on each writer event, and the cut arms on each check event of the kind they check; before
`check_target` and `check_message_connected` carried it, `partial_record` passed admission and
then failed at that assertion. The `check_message` arms order events by `at_ns`, never by printed position
(`corrections.ordered`, `corrections.by_time`; `test_event_order.py`). Against one correct run
whose message event was printed after the check's, the rule by printed position refused it and
the `at_ns` rule accepted it, and refused the same events with the times inverted
(a demonstration never committed). The engine's startup fit check
counts the message connection with the lock, observer and startup advance
(`ENGINE_FIXED_CONNECTIONS`, four), and refuses with "engine pools plus lock, observer,
startup advance and check message exceed ordinary PostgreSQL capacity". Each API replica's
budget is eight: its three read and four write checkouts and the message connection
(`store::MESSAGE_CONNECTIONS`, asserted in `entry`'s pool-size test). No deadline, pool
bound or `synchronous_commit` setting changes.

Before the amendment, `STO-7` called this check "the read-only flush-position check" and
`ADR-0045` said "The check is a read, not a write". The specification amendment that allows the
message was accepted on 2026-12-22 and landed as `douglaz/provisiond#100` at
`a0df897f4454f7357db58b19116d7177c866f6ee`, the pin when this was recorded. It amends
`STO-7`, `STO-55` and `ADR-0045` so the check may write one non-transactional, non-evidence WAL
message on a separate, budgeted connection, makes that connection the new-connection rule's one
exception, with the limits above, and counts it in `STO-55`'s budget and the engine's fit check
(`05-persistence.md` lines 226 and 236, `ADR-0045` line 111). At the pin `CNF-389`'s arm that holds the message connection after its claim releases the hold
before the connection's own deadline, since `STO-7` closes the connection there; its expired
arm holds the connection past that deadline both before and after the claim, and its
diagnostics arm stalls the output on each of the message connection's diagnostics, whichever
thread writes it. `STO-7` and `ADR-0045` add that a dispatched message is never sent when that
deadline closes the connection first.

The corrections case `partial_record` places the primary's flush position on a page
boundary inside a logical message whose tail is unflushed, waits until the walsender has
sent the boundary and the standby reports the end of the previous record, then checks out a
write session. It asserts that admission sampled the boundary as its target and first saw
the standby short of it, so the fault occurred, and then that the checkout succeeded.

On Rust 1.97.1 and PostgreSQL 18.7,
`python3 tests/postgres/harness.py --phase corrections --case partial_record --jobs 1 --seed 20261124`
exited 1 on the prior check: target `0/3056000`, insert position `0/3056040`, sent
`0/3056000`, standby flush and replay `0/3055FE8`, and `tx_begin` refused after 252 ms with
`whole pool checkout deadline (waiting/create/admission): deadline has elapsed`. With the
message it exited 0 twice, the checkout succeeding in 65 ms and 79 ms; after the first, the
insert, flush, sent, standby flush and replay positions were all `0/30560B8`. An earlier run
with the message, at one-minute load 20.7, exited 1: one observation, then the message call
was still running when the 250 ms checkout deadline closed the session. Its WAL had been
inserted but the primary's flush position had not moved when sampled, so the time went to
the flush itself; that run kept no statement timings to show more.

Those runs wrote the message on the checked session, so polling stopped while the primary
flushed it. The corrections case `message_ack` pauses the standby's WAL receiver, flushes one
message on the primary so the target is ahead of the standby, and checks out a write session
from a test build that then held the check's message for 500 ms, longer than the 250 ms checkout
bound. When the first observation is short it resumes the receiver, and it asserts that the
fault occurred (first observation below the target, message started) and that the checkout
succeeded. With the message on the checked session,
`python3 tests/postgres/harness.py --phase corrections --case message_ack --jobs 1 --seed 20261124`
exited 1: target `0/3055660`, first observation `0/3055628`, and `tx_begin` refused after
252 ms with the same deadline error. With the message on its own connection the whole
corrections phase (`--phase corrections`) exited 0: `message_ack` admitted in 100 ms on an
acknowledgement observed while the message was still held, and `partial_record` in 151 ms.

The separate connection costs time in the cut case: in these debug test builds its connection
and authentication took 37 to 63 ms. Before the writer moved to a blocking-pool thread, the
checked session made no observation while that authentication ran, and three of seven
`partial_record` runs at one-minute loads of 20 to 36 were refused, one after a 134 ms
creation of the checked connection itself. On the blocking-pool thread polling continued about every 22 ms during
the connection, and three of three runs passed in 85, 112 and 126 ms.

The corrections case `check_message` runs seven arms. `partial_record` and `deposit_cut`
place a cut record before the admission check and before a deposit read's check, the read
reusing an admitted session so its own check meets the cut. Each asserts, through the
harness proxy, that there was one message connection and it sent exactly one statement, the
message; through
`pg_walinspect`, that the `provisiond` message record has transaction ID 0 and that no
`Transaction` record lies between the start of the cut record and the flush position after
the check; and that no `provisiond-check-message` backend remains. The proxy knows a message
connection by the application name in its startup packet (`session_identified`), not by what
it sends, so a message connection that sent anything else is seen. `message_ack` uses ordinary
lag with a fully flushed target, has the proxy hold the message before it reaches the server,
resumes the receiver only once the message is held, releases it after the checkout and at
least 300 ms after the hold began, and asserts that the connection was admitted, on a later
designated walsender observation at or beyond the target, before the message finished, and
that its message connection sent only the message. The proxy's gate for it matches only a
connection whose startup packet names `provisiond-check-message`, and only the exact message,
so another statement that carries the message's text cannot take the hold; the arm asserts
that the gate held the one message connection and that the proxy passed its message to the
server only after the checkout had returned. With the earlier substring gate, a synthetic
decoy connection sending the message text in a comment took the hold and the message
connection's message passed at once, before admission (a demonstration never committed). The arm used to hold the message with a
test-build statement that reported itself and slept before the message; that statement is
gone, so every arm's message connection sends only the message. `message_paused` pauses the receiver before a deposit read and asserts
that the read's check sent its message and finished it, and was still discarded without
exposing the destination. Against the store before this change, the same tests failed
`partial_record` at the statement assertion (the message connection sent
`SET statement_timeout=1000; SET default_transaction_read_only=on; SELECT
pg_catalog.pg_logical_emit_message(...)`) and `message_ack` at "checkout ended before the
message was held", the checkout refused at the whole pool checkout deadline. With it,
`python3 tests/postgres/harness.py --phase corrections --case check_message --jobs 1 --seed 20261124`
exited 0: the admission checkout passed in 86 ms and the held-message checkout in 80 ms.

The cut arms also assert that the check passed on a later observation of the designated
synchronous walsender at or beyond the original target, never on the first, short one. A
failed check traces `check_failed` with its kind, session, elapsed time and whether its bound
expired, and `message_paused` asserts from it that the first attempt was refused by its own
check at the 3 s check bound, after its message finished, and that every message connection
in the arm sent only the message. Two demonstration faults, never committed, show what the
earlier assertions missed: an admission check that passed 150 ms after its message without
observing again let `partial_record` pass the earlier assertions and fail the later-observation
one, and a deposit-read check that failed with an unrelated error 300 ms after its message let
`message_paused` pass the earlier assertions and fail at `deadline: false`, 302 ms.

The fifth arm, `message_cancelled`, uses a test build that holds the writer for 500 ms after it
connects and before it decides whether to send. It pauses the receiver, starts a checkout, and
resumes the receiver once the writer reports the hold, so the check passes while the writer is
held. It asserts that the checkout succeeded, that the writer then finished without sending
(`sent: false`; the trace field is now `dispatched`), that no message statement reached the harness proxy and no `provisiond`
message reached the WAL, and that no message backend remains. With the same hold placed in
the earlier writer's gap between its test for the check's end and its dispatch, the arm
exited 1: the writer sent the message after admission (`sent: true`, 560 ms). With the lock,
`--case check_message` exited 0 with all five arms; the paused arm's check failed at 3001 ms.

That hold came before the writer reads the check's end. The sixth arm, `message_decided`, uses
a second test-build hold that blocks the writer's thread for 500 ms after it has claimed the
message and before it queues it, and the build then traces `check_message_queued`. The arm lets
the check pass during the hold. It asserts that the checkout returned within its bound, whether
it passed or was refused: the store probe's `elapsed_ms` for `tx_begin` is at most 250 ms plus
50 ms for the timer and the session's close or `BEGIN` after it. It asserts that the claimed
message was dispatched and that its connection sent only the message, and, when the checkout
passed, that a passing observation came after the hold began and that the connection was
admitted before the message was queued. When it was refused, the refusal counts only as the
checkout reaching its bound during the hold, as `CNF-389` requires: the error is the checkout
deadline's own ("pool checkout refused before BEGIN: whole pool checkout deadline
(waiting/create/admission): deadline has elapsed"), `elapsed_ms` is at least 250, and the
probe's result, which the store probe stamps with `at_ns` on the store's clock when the command
ends (`store::test_at_ns`), falls after the hold began and before the message was queued
(`decided_in_hold`). Before this any refusal within the bound passed: unit tests with an
unrelated `driver failed` at 250 ms and a deadline refusal at 249 ms, both stamped inside the
hold, and with deadline refusals stamped before the hold or after the queueing, were all
accepted. Each of the first two violates only one rule, and removing either the error rule or the
time rule alone makes its own test fail (`AssertionError not raised`). The writer stamps its hold before it hands the event
over, so a refusal at the checkout bound can be printed before a hold that happened earlier:
the arm keeps a refusal printed first (`held`), still fails on a pass printed first, then waits
for the hold and the finished message and asserts by `at_ns` that the hold came after the writer
started and before it queued the message (`hold_before_queue`). Before this, `held` failed on
the refusal (`test_event_order.py`). An earlier writer queued the message under a mutex that
the check's end also took, so a writer descheduled while holding it kept the checkout from
yielding to its timeout: under this hold the arm exited 1 with `tx_begin` passing after 602 ms.
With the atomic claim, `--case check_message` exited 0 with all six arms, `message_decided`
admitted in 78 ms, and the writer queued after the admission. Two other runs of it, at one-minute loads of 24 to 28 with high I/O pressure, were
refused in `partial_record` because the primary took 798 ms and 251 ms to answer the flushed
message (pvr-erey). To tell the next such refusal apart, `check_target` and each
`check_observation` carry `elapsed_ms` since the check began, each observation its statement's
`statement_ms`, and `check_message_finished` its `dispatched_ms` and `reply_ms`, the time from
dispatch to the server's reply, which includes the primary's flush of the message. The cut arms
keep these timings in their evidence and in a refused checkout's failure. Two later runs at
one-minute load about 30 and 10-second full I/O pressure of 2.6% and 2.8% were refused in
`partial_record` at 256 and 252 ms: in one the checked session's own connection took 141 ms of
the bound, and in the other the standby still reported the last whole record 50 ms after the
message's 69 ms flushed reply (pvr-erey). A run started under 1% full I/O pressure passed every
arm, `partial_record` in 89 ms and `message_decided` in 117 ms. After the deadline claim and the
trace hand-off, a run under 0.5% full I/O pressure passed every arm, `partial_record` in 116 ms
and `message_decided` in 107 ms. With the trace writer thread, the deadline guard and the
`at_ns` ordering, a run passed every arm, `partial_record` in 81 ms, `message_ack` in 90 ms and
`message_decided` admitted in 75 ms. With the socket's deadline checks, the store writers'
flush, the failed append, `at_ns` on every check event and the early refusal kept, a run at 33%
full I/O pressure passed every arm, `partial_record` in 94 ms, `message_ack` in 82 ms and
`message_decided` admitted in 103 ms, so the early refusal did not occur in it. A store writer
registered with its process lives until the process stops (pvr-bvfy). With the store writers
kept registered after a failed stop, one deadline for the stop, the refusal required to be the
checkout deadline's own inside the hold, and every stall test required to stall, a run at 20%
full I/O pressure passed every arm, `partial_record` in 112 ms, `message_ack` in 86 ms and
`message_decided` admitted in 82 ms, so the refusal branch did not occur in it either. A
throwaway unit test, run once and not kept, showed that a store's `begin` refused at its
250 ms checkout bound by a server that never answers reports exactly the error
`decided_in_hold` requires. With the failed-stop test gated, the refusal rules tested one at a
time and the seventh arm, a run under 1% full I/O pressure passed every arm, `partial_record` in
99 ms, `message_ack` in 90 ms, `message_decided` admitted in 88 ms and `message_stalled_trace`
in 105 ms.

The fixture's own standby flush wait (`Harness.wait_for_standby_flush`) follows the same rule
under one 20 s deadline. Each statement runs under `harness.within`, which takes that absolute
deadline and treats it as the store treats the check's end, as a decision point. The worker
decides to write the statement to psql's standard input under a lock, only before the deadline
and while the wait still waits; the wait marks itself gone under the same lock at the deadline.
The lock is held only to decide, never across a launch, a write or a wait, so a write decided in
time can happen after the deadline but never holds the wait, and whatever is decided after it is
never sent. A result that arrives at or after the deadline is discarded. No worker starts once
no time is left, checked immediately before its start, since building the worker takes time
too; starting one is scheduler latency, and the wait joins it only for the time left
after that. At the deadline the wait kills the child if the worker has registered it; a worker
whose launch returns later kills its child itself without the statement, and reaps it.
`Harness.cleanup` joins the workers under one 5 s bound (`reap`), records any still launching
(`statement_workers_unreaped`, which fails the cleanup) and stops the servers anyway. Against
the earlier `within`, unit tests of the real one failed: a write paused after its decision held
the wait 0.70 s past the deadline, a worker started with no time left, and teardown with a launch
stuck past its deadline blocked 9.8 s before stopping anything. A later test slows the worker's
construction past the deadline; against the `within` that checked the clock only before building
the worker, the worker was still started.

The core case `generation` starts the engine with 15 workers, whose pools (15 workers, one
read and two periodic checkouts) with the lock, observer and startup advance fill all 21
ordinary fixture slots. Before the message connection was counted, that engine ran past its
fit check; now it is refused, and `--phase core --case generation` exited 0.

### D-120. Fixture starts are single attempts

This withdraws D-68's repeated fixture deployment attempts and the fixture catch-up waits
that worked around the same refusal. D-119 removes the startup checkout refusal's cause in
the product, so a fixture that repeated a refused start, or wrote a standby snapshot and
waited for its flush report before a component started, would now hide a regression of
[STO-7](https://github.com/douglaz/provisiond/blob/a0df897f4454f7357db58b19116d7177c866f6ee/05-persistence.md#L215)
rather than tolerate a known defect.

`Workflow.launch_api` and `Workflow.start_engine` start the component once. If it exits
before readiness, the fixture records the failed process, its exit status and both stream
hashes, re-reserves the listener ports, and fails the case with the component's error. The
catch-up waits before the W4 read-deadline successor, the W5 settlement successor, defect
control enrolment and every W7 recovery establishment are removed; those components'
connection checks complete a cut record themselves. The shared fixture helper
`wait_for_standby_flush` follows the same rule as `Session::check`: when its first
observation falls short of the target it flushes one WAL message, then waits for the
original target without changing its bound. No product bound or assertion changes.

`python3 -m unittest discover -s tests/postgres -p test_startup_failure.py` fails
`test_checkout_refusal_is_not_repeated` against the previous fixture, whose API and engine
helpers each started the component a second time after a checkout refusal, and passes with
single attempts.

### D-121. Metering and runway arithmetic run in the compiled Lean guard

The rounding-credit step of
[LDG-38](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L686)
and the runway derivation of
[LDG-33](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L371),
with OPS-41's abort date, are evaluated by the specification's own Lean definitions,
`Provisiond.Meter` and `Provisiond.Runway`, compiled into the service. They replace the same
arithmetic written in SQL. The specification formalizes both; it does not say how an
implementation evaluates them, so this is an implementation choice.

**Boundary.** `lean/Provisiond` holds the specification's sources unchanged. `lean/sources.sha256`
pins them, and the build and `tools/check.sh` verify the hashes. The workspace crate
`provisiond-guard-ffi` exchanges length-checked byte frames with the exported `GuardFfi` entry
point and holds all `unsafe` code; the `provisiond` crate keeps `unsafe_code = "forbid"`. One
dedicated thread starts the Lean runtime and makes every call. Async callers never wait for it on a
Tokio worker, the first call included.

**Failure.** A malformed, out-of-range or oversized frame is an error, and the caller's transaction
rolls back. `LEAN_ABORT_ON_PANIC=1` is required at start, so a Lean panic ends the process instead
of returning a default value. PostgreSQL still supplies the transaction time and holds the LDG-35
serialization and every row; only the arithmetic moved.

**Range.** The guard takes every valid input PostgreSQL can hold:
- A frame is at most 1 MiB. One `numeric` magnitude needs at most 61,233 bytes, so every storable
  whole-number rounding credit fits. `numeric` keeps the scale it was stored with, so `1.00/2.00` is
  read as `1/2`; a component with a nonzero fraction is refused.
- The result of a step has no such guarantee. Its reduced denominator can be wider than either input
  and pass the 131,072 digits `numeric` stores before the point: a credit of `1/(10^131072 - 2)` and
  an increment of 2/3 satoshi leave `1/(10^131072 - 2) + 1/3`, whose denominator has 131,073 digits.
  The guard returns it exactly, PostgreSQL refuses the write, and the exit's transaction rolls back.
- Customer rates cross as exact fractions of arbitrary-precision integers. Reducing a `bigint` rate
  with the price, margin and haircut can pass `bigint`: 8,999,999,999,999,999,999/1 at one cent an
  hour plus 10% is 98,999,999,999,999,999,989/36,000 satoshis per second. The exit meter keeps it
  whole. The rate stored on a machine for its runway is still a pair of `bigint`s.
- Instants are read and written in `timestamptz`'s binary form, exact microseconds from 2000, and
  cross counted from the earlier of now and the mark because the Lean definitions use natural
  numbers. BC dates, dates before 1970 and dates to the end of year 294276 are exact. A runway past
  that end is refused. SQL's `extract(epoch FROM ...)` is not used: PostgreSQL 18.6 returns
  294277-01-01 for the last microsecond of 294276.
- A computed debit has no monetary bound. LDG-31's clamp debits what is reserved and records the
  exact excess, so `operator_deficiencies.clamped_sats` is `numeric` from schema 16. The exit meter
  reads the customer rate alone, because sizing a reservation at the same rate can leave the wire
  range.

**Deployment.** The binaries load `libleanshared.so` from its Nix store path.
[Release step 1](release.md) keeps garbage-collection roots for the exact runtime of the active and
rollback releases.

Differential tests in `crates/provisiond-guard-ffi/tests/parity.rs` compare the guard with an
independent arbitrary-precision reference; `safety.rs` and `cold_start.rs` cover refusals, panics,
concurrency and the cold start. `w6_meter_edges` covers the clamp beyond `bigint` and the timestamp
range in PostgreSQL.

### D-122. Stored verdicts and cut-off evidence

The restart clauses at `8f897bb` specify the two stored verdicts that D-116 could
not include. OPS-15 reads both in the existing generation-checked summary
transaction. Each empty entry is the string `none`.

**LDG-72.** Migration 3 already gives each machine a default-false quarantine and
an offline audit that sets it. The exit meter reads it before posting. An
exhaustion attempt that needs the OPS-41 funding test now defers under the
machine lock while quarantine lasts. A caller delete can still close the
commitment and record the stop. The prototype has no periodic usage meter,
independent exhaustion sweep or billable attachment table. It implements only
the machine quarantine arm of CNF-236 and CNF-388.

**LDG-20, LDG-40 and LDG-75.** This changes D-114. Migration 2 seeded the
singleton with `false`. Migration 17 sets the same column default without changing
the stored value. With stated holdings the engine uses the same snapshot
for the shortfall alarm and the verdict. A shortfall sets the halt even with
missing rates. A passing subtotal leaves it untouched. Only a complete pass
clears it. Without stated holdings there is no check. The API reads the
singleton on mint, deposit read, invoice cancellation and create admission.
The on-chain rail cannot be halted and incoming credits can increase the float.

*Replaced by D-124.* The forward stress cost is zero if there is no balance to spend, live machine,
unsettled create, retained pay-first exposure, open commitment or reported unrecorded resource. In that
case every incurred payable still needs valuation at the current conversion,
including cost finalization after outages. Otherwise this prototype lacks
the cost and asset timing inputs for a full stress calculation (pvr-6x0m).
In particular a funded deployment can stay halted after the alarm clears.
The simulator run establishes clearance only in the zero forward exposure case.

**OPS-21, OPS-13, PRV-5 and WIR-9a (pvr-auvc).** The conflict table gives
minimum keys. The specific cut-off paragraph at WIR-9a lines 241–249 also
requires the WIR-10a kind in `attempted` on entry to `needs_reconciliation`.
The driver records acceptance synchronously at the operation's own successful
status line. A key upload can supply a registration identifier but cannot
establish order acceptance. The error includes `order` only after the driver
has read the reply. It carries the simulator's acceptance and external ID or
the pay-first driver's acceptance, VM and subscription IDs. A stop after
execution returned still records the returned outcome. The dispatchers support
create and delete. A stored power marker can exercise the classifier only.
There is no driver for power, reverse DNS, attachment release, install or
rescue inventory.

[PostgreSQL and simulator evidence](../evidence/m16b.md) records the commands,
versions and tested boundaries.

### D-123. Native usage costs keep their exact partition

[LDG-31](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L280)
partitions a single increment's native cost in proportion to the satoshi debit actually covered.
At a small conversion rate the native cost can exceed `bigint` while the satoshi debit fits the
reservation. Migration 18 widens the internal native amounts in `ledger_entries` and
`operator_deficiencies` to whole `numeric` values. It retains existing amounts, cost attribution
and billing-view grants. The exit converts the guard's full computed debit to PostgreSQL `numeric`
and uses integer division to compute the covered native share before recording the remainder in
the same transaction. The billing read takes the exact retained cost as input and applies its
existing WIR-1a limits to the response.

`w6_meter_edges` exercises a four-hour increment at a single rate. An exact native cost of
12 × 10¹⁸ minor units and a computed debit of 12 × 10⁹ satoshis leave 11 × 10¹⁸ minor units
and 11 × 10⁹ satoshis in the deficiency when the reservation has 10⁹ satoshis left.
On PostgreSQL 18.6, Rust 1.97.1 and Lean 4.30.0,
`python3 tests/postgres/harness.py --phase w6 --case w6_meter_edges --jobs 1` exited 1
at the old integral conversion and 0 with the exact partition. The `core` phase's `migrations`
case and `bash tools/check.sh` also exited 0.

[Maintenance evidence](../evidence/m16-maintenance.md) records the reached failure,
the corrected native-cost run and the migration case.

### D-124. Allowed repeats and the forward stress term

**OPS-12, ADR-0059 and CNF-32.** The pinned
[OPS-12](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/03-operation-lifecycle.md#L349)
lets the system repeat two requests after a lost reply. The mutation paths were read against that
closed list:

| Request | After a lost reply |
|---|---|
| Cancel an unsettled Lightning invoice | The flag stays unset, so the next funding pass, or the next API process, names the same invoice again. Allowed. |
| Delete a temporary key in the account sweep | Not repeated in that pass. The next complete pass lists the account again and may name the same store-bound registration identifier. Allowed. An account that names keys only by fingerprint gets no sweep deletion. |
| Delete the create's own key after a known rejection | One request, which may name a fingerprint. Only the sweep can repeat it, by registration identifier. |
| Order, key registration, pay-first invoice request, renewal change, machine delete | One request. The operation waits in `needs_reconciliation`, and a restart reads only. |

The code already matched the list, so this closes `pvr-a6ct` without a change of behaviour. The new
journey counts requests as they arrive at the fixtures, by kind and identifier. Counted under the
earlier rule, the repeated cancellation is a violation. CNF-32 also names an attachment release and
a power call. This prototype can send neither, so the item stays partial.

**LDG-76, OVR-19, ADR-0060 and CNF-311.** This replaces D-122's rule that only an empty deployment
can clear a halt. `payables::coverage` adds
[LDG-76](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L2350)'s
term for each account whose descriptor holds `bitcoin_direct: true`, from the same snapshot as the
payables. Amounts are checked 128-bit integers, rounded up once per part. An overflow makes the
check incomplete and requires more than any held amount.

The specification leaves these open. Each takes the reading that asks for more cover or keeps the
check incomplete:

- A currency that a stored listing, a machine or an unsettled create names must be valued, even if
  no customer balance can reach it now.
- A retired pay-first order whose invoice can still be paid, and a provider machine that no row
  records, keep the check incomplete, as they did under D-122.
- A margin or haircut that a record does not state counts as zero and keeps the check incomplete.
  A setup fee that cannot be read counts as a fee.
- An open commitment that names no machine or create keeps the check incomplete.

The check runs when it did before: in each reconciliation alarm pass with stated holdings.

**Lean comparison.** `ldg76_stress_mirrors_the_lean_model` holds 16 rows computed on Lean 4.30.0 by
the pinned text of `ceilDiv`, `stressNum`, `stressDen`, `payableStress` and `balanceStress` in
`tools/formal/Provisiond/Payables.lean`. They include a zero and a negative payable, BTC prices, a
zero margin for a setup fee, an amount at the wire's integer limit and LDG-76's worked example.

**Runs.** PostgreSQL 18.6, Rust 1.97.1. On `76d1e20`, before the term existed, each of the three
journeys, run as `python3 -m unittest -v test_solvency_journey.SolvencyJourneyTests.<name>` with
`PYTHONPATH=tests/postgres`, exited 1 at its coverage figure: 1,200,000 where 1,253,885 is needed,
or 160 where 189 is needed. With the term, the same three commands exited 0. The
[evidence record](../evidence/repeats-and-stress.md) lists the witness of each clause.

On `f59482c`:

| Command | Exit | Result |
|---|---|---|
| `bash tools/check.sh`, `bash tools/warm.sh` | 0 | pass |
| `bash tools/blocking.sh` | 1, then 0 | The smoke journey did not start the first time: its preflight waits for a one-minute load of 24 or less. The repeat passed. |
| `bash tools/iteration.sh --jobs 3` | 1 | `check.sh` and the iteration phase passed. One of 192 unit and journey tests, `test_kill_after_the_order`, stopped at the 250 ms checkout bound during engine startup. The repeated discovery command exited 0. |
| `bash tools/postgres.sh --jobs 1` | 1 | 11 of 12 phases passed. W6 stopped in `w6_credential_stop`, which allows 20 s for two more passes of an account; each took 8 to 10 s beside the iteration suite. The W6 phase alone then exited 0. |

Neither failed case states holdings, so neither computes coverage. The evidence compiler then removed
`PROVISIOND_LEAN_TOOLCHAIN` before each scenario, which stopped a rebuild. The recording supplied
the shell's own value through a Cargo `[env]` table outside the repository. The compiler now keeps
that variable (`pvr-jo0w`).

### D-125. Margins, haircuts and unreadable offers in the forward stress term

**LDG-76, LDG-24, LDG-40 and D-109.** This corrects three inputs of D-124's term. In the first two
cases the requirement was too low while the check said it was complete, so a halt could clear too
early. In the third the check did not run.

| Input | Before | Now |
|---|---|---|
| Margin of an existing machine or an unsettled create | Only the accepted margin counted. The margin is configuration ([LDG-24](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L2019)), and `Transaction::exit_increment` meters at the account's current one. A margin lowered after the sale was missed once the listing no longer named the currency. | The lower of the accepted and the account's current margin. |
| Haircut of a pay-first account | The current rate's haircut was taken as cover. D-109 sells these offers at their own conversion, which has none. | Zero for that account. |
| A stored offer without a readable currency | The facts could not be read, the alarm pass failed, and no shortfall could start a halt. | The offer is skipped and the check is incomplete. The rest is still valued ([LDG-40](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L1368)). |

[LDG-76](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L2350) does not say which of a machine's two margins is "in
force", nor what the haircut in force is for an account that never applies one. Both readings above
ask for more cover.

The unit tests `ldg76_a_lowered_margin_is_in_force_for_existing_machines_and_creates`,
`ldg76_a_pay_first_account_has_no_haircut_to_cover_its_cost` and
`ldg76_an_offer_without_a_currency_is_incomplete_and_still_checked` exited 101 on `9d786fe`: the first
two at the figures and the third at the read error. They pass now. The funded-halt journey
repeats each case through PostgreSQL and the billing read.

**Runs.** PostgreSQL 18.6, Rust 1.97.1. On `46e6557`:

| Command | Exit | Result |
|---|---|---|
| `bash tools/check.sh`, `bash tools/warm.sh`, `bash tools/blocking.sh` | 0 | pass |
| `python3 -B -m unittest discover -s tools -p test_evidence_compiler.py` | 0 | 127 tests passed |
| `bash tools/postgres.sh --jobs 1` | 0 | all 12 phases passed |
| `bash tools/iteration.sh --jobs 3` | 1 | `check.sh` and the iteration phase passed. One of 192 unit and journey tests, `test_orders_disabled_while_queued`, read an empty offer list. The run crossed midnight UTC, and `pricing::sellable_at` stops selling a stored pay-first offer then until the listing refreshes (`pvr-6m65`, open). The repeated discovery command exited 0. |

The 34 recorded scenarios were repeated on the same commit. The
[evidence record](../evidence/repeats-and-stress.md) names the manifest.

### D-126. The periodic meter

**OVR-17/19, LDG-31/35/37/38/64/72/75, STO-37/45/55, CNF-299.** Before this a machine paid its first
unit at creation and the rest when it left. Now the engine charges it while it exists.

- **Owner and cadence.** The rules are in `ledger::meter`. The pass (`Engine::meter_machines`) runs
  in the engine process on its own write checkout, beside the other periodic passes. The cadence is
  the account's stated `meter_seconds`, the number the wind-down already reserves for
  ([PRV-13b](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/02-provider-contract.md#L537)). A second setting could disagree with it.
- **Source and billable states.** Elapsed time comes from the stored machine record, since no supported
  provider has a usage API. Every machine not recorded gone is billable, in whatever state the
  provider reports it, because the provider bills it until then. A scheduled cancellation is charged
  to its effective date at most.
- **Connections.** That checkout makes the engine's budget ten ordinary connections, eleven at startup.
  With the API's eight, a running stack uses nineteen of the local profile's twenty-one, which leaves
  two for the operator.
- **What is due.** A machine is due when its mark is one cadence old, or at the end of a scheduled
  cancellation. The mark is the latest `high_water_mark` of the machine. A powered-off machine
  stays due. Nothing about the schedule is kept in memory.
- **Transaction and lock order.** One transaction for each machine: the generation fence, then the
  tenant's advisory lock ([LDG-35](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L456)), then rows. No provider call. One
  tenant's lock or one bad meter delays no other charge beyond that machine.
- **No second charge.** The tick and the exit call one function, `Transaction::meter_increment`,
  which replaces `exit_increment`. State, stop boundary and mark are read again under the lock, and
  the debit, the commitment and the mark commit together. A tick that waited behind an exit finds
  the meter stopped. A span that ends at or before the mark writes nothing.
  [D-132](#d-132-a-charge-never-passes-an-unwritten-reading) adds the reading that is not written yet.
- **Restart.** The next pass reads the stored marks, so it neither repeats nor skips a second.
- **Lateness.** The meter is late when now is more than one cadence past the due instant
  (`provisiond.meter_lateness`). It opens one `meter_late` episode for each provider account. The
  pass opens it in the transaction that reads the schedule, before it catches up, so a short lag is
  not missed. An engine that was down longer than that alarms when it starts.
- **No rate.** The mark moves and the customer pays nothing. One `rate_outage` row covers the span
  and stays open until the rate returns or the machine stops
  ([LDG-64](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L1583)). LDG-64 has the accepting write close the row. No rate
  source exists yet, so the next tick closes it, at the instant the rate was accepted.
- **Provider cost.** The debit does not depend on the cadence, but the recorded native cost would:
  each entry rounded it up. `meter_totals.native_carry` keeps the fraction, as LDG-38 keeps the
  satoshi credit. An increment too short to debit leaves its cost there.
- **Quarantine.** Posting checks only the credit it is about to spend. An impossible one stops that
  machine's charges and alarms (LDG-72). The full audits stay off the posting path.

**Limit.** The stored `runway_until` moves at attachment, at a funded abort, at a keep and at an
extension. [D-130](#d-130-the-rate-window-and-time-without-a-rate) adds the re-derivation interval of PRV-13e.

### D-127. The end of a runway

**LDG-13/14/16/65, OPS-39/41, STO-54, CNF-100.** This supersedes the part of D-46 that stopped the
engine when a cancellation met no rate. [D-130](#d-130-the-rate-window-and-time-without-a-rate) adds `OPS-41`
step 5, the outage bound.

- **The sweep** runs after each resolve pass. The view `provisiond.exhausted_machines` holds the test:
  the stored `runway_until` is now or earlier and the currency has a rate. It skips a machine whose
  meter stopped or is quarantined, one with an effective cancellation date, one with an open delete
  episode, and every machine during a restore's grace. It takes the tenant's lock, reads the view
  again and opens one episode through the existing cleanup path. It never calls a provider.
- **No rate.** The worker puts the attempt back in the queue for a second. It writes no fence. D-46
  stopped the whole engine there, which the sweep would now make an ordinary event (`pvr-xtw`).
- **No date.** A machine attached while its currency had no rate stores none, so its date would never
  pass and nothing would end it. The sweep derives the date once a rate exists.
- **Quarantine.** A machine whose meter is quarantined is not ended for funds: its mark cannot say how
  much is left ([LDG-72](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L1103)). The alarm asks for a person.

### D-128. Extend-runway

**LDG-62, API-7, WIR-24, CNF-260, CNF-307, CNF-312.** This supersedes D-44, which kept the route out
of an earlier milestone. A tenant can now keep a late-attached machine by funding it (`OPS-36`).

- **Order against a cancellation.** The extension and the worker's fence both hold the tenant's lock
  and write the machine row. A fence already there refuses the extension. A reservation already grown
  is what the worker reads.
- **Price.** The added seconds at the current rate, rounded up, from the account's stored descriptor,
  which also prices the wind-down. Opening a reservation adds the wind-down.
- **Refusals the requirement leaves open.** A pay-first machine ends on a paid date
  ([PRV-51](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/02-provider-contract.md#L275)), so extending it is `unsupported`. A machine whose meter
  stopped or is quarantined is `conflict` with reason `state`: its date could not be derived, and the
  balance would be reserved for nothing.
- **Second reservations.** The unique index `commitment_machine_open` refuses the second open one
  whichever path writes it.

### D-129. Test builds optimize the login key derivation

**STO-55, D-119.** Every new database connection derives a key for the SCRAM login: 4096 rounds of
SHA-256. In an unoptimized build that is 41 to 45 ms of processor time a connection, and 0.8 to
1.0 ms in a release build. A checkout that opens its connection pays it inside the 250 ms bound, and
several components open connections at once when an engine starts.

- **What was seen.** In one refused engine startup of a W6 run, 200 of the 250 ms passed between the
  start of the connection and the server's confirmation of the session. No connection check had begun.
- **Decision.** The `dev` profile builds `postgres-protocol` and `sha2` at `opt-level = 3`. The
  derivation then takes 0.7 to 0.8 ms. `postgres-protocol` alone gave 18 to 44 ms.
- **What does not change.** The 250 ms bound, the checks, the crates' versions and source, and
  release builds. The profile also covers `cargo build` in the quick start of the README.
- **What remains.** A primary that takes longer than the bound to flush its log still refuses the
  checkout (D-119). That is the disk, and the specified refusal. `pvr-erey` stays open for it.

Measured with Rust 1.97.1 on a loaded machine, by timing `ScramSha256::update` of `postgres-protocol`
against a fixed server message.

### D-130. The rate window, and time without a rate

**LDG-58/59/60/61/64/65, STO-37/49, OPS-41, PRV-13e, WIR-11.** This ends the
fixture-fed rate, the part of D-46 that stayed `not run` (`OPS-41` step 5) and the limit stated in
D-126 (`pvr-maqz`). No exchange-rate source is built or named: the only source is the simulator, in
test builds. A build with no source has no rate and sells nothing.

- **Where the row lives.** Migration 0020 renames `fixture_rate_history` to `rate_observations`, so every
  retained row stays, and drops `provisiond.rates` with its triggers. The observation's own price is
  now a column beside the window's verdict. The application may insert and delete rows, never update
  one: a stamp cannot be rewritten. Tests that set a rate do it through a table the harness installs.
- **Who runs the pass.** One loop in the engine. It reads the sources without a database connection,
  then runs one transaction for each currency on the reconciliation checkout, so the connection
  budget is unchanged. The next pass is one cadence after the newest `observed_at`, also after a restart.
- **The accepting write.** It takes the currency's advisory lock, sets `accepted_at` to the later of the
  clock and the previous row's, takes the next `acceptance_order` and stamps the verdict. A tie or a
  clock that steps back is therefore ordered by `acceptance_order`. `observed_at` and the stamped bound
  follow [D-139](#d-139-ages-of-a-price-and-of-the-solvency-check-and-the-start-of-every-outage).
- **Closing outages.** If the new row gives a rate, the same transaction locks the currency's open
  `rate_outage` rows in id order, then reads the marks in a later statement and closes each row at
  the later of `accepted_at` and the mark, or at a scheduled end. A meter tick locks its machine's
  open row before it moves the mark, so the two are ordered. Both write only where `absorbed_until`
  is null. The tick steps over time a closed row covers, so it opens no second row. The accepting
  write takes no tenant lock and no tenant path takes the currency lock: neither waits in a circle.
- **Start and bound.** `rate_outage_start` replays the stamped rows. The meter, the worker, the sweep
  and the machine view all use it. The deadline is that start plus `max_rate_outage_seconds`,
  computed when read. The engine refuses to start if two accounts state different values.
- **Long histories.** A statement has half a second, and a page of machines or a sweep asks for the
  start once a machine. The replay therefore walks back from the newest row, by index, and stops at the
  answer. Judging every row took 1.5 seconds for one machine on one day of passes a minute apart.
- **The worker at the bound.** It writes its machine's open row without changing it, then reads the
  rate again. A rate sends it back to the funding test. It never opens a row.
- **Restore grace.** The sweep that cancels at the bound is frozen like the exhaustion sweep. The
  worker reads the grace before anything else, as before. No accepting write reads or changes it. An
  attempt that waits in the grace asks again after one second, like one that waits for a rate. It asked
  every 50 ms, and a few waiting attempts could keep every worker from a later cancellation.
- **Order of claims (SEC-31, OPS-24).** The workers claim the operation that has been ready longest, by
  `available_at`, and no longer the oldest. By age, the cancellations that wait out an outage came
  first each second and could keep every later operation of every tenant waiting for days. The core
  case `claims` shows the turns; it failed on the old order.
- **Pruning.** After a pass, in its own transaction. The oldest edge still needed is the earliest of
  now, each live machine's mark, each open row's start and step (3) of each open restore. Kept are
  the last row that yielded a rate at or before that edge, every row accepted since or observed
  later, and every row inside the window. With no such row, nothing is deleted.
- **Re-derivation.** The engine derives a date again when it is half the stated interval old, so it is
  never older than the interval. One machine per transaction, under its tenant's lock.
- **Readings taken where the text was open** are now rules: an outage with no start in history
  (D-139 replaces the reading that it has no deadline), and the pay-first machine that the bound does not
  reach.

### D-131. The credential boundary in the code

`OVR-9`, `OVR-10a`, `OVR-10b`, `OVR-17`, `CNF-71`–`CNF-73`, `CNF-251`. Until now the compiler refused
none of the forbidden module edges, apart from building a transaction outside `store`.

- **One package, one split.** A private module is closed to its siblings, so the drivers move under
  `engine`. Privacy cannot stop `engine` from naming `api`: the two are siblings in one crate. That
  clause ("`engine` MUST NOT depend on `api`") is the only one that needs a crate. `src/api/` is
  therefore compiled into the `api` program alone, and the library has no such module. Customer
  credentials (`auth`) and the payment rail live there, so `engine` cannot name them either.
- **Modules and allowed edges.** *core* (`address`, `alarm`, `environment`, `local`, `pricing`,
  `wire`) names only core: no HTTP, no database. `terms` is a layer of its own since
  [D-150](#d-150-the-terms-of-a-provider-leave-core). `http` and `store` each name core. `entry`, which
  opens a program's store, names core and `store`. `ledger` names core and `store`.
  `engine::provider` names core, `http` and `store`. `engine` names core, `store`, `entry`, `ledger`
  and its drivers. `api` names core, `http`, `store`, `entry` and `ledger`, and of `engine` only the
  trait `Enqueue`, its one implementation and the plain values its signatures carry.
- **Owners of what runs without a caller.** `ledger`: the meter, rate derivation and re-derivation,
  provider billing, the solvency check. `engine`: the exhaustion sweep, the outage canceller, the
  resolution and account sweeps, the offer-listing refresh, the startup pass and the workers. `api`:
  the settlement watcher, the time-to-live sweep and retention. The meter and the rate pass still run
  in the engine process, which calls them.
- **How the compiler refuses.** `engine::provider` is a private module that owns the clients, the
  signing key and the function that reads it. The queue's and the workers' transaction methods are
  visible in the library only. A transaction's fields are private to `store`, so no other module can
  build one. `tools/boundary_cases.json` holds a forbidden line for each edge, the error it must
  give, and a twin that must compile.
- **What the compiler cannot refuse** is the reverse of an allowed edge between siblings (`ledger`
  naming `engine`, `store` naming `ledger`), and an edit that opens a door. `tools/boundary.py`
  refuses those. It reads every Rust file under `src/` as tokens, resolves each path to a module and
  compares it with a closed list of modules, edges, periodic components and exported engine names.
  It fails on what it does not know: a new file or top-level module, a macro definition, a `#[path]`,
  an `include!`, an alias or glob of a listed module, a wider visibility, a database client named
  outside `store`. Nothing passes because the tool failed to understand it. A second database client
  is the one way to open a transaction that only this check refuses: the package has one dependency
  list, and `store` cannot be a crate of its own while `ledger` and `engine` add methods to its types.
- **The audit record** (`SEC-32`). The record of a changing request is written before its COMMIT is
  sent, as `audit_before_commit`, and the request does not commit if that write is not confirmed
  within 500 ms (the store ends a transaction idle for one second). The one `customer_audit` or
  `operator_decision` line follows with the observed outcome. A crash in between leaves the first
  line, so no committed change is without a record. An output that takes nothing therefore stops
  every change and no read. Losing what the operating system had accepted when the whole machine
  stops is the journal's own durability, which this program does not control.
- **Operator ceilings** (`SEC-39`, `API-7` step 5c). Each verb that writes spends its own ceiling:
  resolve, retry, keep, record-status, record-billing. The limits are stated parameters with no
  default; `destroyed_limit` loses its default too. The override path is a parameter as well,
  `operator_ceiling_override`: one principal, one incident reference and an end within a day. It is
  not a request field, because "a ceiling is something the caller cannot set for itself". Uses under
  it are still counted, and the event of each one past the limit carries `ceiling_override`.
- **One routing table** (`API-48`, `CNF-149`, `CNF-151`). `src/api/routes.rs` is the only place that
  names a customer or operator route, with whether its answer is synchronous and whether it is built.
  A test compares it with `tools/pinned_surface.json`, an extract of the pinned tables made by
  `tools/pinned_surface.py`, and compares the extract's source hashes with `spec-lock.json`. The two
  attachment routes of `WIR-52` are in the surface table since the pin `e26e310`. They answer `unsupported`.
- **Conflict reasons** (`WIR-9a`). A `409` can only be built from `wire::Reason`, the closed list.
- **The pace** (`API-49`). `poll_after_ms` follows the kind, the state and what the account declares, in
  whole seconds, so that `Retry-After` says the same. A provider's own pacing stays in the
  operation's `error` and no longer changes the header.
- **Reads** (`API-54`). A `GET` runs inside `store::reading`, where asking for a write transaction is
  refused and traced. Retention, expiry and pacing state are never written by a read.
- **A provider credential delivered to the API** (`OVR-10c`). The API holds none, so it has nothing to
  scrub. It refuses to start when a name that a provider account's descriptor gives as its
  `credential_name` is in its environment or its credentials directory.
- **One reader of a provider's price** (`LDG-23`). The decimal parser is private to `pricing`.
- **An unrecognized stored status** (`STO-10`) fails the read in the API and stops the engine's start.

### D-132. A charge never passes an unwritten reading

**LDG-38, LDG-69, LDG-74, STO-48, API-63.** Billing stops at the instant a reading shows the machine
gone ("the observation instant", LDG-74). No provider call may run under the tenant's lock (LDG-69), so
that reading is written later, in a transaction of its own. A tick that committed in between charged past
the instant (`pvr-znn7`).

- **The hold.** Every read that can find a machine gone is registered before it is sent (`ExitRead`):
  a delete's own call and reads, the reconciliation of an unresolved delete, and the account sweep's
  direct read of a machine missing from the list. It ends when the write commits, or when there is
  nothing to write. Until then a tick charges that machine at most to the instant the read began. The
  write then charges the rest, up to the reading.
- **A crash** loses the reading and the hold together, since both are in the engine process, which
  alone runs the meter. The next reading is the observation.
- **One clock.** A tick is also held to the engine's own clock, which gives a reading its instant. A
  database clock that runs ahead can no longer put the mark past a reading.
- **Termination** has no reading: its instant is the recording (API-63). That instant is now taken after
  the tenants' locks, so a tick that won a lock is behind it.
- **Refused.** Recording the later mark as the stop would make `state_observed_at` a time at which
  nothing was read, and charge for it. A stored reading in a transaction of its own leaves the same gap
  before that transaction. A credit for the part past the stop is what LDG-38 excludes in v1.

### D-133. Observed holdings for the local solvency check

LDG-17, LDG-53, LDG-20, SEC-48 and OVR-17 put the two holding reads on the API funding
side and the verdict in the engine's ledger pass. The local rail simulator answers a
channel-balance read and a watch-only output read. The funding side passes only the
confirmed output total, the counted channel total and the read's start time through the
store. Keys, addresses and rail capabilities never enter this handoff.

A profile enabling this check states `channel_balance_treatment` explicitly. With
`face_value` the local balance counts, including its encumbered portion. With
`exclude_encumbered` that portion contributes zero. Remote balances and unconfirmed
outputs contribute zero. Face-value coverage can exceed funds available immediately
because force-closed channels return funds on a timelock. The profile's existing
confirmation depth determines which watch-only outputs count.

A failed or invalid read clears the observation. A pair older than the two-second read
deadline is unavailable. The engine records an unavailable-input alarm and preserves the
stored verdict under LDG-40. A computed shortfall starts a halt. A complete passing check
on current holdings lifts it. The billing read derives coverage using the same
fresh observation. The engine checks on its existing resolution loop. The transport
deadline bounds the age of the input, and D-139 the age of the verdict.

A payment is credited as soon as it is seen, up to a second before the next reading of the
holdings can include it. A shortfall that the credits since the reading explain therefore
starts no halt and raises no alarm: the next reading decides. It lifts no halt either.

At LND the encumbered portion is what outgoing payments that are still open have taken from the
local balance. Incoming ones can still fail, so neither treatment counts them.

### D-134. Offer terms used for admission and dispatch

PRV-44, PRV-13b, PRV-13c and WIR-30 make both catalogue routes and new creates read the same
declared terms. A descriptor may supply a per-offer billing unit or the offer may report it.
Conflicting values withhold the offer. The engine retains the accepted unit in the create and
machine records. If both sources declare a cancellation date, the later date governs the
sale gate. Earlier accepted records keep the date they copied.

LNVPS maps the provider's calendar-month period to the upper bound specified by PRV-51.
A cancellation date comes from the account's per-offer declaration. An absent transfer field
leaves traffic undeclared. A numeric quota in the feed must agree with the corresponding
declared throttle and its dated zero-overage evidence to sell. The worker reads the current
feed before mutation, and checks its terms against the accepted offer.

[The clause record](../evidence/m16e-cover-and-offers.md) names the simulator runs and the remaining
launch-driver and case clauses.

### D-135. Deposits through real nodes, in regtest

**SEC-48, LDG-20, LDG-46 to LDG-57, STO-31, WIR-14.** `PROVISIOND_RAIL_NODES` names a file with the
settings of the operator's LND and of a `bitcoind` wallet; `PROVISIOND_RAIL_SIMULATOR` names the stand-in.
Exactly one is set. Both rails feed the same `funding::credit`.

- **Regtest only.** The file must say `regtest`. Before the first request LND must make a regtest invoice
  (its `GetInfo` is outside SEC-48's scope, and an answer to it refuses the start), `bitcoind` must report
  regtest, and the wallet must watch the configured descriptor and be unable to hold a private key.
  Everything that a read can show is checked before that first invoice.
  Another network needs another decision and a change of the code.
- **Minting.** A short transaction reads the halt and the time left and takes the next `derivation_index`.
  With no checkout held, LND makes the invoice and `bitcoind` confirms the address that this service derived.
  The ordinary transaction then checks the halt again and stores the deposit. A lost reply or a refusal
  leaves an invoice that nobody saw: it expires, its index is not used again, and the caller gets a retryable
  `network` error. The memo is the constant `provisiond deposit`.
- **Expiry.** `expires_at` is the instant inside the invoice. The invoice is asked for two seconds short of
  the latest instant allowed. If the clocks differ by more than that, the deposit is refused.
- **Watching Lightning.** One subscription starts after the settlement index in `rail_cursors`, and LND first
  repeats what followed it. The position moves only past credited payments. LND repeats nothing for index 0,
  and a replaced node does not know the stored invoice: in both cases every invoice is listed twice and the
  greatest index of the first listing becomes the position. LND numbers settlements without a gap, but can
  fail to tell a subscriber of one. After a missing index the driver asks again from its position. If the index
  is still missing it goes on: LND shows the index of an AMP payment for no invoice.
- **Watching the chain.** One `listsinceblock` a second, from the block in `rail_cursors`. A payment is credited
  at `confirmation_depth` and not before. If its block is replaced earlier, nothing was credited, and it counts
  again from its new block. A replacement deeper than the stated depth does not take a credit back: that is the
  risk the depth states. An output is never credited twice.
- **Halt.** LND gives a settled invoice, an unknown one and a failure the same refusal, so its record after the
  request decides, also when the reply to the request is lost. A payment that won is credited.
- **Load.** One stream, one `listsinceblock` a second and, with the holdings check, three balance reads a second.
  Measured without that check: 1.0 request a second to `bitcoind` with 1 open deposit and with 50. A new deposit
  costs two calls (median 57 ms for the whole request), a halt two for each open invoice.
- **A late payment is credited** (LDG-51). The wallet watches its whole range of addresses, at no cost for each
  deposit; the customer is still told that nobody watches after the expiry. An address outside the range is never
  shown: minting stops until the operator imports a longer range.
- **Transport.** `src/http.rs` pins LND's certificate by its bytes and reads the subscription as HTTP/1.0 lines.
- **Refused.** Asking about each open invoice, as the stand-in's watcher does: its load grows with the
  deposits, and it misses a payment that settles just before the expiry while the service is down. A client
  library for LND: eight calls do not need one.
- **To be settled before any other network is accepted:** what the start check proves of the credentials (`pvr-ry71`);
  the plain connection to `bitcoind` (`pvr-7vog`); a node or wallet restored from an older copy (`pvr-zjq2`); the
  shared address range and the listing before the first settlement (`pvr-dv5n`); replies over the body limit
  (`pvr-75sd`); an API that does not start without its nodes (`pvr-unkf`).

### D-136. A whole purchase from the real provider software, in regtest

**PRV-51, OPS-32, OPS-33, LDG-39, LDG-75, STO-61.** `tools/regtest/lab.py` runs the network of D-135 with one more
node, the unchanged LNVPS software at commit `4da5d8a2a28a7dd72567e1cc1ecbc0b2c4191d1b` in a virtual machine, the API
and the engine, and a separate payer's folder.

- **The virtual machine** has its own flake, `tools/regtest/lnvps/`, so that its package set does not move the
  service's. LNVPS, the guest image and the MariaDB image are pinned by commit or hash. MariaDB comes from its
  published image because the migrations need version 12, which the package set lacks; systemd runs its files, and no
  container runtime is involved. It has 6 processors, 6 GiB of memory and a disk that is thrown away at each stop.
- **Nothing leaves it.** QEMU's user network is `restrict=on`, with one port in for the operator's SSH and one address
  out: the provider's own LND on the host. A packet filter inside refuses and counts every other attempt. The software
  itself tries to reach a price service and a tax-rate service at each start; both attempts are refused and counted, and
  it works without them for a price in bitcoin. The start drops the shell's settings that could give the machine another
  network card or another kernel.
- **The seed** is what an operator of LNVPS would enter: one region, one hypervisor, one image, one address range and
  one plan of 10,000,000 msat a month. The software makes its own tables.
- **The payer** reads `pay_first_payable` with a login that can read nothing else, decodes the invoice at the
  operator's node, and holds it against the record, the provider's node, the limit of one payment and the time left.
  Only then does it ask, and it shows what the node read: amount, node and expiry. The approval is for that operation
  and that exact invoice. It reads the view again after it has recorded the approval and just before the payment, and
  pays nothing if the invoice is gone or different (PRV-51 step 4). LND keeps one payment for a hash, and the payer asks
  it before and after, so a second approval or a lost reply pays nothing more. A payment that the node already knows
  belongs to the operation in the payer's own record of the approval; for another operation, or without such a record,
  it refuses. Its credential can decode, pay and track; it reads no balance.
- **The payer's record stays with the payer.** LDG-75 excludes a pay-first order's invoice and payment from the
  provider's bills in the ledger, because the engine records them from the provider's own reply. The operator's record
  is `payments.jsonl`, written before and after each payment.
- **An order that waits is not a stray machine.** The provider lists an order before it is paid. OPS-32 calls a machine
  unrecorded when it is not in the `machines` table, and PRV-51 says that an accepted unpaid order has bought nothing
  and that its identity is recorded with its operation. The account pass therefore leaves out a machine named by
  a create that is still at work on it, or that waits for reconciliation with nothing that shows a payment. A create
  that stopped after its invoice was paid or its machine delivered is not left out: the operator has a paid machine
  without a row, so it is reported, and the pass and the solvency check stay incomplete until the create is resolved.
  The evidence is what the store already holds: a `payment` that says paid, a `delivery` that says delivered, a
  `resolution_read` that has seen a payment, or a paid invoice that is not the recorded one. Once the commitment is
  released (OPS-33), a machine that is still listed is reported too.
- **The provider's credit is no payment.** LNVPS lists the credit for unused time as a paid `Refund` entry. PRV-51 says
  that it is not a refund, and that it must not reduce a cost. The driver leaves these entries out.
- **To be settled before any other network is accepted** (`pvr-2ryz`): the payer's last read of the view and its payment
  are two steps, so an authorization withdrawn between them is still paid; and the limit is one for each payment, with
  no limit over all of them and no wallet of the payer's own.
- **Refused:** a second set of nodes inside the virtual machine, which would hide the operator's own books; a stand-in
  for the hypervisor, which could not show a login; payment by the service in any form.

### D-137. One bad record stops only its own subject

- **What was wrong.** An offer with U+0000 in its name cannot be stored as `jsonb`. The refresh of the listings returned
  the error, the engine retried it for its bound and then ended, and each restart did the same. One provider reply
  stopped metering and cancellation for every account. The same held for any row that a periodic pass could not process.
- **The rule (OVR-18).** Every loop over accounts, machines, operations or currencies does the work of each through one
  helper, `Engine::subject` in `src/engine/subjects.rs`. An error about the data of one subject skips that subject
  for this pass, raises one `subject_skipped` alarm episode, and leaves the others alone. The next pass tries it again.
  The episode ends when the subject's work succeeds or the subject is gone, and it outlives a restart.
- **What is an error about the data:** SQLSTATE class 22 or 23, or an error that comes neither from the store nor from
  the guard's own operation. **Everything else still ends the engine** (OPS-47/49/50): a superseded generation, a lost
  lock, a store that stays unavailable past the retry bound, and a COMMIT without its reply. Data that the store refuses
  is refused again, so that error is returned at once. An error of the engine's own can also come from a write that
  another transaction overtook (a commitment with a newer version), so the transaction is repeated three times first.
- **Nothing about money is hidden.** A machine that cannot be charged keeps its mark, so the first pass that works
  charges the whole time up to its commitment (LDG-37). A cancellation that failed is tried again on each pass. An
  outcome that the store refuses (a machine identity that belongs to another order, for example) leaves the operation in
  `needs_reconciliation`, or a deletion in its failed state, for a person. A pass that skipped a reading does not count as
  complete for recovery.
- **Provider text is checked where it is read.** A read reply (offers, keys, machines and the rest) with a control
  character is refused as unreadable. A reply to a purchase is not refused for this: the purchase has happened, and
  its evidence must be kept.
- **Cancellations have their own loop.** The runway dates and then the cancellations run together, in the order that
  PRV-13e needs, apart from the loop that reads the providers. A slow provider delays its own readings only.

### D-138. What passes does not end the API

- **A refused accept** (the caller left, or the process has no free descriptor) is traced as `api_accept_failed`, and the
  listener accepts again after 100 ms. **A panicked request** is traced as `api_request_task_failed` and costs only its
  own caller a reply; its sent COMMIT stays with the process, as for a handler that was cancelled (STO-7/55). A panic
  inside a lock that later requests share still ends the API, because each of them would fail.
- **A housekeeping pass that failed** at any statement, or whose COMMIT was not acknowledged, is traced as
  `housekeeping_tick_skipped` with its stage, and the next tick starts again. The pass only removes what is due, so it finds
  whatever the lost one left. This replaces the exits that D-70 and D-93 kept after the start of its transaction.
- **The funding watcher and the retry of its sightings keep their rules**: an error, a panic or an end of either stops
  the API, because a payment could go unseen.
- **U+0000 in a request** cannot be stored in `text` or `jsonb`. `wire::parse` refuses it in any string or member name, and
  the query decoder in any value, as `invalid_request`. Before, a create answered a retryable 500 that no retry could pass.
- **The simulated rail's watcher** asks once more about each invoice that it watched and that has expired since (LDG-51/57).
  An invoice can be paid until its last moment, and the last ordinary read is up to 100 ms before that. A failed read
  is repeated until one succeeds. On-chain addresses and invoices that expired while no process ran are not asked for again:
  the watch stays bounded by the expiry. The real nodes report a settlement whenever it happens (D-135).

### D-139. Ages of a price and of the solvency check, and the start of every outage

**LDG-20/40/59/64, STO-27/37/49/54, OPS-39/41, API-7, OVR-19, WIR-9a/11/15/30** at the pin `e26e310`
(ADR-0061, ADR-0062). Migration 0024, a contract step.

- **When a pass read its sources.** `observed_at` is the store's clock once the last source has answered.
  D-130 took it before the first. A quote given while the pass reads is then not later than the pass, and
  taking it later lengthens nothing: the stamp is the bound less the age that the oldest counted quote has
  at that instant. A source on another clock that runs ahead of the store's does not count.
- **A stamp of zero** is stored where that quote was in its last second. The row then gives no rate. It
  still counts in the windows of later passes, like any accepted observation.
- **One computation of the start.** `machine_outage_start` in the store is read through `outage_deadlines` by
  the machine view, the sweep, the worker's fence transaction and the alarm. The history's start comes
  first. Without one it is the machine's earliest `rate_outage` row that begins at or after the end of its last
  `usage_debit`, or else its mark. The meter opens its row at that same mark. A machine priced in BTC never needs a
  rate (LDG-4), so it has no start.
- **"No later `usage_debit`" is taken literally.** An increment that rounds to no satoshi leaves no debit.
  If the history is lost soon after an outage that ended, and the machine has not been charged a whole satoshi since,
  the start is that of the ended outage and the deadline comes earlier. The window is the time that one satoshi takes.
  D-140 replaces that reading where the row records that its outage ended.
- **No start and pruning.** While no row of a currency gives a rate and none ever did, none is pruned.
- **Which checks count.** A check that used a pair of balances not used before, whether or not its result is
  complete. Its time is the store's clock from before the first of the two reads, so before every row that
  the check reads. A check on a pair used before computes the verdict again and moves no time. Not counted: a check
  without both balances, and one whose shortfall is explained by payments credited since the reading (D-133). The latter
  reached no verdict, and the next reading decides a second later. If it recurs past the greatest age, sales stop, which is
  the safe side.
- **The verdict and its age** come from `solvency_verdict`, in the statement that reads the rest of a purchase's
  tail. That statement follows the tenant's lock, and under `READ COMMITTED` its snapshot is its own. The age is
  taken at the statement's start, so a wait for the lock is in it. A time later than that has no known age
  and is refused like a null one.
- **A deployment without the check** (`channel_balance_treatment` absent) sells nothing and mints no deposit:
  no check ever counts there. The specification has no exemption. The first walk of [regtest](regtest.md) therefore starts
  an engine as well.
- **The alarm** `solvency_check_stale` is written while the gate is closed. LDG-40 asks for none; without it an
  operator would learn of stopped sales from customers.
- **Not covered here.** The model of these rules (`Rate`, `Admission`, `Fence`) is not vendored in `lean/`, whose
  sources did not change with the pin. A stopped machine that is reported running again is not metered again in this
  build, so the re-entry clause of CNF-184 has nothing to run on. Extending a pay-first machine stays
  `unsupported` (D-128) with or without a rate.

### D-140. The end of an outage, and an unpaid order that the provider removed

**LDG-64, STO-37 (ADR-0064); PRV-51, WIR-35, OPS-27 (ADR-0063); LDG-51/57, CNF-130** at the pin
`d0b9719`. Migration 0025, no contract step.

- **Who writes `outage_ended_at`.** The write that accepts a qualifying return locks every row of the currency that is
  open or shows no end, closes the open ones and records the end on all of them. The meter's closing update records it
  too, where the history already shows the return. Both take the first return after the row's start, so a row that an
  exit and a pass write at the same time gets one value whichever comes first.
- **The migration's fill** is the same computation over the stored history. Where pruning removed the return itself, the first
  later row with a rate stands for it: the outage did end, and only the instant is later than the true one.
- **An open row with an end** exists only after the migration. The meter closes it at that end or at the mark, whichever
  is later, before it looks for the present outage's row.
- **The start without history** is still one function, `machine_outage_start`. A row counts unless it carries its end or the
  machine has a later `usage_debit`. A closed row alone does not say that its outage ended.
- **The clock margin** of PRV-51 is the 300 seconds of the invoice gate, now one constant, `CLOCK_MARGIN`.
- **When the order counts as removed.** The invoice list answers 404, or comes back complete and empty. Only then, and only
  past the invoice's end and the margin, does the resolution sweep read the machine directly and list every ordering
  channel. The first reads that also lie past PRV-36's window are kept as `order_removed` in the `resolution_read`
  step. A failed read leaves them; an invoice or a machine that is shown again removes them.
- **`payer_evidence` is judged by its own rule alone.** A command that carries it is never settled on the provider's expiry
  read instead, so a stated payment always refuses. A wrong shape is `invalid_request`. A well-formed value that
  meets no condition, such as a `read_at` in the future, is `conflict`.
- **After the resolution** the steps `payer_evidence` and `exposure_closed` are written with it. The order is then no open
  exposure and does not hold the solvency check open. While its operation row is retained the sweep still reads its invoice
  list, and a payment shown there after all is recorded as the operator's cost (LDG-39).
- **No pass resolves a pay-first create.** The sweep chose the path from the account's present descriptor. The transaction now
  refuses an automatic resolution by the terms that the create was accepted under.
- **A late payment** (`pvr-3nx4`). With the nodes of D-135 one read covers every address of the wallet, so a payment that
  arrives after its deposit expired, or while the service was down, is credited once and the deposit stays expired.
  The simulated rail is asked about single addresses. It is not asked after the expiry, and such a payment waits for the
  operator's recovery. CNF-130 now describes both.
- **What the pin takes back.** CNF-88 now also asks for a complete solvency check while an unpaid order is listed, and the
  case for it states every account and balance. CNF-121 now also asks what a deposit answers without a node, which
  `regtest_unreachable` shows. CNF-282 only gained an exception, and its run still shows it.

### D-141. The recorded books are replayed through the specification's model

**LDG-1/9/31/32/38/39/47/62/64, OPS-42/48, STO-7** at the pin. `lean/` now also holds `Types`, `Claim`, `Tables`,
`Ledger`, `WalHistory` and `Solvency`, byte for byte (D-121). `lean/Oracle.lean` is a program of its own. The service still links
`Req`, `Meter` and `Runway` alone, and `tools/check.sh` refuses any other import.

- **What the oracle runs.** The model's own `bookEnrol`, `bookDeposit`, `bookAttribute`, `bookOpen`, `bookExtend`,
  `bookRelease`, `bookDebit` and `bookOutage`, and `MachineRecord.mark`, `chargeable` and `outageOwed`. All are public and
  computable, so no wrapper is needed. `Oracle.lean` looks up what a row names, calls them and compares. `BooksWf`,
  `TenantWf` and `SystemState` are propositions over every key and cannot be run; the oracle recomputes their sums.
- **The export** (`tests/postgres/oracle.py`) decides no amount. It puts the rows in commit order, which the harness keeps with
  `track_commit_timestamp`. A tenant's transactions hold its lock until they commit, so that is the order in which its
  books changed.

| Stored row | Event of the model |
| --- | --- |
| `topup` with its payment | `bookDeposit` |
| commitment, with the amount its order or receipt states | `bookOpen` as create, extension or wind-down |
| receipt of an extension | `bookExtend` |
| `*_debit`, plus the `clamp_overflow` deficiency of the same key | `bookDebit` with their sum: the model divides it again |
| `unrecoverable_setup_fee`, `unrecoverable_first_unit` | `bookDebit` once the commitment is released |
| closed commitment | `bookRelease` |
| `rate_outage` deficiency | `bookOutage`, and time that is not charged |
| usage debit's period end, `meter_totals`, `meter_stopped_at` | `MachineRecord.mark`, held against `chargeable` |
| episode, `destroy_committed` | `Tables.Episode.isOpen` |

- **What the model lacks** is counted as not covered in each run's `books_replayed` event, with a reason: the cost of a late
  attach's wind-down, pay-first losses in millisatoshis, a quarantined meter, a machine without a meter, time charged before a
  cancellation's date was heard, and whatever a test wrote itself. A trigger of the harness records the last kind.
- **`outage_ended_at`** (D-140) has no counterpart: the model has an outage's seconds and not the instant of its return.
  The replay takes the seconds from the row's own two ends.
- **Prices are an input.** The model has one rate for a machine and no margin. The oracle therefore checks who bears a
  computed debit, and not how it was computed. The prepaid unit is a debit of the books, and the meter starts at its end. Where no
  row keeps the amount that a commitment opened with (a wind-down floor), the least possible one is used, and counted.
- **A promotion** compares what the old primary had acknowledged with what the new one holds: every row there, unchanged and in the same
  order, no mark earlier, no stop moved. After a restore that loses commits on purpose the same comparison must refuse.
- **Left out:** recovery incidents (counted), and the mark of a machine that still runs against the present. The first are single rows that
  the store already constrains (one open at a time). The second needs the provider's clock.

### D-142. One order, machine, invoice or payment that cannot go on stops no other

- **An unpaid pay-first order holds a worker, and may not hold the last one (STO-55, OPS-49, PRV-51).** The create of an
  account that is paid first waits in its worker until its invoice is paid or expires. As many unpaid orders as
  workers stopped every create and every deletion on every account. At most one worker fewer may now run such a
  create. The claim passes over the ones past that limit: they stay `queued` with nothing written, and the claim takes the
  next operation behind them. When one ends, the oldest waiting one is claimed.
- **The count is the workers of this process.** Each holds a permit in memory for as long as its place, like the permit of
  the worker itself. A process that ends leaves nothing counted. No row, column or migration takes part.
- **One worker and a pay-first account** do not start: no such create could ever run beside a free worker. The engine
  refuses when it reads the configured accounts, before it claims anything.
- **Not covered here.** The waiting order still holds its worker and its queue place (`pvr-4vys`), so pay-first orders wait
  for each other once `PROVISIOND_WORKERS` less one of them are unpaid.
- **A system cancellation that did not finish is an alarm (OPS-48).** A `stalled` or `uncertain` episode is one that no timer
  repeats, and nothing told the operator. The engine now raises `cancellation_unfinished` through the alarm episodes that
  the other conditions use. It is read from `episodes`, so no table or migration is new. Its subject is the attempt, not
  the episode: an attempt that goes from `uncertain` to `stalled` alarms once, and a retry that fails alarms again even if
  it fails before the next check. The one attempt stays deliberate; nothing is repeated by itself.
- **A deletion that never left the host was unchanged here.** [D-144](#d-144-a-request-that-never-left-the-compiled-retry-decision-and-the-stated-haircut) settles it.
- **An invoice that cannot be cancelled keeps no other one payable (LDG-20).** During a halt the pass over the open invoices
  ended at the first error and began with the same invoice again. It now goes on, traces `invoice_cancellation_failed` with
  the deposit, and returns the first error at the end, so the pass still counts as failed and is repeated. A call to a node
  that hangs takes seconds, and the watcher also has payments to credit. So once an invoice has failed, a pass begins no
  cancellation later than two seconds after its start, and the next pass takes the failed ones last.
- **Recovery passes over a payment that can never be credited (STO-54(3)).** One such observation kept the customer API
  closed at every start. An observation that names no deposit is traced, as before, now also when it names no
  destination at all. One for a known deposit is passed over with a `subject_skipped` alarm only when no later attempt
  could end differently: its identity, amount or time is not valid, or its reference is stored for another deposit, rail
  or amount (payments are never changed). One that is not final yet is traced and left to the watcher, which credits it once
  it is. **Every other error still stops recovery**: a store that fails, and anything not known to be permanent.
- **The ordinary watcher keeps its rule** for a reference that conflicts: it traces it as pending and asks again.

### D-143. One tenant's cancellations are decided in turn

- **The claim leaves a tenant's second system cancellation queued while the first is being decided (LDG-35, OPS-41, `pvr-udli`).** Each
  decision takes the tenant's lock, reads the money and the rate, and is asked again after a second until it is made. With several
  machines of one tenant waiting on a busy computer, the decisions kept the lock almost all the time. Another transaction behind them met its
  lock timeout until its retries were over, and the engine stopped for every tenant.
- **A turn ends with the fence.** From there on the attempt waits for the provider and needs the lock no more than any other
  operation, so the deletions themselves still run side by side. It also ends when the attempt is put back or has ended. The
  condition is read from the operations and the machines' fences: no column, table or migration is new.
- **What a lock timeout counts as is unchanged (OPS-49).** Putting one attempt off instead of counting against the engine was the
  other way, and would have hidden a store that is really stuck.
- **Cancellations that a customer asked for are not in it.** They are one request each, and are not asked again every second.
- **An account may declare `provision_bare_metal` (DOM-10, CNF-19).** The check of a descriptor knew the virtual kind only, so the
  service did not start with such an account, and the create's own refusal of the wrong kind could not be reached. Either kind
  needs `allow_orders`. The hosted driver still declares and offers virtual machines only.
- **An enrolment is judged by its admission token first (API-33, API-40, WIR-12, CNF-8).** A body that does not parse holds no
  token. It is refused as any other without one, and the parser's words are kept for a caller whose token is good.

### D-144. A request that never left, the compiled retry decision, and the stated haircut

**A request that never left (PRV-5, OPS-11, ADR-0065).**

- **Only `details.never_sent: true` settles it `failed` and retryable,** for `network` and `timeout`. `accepted: false`, the message and
  the time spent are not read. One function, `provider::settle_failure`, classifies the failed creates and deletions of both channels.
- **The driver says so while no byte was handed to the connection:** a refused or timed-out connection, a TLS setup that did not
  finish, and the wait for the account's credential. A first write that fails counts as sent, because part of a TLS record may have left.
  Only the operation's own requests can say it: the key upload, the order and the deletion. A change after an accepted order cannot.
- **An error of the engine's own stays `internal`, and the statement does not reach that kind.** So an order or a deletion that a
  local failure held back past the boundary is now `needs_reconciliation`. Before, `accepted: false` settled it `failed`. The reads that
  follow settle it. A failed upload of a create's key is judged by the upload, and one held back here still settles `failed`.
- **A create whose order never left asks once for the deletion of the key it uploaded (PRV-9),** as after any certain refusal, and the
  complete pass removes what is left. On the pay-first channel only the pass does.
- **Kept, and stricter than the text:** an unknown acceptance (`null`) leaves every error kind open. OPS-11 names only a redirect. The hosted
  driver reports `null` for no other certain kind.
- **A timed-out read after an accepted order says that the order may still be pending** and must not be repeated (PRV-11).

**The retry decision of the store loops (OPS-49).** The transaction loop, the claim and the read before an order now ask the compiled
`Provisiond.Claim` (`retryDecision`, `retryCharge` with `currentRetry`) after each failed try, and again after the pause. It is a fourth
operation of the interface of [D-121](#d-121-metering-and-runway-arithmetic-run-in-the-compiled-lean-guard). No other code compares the time
spent with the bound. A try that succeeds asks nothing. If the compiled call itself fails, the engine stops, as for the meter. The atomic
`WHERE` guards stay in PostgreSQL. Before the old rule was removed both ran side by side: 432 combinations in a test, and the whole phases
`w5`, `w6` and `core`, whose loops made 268 decisions. The one difference was the first of these:

| Case | Now |
|---|---|
| A unique violation on a repeat, after a try that may have committed | The model says it landed. The loops go on returning the error, which never claims a landing (stricter) |
| A claim's COMMIT refused for a reason that is neither a constraint nor serialization | Repeated, as the text says. It used to stop the engine |
| An error of the engine's own inside a transaction | Outside OPS-49: repeated three times and charged, then returned. The model has no class for it, and none is passed |
| Such an error, or a refused value, at a claim or at the read before an order | Returned at once. The engine's own used to be repeated to the bound |
| A COMMIT without a receipt inside the process | Still stops the engine (stricter) |
| The generation check | Still stops the engine before the decision is asked |
| The first transaction of a start (OPS-15) | Its own bound, by the clock since the start, is unchanged |

The text has no answer for two cases, and both keep what they did. Serialization failures repeat without end (`pv-y972` in the
specification's tracker). A constraint that refuses a claim (`pv-fxy4`) is returned from the statement and stops the engine at the COMMIT.

**The haircut (OVR-19, PRV-13b).** Startup already refused a missing or negative `haircut_bps` of a stated currency, without naming it.
The refusal now names `rates.currencies.<code>.haircut_bps`. An account that bills in a currency the block does not state is refused as
well. The accounts are in the store, so this second check follows the startup lock; no loop runs before it. BTC needs no rate, and a
pay-first account converts at its own rate without a haircut ([D-109](#d-109-capped-internal-pilot-custom-orders)).

### D-145. No floating point, the tenant's identifier, and an absence that is recorded

- **No target of the build may name a floating-point type (LDG-1, CNF-91).** `clippy.toml` lists `f32`, `f64` and the conversions of
  `serde_json` and `Duration` into them, and the gate runs the lint with warnings as errors. A rule for the money paths alone would
  have to say where they end. The exceptions are the refusal of such a number in a request, and tests that compute with the clock.
- **bitcoind writes an amount as a number with eight places.** The rail's client keeps the digits of each number that is no
  integer as text (`http::exact`), and the driver reads satoshis from the digits. Any other spelling is an error.
- **Ages and windows are integers too:** microseconds for the age of a listing, milliseconds for the visibility window, which is
  rounded up.
- **A tenant's identifier is a random UUID (DOM-1, CNF-247).** It has 122 bits of the system's random source, which cannot be guessed.
  `tenant_identities` keeps each one for ever and refuses it a second time, so a collision would end as a failed enrolment and
  never as another tenant's money.
- **An unresolved delete whose machine was read gone ends as applied (PRV-36, CNF-237).** Before, a resolution read that showed the
  machine once more ended it as not applied, although the machine was recorded as gone and its money was released. The
  resolution now takes the recorded absence and its instant. The machine's own record never changed back.

### D-146. What the store may hold about a person

- **Every column is on a reviewed list (STO-21, CNF-80).** `tests/postgres/columns.txt` names each column of the schema, and the migration
  test fails when one is added. The question to answer for a new column is at the head of that file.
- **A create's SSH key is stored and sent without its comment.** The comment often is an address such as `name@host`, and no order needs it.
  The fingerprint of the idempotency key (WIR-3) still covers the body as it was sent.
- **Text that the caller chooses is not read for its meaning:** the hostname, the labels, the user data and the idempotency key. The
  specification requires these fields, and the service asks for no personal data in them. The request, with labels and user data, is
  removed when the operation settles.

### D-147. The engine alarms a standby that confirms nothing

- **One alarm for each stall (OVR-18, STO-7, CNF-296).** When a COMMIT of the engine has waited two seconds for the synchronous standby,
  the engine writes one alarm line. The next COMMIT that ends closes the stall, so a second stall alarms again. The engine goes on waiting: the
  commit policy does not change, and nothing is reported as done that the standby has not confirmed.
- **The threshold is measured where the wait is seen.** The observer of OPS-49 already reads which COMMIT waits in `SyncRep`. Two seconds is far
  above the time of a normal confirmation and below the time in which a caller gives up. It is no parameter of the specification.
- **The alarm is no episode in the store,** because a stalled store can confirm no row. The API does not alarm: it shares the store with the engine, and the
  engine commits at least once in every resolution pass.

### D-148. A tenant without a healthy account gets one in the next pass

- **The engine assigns, from the stored state (API-57, CNF-191).** Each resolution pass looks for active tenants that hold no healthy provider account
  and gives each the healthy assignable account with the fewest tenants. The activation transaction uses the same statement. The pass does it in the
  transaction that it already opens to read the waiting operations, so it takes no further connection of the write pool. It
  runs every second, which is more often than the account sweep that API-57 names, so a recorded `healthy` or a new account needs no wake-up of its own.
- **A tenant whose only account stopped being healthy gets a second one.** The first assignment stays, because its machines are still there. The operator's
  re-assignment of API-62 is not built.
- One pass assigns at most 32 tenants, and the next one goes on.

### D-149. What the operator carries on a lost account is a record of its own

- **One record for each open commitment (SEC-46, LDG-66, STO-37, CNF-188).** When an account is recorded `account_unreachable` or
  `credentials_rejected`, by the operator, by a refusal that the driver saw or by recovery, the same transaction writes an
  `operator_deficiencies` row with the cause `account_loss` for each commitment that is open on the account. The commitment stays open.
- **The amount is the reservation in the provider's currency,** at the rate in force, or at the accepted rate where there is none. The row
  then has no rate, as LDG-66 asks. The specification names no amount. A reservation covers the operator's margin too, so the amount is an upper bound.
- **The record is history and enters no sum.** No tenant's balance changes, and LDG-75 excludes the cause from the accrual. A second loss of the
  account adds no row for the same commitment, and `healthy` or `terminated` removes none.

### D-150. The terms of a provider leave `core`

- **`terms` is a layer between `core` and the drivers (OVR-14, OVR-15, PRV-13c, CNF-144).** It holds what a deployment states for a hosted account
  and what its driver declares, as plain values without a credential or a request. The rules that decide whether such an offer is sold, and at which
  rate, move there from `pricing`. `store`, `api`, `engine` and the drivers may name it. `core` may not.
- **`pricing` reads only what is declared.** An order channel is paid first when the account declares `provider_payment: pay_first`, whatever its kind.
  An account that has neither of the two known kinds is refused when its configuration is read, and so is a simulator that declares pay-first payment.
- **`tools/boundary.py` asserts it on the source.** A provider's name anywhere in `core`, a read of an account's `kind`, and a number or named
  constant that is not on the list each fail the gate. A number is added to the list with the word that says what it is.

### D-151. A driver for Hetzner Cloud

- **The kind is `hetzner_cloud`, and it uses the order flow that is billed later (PRV-44, OPS-21).** A server is ordered by the hour, and the
  provider invoices the month. Nothing is paid before delivery, so the flow of the simulator fits and that of LNVPS does not. The settings are in
  [hetzner.md](hetzner.md). An account that lacks one of them does not start.
- **The correlator is a label with the operation's UUID (PRV-26).** After a lost reply or a crash the engine searches by that label, through all pages, and
  takes the server that it finds. A list whose last page is not stated proves nothing. A server without the label is reported as
  `unrecorded_provider_resource` and never touched. So is an address that no server uses, because it is billed too.
- **The server that the order's reply named is read directly, which departs from OPS-27 for this kind alone.** OPS-27 resolves an order absent when "the provider's search is
  authoritative and returns nothing on any channel, and the negative window has elapsed". Here the engine first reads the named server by its identifier. If it is there with the
  order's label, it is attached like a single match, and the customer keeps the reservation. If the read gets no answer, the order is not resolved absent and keeps its place
  under the caps, and `ordered_resource` in the evidence says so. Another server with the same label is reported and not attached. Without this, a server that runs and that a
  list leaves out would cost money that no cap counts. The rest is as OPS-27 and OPS-33 say: past the visibility window, a direct 404 of a server that the search did list ends the order without a longer wait, and
  the reservation is released after the negative window when nothing proves the server present. A longer wait in those two cases was considered and not taken, because it contradicts
  them. The departure ends if the first live test shows that lists and direct reads agree within `visibility_seconds`, or if the specification adopts it.
- **The token goes to `https://api.hetzner.cloud` alone, and only its own project is believed.** The host is a constant. Only a build with the test hooks asks a stand-in,
  and only on the loopback interface. In another project of the same operator every machine of ours would be a 404 and be recorded as gone while it runs. So the
  operator makes one SSH key in the project and states its name as `project_marker`. The driver looks for it before its first call and in each account pass.
  Without it no answer is believed, nothing is bought or deleted, and `provider_project_unproven` is raised. Two accounts with one token or one marker do not start.
- **Each create registers its own key (PRV-9).** The key has the operation's UUID as its name and is removed once the machine runs. The provider
  refuses a second registration of the same public key. The driver then says so and stops: it does not look for the other registration, use it or delete it.
  A customer who orders twice with one key within about a minute meets this refusal, and can try again. An order carries exactly one key.
- **The root password is never asked for.** The provider sends one only for an order without a key. The driver reads one field of the reply, the server.
- **A deletion is proven.** The driver reads the server, refuses one whose label is not the UUID of this machine's order, asks for the deletion, and reads until the server is
  gone. A locked server (`423`), a conflict (`409`) and a throttle (`429`) are certain refusals, so it asks again each second within
  `call_seconds`. The customer pays until that moment. An address that was made with the server goes with it (`auto_delete`), and
  nobody waits for that. The driver never deletes an address: one that stays is reported, and stops sales (D-152). What is not proven in that time is left to reconciliation (OPS-33).
- **A price keeps all its digits.** An hour costs less than a cent, so a price is an exact fraction until an obligation is computed from it, and the
  obligation is rounded up (LDG-4). The provider writes ten digits and more: the driver rounds up at the eighth, and does not
  sell an hour over €100. With both, a runway fits the arithmetic at every rate that a venue can give and at every margin and haircut (LDG-33).
- **The customer's price is the hour's, without the provider's monthly cap.** The provider stops charging for the server at its monthly price. The
  customer pays each hour, so the operator keeps the difference for a machine that runs the whole month. The IPv4 address is part of the price.
  The provider bills a begun hour as a whole, and the customer pays the first hour whole and each second after it. So the operator bears up to one hour's
  price for a machine that ends inside a later hour.
- **The request limit is kept for reads and deletions.** The project has 3600 requests an hour. Under 300 left, a create is refused
  before its first request.
- **`user_data` goes to the provider unchanged and nowhere else.** The request leaves the store with the settlement (D-146). More than 32 KiB is refused with the limit.
- **A 404 in chunks proves absence when its last chunk arrived (PRV-12).** It is as complete as one with a length.

The facts were read on 2026-12-29 in the published API description and documentation. Where they differ from the specification's `08-provider-notes.md`:
`/datacenters` was removed on 2026-10-01, and stock and deprecation are in `server_types[].locations[]`. An assigned address can no longer be
deleted since 2026-05-01. The `datacenter` property of a server was removed on 2026-07-01 and its `location` is read. An IPv4 address costs
€0.0008 an hour without tax, and an IPv6 network nothing.

### D-152. Two hard caps for one provider account

- **`max_servers` and `max_month_cents` are checked under the row lock of the account's status (OVR-21).** The API checks before it opens a commitment.
  The engine checks again in the transaction that licenses the order (OPS-43), so two creates never take the same last place. Both
  read stored rows only, so a restart or a promotion changes nothing. D-112's ceilings count decoded invoices, which this provider does not
  send, so their code does not fit. Their rule does: count in the transaction that lets the money go.
- **What counts as a server:** each machine whose deletion is not confirmed, each create that waits, runs or has an unknown outcome, and the new one.
- **What counts as cost, in a UTC month:** for each of those, every begun clock hour from its order to the end of the month, at the accepted price, and at most the
  provider's monthly price with 744 hours of the address. A server that ended in this month counts from its order to its confirmed deletion, with
  the hour that had begun. The next month counts too: a whole month of every server that still exists, with the new one. Both sums must fit. So a quick
  series of creates and deletions counts at least what the provider bills. The caps count what the provider charges, without tax or with it as `price_basis` says.
- **Something unknown in the project stops purchases.** While the last complete account pass found a server or an address that no record here owns, nothing is
  ordered: it costs money that no cap counts. It can be a late server of an order whose outcome was unknown, or one that was recorded gone and is listed
  again `visibility_seconds` after that. Such a server is not attached again, and nobody is charged for it. Two servers with the label of one order, none of them named by the
  order's reply, are unknown too. The check is made with the licence of an order. Some seconds pass until the order is
  sent, and what a pass finds in them does not stop it. Licences of one account follow each other under the row lock, so only what is already on its way gets through. A
  server that appears after its order was resolved absent is found by the next pass.
- **Nothing is ordered at a higher price than the accepted one.** The caps count the accepted price. If the provider's is higher at the claim, the create fails with
  `price_moved` before any purchase. If it is lower, the accepted one still counts. Both can refuse a purchase that would fit, and never allow one that does not.
- **The refusal is `invalid_request` with `offer_not_sellable`, `"sold_out": true` and the message "sold out".** It is the same for a cap, for something unknown and for an empty stock, and
  it says `retryable`. The customer does not learn the operator's caps.
- **The caps are read from the database at each check.** Lowering one needs no restart and touches no machine. Zero stops all new
  creates, also those that wait in the queue.

### D-153. A machine with a traffic allowance is sold, and deleted at half of it

- **This departs from the specification, by the operator's direction, for a capped pilot.** PRV-13b says: "an offer declaring allowance and headroom MUST NOT
  be sold until a live test establishes counter freshness and bounds traffic after the last reading through deletion". ADR-0039 and CNF-341 say
  the same. No live test exists. What ADR-0039 item 2 describes is built, and the offer is sold before the test.
- **What is done.** The offer declares the provider's allowance less a headroom, by default half of it (`traffic_headroom_percent`). The engine reads the
  counter of every machine in each account pass (`account_sweep_seconds`). At the bound it opens a cancellation of its own,
  `traffic_allowance`, which waits for no runway and no rate. The worker reads the counter again directly before it fences a system-initiated deletion. Below the bound, or without
  an answer, it deletes nothing, and the next account pass decides. The listing says before purchase that the machine is deleted at the limit.
- **How much can pass between two reads.** The provider publishes no port speed. At an assumed 10 Gbit/s, 60 seconds are 75 GB. That costs nothing
  while the other half is unused, and about €0.08 after it, at about €1 a TB. In the EU the other half is 10 TB, which lasts 2.2 hours at that speed. A counter that
  is later than that, or an engine that does not run for longer, then costs about €4.50 an hour for each machine. With five machines at the limit that is €22.50 an hour.
  A location with an allowance of 1 TB leaves 0.5 TB, which lasts 7 minutes: do not sell there before the test.
- **A reading of last month deletes nothing.** The provider does not say at which hour its month turns. So only a reading of the present UTC month counts, and not
  in the month's first six hours, because a disk is lost for good and traffic only costs money. A machine that sends for those six hours at 10 Gbit/s sends 27 TB, which is 7 TB over an
  allowance of 20 TB: about €7 for each machine. The bound works again after that.
  A machine that was read past its bound in the last seconds of a month can be deleted just after midnight: it reached what its customer accepted.
- **What it does not see.** The offer takes the allowance from the server type. Whether a server made during the month gets all of it is not published. If the server's own
  allowance is smaller, `traffic_allowance_smaller` is raised. The machine is still stopped at the bound that its customer accepted. A counter that answers with an old value looks like a machine that sends nothing. A counter that is missing, or an account that
  cannot be read, raises `traffic_counter_unread` after `traffic_unread_seconds`. The cost of traffic is not part of `max_month_cents`.
- **What ends the departure:** the first live test measures how old the counter is and records it. If the traffic that passes in that time and until deletion fits in the
  headroom, the offer meets PRV-13b and this paragraph becomes history. If it does not, the headroom grows or `allow_orders` goes to `false`.

### D-154. Three additions to the customer's contract

No field is changed. The offer's bound has the shape that WIR-30 gives for this case; the two others are new.

- **In an offer,** `"traffic_bound": {"limit_bytes": 10000000000000}` where the machine has an allowance, and the sentence about deletion in
  `traffic_disclosure`. Other offers keep `"unlimited"` or the throttle.
- **In the machine view, `traffic`:** `{"limit_bytes": 10000000000000, "used_bytes": 1234, "observed_at": "2026-12-29T17:00:00Z"}`. It is outgoing
  traffic in the provider's current billing month. `used_bytes` and `observed_at` are `null` until the first reading of each UTC month. `traffic` is `null` for a machine without a limit.
- **In the machine view, `end_reason`:** `null` while the machine lives, and for one that ended before schema 27; else `customer`, `runway_over`, `rate_outage`, `traffic_limit` or `other`. It is
  set with the licence of the deletion, so it does not change when the reasons of the cancellation do. Where a cancellation has more than one reason, it is
  `traffic_limit` only if the last reading is past the limit. `other` covers a suspended tenant, an operator's act and a
  machine that vanished at the provider.

### D-161. One transaction of the meter posts at most 32 increments

**LDG-31/35/38/74, API-63, OPS-49** (`pvr-uf0o`). A tick posted one increment for every rate change since the mark, in one transaction, under the
tenant's lock. With some 450 to 500 changes to catch up, everything else that waited for the lock used up its two seconds and the engine
ended. Each start did the same again, and nothing was charged.

- **The bound is a constant, `INCREMENTS` in `src/ledger/meter.rs`.** An increment takes about 5 ms on a busy host. Whoever waits for the
  lock gives up after 500 ms, so 32 increments use about a third of that. It is not a setting: no deployment has a reason of its own for
  another value, and no amount depends on it.
- **No total changes.** A part ends only where the meter splits anyway, at a rate change, an outage's edge or a month's end. The increments, their keys
  and the carried credit are the same as in one transaction. The mark commits with them, so a crash between two parts repeats none and skips none.
- **A tick posts one part a pass.** A machine far behind gets its next part in the next pass, which follows at once. The other machines are charged in between.
- **A closing write still commits the last increments with the release.** When it meets more than one part, it is rolled back, the engine charges the time up
  to that write's own stop in parts, and then repeats the write. The parts end before any other reading that is not written yet: it may show the machine
  gone earlier, and be written first. A crash in between loses the reading, as in [D-132](#d-132-a-charge-never-passes-an-unwritten-reading):
  the machine stays open with its mark at or before that reading, and the next reading closes it.
- **A write on the API's transaction is refused instead:** the termination of an account, and an operator's resolution of a deletion. It answers `conflict` with the reason
  `state` and `retryable: true`, and records nothing. The caller's receipt commits with the closing, so the API cannot charge in parts. The engine's
  meter catches up in seconds and the same request then succeeds. Refused: the whole gap in that one transaction, which ends the engine.

### D-162. The exchange rate comes from the last trades of named venues

**LDG-58/59/60/61, LDG-1/4, OVR-19** (`pvr-03pb`). The rules of [D-130](#d-130-the-rate-window-and-time-without-a-rate) do not change. The
[rate feed](rate-feed-proposal.md) page has the venues and the default set.

- **Five adapters, all off until named:** `kraken`, `bitvavo`, `binance`, `bitstamp` and `okx`. One table in `src/venues.rs` holds the host, the
  path and where a reply has its price and time. The hosts are not settings, because whoever can redirect a source can move every price (LDG-61).
- **A quote is the last trade's price with that trade's time.** With no trade time there is no quote. A trade more than 2 seconds ahead of the clock is
  refused by name. One less far ahead goes to the pass, which leaves out any that is later than its own `observed_at`, as LDG-59 says.
- **A price has at most seven digits before the point and five after it.** With these, the runway rate of a monthly
  offer fits 64 bits at every margin and haircut that can be stated. Refused: carrying the runway rate in wider numbers, which changes a stored column for prices no venue gives.
- **EUR alone.** The engine does not start when a venue is named and another currency is stated: that currency would be in an outage for ever. [D-206](#d-206-an-account-billed-in-usd-and-a-dollar-price-that-three-venues-share) adds USD.
- **A venue that refuses is left alone** for the time in its `Retry-After`, from 60 seconds to a day. The process keeps this in memory. A restart asks once more.
- **`venues` is a layer** beside the drivers. The engine alone names it. It uses the request code of `src/http.rs` through one new function, `read_public`,
  which takes no credential, follows no redirect and reads at most 64 KiB.
- **No test reaches a venue.** A build with the test hooks takes the address from the test's own directory and refuses any but a loopback one. The
  replies in `src/venues/tests.rs` were read once by hand on 2026-12-29.

### D-163. The operator sees each source's quote in the trace, and can watch the sources without a service

**LDG-59/60.**

- **The `rate_pass` line names every source** with its price, the time and age of its trade, and why it was left out. There is no new API route.
  Repeated exclusion still raises the `rate_source_excluded` alarm.
- **`engine --watch-rates SECONDS` runs the same reads and the same pass** without a store. It ends before any part of the engine exists, so it can hold no lock and write no
  row. Refused: a separate program, which would need the engine's source set and settings made public, and could differ from what the service does.

### D-171. A shared Lightning-only profile

LDG-46 says a funding request “MUST return *both* a Lightning destination and an
on-chain destination” and that the deployment “MUST NOT select the rail”. WIR-14
gives an object for `onchain` and disclosures for both destinations. The shared LND
profile returns `onchain: null` and omits the two on-chain disclosures. It uses the
invoice's expiry and the existing credit path. `test_only` is present only on test
networks. LDG-49 binds by payment hash and LDG-47 credits the received whole sats.
The dual-rail regtest profile keeps its existing view. This departure ends when the
contract permits a Lightning-only profile or this profile has its own watched
on-chain rail.

SEC-48's permitted invoice methods include “Look up and list invoices”, “Subscribe
to settlement” and cancellation. The shared rail uses only AddInvoice, LookupInvoice,
GetInfo and ChannelBalance. GetInfo confirms the explicitly configured node and chain.
The startup check requires the five described permission refusals. The node
administrator bakes the four method URIs, since those probes cannot establish the
absence of every unrelated permission. The TLS setting pins the exact certificate
and verifies the configured name against its SAN. This departure ends when SEC-48
allows this capability set or LND offers an equivalent per-invoice boundary for the
omitted operations. [LND 0.21.3 protobuf contract](https://github.com/lightningnetwork/lnd/blob/v0.21.3-beta/lnrpc/lightning.proto)

### D-172. Invoice finality after expiry and during a halt

LDG-20 orders “Cancel unsettled Lightning invoices on unexpired deposits.” A shared
node's cancel authority would also reach other services' invoices. This profile
halts minting immediately and lets issued invoices expire. It credits every
settlement during the halt. The departure ends when a cancellation capability
can be scoped to the invoices provisiond minted, or when provisiond has a dedicated
node that can safely delegate cancellation.

LDG-57 permits “ask once more about an invoice that it was watching when it
expired, repeating that read only until the rail answers it.” With hash-only lookup,
an answer of OPEN or ACCEPTED can precede a settlement that arrived near expiry.
Provisiond keeps the watch until LND confirms settlement or cancellation, including
when a restart spans expiry. A cancellation retires the watch only after a lookup
started at or after expiry. The global cap includes unresolved expired invoices.
A pending signup can outlive its stated deadline while one of its invoices is still
unresolved. It cannot obtain a new invoice in that time. This adapts API-34's
expiry bound to preserve API-42's in-flight payment guard. The departure ends when a
single post-expiry answer is decisive for payment finality or an authorized replay
can recover later settlements independently.

### D-173. Capped channel holdings

LDG-53 says holdings “MUST include channel balances and confirmed on-chain outputs”.
The shared rail has no on-chain deposits. It counts local channel balance at the
lower of its whole-satoshi value and the configured allocation cap. It publishes no
on-chain holdings. A stale or missing reading closes the gates under LDG-40. Reading
failures and shortfalls reveal no node balance in diagnostics. This departure ends
when the deployment has a dedicated on-chain rail under a separate watch-only key,
or the contract permits channel-only coverage.

### D-174. Invitation enrolment and operator management

WIR-12 declares the enrolment body as `{"admission_token": …}`. The invitation profile
also requires `invitation_code`. The field is accepted and ignored in the open profile.
The code is hashed, and the first activation uses it in the same transaction as the
credit. Other pending signups may still activate from received money. The private
operator listener adds invitation create, list and withdraw methods outside API-48's
closed surface. They require administrator authority. Enrolment retains WIR-12's
single delivery of both credentials. This extension ends when an adopted
specification defines private enrolment, or when the deployment goes open and no
longer needs invitation administration.

### D-175. Shared node recovery and bounded polling

STO-54(3) requires “the watch set is re-derived (STO-32), both rails are replayed
(STO-31)” before the first API request. For the shared profile, replay asks only about
every Lightning-only invoice that survives in the restored database. A destination
made after the restore point cannot be found by that procedure. Keep the recovery
incident open for operator reconciliation of that interval. Restore a later durable
copy where possible. Otherwise verify a deposit claim privately with the node
administrator before reconciling it. Replay includes final rows, as required by the shared
profile, so missing node history can delay replay even when the restored row is final.
Follow the recovery runbook before opening the listener.
On intact history an unavailable node closes new deposits while other API routes
serve. A runtime verification refusal triggers the full check again at most once
per minute. The 32 watch slots admit at most 16 pending-tenant deposits and mint
reservations, leaving the other slots available to funded tenants. A lost reply to AddInvoice
leaves an unpublished invoice that expires without a provisiond watch. The replay departure ends
when a permitted recovery source can supply both omitted settlements and their tenant bindings.

| Finding | Shared Lightning profile |
| --- | --- |
| pvr-ry71 | Four named RPCs are tried, and five forbidden RPCs must refuse access. Exact URI permissions are set when baking |
| pvr-7vog | No bitcoind connection |
| pvr-zjq2 | Stored hashes drive both polling and replay. There is no settlement cursor or watched wallet to move past a payment |
| pvr-dv5n | No address allocation or invoice listing. Tenant and global watch caps include in-flight mint reservations |
| pvr-75sd | Replies are bounded per invoice. The watcher retains a failing invoice for retry, raises an alarm and processes the other invoices. There is no unbounded history reply |
| pvr-unkf | Intact-history startup and autonomous retry are independent of LND availability |

These entries describe the shared profile. The dual-rail regtest findings remain open.

### D-176. Listener budgets and temporary key retention

API-29/36 and STO-55 bound listener slots, request bytes, source pacing and pool
checkouts. Source pacing runs before credential lookup, including on the operator
listener. Customer proxy sets are explicit and the rightmost untrusted forwarded
address is the source. The API groups IPv6 sources by /64. Tenant counters and source
counters have separate capacity. A full source table replaces its oldest counter
for a new caller. SEC-32/39 refusal records can identify an operator from the
in-memory authority after source admission fails, with no database reads. WIR-4
and SEC-3 use a generated correlation ID when the API skips a body. An enrolment
within the 8 KiB limit still screens the ID for carried secrets on a source refusal,
without parsing the body (D-88). Deposit mints reserve the tenant's key and unpaid
slot under its lock, commit, then call the rail without a checkout. A 15-second lease
fences lost replies and stalled callers. A replacement attempt can publish only the
invoice it owns.

API-50 says “A caller obeying every `Retry-After` MUST never be throttled by the
deployment's caller-throughput pacing.” The source guard also covers callers
sharing an address, such as tenants behind one NAT, and may refuse their combined
traffic before any authentication. The per-tenant pacing guarantee still holds
within that source budget. Set the read and write allowances for the combined
traffic expected at a shared source. The shared-source limit ceases to affect
these callers when the deployment can supply separate trusted source addresses.

STO-14 says retention “MUST remove **settled** operations older than a configured
age”. When a create recorded temporary keys, the implementation preserves the store's
ownership evidence through the machine's life and the retention window after
deletion. The ordinary operation view and idempotency horizon still expire on time.
This departure ends when key ownership survives independently of the operation row.

### D-181. A runway grace: switched off for up to three days, and then deleted

A person who forgets to renew loses the machine and all its data at once. The operator has decided to bear the cost of a few days instead. This
departs from the specification for an account whose descriptor states `grace_seconds`, which only a Hetzner Cloud account can.

- **What it departs from.** [LDG-13](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L2060): "A machine whose funding fails MUST be cancelled, and cancellation is the only effective remedy —
  powering a machine off does not stop provider billing. There is no unfunded grace period, because `PRV-13d`'s runway is the grace period and it is
  committed in advance." [LDG-14](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L2072): "At end of runway the machine MUST be cancelled and its disk destroyed with it".
  [OPS-39](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/03-operation-lifecycle.md#L1094) opens the cancellation's episode when a sweep finds the condition, and here the sweep opens a grace and the episode follows at its end.
  The rest stands: [OPS-41](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/03-operation-lifecycle.md#L1147)'s ordered decision and [OPS-42](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/03-operation-lifecycle.md#L1381)'s fence decide the deletion that ends a grace.
- **The name.** "Grace" in the specification is the pause of cancellations after a restore (STO-56). This one is the *runway grace*, in the table
  `provisiond.runway_graces`. An open recovery incident whose pause has not ended also stops this one: no server is switched and no grace begins.
- **When it begins.** The exhaustion sweep makes the same funding test as the deletion's worker, under the tenant's lock, and writes one row in place of the
  cancellation. A deletion by the customer, a traffic limit, a rate outage's bound, a suspended tenant and a terminated account go the old way.
- **How long.** `ends_at` is the end of the paid time plus the smaller of `grace_seconds` and the time that was paid for this machine in all, without the time
  that the operator bore. It is written once. A machine that was paid for one hour is kept for one hour.
- **The customer's charge ends at the first reading that shows the server off.** The last increments are posted, the commitment closes and the rest goes back to
  the balance. `shutdown` is asked first, and `poweroff` after `call_seconds`. If no reading shows the server off within the account's wind-down, which the
  reservation covers, the charge ends there. A reading that began earlier and is not written yet is written first, because it can show that the server was gone before.
  `runway_grace_not_off` is raised, `poweroff` is asked again each minute, and the deletion comes at its time.
- **The operator bears the rest.** One `operator_deficiencies` row with the cause `runway_grace` for each grace holds the span and its cost. It grows each minute, so the
  payables count it like the span of a closed rate outage. The meter's mark moves with it, and nothing charges that time later.
- **Switching is no operation.** What is wanted is in the row. A loop writes down a change, asks for it, and reads the server, and only a reading ends a step. Asking twice
  changes nothing, so a crash or a lost reply is followed by one more read. The driver reads the server first and changes only one that has the label of this order.
- **Somebody can switch the server on at the provider.** The next account pass sees it, `runway_grace_switched_on` is raised, and it is switched off again. Nobody is charged.
- **The caps count it.** It exists, so it holds its place and its cost (D-152). A project full of machines in grace sells nothing.

The departure ends if the specification adopts such a grace, or if the operator takes `grace_seconds` out of the descriptor. Machines
in a grace at that moment keep the end that was written.

### D-182. The deletion begins later than the end that the customer sees

- **Two hours after `ends_at`, for every machine.** A deposit invoice lives an hour at most (`invoice_expiry_seconds` is at most 3600), and an hour more is for a payment that settles late and
  for the customer's next request. It is a constant: the deletion looks at no invoice and no deposit, so nobody can put it off by asking for one.
- **It waits while an extension would be refused for a reason on the operator's side.** Every minute the engine reads what the extension reads: the solvency verdict and its age, the ledger's
  audit, and the rate. A Lightning node that does not answer makes the solvency check stale, and so does a stopped API. An engine that did not look for
  three minutes counts as down for that time, and so does a revival that failed. The deletion comes an hour after the last such moment, and at the latest 24 hours after its date.
  The view `runway_grace_ends` states the rule. The sweep reads it, and the deletion's worker reads it again before the fence: a deletion that was queued before a stop of the engine and is
  not due any more ends without effect, and the sweep opens another in time. Once the fence is written the time is not asked again.
- **The customer is not told.** The view states `ends_at`. The later date is in [the runbook](runbook.md#machines-in-a-runway-grace).

### D-183. An extension in a runway grace revives the machine

- **One field is new in the machine view:** `grace` is `{"ends_at": "…"}` in a runway grace and `null` at all other times. The machine reads `stopped`, which is a state that
  exists already. It is also `null` from the moment when an extension is accepted, and once the deletion is fenced.
- **`extend-runway` has the same checks and the price of a new commitment:** the added time at the present rate and the accepted terms, and the wind-down
  ([LDG-62](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L2090)). The engine then switches the same server on. The bought time and the charge both start at the first reading that shows it running.
  What the extension reserved pays for no time before that. If the old time costs more than what is left of the old reservation, the operator bears the rest.
- **The tenant's lock orders it against the deletion, as before.** Either the extension is accepted and a queued deletion finds the machine funded, or the fence is there
  and the answer is `cancellation_committed`.
- **If the server cannot be switched on,** the reservation goes back once a reading later than the account's wind-down shows it off. `runway_revival_failed` is raised, `grace` is there again with
  the same `ends_at`, and the customer can try again. Without such a reading the reservation stays, because the server may run, and nothing is deleted.
- **The end's reason** is `customer` for the customer's own deletion, and `runway_over` for any other end of a machine in a runway grace, also one that vanishes at the provider.

### D-191. A package for one node, with both database servers in one pod

`deploy/kubernetes/` runs the service on one Kubernetes node ([how](kubernetes.md)). The specification's supported deployment has "one
PostgreSQL primary and one designated synchronous physical standby in separate failure domains", and STO-54 asks for "continuous WAL archiving".
This package has neither.

- **The pair.** Both servers are containers of one pod. The standby follows over the loopback interface, so its name, role and address are true
  after every restart, although pod addresses change. Two pods would need an address that Kubernetes does not promise, or a weaker check.
  Each server has a volume of its own. This protects from damage to the files of one server. It does not protect from the loss of the disks or of the node, which hold both.
  `synchronous_commit`, the check of the standby and the 250 ms checkout bound are unchanged.
- **Dumps in the place of WAL archiving.** One checked dump each hour, and an encrypted copy of it in a volume of its own, for another machine to fetch. The cluster has the public half of the key alone. The recovery point is about an
  hour, for the disks too if somebody fetches the copies each hour, and at best a day if nobody does and the node has a nightly copy that leaves it. Neither the fetching nor the nightly copy of the volumes is part of the package.
- **Encryption at rest.** STO-15 says that the database volume "MUST be encrypted at rest". The package cannot see what is under a volume, so it does not check. The document makes it a condition of the first deployment, or the operator
  accepts the risk in writing. The same holds for the cluster's store of Secrets.
- **One of each.** `Recreate` ends the old pod before an update starts the new one. When a person deletes a pod, Kubernetes starts its successor while the old one
  still stops, for at most five seconds. The lifetime lock (OPS-47) decides that case: the new engine waits up to 20 seconds for it.
- **One program at a time on a volume.** Each database server holds a file lock on its volume, and `set-aside` moves nothing without both locks. In the same way there is one restore at a time and no `app-on` beside it, and one dump or pruning at a time. The kernel ends a lock with its process, so none stays after a crash, as `postmaster.pid` does.
- **Restored books are closed until the incident is recorded (STO-54).** `restore` takes the login from the role `app` and notes the time, and `app-on` gives it back only when an incident newer than that is in the books. So an API or an engine that something starts
  too early cannot log in. The `recovery` job uses the login of `migrator`, which works at that time. That role owns the tables, so the job could do more than before; the program runs fixed statements, and never the one write that only the owner may do (an attestation).
- **Argo CD.** The namespace and the volume claims tell it never to prune or delete them. Its application has [no automatic sync and no finalizer](kubernetes.md#if-argo-cd-applies-the-package), from its first day on. Automatic sync works against every procedure that stops something, and to switch it off for each
  one does not hold where a parent application puts it back.
- **Process 1.** The programs have no signal handler, and the kernel does not deliver a default signal to process 1. The pods share one process namespace, so
  the request to stop ends the program at once. That is the crash every component is built for.
- **Images.** Nix builds them from the locked sources, so one commit has one digest. The service's image has no shell. The build that speaks to the stand-in provider has another name, and only the
  test's own folder uses it.

The departures are for the internal test (D-192) only. They end when a second host carries the standby, the WAL is archived outside the first, and the disks of both are encrypted.

### D-192. The profile `internal-test`

OVR-20 says: "It starts only on the operator's recorded go-ahead, given after its gate below is met and its admission record reviewed", and allows one machine and no customer before every conformance item
is demonstrated. The internal test comes before that, with invited customers and a few machines. `PROVISIOND_PROFILE=internal-test` is the one value for it, and it is as
narrow as it can be. A process with it starts only if:

- every provider account is a real one of the kind `hetzner_cloud` with both caps, and there is at least one;
- the API takes enrolments by invitation, and its one rail is the Lightning-only rail on mainnet;
- the build has no test hooks.

A simulator of any kind is refused. The loss is bounded by the two caps of the account, the holdings cap of the rail and the invitations given. No conformance item is met by this profile, and the open ones stay open in the [launch gate](launch-gate.md).
The departure ends with the internal test, or when OVR-20's gate is met.

### D-193. A status page for the open alarms

Nothing in a small cluster reads log lines, and OVR-18 wants an alarm to reach somebody. The alarm lines stay as they are. In addition the API and the engine each serve one page on a port
of its own, if `PROVISIOND_STATUS_LISTEN` is set. The API's page has the engine's in it. A monitor reads one address.

- **An alarm is listed while its condition lasts.** The stored episodes come from the database. Conditions that exist in one process only, such as a Lightning node that is away, are held in that process until they are over. A
  monitor that misses a poll loses nothing.
- **What cannot be read makes the page unhealthy.** `unreadable` names the part. The page answers without the database, the Lightning node or the engine.
- **It names kinds, counts and times.** No subject is on it, so it needs no login. A network policy lets only the node reach it.
- **The engine's round** is a resolution sweep that ended without an error. A dump and an engine round that are late are alarms of the page itself, because a stopped part raises none.

### D-194. An invoice that the Lightning node forgot

Before this, a deposit whose invoice LND did not know kept one of the 32 watch slots until a person freed it, so 32 of them ended all deposits. D-172 keeps a watch "until LND confirms
settlement or cancellation". The API now also ends it when LND has said "not found", and nothing else, for 24 hours after the invoice's expiry.

- Only time between two such answers counts, both after the expiry, at most a minute apart and with no failed question between them. While the node or the API is down, the count stands still. Any other answer starts it again. So does a restart of the API, because the count is in memory:
  the release then comes later, never earlier, and needs no new column.
- An outage of the node stops the count and does not start it again. So a node that comes back with older data can lose the watch of a paid invoice before its own data is back. The payment is not lost: the alarm stays, and it is credited when it is found.
- `lightning_invoice_not_found` is raised at the first such answer, and `lightning_invoice_released` at the release. The second stays until a person has looked and removes it. A payment that is
  found later is [credited by the usual path](lightning.md#an-invoice-that-the-node-forgot).
- **The replay of a recovery** (D-175) passes over an invoice that LND does not know, with the first alarm, and no longer keeps the API down for it. STO-54(3) requires that "both rails are replayed": every answer that the node can give is applied before the first request, and the open deposit is
  asked about again from then on.

This ends D-172's rule for this one case. Its other cases stand.

### D-195. The last forwarded address

D-176 took the rightmost address that is not a trusted proxy. In a cluster the trusted range has to be the pod range, because the proxy's address changes. A caller inside that range was then skipped, and the entry before it, which that
caller had written, was believed. The API now believes the last entry only. The trusted peer itself wrote it.

One proxy is supported, and it must append or replace the header with the address that it saw. A chain of two would charge the inner proxy's address: too strict, never too loose. The network policy that lets nobody but the proxy reach the port is
the other half ([why both](kubernetes.md#who-reaches-what)).

## Suspend a tenant, and read a provider before selling

### D-201. A suspension is worked off by a periodic pass

- **[API-58](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/04-api-contract.md#L656) as it stands:** the admission writes the status `suspended` and the parent operation `suspend_tenant` in one transaction, under the tenant's lock. Every write of the
  tenant takes the same lock and reads the status after it. An engine pass then fails what nobody began, opens or joins a deletion for each machine, and settles the parent when none of the
  tenant's operations is queued or running. Machines in a runway grace are included, and no server is switched on for a suspended tenant.
- **The parent is no worker's operation.** It calls no provider, so a claim, a lease and an outcome would guard nothing. Each pass is one transaction that starts from what the
  database says, so a crash or a failover at any point is followed by the same pass. The deletions are the ordinary ones, with their fence and their reconciliation.
- **A new request retries a deletion that had failed before it.** API-58 leaves that to `retry` on each episode
  ([API-64](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/04-api-contract.md#L1212)). The person who answers a notice has one lever, and the same request with a new key is it. An operator who keeps a machine after the request keeps it.
- **A deletion that was lost is sent again by the pass.** If the engine dies between the fence and the provider's answer, or no answer comes, the outcome is unknown and nothing is sent until a reading. If that
  reading, after the account's window, shows the server still there, the attempt is `failed` with the resolution `not_applied` and the episode stalls. API-64 says "A `stalled` episode is never retried by a
  timer", because "the attempt settled `failed` because the provider rejected it and did not act". Nobody rejected this one, and a crash must not leave a machine of a suspended tenant running until
  somebody looks. So the pass opens a new attempt while the tenant is suspended, each only after the reading that settled the last one. A deletion that the provider refused waits for a person, as before.
  The departure ends if the specification lets a suspension repeat an attempt that is proven not applied.
- **`reason` is a required field.** [WIR-39](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/13-wire-contract.md#L530) has only `{"acknowledge_destruction": true}`. The audit line needs what the request answers, so `reason` is an opaque reference like the other
  operator references, and prose is refused. The departure ends if the specification adopts a field.
- **One ceiling for both verbs,** `operator_suspension_limit` ([SEC-39](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/07-security-requirements.md#L207)). It has no default, as the others.
- **`resume` ([WIR-41](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/13-wire-contract.md#L585)) is built:** it is one status under the same lock, and it is refused while a suspension is at work and for a signup that nobody paid for: only a payment activates one (API-34).

### D-202. The operator's view of a suspension names each machine

WIR-39 returns "an ordinary operation view" whose `result` lists the deletions, "read through the existing `GET /v1/operations` surface". With that alone the operator reads one operation for each
machine to learn whether a server still runs. On the operator listener the view of a `suspend_tenant` also has `machines` and `unsettled_creates`. `gone` is the time of the provider's reading that
showed the server missing, and `null` until then: a deletion that `succeeded`, failed or is uncertain is never taken for it. The customer's surface does not have the fields.
The departure ends if the specification adopts the fields.

### D-203. A suspended tenant can still revoke a stolen token

`POST /v1/recovery/revoke` answers a suspended tenant as it does any other, as API-56, API-58 and CNF-209 say: “a suspended owner must still be able to revoke a stolen credential”. The new spending
token can do no more than the old one, because every write that buys, extends or deposits is refused for the tenant and not for the token.

### D-204. Prices as the provider's API gives them, and notices in a mailbox

- **The stand-in and the price table** use the prices and places that the provider's API gave to an account billed in USD on 2026-12-30. They are no quote. The stand-in starts with the stock of one moment of that day, which changes within hours. The engine reads its own.
  Traffic over the allowance costs $1.20 a TB there, a fifth more than the euro that [D-153](#d-153-a-machine-with-a-traffic-allowance-is-sold-and-deleted-at-half-of-it) counts with.
- **The abuse cases of [WIR-43 to WIR-45](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/13-wire-contract.md#L1219) and the address route of [WIR-46](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/13-wire-contract.md#L1333) are not built:** no case with a deadline, and no `GET /v1/address-resolution`. For about ten customers the notice stays in the mailbox and the
  audit line has its reference. The question that the address route answers is one documented query over `machines`, which keeps the addresses and times of a machine that is gone.
  It ends when notices come more often than one person can follow in a mailbox.

### D-205. A provider is read before anything is sold, by a client that cannot write

`engine --check-provider ACCOUNT` takes the descriptor on its standard input, as it is before the account is in any database, and the token from the credentials directory. It uses the driver's own
reading of types, prices, stock and allowance, so it shows what the listing would sell. It also asks whether each offer's image exists for the processor of its server type. **Its client is another type,** `Client<false>`: the one function that sends refuses every method but `GET` for it, and
ordering, deleting and switching do not exist on that type. A flag would be one mistake away from an order. The token may be the one with write access.

### D-206. An account billed in USD, and a dollar price that three venues share

**PRV-13, OVR-19, LDG-1/4/58/59/60/61.** The provider bills an account in EUR or in USD.

- **The descriptor states the currency,** and the engine does not start with any other word. The provider's API states it too. If the two differ, the driver refuses the whole price list, so
  nothing is sold. This is found at the first listing and not at the start, because an engine that cannot reach the provider must still start to delete machines. `max_month_cents` is in cents of that currency.
- **BTC/USD is derived:** the last BTC/EUR trade of each venue times the last EUR/USD trade at Kraken. The accepted venues have no BTC/USD market that trades often enough. The arithmetic is in integers. The product is cut
  after five decimal places, the bound of `pvr-03pb`. That makes a bitcoin cheaper by less than $0.00001 and so a cent dearer in satoshis: the rounding never undercharges.
- **A departure from LDG-58:** “The rate MUST be the median of at least three independent sources. *Independent* means not sharing a venue, an operator or an upstream feed”. The three BTC/EUR prices are independent, and the
  factor is not: one trade, at a venue that is also one of the three. A wrong factor moves all three prices together, and neither the median nor the band of LDG-60 sees it.
- **What limits it:** the operator states `rates.usd_per_eur` with a reference, a band of at most 1000 bps and a staleness bound of its own. A trade outside the band is refused by name
  (`usd_per_eur_outside_band`), then no source has a price, sales stop, and `rate_source_excluded` and the rate outage are raised as for any silent source. Inside the band an error passes: at 500 bps, a price that is up to 5% wrong.
  LDG-61 holds: both the pair and the band are fixed when the process starts.
- **A converted quote has two trades, and each has its own bound** (LDG-59). It ends with the first of them to become stale. EUR/USD is not given the bound of bitcoin, because it trades at other hours.
- Refused: a median of EUR/USD over several venues, which needs terms accepted with more of them; and a fixed factor from the parameters file, which would be wrong by any move of the market.

**The departure ends** when three independent venues with accepted terms trade BTC/USD often enough, or give EUR/USD.

### D-207. An offer names its processor and its image

The offer of WIR-30 has two more fields, which WIR-2 allows (“clients MUST ignore unknown response fields”): `architecture`, `x86_64` or `aarch64` as the provider states it for the server type, and `image`, the one image that
the offer is sold with. Both are `null` where a driver does not state them. A customer who brings an installer needs to know both before the purchase.

### D-208. An offer states its size, and an unpaid signup lives for three days in the cluster package

- The offer of WIR-30 has one more field, as in [D-207](#d-207-an-offer-names-its-processor-and-its-image): `size`, with `cpus`, `cpus_shared`, `memory_gb` and `disk_gb`, the numbers of the provider's own list. A client no longer has to
  read them out of `name`, which is the operator's text. It is `null` from a driver that does not state it, and so is each number that the provider leaves out. LNVPS offers have `null`.
- The package sets `tenant_seconds` to three days and no longer to three hours. API-34 calls “a value of several days” the sensible default. A customer who saves the recovery code and pays the next day keeps the account. The ceiling of
  API-41 stays at 64, because each signup of the package needs an invitation.
- Evidence. PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.35.6, Lean 4.30.0 and k3s 1.35.8+k3s1. Each command ended with exit status 0, on 2026-12-30:
  - `bash tools/check.sh` and `python3 -B tests/postgres/suite.py --part test_hetzner_journey --report FILE` at commit `2117338`, in the environment that [testing.md](testing.md) describes. The journey reads `size` from the API's reply; the provider is the stand-in of `tools/regtest/hetzner.py`.
  - `nix build --offline .#kubernetes-test` at commit `47169f6`: its 24 steps deploy the package with the three days in it. The record is `report.json` in the build's output.

  The raw records stay outside this repository. No test waits for the three days to pass: the expiry itself is tested with a shorter value.

### D-209. A cap of zero is the question what more time costs

- `extend-runway` with `max_commitment_sats` 0 is always refused, reserves nothing, and names in `required_sats` what the same extension would reserve now (WIR-24, LDG-62). A client shows that amount and then sends it as the cap, so nobody pays
  more than was shown. It works for a server whose size is sold out, and it includes what a revival adds. The machine's own view has no price: a second formula could differ from the one that charges.
- The pinned WIR-24 refuses an amount that “exceeds the cap”, so a price of zero with a cap of zero would be admitted, and would switch a machine in its grace on again. No product of the package costs nothing, but a question must
  never buy. This is stricter than the pin, for extensions only. The sentence is proposed to the specification, and the pin moves with its next change.
- Clients rely on this. `test_a_server_that_does_not_switch` asks while nothing is on sale, and then pays exactly the answer. `w6_extension_refusals` has the price of zero, and failed before the correction.
- Evidence. PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.35.6 and Lean 4.30.0, on 2026-12-31, in the environment that [testing.md](testing.md) describes. The raw records stay outside this repository:
  - `python3 -B tests/postgres/harness.py --phase w6 --case w6_extension_refusals --jobs 1 --evidence FILE` at commit `4fdaca2`: exit status 0. With `src/api/extension.rs` as in `8f03395`: exit status 1, because the service answered 200 to the
    cap of zero.
  - `python3 -B tests/postgres/suite.py --part test_hetzner_journey.HetznerJourneyTests.test_a_server_that_does_not_switch --report FILE` at commit `a5dcb25`: exit status 0.

### D-210. The log of an idle service reaches back days, and the stock is read more often

- An idle engine makes about 80 transactions a second, and each writes seven lines that say how its commit went. That is about 90 KB a second, so the 50 MB that a node keeps for a container last about ten minutes: a day after a
  sale, nothing in the log can explain it. `PROVISIOND_EVENTS=outcomes` leaves these lines out when the commit was acknowledged, and keeps them when it was rejected or is unresolved, when a session is discarded, and when the engine's
  generation is not the current one. Alarms do not pass this filter. `all` stays the default, because the tests read every line. The cluster package sets `outcomes`.
- With `outcomes`, a commit that is unresolved has its own line with the outcome, without the ones before it. Whoever looks for a fault in the store sets `all` and starts the service again.
- The package sets `listing_refresh_seconds` to 300 and no longer to 1800, so the provider's stock is read every two and a half minutes. On the first day of the internal test a server type sold out and came back within minutes, while the
  offers followed a quarter of an hour later. A read is a few requests, of the 3600 that a project has in an hour.
- Evidence. PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.35.6, Lean 4.30.0 and k3s 1.35.8+k3s1, at commit `728b657` on 2026-12-31, in the environment that [testing.md](testing.md) describes. Each command ended with exit
  status 0. The raw records stay outside this repository.
  - `bash tools/iteration.sh --jobs 3 --evidence FILE`: with `entry::tests::only_a_transaction_that_went_well_is_routine`, which has each kind of line.
  - `nix build --offline .#kubernetes-test`: its 24 steps run the package, and one fails if the log of the API or of the engine has the line of an ordinary commit.
  - `bash tools/blocking.sh` and `bash tools/postgres.sh --jobs 3 --evidence FILE`.

### D-211. An address and a customer have separate allowances

- [D-176](#d-176-listener-budgets-and-temporary-key-retention) gave an address the same allowance as a customer. Customers behind one address, as in a mobile network, share it, so one of them could use it up and the others were refused although
  each kept to its own. `source_read_limit` and `source_write_limit` now state the allowance of an address. They are optional: without them an address has the allowance of one customer, as before, and a value below that is refused at the start.
- The package gives a customer 300 reads and 60 writes a minute, where it gave 600 and 120, and an address eight times that. A customer's page makes about one read every three seconds for each thing that it watches.
- The check of the address still comes before the credential is looked up, so a caller without a credential costs at most 2400 lookups by reads and 480 by writes in a minute, also in one burst. The address keeps a limit, so API-50's promise to each paced customer still ends where the
  combined traffic of an address passes it, as D-176 says. Eight customers at their full allowance now fit.
- Evidence. PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.35.6 and k3s 1.35.8+k3s1, on 2026-12-31, in the environment that [testing.md](testing.md) describes. Each command ended with exit status 0. The raw records stay outside this repository.
  - `cargo test --locked --offline --all-features --lib --bins` at commit `206b0bb`, with `one_customer_does_not_use_up_the_address_of_another` and `the_allowance_of_an_address_is_never_below_that_of_a_customer`.
  - `nix build --offline .#kubernetes-test` at commit `6b589d0`: of 2440 reads from one address through HTTPS, exactly 2400 pass. At `206b0bb` it still expected the 600 of before, and failed.

### D-212. One caller cannot use up the places of the others

Three tables of the service have a fixed size and serve everybody. A review of the code found that one caller could fill each of them.

- **Pending signups (API-41).** An invitation accepted any number of enrolments until its first activation, so one person could take all 64 places for the three days that a signup lives. It now has at most three pending ones, which leaves
  two for replies that were lost. The refusal is `invitation_not_valid`. All three may still pay and become accounts, because a customer who paid must not be left outside.
- **Used admission tokens (API-33).** A token is spent before the invitation is read, so a caller without an invitation could fill the table. Everybody else then read “invalid admission token”, which says do not try again. A full table
  now answers `overloaded` with a constant pause, as DOM-17 has it for a refusal before any transaction, and the token stays good. The package has room for 16,384 tokens a minute, where one address can spend 480.
- **Watched Lightning deposits.** All customers share 32. Whoever has no machine is now refused from the 25th on, so a customer whose machine is in its days of grace can still pay. The package allows a customer four open deposits
  and no longer ten.
- Evidence. PostgreSQL 18.6, Rust 1.97.1, Cargo 1.97.0, Python 3.14.7, Nix 2.35.6, on 2026-12-31 at commit `206b0bb`, in the environment that [testing.md](testing.md) describes. Each command ended with exit status 0. The raw records stay outside this repository.
  - `python3 -B tests/postgres/harness.py --phase regtest --case regtest_lightning --evidence FILE`, against real Lightning nodes: the fourth pending signup of an invitation is refused, a customer without a machine is refused at 24 watched
    deposits, and the same customer gets an invoice as soon as it has a machine.
  - `cargo test --locked --offline --all-features --lib --bins`, with `a_full_table_of_used_codes_is_no_fault_of_the_token`.

### D-213. Auction identity survives the worker

- PRV-26 and PRV-32 use an independent Ed25519 key per operation. The provider's registration is
  named by the operation UUID. The key pair is generated in memory and only the public half is
  uploaded. The worker checks Robot's fingerprint against the public key and acknowledges a
  store write of `ssh_key_fingerprint` before the one permitted order POST. The existing operation
  and machine columns suffice.
- Before the fingerprint write, a restarted worker has proof that it could have uploaded a key
  but could not have sent an order. After that write, a lost reply is resolved only by exact
  fingerprint matching on the auction transaction list. A later worker never retries the POST.
  The offer number supplies no server identity. A ready transaction supplies the server number,
  and the separate direct server read confirms the resource. A direct absence after ready has
  its own visibility window starting at the first ready observation.
- A matching in-process transaction retains the reservation regardless of the negative window.
  A cancelled transaction releases it. The alarm threshold sends the operation to human attention
  while polls continue. The documented transaction history covers 30 days. Incomplete or
  disappearing listings cannot erase a retained positive match.
- PRV-9 and ADR-0056 give a fingerprint no authority over a registration after settlement.
  Robot keys are reported for manual cleanup. If the same live worker received a registration
  acknowledgement and then a certain pre-order refusal, it may delete that temporary key once.

### D-214. The auction has a separate account and a shared server budget

- Robot authenticates to the designated HTTPS origin, recognizes the account by its marker, and
  consults the store for server-write authority. The sender checks every server cancellation,
  including the dated fallback. `untouchable` keeps a foreign server out of the sale gate, and
  bars attribution and cancellation (D-217).
- A sweep takes one account-wide server read regardless of the number of running servers. With
  five servers, one order in delivery and one deletion at work, a 60-second sweep and 120-second
  direct-reconciliation pace budget 60 list reads + 1 pre-order inventory + 30 delete confirmation
  polls + 1 cancellation + 1 read-back + 2 delivery confirmation and constraint reads = 95
  requests per hour across the server paths. A rejected immediate cancellation can add a
  constraint read and one dated POST, bringing this to 97. Polling an in-process transaction
  uses the separately budgeted auction listing. Its 15-second cache limits it to 240 reads an hour.
- The driver also applies a rolling, per-process ceiling of 95 server-family reads before
  reserving the last five of its 100 requests for writes. This leaves half the provider's
  200-per-hour allowance free while the process runs. This local counter resets at process
  restart. The provider's own rate limit is authoritative across restarts.
- Every documented throttle alarms with the account and path. A server-family throttle also
  closes the local auction channel, because a new purchase would consume more server-family
  capacity on that account. The reported interval is stored on the auction channel and reads,
  recovery and previously accepted changes retain their own semantics.

### D-215. Auction terms and cancellation come from current readings

- The driver uses the reference's auction price and per-region add-on fields. It adds the
  hourly prices and adds the monthly limits in eight-decimal fixed-point units. An unreadable
  amount, nonzero fee or missing payable IPv4 add-on makes the offer ineligible. The final direct
  product read requires the accepted region, processor, disk configuration, memory and image,
  and refuses an increase in either price component of the quote.
- The published examples show limited traffic and a generic transaction can have no key listed
  during provisioning. The measured notes identify unlimited 1 Gbit terms as eligible and
  confirm that a placed auction order did return its authorized fingerprint while in process.
  The driver requires the explicit unlimited traffic term and matches only a returned
  fingerprint. Test transactions return cancelled and are absent from history, as measured.
- The provider's local day supplies the auction cancellation bound. PostgreSQL interprets
  permitted-from dates at Berlin midnight and effective day-only dates at the end of the
  Berlin day. Future permitted dates are included in protected runway. A refusal of `now`
  leads to a read of the constraint and a dated request only when
  that read proves an eligible future date. The accepted date survives a failed post-write read.
  A later direct absence stops the meter.

### D-216. RB-A departures and launch limits

- PRV-32 says “Until a driver's own channel passes `CNF-180`, it MUST declare no correlator”.
  RB-A declares and exercises the measured auction fingerprint mechanism in the stand-in so
  recovery can be tested end to end. Production refuses `allow_orders=true`, and this driver has
  made no live call. A separately authorized live verification ends this departure.
- PRV-32 also says “the order MUST name it in `authorized_key[]` beside the caller's keys”.
  Only the throwaway key is forwarded in RB-A. There is no approved caller access to the
  provider's initial system. RB-B must provide customer-key installation before sales.
- PRV-13a says a driver “MUST expose cleanup for every such resource the provider's API can
  delete”. RB-A orders only the Primary IPv4 add-on and observes the included network. It
  reports any surviving known address for manual follow-up. It declares Robot's additional IP
  and subnet cleanup classification without enabling their purchase or a separate cleanup
  mutation. An attachment follow-up must implement and verify cleanup before accepting any
  product that can leave a billable address behind.

### D-217. A ready auction order is attributed by number and main IPv4

- PRV-42/43 and OPS-33 require the retained transaction's number and main IPv4 to agree with
  the direct server read. The driver's untouchable list bars both attribution and cancellation.
  Mismatched identity keeps the create and its reservation open and produces one operation alarm.
  A transaction that later names another number or address is a mismatch too: nothing attaches
  while it does, and the automatic absence of that order is off.
- A keyless non-cancelled row prevents the transaction list from proving absence. Without a
  positive match, the negative window releases the reserve while retaining the exclusion and
  account capacity. From 28 days on, a margin inside the 30-day listing, a missing row proves
  nothing. An order seen in process or matched before keeps its reserve, and a row that is still
  shown or the direct read of its server can settle it; otherwise an operator does. A ready row
  needs an IPv4 before a direct read. A retained ready identity survives omissions and failed
  reads. Multiple transactions with the same fingerprint block attachment and raise the identity
  alarm.
- STO-54 recovery probes use the Berlin offer day. When a restored order licence survives
  without its fingerprint, recovery requires one valid registration named by the exact operation
  and one transaction carrying that fingerprint for the accepted auction product. That recovery
  only reads the order channel.

### D-218. Fund and meter dated cancellation through the accepted instant

- PRV-13 and LDG-38/74 put the accepted instant in the gone settlement before it closes the
  meter. An accepted date stays in force while Robot continues to show the server, until a later
  cancellation is accepted with another date. An account pass leaves a missing server to the
  deletion at work, which brings that date. The direct absence proof still controls when the
  server ceases to count toward the account caps.
- LDG-63 prices the unmetered span through the accepted cancellation instant at the current rate.
  An accepted date and periodic re-derivation can reserve available funds for that span. The
  remaining forward cost updates one `exception_branch` deficiency per machine. It is excluded
  from incurred provider billing, retains its opening rate and clears when the machine is
  confirmed gone. The dated outcome is enabled only for Robot in the shared worker.

### D-219. One address holds only its share of the connections

D-212 left out one more thing that serves everybody: the connections of the customer API. A request
holds its connection for up to five seconds while its body is awaited. Hidden paths and the token
route are not counted against the address before that, so one caller without a credential could
hold all 128.

- An address holds at most an eighth of `PROVISIOND_API_CONNECTIONS` at once, and at least four.
  The place is taken when the headers have been read and given back after the reply. One more
  request is answered 429 at once, and its body is not awaited. The limit needs the address, so it
  starts after the headers: only the HTTPS proxy should reach the port, and it sends whole headers.
- Only a machine creation may send more than 8 KiB. Each customer sends one such body at a time,
  and two are in memory at once for all of them, because a body of 2 MiB can need tens of megabytes
  when it is read. The third is answered `overloaded` and may be sent again. The suspension of a
  customer is still checked after the body, because a repeated request gets its first answer.
- D-212's room for used admission tokens depends on three settings. With real money the start is
  refused when `admission_capacity` is less than all connections can obtain while a token is valid,
  counted for each connection and rounded up, because all may finish their wait together.
- An active customer's default is four open deposits, as the package has it, and no longer ten.

### D-220. A rescue attempt owns an in-memory key

RSC-19 says “the private key MUST be persisted under the configured recovery directory” when
the rescue exit is uncertain. OPS-52 has yet to hand the server over, so there is
no customer machine to recover access to. Each attempt uses a fresh Ed25519 key in memory. A
restart in the installation step starts with a new key and a fresh rescue boot. The rescue
registration can remain at Robot and is identified by its operation and a unique suffix.
Manual registration cleanup follows PRV-9. Any future action on an attached machine requires
the RSC-19 recovery procedure.

The implementation uses russh 0.65.4 with ring, with default features disabled and RSA host-key
support enabled. The host-key callback verifies the algorithm and SHA-256 digest before public-key
authentication. A wrong fingerprint requires a TCP key exchange to detect and never reaches
authentication. Missing pins stop before TCP. The installed start probe completes key exchange
without sending a login. SSH replies are bounded, checked against an exact read-back protocol
and discarded. Robot's successful activation body is discarded without decoding its password.

### D-221. The installer receives the keys before it exits and the seed follows

The rescue implementation uses the measured activation and last-rescue behavior in ADR-0041 and
the Robot notes. The published reference supplies request shape and limits. The measured replies
control pin timing and selection.

In installimage `65350f6`, `get_options.sh` recognizes `-a -c FILE -x HOOK` and registers the executable hook.
`autosetup.sh` reads stdin during its countdown and reopens an editor for invalid configuration.
`functions.sh` reads `SSHKEYS_URL` locally, drops password disabling for an empty key file, and logs
a failed `execute_postinstall_script`. `install.sh` copies authorized keys and saves the config and
log. `report.functions.sh` sends the config and log to the provider. `config.sh` locates the rescue
image inventory. The wrapper closes installer stdin, caps its process group and keeps first-boot
data outside that process even after a nonzero exit.

The guest hook installs cloud-init if needed, keeps networking and SSH keys from the installer,
disables password access and writes an attempt-specific completion marker last. The rescue script
identifies the root filesystem by that marker, writes the root-only NoCloud seed, syncs and mounts
again read-only. It verifies both digests, the marker, the exact authorized-keys file and effective
SSH configuration before writing the hardware clock in UTC. The specification's first-boot VM
verification exercised the seed and cloud-init.

A rehearsal ran this script with installimage `65350f6` on blank disks in virtual machines, from a
Debian 13 rescue system, and started the installed Ubuntu 24.04 from those disks. It covered BIOS
with two SATA disks, UEFI with two NVMe disks, and two disks of unequal size. The
[record](../evidence/robot-rehearsal.md) has the versions, the steps and every result. It found
three faults that the stand-in could not show:

- The installer copies the rescue system's resolver file for the hook with the mask of its caller.
  Under `umask 077` apt's own user could not read it, and the hook failed on an image without
  cloud-init. The installer and the hook now run under `umask 022`, as in the provider's own use.
  The private work directory and the seed keep their own modes. The installer's temporary files,
  among them a copy of the image's shadow file without root's entry, are then readable to other
  users of the rescue system. That system has no user but root and is gone after the reset.
- The installer renews only the types of host key that the image already has. The hook completes
  the set with `ssh-keygen -A`.
- The kernel names drives in the order of its probes, which changed between starts of one machine.
  With unequal disks the script could install on the second port while the BIOS started the first,
  and the system never came up. The script now takes NVMe drives first and then the order of the
  ports, and ignores compressed-memory devices.

The provider's own rescue system and image archive, and real hardware, are pending a live run.

### D-222. Release and late cancellation share the existing charge boundary

OPS-52 keeps the fingerprint, server number and corroborating main IPv4. The same identity
protects ownership while the installation is open. OPS-53 uses the database clock for admission,
the order licence and expiry. The provider sender checks the deadline again at its last send
boundary. Settlement arbitrates with commitment release under the tenant and operation locks.
After expiry, an empty auction history alone leaves the operation open for later attribution.

OPS-52 says “In `cancelling` the engine sends one cancellation of that server and reads until
it is gone.” The pass checks the current server identity before writing the cancellation licence.
Only the live sender can clear its own licence, when the transport or provider proves that the
request never left or was refused. A crash between the write and the send can leave a cancellation
that never left, with no durable proof of that fact.
The pass reads until the server is gone and raises the unresolved-cancellation alarm. A restored
history that may have lost a cancellation licence uses the same read-only disposition after fresh
attribution. An operator compares the provider's records before taking over. Automatic continuation
across that gap requires authoritative provider evidence that distinguishes a request that never
left from one that can still take effect.

After a restart, the pass checks for a boot before applying the start bound. Once it sees the
boot, it records the observation alongside the rescue pins. Direct server reads can then continue
through pacing or an engine restart until settlement or the readiness deadline. An attempt with
no observed start can return to rescue after the boot bound.

An open operation counts in both account caps through delivery and installation. Expiry
and cancellation change the account's exposure only after a settled order outcome or a direct
absence. The reserved customer money returns in full on absence. A delivered server's first
billable unit is recorded as an operator deficiency. After disappearance, the failed purchase
still counts toward the monthly cap through the UTC month of its confirmed absence. Its
operation is retained through that month so housekeeping cannot drop the cost.

### D-223. The offer list leaves out what the account cannot order

`DOM-16` withholds an ordering capability from an account whose `allow_orders` is false, and a create
is then refused with `unsupported`. The offer list did not look at it. A client that takes a payment
before it orders could therefore collect the price of a server that nobody could buy, and a balance
is not paid out. Both list routes now leave out an offer whose `provision_virtual` or
`provision_bare_metal` the account does not declare. `GET /v1/providers` still shows the account with
its capabilities. The choice holds for every kind of offer, because closing the orders of a cloud
account has the same effect. WIR-29 and WIR-30 do not mention the case.

The Kubernetes package let the engine reach only port 443, so no dedicated server could have been
installed from it. The policy now has port 22 of public IPv4 addresses too. IPv6 stays out, because the
engine dials the IPv4 address and a pod can have a public IPv6 one. The machine test reaches such
an address from the engine's pod with the policy in force, and is refused at a private address and
from the other pods.

**Checked 2027-01-01** on `68d05a476f60f73202430f1608815a44589d40ca`, with PostgreSQL 18.6, Rust 1.97.1,
Python 3.14.7, k3s v1.35.8+k3s1 and Nix 2.35.6. Only documents changed after that commit.

| Command | Exit | Evidence |
|---|---:|---|
| `nix develop --command python3 tests/postgres/harness.py --phase w6 --case w6_offer_kinds --evidence <private-evidence>/offer-kinds.json` | 0 | `<private-evidence>/offer-kinds.json`: both routes, for each of the two capabilities |
| `nix build .#kubernetes-test` | 0 | `report.json` of the build output, step "the network policies hold" |
