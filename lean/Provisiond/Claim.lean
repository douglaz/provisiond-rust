import Provisiond.Types
/-! `ADR-0022`'s claim model: the `operations` row as its guards see it, the claim, the worker's
write and the defer as guarded writes, the settlement transaction under `OPS-49`'s
whole-transaction retry, that retry's bound and error classes, and the engine's claim step. The
first **reference model** (`CONTEXT.md`).

`OPS-41`'s original wall-clock gate is read at the claim: `graceDefers` tests `STO-56`'s open
record and `defer` writes its end or the ordinary short delay. The paused check belongs to
`Provisiond.Fence`'s funding branch. `available_at` appears exactly as a written column; nothing
here reads it, and `OPS-8`'s "short delay" is represented by `none`, not a scheduled instant.
The later-bound and later-suspension queue-timing defect (`pv-gip.36`) is therefore outside the
model. Its evidence is `OPS-41`'s short-delay rule and the queue-eligibility traces in
`10-conformance-checklist.md`; manually scheduling a claim cannot refute the former parking.

What the model omits: `OPS-15`'s startup pass, except the generation advance
`superseded_never_commits` models, and `OPS-27`'s resolution writes (made by no
execution; `pv-vwe.5`), `API-58`'s fan-out transition (`pv-vwe.6`), `OPS-11`'s classification of a
provider outcome into the state the worker writes (`Provisiond.Tables`), what reads
`available_at`, how a caller recognises
the error classes `OPS-49` says "are not store errors and do not consume the bound"
(`retryDecision` takes the class as given), the bound on repeating a refused claim (`engineClaim`
claims again from `idle` without counting; `retryDecision` is the answer each such repeat asks
for), and a second engine
beyond `OPS-50`'s generation check, which `superseded_never_commits` models. Otherwise
`OPS-47`'s single engine is assumed, as `OPS-6` says the number "is not a fence against a second
engine". -/

namespace Provisiond.Claim

inductive Status
  | queued | running | succeeded | failed | needsReconciliation
  deriving DecidableEq, Repr

/-- The states `STO-3`'s worker write moves an operation to — "every settled-state write, and a
worker moving its own operation into `needs_reconciliation`". `queued` and `running` are not among
them: the set has no worker write to either, and the type says so rather than a hypothesis.
`needs_reconciliation` is not a settled state (`OPS-3`), which is why this is not named one. -/
inductive Written
  | succeeded | failed | needsReconciliation
  deriving DecidableEq, Repr

def Written.status : Written → Status
  | .succeeded => .succeeded
  | .failed => .failed
  | .needsReconciliation => .needsReconciliation

theorem Written.status_ne_running (s : Written) : s.status ≠ .running := by
  cases s <;> simp [Written.status]

/-- The `operations` row as the guards read it. `record` stands for the columns a worker's write
carries beside the status, abstracted to one value: `STO-3`'s "the written columns are not
distinct from what is being written" compares it. `revision` "strictly increases on every
client-visible change (`API-53`)", and a status change is one. `availableAt` is what `OPS-41`'s
grace deferral writes — "returned to `queued` with `available_at = grace_ends_at` where the
instant is set" — and `none` otherwise; nothing in this model reads it. -/
structure Row where
  status      : Status
  claim       : ClaimNumber
  record      : Nat
  revision    : Nat
  availableAt : Option Nat := none
  deriving DecidableEq, Repr

/-- A worker's write: the state it moves to, the columns it writes, the number it holds. -/
structure WorkerWrite where
  written : Written
  record  : Nat
  mine    : ClaimNumber
  deriving DecidableEq, Repr

/-- The terms `STO-3`'s worker guard gained by dated amendment, each a parameter so that removing
one is a one-token change a witness theorem exercises. `claimTerm` is `claim_number = mine`, on
both branches; `repeatBranch` is the second branch, which "admits the row this same execution's
write already produced". Both are `ADR-0022`'s, 2026-09-12. -/
structure Guards where
  claimTerm    : Bool
  repeatBranch : Bool
  deriving DecidableEq, Repr

/-- `STO-3` as it stands: both terms present. -/
@[req "STO-3"]
def current : Guards := { claimTerm := true, repeatBranch := true }

/-- The row count a conditional write reports (`OPS-22`), with the branch that produced it:
`moved` is one row on the first branch, `repeated` one row on the second, `zeroRows` is
"something that was not this execution moved the operation". -/
inductive WriteResult
  | moved | repeated | zeroRows
  deriving DecidableEq, Repr

/-- The claim term, or `true` where the guard lacks it. -/
def holds (g : Guards) (r : Row) (mine : ClaimNumber) : Bool :=
  !g.claimTerm || r.claim == mine

/-- `STO-3`, the worker's write: guarded on `(id, status = running, claim_number = mine) OR (id,
status = target, claim_number = mine, the written columns are not distinct from what is being
written)`. -/
@[req "STO-3"]
def workerGuard (g : Guards) (r : Row) (w : WorkerWrite) : WriteResult :=
  if r.status == .running && holds g r w.mine then .moved
  else if g.repeatBranch && r.status == w.written.status && holds g r w.mine
      && r.record == w.record then .repeated
  else .zeroRows

/-- The worker's write applied. `revision` advances "only on the first branch". -/
@[req "STO-3"]
def workerWrite (g : Guards) (r : Row) (w : WorkerWrite) : Row :=
  if workerGuard g r w = .moved then
    { r with status := w.written.status, record := w.record, revision := r.revision + 1 }
  else r

/-- `STO-3`'s fifth guarded write, `OPS-8`'s defer: `running` back to `queued`, guarded on `(id,
status = running, claim_number = mine)`. Zero rows means "already deferred or already claimed
again; the worker moves on". `availableAt` is the instant the write carries where it is
`OPS-41`'s grace deferral, and `none` for `OPS-8`'s own "short delay". -/
@[req "OPS-8"]
def defer (g : Guards) (r : Row) (mine : ClaimNumber) (availableAt : Option Nat := none) : Row :=
  if r.status == .running && holds g r mine then
    { r with status := .queued, revision := r.revision + 1, availableAt := availableAt }
  else r

/-- `STO-56`'s open restore record as a claim reads it: `grace_ends_at`, which `STO-56` says "is
null until step (3) of `STO-54`'s procedure is marked". The arithmetic that writes it is
`Provisiond.Restore`'s; this is the instant, given. -/
structure RestoreRecord where
  graceEndsAt : Option Nat
  deriving DecidableEq, Repr

/-- Replay abstraction: a finite list of half-open currency outage spans, in natural time
units. These are effective rate-absence intervals reconstructed from `STO-49`, not raw
observations sorted by `observed_at`, and not subject records. Overlaps are a union, not summed.
Replay, left-edge retention, timestamp precision and correspondence with real observations are
assumptions of the model, not proved here. In particular a return means the qualifying window,
not merely receipt of an observation. -/
abbrev RateHistory := List (Nat × Nat)

/-- Whether this unit of time has a rate in the replayed history. -/
def ratePresent (history : RateHistory) (t : Nat) : Bool :=
  !history.any (fun (a, b) => a ≤ t && t < b)

/-- Rate-present time in `[start, start + duration)`. Each unit contributes at most once,
including across overlapping outage spans. No accumulated duration is supplied or persisted. -/
@[req "OPS-41"]
def rateTime (history : RateHistory) (start : Nat) : Nat → Nat
  | 0 => 0
  | n + 1 => rateTime history start n + if ratePresent history (start + n) then 1 else 0

@[req "OPS-41"]
theorem rateTime_le (history : RateHistory) (start n : Nat) :
    rateTime history start n ≤ n := by
  induction n with
  | zero => simp [rateTime]
  | succ n ih => simp only [rateTime]; split <;> omega

/-- Splitting any finite pattern changes neither its total nor the contribution of a segment:
flapping does not reset the clock or count a segment twice. -/
@[req "OPS-41"]
theorem rateTime_add (history : RateHistory) (start a b : Nat) :
    rateTime history start (a + b) =
      rateTime history start a + rateTime history (start + a) b := by
  induction b with
  | zero => simp [rateTime]
  | succ b ih => simp [rateTime, ih, Nat.add_assoc]

@[req "OPS-41"]
theorem rateTime_no_outage (start n : Nat) : rateTime [] start n = n := by
  induction n with
  | zero => rfl
  | succ n ih => simp [rateTime, ratePresent, ih]

/-- The original wall-clock deferral's instant. Null means the ordinary short delay. -/
@[req "OPS-41"]
def graceAvailableAt (record : Option RestoreRecord) : Option Nat :=
  record.bind (·.graceEndsAt)

/-- `OPS-41`: "A claim made while a restore record is open and its `grace_ends_at` is null or in
the future defers, and writes no fence". No rate or suspension input narrows this gate. -/
@[req "OPS-41"]
def graceDefers (record : Option RestoreRecord) (now : Nat) : Bool :=
  match record with
  | none => false
  | some r => match r.graceEndsAt with
    | none => true
    | some t => now < t

/-- The wall-clock gate's complete scope, independent of the later funding decision. -/
@[req "OPS-41"]
theorem graceDefers_wall_only (record : Option RestoreRecord) (now : Nat) :
    graceDefers record now = true ↔
      ∃ r, record = some r ∧ (r.graceEndsAt = none ∨ ∃ t, r.graceEndsAt = some t ∧ now < t) := by
  cases record <;> simp [graceDefers]
  rename_i r; cases r.graceEndsAt <;> simp

/-- `OPS-5`, `OPS-6`: the claim marks `running`, increments the number and returns it to the
worker, in one indivisible step. `admitted = false` is the claim `STO-51`'s index refuses
(`OPS-8`), which "never left `queued` and does not advance the number". -/
@[req "OPS-6"]
def claim (admitted : Bool) (r : Row) : Row × Option ClaimNumber :=
  if admitted && r.status == .queued then
    let n : ClaimNumber := ⟨r.claim.n + 1⟩
    ({ r with status := .running, claim := n, revision := r.revision + 1 }, some n)
  else (r, none)

/-! ## The claim term -/

/-- With the claim term, a worker's write carrying a number the row does not hold is inert. -/
@[req "OPS-6"]
theorem stale_write_inert (g : Guards) (hg : g.claimTerm = true) (r : Row) (w : WorkerWrite)
    (h : r.claim ≠ w.mine) : workerWrite g r w = r := by
  simp [workerWrite, workerGuard, holds, hg, h]

/-- With the claim term, a defer carrying a number the row does not hold is inert. -/
@[req "OPS-8"]
theorem stale_defer_inert (g : Guards) (hg : g.claimTerm = true) (r : Row) (mine : ClaimNumber)
    (h : r.claim ≠ mine) : defer g r mine = r := by
  simp [defer, holds, hg, h]

/-- `OPS-6`'s firing case, over every row and write: after a later claim, every write of every
earlier holder — worker write or defer — is inert, because the claim's number is strictly above
any number an earlier execution was returned. -/
@[req "OPS-6"]
theorem later_claim_makes_earlier_writes_inert (g : Guards) (hg : g.claimTerm = true) (r : Row)
    (hq : r.status = .queued) (w : WorkerWrite) (earlier : w.mine.n ≤ r.claim.n) :
    workerWrite g (claim true r).1 w = (claim true r).1 ∧
    defer g (claim true r).1 w.mine = (claim true r).1 := by
  have hne : (claim true r).1.claim ≠ w.mine := by
    simp only [claim, hq]
    intro h
    have := congrArg ClaimNumber.n h
    simp at this
    omega
  exact ⟨stale_write_inert g hg _ w hne, stale_defer_inert g hg _ w.mine hne⟩

/-- A refused claim does not advance the number (`OPS-6`). -/
@[req "OPS-6"]
theorem refused_claim_advances_nothing (r : Row) : claim false r = (r, none) := by
  simp [claim]

/-- Nor does a claim on a row that is not `queued`: `OPS-6` says the claim "MUST select the oldest
`queued` operation", so a `running` row is never claimed again while it runs. -/
@[req "OPS-6"]
theorem claim_needs_queued (r : Row) (h : r.status ≠ .queued) : claim true r = (r, none) := by
  simp [claim, h]

/-! ## The repeat branch -/

theorem workerGuard_moved_iff (g : Guards) (r : Row) (w : WorkerWrite) :
    workerGuard g r w = .moved ↔ r.status = .running ∧ holds g r w.mine = true := by
  unfold workerGuard; split <;> (try split) <;> simp_all

theorem workerWrite_of_moved (g : Guards) (r : Row) (w : WorkerWrite)
    (hm : workerGuard g r w = .moved) :
    workerWrite g r w =
      { r with status := w.written.status, record := w.record, revision := r.revision + 1 } := by
  simp [workerWrite, hm]

/-- `OPS-22`: "A repeated write after a lost reply (`OPS-49`) affects one row and changes
nothing, and is success." The row after a worker's write, `revision` included, is a fixed point
of that same write, with or without the repeat branch: the branch decides what the worker is
told, not what the row becomes. -/
@[req "OPS-22"]
theorem repeat_changes_nothing (g : Guards) (r : Row) (w : WorkerWrite) :
    workerWrite g (workerWrite g r w) w = workerWrite g r w := by
  have hs := w.written.status_ne_running
  by_cases hm : workerGuard g r w = .moved
  · rw [workerWrite_of_moved g r w hm]
    have : workerGuard g
        { r with status := w.written.status, record := w.record, revision := r.revision + 1 } w
        ≠ .moved := by
      simp [workerGuard_moved_iff, hs]
    simp [workerWrite, this]
  · simp [workerWrite, hm]

/-- With the repeat branch, the repeat of a write that moved the row is one row: `repeated`. -/
@[req "STO-3"]
theorem repeat_admitted (g : Guards) (hb : g.repeatBranch = true) (r : Row) (w : WorkerWrite)
    (hm : workerGuard g r w = .moved) : workerGuard g (workerWrite g r w) w = .repeated := by
  have hs := w.written.status_ne_running
  have hh := ((workerGuard_moved_iff g r w).mp hm).2
  rw [workerWrite_of_moved g r w hm]
  unfold workerGuard; split <;> (try split) <;> simp_all [holds]

/-- Without it, the repeat of the worker's own write is zero rows, which `OPS-22` reads as
"something that was not this execution moved the operation" — the engine exits on its own commit.
The pair, for the branch `ADR-0022` added. -/
@[req "STO-3"]
theorem repeat_refused_without_branch (g : Guards) (hb : g.repeatBranch = false) (r : Row)
    (w : WorkerWrite) (hm : workerGuard g r w = .moved) :
    workerGuard g (workerWrite g r w) w = .zeroRows := by
  have hs := w.written.status_ne_running
  rw [workerWrite_of_moved g r w hm]
  unfold workerGuard; split <;> (try split) <;> simp_all

/-! ## The transaction and its retry -/

/-- A settlement transaction: the guarded status write, then the money writes (`STO-28`,
`STO-45`, `OPS-27`'s rows) abstracted to the amounts they post. The status write is first by
construction. -/
structure Txn where
  status : WorkerWrite
  money  : List Int
  deriving Repr

/-- The store as the transaction sees it: the row and the ledger's posted total. -/
structure Store where
  row    : Row
  ledger : Int
  deriving DecidableEq, Repr

/-- `STO-3`: "The guarded status write precedes every money write in the transaction and
short-circuits the rest" — the money writes run on the first branch only. On the second branch the
transaction is the one this execution already committed, and it "changes nothing". -/
@[req "STO-3"]
def runTxn (g : Guards) (s : Store) (t : Txn) : Store × WriteResult :=
  match workerGuard g s.row t.status with
  | .moved => ({ row := workerWrite g s.row t.status, ledger := s.ledger + t.money.sum }, .moved)
  | res => (s, res)

/-- One try at the transaction under one store outcome. `refused` rolled back and said so;
`committed false` is the durable commit whose reply died in transport, so the store moved and the
worker learned nothing; a promotion can undo it if the standby had not yet flushed it, and every
process restarts across that (`STO-54`); `committed true` is the ordinary case. -/
def tryOnce (g : Guards) (s : Store) (t : Txn) : StoreOutcome → Store × Option WriteResult
  | .refused => (s, none)
  | .committed false => ((runTxn g s t).1, none)
  | .committed true => let (s', res) := runTxn g s t; (s', some res)

/-- `OPS-49`: "the component MUST repeat the **whole transaction** ... for a stated bound". The
list is the outcomes the store deals the tries that ran, and running out of it is `none`: the
worker learned nothing and the engine exits. Any list is admitted here; `retryPlan` computes which
tries the bound lets run, and `retryBounded` runs this function over them. What the store holds
then is whatever the tries committed — after a lost reply on the last try the row is written and
the money posted once (`exhaustion_after_lost_reply`, in the witnesses), so `OPS-49`'s "the
outcome in hand is thrown away and `OPS-15` classifies the row as interrupted" describes the
tries that never committed. The provider call is not in this loop by construction: `t.status` is
the outcome already in hand, and nothing here calls anything. -/
@[req "OPS-49"]
def retryWhole (g : Guards) (s : Store) (t : Txn) :
    List StoreOutcome → Store × Option WriteResult
  | [] => (s, none)
  | o :: os =>
    match tryOnce g s t o with
    | (s', some res) => (s', some res)
    | (s', none) => retryWhole g s' t os

/-- The alternative `OPS-49` prohibits — "never the last failed statement" — made definable so it
can be refuted rather than assumed. After a lost reply the worker re-issues the statement that
was in flight, the last money write, alone on a fresh connection, and reports done. A refused
try repeats the whole transaction here, which is generous to the alternative: nothing landed, so
nothing distinguishes the two on that path. -/
def retryLast (g : Guards) (s : Store) (t : Txn) :
    List StoreOutcome → Store × Option WriteResult
  | [] => (s, none)
  | .refused :: os => retryLast g s t os
  | .committed true :: _ => let (s', res) := runTxn g s t; (s', some res)
  | .committed false :: _ =>
    let s' := (runTxn g s t).1
    ({ s' with ledger := s'.ledger + t.money.getLastD 0 }, some .moved)

theorem retryWhole_fixed (g : Guards) (s : Store) (t : Txn) (os : List StoreOutcome)
    (h : workerGuard g s.row t.status ≠ .moved) : (retryWhole g s t os).1 = s := by
  induction os with
  | nil => rfl
  | cons o os ih =>
    have hrun : runTxn g s t = (s, workerGuard g s.row t.status) := by
      unfold runTxn; split <;> simp_all
    cases o with
    | refused => simpa [retryWhole, tryOnce] using ih
    | committed acked => cases acked <;> simp [retryWhole, tryOnce, hrun, ih]

/-- `OPS-49` under `STO-3`: across every sequence of store outcomes, the money posts once or not
at all — never twice. The status term alone gives this: once the row has moved it is no longer
`running`, so no later try takes the first branch and the status write short-circuits the money
writes. The repeat branch is not needed for it; that branch decides whether the worker is told
`repeated` or `zeroRows` (`repeat_admitted`, `repeat_refused_without_branch`). -/
@[req "OPS-49"]
theorem posts_at_most_once (g : Guards) (s : Store) (t : Txn) (os : List StoreOutcome) :
    (retryWhole g s t os).1.ledger = s.ledger ∨
    (retryWhole g s t os).1.ledger = s.ledger + t.money.sum := by
  by_cases hm : workerGuard g s.row t.status = .moved
  · have hrun : runTxn g s t =
        ({ row := workerWrite g s.row t.status, ledger := s.ledger + t.money.sum }, .moved) := by
      simp [runTxn, hm]
    have hafter : ∀ os', (retryWhole g
        { row := workerWrite g s.row t.status, ledger := s.ledger + t.money.sum } t os').1.ledger =
        s.ledger + t.money.sum := by
      intro os'
      have hfix := retryWhole_fixed g
        { row := workerWrite g s.row t.status, ledger := s.ledger + t.money.sum } t os'
        (by simp [workerWrite_of_moved g _ _ hm, workerGuard_moved_iff,
                  t.status.written.status_ne_running])
      rw [hfix]
    induction os with
    | nil => left; rfl
    | cons o os ih =>
      cases o with
      | refused => simpa [retryWhole, tryOnce] using ih
      | committed acked => cases acked <;> simp [retryWhole, tryOnce, hrun, hafter]
  · left; rw [retryWhole_fixed g s t os hm]

/-- The prohibited alternative double-posts: a durable commit whose reply was lost, then the last
statement re-issued alone, posts the transaction's total and its last amount again. -/
@[req "OPS-49"]
theorem retryLast_double_posts (g : Guards) (s : Store) (t : Txn)
    (hm : workerGuard g s.row t.status = .moved) :
    (retryLast g s t [.committed false]).1.ledger =
      s.ledger + t.money.sum + t.money.getLastD 0 := by
  simp [retryLast, runTxn, hm]

/-! ## The bound and the error classes

`retryDecision` is the one decision `OPS-49`'s loop takes after a try that was not acknowledged. It
is total, reads a class, two durations and a stop, and has no proof argument, so an implementation
can call the compiled function. Durations are naturals in any one unit. The caller classifies the
error; that classification, the clock and the length of the pause are implementation obligations. -/

/-- What a try that was not acknowledged met. `storeError` is `OPS-49`'s: a statement timeout, a
lock timeout, or one of the "Ordinary checkout, connection and connection-check failures". A
`lostReply` may or may not have committed. `uniqueOnRepeat` is `OPS-49`'s "A unique violation on a
repeat is the repeat landing on its own earlier commit"; a violation on a first try, or on a repeat
none of whose earlier tries can have committed, is not one, and `OPS-49` does not say what it is.
`superseded` is the refused generation check (`OPS-50`), and `lostClaimReply` the claim's own lost
reply. -/
inductive RetryClass
  | storeError | lostReply | serialization | uniqueOnRepeat | superseded | lostClaimReply
  deriving DecidableEq, Repr

/-- `landed` ends the loop with the transaction committed by an earlier try. `exit` ends it with
the engine exiting non-zero. -/
inductive RetryDecision
  | repeatNow | repeatAfterPause | landed | exit
  deriving DecidableEq, Repr

def RetryDecision.repeats : RetryDecision → Bool
  | .repeatNow | .repeatAfterPause => true
  | .landed | .exit => false

/-- The rules of `OPS-49` a witness turns off one at a time. `bounded` is the bound itself;
`excludeStandby` leaves the observed standby wait out of it; `freeSerialization` repeats a
serialization failure at once and uncharged; `generationRefusal` never repeats a refused generation
check. With either of the last two off, its class is handled as a store error. -/
structure RetryGuards where
  bounded           : Bool
  excludeStandby    : Bool
  freeSerialization : Bool
  generationRefusal : Bool
  deriving DecidableEq, Repr

/-- `OPS-49` as it stands. -/
@[req "OPS-49"]
def currentRetry : RetryGuards := {
    bounded := true,
    excludeStandby := true,
    freeSerialization := true,
    generationRefusal := true }

/-- Whether a try that met this class counts against the bound. `OPS-49` says "Constraint
violations and serialization failures are not store errors", and a refused generation check "is not
a store error". -/
@[req "OPS-49"]
def RetryClass.consumes (g : RetryGuards) : RetryClass → Bool
  | .storeError | .lostReply | .lostClaimReply => true
  | .serialization => !g.freeSerialization
  | .uniqueOnRepeat => false
  | .superseded => !g.generationRefusal

/-- The time spent against the bound after one try. `elapsed` is the whole try without the pause
that follows it. `OPS-49` counts "connection, execution, commit, read-back and backoff together", and
the loop adds the pause itself (`retryPlan`), so a pause inside `elapsed` would count twice.
`standby` is the part of `elapsed` observed waiting for
the synchronous standby on the sent COMMIT, which `OPS-49` says accounting "MUST exclude". A wait
that was not observed is not in `standby`, so it counts: `OPS-49` says "Standby wait the observer
could not sample MAY count against the bound". -/
@[req "OPS-49"]
def retryCharge (g : RetryGuards) (c : RetryClass) (spent elapsed standby : Nat) : Nat :=
  if c.consumes g then spent + (elapsed - if g.excludeStandby then standby else 0) else spent

/-- The decision after a try that was not acknowledged. `spent` already holds that try's charge.
`laterStop` is `OPS-21`'s "A later stop, one arriving after the stop being recorded and before that
record lands"; no other stop is passed here, and a lost lock connection is not one. After
`repeatAfterPause` the caller waits, adds the pause to `spent` and asks again: `exit` ends the loop,
and any other answer starts the next try. -/
@[req "OPS-49"]
def retryDecision (g : RetryGuards) (c : RetryClass) (spent bound : Nat) (laterStop : Bool) :
    RetryDecision :=
  let store := if laterStop || (g.bounded && decide (bound ≤ spent)) then .exit
    else .repeatAfterPause
  match c with
  | .storeError | .lostReply => store
  | .serialization =>
    if g.freeSerialization then (if laterStop then .exit else .repeatNow) else store
  | .uniqueOnRepeat => .landed
  | .superseded => if g.generationRefusal then .exit else store
  | .lostClaimReply => .exit

/-- Once the bound is spent nothing repeats, except the serialization failure, which `OPS-49` puts
among the errors that "do not consume the bound". -/
@[req "OPS-49"]
theorem no_repeat_past_bound (g : RetryGuards) (hb : g.bounded = true) (c : RetryClass)
    (hc : c ≠ .serialization) (spent bound : Nat) (h : bound ≤ spent) (stop : Bool) :
    (retryDecision g c spent bound stop).repeats = false := by
  cases c <;> simp_all [retryDecision, RetryDecision.repeats]

/-- No early exit: with time left and no later stop, a store error or a lost reply repeats. -/
@[req "OPS-49"]
theorem store_error_repeats_with_time_left (g : RetryGuards) (c : RetryClass)
    (hc : c = .storeError ∨ c = .lostReply) (spent bound : Nat) (h : spent < bound) :
    retryDecision g c spent bound false = .repeatAfterPause := by
  rcases hc with rfl | rfl <;> simp [retryDecision, Nat.not_le.mpr h]

/-- `OPS-49` says "A refused generation check (`OPS-50`) is not a store error and is never
repeated." -/
@[req "OPS-49"]
theorem generation_refusal_exits (g : RetryGuards) (hg : g.generationRefusal = true)
    (spent bound : Nat) (stop : Bool) :
    retryDecision g .superseded spent bound stop = .exit := by
  simp [retryDecision, hg]

/-- `OPS-49` says "A lost reply on the claim itself is fatal, not retried blind." No guard and no
time left changes it. `engineClaim` takes the same exit. -/
@[req "OPS-49"]
theorem lost_claim_reply_never_repeats (g : RetryGuards) (spent bound : Nat) (stop : Bool) :
    retryDecision g .lostClaimReply spent bound stop = .exit := rfl

/-- After a later stop nothing repeats, a serialization failure included. -/
@[req "OPS-49"]
theorem later_stop_never_repeats (g : RetryGuards) (c : RetryClass) (spent bound : Nat) :
    (retryDecision g c spent bound true).repeats = false := by
  cases c <;> simp [retryDecision, RetryDecision.repeats] <;> split <;> rfl

/-- An unobserved standby wait can only add to the time spent, never remove from it. -/
@[req "OPS-49"]
theorem unsampled_wait_only_adds (g : RetryGuards) (c : RetryClass)
    (spent elapsed sampled wait : Nat) (h : sampled ≤ wait) :
    retryCharge g c spent elapsed wait ≤ retryCharge g c spent elapsed sampled := by
  unfold retryCharge
  split
  · split <;> omega
  · exact Nat.le_refl _

/-! ### The loop built from the decision -/

/-- What one try of the loop did. `lostReply durable` carries the store's fact, which the decision
does not see. A claim is not in this loop, so its lost reply is not a value here. -/
inductive TryResult
  | acknowledged
  | storeError
  | lostReply (durable : Bool)
  | serialization
  | uniqueOnRepeat
  | superseded
  deriving DecidableEq, Repr

def TryResult.retryClass : TryResult → Option RetryClass
  | .acknowledged => none
  | .storeError => some .storeError
  | .lostReply _ => some .lostReply
  | .serialization => some .serialization
  | .uniqueOnRepeat => some .uniqueOnRepeat
  | .superseded => some .superseded

/-- What the store did in that try, for `retryWhole`. A lost reply that did not commit left the
store as a refused try does. The last three changed nothing and are not `StoreOutcome` values. -/
def TryResult.outcomes : TryResult → List StoreOutcome
  | .acknowledged => [.committed true]
  | .storeError | .lostReply false => [.refused]
  | .lostReply true => [.committed false]
  | .serialization | .uniqueOnRepeat | .superseded => []

/-- One try with its times, and whether a later stop had arrived when it ended or by the end of the
pause after it. `elapsed` and `pause` do not overlap. -/
structure RetryTry where
  result         : TryResult
  elapsed        : Nat := 1
  standby        : Nat := 0
  pause          : Nat := 0
  stopped        : Bool := false
  stoppedInPause : Bool := false
  deriving DecidableEq, Repr

/-- How the loop ends. `acknowledged` says that the store's reply arrived, whether or not a stop had
arrived by then: no decision is left to take. How a stop's record ends is `Provisiond.StopRecord`'s.
`unfinished` is a sequence that ends while the loop would still repeat. -/
inductive RetryEnding
  | acknowledged | landed | exited | unfinished
  deriving DecidableEq, Repr

structure RetryPlan where
  outcomes : List StoreOutcome
  ending   : RetryEnding
  spent    : Nat
  deriving DecidableEq, Repr

/-- The tries that run, chosen by `retryDecision` alone, with the store's outcomes for them. The
bound is read between tries: a try that began with time left runs to its own end, which `STO-7`'s
timeouts limit. -/
@[req "OPS-49"]
def retryPlan (g : RetryGuards) (bound : Nat) : Nat → List RetryTry → RetryPlan
  | spent, [] => ⟨[], .unfinished, spent⟩
  | spent, t :: ts =>
    let next (at_ : Nat) : RetryPlan :=
      let rest := retryPlan g bound at_ ts
      { rest with outcomes := t.result.outcomes ++ rest.outcomes }
    match t.result.retryClass with
    | none => ⟨t.result.outcomes, .acknowledged, spent⟩
    | some c =>
      let spent := retryCharge g c spent t.elapsed t.standby
      match retryDecision g c spent bound t.stopped with
      | .exit => ⟨t.result.outcomes, .exited, spent⟩
      | .landed => ⟨t.result.outcomes, .landed, spent⟩
      | .repeatNow => next spent
      | .repeatAfterPause =>
        if retryDecision g c (spent + t.pause) bound t.stoppedInPause = .exit then
          ⟨t.result.outcomes, .exited, spent + t.pause⟩
        else next (spent + t.pause)

/-- The bounded loop on the store: `retryWhole` over the tries the plan lets run. -/
@[req "OPS-49"]
def retryBounded (rg : RetryGuards) (bound : Nat) (g : Guards) (s : Store) (t : Txn)
    (ts : List RetryTry) : Store × RetryEnding :=
  let plan := retryPlan rg bound 0 ts
  ((retryWhole g s t plan.outcomes).1, plan.ending)

/-- `posts_at_most_once` for the bounded loop: whatever each try meets, and whatever the guards,
the money posts once or not at all. -/
@[req "OPS-49"]
theorem bounded_posts_at_most_once (rg : RetryGuards) (bound : Nat) (g : Guards) (s : Store)
    (t : Txn) (ts : List RetryTry) :
    (retryBounded rg bound g s t ts).1.ledger = s.ledger ∨
    (retryBounded rg bound g s t ts).1.ledger = s.ledger + t.money.sum :=
  posts_at_most_once g s t _

/-- `retryWhole_fixed` for the bounded loop: a row the guard does not move stays as it is. -/
@[req "OPS-49"]
theorem bounded_fixed (rg : RetryGuards) (bound : Nat) (g : Guards) (s : Store) (t : Txn)
    (ts : List RetryTry) (h : workerGuard g s.row t.status ≠ .moved) :
    (retryBounded rg bound g s t ts).1 = s :=
  retryWhole_fixed g s t _ h

/-- The worker learns a result exactly when the plan ends acknowledged. -/
@[req "OPS-49"]
theorem bounded_reply_iff (rg : RetryGuards) (bound : Nat) (g : Guards) (t : Txn)
    (ts : List RetryTry) (spent : Nat) (s : Store) :
    (retryWhole g s t (retryPlan rg bound spent ts).outcomes).2.isSome = true ↔
      (retryPlan rg bound spent ts).ending = .acknowledged := by
  induction ts generalizing spent s with
  | nil => simp [retryPlan, retryWhole]
  | cons a ts ih =>
    obtain ⟨r, e, w, p, st, sp⟩ := a
    cases r with
    | lostReply d =>
      cases d <;> simp only [retryPlan, TryResult.retryClass, TryResult.outcomes] <;> split <;>
        (try split) <;> simp [retryWhole, tryOnce, ih]
    | _ =>
      simp only [retryPlan, TryResult.retryClass, TryResult.outcomes] <;> (try split) <;>
        (try split) <;> simp [retryWhole, tryOnce, ih]

/-- A serialization failure met with no later stop. -/
def RetryTry.freeRepeat (t : RetryTry) : Bool := t.result == .serialization && !t.stopped

theorem retryPlan_free (g : RetryGuards) (hg : g.freeSerialization = true) (bound spent : Nat)
    (t : RetryTry) (ht : t.freeRepeat = true) (ts : List RetryTry) :
    retryPlan g bound spent (t :: ts) = retryPlan g bound spent ts := by
  obtain ⟨r, e, w, p, st, sp⟩ := t
  obtain ⟨hr, hs⟩ : r = .serialization ∧ st = false := by simpa [RetryTry.freeRepeat] using ht
  subst hr hs
  simp [retryPlan, TryResult.retryClass, TryResult.outcomes, retryDecision, retryCharge,
    RetryClass.consumes, hg]

/-- Serialization failures hide nothing from the bound: removing every one of them leaves the same
tries, the same ending and the same time spent. A store error among them is therefore charged and
decided as if they had not happened. -/
@[req "OPS-49"]
theorem serialization_hides_nothing (g : RetryGuards) (hg : g.freeSerialization = true)
    (bound spent : Nat) (ts : List RetryTry) :
    retryPlan g bound spent ts = retryPlan g bound spent (ts.filter (!·.freeRepeat)) := by
  induction ts generalizing spent with
  | nil => rfl
  | cons a ts ih =>
    by_cases hf : a.freeRepeat = true
    · rw [retryPlan_free g hg bound spent a hf ts, List.filter_cons_of_neg (by simp [hf]), ih]
    · rw [List.filter_cons_of_pos (by simp [hf])]
      simp only [retryPlan, ← ih]

/-- A store error that spends the bound ends the loop after any run of serialization failures, and
no later try runs. -/
@[req "OPS-49"]
theorem store_error_past_bound_ends (g : RetryGuards) (hg : g.freeSerialization = true)
    (hb : g.bounded = true) (bound spent n elapsed : Nat) (h : bound ≤ spent + elapsed)
    (ts : List RetryTry) :
    retryPlan g bound spent
        (List.replicate n { result := .serialization } ++ { result := .storeError, elapsed } :: ts) =
      ⟨[.refused], .exited, spent + elapsed⟩ := by
  induction n with
  | zero =>
    simp [retryPlan, TryResult.retryClass, TryResult.outcomes, retryDecision, retryCharge,
      RetryClass.consumes, hb, h]
  | succ n ih =>
    rw [List.replicate_succ, List.cons_append, retryPlan_free g hg bound spent _ rfl]
    exact ih

/-- Where every try takes some time beyond its observed standby wait, at most `bound` tries reach
the store's outcome list. -/
@[req "OPS-49"]
theorem bounded_tries (g : RetryGuards) (hb : g.bounded = true) (hs : g.excludeStandby = true)
    (bound spent : Nat) (ts : List RetryTry) (ht : ∀ t ∈ ts, t.standby < t.elapsed)
    (h : spent < bound) :
    (retryPlan g bound spent ts).outcomes.length + spent ≤ bound := by
  induction ts generalizing spent with
  | nil => simp [retryPlan]; omega
  | cons a ts ih =>
    have ha := ht a (by simp)
    have ih := fun k => ih k (fun t m => ht t (by simp [m]))
    obtain ⟨r, e, w, p, st, sp⟩ := a
    simp only at ha
    cases r <;>
      simp only [retryPlan, TryResult.retryClass, TryResult.outcomes, retryDecision, retryCharge,
        RetryClass.consumes, hb, hs, Bool.true_and] <;>
      grind

/-- `OPS-49` puts no limit on a run of serialization failures alone: however long the run, the loop
is still repeating and has spent nothing. A stop's record has its own bound, which counts them
(`Provisiond.StopRecord.serialization_exhausts`). -/
@[req "OPS-49"]
theorem serialization_run_unbounded (g : RetryGuards) (hg : g.freeSerialization = true)
    (bound spent n : Nat) :
    retryPlan g bound spent (List.replicate n { result := .serialization }) =
      ⟨[], .unfinished, spent⟩ := by
  induction n with
  | zero => rfl
  | succ n ih =>
    rw [List.replicate_succ, retryPlan_free g hg bound spent _ rfl]
    exact ih

/-! ## The claim's own lost reply -/

/-- The engine's claim state: between claims, holding a number, or exited for the supervisor. -/
inductive Engine
  | idle | holding (n : ClaimNumber) | exited
  deriving DecidableEq, Repr

/-- `OPS-49`: "A lost reply on the claim itself is fatal, not retried blind." A refused claim
rolled back and the engine claims again from `idle`; a lost reply leaves a `running` row whose
number no worker holds — "a claim repeated after a lost reply strands a `running` row with no
worker, which `OPS-15` says 'nothing but a restart can' do" — and the engine exits. -/
@[req "OPS-49"]
def engineClaim (r : Row) : StoreOutcome → Row × Engine
  | .refused => (r, .idle)
  | .committed false => ((claim true r).1, .exited)
  | .committed true =>
    match claim true r with
    | (r', some n) => (r', .holding n)
    | (r', none) => (r', .idle)

/-- The shipped generation check, separate from the worker's claim-number guards.
`OPS-50` requires the transaction to "compare it for equality with the value the engine's own
startup pass wrote". Tokens abstract UUIDs and are compared only for equality. -/
@[req "OPS-50"]
def currentGenerationCheck : Bool := true

/-- The engine's step checks the generation before any claim.
`OPS-50` requires every checked transaction to "MUST read `STO-59`'s row `FOR SHARE` as its first
statement". A mismatch returns the unchanged row and the exited engine, before the claim guard
can produce any row-count outcome (`OPS-22`).
Only `idle` claims. `exited` has no successor but itself, so no claim
follows a lost reply on a claim: there is no transition out of `exited` for one to be. -/
@[req "OPS-50"]
def engineStep (generationCheck : Bool) (mine generation : Nat)
    (e : Engine) (r : Row) (o : StoreOutcome) : Row × Engine :=
  if generationCheck && mine != generation then (r, .exited) else
    match e with
    | .idle => engineClaim r o
    | .holding n => (r, .holding n)
    | .exited => (r, .exited)

/-- A lost reply on the claim is a transition to `exited`, and the row it strands is `running`.
The single-engine case supplies its own generation on both sides of the equality check. -/
@[req "OPS-49"]
theorem lost_claim_reply_exits (generationCheck : Bool) (generation : Nat)
    (r : Row) (hq : r.status = .queued) :
    (engineStep generationCheck generation generation .idle r (.committed false)).2 = .exited ∧
    (engineStep generationCheck generation generation .idle r (.committed false)).1.status = .running := by
  simp [engineStep, engineClaim, claim, hq]

/-- No claim follows the exit: `exited` is absorbing under every outcome. -/
@[req "OPS-49"]
theorem exited_never_claims (generationCheck : Bool) (mine generation : Nat)
    (r : Row) (o : StoreOutcome) :
    engineStep generationCheck mine generation .exited r o = (r, .exited) := by
  unfold engineStep
  split <;> rfl

/-- After an advance chooses a different token, the checked engine commits no claim and exits.
The guard's refused/admitted pair is completed by `superseded_commits_without_check` in the
witnesses. No lock interleaving or UUID generator is modeled here; the inputs are the engine's
own token and the row token read while holding the transaction's share lock.
`OPS-50` says "A mismatch is not a store error (`OPS-49`) and is never repeated." -/
@[req "OPS-50"]
theorem superseded_never_commits (generationCheck : Bool) (enabled : generationCheck = true)
    (mine generation : Nat) (different : mine ≠ generation)
    (e : Engine) (r : Row) (o : StoreOutcome) :
    engineStep generationCheck mine generation e r o = (r, .exited) := by
  simp [engineStep, enabled, different]

end Provisiond.Claim
