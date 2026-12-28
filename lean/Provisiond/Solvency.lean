import Provisiond.Req
import Provisiond.Types
import Provisiond.Meter
import Provisiond.Ledger
import Provisiond.Tables
import Provisiond.WalHistory
import Provisiond.Runway

/-! Multi-tenant solvency, unseen billing, failover exposure and the recovery close, in one machine
(`LDG-9`, `LDG-16`, `LDG-31`, `LDG-32`, `LDG-33`, `LDG-35`, `LDG-39`, `LDG-62`, `LDG-64`, `LDG-66`,
`LDG-67`, `OPS-27`, `OPS-33`, `OPS-36`, `OPS-41`, `OPS-42`, `OPS-48`, `PRV-36`, `PRV-41`, `STO-7`,
`STO-54`, `STO-56`).

The state keeps apart what a failover can roll back (`Db`, one per commit in `wal`) and what it
cannot (`Env`: the provider, time, configuration, the process's memory, the operation ids already
used, the lookup answers recorded, every cancellation attempt ever sent). A failover promotes a
prefix of the commit history, so a rolled-back row or posting is really gone while the provider's
charge stands.
The headline results, each over every reachable state or transition:

1. `multi_tenant_ledger_conservation`, `multi_tenant_clamping_and_solvency_floor`: usage, setup,
   operation and first-unit debits all go through `Provisiond.Ledger.clamp`.
2. Commitments are kept by machine and order. Every debit names the order it arose under and draws on
   that order's commitment alone: `another_orders_commitment_never_pays`,
   `fee_touches_no_other_orders_commitment`, `observed_draws_on_its_own_commitment`,
   `observed_after_release_is_operator_deficiency`, `late_fee_never_draws_on_a_replacement`,
   `late_fee_never_draws_on_an_extension`.
3. A create resolves on recorded lookup answers alone, each asked by a request like any other and timed
   from the end of the create's wait, and an attached row's start, currency and rate are the ones its
   lookup read: `attach_needs_a_recorded_match`, `absent_needs_recorded_absence`,
   `early_release_waits_for_the_negative_window`, `lookup_waits_for_the_visibility_window`. That end is
   one instant, whatever failover rolled its record back: `a_wait_ends_at_one_instant`,
   `a_replayed_wait_end_keeps_timely_evidence`. A match whose machine is still being provisioned
   attaches nothing and holds the commitment: `in_progress_match_holds_the_commitment`. No empty search
   takes a matched order out of those on their way: `a_matched_order_outlives_an_empty_search`,
   `no_recorded_match_is_erased_by_a_search`,
   `an_in_progress_order_can_land_after_an_empty_search`. One resolved
   *absent* gives its commitment back and never attaches or debits afterwards:
   `absent_releases_the_commitment`, `resolved_order_never_attaches`,
   `acknowledged_resolution_is_permanent`. A resource a lookup has read gone is never attached, whatever
   was read before: `recorded_gone_never_attaches`, `recorded_gone_settles_on_the_operator`. The end of
   the wait does not call an order back: `an_order_can_land_after_its_wait_ends`,
   `an_order_can_land_after_a_search`, `no_create_resolves_while_its_order_is_in_flight`.
4. `no_silent_zombie_billing`: what the provider bills has runway left on the clock, an open episode,
   an unresolved create or report, or is what the exhaustion sweep selects next, or an incident's
   alarm is up. Runway is a stored date: `expired_or_unrelated_runway_is_due_for_the_sweep`,
   `runway_expires_without_a_posting`, and `sweep_opens_an_episode` shows the sweep case is acted on.
5. The cancellation worker derives the date again from the later of now and the mark before it fences:
   `runway_until_is_the_ldg33_derivation`, `worker_abort_is_ops41`,
   `decision_follows_the_rederived_date`, `worker_never_fences_a_machine_with_runway`.
6. A late attach carries its cleanup and can still buy runway, also beside a replacement create's
   commitment under the same machine id: `late_attach_enqueues_its_cleanup`,
   `extension_is_admitted_before_the_fence`, `own_runway_extends_beside_a_replacement`,
   `extension_before_the_fence_aborts_cleanup`.
7. The provider hears of a cancellation only after its fence is acknowledged, hears of it once, and
   while the outcome is open nothing takes that fence back:
   `cancellation_waits_for_an_acknowledged_fence`, `no_second_cancellation_while_one_is_unsettled`,
   `undecided_cancellation_keeps_its_fence`, `no_extension_races_a_sent_cancellation`,
   `failed_needs_the_providers_refusal`, `keep_needs_every_cancellation_settled`. A create waits for its
   record in the same way: `create_waits_for_an_acknowledged_record`. The
   record of an attempt sent outlives its settlement and every failover, so no attempt is ever sent
   twice and only an operator's retry opens another, which waits for a decision of its own:
   `a_sent_attempt_is_never_forgotten`, `no_attempt_is_ever_sent_twice`, `a_retry_takes_a_new_attempt`,
   `only_a_retry_moves_the_attempt`, `a_retry_waits_for_its_own_decision`,
   `only_the_worker_decides_an_attempt`.
8. `bounded_operator_exposure_under_crash_failover`, for every provider resource, with or without a
   row, over an outage, a lag and unposted fees given as hypotheses. Exposure is read from the
   provider: `acknowledged_machine_exposure_after_failover` covers the rows a failover keeps and
   `unrecorded_resource_is_exposed_in_full` a resource whose row is not there, or not yet.
9. `sync_failover_preserves_acknowledged_commits`, from `Provisiond.WalHistory`'s premises, and
   `matching_establishment_changes_nothing`, `superseded_incident_retry_is_refused`,
   `components_start_only_on_the_latest_incident`.
10. `recovery_close_requires_valid_attestation`, `alarm_clears_only_at_the_close`, and
    `cancellation_never_discharges_a_currency`: a fence is no way round unspent grace.
11. `refusal_stops_every_account_on_the_credential`, `auth_halted_refuses_recovery_dispatch`,
    `unproven_credential_carries_one_request`, `unproven_credential_refuses_a_second_request`, over
    every kind of request. A halted account sends no lookup, and an unresolved create on it resolves only
    on what was answered or asked before the halt: `halted_account_sends_no_lookup`,
    `halted_create_resolves_on_earlier_evidence`.
12. Seconds with no rate are the operator's, up to an accepted cancellation's date, and stay so when the
    rate returns:
    `metered_time_never_includes_an_outage`, `outage_time_is_not_chargeable`,
    `meter_charges_rated_time_alone`, `rate_outage_is_never_debited_later`. An outage needs no
    returning rate to reach the books, and one that ends with the machine is booked in full by the
    gone-write, or by the *absent* resolution where no row ever held it:
    `meter_in_an_outage_debits_nobody`, `machine_exit_closes_the_rate_outage`,
    `outage_ending_in_exit_is_recorded_in_full`, `matched_gone_order_leaves_no_unbooked_outage`.
13. The gone-write also posts the machine's last priced seconds, and its funding goes back only after
    that: `machine_exit_posts_its_priced_increment`, `gone_machine_has_no_unposted_priced_time`,
    `no_release_with_unposted_priced_time`. Replayed, it posts nothing: `replayed_exit_posts_nothing`. The
    date of an accepted cancellation stops the meter where it comes before the machine's end, and no
    failover loses it. It holds the whole mark, booked outages included, and with the mark there every
    increment is discarded: `no_posting_past_the_cancellation_date`,
    `closed_boundary_discards_the_increment`,
    `time_past_the_cancellation_date_is_never_chargeable`, `a_heard_date_survives_a_failover`.

Each field of `Guards` is one mechanism (`ADR-0025`); `Provisiond.Witnesses` runs a trace with it
off that breaks the matching result.

Assumed, not proved:
* `PromotionPremise`: the promoted replica is a true prefix of the history and, under
  `syncCommitFailover`, reported every acknowledged commit flushed. Both are platform duties.
* The outage, lag and unposted-fee bounds. No transition enforces them;
  `elapsed_time_is_never_refused`.
* A termination recorded by `SEC-46` means the provider has stopped every resource on the account.
* An operation id is never generated twice, and neither is an operator retry's attempt number.
* `PRV-36`'s bounds hold of the provider. A search that can be made authoritative, asked the negative
  window or more after the create's wait ended, is right that the order made nothing, and nothing lands
  after it. No other answer, and no wait, says that of an order. A cancellation whose reply was lost
  acts, if at all, within the visibility window. A lookup that names a match is right about it, in
  progress or not, and so is one that reads a resource gone.

Not modelled:
* one rate, fixed at the order, stands for both provider cost and customer price, so margin is absent,
  as is the protected wind-down amount (`LDG-33`). With nothing protected there is nothing to open a
  wind-down commitment for, so a late attach always takes `OPS-36`'s deficiency arm: its fees, and the
  time the meter posts before an extension, are the operator's;
* `LDG-64`'s bound on how long a rate outage may last, and what the operator does when it is reached. The
  outage itself is modelled: its seconds are never metered and are recorded, as elapsed time and with no
  satoshi amount, as the operator's. The time the engine is down in a failover counts as one, because
  no rate is observed then;
* a create's dispatch record as a commit of its own. Here the record and the order are one step, which
  `create_waits_for_an_acknowledged_record` keeps to an acknowledged commit; a record whose reply is
  lost is repeated before anything is sent, and only the repeat appears;
* the commit that records a lookup's answer. Answers are kept outside the store, so a failover does not
  forget one: each is a fact about the provider, whichever store is promoted;
* evidence for a gone-write and for closing a pass's report. `recordGone` and `dismissReport` read what
  the provider bills directly, where a create's resolution and an episode's settlement do not;
* what follows an `abandoned` episode. `OPS-48` clears its fence with the outcome unknown. Here that waits
  until the cancellation can no longer act, but one the provider had accepted without being heard may
  stand behind a later extension;
* `OPS-41`'s step 2, which exempts an operator's retry and a suspended tenant from the funding
  re-check: every cancellation here is a funding cancellation;
* a meter that starts at the end of the prepaid unit (`ADR-0033`): here it starts with the billing,
  which can only bring the date forward;
* giving back what was posted past a cancellation's date before the engine heard of it. The mark never
  moves back, so those seconds stay debited; no later one is;
* a new `rate_outage` record for no-rate seconds past that date, once the engine has learned it. Seconds
  booked before then stay recorded; unrecorded ones past the date are in the operator's exposure with the
  priced ones there, on no posting;
* abandoning an ambiguous create (`OPS-31`), and giving a reported resource a row. An order matched in
  progress that the provider then drops therefore stays unresolved, with its commitment held;
* the priced seconds of a machine that landed and exited before a row held it. The *absent* resolution
  books its fees and its outage as the operator's, and `unrecorded_resource_is_exposed_in_full` counts
  the rest;
* the quarantine of creates found after a restore: an order whose dispatch record was lost may be
  sent again here, which only adds states;
* `API-63`'s termination is several commands here, not one transaction; this only adds intermediate
  states;
* that the sweep, the worker, a pass or the operator eventually acts: the results are about safety and
  about what is admitted, not about liveness.
-/

open Std

namespace Provisiond.Solvency

/-! ## Finite association maps -/

/-- Lookup by key in an association list. -/
def assocGet [DecidableEq K] : List (K × V) → K → Option V
  | [], _ => none
  | (k, v) :: rest, q => if q = k then some v else assocGet rest q

/-- Update an existing key in place, or append a new entry if absent. -/
def assocSet [DecidableEq K] : List (K × V) → K → V → List (K × V)
  | [], k, v => [(k, v)]
  | (k', v') :: rest, k, v =>
      if k = k' then (k, v) :: rest else (k', v') :: assocSet rest k v

/-- Remove the first entry matching `k`. -/
def assocErase [DecidableEq K] : List (K × V) → K → List (K × V)
  | [], _ => []
  | (k', v') :: rest, k =>
      if k = k' then rest else (k', v') :: assocErase rest k

/-- Distinct-keys invariant for an association list. -/
def NoDupKeys [DecidableEq K] : List (K × V) → Prop
  | [] => True
  | (k, _) :: rest => assocGet rest k = none ∧ NoDupKeys rest

/-- Sum an integer projection over all entries of an association list. -/
def assocSum (f : V → Int) : List (K × V) → Int
  | [] => 0
  | (_, v) :: rest => f v + assocSum f rest

theorem assocGet_set_self [DecidableEq K] (l : List (K × V)) (k : K) (v : V) :
    assocGet (assocSet l k v) k = some v := by
  induction l with
  | nil => simp [assocSet, assocGet]
  | cons p rest ih =>
    rcases p with ⟨k', v'⟩
    by_cases h : k = k'
    · subst h; simp [assocSet, assocGet]
    · simp [assocSet, assocGet, h, ih]

theorem assocGet_set_other [DecidableEq K] (l : List (K × V)) (k k' : K) (v : V) (hne : k' ≠ k) :
    assocGet (assocSet l k v) k' = assocGet l k' := by
  induction l with
  | nil => simp [assocSet, assocGet, hne]
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    by_cases h : k = k0
    · subst h
      simp [assocSet, assocGet, hne]
    · by_cases h2 : k' = k0
      · subst h2; simp [assocSet, assocGet, h]
      · simp [assocSet, assocGet, h, h2, ih]

theorem assocGet_erase_self [DecidableEq K] (l : List (K × V)) (k : K) (hnd : NoDupKeys l) :
    assocGet (assocErase l k) k = none := by
  induction l with
  | nil => simp [assocErase, assocGet]
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    rcases hnd with ⟨habs, hrest⟩
    by_cases h : k = k0
    · subst h; simp [assocErase, habs]
    · simp [assocErase, assocGet, h, ih hrest]

theorem assocGet_erase_other [DecidableEq K] (l : List (K × V)) (k k' : K) (hne : k' ≠ k) :
    assocGet (assocErase l k) k' = assocGet l k' := by
  induction l with
  | nil => simp [assocErase, assocGet]
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    by_cases h : k = k0
    · subst h; simp [assocErase, assocGet, hne]
    · by_cases h2 : k' = k0
      · subst h2; simp [assocErase, assocGet, h]
      · simp [assocErase, assocGet, h, h2, ih]

theorem noDupKeys_set [DecidableEq K] (l : List (K × V)) (k : K) (v : V) (hnd : NoDupKeys l) :
    NoDupKeys (assocSet l k v) := by
  induction l with
  | nil => simp [assocSet, NoDupKeys, assocGet]
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    rcases hnd with ⟨habs, hrest⟩
    by_cases h : k = k0
    · subst h; simp [assocSet, NoDupKeys, habs, hrest]
    · simp only [assocSet, h, ite_false, NoDupKeys]
      refine ⟨?_, ih hrest⟩
      rw [assocGet_set_other rest k k0 v (Ne.symm h)]
      exact habs

theorem noDupKeys_erase [DecidableEq K] (l : List (K × V)) (k : K) (hnd : NoDupKeys l) :
    NoDupKeys (assocErase l k) := by
  induction l with
  | nil => simp [assocErase, NoDupKeys]
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    rcases hnd with ⟨habs, hrest⟩
    by_cases h : k = k0
    · subst h; simp [assocErase, hrest]
    · simp only [assocErase, h, ite_false, NoDupKeys]
      refine ⟨?_, ih hrest⟩
      rw [assocGet_erase_other rest k k0 (Ne.symm h)]
      exact habs

theorem assocSum_set_none [DecidableEq K] (f : V → Int) (l : List (K × V)) (k : K) (v : V)
    (hnone : assocGet l k = none) :
    assocSum f (assocSet l k v) = assocSum f l + f v := by
  induction l with
  | nil => simp [assocSet, assocSum]
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    simp only [assocGet] at hnone
    split at hnone
    · cases hnone
    · rename_i hne
      simp only [assocSet, hne, ite_false, assocSum, ih hnone]
      omega

theorem assocSum_set_some [DecidableEq K] (f : V → Int) (l : List (K × V)) (k : K) (old v : V)
    (hnd : NoDupKeys l) (hsome : assocGet l k = some old) :
    assocSum f (assocSet l k v) = assocSum f l - f old + f v := by
  induction l with
  | nil => simp [assocGet] at hsome
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    rcases hnd with ⟨_, hrest⟩
    by_cases h : k = k0
    · subst h
      simp only [assocGet, ite_true, Option.some.injEq] at hsome
      subst hsome
      simp only [assocSet, ite_true, assocSum]
      omega
    · simp only [assocGet, h, ite_false] at hsome
      simp only [assocSet, h, ite_false, assocSum, ih hrest hsome]
      omega

theorem assocSum_erase_some [DecidableEq K] (f : V → Int) (l : List (K × V)) (k : K) (old : V)
    (hnd : NoDupKeys l) (hsome : assocGet l k = some old) :
    assocSum f (assocErase l k) = assocSum f l - f old := by
  induction l with
  | nil => simp [assocGet] at hsome
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    rcases hnd with ⟨_, hrest⟩
    by_cases h : k = k0
    · subst h
      simp only [assocGet, ite_true, Option.some.injEq] at hsome
      subst hsome
      simp only [assocErase, ite_true, assocSum]
      omega
    · simp only [assocGet, h, ite_false] at hsome
      simp only [assocErase, h, ite_false, assocSum, ih hrest hsome]
      omega

/-- Writing back what is there changes nothing. -/
theorem assocSet_same [DecidableEq K] {l : List (K × V)} {k : K} {v : V}
    (h : assocGet l k = some v) : assocSet l k v = l := by
  induction l with
  | nil => simp [assocGet] at h
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    by_cases hk : k = k0
    · subst hk
      simp only [assocGet, ite_true, Option.some.injEq] at h
      subst h; simp [assocSet]
    · simp only [assocGet, hk, ite_false] at h
      simp [assocSet, hk, ih h]

/-- Looking up after a keyed update of every value updates the looked-up value. -/
theorem assocGet_map_val [DecidableEq K] (g : K → V → V) (l : List (K × V)) (k : K) :
    assocGet (l.map (fun p => (p.1, g p.1 p.2))) k = (assocGet l k).map (g k) := by
  induction l with
  | nil => simp [assocGet]
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    by_cases h : k = k0
    · subst h; simp [assocGet]
    · simp [assocGet, h, ih]

/-- A prefix shadows what it is prepended to. -/
theorem assocGet_append [DecidableEq K] (l r : List (K × V)) (k : K) :
    assocGet (l ++ r) k = (assocGet l k).or (assocGet r k) := by
  induction l with
  | nil => simp [assocGet]
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    by_cases h : k = k0
    · subst h; simp [assocGet]
    · simp [assocGet, h, ih]

theorem assocGet_mem [DecidableEq K] {l : List (K × V)} {k : K} {v : V}
    (h : assocGet l k = some v) : (k, v) ∈ l := by
  induction l with
  | nil => simp [assocGet] at h
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    by_cases hk : k = k0
    · subst hk
      simp only [assocGet, ite_true, Option.some.injEq] at h
      subst h
      exact List.mem_cons_self
    · simp only [assocGet, hk, ite_false] at h
      exact List.mem_cons_of_mem _ (ih h)

theorem mem_assocGet [DecidableEq K] {l : List (K × V)} {k : K} {v : V}
    (hnd : NoDupKeys l) (hmem : (k, v) ∈ l) : assocGet l k = some v := by
  induction l with
  | nil => cases hmem
  | cons p rest ih =>
    rcases p with ⟨k0, v0⟩
    rcases hnd with ⟨habs, hrest⟩
    cases hmem with
    | head => simp [assocGet]
    | tail _ hm =>
      by_cases hk : k = k0
      · subst hk
        have := ih hrest hm
        rw [habs] at this
        cases this
      · simp [assocGet, hk, ih hrest hm]

/-! ## Accounts, provider resources and money -/

structure AccountId where
  n : Nat
  deriving DecidableEq, Repr

structure ProviderId where
  n : Nat
  deriving DecidableEq, Repr

/-- An opaque name for the credential an account is configured with; never the secret or a value
derived from it (`PRV-41`). -/
structure CredentialId where
  n : Nat
  deriving DecidableEq, Repr

structure CurrencyId where
  n : Nat
  deriving DecidableEq, Repr

/-- One provider resource: the account it bills to and its identifier there. -/
abbrev ResourceKey := AccountId × ProviderId

/-- Recorded provider account status (`STO-47`). `authHalted` is `credentials_rejected`. -/
inductive AccountState
  | healthy
  | unreachable
  | authHalted
  | terminated
  deriving DecidableEq, Repr

/-- What the provider itself is doing with a resource. -/
inductive ResourceStatus
  | absent
  | billing
  | stopped
  deriving DecidableEq, Repr

/-- A stretch of `secs` seconds a resource billed, from the instant `start`, and whether its currency had
a rate then. -/
structure Span where
  start : Nat
  secs  : Nat
  rated : Bool
  deriving DecidableEq, Repr

/-- The seconds of these stretches that lie past the instant `stop`, among those that had a rate or
among those that had none. -/
@[req "LDG-38"]
def secsPast (stop : Nat) (rated : Bool) : List Span → Nat
  | [] => 0
  | p :: ps => (if p.rated = rated then min p.secs (p.start + p.secs - stop) else 0) +
      secsPast stop rated ps

/-- One resource on the provider's side: the order that created it (its correlator), the rate it was
ordered at and its currency, when billing began, and what the provider has charged. `billedSecs` and
`feesCharged` are the whole charge, and `unratedSecs` is how many of those seconds passed with no rate
in force for the currency (`LDG-59`). `spans` says when each of them passed, which is what a stop
boundary earlier than the machine's end needs (`LDG-38`). `runUnmetered` and `outageUnmetered` split the
time charged since the last acknowledged meter posting by whether the engine was running or down, and
`feesUnposted` is the fees no acknowledged posting covers. A store rollback cannot turn any of them
back. -/
structure Resource where
  status          : ResourceStatus := .absent
  order           : Option OperationId := none
  currency        : CurrencyId := ⟨0⟩
  rate            : Rat := 0
  startedAt       : Nat := 0
  billedSecs      : Nat := 0
  unratedSecs     : Nat := 0
  spans           : List Span := []
  runUnmetered    : Nat := 0
  outageUnmetered : Nat := 0
  feesCharged     : Nat := 0
  feesUnposted    : Nat := 0
  deriving DecidableEq, Repr

/-- What a direct read shows of a machine that a new row needs: when its billing began, its currency
and its rate. None of them changes after the order lands. -/
@[req "OPS-27"]
structure Seen where
  startedAt : Nat
  currency  : CurrencyId
  rate      : Rat
  deriving DecidableEq, Repr

def Resource.seen (r : Resource) : Seen := ⟨r.startedAt, r.currency, r.rate⟩

/-- Which operation's authority a commitment carries. `LDG-39` says of a late attach's wind-down
commitment that it "belongs to a different operation and MUST NOT be decremented by this fee".
`extension` is the commitment `LDG-62` "opens" "where the machine has none": it funds the machine it
was opened for and pays no fee of the order the machine came from. -/
inductive CommitmentPurpose
  | create
  | windDown
  | extension
  deriving DecidableEq, Repr

/-- Where a commitment stands in the books: the machine it is for and the operation it was opened
under. Two operations on one machine id never share a commitment (`LDG-39`). -/
abbrev Slot := MachineId × OperationId

/-- An open commitment on one provider account (`LDG-9`, `LDG-31`, `LDG-32`). Its `Slot` says for
which machine and under which operation. -/
structure Commitment where
  account  : AccountId
  purpose  : CommitmentPurpose
  reserved : Int
  deriving DecidableEq, Repr

/-- One tenant's accounting state (`LDG-9`, `LDG-31`, `LDG-35`). -/
structure TenantState where
  ledgerSum         : Int
  available         : Int
  snapshotAvailable : Int
  commitmentList    : List (Slot × Commitment)
  deriving DecidableEq, Repr

def TenantState.commitments (t : TenantState) (k : Slot) : Option Commitment :=
  assocGet t.commitmentList k

/-- Sum of reserved amounts across a tenant's open commitments (`LDG-9`). -/
@[req "LDG-9"]
def sumReserved (cs : List (Slot × Commitment)) : Int :=
  assocSum (fun c => c.reserved) cs

/-- `LDG-31`'s machine-attributable debits: "`usage_debit`, `setup_fee_debit`,
`operation_fee_debit`, `first_unit_debit`". -/
@[req "LDG-31"]
inductive DebitKind
  | usage
  | setupFee
  | operationFee
  | firstUnit
  deriving DecidableEq, Repr

/-- The purpose-only rule: a create's own obligations stay off a wind-down commitment. It is not
enough, because a replacement commitment has the same purpose; `TenantState.payer` is the rule. -/
@[req "LDG-39"]
def DebitKind.drawsOn : DebitKind → CommitmentPurpose → Bool
  | .setupFee, .create | .firstUnit, .create => true
  | .setupFee, .windDown | .firstUnit, .windDown => false
  | .setupFee, .extension | .firstUnit, .extension => false
  | .usage, _ | .operationFee, _ => true

/-- What a computed debit is for. `order` is the operation the obligation arose under and `resource`
the provider resource it was charged on, so neither has to be guessed from the machine id. -/
@[req "LDG-67"]
structure Obligation where
  tenant   : TenantId
  machine  : MachineId
  order    : OperationId
  resource : ResourceKey
  kind     : DebitKind
  deriving DecidableEq, Repr

/-- One computed debit and its split. `computed` is what the meter or fee schedule produced,
`customer` is the ledger debit, and `paired` says whether an eligible commitment was open. A computed
debit is zero where the rounding credit covers the whole increment; the posting is evidence that its
seconds were metered and moves no balance. An increment of no seconds has no posting. -/
structure Posting where
  owed     : Obligation
  computed : Int
  customer : Int
  paired   : Bool
  deriving DecidableEq, Repr

/-- The part of a computed debit the operator bears (`LDG-31`, `LDG-66`). -/
@[req "LDG-66"]
def Posting.absorbed (p : Posting) : Int := p.computed - p.customer

/-- Sum an integer projection over postings. -/
def sumPostings (f : Posting → Int) : List Posting → Int
  | [] => 0
  | p :: ps => f p + sumPostings f ps

/-- One `rate_outage` deficiency (`LDG-64`): seconds a machine billed while its currency had no rate.
It is native-only. It holds elapsed time and no satoshi amount, because there was no rate to state one
at, and it is never a customer debit. -/
@[req "LDG-64"]
structure OutageRecord where
  owed : Obligation
  secs : Nat
  deriving DecidableEq, Repr

def sumOutages (key : ResourceKey) : List OutageRecord → Nat
  | [] => 0
  | r :: rs => (if r.owed.resource = key then r.secs else 0) + sumOutages key rs

/-- Every tenant's ledger, with the postings the debits came from and the outages the operator
carried. -/
structure Books where
  tenantList    : List (TenantId × TenantState)
  totalDeposits : Int
  postings      : List Posting
  outages       : List OutageRecord
  deriving DecidableEq, Repr

def Books.empty : Books := { tenantList := [], totalDeposits := 0, postings := [], outages := [] }

/-- The seconds of a resource recorded as `rate_outage` deficiency (`LDG-64`). -/
@[req "LDG-64"]
def Books.outageSecs (b : Books) (key : ResourceKey) : Nat := sumOutages key b.outages

/-- Everything customers have been debited, across tenants and debit kinds. -/
@[req "LDG-9"]
def Books.customerDebits (b : Books) : Int := sumPostings (·.customer) b.postings

/-- Everything the operator has absorbed, across tenants and debit kinds (`LDG-66`). -/
@[req "LDG-66"]
def Books.operatorDeficiency (b : Books) : Int := sumPostings Posting.absorbed b.postings

/-- Total ledger balance across all enrolled tenants (`LDG-9`). -/
@[req "LDG-9"]
def Books.tenantBalances (b : Books) : Int := assocSum (·.ledgerSum) b.tenantList

/-- What the meter computed for a provider resource, before any clamp. -/
def Books.usageComputed (b : Books) (key : ResourceKey) : Int :=
  sumPostings (fun p => if p.owed.resource = key ∧ p.owed.kind = .usage then p.computed else 0)
    b.postings

/-- The fees computed for a provider resource, before any clamp. -/
def Books.feeComputed (b : Books) (key : ResourceKey) : Int :=
  sumPostings (fun p => if p.owed.resource = key ∧ p.owed.kind ≠ .usage then p.computed else 0)
    b.postings

/-- What customers were actually debited for a provider resource, all kinds together. -/
def Books.customerDebited (b : Books) (key : ResourceKey) : Int :=
  sumPostings (fun p => if p.owed.resource = key then p.customer else 0) b.postings

/-- What the operator absorbed for a provider resource, all kinds together. -/
def Books.absorbedOn (b : Books) (key : ResourceKey) : Int :=
  sumPostings (fun p => if p.owed.resource = key then p.absorbed else 0) b.postings

/-- The open commitment for one machine under one operation, if there is one. -/
def Books.commitment (b : Books) (tid : TenantId) (k : Slot) : Option Commitment :=
  (assocGet b.tenantList tid).bind (·.commitments k)

/-- Some commitment is open under this machine id, whichever operation it is for. -/
def Books.holds (b : Books) (tid : TenantId) (m : MachineId) : Bool :=
  (assocGet b.tenantList tid).any (fun t => t.commitmentList.any (fun p => decide (p.1.1 = m)))

/-! ## The store -/

/-- A managed machine row. `key` is its provider resource, `order` the create it came from, `fundedBy`
the operation whose commitment pays for its time (its create's until an extension opens one of its
own) and `billableFrom` the instant its billing began. `meteredSecs` is the time charged at a rate and
`absorbedSecs` the time `LDG-64` left with the operator. `gone` records an evidenced absence. `runwayUntil` is
`machines.runway_until`, the date some writer derived and stored: it does not move with the clock or
with a meter posting. `endsAt` is `machines.effective_cancellation_date`, empty until a cancellation is
accepted for a date. `fencedBy` is `machines.destroy_committed`, which "holds the episode, not the
attempt" (`OPS-42`). -/
structure MachineRecord where
  tenant                : TenantId
  key                   : ResourceKey
  order                 : OperationId
  fundedBy              : OperationId
  billableFrom          : Nat
  currency              : CurrencyId
  providerRate          : Rat
  meteredSecs           : Nat
  absorbedSecs          : Nat
  roundingCredit        : Rat
  gone                  : Bool
  runwayUntil           : Nat
  endsAt                : Option Nat
  fencedBy              : Option EpisodeId
  unreleasedAttachments : Nat
  deriving DecidableEq, Repr

/-- The instant the machine is metered up to. An absorbed outage moves it with no debit
(`LDG-38`, `LDG-64`). -/
def MachineRecord.mark (mr : MachineRecord) : Nat :=
  mr.billableFrom + mr.meteredSecs + mr.absorbedSecs

/-- A cancellation has fenced the machine. -/
def MachineRecord.fenced (mr : MachineRecord) : Bool := mr.fencedBy.isSome

/-- `LDG-33`'s `floor(usable_sats / current_customer_rate)`, in seconds. -/
@[req "LDG-33"]
def MachineRecord.secondsBought (mr : MachineRecord) (usable : Int) : Nat :=
  ((usable : Rat) / mr.providerRate).floor.toNat

/-- `LDG-33`'s derivation at instant `now`: `max(now, mark) + floor(usable_sats / rate)`. Every
writer of the stored date computes this, and so does the cancellation worker's re-check (`OPS-41`).
`now` is an argument of its own: a mark that lags the clock does not stand in for it.
`runway_until_is_the_ldg33_derivation` ties it to `Provisiond.Runway.runwayUntil`. -/
@[req "LDG-33"]
def MachineRecord.deriveRunway (mr : MachineRecord) (now : Nat) (usable : Int) : Nat :=
  max now mr.mark + mr.secondsBought usable

/-- `LDG-33`'s `usable_sats`: what the machine's own commitment still holds, the one opened under the
operation that funds the row. A replacement create's commitment under the same machine id is another
slot and is never read. Nothing is protected here; see the module's list of what is not modelled. -/
@[req "LDG-33"]
def Books.usable (b : Books) (m : MachineId) (mr : MachineRecord) : Int :=
  match b.commitment mr.tenant (m, mr.fundedBy) with
  | none => 0
  | some c => c.reserved

/-- The row with its date derived again from these books at instant `now`. -/
@[req "LDG-33"]
def MachineRecord.rederived (mr : MachineRecord) (now : Nat) (b : Books) (m : MachineId) :
    MachineRecord :=
  { mr with runwayUntil := mr.deriveRunway now (b.usable m mr) }

/-- What this machine's meter owes for. -/
def MachineRecord.usage (mr : MachineRecord) (m : MachineId) : Obligation :=
  ⟨mr.tenant, m, mr.fundedBy, mr.key, .usage⟩

/-- What an operation id was issued for: the commitment opened with it. Kept after the commitment is
released, which is how a late obligation still finds its tenant and machine. -/
structure OrderRecord where
  tenant  : TenantId
  machine : MachineId
  account : AccountId
  purpose : CommitmentPurpose
  deriving DecidableEq, Repr

/-- An unresolved create and the obligations parked on it until it resolves (`OPS-27`, `LDG-67`).
`key` names the resource the order would have produced and `currency` what it is priced in. `sentAt`
is when the request went out. `waitEndedAt` is when the engine stopped waiting for its reply, and is
empty while it still waits: `OPS-33`'s negative window and `PRV-36`'s visibility window run from
there, because until then the order may still be on its way. -/
@[req "LDG-67"]
structure ParkedCreate where
  order     : OperationId
  tenant    : TenantId
  machine   : MachineId
  key       : ResourceKey
  currency  : CurrencyId
  sentAt    : Nat
  waitEndedAt : Option Nat
  setupFee  : Nat
  firstUnit : Nat
  deriving DecidableEq, Repr

def ParkedCreate.owes (r : ParkedCreate) (kind : DebitKind) : Obligation :=
  ⟨r.tenant, r.machine, r.order, r.key, kind⟩

def ParkedCreate.fees (r : ParkedCreate) : Nat := r.setupFee + r.firstUnit

/-- An exposure-reducing cancellation episode, in `Provisiond.Tables`' states (`OPS-48`). `attempt`
numbers the attempt it is on: the sweep opens it on attempt 0, and only an operator's `retry` moves it
to another. `decided` is the attempt the worker last decided to cancel on, in the write that fences the
row (`OPS-41`, `OPS-42`): the fence is the episode's and outlives an attempt, the decision does not. -/
structure EpisodeRecord where
  machine : MachineId
  state   : Tables.Episode
  attempt : Nat
  decided : Option Nat
  deriving DecidableEq, Repr

/-- `STO-56`'s incident-keyed attestation. It names the account and the commit retained as
evidence; whether that commit shows the termination is read from the history, not asserted. -/
@[req "STO-56"]
structure Attestation where
  account  : AccountId
  evidence : WalHistory.CommitId
  deriving DecidableEq, Repr

/-- `STO-56`'s incident record. `restoreInstant` is the instant of the transaction that inserted it;
a retry has to bring the same one. `establishedAt` is the length of the promoted history it was
established on. `terminatedAtEstablishment` is `none` only for a record established before those
snapshots were kept. The incident's alarm is up exactly while `closedAt` is empty. -/
@[req "STO-56"]
structure RecoveryIncident where
  incidentId                : Nat
  supersedes                : Option Nat
  restoreInstant            : Nat
  establishedAt             : Nat
  stepsCompleted            : Nat
  graceEndsAt               : Option Nat
  rateBaseline              : List (CurrencyId × Nat)
  firstPass                 : List (AccountId × Nat)
  secondPass                : List AccountId
  terminatedAtEstablishment : Option (List AccountId)
  attestations              : List Attestation
  closedAt                  : Option Nat
  deriving DecidableEq, Repr

/-- Everything a failover can roll back: the contents of the component's store. `orders` says what
each operation id was issued for and `dispatched` which creates have been sent; `unresolved` holds
creates that may have been dispatched, with their parked fees; `reports` holds resources a complete
account pass found with no record behind them (`OPS-32`). -/
structure Db where
  books          : Books
  machineList    : List (MachineId × MachineRecord)
  episodeList    : List (EpisodeId × EpisodeRecord)
  orders         : List (OperationId × OrderRecord)
  dispatched     : List OperationId
  unresolved     : List ParkedCreate
  reports        : List ResourceKey
  statusList     : List (AccountId × AccountState)
  incident       : Option RecoveryIncident
  pastIncidents  : List RecoveryIncident
  runningParents : List OperationId
  waitingParents : List OperationId
  deriving DecidableEq, Repr

def Db.empty : Db :=
  { books := .empty, machineList := [], episodeList := [], orders := [], dispatched := [],
    unresolved := [], reports := [], statusList := [], incident := none, pastIncidents := [],
    runningParents := [], waitingParents := [] }

def Db.tenants (db : Db) (tid : TenantId) : Option TenantState := assocGet db.books.tenantList tid

def Db.machines (db : Db) (m : MachineId) : Option MachineRecord := assocGet db.machineList m

/-- An unresolved create names this resource. -/
def Db.Awaits (db : Db) (key : ResourceKey) : Prop := ∃ r ∈ db.unresolved, r.key = key

instance (db : Db) (key : ResourceKey) : Decidable (db.Awaits key) := by
  unfold Db.Awaits; infer_instance

/-- Recorded account status; an account with no record is `healthy`, `SEC-46`'s default row. -/
def Db.status (db : Db) (acc : AccountId) : AccountState :=
  (assocGet db.statusList acc).getD .healthy

/-! ## Outside the store -/

/-- What a request asks of the provider. A lookup carries the order it searches for, the resource that
order would have produced and the instant it was asked. -/
inductive RequestKind
  | plain
  | create (order : OperationId)
  | cancel (episode : EpisodeId)
  | lookup (order : OperationId) (key : ResourceKey) (askedAt : Nat)
  | readCancel (episode : EpisodeId)
  deriving DecidableEq, Repr

/-- One request the process has sent and has no reply to (`PRV-41`). -/
@[req "PRV-41"]
structure Request where
  account : AccountId
  kind    : RequestKind
  deriving DecidableEq, Repr

/-- An order the provider has been sent and has neither applied nor dropped. -/
structure CreateCall where
  order    : OperationId
  key      : ResourceKey
  currency : CurrencyId
  rate     : Rat
  fees     : Nat
  deriving DecidableEq, Repr

/-- What a search for an order, followed by a direct read of its match, came back with (`OPS-27`):
the machine; a match whose machine is gone; a match the provider is still working on, with no machine to
read yet (`OPS-33`); or no match, from a search that can or cannot be made authoritative. -/
@[req "OPS-27"]
inductive Finding
  | found
  | gone
  | provisioning
  | empty (authoritative : Bool)
  deriving DecidableEq, Repr

/-- A lookup's recorded answer, with what its read showed where it found the machine. It is all a
resolution ever reads of the provider. -/
@[req "OPS-27"]
structure Evidence where
  order   : OperationId
  key     : ResourceKey
  askedAt : Nat
  result  : Finding
  seen    : Option Seen
  deriving DecidableEq, Repr

/-- What the provider made of a cancellation: it did not act, it accepted it for the date
`effectiveAt`, or the resource is gone. A date stops no billing by itself: the provider may bill past
it. -/
@[req "OPS-48"]
inductive CancelOutcome
  | refused
  | scheduled (effectiveAt : Nat)
  | gone
  deriving DecidableEq, Repr

/-- What the engine knows of a cancellation it sent: it is waiting; the provider's outcome reached it,
by the reply or by a later read; or the wait ended at `since` without one. -/
inductive CancelKnown
  | waiting
  | answered (outcome : CancelOutcome)
  | lost (since : Nat)
  deriving DecidableEq, Repr

/-- One cancellation sent to the provider, for one attempt of an episode. `fate` is the provider's side
and is empty while it may still act; no command reads it. `known` is the engine's side. -/
@[req "OPS-42"]
structure CancelCall where
  episode : EpisodeId
  attempt : Nat
  machine : MachineId
  key     : ResourceKey
  known   : CancelKnown
  fate    : Option CancelOutcome
  deriving DecidableEq, Repr

/-- `PRV-36`: beyond the visibility window a mutation that has not shown is not applied. A call whose
wait ended that long ago can no longer act. -/
@[req "PRV-36"]
def CancelCall.expire (now visibilitySecs : Nat) (c : CancelCall) : CancelCall :=
  match c.known with
  | .lost t =>
    if c.fate = none ∧ t + visibilitySecs ≤ now then { c with fate := some .refused } else c
  | _ => c

/-- The wait for this call's reply is over and none came. -/
def CancelCall.lose (now visibilitySecs : Nat) (c : CancelCall) : CancelCall :=
  match c.known with
  | .waiting => CancelCall.expire now visibilitySecs { c with known := .lost now }
  | _ => c

/-- What a failover cannot roll back: the provider, elapsed time, the deployment's configuration and
the process's own memory. `terminated` holds accounts the provider has ended. `issued` holds every
operation id ever used: an id is generated once, so a rollback does not make one available again.
`rated` holds the currencies with a rate in force now (`LDG-59`). `pending` holds requests the
process has sent and has no reply to, and `accepted` the credentials the provider has accepted in
this process (`PRV-41`). `creates` holds the orders that may still land, whether or not the engine still
waits for them, and `waitEnds` when it first stopped waiting for each. `calls` holds the cancellations
not yet settled and `settled` those an event has settled, with the answer recorded for each. None of
these ends with the process that sent the request. `findings` holds the lookup answers recorded so far;
each is true of the provider whichever store is promoted. `cancelsSent` holds the machine of every
cancellation ever sent, keyed by episode and attempt. Nothing leaves it: neither a settlement nor a
rollback calls a request back. -/
structure Env where
  now                : Nat
  issued             : List OperationId
  pending            : List Request
  resources          : List (ResourceKey × Resource)
  terminated         : List AccountId
  credentials        : List (AccountId × CredentialId)
  stoppedCredentials : List CredentialId
  accepted           : List CredentialId
  creates            : List CreateCall
  waitEnds           : List (OperationId × Nat)
  findings           : List Evidence
  calls              : List CancelCall
  settled            : List CancelCall
  cancelsSent        : List ((EpisodeId × Nat) × MachineId)
  rated              : List CurrencyId
  rateTime           : List (CurrencyId × Nat)
  rederivationSecs   : Nat
  visibilitySecs     : Nat
  negativeWindowSecs : Nat
  deriving DecidableEq, Repr

def Env.res (e : Env) (key : ResourceKey) : Resource := (assocGet e.resources key).getD {}

/-- The credential an account is configured with; `none` for an account not configured. -/
@[req "PRV-41"]
def Env.credentialOf (e : Env) (acc : AccountId) : Option CredentialId :=
  assocGet e.credentials acc

/-- A request is outstanding on this credential, from whichever account it was sent. -/
@[req "PRV-41"]
def Env.outstandingOn (e : Env) (cred : CredentialId) : Bool :=
  e.pending.any (fun q => decide (e.credentialOf q.account = some cred))

/-- The provider answered a request on this account with something other than an `authentication`
refusal, so it has accepted the account's credential in this process. -/
@[req "PRV-41"]
def Env.accept (e : Env) (acc : AccountId) : Env :=
  match e.credentialOf acc with
  | none => e
  | some cred => { e with accepted := cred :: e.accepted }

/-- The date an accepted cancellation of this machine takes effect on, where the engine has been told of
one. A cancellation the provider scheduled stays among the unsettled ones. -/
@[req "LDG-38"]
def Env.heardDate (e : Env) (m : MachineId) : Option Nat :=
  e.calls.findSome? (fun c =>
    if c.machine = m then
      match c.known with
      | .answered (.scheduled d) => some d
      | _ => none
    else none)

def rateTimeOf (l : List (CurrencyId × Nat)) (c : CurrencyId) : Nat := (assocGet l c).getD 0

/-- Provider time on one resource: it is charged for exactly while it bills, and the seconds its
currency has no rate for are counted apart (`LDG-64`). A billing resource has been charged for all the
time since it started, so this stretch starts where that ends. -/
@[req "LDG-64"]
def Resource.elapse (dt : Nat) (outage : Bool) (priced : List CurrencyId) (r : Resource) : Resource :=
  if r.status = .billing then
    { r with
      billedSecs := r.billedSecs + dt
      unratedSecs := if r.currency ∈ priced then r.unratedSecs else r.unratedSecs + dt
      spans := ⟨r.startedAt + r.billedSecs, dt, decide (r.currency ∈ priced)⟩ :: r.spans
      runUnmetered := if outage then r.runUnmetered else r.runUnmetered + dt
      outageUnmetered := if outage then r.outageUnmetered + dt else r.outageUnmetered }
  else r

/-- An acknowledged posting of `dt` seconds takes them off the unmetered clocks. -/
def Resource.consume (dt : Nat) (r : Resource) : Resource :=
  { r with
    runUnmetered := r.runUnmetered - dt
    outageUnmetered := r.outageUnmetered - (dt - r.runUnmetered) }

/-- The provider accepts an order: billing starts now, and its fees are due at once. `posted` says
whether an acknowledged posting covers them. -/
def Resource.start (order : OperationId) (cur : CurrencyId) (rate : Rat) (now fees : Nat)
    (posted : Bool) : Resource :=
  { status := .billing, order := some order, currency := cur, rate := rate, startedAt := now
    feesCharged := fees, feesUnposted := if posted then 0 else fees }

/-- One more fee charged by the provider. -/
def Resource.charge (n : Nat) (posted : Bool) (r : Resource) : Resource :=
  { r with
    feesCharged := r.feesCharged + n
    feesUnposted := if posted then r.feesUnposted else r.feesUnposted + n }

/-- An acknowledged posting covers fees charged earlier. -/
def Resource.settle (n : Nat) (posted : Bool) (r : Resource) : Resource :=
  { r with feesUnposted := if posted then r.feesUnposted - n else r.feesUnposted }

/-- Everything the provider has charged for a resource: its time at its rate, and its fees. Nothing
in the store is read. -/
@[req "LDG-35"]
def Resource.charged (r : Resource) : Rat :=
  r.rate * (r.billedSecs : Rat) + ((r.feesCharged : Int) : Rat)

/-- Time passing. No account status, window or outage length refuses it. `priced` is the currencies
that have a rate over it, and still have one at its end. -/
def Env.elapse (e : Env) (dt : Nat) (outage : Bool) (priced : List CurrencyId) : Env :=
  { e with
    now := e.now + dt
    resources := e.resources.map (fun p => (p.1, Resource.elapse dt outage priced p.2))
    calls := e.calls.map (CancelCall.expire (e.now + dt) e.visibilitySecs)
    rated := priced
    rateTime := priced.eraseDups.foldl
      (fun l c => assocSet l c (rateTimeOf l c + dt)) e.rateTime }

def Env.setRes (e : Env) (key : ResourceKey) (r : Resource) : Env :=
  { e with resources := assocSet e.resources key r }

/-- The provider stops billing a resource, if it was. -/
def Env.stopAt (e : Env) (key : ResourceKey) : Env :=
  if (e.res key).status = .billing then e.setRes key { e.res key with status := .stopped } else e

/-- The engine process is gone and another starts. Nothing is outstanding on its credentials and none
is proven, and it will not hear the reply to any cancellation the old one was waiting for. What was
sent is still with the provider. -/
def Env.newProcess (e : Env) : Env :=
  { e with
    stoppedCredentials := [], accepted := [], pending := []
    calls := e.calls.map (CancelCall.lose e.now e.visibilitySecs) }

/-- The unsettled cancellation an episode's attempt sent. -/
def Env.callFor (e : Env) (eid : EpisodeId) : Option CancelCall :=
  e.calls.find? (fun c => decide (c.episode = eid))

/-- The settled cancellation an episode sent on this attempt, with its recorded answer. -/
@[req "OPS-48"]
def Env.settledFor (e : Env) (eid : EpisodeId) (attempt : Nat) : Option CancelCall :=
  e.settled.find? (fun c => decide (c.episode = eid ∧ c.attempt = attempt))

/-- This attempt of the episode has sent its cancellation, whatever became of it since. -/
@[req "OPS-42"]
def Env.attemptSent (e : Env) (eid : EpisodeId) (attempt : Nat) : Prop :=
  assocGet e.cancelsSent (eid, attempt) ≠ none

/-- A number above `least` and above every attempt this episode has sent a cancellation on. Attempts are
numbered as operation ids are issued: a rollback does not make a used one available again. -/
@[req "OPS-42"]
def Env.freshAttempt (e : Env) (eid : EpisodeId) (least : Nat) : Nat :=
  e.cancelsSent.foldr (fun p n => if p.1.1 = eid then max n (p.1.2 + 1) else n) (least + 1)

/-- When the engine first stopped waiting for this create. -/
@[req "PRV-36"]
def Env.waitEnd (e : Env) (order : OperationId) : Option Nat := assocGet e.waitEnds order

/-- A search asked at `askedAt` falls inside the negative window of this order's create: whatever it
says, the order may have landed or may still land. -/
@[req "OPS-27"]
def Env.withinWindow (e : Env) (order : OperationId) (askedAt : Nat) : Prop :=
  ∃ w ∈ e.waitEnd order, askedAt < w + e.negativeWindowSecs

instance (e : Env) (order : OperationId) (askedAt : Nat) :
    Decidable (e.withinWindow order askedAt) := by
  unfold Env.withinWindow; infer_instance

def Env.onCall (e : Env) (eid : EpisodeId) (f : CancelCall → CancelCall) : Env :=
  { e with calls := e.calls.map (fun c => if c.episode = eid then f c else c) }

/-! ## Guards -/

/-- One switch per safety mechanism (`ADR-0025`); `Provisiond.Witnesses` holds what each one off
admits. -/
structure Guards where
  /-- `LDG-31`: a debit stops at the commitment's remaining amount. -/
  clampAtCommitment : Bool
  /-- `LDG-39`: a debit whose commitment was released is the operator's, never available's. -/
  releasedDebitIsOperators : Bool
  /-- `LDG-39`: a debit draws on the commitment of the order it arose under, not on whichever
  commitment is open for the machine id. -/
  debitsBoundToOrder : Bool
  /-- `LDG-16`: the sweep routes on the runway date and the clock, not on the last written amount. -/
  sweepReadsClock : Bool
  /-- `LDG-33`, `OPS-41`: the worker re-derives from the later of now and the mark, not from the
  mark alone. -/
  workerCountsFromNow : Bool
  /-- `LDG-35`: an open authorizes against the live balance rather than an earlier read. -/
  serializedAuth : Bool
  /-- `OPS-27`: an ambiguous create leaves an unresolved record. -/
  trackProviderOrders : Bool
  /-- `OPS-43`, `STO-7`: the order goes out only after the commit that records it is acknowledged.
  -/
  createAwaitsRecordAck : Bool
  /-- `OPS-27`: a create attaches only a machine the direct read finds; one that landed and is gone
  resolves absent, also where an earlier read had found it. -/
  observeConfirmsPresence : Bool
  /-- `OPS-27`, `PRV-41`: a create resolves on recorded lookup answers alone. -/
  resolutionReadsEvidence : Bool
  /-- `PRV-36`: the visibility and negative windows run from the end of the create's wait, not from
  its dispatch. -/
  windowsRunFromWaitEnd : Bool
  /-- `PRV-36`: a wait ends once. A wait-end written again after a failover repeats the first instant. -/
  waitEndsOnce : Bool
  /-- `OPS-33`: once a lookup has matched an order, no empty search releases its commitment, resolves it
  absent or takes it out of the orders that may still land. -/
  matchOutlivesEmptySearch : Bool
  /-- `LDG-64`: a create resolved on its machine being gone books that machine's no-rate seconds. -/
  matchedGoneBooksOutage : Bool
  /-- `OPS-36`: a late attach enqueues its cleanup cancellation in its own commit. -/
  lateAttachEnqueuesCleanup : Bool
  /-- `STO-7`: a promoted standby holds every acknowledged commit. This is the deployment and
  platform premise `Provisiond.WalHistory.SynchronousCommit` states; it says nothing about how long
  the outage lasted. -/
  syncCommitFailover : Bool
  /-- `STO-56`: repeating establishment with a committed id changes nothing on that record. -/
  matchingEstablishmentIsNoOp : Bool
  /-- `STO-56`: a retry matches the latest incident alone, never one it superseded. -/
  retryNamesLatestIncident : Bool
  /-- `OPS-41`: a funding cancellation also waits for the grace its currency has not spent. -/
  cancelWaitsForRateTime : Bool
  /-- `OPS-42`, `STO-7`: the provider call waits for the fence to be acknowledged. -/
  dispatchAwaitsFenceAck : Bool
  /-- `OPS-42`: an attempt sends one cancellation, ever, and none goes out while another of the episode
  is unsettled. -/
  oneCancelPerAttempt : Bool
  /-- `OPS-41`, `OPS-42`: an attempt's cancellation waits for the worker's acknowledged decision on that
  attempt. The fence an earlier attempt left behind is not one. -/
  retryAwaitsDecision : Bool
  /-- `OPS-48`: an episode settles, and gives its fence up, on the provider's recorded outcome. -/
  episodeAwaitsOutcome : Bool
  /-- `LDG-64`: seconds with no rate are the operator's, whenever the meter gets to them. -/
  rateOutageIsOperators : Bool
  /-- `LDG-38`: the gone-write posts the machine's last priced seconds, and the commitment that funds it
  waits for that posting. -/
  exitPostsIncrement : Bool
  /-- `LDG-38`: a scheduled cancellation's date stops the meter where it comes before the machine's
  end. -/
  cancellationDateStopsMeter : Bool
  /-- `LDG-38`: the stop boundary holds the whole mark, seconds booked as an outage included, and not the
  priced seconds alone. -/
  boundaryHoldsMark : Bool
  /-- `LDG-38`: an increment that ends at or before the high-water mark is discarded, not posted. -/
  markDiscardsReplays : Bool
  /-- `STO-56`: every configured account is discharged before the close, not just one. -/
  everyAccountDischarged : Bool
  /-- `STO-56`: the terminated-account exception needs evidence from establishment. -/
  requireTerminatedAttestation : Bool
  /-- `PRV-41`: a recorded `credentials_rejected` is read before each dispatch. -/
  haltDispatchOnAuthFailure : Bool
  /-- `PRV-41`: a refusal stops the credential, on every account configured with it. -/
  stopSharedCredential : Bool
  /-- `PRV-41`: a credential the provider has not accepted yet carries one request at a time. -/
  serializeUnprovenCredential : Bool
  deriving DecidableEq, Repr

/-- Every guard enabled. -/
@[req "LDG-9"]
def current : Guards :=
  { clampAtCommitment := true
    releasedDebitIsOperators := true
    debitsBoundToOrder := true
    sweepReadsClock := true
    workerCountsFromNow := true
    serializedAuth := true
    trackProviderOrders := true
    createAwaitsRecordAck := true
    observeConfirmsPresence := true
    resolutionReadsEvidence := true
    windowsRunFromWaitEnd := true
    waitEndsOnce := true
    matchOutlivesEmptySearch := true
    matchedGoneBooksOutage := true
    lateAttachEnqueuesCleanup := true
    syncCommitFailover := true
    matchingEstablishmentIsNoOp := true
    retryNamesLatestIncident := true
    cancelWaitsForRateTime := true
    dispatchAwaitsFenceAck := true
    oneCancelPerAttempt := true
    retryAwaitsDecision := true
    episodeAwaitsOutcome := true
    rateOutageIsOperators := true
    exitPostsIncrement := true
    cancellationDateStopsMeter := true
    boundaryHoldsMark := true
    markDiscardsReplays := true
    everyAccountDischarged := true
    requireTerminatedAttestation := true
    haltDispatchOnAuthFailure := true
    stopSharedCredential := true
    serializeUnprovenCredential := true }

/-! ## The system: a store history beside the outside world -/

/-- `wal` pairs each commit with the store it left, so a prefix of the history is a store. `acks`
records, per commit, whether its acknowledgement was received. `running` is false between a
failover's establishing commit and its acknowledgement. -/
structure SystemState where
  env            : Env
  base           : Db
  wal            : List (WalHistory.CommitId × Db)
  acks           : List WalHistory.Ack
  nextToken      : Nat
  running        : Bool
  lastDispatches : List AccountId
  deriving DecidableEq, Repr

def SystemState.init (credentials : List (AccountId × CredentialId))
    (rederivationSecs visibilitySecs negativeWindowSecs : Nat) : SystemState :=
  { env :=
      { now := 0, issued := [], pending := [], resources := [], terminated := [],
        credentials := credentials, stoppedCredentials := [], accepted := [], creates := [],
        waitEnds := [], findings := [], calls := [], settled := [], cancelsSent := [], rated := [],
        rateTime := [],
        rederivationSecs := rederivationSecs,
        visibilitySecs := visibilitySecs,
        negativeWindowSecs := negativeWindowSecs }
    base := .empty, wal := [], acks := [], nextToken := 0, running := true, lastDispatches := [] }

/-- The store after the first `n` commits of a history. -/
def snapAt (base : Db) (wal : List (WalHistory.CommitId × Db)) : Nat → Db
  | 0 => base
  | n + 1 => (wal[n]?.map (·.2)).getD base

/-- The live store: the one the whole history leaves. -/
def SystemState.db (s : SystemState) : Db := snapAt s.base s.wal s.wal.length

/-- The commit history, as `Provisiond.WalHistory` reads one. -/
@[req "STO-7"]
def SystemState.history (s : SystemState) : WalHistory.History := s.wal.map (·.1)

/-- What one admitted command does. -/
structure Effect where
  env        : Env
  db         : Db
  dispatched : List AccountId := []

/-- Append the effect's store as one commit, with or without its acknowledgement. -/
def commit (s : SystemState) (eff : Effect) (acked : Bool) : SystemState :=
  { s with
    env := eff.env
    wal := s.wal ++ [(⟨s.nextToken⟩, eff.db)]
    acks := s.acks ++ [⟨⟨s.nextToken⟩, s.wal.length, acked⟩]
    nextToken := s.nextToken + 1
    lastDispatches := eff.dispatched }

/-! ## What the theorems speak about -/

/-- The machine's own commitment is open (`LDG-62`). -/
def Funding (b : Books) (m : MachineId) (mr : MachineRecord) : Prop :=
  ∃ c, b.commitment mr.tenant (m, mr.fundedBy) = some c

/-- The machine has runway left at `now`: its own commitment is open and its stored date has not
been reached. `LDG-16`: "An instant reached has passed". A positive remaining amount is not enough:
between two meter postings it is stale, and it may belong to another order. -/
@[req "OPS-48"]
def Funded (now : Nat) (b : Books) (m : MachineId) (mr : MachineRecord) : Prop :=
  Funding b m mr ∧ now < mr.runwayUntil

/-- What the sweep reads: "where its stored `runway_until` has passed". Without the guard, the last
written amount alone. -/
@[req "LDG-16"]
def datePassed (g : Guards) (now : Nat) (b : Books) (m : MachineId) (mr : MachineRecord) : Bool :=
  if g.sweepReadsClock then decide (mr.runwayUntil ≤ now)
  else match b.commitment mr.tenant (m, mr.fundedBy) with
    | none => true
    | some c => decide (c.reserved ≤ 0)

/-- The date the cancellation worker re-derives at `now`, from what its transaction reads
(`OPS-41`). Without the guard it counts from the mark alone, which is the date the sweep already saw
pass. -/
@[req "OPS-41"]
def workerDate (g : Guards) (now : Nat) (b : Books) (m : MachineId) (mr : MachineRecord) : Nat :=
  if g.workerCountsFromNow then mr.deriveRunway now (b.usable m mr)
  else mr.mark + mr.secondsBought (b.usable m mr)

def openEpisodeOn (db : Db) (m : MachineId) : Bool :=
  db.episodeList.any (fun p => decide (p.2.machine = m) && p.2.state.isOpen)

/-- The resource has a row, and that row has runway left on the clock. -/
def TrackedWithActiveRunway (s : SystemState) (key : ResourceKey) : Prop :=
  ∃ m mr, s.db.machines m = some mr ∧ mr.key = key ∧ Funded s.env.now s.db.books m mr

/-- An open cancellation episode on the resource's machine, an unresolved create naming the
resource, or an account pass's report of it. -/
def HasOpenEpisodeOrReconciliation (db : Db) (key : ResourceKey) : Prop :=
  (∃ m mr, db.machines m = some mr ∧ mr.key = key ∧ openEpisodeOn db m = true) ∨
  db.Awaits key ∨ key ∈ db.reports

/-- The exhaustion sweep's own predicate: a present machine whose stored date has passed, with no
episode open. `sweep_opens_an_episode` is what makes this a state the system acts on and not a gap,
as soon as the machine's currency has a rate. -/
@[req "OPS-48"]
def SweepDue (s : SystemState) (key : ResourceKey) : Prop :=
  ∃ m mr, s.db.machines m = some mr ∧ mr.key = key ∧ mr.gone = false ∧
    mr.runwayUntil ≤ s.env.now ∧ openEpisodeOn s.db m = false

/-- A recovery incident is open, which is what its alarm reports. -/
@[req "STO-56"]
def IncidentAlarmActive (db : Db) : Prop :=
  ∃ inc, db.incident = some inc ∧ inc.closedAt = none

/-- The last transition sent a request to this account (`PRV-41`). -/
def DispatchedToProvider (s : SystemState) (acc : AccountId) : Prop :=
  acc ∈ s.lastDispatches

/-- Everything the provider has charged for a resource less what customers were actually debited for
it: the operator's whole exposure, absorbed amounts included. It is read from the provider's side, so
a row or a fee posting the store has lost raises it and never hides it. One rate stands for cost and
price, so no margin hides any of it either. -/
@[req "LDG-66"]
def operatorExposure (s : SystemState) (key : ResourceKey) : Rat :=
  (s.env.res key).charged - (s.db.books.customerDebited key : Rat)

/-- The provider's charge for the seconds recorded as `rate_outage` deficiency, in its own currency
(`LDG-64`). No posting holds it. -/
@[req "LDG-64"]
def rateOutageCost (s : SystemState) (key : ResourceKey) : Rat :=
  (s.env.res key).rate * (s.db.books.outageSecs key : Rat)

/-- The part of that exposure nothing in the store accounts for yet, time and fees alike. -/
@[req "LDG-38"]
def unbilledProviderCost (s : SystemState) (key : ResourceKey) : Rat :=
  (s.env.res key).charged -
    ((s.db.books.usageComputed key : Rat) + (s.db.books.feeComputed key : Rat) + rateOutageCost s key)

/-- No machine row names this resource. -/
def Unrecorded (db : Db) (key : ResourceKey) : Prop :=
  ∀ m mr, db.machines m = some mr → mr.key ≠ key

/-! ## Commands -/

/-- What a running component, or the operator through it, commits to the store. -/
inductive Command
  | enrolTenant (tid : TenantId)
  | deposit (tid : TenantId) (amount : Int)
  | attributeDeposit (src dst : TenantId) (amount : Int)
  | takeSnapshot (tid : TenantId)
  | openCommitment (tid : TenantId) (m : MachineId) (order : OperationId) (acc : AccountId)
      (purpose : CommitmentPurpose) (amount : Int)
  | extendCommitment (tid : TenantId) (m : MachineId) (amount : Int)
  | openRunway (tid : TenantId) (m : MachineId) (order : OperationId) (amount : Int)
  | releaseCommitment (tid : TenantId) (m : MachineId) (order : OperationId)
  | postFee (order : OperationId) (amount : Nat)
  | meterMachine (m : MachineId) (dt : Nat)
  | resetMeterPeriod (m : MachineId)
  | rederiveRunway (m : MachineId)
  | provisionMachine (tid : TenantId) (m : MachineId) (order : OperationId) (key : ResourceKey)
      (cur : CurrencyId) (rate credit : Rat) (attachments setupFee firstUnit : Nat)
  | ambiguousCreate (tid : TenantId) (m : MachineId) (order : OperationId) (key : ResourceKey)
      (cur : CurrencyId) (rate : Rat) (setupFee firstUnit : Nat)
  | endCreateWait (order : OperationId)
  | resolveObserved (order : OperationId) (credit : Rat) (attachments : Nat) (cleanup : EpisodeId)
  | resolveAbsent (order : OperationId)
  | dismissReport (key : ResourceKey)
  | sweepExhausted (m : MachineId) (eid : EpisodeId)
  | decideCancellation (eid : EpisodeId)
  | episodeEvent (eid : EpisodeId) (ev : Tables.Event)
  | recordGone (m : MachineId)
  | releaseAttachment (m : MachineId)
  | recordUnreachable (acc : AccountId)
  | recordHealthy (acc : AccountId)
  | recordTerminated (acc : AccountId)
  | authRefusal (req : Request)
  | replaceCredential (acc : AccountId) (cred : CredentialId)
  | startParent (op : OperationId)
  | resolveParent (op : OperationId)
  | markStep
  | accountPass (acc : AccountId)
  | recordAttestation (att : Attestation)
  | closeIncident (incidentId : Nat)
  deriving DecidableEq, Repr

/-! ### Money -/

def bookEnrol (b : Books) (tid : TenantId) : Option Books :=
  match assocGet b.tenantList tid with
  | some _ => none
  | none =>
    some { b with
      tenantList := assocSet b.tenantList tid
        { ledgerSum := 0, available := 0, snapshotAvailable := 0, commitmentList := [] } }

def bookDeposit (b : Books) (tid : TenantId) (amount : Int) : Option Books :=
  match assocGet b.tenantList tid with
  | none => none
  | some t =>
    if 0 ≤ amount then
      some { b with
        tenantList := assocSet b.tenantList tid
          { t with ledgerSum := t.ledgerSum + amount, available := t.available + amount }
        totalDeposits := b.totalDeposits + amount }
    else none

/-- `WIR-42`'s correction pair: one amount leaves one tenant's ledger and enters another's. -/
def bookAttribute (b : Books) (src dst : TenantId) (amount : Int) : Option Books :=
  match assocGet b.tenantList src, assocGet b.tenantList dst with
  | some tSrc, some tDst =>
    if src ≠ dst ∧ 0 ≤ amount ∧ amount ≤ tSrc.available then
      some { b with
        tenantList := assocSet
          (assocSet b.tenantList src
            { tSrc with ledgerSum := tSrc.ledgerSum - amount
                        available := tSrc.available - amount })
          dst
          { tDst with ledgerSum := tDst.ledgerSum + amount
                      available := tDst.available + amount } }
    else none
  | _, _ => none

def bookSnapshot (b : Books) (tid : TenantId) : Option Books :=
  match assocGet b.tenantList tid with
  | none => none
  | some t =>
    some { b with
      tenantList := assocSet b.tenantList tid { t with snapshotAvailable := t.available } }

/-- `LDG-9`: "The spending authority check is `available ≥ required_commitment`". -/
@[req "LDG-9"]
def bookOpen (g : Guards) (b : Books) (tid : TenantId) (k : Slot) (acc : AccountId)
    (purpose : CommitmentPurpose) (amount : Int) : Option Books :=
  match assocGet b.tenantList tid with
  | none => none
  | some t =>
    match t.commitments k with
    | some _ => none
    | none =>
      if 0 ≤ amount ∧ amount ≤ (if g.serializedAuth then t.available else t.snapshotAvailable) then
        some { b with
          tenantList := assocSet b.tenantList tid
            { t with
              available := t.available - amount
              commitmentList := assocSet t.commitmentList k
                { account := acc, purpose := purpose, reserved := amount } } }
      else none

/-- `LDG-62`: an extension adds to the open commitment from the live balance. It buys something: an
extension by nothing would move the date for free. -/
@[req "LDG-62"]
def bookExtend (b : Books) (tid : TenantId) (k : Slot) (amount : Int) : Option Books :=
  match assocGet b.tenantList tid with
  | none => none
  | some t =>
    match t.commitments k with
    | none => none
    | some c =>
      if 0 < amount ∧ amount ≤ t.available then
        some { b with
          tenantList := assocSet b.tenantList tid
            { t with
              available := t.available - amount
              commitmentList := assocSet t.commitmentList k
                { c with reserved := c.reserved + amount } } }
      else none

/-- `LDG-32`: the remaining amount goes back in full. When that may happen is `releasable`'s. -/
@[req "LDG-32"]
def bookRelease (b : Books) (tid : TenantId) (k : Slot) : Option Books :=
  match assocGet b.tenantList tid with
  | none => none
  | some t =>
    match t.commitments k with
    | none => none
    | some c =>
      some { b with
        tenantList := assocSet b.tenantList tid
          { t with
            available := t.available + c.reserved
            commitmentList := assocErase t.commitmentList k } }

/-- `LDG-39`: the commitment that pays for an obligation, which is the one opened for its machine under
its own order and no other. A replacement create's commitment and an extension's are other slots, so
neither ever pays a fee of the order before them. Without the guard only the machine and the purpose
are compared, and a replacement create's commitment passes. -/
@[req "LDG-39"]
def TenantState.payer (g : Guards) (t : TenantState) (o : Obligation) : Option (Slot × Commitment) :=
  if g.debitsBoundToOrder then
    (t.commitments (o.machine, o.order)).map (fun c => ((o.machine, o.order), c))
  else t.commitmentList.find? (fun p => decide (p.1.1 = o.machine) && o.kind.drawsOn p.2.purpose)

/-- A debit with no commitment it may draw on. `LDG-39` says "the fee is an operator deficiency
(`LDG-66`, cause `unrecoverable_setup_fee`) and the customer is not charged"; without the guard it
is taken from the tenant's available balance. -/
@[req "LDG-39"]
def bookUnpaired (g : Guards) (b : Books) (t : TenantState) (o : Obligation) (computed : Int) :
    Books :=
  let customer := if g.releasedDebitIsOperators then 0 else computed
  { b with
    tenantList := assocSet b.tenantList o.tenant
      { t with ledgerSum := t.ledgerSum - customer, available := t.available - customer }
    postings := ⟨o, computed, customer, false⟩ :: b.postings }

/-- Every machine-attributable debit, usage and fees alike, through `Provisiond.Ledger.clamp`:
the ledger entry and the commitment fall together, and the rest is the operator's (`LDG-31`). -/
@[req "LDG-31"]
def bookDebit (g : Guards) (b : Books) (o : Obligation) (computed : Int) : Option Books :=
  match assocGet b.tenantList o.tenant with
  | none => none
  | some t =>
    match t.payer g o with
    | none => some (bookUnpaired g b t o computed)
    | some (k, c) =>
      let customer :=
        if g.clampAtCommitment then (Ledger.clamp c.reserved computed).1 else computed
      some { b with
        tenantList := assocSet b.tenantList o.tenant
          { t with
            ledgerSum := t.ledgerSum - customer
            commitmentList := assocSet t.commitmentList k
              { c with reserved := c.reserved - customer } }
        postings := ⟨o, computed, customer, true⟩ :: b.postings }

/-- One meter increment of `dt` seconds of this machine through `LDG-38`'s recurrence. "**an increment
whose end instant is at or before that mark MUST be discarded, not posted**": one of no seconds ends at
the mark, so it leaves the books as they are. Without the guard it is posted, for 0 sat. -/
@[req "LDG-38"]
def bookIncrement (g : Guards) (b : Books) (m : MachineId) (mr : MachineRecord) (dt : Nat) :
    Option Books :=
  if g.markDiscardsReplays = true ∧ dt = 0 then some b
  else bookDebit g b (mr.usage m) (Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit)

/-- `LDG-64`: no-rate seconds go to the operator as elapsed time. No tenant, posting or satoshi amount
is touched. -/
@[req "LDG-64"]
def bookOutage (b : Books) (o : Obligation) (secs : Nat) : Books :=
  if secs = 0 then b else { b with outages := ⟨o, secs⟩ :: b.outages }

/-- A create's fees settle together, each as its own posting under the create's own order
(`LDG-39`, `LDG-67`). -/
@[req "LDG-67"]
def bookCreateFees (g : Guards) (b : Books) (r : ParkedCreate) : Option Books :=
  (bookDebit g b (r.owes .setupFee) r.setupFee).bind
    (fun b' => bookDebit g b' (r.owes .firstUnit) r.firstUnit)

/-- `LDG-39` for a machine that landed and is gone: "the fee is an **operator deficiency**" "and the
customer is not charged". -/
@[req "LDG-39"]
def bookAbsorbed (b : Books) (r : ParkedCreate) : Books :=
  { b with postings := ⟨r.owes .firstUnit, r.firstUnit, 0, false⟩ ::
      ⟨r.owes .setupFee, r.setupFee, 0, false⟩ :: b.postings }

/-- `LDG-32` on a create resolved absent: its own commitment, where it is still open, closes and
goes back in full. One that `OPS-33` already released, or a replacement's under the same machine id,
is left alone. -/
@[req "LDG-32"]
def bookReleaseOwn (b : Books) (r : ParkedCreate) : Books :=
  (bookRelease b r.tenant (r.machine, r.order)).getD b

/-- A command that touches the books and nothing else. -/
def onBooks (s : SystemState) (b : Option Books) : Option Effect :=
  b.map (fun b' => { env := s.env, db := { s.db with books := b' } })

/-- An operation id is spent on the commitment opened with it, and stays spent whatever becomes of
the store. A create's commitment is for a machine that does not exist yet; one for a machine that
does is an extension's (`cmdOpenRunway`). A machine id that has a commitment open gets no second one
here. -/
@[req "LDG-39"]
def cmdOpen (g : Guards) (s : SystemState) (tid : TenantId) (m : MachineId) (order : OperationId)
    (acc : AccountId) (purpose : CommitmentPurpose) (amount : Int) : Option Effect :=
  if order ∈ s.env.issued ∨ purpose = .extension ∨
      (purpose = .create ∧ s.db.machines m ≠ none) ∨ s.db.books.holds tid m = true then none
  else (bookOpen g s.db.books tid (m, order) acc purpose amount).map (fun b =>
    { env := { s.env with issued := order :: s.env.issued }
      db := { s.db with books := b, orders := (order, ⟨tid, m, acc, purpose⟩) :: s.db.orders } })

/-- What an extension needs of the machine row, all in its own transaction: it is this tenant's, it
is present, "`machines.destroy_committed IS NULL`", and its currency has a rate (`LDG-40`: "With no
rate for the machine's currency an extension halts"). -/
@[req "LDG-62"]
def extendable (s : SystemState) (tid : TenantId) (mr : MachineRecord) : Prop :=
  mr.tenant = tid ∧ mr.gone = false ∧ mr.fencedBy = none ∧ mr.currency ∈ s.env.rated

instance (s : SystemState) (tid : TenantId) (mr : MachineRecord) : Decidable (extendable s tid mr) := by
  unfold extendable; infer_instance

/-- `LDG-62`'s extension of the commitment that funds the machine. The date is derived again in the
same commit. -/
@[req "LDG-62"]
def cmdExtend (s : SystemState) (tid : TenantId) (m : MachineId) (amount : Int) : Option Effect :=
  match s.db.machines m with
  | none => none
  | some mr =>
    if extendable s tid mr then
      (bookExtend s.db.books tid (m, mr.fundedBy) amount).map (fun b =>
        { env := s.env
          db := { s.db with
            books := b
            machineList := assocSet s.db.machineList m (mr.rederived s.env.now b m) } })
    else none

/-- `LDG-62`: an extension opens a commitment where the machine has none of its own, which is
`OPS-36`'s way for a late attach to survive. It opens under an operation id of its own, and from then
on that is the operation that funds the row, so no obligation of the earlier order can reach it
(`LDG-39`). A replacement create's commitment open under the same machine id is another order's: it
neither stops the extension nor changes with it. -/
@[req "LDG-62"]
def cmdOpenRunway (g : Guards) (s : SystemState) (tid : TenantId) (m : MachineId)
    (order : OperationId) (amount : Int) : Option Effect :=
  match s.db.machines m with
  | none => none
  | some mr =>
    if extendable s tid mr ∧ s.db.books.commitment tid (m, mr.fundedBy) = none ∧
        order ∉ s.env.issued ∧ 0 < amount then
      (bookOpen g s.db.books tid (m, order) mr.key.1 .extension amount).map (fun b =>
        { env := { s.env with issued := order :: s.env.issued }
          db := { s.db with
            books := b
            orders := (order, ⟨tid, m, mr.key.1, .extension⟩) :: s.db.orders
            machineList := assocSet s.db.machineList m
              (MachineRecord.rederived { mr with fundedBy := order } s.env.now b m) } })
    else none

/-- Where a create's windows start (`PRV-36`): at the end of its wait, and nowhere while it still waits.
Without the guard they run from the dispatch. -/
@[req "PRV-36"]
def ParkedCreate.windowStart (g : Guards) (r : ParkedCreate) : Option Nat :=
  if g.windowsRunFromWaitEnd then r.waitEndedAt else r.waitEndedAt.map (fun _ => r.sentAt)

/-- A recorded lookup of this create, asked `secs` or more after its windows started, came back with a
finding `p` accepts. -/
@[req "OPS-27"]
def evidenced (g : Guards) (e : Env) (r : ParkedCreate) (secs : Nat) (p : Finding → Bool) : Bool :=
  match r.windowStart g with
  | none => false
  | some w => e.findings.any (fun f =>
      decide (f.order = r.order) && decide (f.key = r.key) && decide (w + secs ≤ f.askedAt) &&
        p f.result)

/-- The row with the date of its accepted cancellation, taken from the answer the engine recorded where
the row has none yet. A failover can lose the commit that stored the date and not the answer, so the meter
and the gone-write read it again in the commit that charges (`LDG-38`: "MUST be re-read inside the
same"). -/
@[req "LDG-38"]
def MachineRecord.dated (mr : MachineRecord) (e : Env) (m : MachineId) : MachineRecord :=
  { mr with endsAt := mr.endsAt.or (e.heardDate m) }

/-- The seconds the resource billed past the cancellation date `ends`, with a rate or without one. The
stop boundary "is the earlier of its `effective_cancellation_date` and any gone observation" (`LDG-38`),
and a machine the provider stopped bills no more, so taking these off is that minimum. They are the
operator's. -/
@[req "LDG-38"]
def Resource.late (g : Guards) (res : Resource) (ends : Option Nat) (rated : Bool) : Nat :=
  if g.cancellationDateStopsMeter then
    match ends with
    | none => 0
    | some d => secsPast d rated res.spans
  else 0

/-- The machine's stop boundary as an instant: the earlier of its cancellation date and the last second
the provider billed (`LDG-38`), and never before `billableFrom`. A date before `billableFrom` puts the
boundary there; the mark is never below it, so no time is chargeable. -/
@[req "LDG-38"]
def MachineRecord.stopBoundary (g : Guards) (mr : MachineRecord) (res : Resource) : Nat :=
  mr.billableFrom +
    (res.billedSecs - res.late g mr.endsAt true - res.late g mr.endsAt false)

/-- The seconds the meter may still charge a customer for: billed with a rate in force (`LDG-64`), up to
the machine's stop boundary (`LDG-38`), and not posted yet; and never more than the mark has left before
that boundary. An outage booked before the engine heard of the date can hold the mark at the boundary
with priced seconds before it still unposted. They are discarded then: "an increment whose end instant is
at or before that mark MUST be discarded, not posted". Without the rate guard, every second between the
mark and the boundary. -/
@[req "LDG-64"]
def MachineRecord.chargeable (g : Guards) (mr : MachineRecord) (res : Resource) : Nat :=
  let room := mr.stopBoundary g res - mr.mark
  if g.rateOutageIsOperators then
    let priced := res.billedSecs - res.unratedSecs - res.late g mr.endsAt true - mr.meteredSecs
    if g.boundaryHoldsMark then min priced room else priced
  else room

/-- A lookup of this create has read its machine gone. The provider bills it no more and never will, so no
earlier answer counts against this one. -/
@[req "OPS-27"]
def goneRecorded (e : Env) (r : ParkedCreate) : Bool :=
  e.findings.any (fun f => decide (f.order = r.order ∧ f.key = r.key ∧ f.result = .gone))

/-- A lookup of this order has matched it, with a machine or still in progress. `OPS-33`: "the
negative window MUST NOT run against a matched order that is still in progress", so no empty search,
whenever it was asked, counts against either. -/
@[req "OPS-33"]
def Env.matched (e : Env) (order : OperationId) (key : ResourceKey) : Bool :=
  e.findings.any (fun f => decide (f.order = order ∧ f.key = key ∧
    (f.result = .found ∨ f.result = .provisioning)))

/-- The same, of a parked create. -/
@[req "OPS-33"]
def matchRecorded (e : Env) (r : ParkedCreate) : Bool := e.matched r.order r.key

/-- When a commitment may close (`LDG-32`, `OPS-33`). A create that may have been sent holds it until a
search asked after the negative window came back empty, and holds it still once any lookup has matched
the order, found or in progress. A machine it funds holds it until the machine is recorded gone, its
priced seconds are all posted (`LDG-38`) and its attachments are released. -/
@[req "OPS-33"]
def releasable (g : Guards) (s : SystemState) (tid : TenantId) (m : MachineId) (order : OperationId) :
    Prop :=
  (∀ r ∈ s.db.unresolved, r.order = order →
    evidenced g s.env r s.env.negativeWindowSecs
        (fun f => decide (f = .empty true) || decide (f = .empty false)) = true ∧
      (g.matchOutlivesEmptySearch = true → matchRecorded s.env r = false)) ∧
  (∀ mr ∈ s.db.machines m, mr.tenant = tid → mr.fundedBy = order →
    mr.gone = true ∧
      (g.exitPostsIncrement = true → mr.chargeable g (s.env.res mr.key) = 0) ∧
      mr.unreleasedAttachments = 0)

instance (g : Guards) (s : SystemState) (tid : TenantId) (m : MachineId) (order : OperationId) :
    Decidable (releasable g s tid m order) := by
  unfold releasable; infer_instance

/-- `LDG-32`'s close, and `OPS-33`'s early one while the order is still unresolved. -/
@[req "LDG-32"]
def cmdRelease (g : Guards) (s : SystemState) (tid : TenantId) (m : MachineId) (order : OperationId) :
    Option Effect :=
  if releasable g s tid m order then onBooks s (bookRelease s.db.books tid (m, order)) else none

/-- An operation fee the provider charges on a settled machine, posted under the operation it arose
from: the machine's own order, or a wind-down operation on it. The provider's charge stands whether
or not the posting lasts. -/
@[req "LDG-39"]
def cmdFee (g : Guards) (s : SystemState) (acked : Bool) (order : OperationId) (amount : Nat) :
    Option Effect :=
  match assocGet s.db.orders order with
  | none => none
  | some o =>
    match s.db.machines o.machine with
    | none => none
    | some mr =>
      if 0 < amount ∧ o.tenant = mr.tenant ∧ (order = mr.order ∨ o.purpose = .windDown) then
        (bookDebit g s.db.books ⟨o.tenant, o.machine, order, mr.key, .operationFee⟩ amount).map
          (fun b => { env := s.env.setRes mr.key ((s.env.res mr.key).charge amount acked)
                      db := { s.db with books := b } })
      else none

/-- The no-rate seconds the row has not accounted for yet, up to its stop boundary: "An exit while no
qualifying return exists closes at its valid meter-stop instant" (`LDG-64`). -/
@[req "LDG-64"]
def MachineRecord.outageOwed (g : Guards) (mr : MachineRecord) (res : Resource) : Nat :=
  if g.rateOutageIsOperators then res.unratedSecs - res.late g mr.endsAt false - mr.absorbedSecs else 0

/-- One increment through `LDG-38`'s recurrence. It charges for seconds that had a rate and for no
others, none that takes the mark past an accepted cancellation's date, and only while the machine's
currency has a rate to post them at; the same commit records every no-rate second up to there and since
the last one as the operator's `rate_outage` deficiency (`LDG-64`). With no rate in force it may still run
for that record, with no seconds to charge and so no posting. Metering runs whatever the commitment holds;
the clamp decides who pays. It writes no runway date: `05-persistence.md` names that column's writers and
the meter is not one. -/
@[req "LDG-38"]
def cmdMeter (g : Guards) (s : SystemState) (acked : Bool) (m : MachineId) (dt : Nat) :
    Option Effect :=
  match (s.db.machines m).map (·.dated s.env m) with
  | none => none
  | some mr =>
    let out := mr.outageOwed g (s.env.res mr.key)
    if dt ≤ mr.chargeable g (s.env.res mr.key) ∧ (mr.currency ∈ s.env.rated ∨ dt = 0) then
      match bookIncrement g s.db.books m mr dt with
      | none => none
      | some b =>
        some {
          env := if acked then s.env.setRes mr.key ((s.env.res mr.key).consume (dt + out)) else s.env
          db := { s.db with
            books := bookOutage b (mr.usage m) out
            machineList := assocSet s.db.machineList m
              { mr with
                meteredSecs := mr.meteredSecs + dt
                absorbedSecs := mr.absorbedSecs + out
                roundingCredit :=
                  Meter.nextCredit (mr.providerRate * (dt : Rat)) mr.roundingCredit } } }
    else none

/-- Replace one machine row and nothing else. -/
def onRow (s : SystemState) (m : MachineId) (f : MachineRecord → Option MachineRecord) :
    Option Effect :=
  match s.db.machines m with
  | none => none
  | some mr =>
    (f mr).map (fun mr' =>
      { env := s.env, db := { s.db with machineList := assocSet s.db.machineList m mr' } })

/-- `PRV-13e`'s re-derivation: the date alone is written, in either direction, and never the
commitment. It halts while the currency has no rate (`LDG-40`). -/
@[req "PRV-13e"]
def cmdRederive (s : SystemState) (m : MachineId) : Option Effect :=
  onRow s m (fun mr =>
    if mr.currency ∈ s.env.rated then some (mr.rederived s.env.now s.db.books m) else none)

/-! ### Provider orders -/

/-- Whether the engine may send this account a request. The process's own stop is read by
credential, so it covers every account configured with it; so is the rule before the provider's
first acceptance, "at most one request outstanding on it". The recorded status is read by account.
`PRV-41` says it "MUST send none on the account while it reads `credentials_rejected`". Every
request in this module passes here. -/
@[req "PRV-41"]
def mayDispatch (g : Guards) (s : SystemState) (acc : AccountId) : Bool :=
  (match s.env.credentialOf acc with
   | none => false
   | some cred =>
     (!g.stopSharedCredential || !s.env.stoppedCredentials.contains cred) &&
     (!g.serializeUnprovenCredential || s.env.accepted.contains cred ||
       !s.env.outstandingOn cred)) &&
  (match s.db.status acc with
   | .healthy => true
   | .authHalted => !g.haltDispatchOnAuthFailure
   | .unreachable | .terminated => false)

def noRowFor (db : Db) (key : ResourceKey) : Bool :=
  db.machineList.all (fun p => decide (p.2.key ≠ key))

/-- No unresolved create is waiting for this resource. -/
def noneAwaits (db : Db) (key : ResourceKey) : Bool :=
  db.unresolved.all (fun r => decide (r.key ≠ key))

/-- The row a settled create leaves. Its rate, its currency and its first billed instant are what the
provider told of the machine, its own create funds it, and its date is derived in the same commit from
the books the fees left. -/
def freshRow (now : Nat) (b : Books) (r : ParkedCreate) (seen : Seen) (credit : Rat)
    (attachments : Nat) : MachineRecord :=
  MachineRecord.rederived
    { tenant := r.tenant, key := r.key, order := r.order, fundedBy := r.order
      billableFrom := seen.startedAt, currency := seen.currency, providerRate := seen.rate
      meteredSecs := 0, absorbedSecs := 0, roundingCredit := credit, gone := false
      runwayUntil := 0, endsAt := none, fencedBy := none, unreleasedAttachments := attachments }
    now b r.machine

/-- What the recorded lookups read of this create's machine. `cmdObserved` asks only where one found it;
with that guard off there may be none, and then the provider's own state stands in. -/
@[req "OPS-27"]
def Env.seenFor (e : Env) (r : ParkedCreate) : Seen :=
  (e.findings.findSome? (fun f =>
    if f.order = r.order ∧ f.key = r.key then f.seen else none)).getD (e.res r.key).seen

/-- What every create needs before it is sent: an open create commitment for the machine on that
account, whose order has not been sent before, a rate for its currency (`LDG-40`: a create "MUST
halt" without one) and a resource nothing else stands for. An account the provider has ended takes
no order, whatever the store says of it. -/
def createReady (g : Guards) (s : SystemState) (m : MachineId) (order : OperationId)
    (key : ResourceKey) (cur : CurrencyId) (rate : Rat) (c : Commitment) : Prop :=
  0 < rate ∧ mayDispatch g s key.1 = true ∧ (s.env.res key).status = .absent ∧
    s.db.machines m = none ∧ noRowFor s.db key = true ∧ noneAwaits s.db key = true ∧
    c.account = key.1 ∧ c.purpose = .create ∧ order ∉ s.db.dispatched ∧ cur ∈ s.env.rated

instance (g : Guards) (s : SystemState) (m : MachineId) (order : OperationId) (key : ResourceKey)
    (cur : CurrencyId) (rate : Rat) (c : Commitment) :
    Decidable (createReady g s m order key cur rate c) := by
  unfold createReady; infer_instance

/-- No lookup of this order has been recorded and no wait for it has ended: a new request starts with
neither. -/
def Env.forget (e : Env) (order : OperationId) : Env :=
  { e with
    findings := e.findings.filter (fun f => decide (f.order ≠ order))
    waitEnds := e.waitEnds.filter (fun p => decide (p.1 ≠ order)) }

/-- The first end of this order's wait stands, also where a rollback makes the engine record it again.
Without the guard the repeat records now. -/
@[req "PRV-36"]
def Env.endWait (g : Guards) (e : Env) (order : OperationId) : Env :=
  { e with waitEnds :=
      if g.waitEndsOnce = true ∧ (e.waitEnd order).isSome = true then e.waitEnds
      else (order, e.now) :: e.waitEnds }

/-- An order that settles: the provider starts billing, and the row and the fee debits land in the
same commit. The one step stands for the acknowledged commit that records the order, the order, and
its settlement, so with the guard its commit is acknowledged; an order whose settlement is lost is
`cmdAmbiguous` followed by an unacknowledged `cmdObserved`. The provider's answer is an acceptance
of the credential. -/
@[req "OPS-43"]
def cmdProvision (g : Guards) (s : SystemState) (acked : Bool) (tid : TenantId) (m : MachineId)
    (order : OperationId) (key : ResourceKey) (cur : CurrencyId) (rate credit : Rat)
    (attachments setupFee firstUnit : Nat) : Option Effect :=
  match s.db.books.commitment tid (m, order) with
  | none => none
  | some c =>
    if createReady g s m order key cur rate c ∧ (0 ≤ credit ∧ credit < 1) ∧
        key.1 ∉ s.env.terminated ∧ (g.createAwaitsRecordAck = true → acked = true) then
      let r : ParkedCreate := ⟨order, tid, m, key, cur, s.env.now, none, setupFee, firstUnit⟩
      let res := Resource.start order cur rate s.env.now r.fees acked
      (bookCreateFees g s.db.books r).map (fun b =>
        { env := ((s.env.setRes key res).forget order).accept key.1
          db := { s.db with
            books := b
            machineList := assocSet s.db.machineList m
              (freshRow s.env.now b r res.seen credit attachments)
            dispatched := order :: s.db.dispatched }
          dispatched := [key.1] })
    else none

/-- An order sent, with its reply still to come or never to. "Step 9 MUST begin only after step 8's
transaction is acknowledged", so with the guard the commit that records it is acknowledged. Whether
it lands is the provider's to say, by `Event.createLands`, and the store does not see that. The record
parks the fees the order would carry. No customer is debited until the create resolves. The request
stays outstanding, and counts against an unproven credential, until `cmdEndWait`. -/
@[req "OPS-27"]
def cmdAmbiguous (g : Guards) (s : SystemState) (acked : Bool) (tid : TenantId) (m : MachineId)
    (order : OperationId) (key : ResourceKey) (cur : CurrencyId) (rate : Rat)
    (setupFee firstUnit : Nat) : Option Effect :=
  match s.db.books.commitment tid (m, order) with
  | none => none
  | some c =>
    if createReady g s m order key cur rate c ∧ (g.createAwaitsRecordAck = true → acked = true) then
      let r : ParkedCreate := ⟨order, tid, m, key, cur, s.env.now, none, setupFee, firstUnit⟩
      some {
        env := { s.env.forget order with
          pending := ⟨key.1, .create order⟩ :: s.env.pending
          creates := ⟨order, key, cur, rate, r.fees⟩ :: s.env.creates }
        db := { s.db with
          unresolved := if g.trackProviderOrders then r :: s.db.unresolved else s.db.unresolved
          dispatched := order :: s.db.dispatched }
        dispatched := [key.1] }
    else none

def parkedFor (db : Db) (order : OperationId) : Option ParkedCreate :=
  db.unresolved.find? (fun r => decide (r.order = order))

/-- The parked create with its wait ended at `at_`. -/
def ParkedCreate.endWait (order : OperationId) (at_ : Nat) (r : ParkedCreate) : ParkedCreate :=
  if r.order = order then { r with waitEndedAt := some at_ } else r

/-- `PRV-36`: the engine stops waiting for the create's reply, at the call's deadline or because the
process that sent it is gone, and records when. That ends nothing on the provider's side: an order that
has not landed yet may still land, now or after a search. A lost reply accepts no credential. A wait ends
once: where a failover lost the commit that recorded it, the repeat writes the instant it first ended
at, so what a lookup answered in between is as timely as it was. -/
@[req "PRV-36"]
def cmdEndWait (g : Guards) (s : SystemState) (order : OperationId) : Option Effect :=
  match parkedFor s.db order with
  | none => none
  | some r =>
    if r.waitEndedAt = none then
      some {
        env := { s.env.endWait g order with
          pending := s.env.pending.erase ⟨r.key.1, .create order⟩ }
        db := { s.db with
          unresolved := s.db.unresolved.map
            (ParkedCreate.endWait order
              (if g.waitEndsOnce then (s.env.waitEnd order).getD s.env.now else s.env.now)) } }
    else none

/-- `OPS-36`'s attach, on a recorded lookup that found the order by its correlator and the machine by a
direct read (`OPS-27`). The provider is not read here: the decision and everything the new row says of
the machine come from what was recorded, which is all a halted account has. `LDG-67`'s parked
obligations settle in the same commit: against the create's own commitment where that is still open,
and otherwise as the operator's. Where the create's commitment is gone nothing here funds the machine:
the same commit opens the cleanup cancellation's episode under `cleanup`, and survival takes an
extension before its fence. Once any lookup has read the machine gone it is not attached, whatever an
earlier one found: it resolves absent, and no customer is debited for it. -/
@[req "OPS-36"]
def cmdObserved (g : Guards) (s : SystemState) (acked : Bool) (order : OperationId)
    (credit : Rat) (attachments : Nat) (cleanup : EpisodeId) : Option Effect :=
  match parkedFor s.db order with
  | none => none
  | some r =>
    if s.db.machines r.machine = none ∧ (0 ≤ credit ∧ credit < 1) ∧
        (g.resolutionReadsEvidence = true → evidenced g s.env r 0 (fun f =>
          decide (f = .found) || (!g.observeConfirmsPresence && decide (f = .gone))) = true) ∧
        (g.observeConfirmsPresence = true → goneRecorded s.env r = false) ∧
        noRowFor s.db r.key = true ∧
        assocGet s.db.episodeList cleanup = none then
      (bookCreateFees g s.db.books r).map (fun b =>
        let mr := freshRow s.env.now b r (s.env.seenFor r) credit attachments
        { env := s.env.setRes r.key ((s.env.res r.key).settle r.fees acked)
          db := { s.db with
            books := b
            machineList := assocSet s.db.machineList r.machine mr
            episodeList :=
              if (b.commitment r.tenant (r.machine, r.order)).isSome ||
                  !g.lateAttachEnqueuesCleanup then s.db.episodeList
              else assocSet s.db.episodeList cleanup ⟨r.machine, .attempting, 0, none⟩
            unresolved := s.db.unresolved.filter (fun x => decide (x ≠ r)) } })
    else none

/-- Settles an unresolved create on recorded evidence that nothing of it is left, and closes the
create's own commitment with it (`LDG-32`). Two findings reach it. A lookup asked past the visibility
window matched the order and read its machine gone: its fees are the operator's, and so are the seconds
it ran with no rate in force, which no row will ever be metered for (`LDG-64`). Or an authoritative
search asked past the negative window came back empty, and no lookup had matched the order (`OPS-33`). A
search that cannot be made authoritative settles nothing, and neither does a lookup that was never sent.
Either way the order leaves the unresolved list and its id stays in `dispatched`, so it never attaches or
debits anything again. -/
@[req "OPS-27"]
def cmdAbsent (g : Guards) (s : SystemState) (acked : Bool) (order : OperationId) : Option Effect :=
  match parkedFor s.db order with
  | none => none
  | some r =>
    let rest := s.db.unresolved.filter (fun x => decide (x ≠ r))
    if (s.db.machines r.machine).any (fun mr => decide (mr.fundedBy = r.order)) = true ∨
        noRowFor s.db r.key = false then none
    else if evidenced g s.env r s.env.visibilitySecs (fun f => decide (f = .gone)) = true then
      some { env := s.env.setRes r.key ((s.env.res r.key).settle r.fees acked)
             db := { s.db with
               books := bookOutage (bookAbsorbed (bookReleaseOwn s.db.books r) r) (r.owes .usage)
                 (if g.matchedGoneBooksOutage then (s.env.res r.key).unratedSecs else 0)
               unresolved := rest } }
    else if (g.matchOutlivesEmptySearch = true → matchRecorded s.env r = false) ∧
        (g.resolutionReadsEvidence = true → evidenced g s.env r s.env.negativeWindowSecs
          (fun f => decide (f = .empty true)) = true) then
      some { env := s.env
             db := { s.db with books := bookReleaseOwn s.db.books r, unresolved := rest } }
    else none

/-- `OPS-27`'s lookup goes out: a request like any other, refused by the recorded stop and by an
outstanding one on an unproven credential (`PRV-41`), and never before the visibility window has
passed since the create's wait ended (`PRV-36`). -/
@[req "PRV-41"]
def stepLookup (g : Guards) (s : SystemState) (order : OperationId) : Option SystemState :=
  match parkedFor s.db order with
  | none => none
  | some r =>
    if s.running = true ∧ (∃ w ∈ r.windowStart g, w + s.env.visibilitySecs ≤ s.env.now) ∧
        mayDispatch g s r.key.1 = true then
      some { s with
        env := { s.env with
          pending := ⟨r.key.1, .lookup order r.key s.env.now⟩ :: s.env.pending }
        lastDispatches := [r.key.1] }
    else none

/-- What the provider may answer a lookup with. A match and the read behind it are true when given, and
one in progress is an order that was sent and has not landed. An authoritative empty answer may be wrong
inside the negative window, about an order that has landed or about one that is still to land. Asked after that window it is right: the order has not landed. A
search that is not authoritative may come back empty at any time. -/
@[req "OPS-27"]
def Finding.Truthful (e : Env) (order : OperationId) (key : ResourceKey) (askedAt : Nat) :
    Finding → Prop
  | .found => (e.res key).status = .billing ∧ (e.res key).order = some order
  | .gone => (e.res key).status = .stopped ∧ (e.res key).order = some order
  | .provisioning => ∃ q ∈ e.creates, q.order = order ∧ q.key = key
  | .empty true => e.withinWindow order askedAt ∨ (e.res key).status = .absent ∨
      (e.res key).order ≠ some order
  | .empty false => True

instance (e : Env) (order : OperationId) (key : ResourceKey) (askedAt : Nat) (f : Finding) :
    Decidable (f.Truthful e order key askedAt) := by
  cases f with
  | empty b => cases b <;> (unfold Finding.Truthful; infer_instance)
  | _ => unfold Finding.Truthful; infer_instance

/-- This answer is final (`PRV-36`): the search can be made authoritative, it was asked past the negative
window, it found nothing, and no lookup had matched the order before. The order has not landed and never
will. An order already matched is not a negative search's to end: "the negative window MUST NOT run
against a matched order that is still in progress" (`OPS-33`), so there the empty answer is recorded and
the order may still land. -/
@[req "OPS-33"]
def Finding.final (g : Guards) (e : Env) (order : OperationId) (key : ResourceKey) (askedAt : Nat)
    (f : Finding) : Prop :=
  f = .empty true ∧ ¬e.withinWindow order askedAt ∧
    (g.matchOutlivesEmptySearch = true → e.matched order key = false)

instance (g : Guards) (e : Env) (order : OperationId) (key : ResourceKey) (askedAt : Nat)
    (f : Finding) : Decidable (f.final g e order key askedAt) := by
  unfold Finding.final; infer_instance

/-- The lookup's answer arrives and is recorded with the instant it was asked. Only a final one takes
the order out of those that may still land. -/
@[req "OPS-27"]
def stepLookupReply (g : Guards) (s : SystemState) (order : OperationId) (key : ResourceKey)
    (askedAt : Nat)
    (result : Finding) : Option SystemState :=
  if ⟨key.1, .lookup order key askedAt⟩ ∈ s.env.pending ∧
      result.Truthful s.env order key askedAt then
    some { s with
      env := Env.accept { s.env with
        pending := s.env.pending.erase ⟨key.1, .lookup order key askedAt⟩
        creates := s.env.creates.filter (fun q =>
          decide (q.order ≠ order ∨ ¬result.final g s.env order key askedAt))
        findings := ⟨order, key, askedAt, result,
          if result = .found then some (s.env.res key).seen else none⟩ :: s.env.findings } key.1
      lastDispatches := [] }
  else none

/-- An order the provider was sent lands: billing starts now, and its fees are due. It may do so while
the engine waits for the reply, after `cmdEndWait`, and after a search that did not find it. -/
@[req "OPS-27"]
def stepLand (s : SystemState) (order : OperationId) : Option SystemState :=
  match s.env.creates.find? (fun q => decide (q.order = order)) with
  | none => none
  | some q =>
    if q.key.1 ∉ s.env.terminated ∧ (s.env.credentialOf q.key.1).isSome = true then
      some { s with
        env := { s.env.setRes q.key (.start q.order q.currency q.rate s.env.now q.fees false) with
          creates := s.env.creates.filter (fun x => decide (x.order ≠ order)) }
        lastDispatches := [] }
    else none

/-- A pass's report closes once the provider no longer bills the resource. -/
def cmdDismiss (s : SystemState) (key : ResourceKey) : Option Effect :=
  if (s.env.res key).status ≠ .billing then
    some { env := s.env, db := { s.db with
      reports := s.db.reports.filter (fun k => decide (k ≠ key)) } }
  else none

/-! ### Cancellation episodes -/

/-- `STO-54`: the exhaustion sweep is frozen while an incident is open and its grace has not
ended. -/
@[req "STO-54"]
def sweepFrozen (s : SystemState) : Bool :=
  match s.db.incident with
  | none => false
  | some inc =>
    inc.closedAt.isNone &&
      (match inc.graceEndsAt with
       | none => true
       | some t => decide (s.env.now < t))

/-- The sweep opens an episode on a present machine whose stored date has passed and that has none
open (`OPS-48`). It routes nothing priced in a currency with no rate (`LDG-16`). It is a store write
and needs no dispatch. -/
@[req "OPS-48"]
def cmdSweep (g : Guards) (s : SystemState) (m : MachineId) (eid : EpisodeId) : Option Effect :=
  match s.db.machines m, assocGet s.db.episodeList eid with
  | some mr, none =>
    if mr.gone = false ∧ datePassed g s.env.now s.db.books m mr = true ∧
        mr.currency ∈ s.env.rated ∧ openEpisodeOn s.db m = false ∧ sweepFrozen s = false then
      some { env := s.env, db := { s.db with
        episodeList := assocSet s.db.episodeList eid ⟨m, .attempting, 0, none⟩ } }
    else none
  | _, _ => none

/-- One re-derivation interval of rate-present time has accumulated in this currency since step (3).
An outage pauses the measure (`OPS-41`). -/
@[req "OPS-41"]
def RateGraceSpent (s : SystemState) (inc : RecoveryIncident) (cur : CurrencyId) : Prop :=
  rateTimeOf inc.rateBaseline cur + s.env.rederivationSecs ≤ rateTimeOf s.env.rateTime cur

instance (s : SystemState) (inc : RecoveryIncident) (cur : CurrencyId) :
    Decidable (RateGraceSpent s inc cur) := by
  unfold RateGraceSpent; infer_instance

/-- `OPS-41`'s paused check: with an incident open, the machine's currency has no grace left. -/
@[req "OPS-41"]
def pausedGraceOver (s : SystemState) (cur : CurrencyId) : Bool :=
  match s.db.incident with
  | none => true
  | some inc => inc.closedAt.isSome || decide (RateGraceSpent s inc cur)

/-- `OPS-41`'s decision, in the one transaction that writes `OPS-42`'s fence. The claim defers while
the restore's grace has not ended, and while the currency has no rate. The date is then derived
again from now. Strictly in the future, it aborts: the date is written, the fence cleared and the
episode closed as `funded`. Otherwise the row is fenced and the attempt recorded as decided, unless the
currency's paused grace is unspent, where the worker "writes no new fence". A retry's attempt is decided
like the first, over the fence its episode already holds. Nothing is sent to the provider here. A fence
another episode holds refuses it. -/
@[req "OPS-41"]
def cmdDecide (g : Guards) (s : SystemState) (eid : EpisodeId) : Option Effect :=
  match assocGet s.db.episodeList eid with
  | none => none
  | some ep =>
    match s.db.machines ep.machine with
    | none => none
    | some mr =>
      if ep.state = .attempting ∧ mr.gone = false ∧ (mr.fencedBy = none ∨ mr.fencedBy = some eid) ∧
          sweepFrozen s = false ∧ mr.currency ∈ s.env.rated then
        if s.env.now < workerDate g s.env.now s.db.books ep.machine mr then
          some { env := s.env, db := { s.db with
            episodeList := assocSet s.db.episodeList eid { ep with state := .closed .funded }
            machineList := assocSet s.db.machineList ep.machine
              { mr with
                runwayUntil := workerDate g s.env.now s.db.books ep.machine mr
                fencedBy := none } } }
        else if g.cancelWaitsForRateTime = true → pausedGraceOver s mr.currency = true then
          some { env := s.env, db := { s.db with
            episodeList := assocSet s.db.episodeList eid { ep with decided := some ep.attempt }
            machineList := assocSet s.db.machineList ep.machine
              { mr with fencedBy := some eid } } }
        else none
      else none

/-- This store holds the machine fenced under this open episode, on this attempt and by the worker's
decision on it. Without the guard any fence of the episode will do. -/
@[req "OPS-42"]
def fencedUnder (g : Guards) (db : Db) (eid : EpisodeId) (attempt : Nat) (m : MachineId) : Bool :=
  (match assocGet db.episodeList eid with
   | none => false
   | some ep => decide (ep.machine = m ∧ ep.attempt = attempt ∧
         (g.retryAwaitsDecision = true → ep.decided = some attempt)) &&
       ep.state.isOpen) &&
  (match db.machines m with
   | none => false
   | some mr => decide (mr.fencedBy = some eid))

/-- The fence is durable as far as the worker can know: a commit whose store holds it was
acknowledged. That is the fence's own commit, a repeat of it after a lost reply, or a later one,
which the standby cannot hold without holding the fence. `05-persistence.md`: "PostgreSQL
acknowledges these commits only once the designated standby has flushed them to durable storage". The
store has to hold the decision on the same attempt: the fence an earlier attempt left behind
acknowledges nothing for a retry. -/
@[req "STO-7"]
def fenceAcknowledged (g : Guards) (s : SystemState) (eid : EpisodeId) (attempt : Nat)
    (m : MachineId) : Bool :=
  s.acks.any (fun ack =>
    ack.received && fencedUnder g (snapAt s.base s.wal (ack.index + 1)) eid attempt m)

/-- The attempt's provider call, after the worker's decision on that attempt and its fence. It is no store
write. The restore's grace is read again: after a failover the attempt is claimed again, under the incident that opened. The request is
outstanding until it is answered, and the call until the episode settles it. An attempt sends one call,
whichever process sent it and whatever became of it: a failover can put the episode back to
`attempting`, by losing the commit that settled it, but not the number of an attempt that was used. Only
an operator's `retry`, which takes a new number, lets the episode send again. -/
@[req "OPS-42"]
def stepCancel (g : Guards) (s : SystemState) (eid : EpisodeId) : Option SystemState :=
  match assocGet s.db.episodeList eid with
  | none => none
  | some ep =>
    match s.db.machines ep.machine with
    | none => none
    | some mr =>
      if s.running = true ∧ ep.state = .attempting ∧ mr.gone = false ∧
          (mr.fencedBy = some eid ∧
            (g.retryAwaitsDecision = true → ep.decided = some ep.attempt)) ∧
          sweepFrozen s = false ∧
          (g.cancelWaitsForRateTime = true → pausedGraceOver s mr.currency = true) ∧
          (g.dispatchAwaitsFenceAck = true → fenceAcknowledged g s eid ep.attempt ep.machine = true) ∧
          (g.oneCancelPerAttempt = true →
            s.env.callFor eid = none ∧ assocGet s.env.cancelsSent (eid, ep.attempt) = none) ∧
          mayDispatch g s mr.key.1 = true then
        some { s with
          env := { s.env with
            pending := ⟨mr.key.1, .cancel eid⟩ :: s.env.pending
            calls := ⟨eid, ep.attempt, ep.machine, mr.key, .waiting, none⟩ :: s.env.calls
            cancelsSent := ((eid, ep.attempt), ep.machine) :: s.env.cancelsSent }
          lastDispatches := [mr.key.1] }
      else none

/-- The provider's answer to a cancellation reaches the process that is waiting for it. -/
@[req "OPS-48"]
def stepCancelAnswered (s : SystemState) (eid : EpisodeId) (o : CancelOutcome) : Option SystemState :=
  match s.env.callFor eid with
  | none => none
  | some c =>
    if c.known = .waiting ∧ (c.fate = none ∨ c.fate = some o) then
      let e := Env.onCall { s.env with pending := s.env.pending.erase ⟨c.key.1, .cancel eid⟩ } eid
        (fun c => { c with known := .answered o, fate := some o })
      some { s with
        env := (if o = .gone then e.stopAt c.key else e).accept c.key.1, lastDispatches := [] }
    else none

/-- The wait for a cancellation's reply ends without one. The provider may still act on it. -/
@[req "PRV-36"]
def stepCancelLost (s : SystemState) (eid : EpisodeId) : Option SystemState :=
  match s.env.callFor eid with
  | none => none
  | some c =>
    if c.known = .waiting then
      some { s with
        env := Env.onCall { s.env with pending := s.env.pending.erase ⟨c.key.1, .cancel eid⟩ } eid
          (CancelCall.lose s.env.now s.env.visibilitySecs)
        lastDispatches := [] }
    else none

/-- The provider acts on a cancellation, and the engine hears nothing of it yet. -/
def stepCancelActs (s : SystemState) (eid : EpisodeId) (o : CancelOutcome) : Option SystemState :=
  match s.env.callFor eid with
  | none => none
  | some c =>
    if c.fate = none then
      let e := s.env.onCall eid (fun c => { c with fate := some o })
      some { s with env := if o = .gone then e.stopAt c.key else e, lastDispatches := [] }
    else none

/-- A cancellation whose reply was lost has passed the visibility window since: it is no longer on its
way (`PRV-36`). -/
@[req "PRV-36"]
def CancelCall.overdue (c : CancelCall) (now visibilitySecs : Nat) : Bool :=
  match c.known with
  | .lost t => decide (t + visibilitySecs ≤ now)
  | _ => false

/-- The direct read that resolves a lost cancellation, sent under the same rules as any request and
not before the visibility window has passed. -/
@[req "PRV-41"]
def stepReadCancel (g : Guards) (s : SystemState) (eid : EpisodeId) : Option SystemState :=
  match s.env.callFor eid with
  | none => none
  | some c =>
    if s.running = true ∧ c.overdue s.env.now s.env.visibilitySecs = true ∧
        mayDispatch g s c.key.1 = true then
      some { s with
        env := { s.env with pending := ⟨c.key.1, .readCancel eid⟩ :: s.env.pending }
        lastDispatches := [c.key.1] }
    else none

/-- That read is answered with what became of the cancellation. -/
@[req "OPS-27"]
def stepCancelRead (s : SystemState) (eid : EpisodeId) : Option SystemState :=
  match s.env.callFor eid with
  | none => none
  | some c =>
    match c.fate with
    | none => none
    | some o =>
      if ⟨c.key.1, .readCancel eid⟩ ∈ s.env.pending then
        some { s with
          env := (Env.onCall { s.env with
              pending := s.env.pending.erase ⟨c.key.1, .readCancel eid⟩ } eid
            (fun c => { c with known := .answered o, fate := some o })).accept c.key.1
          lastDispatches := [] }
      else none

/-- The events that say the resource is gone. They are one close with the gone-write (`OPS-48`),
so `recordGone` carries them. -/
def saysGone : Tables.Event → Bool
  | .settled .gone | .resolved .applied false | .goneWrite => true
  | _ => false

/-- What an episode event needs of the attempt's cancellation (`OPS-48`), read from what the engine has
recorded and never from the provider. `failed` and `not_applied` need the provider's refusal,
`scheduled` its date, and `needs_reconciliation` a wait that ended with no reply. `abandoned` clears
the fence without knowing the outcome, so it waits until the call can no longer act. -/
@[req "OPS-48"]
def CancelCall.admits (c : CancelCall) (now visibilitySecs : Nat) : Tables.Event → Bool
  | .settled .failed | .resolved .notApplied _ => decide (c.known = .answered .refused)
  | .settled .scheduled | .resolved .applied true => match c.known with
    | .answered (.scheduled _) => true
    | _ => false
  | .settled .needsReconciliation => match c.known with
    | .lost _ => true
    | _ => false
  | .resolved .abandoned _ => c.overdue now visibilitySecs
  | _ => false

/-- The same, for an episode on this attempt. While a call is unsettled the event needs that call's
outcome, and the call has to be this attempt's. With none unsettled, `keep` and `retry` are admitted,
and so is what the answer recorded for this attempt's settled call says: that settles the episode
again, without a second request, where a failover lost the commit that settled it. -/
@[req "OPS-48"]
def outcomeAdmits (s : SystemState) (eid : EpisodeId) (attempt : Nat) (ev : Tables.Event) : Bool :=
  match s.env.callFor eid with
  | some c => decide (c.attempt = attempt) && c.admits s.env.now s.env.visibilitySecs ev
  | none =>
    decide (ev = .retry ∨ ev = .keep) ||
      (s.env.settledFor eid attempt).any (fun c => c.admits s.env.now s.env.visibilitySecs ev)

/-- The events that settle the call for good. One the provider scheduled stays listed: it still stands
against the machine. -/
def settlesCall : Tables.Event → Bool
  | .settled .failed | .resolved .notApplied _ | .resolved .abandoned _ => true
  | _ => false

/-- An event that settles this episode's call moves it, with its answer, to the settled ones. It is
forgotten nowhere, and one the provider may still act on stays unsettled. -/
@[req "OPS-48"]
def Env.settleCall (e : Env) (eid : EpisodeId) (ev : Tables.Event) : Env :=
  if settlesCall ev then
    { e with
      calls := e.calls.filter (fun c => decide (c.episode ≠ eid) || decide (c.fate = none))
      settled := e.calls.filter (fun c => decide (c.episode = eid) && decide (c.fate ≠ none)) ++
        e.settled }
  else e

/-- Every other row of `OPS-48`, taken from `Provisiond.Tables.episodeStep`: `abandoned` and `kept`
closes included, on a resource that may still be billing. It needs the cancellation outcome
`outcomeAdmits` names. An event the state has no row for is refused, and so is `OPS-41`'s no-mutation
settlement, which only `cmdDecide` reaches. A close clears
the fence its own episode holds, and a keep writes the re-derived date (`API-68`), where there is a
rate to derive it at. The date of an accepted cancellation is stored with the settlement that reports
it. A `retry` puts the episode on an attempt number never used before, which the
worker has yet to decide. -/
@[req "OPS-48"]
def cmdEpisode (g : Guards) (s : SystemState) (eid : EpisodeId) (ev : Tables.Event) : Option Effect :=
  match assocGet s.db.episodeList eid with
  | none => none
  | some ep =>
    match s.db.machines ep.machine with
    | none => none
    | some mr =>
      let next := Tables.episodeStep Tables.currentRows ep.state ev
      if saysGone ev = false ∧ next.1 ≠ ep.state ∧ ev ≠ .settled .noMutation ∧
          (g.episodeAwaitsOutcome = true → outcomeAdmits s eid ep.attempt ev = true) then
        some { env := s.env.settleCall eid ev, db := { s.db with
          episodeList := assocSet s.db.episodeList eid { ep with
            state := next.1
            attempt := if ev = .retry then s.env.freshAttempt eid ep.attempt else ep.attempt
            decided := if ev = .retry then none else ep.decided }
          machineList := assocSet s.db.machineList ep.machine
            { mr with
              runwayUntil :=
                if ev = .keep ∧ mr.currency ∈ s.env.rated then
                  mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr)
                else mr.runwayUntil
              endsAt := (mr.dated s.env ep.machine).endsAt
              fencedBy := if next.2 = true ∧ mr.fencedBy = some eid then none else mr.fencedBy } } }
      else none

/-- The evidenced gone-write: the provider has stopped the resource. It clears the fence and closes
the machine's open episodes in the same commit. The machine's time has stopped, so the commit first
closes its increment (`LDG-38`): every priced second not posted yet is debited like any other increment,
clamped at the machine's own commitment, and what is left of its no-rate seconds is the operator's
`rate_outage` deficiency (`LDG-64`). Both end at an accepted cancellation's date where that came first:
what the provider bills past it is on no posting and stays the operator's exposure. Where the mark is
already there, as on a replay or after an outage booked past that date, nothing is posted. It needs no
rate in force for either, whether or not one ever returns: those seconds were priced when they passed. -/
@[req "LDG-64"]
def cmdGone (g : Guards) (s : SystemState) (acked : Bool) (m : MachineId) : Option Effect :=
  match (s.db.machines m).map (·.dated s.env m) with
  | none => none
  | some mr =>
    let dt := if g.exitPostsIncrement then mr.chargeable g (s.env.res mr.key) else 0
    let out := mr.outageOwed g (s.env.res mr.key)
    if (s.env.res mr.key).status = .stopped then
      match bookIncrement g s.db.books m mr dt with
      | none => none
      | some b =>
        some {
          env := if acked then s.env.setRes mr.key ((s.env.res mr.key).consume (dt + out)) else s.env
          db := { s.db with
            books := bookOutage b (mr.usage m) out
            machineList := assocSet s.db.machineList m
              { mr with
                gone := true, fencedBy := none
                meteredSecs := mr.meteredSecs + dt
                absorbedSecs := mr.absorbedSecs + out
                roundingCredit :=
                  Meter.nextCredit (mr.providerRate * (dt : Rat)) mr.roundingCredit }
            episodeList := s.db.episodeList.map (fun p => (p.1,
              if p.2.machine = m then
                { p.2 with state := (Tables.episodeStep Tables.currentRows p.2.state .goneWrite).1 }
              else p.2)) } }
    else none

/-! ### Accounts and credentials -/

def setStatus (db : Db) (acc : AccountId) (st : AccountState) : Db :=
  { db with statusList := (acc, st) :: db.statusList }

/-- `SEC-46`'s `terminated` is the one status that establishes billing stopped, so recording it
comes with the provider having ended everything on the account. The gone-writes and releases
`API-63` puts in the same transaction are separate commands here, which only adds states in
between. -/
@[req "SEC-46"]
def cmdTerminated (s : SystemState) (acc : AccountId) : Option Effect :=
  if (s.env.credentialOf acc).isSome ∧ s.db.status acc ≠ .terminated then
    some {
      env := { s.env with
        terminated := acc :: s.env.terminated
        resources := s.env.resources.map (fun p => (p.1,
          if p.1.1 = acc ∧ p.2.status = .billing then { p.2 with status := .stopped } else p.2)) }
      db := setStatus s.db acc .terminated }
  else none

/-- The accounts one refusal records: every one configured with the credential, `terminated` rows
untouched. Without the guard, the refused account alone. -/
@[req "PRV-41"]
def refusedAccounts (g : Guards) (s : SystemState) (acc : AccountId) (cred : CredentialId) :
    List (AccountId × AccountState) :=
  if g.stopSharedCredential then
    (s.env.credentials.filter (fun p =>
      decide (p.2 = cred) && decide (s.db.status p.1 ≠ .terminated))).map (fun p => (p.1, .authHalted))
  else if s.db.status acc ≠ .terminated then [(acc, .authHalted)] else []

/-- Which outstanding requests a credential refusal may answer. A create answered with one was never
ambiguous, so it is `Event.request` here and not `cmdAmbiguous`. -/
def Env.refusable (e : Env) (req : Request) : Bool :=
  decide (req ∈ e.pending) && match req.kind with
  | .create _ => false
  | .cancel eid => (e.callFor eid).any (fun c => decide (c.known = .waiting) && decide (c.fate = none))
  | _ => true

/-- A cancellation answered with a refusal was not acted on. A lookup answered with one found nothing
out: it leaves no evidence. -/
def Env.refuseCall (e : Env) : RequestKind → Env
  | .cancel eid => e.onCall eid (fun c => { c with known := .answered .refused, fate := some .refused })
  | _ => e

/-- The provider refuses a credential, in reply to a request the process sent on it. The process stops
using it at once, and one commit records the accounts it covers. -/
@[req "PRV-41"]
def cmdRefusal (g : Guards) (s : SystemState) (req : Request) : Option Effect :=
  match s.env.credentialOf req.account with
  | none => none
  | some cred =>
    if s.env.refusable req = true then
      some {
        env := Env.refuseCall { s.env with
          pending := s.env.pending.erase req
          stoppedCredentials := cred :: s.env.stoppedCredentials } req.kind
        db := { s.db with statusList := refusedAccounts g s req.account cred ++ s.db.statusList } }
    else none

/-- The operator replaces the credential, restarts the engine and records the account `healthy`.
Accounts still configured with the refused one keep their recorded stop. The new process has seen no
credential accepted. -/
def cmdReplace (s : SystemState) (acc : AccountId) (cred : CredentialId) : Option Effect :=
  if s.db.status acc = .authHalted ∧ (s.env.credentialOf acc).isSome ∧
      cred ∉ s.env.stoppedCredentials ∧ s.env.credentialOf acc ≠ some cred then
    some {
      env := Env.newProcess { s.env with credentials := assocSet s.env.credentials acc cred }
      db := setStatus s.db acc .healthy }
  else none

def cmdStatus (s : SystemState) (acc : AccountId) (was now : AccountState) : Option Effect :=
  if s.db.status acc = was then some { env := s.env, db := setStatus s.db acc now } else none

/-! ### The recovery incident -/

/-- A command on the open incident. -/
def onIncident (s : SystemState) (f : RecoveryIncident → Option RecoveryIncident) :
    Option Effect :=
  match s.db.incident with
  | none => none
  | some inc =>
    if inc.closedAt = none then
      (f inc).map (fun inc' => { env := s.env, db := { s.db with incident := some inc' } })
    else none

/-- `STO-54`'s three steps in order. Step (2) parks every running parent for the operator; step (3)
writes the grace end once, with the rate clocks it is measured from. -/
@[req "STO-54"]
def cmdMarkStep (s : SystemState) : Option Effect :=
  match s.db.incident with
  | none => none
  | some inc =>
    if inc.closedAt = none ∧ inc.stepsCompleted < 3 then
      let marked := { inc with stepsCompleted := inc.stepsCompleted + 1 }
      if inc.stepsCompleted = 1 then
        some { env := s.env, db := { s.db with
          incident := some marked
          runningParents := []
          waitingParents := s.db.runningParents ++ s.db.waitingParents } }
      else if inc.stepsCompleted = 2 then
        some { env := s.env, db := { s.db with incident := some { marked with
          graceEndsAt := some (s.env.now + s.env.rederivationSecs)
          rateBaseline := s.env.rateTime } } }
      else some { env := s.env, db := { s.db with incident := some marked } }
    else none

/-- Resources the provider bills on this account that no row, create or report names. -/
def unrecordedOn (s : SystemState) (acc : AccountId) : List ResourceKey :=
  (s.env.resources.filter (fun p => decide (p.1.1 = acc) && noRowFor s.db p.1)).map (·.1)

/-- One complete pass over one account. The first records no absence; the second must follow it by
the visibility window, and it reports what it finds unrecorded (`STO-54`, `OPS-32`). A complete pass
was answered, so its credential was accepted. -/
@[req "STO-54"]
def cmdPass (g : Guards) (s : SystemState) (acc : AccountId) : Option Effect :=
  match s.db.incident with
  | none => none
  | some inc =>
    if inc.closedAt = none ∧ mayDispatch g s acc = true then
      match assocGet inc.firstPass acc with
      | none =>
        some { env := s.env.accept acc
               db := { s.db with
                 incident := some { inc with firstPass := (acc, s.env.now) :: inc.firstPass } }
               dispatched := [acc] }
      | some t =>
        if t + s.env.visibilitySecs ≤ s.env.now then
          some { env := s.env.accept acc
                 db := { s.db with
                   incident := some { inc with secondPass := acc :: inc.secondPass }
                   reports := unrecordedOn s acc ++ s.db.reports }
                 dispatched := [acc] }
        else none
    else none

/-- The commit an attestation names is in the restored history, before establishment, and its store
records the account `terminated`. -/
@[req "STO-56"]
def Attestation.Qualifies (s : SystemState) (inc : RecoveryIncident) (att : Attestation) : Prop :=
  ∃ i, i < inc.establishedAt ∧ ∃ db, s.wal[i]? = some (att.evidence, db) ∧
    db.status att.account = .terminated

def Attestation.qualifies (s : SystemState) (inc : RecoveryIncident) (att : Attestation) : Bool :=
  (List.range inc.establishedAt).any (fun i =>
    match s.wal[i]? with
    | none => false
    | some p => decide (p.1 = att.evidence) && decide (p.2.status att.account = .terminated))

/-- What establishes that an account's termination was already recorded: the establishment's own
read where there is one, and otherwise a qualifying attestation. An attestation "cannot supplement
an establishment snapshot that exists". -/
@[req "STO-56"]
def TerminationEvidence (s : SystemState) (inc : RecoveryIncident) (acc : AccountId) : Prop :=
  match inc.terminatedAtEstablishment with
  | some accs => acc ∈ accs
  | none => ∃ att ∈ inc.attestations, att.account = acc ∧ att.Qualifies s inc

def terminationEvidence (s : SystemState) (inc : RecoveryIncident) (acc : AccountId) : Bool :=
  match inc.terminatedAtEstablishment with
  | some accs => accs.contains acc
  | none => inc.attestations.any (fun att => decide (att.account = acc) && att.qualifies s inc)

/-- `STO-56`'s outstanding work on an account: a machine not recorded gone, an attachment not
recorded released, an open commitment, or a create that may have been dispatched. A commitment is
work here and never a reason to call the machine covered. -/
@[req "STO-56"]
def OutstandingWork (db : Db) (acc : AccountId) : Prop :=
  (∃ p ∈ db.machineList, p.2.key.1 = acc ∧ (p.2.gone = false ∨ p.2.unreleasedAttachments ≠ 0)) ∨
  (∃ t ∈ db.books.tenantList, ∃ c ∈ t.2.commitmentList, c.2.account = acc) ∨
  (∃ r ∈ db.unresolved, r.key.1 = acc)

instance (db : Db) (acc : AccountId) : Decidable (OutstandingWork db acc) := by
  unfold OutstandingWork; infer_instance

/-- `STO-56`'s account-pass condition for one account. -/
def accountDischarged (g : Guards) (s : SystemState) (inc : RecoveryIncident) (acc : AccountId) :
    Bool :=
  inc.secondPass.contains acc ||
  (decide (s.db.status acc = .terminated) &&
    (!g.requireTerminatedAttestation || terminationEvidence s inc acc) &&
    !decide (OutstandingWork s.db acc))

/-- `STO-56`'s per-currency condition: enough rate-present time since step (3), or every machine
priced in the currency recorded gone or fenced. -/
@[req "STO-56"]
def CurrencyDischarged (s : SystemState) (inc : RecoveryIncident) (cur : CurrencyId) : Prop :=
  RateGraceSpent s inc cur ∨
  ∀ p ∈ s.db.machineList, p.2.currency = cur → p.2.gone = true ∨ p.2.fenced = true

instance (s : SystemState) (inc : RecoveryIncident) (cur : CurrencyId) :
    Decidable (CurrencyDischarged s inc cur) := by
  unfold CurrencyDischarged; infer_instance

/-- The operator's close, evaluated on the live store and never latched (`STO-56`). -/
@[req "STO-56"]
def cmdClose (g : Guards) (s : SystemState) (incidentId : Nat) : Option Effect :=
  onIncident s (fun inc =>
    if inc.incidentId = incidentId ∧ inc.stepsCompleted = 3 ∧
        (∃ t ∈ inc.graceEndsAt, t ≤ s.env.now) ∧
        s.db.waitingParents = [] ∧
        (if g.everyAccountDischarged then
            s.env.credentials.all (fun p => accountDischarged g s inc p.1)
          else s.env.credentials.any (fun p => accountDischarged g s inc p.1)) = true ∧
        (∀ p ∈ s.db.machineList, CurrencyDischarged s inc p.2.currency) then
      some { inc with closedAt := some s.env.now }
    else none)

/-- One command under guard configuration `g`; `none` is a refusal. -/
def applyCommand (g : Guards) (s : SystemState) (acked : Bool) : Command → Option Effect
  | .enrolTenant tid => onBooks s (bookEnrol s.db.books tid)
  | .deposit tid amount => onBooks s (bookDeposit s.db.books tid amount)
  | .attributeDeposit src dst amount => onBooks s (bookAttribute s.db.books src dst amount)
  | .takeSnapshot tid => onBooks s (bookSnapshot s.db.books tid)
  | .openCommitment tid m order acc purpose amount => cmdOpen g s tid m order acc purpose amount
  | .extendCommitment tid m amount => cmdExtend s tid m amount
  | .openRunway tid m order amount => cmdOpenRunway g s tid m order amount
  | .releaseCommitment tid m order => cmdRelease g s tid m order
  | .postFee order amount => cmdFee g s acked order amount
  | .meterMachine m dt => cmdMeter g s acked m dt
  | .resetMeterPeriod m => onRow s m (fun mr => some { mr with roundingCredit := 0 })
  | .rederiveRunway m => cmdRederive s m
  | .provisionMachine tid m order key cur rate credit att setup unit =>
      cmdProvision g s acked tid m order key cur rate credit att setup unit
  | .ambiguousCreate tid m order key cur rate setup unit =>
      cmdAmbiguous g s acked tid m order key cur rate setup unit
  | .endCreateWait order => cmdEndWait g s order
  | .resolveObserved order credit att cleanup => cmdObserved g s acked order credit att cleanup
  | .resolveAbsent order => cmdAbsent g s acked order
  | .dismissReport key => cmdDismiss s key
  | .sweepExhausted m eid => cmdSweep g s m eid
  | .decideCancellation eid => cmdDecide g s eid
  | .episodeEvent eid ev => cmdEpisode g s eid ev
  | .recordGone m => cmdGone g s acked m
  | .releaseAttachment m => onRow s m (fun mr =>
      if mr.unreleasedAttachments = 0 then none
      else some { mr with unreleasedAttachments := mr.unreleasedAttachments - 1 })
  | .recordUnreachable acc => cmdStatus s acc .healthy .unreachable
  | .recordHealthy acc => cmdStatus s acc .unreachable .healthy
  | .recordTerminated acc => cmdTerminated s acc
  | .authRefusal req => cmdRefusal g s req
  | .replaceCredential acc cred => cmdReplace s acc cred
  | .startParent op =>
      some { env := s.env, db := { s.db with runningParents := op :: s.db.runningParents } }
  | .resolveParent op =>
      some { env := s.env, db := { s.db with
        runningParents := s.db.runningParents.filter (fun o => decide (o ≠ op))
        waitingParents := s.db.waitingParents.filter (fun o => decide (o ≠ op)) } }
  | .markStep => cmdMarkStep s
  | .accountPass acc => cmdPass g s acc
  | .recordAttestation att => onIncident s (fun inc =>
      if inc.terminatedAtEstablishment = none ∧ att.qualifies s inc = true ∧
          inc.attestations.all (fun a => decide (a.account ≠ att.account)) = true then
        some { inc with attestations := att :: inc.attestations }
      else none)
  | .closeIncident id => cmdClose g s id

/-! ## Failover -/

/-- What the operator brings to an establishment: the retained incident id, the predecessor it
supersedes and the restore instant, which a first attempt takes from its own transaction and a retry
repeats. `keepsSnapshot := false` is a record from before the terminated set was retained. -/
structure Establishment where
  incidentId     : Nat
  predecessor    : Option Nat
  restoreInstant : Nat
  keepsSnapshot  : Bool := true
  deriving DecidableEq, Repr

/-- The promoted replica holds a true prefix of the history, and, under the guard, everything the
component was told is durable. Both are `Provisiond.WalHistory`'s premises; no loss figure and no
outage length appears. -/
@[req "STO-7"]
def PromotionPremise (g : Guards) (s : SystemState) (replica : WalHistory.Replica) : Prop :=
  WalHistory.DurablePrefix s.history replica ∧
  (g.syncCommitFailover = true → ∀ ack ∈ s.acks,
    WalHistory.Acknowledged ack → WalHistory.SynchronousCommit s.history replica ack)

instance (g : Guards) (s : SystemState) (replica : WalHistory.Replica) :
    Decidable (PromotionPremise g s replica) := by
  unfold PromotionPremise; infer_instance

/-- The incident the promoted store still has open, if any. -/
def openIncident (db : Db) : Option RecoveryIncident :=
  db.incident.filter (fun inc => inc.closedAt.isNone)

/-- The establishing transaction's store: a fresh record on the promoted one, any open predecessor
closed by supersession and retained (`STO-56`). -/
@[req "STO-56"]
def establish (e : Env) (promoted : Db) (at_ : Nat) (req : Establishment) : Db :=
  { promoted with
    incident := some {
      incidentId := req.incidentId
      supersedes := req.predecessor
      restoreInstant := req.restoreInstant
      establishedAt := at_
      stepsCompleted := 0
      graceEndsAt := none
      rateBaseline := []
      firstPass := []
      secondPass := []
      terminatedAtEstablishment :=
        if req.keepsSnapshot then
          some ((e.credentials.map (·.1)).filter
            (fun acc => decide (promoted.status acc = .terminated)))
        else none
      attestations := []
      closedAt := none }
    pastIncidents :=
      match promoted.incident with
      | none => promoted.pastIncidents
      | some old =>
        { old with closedAt := some (old.closedAt.getD e.now) } :: promoted.pastIncidents }

/-- The history that survives promotion of a replica. -/
def truncate (s : SystemState) (e : Env) (n : Nat) : SystemState :=
  { s with
    env := e
    wal := s.wal.take n
    acks := s.acks.filter (fun ack => decide (ack.index < n)) }

/-- The provider keeps charging through the outage and the old process is gone. No rate is observed
while the engine is down, so none is in force until one is, and the outage's seconds are no-rate
seconds (`LDG-64`). -/
def outageEnv (e : Env) (outageSecs : Nat) : Env := (e.elapse outageSecs true []).newProcess

/-- The committed records a retry may match: the store's latest incident. `STO-56`: "A mismatch in the
committed id's restore instant or predecessor MUST be refused with both components stopped", and a
superseded record is only history. Without the guard any record the store ever held will do. -/
@[req "STO-56"]
def retryCandidates (g : Guards) (db : Db) : List RecoveryIncident :=
  if g.retryNamesLatestIncident then db.incident.toList else db.incident.toList ++ db.pastIncidents

/-- A failover, or the retry of one whose reply was lost. The latest incident's own id is a retry: it
has to bring that record's predecessor and restore instant, no history is replaced, and the record is
left as it stands. A superseded id is refused. Any other id promotes the replica's prefix and
establishes a new incident on it at this transaction's instant. Neither branch reads the outage
length. -/
@[req "STO-56"]
def stepFailover (g : Guards) (s : SystemState) (req : Establishment) (outageSecs : Nat)
    (replica : WalHistory.Replica) (acked : Bool) : Option SystemState :=
  let e := outageEnv s.env outageSecs
  match (retryCandidates g s.db).find? (fun inc => decide (inc.incidentId = req.incidentId)) with
  | some held =>
    if held.supersedes = req.predecessor ∧ held.restoreInstant = req.restoreInstant then
      if g.matchingEstablishmentIsNoOp then
        some { commit s { env := e, db := s.db } acked with running := s.running || acked }
      else
        some { commit s { env := e, db := establish e s.db s.wal.length req } acked with
          running := s.running || acked }
    else none
  | none =>
    let promoted := snapAt s.base s.wal replica.reportedEnd
    if (PromotionPremise g s replica ∧
        (openIncident promoted).map (·.incidentId) = req.predecessor) ∧
        req.restoreInstant = e.now ∧
        s.db.pastIncidents.all (fun inc => decide (inc.incidentId ≠ req.incidentId)) = true then
      some { commit (truncate s e replica.reportedEnd)
          { env := e, db := establish e promoted replica.reportedEnd req } acked with
        running := acked }
    else none

/-! ## Transitions -/

inductive Event
  /-- A command and whether its commit was acknowledged. Refused while the components are held
  stopped. -/
  | exec (cmd : Command) (acked : Bool)
  /-- Time passes with the engine running, with a rate present in the `priced` currencies. -/
  | elapse (dt : Nat) (priced : List CurrencyId)
  /-- The process sends a request on an account and waits for the reply. -/
  | request (acc : AccountId)
  /-- An outstanding request ends without a refusal: the provider answered it, or its reply was
  lost, which proves nothing about the credential. A refusal is `authRefusal`; a create, a cancellation
  and an answered lookup have events of their own. -/
  | reply (req : Request) (answered : Bool)
  /-- An order sent with no reply yet lands at the provider. -/
  | createLands (order : OperationId)
  /-- The resolution's lookup of an unresolved create is sent, and is answered. -/
  | lookup (order : OperationId)
  | lookupReply (order : OperationId) (key : ResourceKey) (askedAt : Nat) (result : Finding)
  /-- The cancellation worker calls the provider for a fenced machine. -/
  | dispatchCancellation (eid : EpisodeId)
  /-- That call's reply arrives, or its wait ends without one; and the provider acts unheard. -/
  | cancelAnswered (eid : EpisodeId) (outcome : CancelOutcome)
  | cancelLost (eid : EpisodeId)
  | cancelActs (eid : EpisodeId) (outcome : CancelOutcome)
  /-- A read of a cancellation whose reply was lost is sent, and is answered. -/
  | readCancellation (eid : EpisodeId)
  | cancellationRead (eid : EpisodeId)
  /-- The provider stops billing a resource it was billing. -/
  | providerStop (key : ResourceKey)
  /-- The engine process ends and a successor starts on the same history. -/
  | processRestart
  | crashAndFailover (req : Establishment) (outageSecs : Nat) (replica : WalHistory.Replica)
      (acked : Bool)
  deriving DecidableEq, Repr

/-- Which outstanding requests end by `Event.reply`: a plain one either way, and a lookup or a read
whose reply is lost, which leaves no evidence. -/
def Request.repliable (req : Request) (answered : Bool) : Bool :=
  match req.kind with
  | .plain => true
  | .lookup _ _ _ | .readCancel _ => !answered
  | _ => false

/-- Single transition under guard configuration `g`. -/
def step? (g : Guards) (s : SystemState) : Event → Option SystemState
  | .exec cmd acked =>
    if s.running then (applyCommand g s acked cmd).map (fun eff => commit s eff acked) else none
  | .elapse dt priced => some { s with env := s.env.elapse dt false priced, lastDispatches := [] }
  | .request acc =>
    if s.running = true ∧ mayDispatch g s acc = true then
      some { s with
        env := { s.env with pending := ⟨acc, .plain⟩ :: s.env.pending }, lastDispatches := [acc] }
    else none
  | .reply req answered =>
    if req ∈ s.env.pending ∧ req.repliable answered = true then
      let e := { s.env with pending := s.env.pending.erase req }
      some { s with env := if answered then e.accept req.account else e, lastDispatches := [] }
    else none
  | .createLands order => stepLand s order
  | .lookup order => stepLookup g s order
  | .lookupReply order key askedAt result => stepLookupReply g s order key askedAt result
  | .dispatchCancellation eid => stepCancel g s eid
  | .cancelAnswered eid o => stepCancelAnswered s eid o
  | .cancelLost eid => stepCancelLost s eid
  | .cancelActs eid o => stepCancelActs s eid o
  | .readCancellation eid => stepReadCancel g s eid
  | .cancellationRead eid => stepCancelRead s eid
  | .providerStop key =>
    if (s.env.res key).status = .billing then
      some { s with env := s.env.stopAt key, lastDispatches := [] }
    else none
  | .processRestart => some { s with env := s.env.newProcess, lastDispatches := [] }
  | .crashAndFailover req outageSecs replica acked => stepFailover g s req outageSecs replica acked

/-- Relational view of one admissible transition. -/
def Step (g : Guards) (s : SystemState) (ev : Event) (s' : SystemState) : Prop :=
  step? g s ev = some s'

/-- Execute a finite sequence of events, stopping at the first refusal. -/
def run? (g : Guards) (s : SystemState) : List Event → Option SystemState
  | [] => some s
  | ev :: evs => (step? g s ev).bind (fun s' => run? g s' evs)

/-- Reachability from any configured start under guard configuration `g`. -/
inductive Reach (g : Guards) : SystemState → Prop
  | init (credentials : List (AccountId × CredentialId))
      (rederivationSecs visibilitySecs negativeWindowSecs : Nat) :
      Reach g (SystemState.init credentials rederivationSecs visibilitySecs negativeWindowSecs)
  | step {s s' : SystemState} {ev : Event} :
      Reach g s → Step g s ev s' → Reach g s'

theorem reach_of_run? {g : Guards} {s s' : SystemState} {evs : List Event}
    (hr : Reach g s) (hrun : run? g s evs = some s') : Reach g s' := by
  induction evs generalizing s with
  | nil =>
    simp only [run?, Option.some.injEq] at hrun
    subst hrun
    exact hr
  | cons ev evs ih =>
    simp only [run?] at hrun
    cases hst : step? g s ev with
    | none => simp [hst] at hrun
    | some sm =>
      simp [hst] at hrun
      exact ih (Reach.step hr hst) hrun

private theorem rat_natCast_eq_intCast (n : Nat) : (n : Rat) = ((n : Int) : Rat) := rfl

private theorem rat_natCast_add (a b : Nat) :
    ((a + b : Nat) : Rat) = (a : Rat) + (b : Rat) := by
  rw [rat_natCast_eq_intCast, rat_natCast_eq_intCast, rat_natCast_eq_intCast]
  have h : ((a + b : Nat) : Int) = (a : Int) + (b : Int) := Int.natCast_add a b
  rw [h]
  exact Rat.intCast_add (a : Int) (b : Int)

private theorem rat_natCast_nonneg (n : Nat) : (0 : Rat) ≤ (n : Rat) := by
  induction n with
  | zero => decide
  | succ k ih =>
    rw [rat_natCast_add]
    have h1 : ((1 : Nat) : Rat) = 1 := rfl
    rw [h1]
    grind

private theorem rat_intCast_nonneg {z : Int} (h : 0 ≤ z) : (0 : Rat) ≤ (z : Rat) := by
  have := rat_natCast_nonneg z.toNat
  rwa [rat_natCast_eq_intCast, Int.toNat_of_nonneg h] at this

private theorem rat_natCast_mono {a b : Nat} (h : a ≤ b) : (a : Rat) ≤ (b : Rat) := by
  have hd : b = a + (b - a) := by omega
  rw [hd, rat_natCast_add]
  have hnn := rat_natCast_nonneg (b - a)
  grind

private theorem rat_mul_le_mul_of_nonneg_left {r x y : Rat} (hr : 0 ≤ r) (hxy : x ≤ y) :
    r * x ≤ r * y := by
  have hdiff : 0 ≤ y - x := by grind
  have hprod : 0 ≤ r * (y - x) := Rat.mul_nonneg hr hdiff
  grind

/-! ## Invariants -/

structure TenantWf (t : TenantState) : Prop where
  noDupCommitments : NoDupKeys t.commitmentList
  reservedNonneg   : ∀ k c, t.commitments k = some c → 0 ≤ c.reserved
  availableEq      : t.available = t.ledgerSum - sumReserved t.commitmentList
  availableNonneg  : 0 ≤ t.available

structure BooksWf (b : Books) : Prop where
  noDupTenants : NoDupKeys b.tenantList
  tenantsWf    : ∀ tid t, assocGet b.tenantList tid = some t → TenantWf t
  balance      : b.totalDeposits - b.customerDebits = b.tenantBalances
  postingsWf   : ∀ p ∈ b.postings, 0 ≤ p.customer ∧ p.customer ≤ p.computed

/-- What posting `usage` and `fees` on one resource does to the books, whoever paid. -/
structure Posted (b b' : Books) (key : ResourceKey) (usage fees : Int) : Prop where
  wf    : BooksWf b'
  usage : ∀ k, b'.usageComputed k = b.usageComputed k + if k = key then usage else 0
  fees  : ∀ k, b'.feeComputed k = b.feeComputed k + if k = key then fees else 0
  paid  : ∀ k, k ≠ key → b'.customerDebited k = b.customerDebited k
  outages : ∀ k, b'.outageSecs k = b.outageSecs k

/-- Every unresolved create has been sent, and no two carry the same order. -/
def CreatesOk (db : Db) : Prop :=
  (∀ r ∈ db.unresolved, r.order ∈ db.dispatched) ∧
  ∀ r ∈ db.unresolved, ∀ r' ∈ db.unresolved, r.order = r'.order → r = r'

/-- The runway side of one store at instant `now`. No row is metered past the clock; a present row
whose date is still ahead has the commitment that funds it open; and a fenced row's commitment buys
not one more second, so its worker never aborts after the fence. -/
structure RunwayOk (now : Nat) (db : Db) : Prop where
  marked  : ∀ m mr, db.machines m = some mr → mr.mark ≤ now
  backed  : ∀ m mr, db.machines m = some mr → mr.gone = false → now < mr.runwayUntil →
    Funding db.books m mr
  spent   : ∀ m mr, db.machines m = some mr → mr.fencedBy ≠ none →
    mr.secondsBought (db.books.usable m mr) = 0
  creates : CreatesOk db

/-- Where a row stands against an instant `d`, whichever way its two clocks were booked: the time it charged
fits in the priced seconds before `d`, or every no-rate second before `d` is on its record. Either way
booking what is left of an outage before `d` cannot take the mark past `d`. -/
def Clipped (res : Resource) (metered absorbed d : Nat) : Prop :=
  metered + secsPast d true res.spans + res.unratedSecs ≤ res.billedSecs ∨
    res.unratedSecs ≤ absorbed + secsPast d false res.spans

/-- One store against the world outside it: its books, its rows, the meter's running identity, and the
provider's unmetered and unposted counters covering whatever this store has not posted. `split` keeps
the time charged at a rate within the seconds that had one, and the outage records equal to what each
row absorbed; `clipped` holds at every instant, so whatever date a cancellation is given later, the outage
still to be booked before it fits before it; `gone` leaves no second of a machine recorded gone that may still be posted, priced or not, up to its stop
boundary; and `uncarried` lets a resource without a row carry an outage only where its create was settled
on its machine being gone, and then all of it. -/
structure SnapOk (e : Env) (db : Db) : Prop where
  books         : BooksWf db.books
  noDupMachines : NoDupKeys db.machineList
  uniqueKey     : ∀ m₁ m₂ r₁ r₂, db.machines m₁ = some r₁ → db.machines m₂ = some r₂ →
    r₁.key = r₂.key → m₁ = m₂
  row           : ∀ m mr, db.machines m = some mr → (e.res mr.key).status ≠ .absent ∧
    mr.providerRate = (e.res mr.key).rate ∧ mr.billableFrom = (e.res mr.key).startedAt ∧
    mr.currency = (e.res mr.key).currency
  meter         : ∀ m mr, db.machines m = some mr →
    0 ≤ mr.providerRate ∧ 0 ≤ mr.roundingCredit ∧ mr.roundingCredit < 1 ∧
    mr.providerRate * (mr.meteredSecs : Rat) + mr.roundingCredit ≤
      (db.books.usageComputed mr.key : Rat) + 1
  gap           : ∀ m mr, db.machines m = some mr →
    (e.res mr.key).billedSecs ≤ mr.meteredSecs + mr.absorbedSecs +
      (e.res mr.key).runUnmetered + (e.res mr.key).outageUnmetered
  split         : ∀ m mr, db.machines m = some mr →
    mr.meteredSecs + (e.res mr.key).unratedSecs ≤ (e.res mr.key).billedSecs ∧
    mr.absorbedSecs ≤ (e.res mr.key).unratedSecs ∧ mr.absorbedSecs = db.books.outageSecs mr.key
  clipped       : ∀ m mr, db.machines m = some mr →
    ∀ d, Clipped (e.res mr.key) mr.meteredSecs mr.absorbedSecs d
  gapNoRow      : ∀ key, Unrecorded db key →
    (e.res key).billedSecs ≤ (e.res key).runUnmetered + (e.res key).outageUnmetered
  fees          : ∀ key, ((e.res key).feesCharged : Int) ≤
    db.books.feeComputed key + (e.res key).feesUnposted
  unpaid        : ∀ key, Unrecorded db key → db.books.customerDebited key = 0
  uncarried     : ∀ key, Unrecorded db key → db.books.outageSecs key = 0 ∨
    ((e.res key).status = .stopped ∧ db.books.outageSecs key = (e.res key).unratedSecs ∧
      ¬db.Awaits key)
  gone          : ∀ m mr, db.machines m = some mr → mr.gone = true →
    (e.res mr.key).status = .stopped ∧
      (e.res mr.key).unratedSecs ≤ mr.absorbedSecs + (e.res mr.key).late current mr.endsAt false ∧
      mr.chargeable current (e.res mr.key) = 0
  terminated    : ∀ acc, db.status acc = .terminated → acc ∈ e.terminated
  orders        : ∀ p ∈ db.orders, p.1 ∈ e.issued
  runway        : RunwayOk e.now db

/-- The world outside, by itself: an ended account bills nothing, whatever bills is on a configured
account, an absent resource is blank, an ordered one has a rate and was never charged past the
clock, and a billing one has been charged for exactly the time since it started. `dated` ties the spans
to that time: whatever instant is taken, the seconds past it are the charged ones that came after it, and
those with a rate and those without are no more than the resource counts of each. -/
structure EnvOk (e : Env) : Prop where
  ended      : ∀ key, key.1 ∈ e.terminated → (e.res key).status ≠ .billing
  configured : ∀ key, (e.res key).status = .billing → (e.credentialOf key.1).isSome = true
  idle       : ∀ key, (e.res key).status = .absent → e.res key = {}
  rated      : ∀ key, (e.res key).status ≠ .absent → 0 < (e.res key).rate
  clock      : ∀ key, (e.res key).status = .billing →
    (e.res key).startedAt + (e.res key).billedSecs = e.now
  past       : ∀ key, (e.res key).status ≠ .absent →
    (e.res key).startedAt + (e.res key).billedSecs ≤ e.now
  unrated    : ∀ key, (e.res key).unratedSecs ≤ (e.res key).billedSecs
  dated      : ∀ key d, secsPast d true (e.res key).spans + secsPast d false (e.res key).spans =
      min (e.res key).billedSecs ((e.res key).startedAt + (e.res key).billedSecs - d) ∧
    secsPast d true (e.res key).spans + (e.res key).unratedSecs ≤ (e.res key).billedSecs ∧
    secsPast d false (e.res key).spans ≤ (e.res key).unratedSecs

/-- The resource has something behind it in this store: a row, an unresolved create, or a report. -/
def Covered (db : Db) (key : ResourceKey) : Prop :=
  (∃ m mr, db.machines m = some mr ∧ mr.key = key) ∨ db.Awaits key ∨ key ∈ db.reports

/-- The cancellation stands against this machine: its episode is open with the row fenced under it,
or closed for a reason other than fresh funding. -/
def Held (db : Db) (eid : EpisodeId) (m : MachineId) : Prop :=
  ∃ ep, assocGet db.episodeList eid = some ep ∧ ep.machine = m ∧
    ((∃ r, ep.state = .closed r ∧ r ≠ .funded) ∨
      (ep.state.isOpen = true ∧ ∃ mr, db.machines m = some mr ∧ mr.fencedBy = some eid))

/-- The create was sent and nothing awaits it any more. -/
def Resolved (db : Db) (order : OperationId) : Prop :=
  order ∈ db.dispatched ∧ ∀ r ∈ db.unresolved, r.order ≠ order

/-- The episode is closed. A close is permanent (`OPS-48`). -/
def Shut (db : Db) (eid : EpisodeId) : Prop :=
  ∃ ep r, assocGet db.episodeList eid = some ep ∧ ep.state = .closed r

/-- What no later commit takes back: every row is still there, for the same resource; a cancellation
that stood still stands; a closed episode stays closed; and a resolved create stays resolved. -/
structure Keeps (db db' : Db) : Prop where
  rows     : ∀ m mr, db.machines m = some mr → ∃ mr', db'.machines m = some mr' ∧ mr'.key = mr.key
  held     : ∀ eid m, Held db eid m → Held db' eid m
  resolved : ∀ o, Resolved db o → Resolved db' o
  shut     : ∀ eid, Shut db eid → Shut db' eid

/-- What an unsettled cancellation needs of a store: its machine is recorded gone, or the row is
fenced under its episode and the episode is still open. Either way no extension is admitted. -/
def Stands (db : Db) (eid : EpisodeId) (m : MachineId) : Prop :=
  ∃ mr, db.machines m = some mr ∧ (mr.gone = true ∨ (mr.fencedBy = some eid ∧
    ∃ ep, assocGet db.episodeList eid = some ep ∧ ep.machine = m ∧ ep.state.isOpen = true))

/-- The cancellations sent and not settled: one to an episode, what the engine recorded of each is
what the provider did, and a lost one past the visibility window can no longer act. Every one is on the
permanent record of what was sent, and that record has no attempt twice. A settled call keeps the
answer it was settled on. -/
structure CallsOk (e : Env) : Prop where
  single : ∀ c ∈ e.calls, ∀ c' ∈ e.calls, c.episode = c'.episode → c = c'
  told   : ∀ c ∈ e.calls, ∀ o, c.known = .answered o → c.fate = some o
  late   : ∀ c ∈ e.calls, ∀ t, c.known = .lost t → t + e.visibilitySecs ≤ e.now → c.fate ≠ none
  once   : NoDupKeys e.cancelsSent
  logged : ∀ c ∈ e.calls ++ e.settled, assocGet e.cancelsSent (c.episode, c.attempt) = some c.machine
  kept   : ∀ c ∈ e.settled, ∀ o, c.known = .answered o → c.fate = some o

/-- What a recorded lookup says about the provider, now and from now on. -/
def Evidence.Stands (e : Env) (f : Evidence) : Prop :=
  match f.result with
  | .found => (e.res f.key).status ≠ .absent ∧ (e.res f.key).order = some f.order
  | .gone => (e.res f.key).status = .stopped ∧ (e.res f.key).order = some f.order
  | .empty true => e.withinWindow f.order f.askedAt ∨ e.matched f.order f.key = true ∨
      ((∀ q ∈ e.creates, q.order ≠ f.order) ∧
        ((e.res f.key).status = .absent ∨ (e.res f.key).order ≠ some f.order))
  | .empty false | .provisioning => True

/-- The orders that may still land have a blank resource to land on, every recorded lookup still says
what is true, and no wait ended later than now. -/
structure FactsOk (e : Env) : Prop where
  waiting : ∀ q ∈ e.creates, (e.res q.key).status = .absent ∧ 0 < q.rate
  facts   : ∀ f ∈ e.findings, f.Stands e
  seen    : ∀ f ∈ e.findings, f.seen = if f.result = .found then some (e.res f.key).seen else none
  ended   : ∀ o w, e.waitEnd o = some w → w ≤ e.now

/-- One store's orders against the world: every order it names was issued; no two unresolved creates
share a resource; one that landed did so under its own order; an order that may still land is
unresolved here, its wait ended or not; and a wait this store says ended did end at that instant. -/
structure ParkedOk (e : Env) (db : Db) : Prop where
  slots    : ∀ tid k c, db.books.commitment tid k = some c → k.2 ∈ e.issued
  funded   : ∀ m mr, db.machines m = some mr → mr.fundedBy ∈ e.issued
  parked   : ∀ r ∈ db.unresolved, r.order ∈ e.issued
  keys     : ∀ r ∈ db.unresolved, ∀ r' ∈ db.unresolved, r.key = r'.key → r = r'
  landed   : ∀ r ∈ db.unresolved, (e.res r.key).status ≠ .absent →
    (e.res r.key).order = some r.order
  inFlight : ∀ q ∈ e.creates, ∃ r ∈ db.unresolved, r.order = q.order ∧ r.key = q.key
  ended    : ∀ r ∈ db.unresolved, ∀ w, r.waitEndedAt = some w → e.waitEnd r.order = some w

/-- A prefix length a promotion may keep: nothing acknowledged lies beyond it. -/
def Retains (s : SystemState) (n : Nat) : Prop :=
  n ≤ s.wal.length ∧ ∀ ack ∈ s.acks, WalHistory.Acknowledged ack → ack.index < n

/-- `snaps` is over every prefix a promotion may keep, not only the live store: that is what lets
an unacknowledged tail be lost without losing the invariant. -/
structure StateWf (s : SystemState) : Prop where
  snaps       : ∀ n, Retains s n → SnapOk s.env (snapAt s.base s.wal n)
  acksRecord  : ∀ ack ∈ s.acks, WalHistory.CommitAt s.history ack.index ack.commit
  world       : EnvOk s.env
  calls       : CallsOk s.env
  facts       : FactsOk s.env
  parked      : ∀ n, Retains s n → ParkedOk s.env (snapAt s.base s.wal n)
  stands      : ∀ c ∈ s.env.calls, ∀ n, Retains s n →
    Stands (snapAt s.base s.wal n) c.episode c.machine
  rows        : ∀ i j, i ≤ j → j ≤ s.wal.length →
    Keeps (snapAt s.base s.wal i) (snapAt s.base s.wal j)
  sent        : ∀ p ∈ s.env.cancelsSent, ∀ n, Retains s n → Held (snapAt s.base s.wal n) p.1.1 p.2
  covered     : ∀ key, (s.env.res key).status = .billing →
    Covered s.db key ∨ IncidentAlarmActive s.db
  passed      : ∀ inc, s.db.incident = some inc → inc.closedAt = none →
    ∀ key, key.1 ∈ inc.secondPass → (s.env.res key).status = .billing → Covered s.db key
  heldStopped : s.running = false → IncidentAlarmActive s.db

/-! ## The books -/

theorem sumPostings_split (ps : List Posting) (key : ResourceKey) :
    sumPostings (fun p => if p.owed.resource = key ∧ p.owed.kind = .usage then p.computed else 0) ps +
      sumPostings (fun p => if p.owed.resource = key ∧ p.owed.kind ≠ .usage then p.computed else 0) ps =
    sumPostings (fun p => if p.owed.resource = key then p.customer else 0) ps +
      sumPostings (fun p => if p.owed.resource = key then p.absorbed else 0) ps := by
  induction ps with
  | nil => rfl
  | cons p ps ih =>
    simp only [sumPostings, Posting.absorbed, ne_eq] at ih ⊢
    by_cases hm : p.owed.resource = key <;> by_cases hk : p.owed.kind = .usage <;>
      simp [hm, hk] <;> omega

theorem sumPostings_nonneg {f : Posting → Int} {ps : List Posting} (h : ∀ p ∈ ps, 0 ≤ f p) :
    0 ≤ sumPostings f ps := by
  induction ps with
  | nil => exact Int.le_refl 0
  | cons p ps ih =>
    have h1 := h p List.mem_cons_self
    have h2 := ih (fun q hq => h q (List.mem_cons_of_mem _ hq))
    simp only [sumPostings]; omega

private theorem booksWf_empty : BooksWf .empty :=
  ⟨trivial, fun _ _ h => by simp [Books.empty, assocGet] at h, rfl,
   fun _ h => by simp [Books.empty] at h⟩

/-- The postings and the outage records: all of the books that is not a tenant's. -/
def Books.record (b : Books) : List Posting × List OutageRecord := (b.postings, b.outages)

/-- Replacing one tenant's state, with the postings and deposits that go with it. -/
private theorem booksWf_setTenant {b : Books} {tid : TenantId} {t t' : TenantState}
    {deps : Int} {ps : List Posting} {os : List OutageRecord} (hwf : BooksWf b)
    (ht : assocGet b.tenantList tid = some t) (ht' : TenantWf t')
    (hbal : deps - sumPostings (·.customer) ps =
      b.totalDeposits - b.customerDebits - t.ledgerSum + t'.ledgerSum)
    (hps : ∀ p ∈ ps, 0 ≤ p.customer ∧ p.customer ≤ p.computed) :
    BooksWf { tenantList := assocSet b.tenantList tid t', totalDeposits := deps, postings := ps
              outages := os } := by
  refine ⟨noDupKeys_set _ _ _ hwf.noDupTenants, ?_, ?_, hps⟩
  · intro tid' t'' hget
    by_cases heq : tid' = tid
    · subst heq
      simp only [assocGet_set_self, Option.some.injEq] at hget
      exact hget ▸ ht'
    · simp only [assocGet_set_other _ _ _ _ heq] at hget
      exact hwf.tenantsWf tid' t'' hget
  · have hb := hwf.balance
    simp only [Books.customerDebits, Books.tenantBalances] at hb hbal ⊢
    rw [assocSum_set_some _ _ _ _ _ hwf.noDupTenants ht]
    omega

private theorem bookEnrol_wf {b b' : Books} {tid : TenantId} (hwf : BooksWf b)
    (h : bookEnrol b tid = some b') : BooksWf b' ∧ b'.record = b.record := by
  unfold bookEnrol at h
  split at h
  · cases h
  · rename_i ht
    cases h
    refine ⟨⟨noDupKeys_set _ _ _ hwf.noDupTenants, ?_, ?_, hwf.postingsWf⟩, rfl⟩
    · intro tid' t' hget
      by_cases heq : tid' = tid
      · subst heq
        simp only [assocGet_set_self, Option.some.injEq] at hget
        subst hget
        exact ⟨trivial, fun m c hc => by simp [TenantState.commitments, assocGet] at hc,
          by simp [sumReserved, assocSum], Int.le_refl 0⟩
      · simp only [assocGet_set_other _ _ _ _ heq] at hget
        exact hwf.tenantsWf tid' t' hget
    · have hb := hwf.balance
      simp only [Books.customerDebits, Books.tenantBalances] at hb ⊢
      rw [assocSum_set_none _ _ _ _ ht]
      dsimp only
      omega

private theorem bookDeposit_wf {b b' : Books} {tid : TenantId} {amount : Int} (hwf : BooksWf b)
    (h : bookDeposit b tid amount = some b') : BooksWf b' ∧ b'.record = b.record := by
  unfold bookDeposit at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
      have hw := hwf.tenantsWf tid t ht
      refine ⟨booksWf_setTenant hwf ht ⟨hw.noDupCommitments, hw.reservedNonneg, ?_, ?_⟩ ?_
        hwf.postingsWf, rfl⟩
      · have := hw.availableEq; dsimp only; omega
      · have := hw.availableNonneg; dsimp only; omega
      · dsimp only [Books.customerDebits]; omega
    · cases h

private theorem bookAttribute_wf {b b' : Books} {src dst : TenantId} {amount : Int}
    (hwf : BooksWf b) (h : bookAttribute b src dst amount = some b') :
    BooksWf b' ∧ b'.record = b.record := by
  unfold bookAttribute at h
  split at h
  · rename_i tSrc tDst hs hd
    split at h
    · rename_i hc
      cases h
      rcases hc with ⟨hne, h0, hle⟩
      have hws := hwf.tenantsWf src tSrc hs
      have hwd := hwf.tenantsWf dst tDst hd
      refine ⟨⟨noDupKeys_set _ _ _ (noDupKeys_set _ _ _ hwf.noDupTenants), ?_, ?_,
        hwf.postingsWf⟩, rfl⟩
      · intro tid' t' hget
        by_cases h1 : tid' = dst
        · subst h1
          simp only [assocGet_set_self, Option.some.injEq] at hget
          subst hget
          refine ⟨hwd.noDupCommitments, hwd.reservedNonneg, ?_, ?_⟩
          · have := hwd.availableEq; dsimp only; omega
          · have := hwd.availableNonneg; dsimp only; omega
        · simp only [assocGet_set_other _ _ _ _ h1] at hget
          by_cases h2 : tid' = src
          · subst h2
            simp only [assocGet_set_self, Option.some.injEq] at hget
            subst hget
            refine ⟨hws.noDupCommitments, hws.reservedNonneg, ?_, ?_⟩
            · have := hws.availableEq; dsimp only; omega
            · dsimp only; omega
          · rw [assocGet_set_other _ _ _ _ h2] at hget
            exact hwf.tenantsWf tid' t' hget
      · have hb := hwf.balance
        simp only [Books.customerDebits, Books.tenantBalances] at hb ⊢
        rw [assocSum_set_some _ _ _ _ _ (noDupKeys_set _ _ _ hwf.noDupTenants)
              ((assocGet_set_other _ _ _ _ (Ne.symm hne)).trans hd),
            assocSum_set_some _ _ _ _ _ hwf.noDupTenants hs]
        dsimp only
        omega
    · cases h
  · cases h

private theorem bookSnapshot_wf {b b' : Books} {tid : TenantId} (hwf : BooksWf b)
    (h : bookSnapshot b tid = some b') : BooksWf b' ∧ b'.record = b.record := by
  unfold bookSnapshot at h
  split at h
  · cases h
  · rename_i t ht
    cases h
    have hw := hwf.tenantsWf tid t ht
    exact ⟨booksWf_setTenant hwf ht
      ⟨hw.noDupCommitments, hw.reservedNonneg, hw.availableEq, hw.availableNonneg⟩
      (by dsimp only [Books.customerDebits]; omega) hwf.postingsWf, rfl⟩

private theorem bookOpen_wf {b b' : Books} {tid : TenantId} {k : Slot}
    {acc : AccountId} {purpose : CommitmentPurpose} {amount : Int}
    (hwf : BooksWf b) (h : bookOpen current b tid k acc purpose amount = some b') :
    BooksWf b' ∧ b'.record = b.record := by
  unfold bookOpen at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
    · rename_i hc
      simp only [current, ite_true] at h
      split at h
      · rename_i ha
        cases h
        have hw := hwf.tenantsWf tid t ht
        refine ⟨booksWf_setTenant hwf ht ⟨noDupKeys_set _ _ _ hw.noDupCommitments, ?_, ?_, ?_⟩
          (by dsimp only [Books.customerDebits]; omega) hwf.postingsWf, rfl⟩
        · intro k' c' hm'
          by_cases hm : k' = k
          · subst hm
            simp only [TenantState.commitments, assocGet_set_self, Option.some.injEq] at hm'
            subst hm'
            exact ha.1
          · simp only [TenantState.commitments, assocGet_set_other _ _ _ _ hm] at hm'
            exact hw.reservedNonneg k' c' hm'
        · have := hw.availableEq
          simp only [sumReserved] at this ⊢
          rw [assocSum_set_none _ _ _ _ hc]
          dsimp only; omega
        · dsimp only; omega
      · cases h

private theorem bookRelease_wf {b b' : Books} {tid : TenantId} {k : Slot} (hwf : BooksWf b)
    (h : bookRelease b tid k = some b') : BooksWf b' ∧ b'.record = b.record := by
  unfold bookRelease at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
    · rename_i c hc
      cases h
      have hw := hwf.tenantsWf tid t ht
      have hc0 := hw.reservedNonneg k c hc
      refine ⟨booksWf_setTenant hwf ht ⟨noDupKeys_erase _ _ hw.noDupCommitments, ?_, ?_, ?_⟩
        (by dsimp only [Books.customerDebits]; omega) hwf.postingsWf, rfl⟩
      · intro k' c' hm'
        by_cases hm : k' = k
        · subst hm
          simp only [TenantState.commitments, assocGet_erase_self _ _ hw.noDupCommitments] at hm'
          cases hm'
        · simp only [TenantState.commitments, assocGet_erase_other _ _ _ hm] at hm'
          exact hw.reservedNonneg k' c' hm'
      · have := hw.availableEq
        simp only [sumReserved] at this ⊢
        rw [assocSum_erase_some _ _ _ _ hw.noDupCommitments hc]
        omega
      · have := hw.availableNonneg; dsimp only; omega

private theorem bookExtend_wf {b b' : Books} {tid : TenantId} {k : Slot} {amount : Int}
    (hwf : BooksWf b) (h : bookExtend b tid k amount = some b') :
    BooksWf b' ∧ b'.record = b.record := by
  unfold bookExtend at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
    · rename_i c hc
      split at h
      · rename_i ha
        cases h
        have hw := hwf.tenantsWf tid t ht
        have hc0 := hw.reservedNonneg k c hc
        refine ⟨booksWf_setTenant hwf ht ⟨noDupKeys_set _ _ _ hw.noDupCommitments, ?_, ?_, ?_⟩
          (by dsimp only [Books.customerDebits]; omega) hwf.postingsWf, rfl⟩
        · intro k' c' hm'
          by_cases hm : k' = k
          · subst hm
            simp only [TenantState.commitments, assocGet_set_self, Option.some.injEq] at hm'
            subst hm'
            dsimp only; omega
          · simp only [TenantState.commitments, assocGet_set_other _ _ _ _ hm] at hm'
            exact hw.reservedNonneg k' c' hm'
        · have := hw.availableEq
          simp only [sumReserved] at this ⊢
          rw [assocSum_set_some _ _ _ _ _ hw.noDupCommitments hc]
          dsimp only; omega
        · dsimp only; omega
      · cases h

private theorem bookUnpaired_wf {b : Books} {t : TenantState} {o : Obligation} {computed : Int}
    (hwf : BooksWf b) (ht : assocGet b.tenantList o.tenant = some t) (hx : 0 ≤ computed) :
    BooksWf (bookUnpaired current b t o computed) := by
  have hw := hwf.tenantsWf _ t ht
  simp only [bookUnpaired, current, ite_true]
  refine booksWf_setTenant hwf ht ⟨hw.noDupCommitments, hw.reservedNonneg, ?_, ?_⟩ ?_ ?_
  · have := hw.availableEq; dsimp only; omega
  · have := hw.availableNonneg; dsimp only; omega
  · simp only [sumPostings, Books.customerDebits]; omega
  · intro p hp
    rcases List.mem_cons.mp hp with rfl | hp
    · exact ⟨Int.le_refl 0, hx⟩
    · exact hwf.postingsWf p hp

/-- What pays under `current`: the commitment in the obligation's own slot. -/
private theorem payer_current {t : TenantState} {o : Obligation} {k : Slot} {c : Commitment}
    (h : t.payer current o = some (k, c)) :
    k = (o.machine, o.order) ∧ t.commitments (o.machine, o.order) = some c := by
  simp only [TenantState.payer, current, ite_true] at h
  obtain ⟨c', hc, he⟩ := Option.map_eq_some_iff.mp h
  cases he; exact ⟨rfl, hc⟩

/-- What a debit posts: one posting of the computed amount, for the obligation named. -/
private theorem bookDebit_wf {b b' : Books} {o : Obligation} {computed : Int} (hwf : BooksWf b)
    (hx : 0 ≤ computed) (h : bookDebit current b o computed = some b') :
    BooksWf b' ∧ b'.outages = b.outages ∧ ∃ customer paired,
      b'.postings = ⟨o, computed, customer, paired⟩ :: b.postings := by
  unfold bookDebit at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
      exact ⟨bookUnpaired_wf hwf ht hx, rfl, _, _, rfl⟩
    · rename_i k c hc
      cases h
      obtain ⟨rfl, hc'⟩ := payer_current hc
      have hw := hwf.tenantsWf _ t ht
      have hc0 := hw.reservedNonneg _ c hc'
      simp only [current, ite_true, Ledger.clamp]
      refine ⟨booksWf_setTenant hwf ht
        ⟨noDupKeys_set _ _ _ hw.noDupCommitments, ?_, ?_, hw.availableNonneg⟩ ?_ ?_, trivial, _, _, rfl⟩
      · intro k' c' hm'
        by_cases hm : k' = (o.machine, o.order)
        · subst hm
          simp only [TenantState.commitments, assocGet_set_self, Option.some.injEq] at hm'
          subst hm'
          dsimp only; omega
        · simp only [TenantState.commitments, assocGet_set_other _ _ _ _ hm] at hm'
          exact hw.reservedNonneg k' c' hm'
      · have := hw.availableEq
        simp only [sumReserved] at this ⊢
        rw [assocSum_set_some _ _ _ _ _ hw.noDupCommitments hc']
        dsimp only; omega
      · simp only [sumPostings, Books.customerDebits]; omega
      · intro p hp
        rcases List.mem_cons.mp hp with rfl | hp
        · dsimp only; omega
        · exact hwf.postingsWf p hp

private theorem Posted.of_cons {b b' : Books} {o : Obligation} {x c : Int} {p : Bool}
    (hw : BooksWf b') (ho : b'.outages = b.outages)
    (h : b'.postings = ⟨o, x, c, p⟩ :: b.postings) :
    Posted b b' o.resource (if o.kind = .usage then x else 0) (if o.kind = .usage then 0 else x) := by
  refine ⟨hw, fun k => ?_, fun k => ?_, fun k hk => ?_, fun k => by simp only [Books.outageSecs, ho]⟩
  · simp only [Books.usageComputed, h, sumPostings, eq_comm (a := k)]
    by_cases h1 : o.resource = k <;> by_cases h2 : o.kind = .usage <;> simp [h1, h2] <;> omega
  · simp only [Books.feeComputed, h, sumPostings, eq_comm (a := k)]
    by_cases h1 : o.resource = k <;> by_cases h2 : o.kind = .usage <;> simp [h1, h2] <;> omega
  · simp [Books.customerDebited, h, sumPostings, Ne.symm hk]

/-- A posted increment, with a carried credit below one satoshi, posts nothing for no seconds. -/
private theorem postedDebit_zero {rate credit : Rat} (h0 : 0 ≤ credit) (h1 : credit < 1) :
    Meter.postedDebit (rate * ((0 : Nat) : Rat)) credit = 0 := by
  have hx : rate * ((0 : Nat) : Rat) = 0 := Rat.mul_zero _
  rw [hx]
  have hle : Meter.postedDebit 0 credit ≤ 0 :=
    Rat.ceil_le_iff.mpr (by have : ((0 : Int) : Rat) = 0 := rfl; grind)
  have := Meter.postedDebit_nonneg 0 credit Rat.le_refl h1
  omega

/-- What one meter increment does to the books: nothing where it holds no second, and otherwise one
usage posting of what the recurrence computes. -/
private theorem bookIncrement_wf {b b' : Books} {m : MachineId} {mr : MachineRecord} {dt : Nat}
    (hwf : BooksWf b) (hr : 0 ≤ mr.providerRate) (hc0 : 0 ≤ mr.roundingCredit)
    (hc1 : mr.roundingCredit < 1) (h : bookIncrement current b m mr dt = some b') :
    BooksWf b' ∧ b'.outages = b.outages ∧
      ((dt = 0 ∧ b' = b) ∨ (dt ≠ 0 ∧ ∃ customer paired, b'.postings =
        ⟨mr.usage m, Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit, customer,
          paired⟩ :: b.postings)) ∧
      Posted b b' mr.key
        (Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit) 0 := by
  unfold bookIncrement at h
  split at h
  · rename_i hz
    obtain ⟨_, rfl⟩ := hz
    cases h
    refine ⟨hwf, rfl, .inl ⟨rfl, rfl⟩, ?_⟩
    rw [postedDebit_zero hc0 hc1]
    exact ⟨hwf, fun k => by simp, fun k => by simp, fun _ _ => rfl, fun _ => rfl⟩
  · rename_i hz
    obtain ⟨hw, ho, customer, paired, hp⟩ := bookDebit_wf hwf
      (Meter.postedDebit_nonneg _ _ (Rat.mul_nonneg hr (rat_natCast_nonneg dt)) hc1) h
    refine ⟨hw, ho, .inr ⟨fun he => hz ⟨rfl, he⟩, customer, paired, hp⟩, ?_⟩
    simpa [MachineRecord.usage] using Posted.of_cons hw ho hp

/-- One posted fee. -/
private theorem Posted.fee {b b' : Books} {o : Obligation} {key : ResourceKey} {x c : Int} {p : Bool}
    (hw : BooksWf b') (ho : b'.outages = b.outages)
    (h : b'.postings = ⟨o, x, c, p⟩ :: b.postings) (hk : o.resource = key)
    (hn : o.kind ≠ .usage) : Posted b b' key 0 x := by
  simpa [hk, hn] using Posted.of_cons hw ho h

private theorem Posted.trans {b b₁ b₂ : Books} {key : ResourceKey} {u₁ u₂ f₁ f₂ : Int}
    (h₁ : Posted b b₁ key u₁ f₁) (h₂ : Posted b₁ b₂ key u₂ f₂) :
    Posted b b₂ key (u₁ + u₂) (f₁ + f₂) :=
  ⟨h₂.wf, fun k => by rw [h₂.usage, h₁.usage]; split <;> omega,
    fun k => by rw [h₂.fees, h₁.fees]; split <;> omega,
    fun k hk => (h₂.paid k hk).trans (h₁.paid k hk),
    fun k => (h₂.outages k).trans (h₁.outages k)⟩

private theorem Books.record_eq {b b' : Books} (h : b'.record = b.record) :
    b'.postings = b.postings ∧ b'.outages = b.outages := by
  simpa only [Books.record, Prod.mk.injEq] using h

private theorem Posted.of_same {b b' : Books} (hw : BooksWf b') (hr : b'.record = b.record)
    (key : ResourceKey) : Posted b b' key 0 0 :=
  have h := (Books.record_eq hr).1
  ⟨hw, fun k => by simp [Books.usageComputed, h], fun k => by simp [Books.feeComputed, h],
    fun k _ => by simp [Books.customerDebited, h],
    fun k => by simp only [Books.outageSecs, (Books.record_eq hr).2]⟩

private theorem bookCreateFees_posted {b b' : Books} {r : ParkedCreate} (hwf : BooksWf b)
    (h : bookCreateFees current b r = some b') : Posted b b' r.key 0 r.fees := by
  unfold bookCreateFees at h
  obtain ⟨b₁, h₁, h₂⟩ := Option.bind_eq_some_iff.mp h
  obtain ⟨w₁, o₁, _, _, p₁⟩ := bookDebit_wf hwf (Int.natCast_nonneg _) h₁
  obtain ⟨w₂, o₂, _, _, p₂⟩ := bookDebit_wf w₁ (Int.natCast_nonneg _) h₂
  have h1 : Posted b b₁ r.key 0 r.setupFee := .fee w₁ o₁ p₁ rfl (by simp [ParkedCreate.owes])
  have h2 : Posted b₁ b' r.key 0 r.firstUnit := .fee w₂ o₂ p₂ rfl (by simp [ParkedCreate.owes])
  simpa [ParkedCreate.fees] using h1.trans h2

private theorem bookAbsorbed_posted {b : Books} (r : ParkedCreate) (hwf : BooksWf b) :
    Posted b (bookAbsorbed b r) r.key 0 r.fees := by
  have hw : ∀ {b : Books} (o : Obligation) (n : Nat), BooksWf b →
      BooksWf { b with postings := ⟨o, n, 0, false⟩ :: b.postings } := fun o n h => by
    refine ⟨h.noDupTenants, h.tenantsWf, ?_, fun p hp => ?_⟩
    · have := h.balance
      simp only [Books.customerDebits, Books.tenantBalances, sumPostings] at this ⊢; omega
    · rcases List.mem_cons.mp hp with rfl | hp
      · exact ⟨Int.le_refl 0, Int.natCast_nonneg _⟩
      · exact h.postingsWf p hp
  have h₁ := hw (r.owes .setupFee) r.setupFee hwf
  have p₁ : Posted b _ r.key 0 r.setupFee := .fee h₁ rfl rfl rfl (by simp [ParkedCreate.owes])
  have p₂ : Posted { b with postings := ⟨r.owes .setupFee, r.setupFee, 0, false⟩ :: b.postings }
      (bookAbsorbed b r) r.key 0 r.firstUnit :=
    .fee (o := r.owes .firstUnit) (hw (r.owes .firstUnit) r.firstUnit h₁) rfl rfl rfl
      (by simp [ParkedCreate.owes])
  simpa [ParkedCreate.fees] using p₁.trans p₂

private theorem feeComputed_nonneg {b : Books} (h : BooksWf b) (key : ResourceKey) :
    0 ≤ b.feeComputed key :=
  sumPostings_nonneg (fun p hp => by have := h.postingsWf p hp; split <;> omega)

private theorem usageComputed_nonneg {b : Books} (h : BooksWf b) (key : ResourceKey) :
    0 ≤ b.usageComputed key :=
  sumPostings_nonneg (fun p hp => by have := h.postingsWf p hp; split <;> omega)

/-! ## Commitments through the books -/

private theorem commitment_set {b b' : Books} {tid : TenantId} {t' : TenantState}
    (h : b'.tenantList = assocSet b.tenantList tid t') (tid' : TenantId) (m : Slot) :
    b'.commitment tid' m = if tid' = tid then t'.commitments m else b.commitment tid' m := by
  simp only [Books.commitment, h]
  split
  · rename_i he; subst he; simp [assocGet_set_self]
  · rename_i he; rw [assocGet_set_other _ _ _ _ he]

private theorem commitment_of {b : Books} {tid : TenantId} {t : TenantState} (m : Slot)
    (h : assocGet b.tenantList tid = some t) : b.commitment tid m = t.commitments m := by
  simp [Books.commitment, h]

/-- No commitment opened, closed or grew; one may have been drawn on. -/
def Shrinks (b b' : Books) : Prop := ∀ tid m,
  b'.commitment tid m = b.commitment tid m ∨
  ∃ c x, b.commitment tid m = some c ∧ x ≤ c.reserved ∧
    b'.commitment tid m = some { c with reserved := x }

private theorem Shrinks.of_eq {b b' : Books} (h : b'.tenantList = b.tenantList) : Shrinks b b' :=
  fun _ _ => .inl (by simp [Books.commitment, h])

private theorem Shrinks.trans {b₁ b₂ b₃ : Books} (h₁ : Shrinks b₁ b₂) (h₂ : Shrinks b₂ b₃) :
    Shrinks b₁ b₃ := fun tid m => by
  rcases h₁ tid m with h | ⟨c, x, e₁, hx, e₂⟩ <;> rcases h₂ tid m with h' | ⟨c', x', e₁', hx', e₂'⟩
  · exact .inl (h'.trans h)
  · exact .inr ⟨c', x', h ▸ e₁', hx', e₂'⟩
  · exact .inr ⟨c, x, e₁, hx, h'.trans e₂⟩
  · rw [e₂] at e₁'; cases e₁'
    exact .inr ⟨c, x', e₁, Int.le_trans hx' hx, e₂'⟩

/-- A tenant's state replaced by one with the same commitments. -/
private theorem Shrinks.tenant {b b' : Books} {tid : TenantId} {t t' : TenantState}
    (ht : assocGet b.tenantList tid = some t) (h : b'.tenantList = assocSet b.tenantList tid t')
    (hc : t'.commitmentList = t.commitmentList) : Shrinks b b' := fun tid' m => by
  left; rw [commitment_set h]; split
  · rename_i he; rw [he, commitment_of m ht]; simp [TenantState.commitments, hc]
  · rfl

private theorem bookEnrol_shrinks {b b' : Books} {tid : TenantId}
    (h : bookEnrol b tid = some b') : Shrinks b b' := by
  unfold bookEnrol at h
  split at h
  · cases h
  · rename_i ht
    cases h
    intro tid' m
    left; rw [commitment_set rfl]; split
    · rename_i he; simp [he, Books.commitment, ht, TenantState.commitments, assocGet]
    · rfl

private theorem bookDeposit_shrinks {b b' : Books} {tid : TenantId} {amount : Int}
    (h : bookDeposit b tid amount = some b') : Shrinks b b' := by
  unfold bookDeposit at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h; exact .tenant ht rfl rfl
    · cases h

private theorem bookAttribute_shrinks {b b' : Books} {src dst : TenantId} {amount : Int}
    (h : bookAttribute b src dst amount = some b') : Shrinks b b' := by
  unfold bookAttribute at h
  split at h
  · rename_i tSrc tDst hs hd
    split at h
    · rename_i hc
      cases h
      have h1 : Shrinks b { b with tenantList := assocSet b.tenantList src { tSrc with
          ledgerSum := tSrc.ledgerSum - amount, available := tSrc.available - amount } } :=
        .tenant hs rfl rfl
      refine h1.trans (.tenant (tid := dst) (t := tDst) ?_ rfl rfl)
      dsimp only; rw [assocGet_set_other _ _ _ _ (Ne.symm hc.1)]; exact hd
    · cases h
  · cases h

private theorem bookSnapshot_shrinks {b b' : Books} {tid : TenantId}
    (h : bookSnapshot b tid = some b') : Shrinks b b' := by
  unfold bookSnapshot at h
  split at h
  · cases h
  · rename_i t ht; cases h; exact .tenant ht rfl rfl

private theorem bookDebit_shrinks {b b' : Books} {o : Obligation} {computed : Int}
    (hwf : BooksWf b) (hx : 0 ≤ computed) (h : bookDebit current b o computed = some b') :
    Shrinks b b' := by
  unfold bookDebit at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h; exact .tenant ht rfl rfl
    · rename_i k c hc
      cases h
      obtain ⟨rfl, hc'⟩ := payer_current hc
      have hc0 := (hwf.tenantsWf _ t ht).reservedNonneg _ c hc'
      intro tid m
      rw [commitment_set rfl]; split
      · rename_i he
        rw [he, commitment_of m ht]
        by_cases hm : m = (o.machine, o.order)
        · right
          subst hm
          refine ⟨c, _, hc', ?_, assocGet_set_self _ _ _⟩
          simp only [current, ite_true, Ledger.clamp]; omega
        · left; simp only [TenantState.commitments, assocGet_set_other _ _ _ _ hm]
      · exact .inl rfl

private theorem bookIncrement_shrinks {b b' : Books} {m : MachineId} {mr : MachineRecord} {dt : Nat}
    (hwf : BooksWf b) (hr : 0 ≤ mr.providerRate) (hc1 : mr.roundingCredit < 1)
    (h : bookIncrement current b m mr dt = some b') : Shrinks b b' := by
  unfold bookIncrement at h
  split at h
  · cases h; exact .of_eq rfl
  · exact bookDebit_shrinks hwf
      (Meter.postedDebit_nonneg _ _ (Rat.mul_nonneg hr (rat_natCast_nonneg dt)) hc1) h

private theorem bookCreateFees_shrinks {b b' : Books} {r : ParkedCreate} (hwf : BooksWf b)
    (h : bookCreateFees current b r = some b') : Shrinks b b' := by
  unfold bookCreateFees at h
  obtain ⟨b₁, h₁, h₂⟩ := Option.bind_eq_some_iff.mp h
  have w₁ := (bookDebit_wf hwf (Int.natCast_nonneg _) h₁).1
  exact (bookDebit_shrinks hwf (Int.natCast_nonneg _) h₁).trans
    (bookDebit_shrinks w₁ (Int.natCast_nonneg _) h₂)

/-- An open adds one commitment where the machine had none. -/
private theorem bookOpen_commitment {g : Guards} {b b' : Books} {tid : TenantId} {m : Slot}
    {acc : AccountId} {purpose : CommitmentPurpose} {amount : Int}
    (h : bookOpen g b tid m acc purpose amount = some b') :
    b.commitment tid m = none ∧
    b'.commitment tid m = some ⟨acc, purpose, amount⟩ ∧
    ∀ tid' m', m' ≠ m ∨ tid' ≠ tid → b'.commitment tid' m' = b.commitment tid' m' := by
  unfold bookOpen at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
    · rename_i hc
      generalize (if g.serializedAuth = true then t.available else t.snapshotAvailable) = lim at h
      split at h
      · cases h
        refine ⟨(commitment_of m ht).trans hc, ?_, fun tid' m' hne => ?_⟩
        · rw [commitment_set rfl, if_pos rfl]
          simp only [TenantState.commitments, assocGet_set_self]
        · rw [commitment_set rfl]; split
          · rename_i he
            subst he
            rw [commitment_of m' ht]
            simp only [TenantState.commitments]
            exact assocGet_set_other _ _ _ _ (hne.resolve_right (fun h => h rfl))
          · rfl
      · cases h

private theorem bookExtend_commitment {b b' : Books} {tid : TenantId} {m : Slot} {amount : Int}
    (h : bookExtend b tid m amount = some b') :
    0 < amount ∧ (∃ c, b.commitment tid m = some c ∧
      b'.commitment tid m = some { c with reserved := c.reserved + amount }) ∧
    ∀ tid' m', m' ≠ m ∨ tid' ≠ tid → b'.commitment tid' m' = b.commitment tid' m' := by
  unfold bookExtend at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
    · rename_i c hc
      split at h
      · rename_i ha
        cases h
        refine ⟨ha.1, ⟨c, (commitment_of m ht).trans hc, ?_⟩, fun tid' m' hne => ?_⟩
        · rw [commitment_set rfl, if_pos rfl]
          simp only [TenantState.commitments, assocGet_set_self]
        · rw [commitment_set rfl]; split
          · rename_i he
            subst he
            rw [commitment_of m' ht]
            simp only [TenantState.commitments]
            exact assocGet_set_other _ _ _ _ (hne.resolve_right (fun h => h rfl))
          · rfl
      · cases h

private theorem bookRelease_commitment {b b' : Books} {tid : TenantId} {m : Slot}
    (hwf : BooksWf b) (h : bookRelease b tid m = some b') :
    b'.commitment tid m = none ∧
    ∀ tid' m', m' ≠ m ∨ tid' ≠ tid → b'.commitment tid' m' = b.commitment tid' m' := by
  unfold bookRelease at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
    · cases h
      refine ⟨?_, fun tid' m' hne => ?_⟩
      · rw [commitment_set rfl, if_pos rfl]
        simp only [TenantState.commitments,
          assocGet_erase_self _ _ (hwf.tenantsWf _ t ht).noDupCommitments]
      · rw [commitment_set rfl]; split
        · rename_i he
          subst he
          rw [commitment_of m' ht]
          simp only [TenantState.commitments]
          exact assocGet_erase_other _ _ _ (hne.resolve_right (fun h => h rfl))
        · rfl

/-! ## Runway through the books -/

private theorem rat_div_mono {r x y : Rat} (hr : 0 ≤ r) (h : x ≤ y) : x / r ≤ y / r := by
  by_cases h0 : r = 0
  · subst h0; simp [Rat.div_def]
  · have hpos : 0 < r := by grind
    rw [← Rat.not_lt, Rat.div_lt_iff hpos, Rat.div_mul_cancel h0, Rat.not_lt]
    exact h

private theorem secondsBought_mono {mr : MachineRecord} {u u' : Int} (hr : 0 ≤ mr.providerRate)
    (h : u' ≤ u) : mr.secondsBought u' ≤ mr.secondsBought u := by
  have h1 := rat_div_mono hr (Rat.intCast_le_intCast.mpr h)
  have h2 : ((u' : Rat) / mr.providerRate).floor ≤ ((u : Rat) / mr.providerRate).floor :=
    Rat.le_floor_iff.mpr (Rat.le_trans (Rat.floor_le _) h1)
  simp only [MachineRecord.secondsBought]; omega

private theorem secondsBought_zero (mr : MachineRecord) : mr.secondsBought 0 = 0 := by
  have h : ((0 : Int) : Rat) / mr.providerRate = 0 := by
    rw [Rat.div_def, show ((0 : Int) : Rat) = 0 from rfl, Rat.zero_mul]
  simp only [MachineRecord.secondsBought, h]; rfl

private theorem usable_unfunded {b : Books} {m : MachineId} {mr : MachineRecord}
    (h : ¬Funding b m mr) : b.usable m mr = 0 := by
  unfold Books.usable
  cases hc : b.commitment mr.tenant (m, mr.fundedBy) with
  | none => rfl
  | some c => exact absurd ⟨c, hc⟩ h

private theorem commitment_nonneg {b : Books} (hwf : BooksWf b) {tid : TenantId} {m : Slot}
    {c : Commitment} (h : b.commitment tid m = some c) : 0 ≤ c.reserved := by
  obtain ⟨t, ht, hc⟩ := Option.bind_eq_some_iff.mp h
  exact (hwf.tenantsWf _ t ht).reservedNonneg _ c hc

private theorem usable_nonneg {b : Books} (hwf : BooksWf b) (m : MachineId) (mr : MachineRecord) :
    0 ≤ b.usable m mr := by
  unfold Books.usable
  split
  · exact Int.le_refl 0
  · rename_i c hc
    exact commitment_nonneg hwf hc

/-- A date derived now lies ahead only where a commitment that funds the machine is open. -/
private theorem funding_of_derived {b : Books} {m : MachineId} {mr : MachineRecord} {now : Nat}
    (hk : mr.mark ≤ now) (h : now < mr.deriveRunway now (b.usable m mr)) : Funding b m mr := by
  apply Classical.byContradiction
  intro hn
  rw [usable_unfunded hn] at h
  simp only [MachineRecord.deriveRunway, secondsBought_zero] at h
  omega

/-- What a change of the books owes one row: its funding commitment did not close while the machine
is present, and did not grow. -/
def RowBooks (b b' : Books) (m : MachineId) (mr : MachineRecord) : Prop :=
  (mr.gone = false → Funding b m mr → Funding b' m mr) ∧ b'.usable m mr ≤ b.usable m mr

private theorem RowBooks.of_eq {b b' : Books} {m : MachineId} {mr : MachineRecord}
    (h : b'.commitment mr.tenant (m, mr.fundedBy) = b.commitment mr.tenant (m, mr.fundedBy)) :
    RowBooks b b' m mr := by
  refine ⟨fun _ hf => ?_, ?_⟩
  · simpa only [Funding, h] using hf
  · simp only [Books.usable, h]; exact Int.le_refl _

private theorem Shrinks.row {b b' : Books} (h : Shrinks b b') (m : MachineId) (mr : MachineRecord) :
    RowBooks b b' m mr := by
  rcases h mr.tenant (m, mr.fundedBy) with h | ⟨c, x, h1, hx, h2⟩
  · exact .of_eq h
  · exact ⟨fun _ _ => ⟨_, h2⟩, by simp only [Books.usable, h1, h2]; exact hx⟩

private theorem RunwayOk.mono {now now' : Nat} {db : Db} (h : RunwayOk now db) (hn : now ≤ now') :
    RunwayOk now' db :=
  ⟨fun m mr hm => Nat.le_trans (h.marked m mr hm) hn,
    fun m mr hm hg hd => h.backed m mr hm hg (Nat.lt_of_le_of_lt hn hd), h.spent, h.creates⟩

/-- The rows stand and the books moved within `RowBooks`. -/
private theorem RunwayOk.frame {now : Nat} {db db' : Db} (h : RunwayOk now db)
    (hrate : ∀ m mr, db.machines m = some mr → 0 ≤ mr.providerRate)
    (hl : db'.machineList = db.machineList)
    (hb : ∀ m mr, db.machines m = some mr → RowBooks db.books db'.books m mr)
    (hc : CreatesOk db') : RunwayOk now db' := by
  have hm' : ∀ m, db'.machines m = db.machines m := fun m => by simp only [Db.machines, hl]
  refine ⟨fun m mr hm => ?_, fun m mr hm hg hd => ?_, fun m mr hm hf => ?_, hc⟩ <;>
    rw [hm'] at hm
  · exact h.marked m mr hm
  · exact (hb m mr hm).1 hg (h.backed m mr hm hg hd)
  · have := secondsBought_mono (hrate m mr hm) (hb m mr hm).2
    have := h.spent m mr hm hf
    omega

/-- Nothing it reads changed. -/
private theorem RunwayOk.same {now : Nat} {db db' : Db} (h : RunwayOk now db)
    (hb : db'.books = db.books) (hl : db'.machineList = db.machineList)
    (hu : db'.unresolved = db.unresolved) (hd : db'.dispatched = db.dispatched) :
    RunwayOk now db' := by
  obtain ⟨h1, h2, h3, h4⟩ := h
  refine ⟨?_, ?_, ?_, ?_⟩ <;>
    simpa only [Db.machines, CreatesOk, hb, hl, hu, hd] using by assumption

/-! ## The history -/

theorem snapAt_append {base : Db} {wal : List (WalHistory.CommitId × Db)}
    {x : WalHistory.CommitId × Db} {n : Nat} (h : n ≤ wal.length) :
    snapAt base (wal ++ [x]) n = snapAt base wal n := by
  cases n with
  | zero => rfl
  | succ n => simp [snapAt, List.getElem?_append_left (show n < wal.length by omega)]

theorem snapAt_last {base : Db} {wal : List (WalHistory.CommitId × Db)}
    {x : WalHistory.CommitId × Db} : snapAt base (wal ++ [x]) (wal.length + 1) = x.2 := by
  simp [snapAt]

theorem snapAt_take {base : Db} {wal : List (WalHistory.CommitId × Db)} {n k : Nat} (h : n ≤ k) :
    snapAt base (wal.take k) n = snapAt base wal n := by
  cases n with
  | zero => rfl
  | succ n => simp [snapAt, List.getElem?_take_of_lt (show n < k by omega)]

@[simp] theorem db_commit (s : SystemState) (eff : Effect) (acked : Bool) :
    (commit s eff acked).db = eff.db := by
  simp only [SystemState.db, commit, List.length_append, List.length_cons, List.length_nil]
  exact snapAt_last

@[simp] theorem db_commit_running (s : SystemState) (eff : Effect) (acked running : Bool) :
    SystemState.db { commit s eff acked with running := running } = eff.db :=
  db_commit s eff acked

private theorem retains_live {s : SystemState}
    (h : ∀ ack ∈ s.acks, WalHistory.CommitAt s.history ack.index ack.commit) :
    Retains s s.wal.length := by
  refine ⟨Nat.le_refl _, fun ack hack _ => ?_⟩
  have hc := h ack hack
  have := (List.getElem?_eq_some_iff.mp hc).1
  simpa [SystemState.history] using this

theorem StateWf.live {s : SystemState} (hwf : StateWf s) : SnapOk s.env s.db :=
  hwf.snaps _ (retains_live hwf.acksRecord)

/-! ## One store as the world moves on -/

/-- The world moved so that no store's invariant is hurt: what the provider charged, the unmetered
and unposted counters grew by at least as much, seconds with a rate and seconds without only grew, those past
an instant no faster than all of them, and the no-rate seconds before an instant only where no priced
second lay past it; an ordered resource kept its rate, its currency and its start,
nothing stopped came back or ran on, and no ended account or spent id returned. -/
structure EnvMono (e e' : Env) : Prop where
  now        : e.now ≤ e'.now
  charged    : ∀ key, (e'.res key).billedSecs + (e.res key).runUnmetered +
      (e.res key).outageUnmetered ≤
    (e.res key).billedSecs + (e'.res key).runUnmetered + (e'.res key).outageUnmetered
  fees       : ∀ key, (e'.res key).feesCharged + (e.res key).feesUnposted ≤
    (e.res key).feesCharged + (e'.res key).feesUnposted
  kept       : ∀ key, (e.res key).status ≠ .absent → (e'.res key).status ≠ .absent ∧
    (e'.res key).rate = (e.res key).rate ∧ (e'.res key).startedAt = (e.res key).startedAt ∧
    (e'.res key).currency = (e.res key).currency
  rated      : ∀ key, (e.res key).unratedSecs ≤ (e'.res key).unratedSecs ∧
    (e.res key).billedSecs + (e'.res key).unratedSecs ≤
      (e'.res key).billedSecs + (e.res key).unratedSecs
  stopped    : ∀ key, (e.res key).status = .stopped → (e'.res key).status = .stopped ∧
    (e'.res key).unratedSecs = (e.res key).unratedSecs ∧
    (e'.res key).billedSecs = (e.res key).billedSecs ∧
    (e'.res key).spans = (e.res key).spans
  terminated : ∀ acc, acc ∈ e.terminated → acc ∈ e'.terminated
  issued     : ∀ o, o ∈ e.issued → o ∈ e'.issued
  passed     : ∀ key d, secsPast d true (e'.res key).spans + (e.res key).billedSecs +
      (e'.res key).unratedSecs ≤
    secsPast d true (e.res key).spans + (e'.res key).billedSecs + (e.res key).unratedSecs ∧
    ((e'.res key).unratedSecs + secsPast d false (e.res key).spans ≤
      (e.res key).unratedSecs + secsPast d false (e'.res key).spans ∨
      secsPast d true (e.res key).spans = 0)

private theorem EnvMono.of_res {e e' : Env} (hn : e.now ≤ e'.now)
    (hr : ∀ key, e'.res key = e.res key)
    (ht : ∀ acc, acc ∈ e.terminated → acc ∈ e'.terminated)
    (hi : ∀ o, o ∈ e.issued → o ∈ e'.issued) : EnvMono e e' :=
  ⟨hn, fun key => by rw [hr key]; omega, fun key => by rw [hr key]; omega,
    fun key h => by rw [hr key]; exact ⟨h, rfl, rfl, rfl⟩, fun key => by rw [hr key]; omega,
    fun key h => by rw [hr key]; exact ⟨h, rfl, rfl, rfl⟩, ht, hi,
    fun key d => by rw [hr key]; exact ⟨Nat.le_refl _, .inl (Nat.le_refl _)⟩⟩

private theorem late_eq {res res' : Resource} (h : res'.spans = res.spans) {ends : Option Nat}
    {rated : Bool} : res'.late current ends rated = res.late current ends rated := by
  simp only [Resource.late, h]

private theorem chargeable_eq (mr : MachineRecord) (res : Resource) :
    mr.chargeable current res =
      min (res.billedSecs - res.unratedSecs - res.late current mr.endsAt true - mr.meteredSecs)
        (mr.billableFrom + (res.billedSecs - res.late current mr.endsAt true -
          res.late current mr.endsAt false) - (mr.billableFrom + mr.meteredSecs + mr.absorbedSecs)) :=
  rfl

private theorem chargeable_le_priced (mr : MachineRecord) (res : Resource) :
    mr.chargeable current res ≤
      res.billedSecs - res.unratedSecs - res.late current mr.endsAt true - mr.meteredSecs :=
  Nat.min_le_left _ _

private theorem chargeable_congr {mr : MachineRecord} {res res' : Resource}
    (hb : res'.billedSecs = res.billedSecs) (hu : res'.unratedSecs = res.unratedSecs)
    (hs : res'.spans = res.spans) : mr.chargeable current res' = mr.chargeable current res := by
  rw [chargeable_eq, chargeable_eq, late_eq hs, late_eq hs, hb, hu]

/-- An earlier date leaves no more to charge. -/
private theorem chargeable_anti {mr : MachineRecord} {res : Resource} {ends : Option Nat}
    (ht : res.late current mr.endsAt true ≤ res.late current ends true)
    (hf : res.late current mr.endsAt false ≤ res.late current ends false) :
    ({ mr with endsAt := ends } : MachineRecord).chargeable current res ≤
      mr.chargeable current res := by
  rw [chargeable_eq, chargeable_eq]
  dsimp only
  omega

/-- What an increment of `dt` seconds leaves to charge. -/
private theorem chargeable_after {mr mr' : MachineRecord} {res : Resource} {dt : Nat}
    (hfrom : mr'.billableFrom = mr.billableFrom) (hends : mr'.endsAt = mr.endsAt)
    (hmet : mr'.meteredSecs = mr.meteredSecs + dt) (habs : mr.absorbedSecs ≤ mr'.absorbedSecs) :
    mr'.chargeable current res ≤ mr.chargeable current res - dt := by
  rw [chargeable_eq, chargeable_eq, hfrom, hends, hmet]
  omega

private theorem secsPast_anti {d d' : Nat} (h : d ≤ d') (rated : Bool) (l : List Span) :
    secsPast d' rated l ≤ secsPast d rated l := by
  induction l with
  | nil => exact Nat.le_refl _
  | cons p ps ih => simp only [secsPast]; split <;> omega

/-- An increment that books every no-rate second up to the boundary keeps the row behind any instant. -/
private theorem clipped_step {res : Resource} {metered absorbed dt out : Nat} {ends : Option Nat}
    (h : ∀ d, Clipped res metered absorbed d)
    (hdt : dt ≤ res.billedSecs - res.unratedSecs - res.late current ends true - metered)
    (hout : out = res.unratedSecs - res.late current ends false - absorbed) (d : Nat) :
    Clipped res (metered + dt) (absorbed + out) d := by
  have hd := h d
  unfold Clipped at hd ⊢
  cases ends with
  | none =>
    rw [show res.late current none false = 0 from rfl] at hout
    omega
  | some e =>
    rw [show res.late current (some e) true = secsPast e true res.spans from rfl] at hdt
    rw [show res.late current (some e) false = secsPast e false res.spans from rfl] at hout
    rcases Nat.le_total d e with hde | hde
    · have := secsPast_anti hde false res.spans
      omega
    · have := secsPast_anti hde true res.spans
      omega

private theorem EnvMono.refl (e : Env) : EnvMono e e :=
  .of_res (Nat.le_refl _) (fun _ => rfl) (fun _ h => h) (fun _ h => h)

private theorem SnapOk.mono {e e' : Env} {db : Db} (h : SnapOk e db) (he : EnvMono e e') :
    SnapOk e' db where
  books := h.books
  noDupMachines := h.noDupMachines
  uniqueKey := h.uniqueKey
  row := fun m mr hm => by
    obtain ⟨h1, h2, h3, h4⟩ := h.row m mr hm
    obtain ⟨k1, k2, k3, k4⟩ := he.kept _ h1
    exact ⟨k1, h2.trans k2.symm, h3.trans k3.symm, h4.trans k4.symm⟩
  meter := h.meter
  gap := fun m mr hm => by have := h.gap m mr hm; have := he.charged mr.key; omega
  gapNoRow := fun key hk => by have := h.gapNoRow key hk; have := he.charged key; omega
  split := fun m mr hm => by have := h.split m mr hm; have := he.rated mr.key; omega
  clipped := fun m mr hm d => by
    have h1 := h.clipped m mr hm d
    have h2 := h.split m mr hm
    have h3 := he.passed mr.key d
    unfold Clipped at h1 ⊢
    omega
  fees := fun key => by have := h.fees key; have := he.fees key; omega
  unpaid := h.unpaid
  uncarried := fun key hk => (h.uncarried key hk).imp_right (fun ⟨h1, h2, h3⟩ => by
    obtain ⟨h4, h5, _⟩ := he.stopped _ h1
    exact ⟨h4, h2.trans h5.symm, h3⟩)
  gone := fun m mr hm hg => by
    obtain ⟨h1, h2, h3⟩ := h.gone m mr hm hg
    obtain ⟨h4, h5, h6, h7⟩ := he.stopped _ h1
    exact ⟨h4, by rw [late_eq h7, h5]; exact h2, (chargeable_congr h6 h5 h7).trans h3⟩
  terminated := fun acc ha => he.terminated acc (h.terminated acc ha)
  orders := fun p hp => he.issued _ (h.orders p hp)
  runway := h.runway.mono he.now

private theorem SnapOk.rate {e : Env} {db : Db} (h : SnapOk e db) (m : MachineId)
    (mr : MachineRecord) (hm : db.machines m = some mr) : 0 ≤ mr.providerRate :=
  (h.meter m mr hm).1

/-- A store that differs in none of what `SnapOk` reads, except books that posted more fees. -/
private theorem SnapOk.frame {e : Env} {db db' : Db} {key : ResourceKey} {f : Int}
    (h : SnapOk e db) (hp : Posted db.books db'.books key 0 f) (hf : 0 ≤ f)
    (hk : Unrecorded db key → db'.books.customerDebited key = 0)
    (hm : db'.machineList = db.machineList) (ho : db'.orders = db.orders)
    (hs : ∀ acc, db'.status acc = .terminated → db.status acc = .terminated)
    (hrun : RunwayOk e.now db')
    (hu : ∀ key, (e.res key).status = .stopped → db'.Awaits key → db.Awaits key := by
      exact fun _ _ h => h) : SnapOk e db' where
  runway := hrun
  books := hp.wf
  noDupMachines := hm ▸ h.noDupMachines
  uniqueKey := by simpa only [Db.machines, hm] using h.uniqueKey
  row := by simpa only [Db.machines, hm] using h.row
  meter := by
    have : ∀ k, db'.books.usageComputed k = db.books.usageComputed k := fun k => by
      rw [hp.usage]; split <;> omega
    simpa only [Db.machines, hm, this] using h.meter
  gap := by simpa only [Db.machines, hm] using h.gap
  split := by simpa only [Db.machines, hm, hp.outages] using h.split
  clipped := by simpa only [Db.machines, hm] using h.clipped
  gapNoRow := by simpa only [Unrecorded, Db.machines, hm] using h.gapNoRow
  uncarried := fun k hk' => by
    rw [hp.outages]
    exact (h.uncarried k (by simpa only [Unrecorded, Db.machines, hm] using hk')).imp_right
      (fun ⟨h1, h2, h3⟩ => ⟨h1, h2, fun ha => h3 (hu k h1 ha)⟩)
  fees := fun k => by have := h.fees k; rw [hp.fees]; split <;> omega
  unpaid := fun k hu => by
    have hu' : Unrecorded db k := by simpa only [Unrecorded, Db.machines, hm] using hu
    by_cases he : k = key
    · subst he; exact hk hu'
    · rw [hp.paid k he]; exact h.unpaid k hu'
  gone := by simpa only [Db.machines, hm] using h.gone
  terminated := fun acc ha => h.terminated acc (hs acc ha)
  orders := ho ▸ h.orders

/-- The same with no posting at all. -/
private theorem SnapOk.frame₀ {e : Env} {db db' : Db} (h : SnapOk e db) (hb : BooksWf db'.books)
    (hp : db'.books.record = db.books.record) (hm : db'.machineList = db.machineList)
    (ho : db'.orders = db.orders)
    (hs : ∀ acc, db'.status acc = .terminated → db.status acc = .terminated)
    (hrun : RunwayOk e.now db')
    (hu : ∀ key, (e.res key).status = .stopped → db'.Awaits key → db.Awaits key := by
      exact fun _ _ h => h) : SnapOk e db' :=
  h.frame (key := (⟨0⟩, ⟨0⟩)) (.of_same hb hp _) (Int.le_refl 0)
    (fun hu => by
      simpa only [Books.customerDebited, (Books.record_eq hp).1] using h.unpaid _ hu) hm ho hs hrun hu

theorem res_setRes (e : Env) (key key' : ResourceKey) (r : Resource) :
    (e.setRes key r).res key' = if key' = key then r else e.res key' := by
  simp only [Env.res, Env.setRes]
  by_cases h : key' = key
  · subst h; simp [assocGet_set_self]
  · simp [h, assocGet_set_other _ _ _ _ h]

/-- The counters of one resource are rewritten so that they still cover what this store has not
posted; nothing else about it changes. -/
private theorem SnapOk.recount {e e' : Env} {db : Db} {key : ResourceKey} {r : Resource}
    (h : SnapOk e db) (hr : ∀ k, e'.res k = if k = key then r else e.res k)
    (ht : e'.terminated = e.terminated) (hi : e'.issued = e.issued) (hnow : e'.now = e.now)
    (hsame : r.status = (e.res key).status ∧ r.rate = (e.res key).rate ∧
      r.startedAt = (e.res key).startedAt ∧ r.currency = (e.res key).currency ∧
      r.billedSecs = (e.res key).billedSecs ∧ r.unratedSecs = (e.res key).unratedSecs ∧
      r.spans = (e.res key).spans)
    (hgap : ∀ m mr, db.machines m = some mr → mr.key = key →
      r.billedSecs ≤ mr.meteredSecs + mr.absorbedSecs + r.runUnmetered + r.outageUnmetered)
    (hno : Unrecorded db key → r.billedSecs ≤ r.runUnmetered + r.outageUnmetered)
    (hfee : (r.feesCharged : Int) ≤ db.books.feeComputed key + r.feesUnposted) : SnapOk e' db where
  books := h.books
  noDupMachines := h.noDupMachines
  uniqueKey := h.uniqueKey
  row := fun m mr hm => by
    have := h.row m mr hm
    rw [hr]; split
    · rename_i he; rw [he] at this; rw [hsame.1, hsame.2.1, hsame.2.2.1, hsame.2.2.2.1]; exact this
    · exact this
  meter := h.meter
  gap := fun m mr hm => by
    rw [hr]; split
    · rename_i he; exact hgap m mr hm he
    · exact h.gap m mr hm
  gapNoRow := fun k hk => by
    rw [hr]; split
    · rename_i he; exact hno (he ▸ hk)
    · exact h.gapNoRow k hk
  split := fun m mr hm => by
    have := h.split m mr hm
    rw [hr]; split
    · rename_i he; rw [he] at this ⊢; rw [hsame.2.2.2.2.1, hsame.2.2.2.2.2.1]; exact this
    · exact this
  clipped := fun m mr hm d => by
    have := h.clipped m mr hm d
    rw [hr]; split
    · rename_i he; rw [he] at this
      unfold Clipped at this ⊢
      rw [hsame.2.2.2.2.1, hsame.2.2.2.2.2.1, hsame.2.2.2.2.2.2]; exact this
    · exact this
  uncarried := fun k hk => (h.uncarried k hk).imp_right (fun ⟨h1, h2, h3⟩ => by
    rw [hr]; split
    · rename_i he; subst he; exact ⟨hsame.1.trans h1, h2.trans hsame.2.2.2.2.2.1.symm, h3⟩
    · exact ⟨h1, h2, h3⟩)
  fees := fun k => by
    rw [hr]; split
    · rename_i he; rw [he]; exact hfee
    · exact h.fees k
  unpaid := h.unpaid
  gone := fun m mr hm hg => by
    have := h.gone m mr hm hg
    rw [hr]; split
    · rename_i he; rw [he] at this
      exact ⟨hsame.1.trans this.1, by
        rw [late_eq hsame.2.2.2.2.2.2, hsame.2.2.2.2.2.1]; exact this.2.1,
        (chargeable_congr hsame.2.2.2.2.1 hsame.2.2.2.2.2.1 hsame.2.2.2.2.2.2).trans this.2.2⟩
    · exact this
  terminated := fun acc ha => ht ▸ h.terminated acc ha
  orders := fun p hp => hi ▸ h.orders p hp
  runway := hnow ▸ h.runway

/-- Replacing one row by another for the same resource. -/
private theorem machines_set {db db' : Db} {m : MachineId} {mr' : MachineRecord}
    (hl : db'.machineList = assocSet db.machineList m mr') (m' : MachineId) :
    db'.machines m' = if m' = m then some mr' else db.machines m' := by
  simp only [Db.machines, hl]
  by_cases h : m' = m
  · subst h; simp [assocGet_set_self]
  · simp [h, assocGet_set_other _ _ _ _ h]

/-- One row is written, new or replaced; every other row keeps its commitment. -/
private theorem RunwayOk.put {now : Nat} {db db' : Db} {m : MachineId} {mr' : MachineRecord}
    (h : RunwayOk now db) (hrate : ∀ m mr, db.machines m = some mr → 0 ≤ mr.providerRate)
    (hl : db'.machineList = assocSet db.machineList m mr')
    (hb : ∀ m₁ r₁, m₁ ≠ m → db.machines m₁ = some r₁ → RowBooks db.books db'.books m₁ r₁)
    (hmark : mr'.mark ≤ now)
    (hback : mr'.gone = false → now < mr'.runwayUntil → Funding db'.books m mr')
    (hspent : mr'.fencedBy ≠ none → mr'.secondsBought (db'.books.usable m mr') = 0)
    (hc : CreatesOk db') : RunwayOk now db' := by
  refine ⟨fun m₁ r₁ hm => ?_, fun m₁ r₁ hm hg hd => ?_, fun m₁ r₁ hm hf => ?_, hc⟩ <;>
    rw [machines_set hl] at hm <;> split at hm
  · cases hm; exact hmark
  · exact h.marked m₁ r₁ hm
  · rename_i he; cases hm; subst he; exact hback hg hd
  · rename_i he; exact (hb m₁ r₁ he hm).1 hg (h.backed m₁ r₁ hm hg hd)
  · rename_i he; cases hm; subst he; exact hspent hf
  · rename_i he
    have := secondsBought_mono (hrate m₁ r₁ hm) (hb m₁ r₁ he hm).2
    have := h.spent m₁ r₁ hm hf
    omega

private theorem unrecorded_of_set {db db' : Db} {m : MachineId} {mr mr' : MachineRecord}
    (hm : db.machines m = some mr) (hkey : mr'.key = mr.key)
    (hl : db'.machineList = assocSet db.machineList m mr') {key : ResourceKey}
    (hk : Unrecorded db' key) : Unrecorded db key := by
  intro m' r hr heq
  by_cases e' : m' = m
  · subst e'
    rw [hm] at hr; cases hr
    exact hk m' mr' (by rw [machines_set hl]; simp) (hkey.trans heq)
  · exact hk m' r (by rw [machines_set hl]; simp [e', hr]) heq

private theorem SnapOk.setRow {e : Env} {db db' : Db} {m : MachineId} {mr mr' : MachineRecord}
    (h : SnapOk e db) (hm : db.machines m = some mr) (hkey : mr'.key = mr.key)
    (hsame : mr'.providerRate = mr.providerRate ∧ mr'.billableFrom = mr.billableFrom ∧
      mr'.currency = mr.currency)
    (hl : db'.machineList = assocSet db.machineList m mr') {u : Int} {b₀ : Books}
    (hb : Posted db.books b₀ mr.key u 0) (hw : BooksWf db'.books)
    (hps : db'.books.postings = b₀.postings)
    (hout : ∀ k, db'.books.outageSecs k = db.books.outageSecs k +
      if k = mr.key then mr'.absorbedSecs - mr.absorbedSecs else 0)
    (habs : mr.absorbedSecs ≤ mr'.absorbedSecs)
    (hsplit : mr'.meteredSecs + (e.res mr.key).unratedSecs ≤ (e.res mr.key).billedSecs ∧
      mr'.absorbedSecs ≤ (e.res mr.key).unratedSecs)
    (hclip : ∀ d, Clipped (e.res mr.key) mr'.meteredSecs mr'.absorbedSecs d)
    (hrow : 0 ≤ mr'.providerRate ∧ 0 ≤ mr'.roundingCredit ∧ mr'.roundingCredit < 1 ∧
      mr'.providerRate * (mr'.meteredSecs : Rat) + mr'.roundingCredit ≤
        (b₀.usageComputed mr.key : Rat) + 1)
    (hmet : mr.meteredSecs ≤ mr'.meteredSecs)
    (hgone : mr'.gone = true → (e.res mr.key).status = .stopped ∧
      (e.res mr.key).unratedSecs ≤ mr'.absorbedSecs + (e.res mr.key).late current mr'.endsAt false ∧
      mr'.chargeable current (e.res mr.key) = 0)
    (hs : db'.statusList = db.statusList) (ho : db'.orders = db.orders)
    (hrun : RunwayOk e.now db') (hu : db'.unresolved = db.unresolved := by rfl) :
    SnapOk e db' where
  runway := hrun
  books := hw
  noDupMachines := hl ▸ noDupKeys_set _ _ _ h.noDupMachines
  uniqueKey := by
    intro m₁ m₂ r₁ r₂ h₁ h₂ hk
    rw [machines_set hl] at h₁ h₂
    by_cases e₁ : m₁ = m <;> by_cases e₂ : m₂ = m <;> simp only [e₁, e₂, ite_true, ite_false] at h₁ h₂
    · exact e₁.trans e₂.symm
    · cases h₁
      exact e₁.trans (h.uniqueKey m m₂ mr r₂ hm h₂ (hkey ▸ hk))
    · cases h₂
      exact (h.uniqueKey m₁ m r₁ mr h₁ hm (hk.trans hkey)).trans e₂.symm
    · exact h.uniqueKey m₁ m₂ r₁ r₂ h₁ h₂ hk
  row := by
    intro m' r hr
    rw [machines_set hl] at hr
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr
      subst hr; rw [hkey, hsame.1, hsame.2.1, hsame.2.2]; exact h.row m mr hm
    · simp only [e', ite_false] at hr
      exact h.row m' r hr
  meter := by
    have husage : ∀ k, db'.books.usageComputed k = b₀.usageComputed k := fun k => by
      simp only [Books.usageComputed, hps]
    intro m' r hr
    rw [machines_set hl] at hr
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr
      subst hr; rw [hkey, husage]; exact hrow
    · simp only [e', ite_false] at hr
      rw [husage, hb.usage, if_neg (fun hk => e' (h.uniqueKey m' m r mr hr hm hk)), Int.add_zero]
      exact h.meter m' r hr
  gap := by
    intro m' r hr
    rw [machines_set hl] at hr
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr
      subst hr; rw [hkey]; have := h.gap m mr hm; omega
    · simp only [e', ite_false] at hr
      exact h.gap m' r hr
  split := by
    intro m' r hr
    rw [machines_set hl] at hr
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr
      subst hr; rw [hkey, hout, if_pos rfl]
      have := h.split m mr hm
      exact ⟨hsplit.1, hsplit.2, by omega⟩
    · simp only [e', ite_false] at hr
      rw [hout, if_neg (fun hk => e' (h.uniqueKey m' m r mr hr hm hk)), Nat.add_zero]
      exact h.split m' r hr
  clipped := by
    intro m' r hr
    rw [machines_set hl] at hr
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr
      subst hr; rw [hkey]; exact hclip
    · simp only [e', ite_false] at hr
      exact h.clipped m' r hr
  gapNoRow := fun key hk => h.gapNoRow key (unrecorded_of_set hm hkey hl hk)
  uncarried := fun key hk => by
    have hk' := unrecorded_of_set hm hkey hl hk
    rw [hout, if_neg (fun he => hk' m mr hm he.symm)]
    simpa only [Db.Awaits, hu] using h.uncarried key hk'
  fees := fun k => by
    have := h.fees k
    have hf : db'.books.feeComputed k = b₀.feeComputed k := by simp only [Books.feeComputed, hps]
    rw [hf, hb.fees]; split <;> omega
  unpaid := fun key hk => by
    have hk' := unrecorded_of_set hm hkey hl hk
    have hf : db'.books.customerDebited key = b₀.customerDebited key := by
      simp only [Books.customerDebited, hps]
    rw [hf, hb.paid key (fun he => hk' m mr hm he.symm)]; exact h.unpaid key hk'
  gone := by
    intro m' r hr hg
    rw [machines_set hl] at hr
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr
      subst hr; rw [hkey]; exact hgone hg
    · simp only [e', ite_false] at hr
      exact h.gone m' r hr hg
  terminated := by
    intro acc ha
    exact h.terminated acc (by simpa only [Db.status, hs] using ha)
  orders := ho ▸ h.orders

private theorem noRowFor_iff {db : Db} {key : ResourceKey} (h : noRowFor db key = true)
    {m : MachineId} {mr : MachineRecord} (hm : db.machines m = some mr) : mr.key ≠ key := by
  simp only [noRowFor, List.all_eq_true, decide_eq_true_eq] at h
  exact h (m, mr) (assocGet_mem hm)

private theorem unrecorded_of_add {db db' : Db} {m : MachineId} {mr : MachineRecord}
    (hm : db.machines m = none) (hl : db'.machineList = assocSet db.machineList m mr)
    {key : ResourceKey} (hk : Unrecorded db' key) : Unrecorded db key := fun m' r hr => by
  have hne : m' ≠ m := by intro e'; subst e'; rw [hm] at hr; cases hr
  exact hk m' r (by rw [machines_set hl]; simp [hne, hr])

/-- A new row for a resource that had none. -/
private theorem SnapOk.addRow {e : Env} {db db' : Db} {m : MachineId} {mr : MachineRecord}
    (h : SnapOk e db) (hm : db.machines m = none) (hno : noRowFor db mr.key = true)
    (hl : db'.machineList = assocSet db.machineList m mr) {f : Int} (hf : 0 ≤ f)
    (hb : Posted db.books db'.books mr.key 0 f) (ho : db'.orders = db.orders)
    (hrow : (e.res mr.key).status ≠ .absent ∧ mr.providerRate = (e.res mr.key).rate ∧
      mr.billableFrom = (e.res mr.key).startedAt ∧ mr.currency = (e.res mr.key).currency)
    (hur : (e.res mr.key).unratedSecs ≤ (e.res mr.key).billedSecs)
    (hpast : ∀ d, secsPast d true (e.res mr.key).spans + (e.res mr.key).unratedSecs ≤
      (e.res mr.key).billedSecs)
    (hs : db'.statusList = db.statusList) (hz : mr.meteredSecs = 0 ∧ mr.absorbedSecs = 0) (hg : mr.gone = false)
    (hr : 0 ≤ mr.providerRate ∧ 0 ≤ mr.roundingCredit ∧ mr.roundingCredit < 1)
    (hrun : RunwayOk e.now db') (h0 : db.books.outageSecs mr.key = 0)
    (hu : ∀ r ∈ db'.unresolved, r ∈ db.unresolved) : SnapOk e db' where
  runway := hrun
  books := hb.wf
  noDupMachines := hl ▸ noDupKeys_set _ _ _ h.noDupMachines
  uniqueKey := by
    intro m₁ m₂ r₁ r₂ h₁ h₂ hk
    rw [machines_set hl] at h₁ h₂
    by_cases e₁ : m₁ = m <;> by_cases e₂ : m₂ = m <;> simp only [e₁, e₂, ite_true, ite_false] at h₁ h₂
    · exact e₁.trans e₂.symm
    · cases h₁; exact absurd hk.symm (noRowFor_iff hno h₂)
    · cases h₂; exact absurd hk (noRowFor_iff hno h₁)
    · exact h.uniqueKey m₁ m₂ r₁ r₂ h₁ h₂ hk
  row := by
    intro m' r hr'
    rw [machines_set hl] at hr'
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr'
      subst hr'; exact hrow
    · simp only [e', ite_false] at hr'
      exact h.row m' r hr'
  meter := by
    intro m' r hr'
    rw [machines_set hl] at hr'
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr'
      subst hr'
      refine ⟨hr.1, hr.2.1, hr.2.2, ?_⟩
      have hu := rat_intCast_nonneg (usageComputed_nonneg hb.wf mr.key)
      have h0 : ((0 : Nat) : Rat) = 0 := rfl
      have := hr.2.2
      rw [hz.1, h0]
      grind
    · simp only [e', ite_false] at hr'
      rw [hb.usage]; split <;> (rw [Int.add_zero]; exact h.meter m' r hr')
  gap := by
    intro m' r hr'
    rw [machines_set hl] at hr'
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr'
      subst hr'
      have := h.gapNoRow mr.key (fun _ _ hx => noRowFor_iff hno hx)
      omega
    · simp only [e', ite_false] at hr'
      exact h.gap m' r hr'
  split := by
    intro m' r hr'
    rw [machines_set hl] at hr'
    rw [hb.outages]
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr'
      subst hr'
      omega
    · simp only [e', ite_false] at hr'
      exact h.split m' r hr'
  clipped := by
    intro m' r hr' d
    rw [machines_set hl] at hr'
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr'
      subst hr'
      have := hpast d
      exact .inl (by omega)
    · simp only [e', ite_false] at hr'
      exact h.clipped m' r hr' d
  gapNoRow := fun key hk => h.gapNoRow key (unrecorded_of_add hm hl hk)
  uncarried := fun key hk => by
    rw [hb.outages]
    exact (h.uncarried key (unrecorded_of_add hm hl hk)).imp_right
      (fun ⟨h1, h2, h3⟩ => ⟨h1, h2, fun ⟨r, hr, he⟩ => h3 ⟨r, hu r hr, he⟩⟩)
  fees := fun k => by have := h.fees k; rw [hb.fees]; split <;> omega
  unpaid := by
    intro key hk
    have hne : key ≠ mr.key := fun he => hk m mr (by rw [machines_set hl]; simp) he.symm
    rw [hb.paid key hne]
    exact h.unpaid key (unrecorded_of_add hm hl hk)
  gone := by
    intro m' r hr' hg'
    rw [machines_set hl] at hr'
    by_cases e' : m' = m
    · simp only [e', ite_true, Option.some.injEq] at hr'
      subst hr'; rw [hg] at hg'; cases hg'
    · simp only [e', ite_false] at hr'
      exact h.gone m' r hr' hg'
  terminated := by
    intro acc ha
    exact h.terminated acc (by simpa only [Db.status, hs] using ha)
  orders := ho ▸ h.orders

/-! ## Commits -/

/-- What an effect owes the invariant. `old` covers the prefixes an unacknowledged commit leaves
promotable; an acknowledged one leaves only its own. -/
structure EffectOk (s : SystemState) (eff : Effect) (acked : Bool) : Prop where
  snap       : SnapOk eff.env eff.db
  old        : acked = false → EnvMono s.env eff.env
  world      : EnvOk eff.env
  rows       : Keeps s.db eff.db
  sends      : eff.env.cancelsSent = s.env.cancelsSent
  covered    : ∀ key, (eff.env.res key).status = .billing →
    Covered eff.db key ∨ IncidentAlarmActive eff.db
  passed     : ∀ inc, eff.db.incident = some inc → inc.closedAt = none →
    ∀ key, key.1 ∈ inc.secondPass → (eff.env.res key).status = .billing → Covered eff.db key

/-- The part of an effect that concerns what is with the provider: cancellations, orders that may
still land, recorded lookups, and what each needs of the store. -/
structure SentOk (s : SystemState) (eff : Effect) (acked : Bool) : Prop where
  calls  : CallsOk eff.env
  facts  : FactsOk eff.env
  parked : ParkedOk eff.env eff.db
  old    : acked = false → ∀ db, ParkedOk s.env db → ParkedOk eff.env db
  from_  : ∀ c ∈ eff.env.calls, ∃ c₀ ∈ s.env.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine
  stands : ∀ c ∈ eff.env.calls, Stands eff.db c.episode c.machine

private theorem Keeps.refl (db : Db) : Keeps db db :=
  ⟨fun _ mr h => ⟨mr, h, rfl⟩, fun _ _ h => h, fun _ h => h, fun _ h => h⟩

private theorem Resolved.keep {db db' : Db} (hd : db'.dispatched = db.dispatched)
    (hu : ∀ r ∈ db'.unresolved, r ∈ db.unresolved) (o : OperationId) (h : Resolved db o) :
    Resolved db' o := ⟨hd ▸ h.1, fun r hr => h.2 r (hu r hr)⟩

/-- Neither rows nor episodes moved. -/
private theorem Keeps.same {db db' : Db} (h : db'.machineList = db.machineList)
    (he : db'.episodeList = db.episodeList) (hr : ∀ o, Resolved db o → Resolved db' o) :
    Keeps db db' :=
  ⟨fun _ mr hm => ⟨mr, by simpa only [Db.machines, h] using hm, rfl⟩,
    fun _ _ hh => by simpa only [Held, Db.machines, h, he] using hh, hr,
    fun _ hh => by simpa only [Shut, he] using hh⟩

private theorem Keeps.trans {a b c : Db} (h₁ : Keeps a b) (h₂ : Keeps b c) : Keeps a c :=
  ⟨fun m mr hm => by
    obtain ⟨r₁, k₁, e₁⟩ := h₁.rows m mr hm
    obtain ⟨r₂, k₂, e₂⟩ := h₂.rows m r₁ k₁
    exact ⟨r₂, k₂, e₂.trans e₁⟩,
    fun e m h => h₂.held e m (h₁.held e m h), fun o h => h₂.resolved o (h₁.resolved o h),
    fun e h => h₂.shut e (h₁.shut e h)⟩

/-- One row was replaced; what became of the cancellations is the caller's to say. -/
private theorem Keeps.setWith {db db' : Db} {m : MachineId} {mr mr' : MachineRecord}
    (hm : db.machines m = some mr) (hkey : mr'.key = mr.key)
    (hl : db'.machineList = assocSet db.machineList m mr')
    (hh : ∀ eid m, Held db eid m → Held db' eid m) (hr : ∀ o, Resolved db o → Resolved db' o)
    (hsh : ∀ eid, Shut db eid → Shut db' eid) : Keeps db db' := by
  refine ⟨fun m' r hr => ?_, hh, hr, hsh⟩
  by_cases e' : m' = m
  · subst e'
    rw [hm] at hr; cases hr
    exact ⟨mr', by rw [machines_set hl]; simp, hkey⟩
  · exact ⟨r, by rw [machines_set hl]; simp [e', hr], rfl⟩

/-- One row was replaced with its fence as it was. -/
private theorem Keeps.set {db db' : Db} {m : MachineId} {mr mr' : MachineRecord}
    (hm : db.machines m = some mr) (hkey : mr'.key = mr.key) (hf : mr'.fencedBy = mr.fencedBy)
    (hl : db'.machineList = assocSet db.machineList m mr') (he : db'.episodeList = db.episodeList)
    (hr : ∀ o, Resolved db o → Resolved db' o) : Keeps db db' := by
  refine .setWith hm hkey hl (fun eid m' ⟨ep, h1, h2, h3⟩ => ⟨ep, he ▸ h1, h2, ?_⟩) hr
    (fun _ h => by simpa only [Shut, he] using h)
  refine h3.imp_right (fun ⟨ho, r, hr, hfr⟩ => ⟨ho, ?_⟩)
  by_cases e' : m' = m
  · subst e'
    rw [hm] at hr; cases hr
    exact ⟨mr', by rw [machines_set hl]; simp, hf.trans hfr⟩
  · exact ⟨r, by rw [machines_set hl]; simp [e', hr], hfr⟩

/-- A row was added, and perhaps an episode under an unused id. -/
private theorem Keeps.add {db db' : Db} {m : MachineId} {mr : MachineRecord}
    (hm : db.machines m = none) (hl : db'.machineList = assocSet db.machineList m mr)
    (he : ∀ eid ep, assocGet db.episodeList eid = some ep →
      assocGet db'.episodeList eid = some ep)
    (hr : ∀ o, Resolved db o → Resolved db' o) : Keeps db db' := by
  have hrow : ∀ m' r, db.machines m' = some r → db'.machines m' = some r := fun m' r hr => by
    have hne : m' ≠ m := by intro e'; subst e'; rw [hm] at hr; cases hr
    rw [machines_set hl]; simp [hne, hr]
  exact ⟨fun m' r hr => ⟨r, hrow m' r hr, rfl⟩, fun eid m' ⟨ep, h1, h2, h3⟩ =>
    ⟨ep, he eid ep h1, h2, h3.imp_right (fun ⟨ho, r, hr, hfr⟩ => ⟨ho, r, hrow m' r hr, hfr⟩)⟩, hr,
    fun eid ⟨ep, r, h1, h2⟩ => ⟨ep, r, he eid ep h1, h2⟩⟩

private theorem commit_wf {s : SystemState} {eff : Effect} {acked : Bool} {running : Bool}
    (hold : acked = false → ∀ n, Retains s n → SnapOk eff.env (snapAt s.base s.wal n))
    (hacks : ∀ ack ∈ s.acks, WalHistory.CommitAt s.history ack.index ack.commit)
    (hrows : ∀ i j, i ≤ j → j ≤ s.wal.length →
      Keeps (snapAt s.base s.wal i) (snapAt s.base s.wal j))
    (hsent : ∀ p ∈ s.env.cancelsSent, ∀ n, Retains s n → Held (snapAt s.base s.wal n) p.1.1 p.2)
    (hpark : acked = false → ∀ n, Retains s n → ParkedOk eff.env (snapAt s.base s.wal n))
    (hstand : ∀ c ∈ eff.env.calls, ∀ n, Retains s n →
      Stands (snapAt s.base s.wal n) c.episode c.machine)
    (h : EffectOk s eff acked) (h' : SentOk s eff acked)
    (hrun : running = false → IncidentAlarmActive eff.db) :
    StateWf { commit s eff acked with running := running } := by
  have hdb : SystemState.db { commit s eff acked with running := running } = eff.db :=
    db_commit s eff acked
  refine ⟨?_, ?_, h.world, h'.calls, h'.facts, ?_, ?_, ?_, ?_, ?_, ?_, ?_⟩
  · intro n hn
    obtain ⟨hle, hret⟩ := hn
    simp only [commit, List.length_append, List.length_cons, List.length_nil] at hle hret ⊢
    by_cases hlast : n = s.wal.length + 1
    · subst hlast
      rw [snapAt_last]; exact h.snap
    · have hn' : n ≤ s.wal.length := by omega
      rw [snapAt_append hn']
      cases hack : acked with
      | true =>
        have := hret ⟨⟨s.nextToken⟩, s.wal.length, acked⟩ (by simp) hack
        dsimp only at this
        omega
      | false =>
        exact hold hack n ⟨hn', fun ack ha hr => hret ack (List.mem_append_left _ ha) hr⟩
  · intro ack ha
    simp only [commit, SystemState.history, List.map_append, List.map_cons, List.map_nil,
      List.mem_append, List.mem_singleton] at ha ⊢
    rcases ha with ha | rfl
    · have := hacks ack ha
      unfold WalHistory.CommitAt at this ⊢
      rw [List.getElem?_append_left]
      · exact this
      · exact (List.getElem?_eq_some_iff.mp this).1
    · simp [WalHistory.CommitAt]
  · intro n hn
    obtain ⟨hle, hret⟩ := hn
    simp only [commit, List.length_append, List.length_cons, List.length_nil] at hle hret ⊢
    by_cases hlast : n = s.wal.length + 1
    · subst hlast
      rw [snapAt_last]; exact h'.parked
    · have hn' : n ≤ s.wal.length := by omega
      rw [snapAt_append hn']
      cases hack : acked with
      | true =>
        have := hret ⟨⟨s.nextToken⟩, s.wal.length, acked⟩ (by simp) hack
        dsimp only at this
        omega
      | false =>
        exact hpark hack n ⟨hn', fun ack ha hr => hret ack (List.mem_append_left _ ha) hr⟩
  · intro c hc n hn
    obtain ⟨hle, hret⟩ := hn
    simp only [commit, List.length_append, List.length_cons, List.length_nil] at hle hret ⊢
    by_cases hlast : n = s.wal.length + 1
    · subst hlast
      rw [snapAt_last]; exact h'.stands c hc
    · rw [snapAt_append (by omega)]
      exact hstand c hc n ⟨by omega, fun ack ha hr => hret ack (List.mem_append_left _ ha) hr⟩
  · intro i j hij hj
    simp only [commit, List.length_append, List.length_cons, List.length_nil] at hj ⊢
    by_cases hlast : j = s.wal.length + 1
    · subst hlast
      rw [snapAt_last]
      by_cases hi : i = s.wal.length + 1
      · subst hi; rw [snapAt_last]; exact .refl _
      · rw [snapAt_append (by omega)]
        exact (hrows i s.wal.length (by omega) (Nat.le_refl _)).trans h.rows
    · rw [snapAt_append (by omega), snapAt_append (by omega)]
      exact hrows i j hij (by omega)
  · intro p hp n hn
    have hp : p ∈ s.env.cancelsSent := h.sends ▸ hp
    obtain ⟨hle, hret⟩ := hn
    simp only [commit, List.length_append, List.length_cons, List.length_nil] at hle hret ⊢
    by_cases hlast : n = s.wal.length + 1
    · subst hlast
      rw [snapAt_last]; exact h.rows.held _ _ (hsent p hp _ (retains_live hacks))
    · rw [snapAt_append (by omega)]
      exact hsent p hp n ⟨by omega, fun ack ha hr => hret ack (List.mem_append_left _ ha) hr⟩
  · rw [hdb]; exact h.covered
  · rw [hdb]; exact h.passed
  · rw [hdb]; exact hrun

/-- An effect that starts no billing, loses no record and does not close the incident. -/
private theorem EffectOk.of {s : SystemState} {eff : Effect} {acked : Bool} (hwf : StateWf s)
    (hsnap : SnapOk eff.env eff.db) (hold : acked = false → EnvMono s.env eff.env)
    (hworld : EnvOk eff.env)
    (hbill : ∀ key, (eff.env.res key).status = .billing → (s.env.res key).status = .billing)
    (hrows : Keeps s.db eff.db) (hsends : eff.env.cancelsSent = s.env.cancelsSent)
    (hcov : ∀ key, (eff.env.res key).status = .billing → Covered s.db key → Covered eff.db key)
    (halarm : IncidentAlarmActive s.db → IncidentAlarmActive eff.db)
    (hinc : ∀ inc', eff.db.incident = some inc' → inc'.closedAt = none →
      ∃ inc, s.db.incident = some inc ∧ inc.closedAt = none ∧ inc'.secondPass = inc.secondPass) :
    EffectOk s eff acked where
  snap := hsnap
  old := hold
  world := hworld
  rows := hrows
  sends := hsends
  covered := fun key hb => (hwf.covered key (hbill key hb)).imp (hcov key hb) halarm
  passed := fun inc' hi hc key hk hb => by
    obtain ⟨inc, h1, h2, h3⟩ := hinc inc' hi hc
    exact hcov key hb (hwf.passed inc h1 h2 key (h3 ▸ hk) (hbill key hb))

/-- The same with the world untouched and the incident row untouched. -/
private theorem EffectOk.store {s : SystemState} {db : Db} {acked : Bool} {d : List AccountId}
    (hwf : StateWf s) (hsnap : SnapOk s.env db) (hrows : Keeps s.db db)
    (hcov : ∀ key, (s.env.res key).status = .billing → Covered s.db key → Covered db key)
    (hinc : db.incident = s.db.incident) :
    EffectOk s { env := s.env, db := db, dispatched := d } acked :=
  .of hwf hsnap (fun _ => .refl _) hwf.world (fun _ h => h) hrows rfl hcov
    (fun h => by simpa only [IncidentAlarmActive, hinc] using h)
    (fun inc' hi hc => ⟨inc', hinc ▸ hi, hc, rfl⟩)

/-- The world changed outside every resource. -/
private theorem EnvOk.aside {e e' : Env} (h : EnvOk e) (hr : ∀ key, e'.res key = e.res key)
    (ht : e'.terminated = e.terminated) (hn : e'.now = e.now)
    (hc : ∀ acc, (e.credentialOf acc).isSome = true → (e'.credentialOf acc).isSome = true) :
    EnvOk e' where
  ended := fun key hk => by rw [hr]; exact h.ended key (ht ▸ hk)
  configured := fun key hb => hc _ (h.configured key (hr key ▸ hb))
  idle := fun key hk => by rw [hr] at hk ⊢; exact h.idle key hk
  rated := fun key hk => by rw [hr] at hk ⊢; exact h.rated key hk
  clock := fun key hk => by rw [hr] at hk ⊢; rw [hn]; exact h.clock key hk
  past := fun key hk => by rw [hr] at hk ⊢; rw [hn]; exact h.past key hk
  unrated := fun key => by rw [hr]; exact h.unrated key
  dated := fun key => by rw [hr]; exact h.dated key

/-- Accepting a credential touches nothing the invariant reads. -/
private theorem accept_eq (e : Env) (acc : AccountId) : ∃ l, e.accept acc = { e with accepted := l } := by
  unfold Env.accept
  split
  · exact ⟨e.accepted, rfl⟩
  · exact ⟨_, rfl⟩

/-- What the process holds in memory, and what is with the provider unanswered, is outside what
`EffectOk` reads. -/
private theorem EffectOk.side {s : SystemState} {eff : Effect} {acked : Bool} {e' : Env}
    (h : EffectOk s eff acked) (hr : ∀ key, e'.res key = eff.env.res key)
    (hn : e'.now = eff.env.now) (ht : e'.terminated = eff.env.terminated)
    (hi : e'.issued = eff.env.issued) (hc : e'.credentials = eff.env.credentials)
    (hs : e'.cancelsSent = eff.env.cancelsSent) : EffectOk s { eff with env := e' } acked :=
  have hm : EnvMono eff.env e' := .of_res (by omega) hr (fun _ h => ht ▸ h) (fun _ h => hi ▸ h)
  { snap := h.snap.mono hm
    old := fun ha => by
      have := h.old ha
      exact ⟨hn ▸ this.now, fun k => by rw [hr]; exact this.charged k,
        fun k => by rw [hr]; exact this.fees k, fun k => by rw [hr]; exact this.kept k,
        fun k => by rw [hr]; exact this.rated k, fun k => by rw [hr]; exact this.stopped k,
        fun k h => ht ▸ this.terminated k h, fun k h => hi ▸ this.issued k h,
        fun k => by rw [hr]; exact this.passed k⟩
    world := h.world.aside hr ht hn (fun _ h => by simpa only [Env.credentialOf, hc] using h)
    rows := h.rows
    sends := hs.trans h.sends
    covered := fun k hb => h.covered k (hr k ▸ hb)
    passed := fun inc hi hc k hk hb => h.passed inc hi hc k hk (hr k ▸ hb) }

private theorem EffectOk.accept {s : SystemState} {eff : Effect} {acked : Bool} (acc : AccountId)
    (h : EffectOk s eff acked) : EffectOk s { eff with env := eff.env.accept acc } acked := by
  obtain ⟨l, hl⟩ := accept_eq eff.env acc
  rw [hl]
  exact h.side (fun _ => rfl) rfl rfl rfl rfl rfl

/-- Counters of one ordered resource were rewritten; its status, rate, start and billed time stand. -/
private theorem EnvOk.recount {e : Env} {key : ResourceKey} {r : Resource} (h : EnvOk e)
    (hs : (e.res key).status ≠ .absent)
    (hsame : r.status = (e.res key).status ∧ r.rate = (e.res key).rate ∧
      r.startedAt = (e.res key).startedAt ∧ r.billedSecs = (e.res key).billedSecs ∧
      r.unratedSecs = (e.res key).unratedSecs ∧ r.spans = (e.res key).spans) :
    EnvOk (e.setRes key r) := by
  obtain ⟨h1, h2, h3, h4, h5, h6⟩ := hsame
  refine ⟨fun k hk => ?_, fun k => ?_, fun k => ?_, fun k => ?_, fun k => ?_, fun k => ?_,
    fun k => ?_, fun k => ?_⟩ <;>
    rw [res_setRes] <;> split
  · rename_i he; subst he; rw [h1]; exact h.ended k hk
  · exact h.ended k hk
  · rename_i he; subst he; rw [h1]; exact h.configured k
  · exact h.configured k
  · rw [h1]; exact fun hk => absurd hk hs
  · exact h.idle k
  · rename_i he; subst he; rw [h1, h2]; exact h.rated k
  · exact h.rated k
  · rename_i he; subst he; rw [h1, h3, h4]; exact h.clock k
  · exact h.clock k
  · rename_i he; subst he; rw [h1, h3, h4]; exact h.past k
  · exact h.past k
  · rename_i he; subst he; rw [h4, h5]; exact h.unrated k
  · exact h.unrated k
  · rename_i he; subst he; rw [h3, h4, h5, h6]; exact h.dated k
  · exact h.dated k

private theorem covered_setRow {db db' : Db} {m : MachineId} {mr mr' : MachineRecord}
    (hm : db.machines m = some mr) (hkey : mr'.key = mr.key)
    (hl : db'.machineList = assocSet db.machineList m mr') (hu : db'.unresolved = db.unresolved)
    (hr : db'.reports = db.reports) {key : ResourceKey} (h : Covered db key) : Covered db' key := by
  rcases h with ⟨m', r, h1, h2⟩ | h | h
  · by_cases e' : m' = m
    · subst e'
      rw [hm] at h1; cases h1
      exact .inl ⟨m', mr', by rw [machines_set hl]; simp, hkey.trans h2⟩
    · exact .inl ⟨m', r, by rw [machines_set hl]; simp [e', h1], h2⟩
  · exact .inr (.inl (by simpa only [Db.Awaits, hu] using h))
  · exact .inr (.inr (hr ▸ h))

theorem StateWf.orders {s : SystemState} (hwf : StateWf s) : ParkedOk s.env s.db :=
  hwf.parked _ (retains_live hwf.acksRecord)

/-! ## Each command keeps the invariant -/

private theorem onBooks_ok {s : SystemState} {eff : Effect} {acked : Bool} {ob : Option Books}
    (hwf : StateWf s) (h : onBooks s ob = some eff)
    (hb : ∀ b, ob = some b → (BooksWf b ∧ b.record = s.db.books.record) ∧
      ∀ m mr, s.db.machines m = some mr → RowBooks s.db.books b m mr) :
    EffectOk s eff acked := by
  cases ob with
  | none => simp [onBooks] at h
  | some b =>
    simp only [onBooks, Option.map_some, Option.some.injEq] at h
    subst h
    obtain ⟨⟨h1, h2⟩, h3⟩ := hb b rfl
    exact .store hwf (hwf.live.frame₀ h1 h2 rfl rfl (fun _ h => h)
      (hwf.live.runway.frame hwf.live.rate rfl h3 hwf.live.runway.creates))
      (.same rfl rfl (fun _ h => h)) (fun _ _ h => h) rfl

private theorem cmdOpen_ok {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} {acc : AccountId} {purpose : CommitmentPurpose}
    {amount : Int} (hwf : StateWf s)
    (h : cmdOpen current s tid m order acc purpose amount = some eff) : EffectOk s eff acked := by
  unfold cmdOpen at h
  split at h
  · cases h
  · rename_i hno
    cases hb : bookOpen current s.db.books tid (m, order) acc purpose amount with
    | none => simp [hb] at h
    | some b =>
      simp only [hb, Option.map_some, Option.some.injEq] at h
      subst h
      obtain ⟨h1, h2⟩ := bookOpen_wf hwf.live.books hb
      obtain ⟨c0, c1, c2⟩ := bookOpen_commitment hb
      have hmono : EnvMono s.env { s.env with issued := order :: s.env.issued } :=
        .of_res (Nat.le_refl _) (fun _ => rfl) (fun _ h => h) (fun _ h => List.mem_cons_of_mem _ h)
      have hrow : ∀ m' mr, s.db.machines m' = some mr → RowBooks s.db.books b m' mr := by
        intro m' mr hm'
        refine .of_eq (c2 _ _ (.inl (fun he => hno (.inl ?_))))
        rw [← (Prod.mk.inj he).2]; exact hwf.orders.funded m' mr hm'
      have hl := hwf.live.mono hmono
      have hs := hl.frame₀ (db' := { s.db with books := b }) h1 h2 rfl rfl
        (fun _ h => h) (hl.runway.frame hl.rate rfl hrow hl.runway.creates)
      refine .of hwf { hs with orders := fun p hp => ?_, runway := hs.runway.same rfl rfl rfl rfl }
        (fun _ => hmono)
        (hwf.world.aside (fun _ => rfl) rfl rfl (fun _ h => h)) (fun _ h => h)
        (.same rfl rfl (fun _ h => h)) rfl
        (fun _ _ h => h) (fun h => h) (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩)
      rcases List.mem_cons.mp hp with rfl | hp
      · exact List.mem_cons_self
      · exact hs.orders p hp

/-- An unfenced row whose date was derived again, under the operation that funds it now, from the books
the same commit leaves. -/
private theorem snap_rederived {e : Env} {db db' : Db} {m : MachineId} {mr : MachineRecord}
    (o : OperationId) (h : SnapOk e db) (hm : db.machines m = some mr) (hw : BooksWf db'.books)
    (hp : db'.books.record = db.books.record)
    (hl : db'.machineList = assocSet db.machineList m
      (MachineRecord.rederived { mr with fundedBy := o } e.now db'.books m))
    (hb : ∀ m₁ r₁, m₁ ≠ m → db.machines m₁ = some r₁ → RowBooks db.books db'.books m₁ r₁)
    (hf : mr.fencedBy = none)
    (hs : db'.statusList = db.statusList) (ho : db'.orders = db.orders) (hc : CreatesOk db')
    (hu : db'.unresolved = db.unresolved := by rfl) :
    SnapOk e db' := by
  obtain ⟨h1, h2, h3, h4⟩ := h.meter m mr hm
  have hs1 := h.split m mr hm
  refine h.setRow (mr' := MachineRecord.rederived { mr with fundedBy := o } e.now db'.books m) hm rfl
    ⟨rfl, rfl, rfl⟩ hl (.of_same hw hp _) hw rfl
    (fun k => by simp [Books.outageSecs, (Books.record_eq hp).2, MachineRecord.rederived])
    (Nat.le_refl _) ⟨hs1.1, hs1.2.1⟩ (h.clipped m mr hm) ⟨h1, h2, h3, ?_⟩ (Nat.le_refl _)
    (h.gone m mr hm) hs ho
    (h.runway.put h.rate hl hb (h.runway.marked m mr hm)
      (fun _ hd => funding_of_derived (mr := { mr with fundedBy := o }) (h.runway.marked m mr hm) hd)
      (fun hfe => absurd hf hfe) hc) (hu := hu)
  have : db'.books.usageComputed mr.key = db.books.usageComputed mr.key := by
    simp only [Books.usageComputed, (Books.record_eq hp).1]
  rw [this]; exact h4

private theorem slot_ne {m m₁ : MachineId} {o o₁ : OperationId} (h : m₁ ≠ m) :
    ((m₁, o₁) : Slot) ≠ (m, o) := fun he => h (Prod.mk.inj he).1

private theorem cmdExtend_ok {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {amount : Int} (hwf : StateWf s) (h : cmdExtend s tid m amount = some eff) :
    EffectOk s eff acked := by
  unfold cmdExtend at h
  split at h
  · cases h
  · rename_i mr hm
    split at h
    · rename_i hc
      obtain ⟨b, hb, rfl⟩ := Option.map_eq_some_iff.mp h
      obtain ⟨h1, h2⟩ := bookExtend_wf hwf.live.books hb
      obtain ⟨_, _, c2⟩ := bookExtend_commitment hb
      have hcov : ∀ k, Covered s.db k → Covered { s.db with
          books := b
          machineList := assocSet s.db.machineList m (mr.rederived s.env.now b m) } k := fun k h =>
        covered_setRow (db' := { s.db with
          books := b
          machineList := assocSet s.db.machineList m (mr.rederived s.env.now b m) })
          (mr' := mr.rederived s.env.now b m) hm rfl rfl rfl rfl h
      refine .store hwf (snap_rederived mr.fundedBy hwf.live hm h1 h2 rfl
          (fun m₁ r₁ hne _ => .of_eq (c2 _ _ (.inl (slot_ne hne))))
          hc.2.2.1 rfl rfl hwf.live.runway.creates)
        (.set (mr' := mr.rederived s.env.now b m) hm rfl rfl rfl rfl (fun _ h => h))
        (fun k _ => hcov k) rfl
    · cases h

private theorem cmdOpenRunway_ok {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} {amount : Int} (hwf : StateWf s)
    (h : cmdOpenRunway current s tid m order amount = some eff) : EffectOk s eff acked := by
  unfold cmdOpenRunway at h
  split at h
  · cases h
  · rename_i mr hm
    split at h
    · rename_i hc
      obtain ⟨b, hb, rfl⟩ := Option.map_eq_some_iff.mp h
      obtain ⟨h1, h2⟩ := bookOpen_wf hwf.live.books hb
      obtain ⟨_, _, c2⟩ := bookOpen_commitment hb
      have hmono : EnvMono s.env { s.env with issued := order :: s.env.issued } :=
        .of_res (Nat.le_refl _) (fun _ => rfl) (fun _ h => h) (fun _ h => List.mem_cons_of_mem _ h)
      let mr' := MachineRecord.rederived { mr with fundedBy := order } s.env.now b m
      have hs := snap_rederived order (hwf.live.mono hmono) (db' := { s.db with
          books := b
          machineList := assocSet s.db.machineList m mr' }) hm h1 h2 rfl
        (fun m₁ r₁ hne _ => .of_eq (c2 _ _ (.inl (slot_ne hne))))
        hc.1.2.2.1 rfl rfl hwf.live.runway.creates
      refine .of hwf { hs with orders := fun p hp => ?_, runway := hs.runway.same rfl rfl rfl rfl }
        (fun _ => hmono) (hwf.world.aside (fun _ => rfl) rfl rfl (fun _ h => h)) (fun _ h => h)
        (.set (mr' := mr') hm rfl rfl rfl rfl (fun _ h => h)) rfl
        (fun k _ h => covered_setRow (db' := { s.db with
            books := b
            orders := (order, ⟨tid, m, mr.key.1, .extension⟩) :: s.db.orders
            machineList := assocSet s.db.machineList m mr' })
          (mr' := mr') hm rfl rfl rfl rfl h)
        (fun h => h) (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩)
      rcases List.mem_cons.mp hp with rfl | hp
      · exact List.mem_cons_self
      · exact hs.orders p hp
    · cases h

private theorem release_rows {b b' : Books} {tid : TenantId} {k : Slot}
    (hwf : BooksWf b) (h : bookRelease b tid k = some b') {m : MachineId} {mr : MachineRecord}
    (hf : (m, mr.fundedBy) = k → mr.tenant = tid → mr.gone = true) : RowBooks b b' m mr := by
  obtain ⟨c1, c2⟩ := bookRelease_commitment hwf h
  by_cases he : (m, mr.fundedBy) = k ∧ mr.tenant = tid
  · obtain ⟨hk, rfl⟩ := he
    refine ⟨fun hg _ => ?_, ?_⟩
    · rw [hf hk rfl] at hg; cases hg
    · rw [usable_unfunded (b := b') (fun ⟨c', hc'⟩ => by rw [hk, c1] at hc'; cases hc')]
      exact usable_nonneg hwf _ _
  · refine .of_eq (c2 _ _ ?_)
    by_cases hm : (m, mr.fundedBy) = k
    · exact .inr (fun ht => he ⟨hm, ht⟩)
    · exact .inl hm

private theorem cmdRelease_ok {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} (hwf : StateWf s)
    (h : cmdRelease current s tid m order = some eff) : EffectOk s eff acked := by
  unfold cmdRelease at h
  split at h
  · rename_i hr
    refine onBooks_ok hwf h (fun b hb => ⟨bookRelease_wf hwf.live.books hb, fun m' mr hm' => ?_⟩)
    refine release_rows hwf.live.books hb (fun he ht => ?_)
    obtain ⟨rfl, hf⟩ := Prod.mk.inj he
    exact (hr.2 mr hm' ht hf).1
  · cases h

private theorem cmdFee_ok {s : SystemState} {eff : Effect} {acked : Bool} {order : OperationId}
    {amount : Nat} (hwf : StateWf s) (h : cmdFee current s acked order amount = some eff) :
    EffectOk s eff acked := by
  unfold cmdFee at h
  split at h
  · cases h
  · rename_i o _
    split at h
    · cases h
    · rename_i mr hm
      split at h
      · cases hb : bookDebit current s.db.books ⟨o.tenant, o.machine, order, mr.key, .operationFee⟩
            amount with
        | none => simp [hb] at h
        | some b =>
          simp only [hb, Option.map_some, Option.some.injEq] at h
          subst h
          have hl := hwf.live
          obtain ⟨hw, hout, _, _, hps⟩ := bookDebit_wf hl.books (Int.natCast_nonneg _) hb
          have hp : Posted s.db.books b mr.key 0 amount := .fee hw hout hps rfl (by simp)
          have habs := (hl.row _ mr hm).1
          have hs : SnapOk s.env { s.db with books := b } :=
            hl.frame hp (Int.natCast_nonneg _) (fun hu => absurd rfl (hu _ mr hm)) rfl rfl
              (fun _ h => h) (hl.runway.frame hl.rate rfl
                (fun m mr _ => (bookDebit_shrinks hl.books (Int.natCast_nonneg _) hb).row m mr)
                hl.runway.creates)
          have hbill : ∀ k, ((s.env.setRes mr.key ((s.env.res mr.key).charge amount acked)).res
              k).status = (s.env.res k).status := by
            intro k; rw [res_setRes]; split
            · rename_i he; rw [he]; rfl
            · rfl
          refine .of hwf (hs.recount (fun k => res_setRes _ _ _ _) rfl rfl rfl
              ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩
              (fun m' r hr hk => ?_) (fun hu => absurd rfl (hu _ mr hm)) ?_) (fun ha => ?_)
            (hwf.world.recount habs ⟨rfl, rfl, rfl, rfl, rfl, rfl⟩) (fun k hk => hbill k ▸ hk)
            (.same rfl rfl (fun _ h => h)) rfl (fun _ _ h => h) (fun h => h)
            (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩)
          · have := hl.gap m' r hr; rw [hk] at this; exact this
          · have := hl.fees mr.key
            have := hp.fees mr.key
            simp only [Resource.charge, if_true] at this ⊢
            cases acked <;> simp <;> omega
          · subst ha
            refine ⟨Nat.le_refl _, fun k => ?_, fun k => ?_, fun k hk => ?_, fun k => ?_,
              fun k hk => ?_, fun _ h => h, fun _ h => h, fun k d => ?_⟩ <;> dsimp only <;>
              rw [res_setRes] <;> split
            · rename_i he; rw [he]; simp only [Resource.charge]; omega
            · omega
            · rename_i he; rw [he]; simp [Resource.charge]; omega
            · omega
            · rename_i he; rw [he] at hk ⊢; exact ⟨hk, rfl, rfl, rfl⟩
            · exact ⟨hk, rfl, rfl, rfl⟩
            · rename_i he; rw [he]; simp only [Resource.charge]; omega
            · omega
            · rename_i he; rw [he] at hk ⊢; exact ⟨hk, rfl, rfl, rfl⟩
            · exact ⟨hk, rfl, rfl, rfl⟩
            · rename_i he; rw [he]; exact ⟨Nat.le_refl _, .inl (Nat.le_refl _)⟩
            · exact ⟨Nat.le_refl _, .inl (Nat.le_refl _)⟩
      · cases h

private theorem bookOutage_outageSecs (b : Books) (o : Obligation) (n : Nat) (k : ResourceKey) :
    (bookOutage b o n).outageSecs k = b.outageSecs k + if k = o.resource then n else 0 := by
  unfold bookOutage
  split
  · rename_i h; subst h; simp
  · simp only [Books.outageSecs, sumOutages, eq_comm (a := k)]; omega

private theorem bookOutage_eq (b : Books) (o : Obligation) (n : Nat) :
    ∃ l, bookOutage b o n = { b with outages := l } := by
  unfold bookOutage; split
  · exact ⟨b.outages, rfl⟩
  · exact ⟨_, rfl⟩

private theorem bookOutage_wf {b : Books} (h : BooksWf b) (o : Obligation) (n : Nat) :
    BooksWf (bookOutage b o n) := by
  obtain ⟨l, hl⟩ := bookOutage_eq b o n
  rw [hl]; exact ⟨h.noDupTenants, h.tenantsWf, h.balance, h.postingsWf⟩

/-- Taking a cancellation's date from the recorded answer never takes seconds back past a stop. -/
private theorem late_dated (mr : MachineRecord) (e : Env) (m : MachineId) (res : Resource)
    (rated : Bool) :
    res.late current mr.endsAt rated ≤ res.late current (mr.dated e m).endsAt rated := by
  unfold MachineRecord.dated
  cases mr.endsAt with
  | none => exact Nat.zero_le _
  | some d => exact Nat.le_refl _

private theorem cmdMeter_ok {s : SystemState} {eff : Effect} {acked : Bool} {m : MachineId}
    {dt : Nat} (hwf : StateWf s) (h : cmdMeter current s acked m dt = some eff) :
    EffectOk s eff acked := by
  unfold cmdMeter at h
  split at h
  · cases h
  · rename_i mr₁ hm₁
    obtain ⟨mr, hm, rfl⟩ := Option.map_eq_some_iff.mp hm₁
    have hlate := late_dated mr s.env m (s.env.res mr.key) true
    have hlate' := late_dated mr s.env m (s.env.res mr.key) false
    dsimp only [MachineRecord.dated] at h hlate hlate'
    split at h
    · rename_i hdt
      split at h
      · cases h
      · rename_i b hb
        cases h
        generalize mr.endsAt.or (s.env.heardDate m) = ends at hdt hb hlate hlate' ⊢
        have hl := hwf.live
        obtain ⟨hr0, hc0, hc1, hbound⟩ := hl.meter m mr hm
        obtain ⟨hsp1, hsp2, _⟩ := hl.split m mr hm
        obtain ⟨hbw, hbo, _, hp⟩ := bookIncrement_wf hl.books hr0 hc0 hc1 hb
        have hsh := bookIncrement_shrinks hl.books hr0 hc1 hb
        have hcred : Meter.nextCredit (mr.providerRate * (dt : Rat)) mr.roundingCredit =
            mr.roundingCredit +
              ((Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit : Int) : Rat) -
              mr.providerRate * (dt : Rat) := rfl
        have husage : b.usageComputed mr.key = s.db.books.usageComputed mr.key +
            Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit := by
          simpa using hp.usage mr.key
        have hdt1 : dt ≤ (s.env.res mr.key).billedSecs - (s.env.res mr.key).unratedSecs -
            (s.env.res mr.key).late current ends true - mr.meteredSecs :=
          Nat.le_trans hdt.1 (chargeable_le_priced _ _)
        have hout : MachineRecord.outageOwed current { mr with endsAt := ends } (s.env.res mr.key) =
            (s.env.res mr.key).unratedSecs - (s.env.res mr.key).late current ends false -
              mr.absorbedSecs := rfl
        generalize MachineRecord.outageOwed current { mr with endsAt := ends }
          (s.env.res mr.key) = out at hout ⊢
        rw [show MachineRecord.usage { mr with endsAt := ends } m = mr.usage m from rfl]
        have hsecs := bookOutage_outageSecs b (mr.usage m) out
        have hbw' := bookOutage_wf hbw (mr.usage m) out
        obtain ⟨l, hl'⟩ := bookOutage_eq b (mr.usage m) out
        rw [hl'] at hsecs hbw' ⊢
        have hsh' : Shrinks s.db.books { b with outages := l } := hsh
        let mr' : MachineRecord := { mr with
          endsAt := ends
          meteredSecs := mr.meteredSecs + dt
          absorbedSecs := mr.absorbedSecs + out
          roundingCredit := Meter.nextCredit (mr.providerRate * (dt : Rat)) mr.roundingCredit }
        have hset : SnapOk s.env { s.db with
            books := { b with outages := l }
            machineList := assocSet s.db.machineList m mr' } := by
          refine hl.setRow (mr' := mr') hm rfl ⟨rfl, rfl, rfl⟩ rfl hp hbw' rfl (fun k => ?_)
            (Nat.le_add_right _ _) ⟨by dsimp only [mr']; omega, by dsimp only [mr']; omega⟩
            (clipped_step (hl.clipped m mr hm) hdt1 hout) ⟨hr0, Meter.nextCredit_nonneg _ _,
            Meter.nextCredit_lt_one _ _, ?_⟩ (Nat.le_add_right _ _)
            (fun hg => ⟨(hl.gone m mr hm hg).1, by
              have := (hl.gone m mr hm hg).2.1; dsimp only [mr']; omega, by
              have h1 : mr'.chargeable current (s.env.res mr.key) ≤ _ :=
                chargeable_after (mr := { mr with endsAt := ends }) rfl rfl rfl (Nat.le_add_right _ _)
              have h2 := chargeable_anti hlate hlate'
              have h3 := (hl.gone m mr hm hg).2.2
              omega⟩) rfl rfl
            (hl.runway.put (mr' := mr') hl.rate rfl (fun m₁ r₁ _ _ => hsh'.row m₁ r₁) ?_
              (fun hg hd => (hsh'.row m mr).1 hg (hl.runway.backed m mr hm hg hd)) (fun hf => ?_)
              hl.runway.creates)
          · have h1 := hsecs k
            have h2 : b.outageSecs k = s.db.books.outageSecs k := by
              simp only [Books.outageSecs, hbo]
            have h3 : (mr.usage m).resource = mr.key := rfl
            dsimp only [mr'] at h1 ⊢
            rw [h1, h2, h3]; split <;> omega
          · dsimp only [mr']
            rw [husage, Rat.intCast_add, rat_natCast_add, hcred]
            grind
          · have h1 := hl.runway.marked m mr hm
            obtain ⟨h2, _, h3, _⟩ := hl.row m mr hm
            have h4 := hwf.world.past _ h2
            have h5 := hwf.world.unrated mr.key
            simp only [MachineRecord.mark, mr'] at h1 ⊢
            omega
          · have h1 := secondsBought_mono (mr := mr) hr0 (hsh'.row m mr).2
            have h2 := hl.runway.spent m mr hm hf
            have h3 : mr.secondsBought (Books.usable { b with outages := l } m mr) = 0 := by omega
            exact h3
        have hrows : Keeps s.db { s.db with
            books := { b with outages := l }
            machineList := assocSet s.db.machineList m mr' } :=
          .set (mr' := mr') hm rfl rfl rfl rfl (fun _ h => h)
        have hkeep : ∀ key, Covered s.db key → Covered { s.db with
            books := { b with outages := l }
            machineList := assocSet s.db.machineList m mr' } key :=
          fun _ hcov => covered_setRow (mr' := mr') hm rfl (by rfl) (by rfl) (by rfl) hcov
        cases acked with
        | false => exact .store hwf hset hrows (fun key _ => hkeep key) rfl
        | true =>
          refine .of hwf (hset.recount (key := mr.key) (r := (s.env.res mr.key).consume (dt + out))
              (fun k => ?_) rfl rfl rfl ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩ (fun m' r hr hk => ?_)
              (fun hu => ?_) ?_)
            (fun h => Bool.noConfusion h) ?_ (fun key hb => ?_) hrows rfl (fun key _ => hkeep key)
            (fun h => h) (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩)
          · simp only [if_true]; exact res_setRes _ _ _ _
          · have hmm : m' = m := hset.uniqueKey m' m r mr' hr
              (by rw [machines_set rfl]; exact if_pos rfl) hk
            subst hmm
            rw [machines_set rfl, if_pos rfl] at hr
            cases hr
            have := hl.gap m' mr hm
            simp only [Resource.consume]
            omega
          · exact absurd rfl (hu m mr' (by rw [machines_set rfl]; exact if_pos rfl))
          · exact hset.fees mr.key
          · simp only [if_true]
            exact hwf.world.recount (hl.row m mr hm).1 ⟨rfl, rfl, rfl, rfl, rfl, rfl⟩
          · simp only [if_true, res_setRes] at hb
            split at hb
            · rename_i he; rw [he]; exact hb
            · exact hb
    · cases h

/-- A command that changes one row without touching its resource, rate or metered time. -/
private theorem row_ok {s : SystemState} {acked : Bool} {m : MachineId} {mr mr' : MachineRecord}
    {db : Db} {d : List AccountId} (hwf : StateWf s) (hm : s.db.machines m = some mr)
    (hkey : mr'.key = mr.key) (hrate : mr'.providerRate = mr.providerRate)
    (hfrom : mr'.billableFrom = mr.billableFrom ∧ mr'.currency = mr.currency ∧
      mr'.absorbedSecs = mr.absorbedSecs)
    (hmet : mr'.meteredSecs = mr.meteredSecs)
    (hc0 : 0 ≤ mr'.roundingCredit) (hc1 : mr'.roundingCredit ≤ mr.roundingCredit)
    (hgone : mr'.gone = true → (s.env.res mr.key).status = .stopped ∧
      (s.env.res mr.key).unratedSecs ≤
        mr'.absorbedSecs + (s.env.res mr.key).late current mr'.endsAt false ∧
      mr'.chargeable current (s.env.res mr.key) = 0)
    (hl : db.machineList = assocSet s.db.machineList m mr') (hb : db.books = s.db.books)
    (hs : db.statusList = s.db.statusList) (hu : db.unresolved = s.db.unresolved)
    (hr : db.reports = s.db.reports) (hi : db.incident = s.db.incident)
    (ho : db.orders = s.db.orders) (hd : db.dispatched = s.db.dispatched)
    (hback : mr'.gone = false → s.env.now < mr'.runwayUntil → Funding s.db.books m mr')
    (hspent : mr'.fencedBy ≠ none → mr'.secondsBought (s.db.books.usable m mr') = 0)
    (hheld : ∀ eid m, Held s.db eid m → Held db eid m) (hshut : ∀ eid, Shut s.db eid → Shut db eid) :
    EffectOk s { env := s.env, db := db, dispatched := d } acked := by
  obtain ⟨h1, h2, h3, h4⟩ := hwf.live.meter m mr hm
  have hsp := hwf.live.split m mr hm
  refine .store hwf (hwf.live.setRow hm hkey ⟨hrate, hfrom.1, hfrom.2.1⟩ hl
    (.of_same (hb ▸ hwf.live.books) (by rw [hb]) _) (hb ▸ hwf.live.books) rfl
    (fun k => by rw [hb, hfrom.2.2]; simp) (by omega) (by omega)
    (by rw [hmet, hfrom.2.2]; exact hwf.live.clipped m mr hm)
    ⟨hrate ▸ h1, hc0, ?_, ?_⟩ (by omega) hgone hs ho
    (hwf.live.runway.put hwf.live.rate hl (fun _ _ _ _ => by rw [hb]; exact .of_eq rfl) ?_
      (by rw [hb]; exact hback) (by rw [hb]; exact hspent)
      (by simpa only [CreatesOk, hu, hd] using hwf.live.runway.creates)) hu)
    (.setWith hm hkey hl hheld (.keep hd (fun _ h => hu ▸ h)) hshut)
    (fun _ _ h => covered_setRow hm hkey hl hu hr h) hi
  · grind
  · rw [hrate, hmet, hb]; grind
  · have := hwf.live.runway.marked m mr hm
    simp only [MachineRecord.mark, hfrom.1, hfrom.2.2, hmet] at this ⊢; exact this

private theorem onRow_ok {s : SystemState} {eff : Effect} {acked : Bool} {m : MachineId}
    {f : MachineRecord → Option MachineRecord} (hwf : StateWf s) (h : onRow s m f = some eff)
    (hf : ∀ mr mr', f mr = some mr' → mr'.key = mr.key ∧ mr'.providerRate = mr.providerRate ∧
      (mr'.billableFrom = mr.billableFrom ∧ mr'.currency = mr.currency ∧
        mr'.absorbedSecs = mr.absorbedSecs ∧ mr'.endsAt = mr.endsAt) ∧
      mr'.meteredSecs = mr.meteredSecs ∧ mr'.gone = mr.gone ∧
      (mr'.roundingCredit = mr.roundingCredit ∨ mr'.roundingCredit = 0) ∧
      (mr'.tenant = mr.tenant ∧ mr'.fundedBy = mr.fundedBy ∧ mr'.fencedBy = mr.fencedBy) ∧
      (mr'.runwayUntil = mr.runwayUntil ∨
        mr'.runwayUntil = mr.deriveRunway s.env.now (s.db.books.usable m mr))) :
    EffectOk s eff acked := by
  unfold onRow at h
  split at h
  · cases h
  · rename_i mr hm
    cases hfm : f mr with
    | none => simp [hfm] at h
    | some mr' =>
      simp only [hfm, Option.map_some, Option.some.injEq] at h
      subst h
      obtain ⟨hk, hr, hfrom, hmet, hg, hc, ⟨ht, ho, hfe⟩, hd⟩ := hf mr mr' hfm
      have ⟨_, hc0, _, _⟩ := hwf.live.meter m mr hm
      have hrun := hwf.live.runway
      have hus : s.db.books.usable m mr' = s.db.books.usable m mr := by
        simp only [Books.usable, ht, ho]
      refine row_ok hwf hm hk hr ⟨hfrom.1, hfrom.2.1, hfrom.2.2.1⟩ hmet ?_ ?_
        (fun h => by
          obtain ⟨h1, h2, h3⟩ := hwf.live.gone m mr hm (hg ▸ h)
          refine ⟨h1, by rw [hfrom.2.2.1, hfrom.2.2.2]; exact h2, ?_⟩
          rw [chargeable_eq, hfrom.1, hfrom.2.2.1, hfrom.2.2.2, hmet]; exact h3)
        rfl rfl rfl rfl rfl rfl rfl rfl (fun h1 h2 => ?_) (fun h1 => ?_)
        (by exact (Keeps.set (db' := { s.db with
            machineList := assocSet s.db.machineList m mr' }) hm hk hfe rfl rfl (fun _ h => h)).held)
        (fun _ h => h)
      · rcases hc with hc | hc <;> rw [hc]
        · exact hc0
        · decide
      · rcases hc with hc | hc <;> rw [hc]
        · exact Rat.le_refl
        · exact hc0
      · have : Funding s.db.books m mr := by
          rcases hd with hd | hd <;> rw [hd] at h2
          · exact hrun.backed m mr hm (hg ▸ h1) h2
          · exact funding_of_derived (hrun.marked m mr hm) h2
        simpa only [Funding, ht, ho] using this
      · rw [hus]
        simp only [MachineRecord.secondsBought, hr]
        exact hrun.spent m mr hm (hfe ▸ h1)

private theorem covered_addRow {db db' : Db} {m : MachineId} {mr : MachineRecord}
    (hm : db.machines m = none) (hl : db'.machineList = assocSet db.machineList m mr)
    (hu : ∀ r ∈ db.unresolved, r.key = mr.key ∨ r ∈ db'.unresolved)
    (hr : db'.reports = db.reports) {key : ResourceKey} (h : Covered db key) :
    Covered db' key := by
  rcases h with ⟨m', r, h1, h2⟩ | h | h
  · have hne : m' ≠ m := by intro e'; subst e'; rw [hm] at h1; cases h1
    exact .inl ⟨m', r, by rw [machines_set hl]; simp [hne, h1], h2⟩
  · obtain ⟨p, hp, rfl⟩ := h
    rcases hu p hp with he | h
    · exact .inl ⟨m, mr, by rw [machines_set hl]; simp, he.symm⟩
    · exact .inr (.inl ⟨p, h, rfl⟩)
  · exact .inr (.inr (hr ▸ h))

theorem mayDispatch_configured {g : Guards} {s : SystemState} {acc : AccountId}
    (h : mayDispatch g s acc = true) : (s.env.credentialOf acc).isSome = true := by
  unfold mayDispatch at h
  cases hc : s.env.credentialOf acc with
  | none => simp [hc] at h
  | some _ => rfl

theorem mayDispatch_current {s : SystemState} {acc : AccountId}
    (h : mayDispatch current s acc = true) :
    s.db.status acc = .healthy ∧
      ∀ cred, s.env.credentialOf acc = some cred → cred ∉ s.env.stoppedCredentials ∧
        (cred ∈ s.env.accepted ∨ s.env.outstandingOn cred = false) := by
  unfold mayDispatch at h
  cases hc : s.env.credentialOf acc with
  | none => simp [hc] at h
  | some cred =>
    simp only [hc, current, Bool.not_true, Bool.false_or, Bool.and_eq_true, Bool.or_eq_true,
      Bool.not_eq_true', List.contains_eq_mem, decide_eq_false_iff_not, decide_eq_true_eq] at h
    refine ⟨?_, fun c hcc => by cases hcc; exact h.1⟩
    cases hs : s.db.status acc <;> simp [hs] at h ⊢

/-- The provider starts billing a resource that was absent, with no posting for its fees yet. -/
private theorem envMono_start {e : Env} {key : ResourceKey} (he : EnvOk e) (order : OperationId)
    (cur : CurrencyId) (rate : Rat) (fees : Nat) (h : (e.res key).status = .absent) :
    EnvMono e (e.setRes key (.start order cur rate e.now fees false)) := by
  have hz := he.idle key h
  refine ⟨Nat.le_refl _, fun k => ?_, fun k => ?_, fun k hk => ?_, fun k => ?_, fun k hk => ?_,
      fun _ h => h, fun _ h => h, fun k d => ?_⟩ <;>
    rw [res_setRes] <;> split
  · rename_i hk; rw [hk, hz]; simp [Resource.start]
  · omega
  · rename_i hk; rw [hk, hz]; simp [Resource.start]
  · omega
  · rename_i he; rw [he] at hk; exact absurd h hk
  · exact ⟨hk, rfl, rfl, rfl⟩
  · rename_i hk; rw [hk, hz]; simp [Resource.start]
  · omega
  · rename_i he; rw [he, h] at hk; cases hk
  · exact ⟨hk, rfl, rfl, rfl⟩
  · rename_i hk; rw [hk, hz]; simp [Resource.start, secsPast]
  · exact ⟨Nat.le_refl _, .inl (Nat.le_refl _)⟩

private theorem EnvOk.start {e : Env} {key : ResourceKey} (h : EnvOk e) {order : OperationId}
    {cur : CurrencyId} {rate : Rat} {fees : Nat} {posted : Bool} (hr : 0 < rate) (hne : key.1 ∉ e.terminated)
    (hc : (e.credentialOf key.1).isSome = true) :
    EnvOk (e.setRes key (.start order cur rate e.now fees posted)) := by
  refine ⟨fun k hk => ?_, fun k => ?_, fun k => ?_, fun k => ?_, fun k => ?_, fun k => ?_,
    fun k => ?_, fun k => ?_⟩ <;>
    rw [res_setRes] <;> split
  · rename_i he; subst he; exact absurd hk hne
  · exact h.ended k hk
  · rename_i he; subst he; exact fun _ => hc
  · exact h.configured k
  · intro hk; cases hk
  · exact h.idle k
  · exact fun _ => hr
  · exact h.rated k
  · exact fun _ => rfl
  · exact h.clock k
  · exact fun _ => Nat.le_refl _
  · exact h.past k
  · exact Nat.le_refl _
  · exact h.unrated k
  · intro d; simp [Resource.start, secsPast]
  · exact h.dated k

/-- What starting to bill owes the records: the store that follows covers the resource. -/
private theorem EffectOk.start {s : SystemState} {db : Db} {acked : Bool} {key : ResourceKey}
    {d : List AccountId} {order : OperationId} {cur : CurrencyId} {rate : Rat} {fees : Nat}
    {posted : Bool}
    (hwf : StateWf s) (hd : (s.env.credentialOf key.1).isSome = true) (hr : 0 < rate)
    (ha : (s.env.res key).status = .absent)
    (hsnap : SnapOk (s.env.setRes key (.start order cur rate s.env.now fees posted)) db)
    (hposted : acked = false → posted = false) (hrows : Keeps s.db db)
    (hnew : Covered db key) (hcov : ∀ k, Covered s.db k → Covered db k)
    (hinc : db.incident = s.db.incident) (hne : key.1 ∉ s.env.terminated) :
    EffectOk s { env := s.env.setRes key (.start order cur rate s.env.now fees posted)
                 db := db, dispatched := d } acked where
  snap := hsnap
  old := fun h => by rw [hposted h]; exact envMono_start hwf.world _ _ _ _ ha
  world := hwf.world.start hr hne hd
  rows := hrows
  sends := rfl
  covered := fun k hb => by
    dsimp only at hb ⊢
    rw [res_setRes] at hb; split at hb
    · rename_i he; subst he; exact .inl hnew
    · exact (hwf.covered k hb).imp (hcov k)
        (fun h => by simpa only [IncidentAlarmActive, hinc] using h)
  passed := fun inc hi hc k hk hb => by
    dsimp only at hb hi ⊢
    rw [res_setRes] at hb; split at hb
    · rename_i he; subst he; exact hnew
    · exact hcov k (hwf.passed inc (hinc ▸ hi) hc k hk hb)

/-- The runway side of a new row, derived in the commit that writes it. -/
private theorem runway_fresh {now : Nat} {db db' : Db} {r : ParkedCreate} {seen : Seen}
    {credit : Rat} {att : Nat} (h : RunwayOk now db)
    (hrate : ∀ m mr, db.machines m = some mr → 0 ≤ mr.providerRate)
    (hl : db'.machineList = assocSet db.machineList r.machine
      (freshRow now db'.books r seen credit att))
    (hb : Shrinks db.books db'.books) (hs : seen.startedAt ≤ now) (hc : CreatesOk db') :
    RunwayOk now db' := by
  have hk : (freshRow now db'.books r seen credit att).mark ≤ now := by
    simpa [MachineRecord.mark, freshRow, MachineRecord.rederived] using hs
  exact h.put hrate hl (fun m₁ r₁ _ _ => hb.row m₁ r₁) hk
    (fun _ hd => funding_of_derived (b := db'.books) (m := r.machine)
      (mr := freshRow now db'.books r seen credit att) hk hd)
    (fun hf => absurd rfl hf) hc

/-- A new create is one no other unresolved create shares an order with. -/
private theorem CreatesOk.cons {db db' : Db} {r : ParkedCreate} (h : CreatesOk db)
    (hn : r.order ∉ db.dispatched) (hu : db'.unresolved = r :: db.unresolved)
    (hd : db'.dispatched = r.order :: db.dispatched) : CreatesOk db' := by
  refine ⟨fun x hx => ?_, fun x hx y hy he => ?_⟩
  · rw [hu] at hx; rw [hd]
    rcases List.mem_cons.mp hx with rfl | hx
    · exact List.mem_cons_self
    · exact List.mem_cons_of_mem _ (h.1 x hx)
  · rw [hu] at hx hy
    rcases List.mem_cons.mp hx with e₁ | hx' <;> rcases List.mem_cons.mp hy with e₂ | hy'
    · rw [e₁, e₂]
    · rw [e₁] at he; exact absurd (he ▸ h.1 y hy') hn
    · rw [e₂] at he; exact absurd (he ▸ h.1 x hx') hn
    · exact h.2 x hx' y hy' he

private theorem cmdProvision_ok {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} {key : ResourceKey} {cur : CurrencyId} {rate credit : Rat}
    {att setup unit : Nat} (hwf : StateWf s)
    (h : cmdProvision current s acked tid m order key cur rate credit att setup unit =
      some eff) :
    EffectOk s eff acked := by
  unfold cmdProvision at h
  split at h
  · cases h
  · rename_i c _
    split at h
    · rename_i hc
      obtain ⟨⟨hr, hd, ha, hm, hno, _⟩, hcr, hne, _⟩ := hc
      dsimp only at h
      cases hb : bookCreateFees current s.db.books ⟨order, tid, m, key, cur, s.env.now,
          none, setup, unit⟩ with
      | none => simp [hb] at h
      | some b =>
        simp only [hb, Option.map_some, Option.some.injEq] at h
        subst h
        generalize hrec : (⟨order, tid, m, key, cur, s.env.now, none, setup, unit⟩ : ParkedCreate) = r
          at hb ⊢
        have hkey : r.key = key := by rw [← hrec]
        have hmach : r.machine = m := by rw [← hrec]
        have hp := bookCreateFees_posted hwf.live.books hb
        rw [hkey] at hp
        generalize hdb : ({ s.db with
            books := b
            machineList := assocSet s.db.machineList m
              (freshRow s.env.now b r (Resource.start order cur rate s.env.now r.fees acked).seen credit att)
            dispatched := order :: s.db.dispatched } : Db) = db
        have hbk : db.books = b := by rw [← hdb]
        have hl : db.machineList = assocSet s.db.machineList m
            (freshRow s.env.now b r (Resource.start order cur rate s.env.now r.fees acked).seen
              credit att) := by
          rw [← hdb]
        have hlive := hwf.live
        have hs0 := hlive.mono (envMono_start hwf.world order cur rate r.fees ha)
        have hcre : CreatesOk db := by
          subst hdb
          exact ⟨fun x hx => List.mem_cons_of_mem _ (hlive.runway.creates.1 x hx),
            hlive.runway.creates.2⟩
        have hs1 : SnapOk (s.env.setRes key (.start order cur rate s.env.now r.fees false)) db := by
          refine hs0.addRow hm (by simpa only [freshRow, MachineRecord.rederived, hkey] using hno) hl
            (Int.natCast_nonneg r.fees)
            (by subst hdb; simpa only [freshRow, MachineRecord.rederived, hkey] using hp)
            (by subst hdb; rfl) ?_ ?_ ?_ (by subst hdb; rfl) ⟨rfl, rfl⟩ rfl ⟨Rat.le_of_lt hr, hcr⟩
            (runway_fresh (seen := (Resource.start order cur rate s.env.now r.fees acked).seen)
              (credit := credit)
              (att := att) hlive.runway hlive.rate (by rw [hbk, hmach]; exact hl)
              (hbk ▸ bookCreateFees_shrinks hlive.books hb) (Nat.le_refl _) hcre)
            ((hs0.uncarried _ (by
                simp only [freshRow, MachineRecord.rederived, hkey]
                exact fun _ _ hx => noRowFor_iff hno hx)).resolve_right (fun h => by
              have := h.1
              simp [freshRow, MachineRecord.rederived, hkey, res_setRes, Resource.start] at this))
            (fun x hx => by subst hdb; exact hx)
          · simp [freshRow, MachineRecord.rederived, hkey, res_setRes, Resource.start, Resource.seen]
          · simp [freshRow, MachineRecord.rederived, hkey, res_setRes, Resource.start, Resource.seen]
          · intro d
            simp [freshRow, MachineRecord.rederived, hkey, res_setRes, Resource.start, secsPast]
        have hnew : db.machines m = some
            (freshRow s.env.now b r (Resource.start order cur rate s.env.now r.fees acked).seen
              credit att) := by
          rw [machines_set hl]; simp
        refine .accept (eff := {
            env := (s.env.setRes key (.start order cur rate s.env.now r.fees acked)).forget order
            db := db, dispatched := [key.1] }) key.1 (.side (eff := {
              env := s.env.setRes key (.start order cur rate s.env.now r.fees acked)
              db := db, dispatched := [key.1] })
          (.start hwf (mayDispatch_configured hd) hr ha (hs1.recount (key := key)
            (r := .start order cur rate s.env.now r.fees acked) (fun k => ?_) rfl rfl rfl ?_
            (fun _ _ _ _ => Nat.zero_le _) (fun _ => Nat.zero_le _) ?_) (fun h => h)
          (.add hm hl (fun _ _ h => by subst hdb; exact h) (fun o ho => by
            subst hdb; exact ⟨List.mem_cons_of_mem _ ho.1, ho.2⟩))
          (.inl ⟨m, _, hnew, hkey⟩) (fun k hk => covered_addRow hm hl
            (fun x hx => .inr (by subst hdb; exact hx)) (by subst hdb; rfl) hk)
          (by subst hdb; rfl) hne) (fun _ => rfl) rfl rfl rfl rfl rfl)
        · simp only [res_setRes]; split <;> rfl
        · simp [res_setRes, Resource.start]
        · have h1 := feeComputed_nonneg hwf.live.books key
          have h2 := hp.fees key
          rw [hbk]
          simp only [if_true] at h2
          simp only [Resource.start]
          split <;> omega
    · cases h

private theorem cmdAmbiguous_ok {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} {key : ResourceKey} {cur : CurrencyId} {rate : Rat}
    {setup unit : Nat} (hwf : StateWf s)
    (h : cmdAmbiguous current s acked tid m order key cur rate setup unit = some eff) :
    EffectOk s eff acked := by
  unfold cmdAmbiguous at h
  split at h
  · cases h
  · rename_i c _
    split at h
    · rename_i hc
      obtain ⟨⟨_, _, ha, _, _, _, _, _, hnd, _⟩, _⟩ := hc
      simp only [current, ite_true, Option.some.injEq] at h
      subst h
      generalize hrec : (⟨order, tid, m, key, cur, s.env.now, none, setup, unit⟩ : ParkedCreate) = r
      have hord : r.order = order := by rw [← hrec]
      have hlive := hwf.live
      have hsnap : SnapOk s.env { s.db with
          unresolved := r :: s.db.unresolved, dispatched := order :: s.db.dispatched } :=
        hlive.frame₀ hlive.books rfl rfl rfl (fun _ h => h)
          (hlive.runway.frame hlive.rate rfl (fun _ _ _ => .of_eq rfl)
            (hlive.runway.creates.cons (hord ▸ hnd) rfl (by rw [hord])))
          (fun k hk ⟨x, hx, he⟩ => (List.mem_cons.mp hx).elim (fun e => by
            have hkk : k = key := by rw [← he, e, ← hrec]
            rw [hkk, ha] at hk; cases hk) (fun h => ⟨x, h, he⟩))
      have hrows : Keeps s.db { s.db with
          unresolved := r :: s.db.unresolved, dispatched := order :: s.db.dispatched } :=
        .same rfl rfl (fun o ho => ⟨List.mem_cons_of_mem _ ho.1, fun x hx => by
          rcases List.mem_cons.mp hx with rfl | hx
          · rintro rfl; exact hnd (hord ▸ ho.1)
          · exact ho.2 x hx⟩)
      have hcov : ∀ k, Covered s.db k → Covered { s.db with
          unresolved := r :: s.db.unresolved, dispatched := order :: s.db.dispatched } k :=
        fun k h => h.imp_right (fun h => h.imp_left
          (fun ⟨x, hx, hk⟩ => ⟨x, List.mem_cons_of_mem _ hx, hk⟩))
      exact .side (eff := { env := s.env, db := _, dispatched := [key.1] })
        (.store hwf hsnap hrows (fun k _ => hcov k) rfl) (fun _ => rfl) rfl rfl rfl rfl rfl
    · cases h

private theorem parkedFor_some {db : Db} {order : OperationId} {r : ParkedCreate}
    (h : parkedFor db order = some r) : r ∈ db.unresolved ∧ r.order = order :=
  ⟨List.mem_of_find?_eq_some h, by simpa using List.find?_some h⟩

/-- An acknowledged posting settles fees; status, clocks and rate stand. -/
private theorem envMono_settle (e : Env) (key : ResourceKey) (n : Nat) :
    EnvMono e (e.setRes key ((e.res key).settle n false)) :=
  .of_res (Nat.le_refl _) (fun k => by rw [res_setRes]; split <;> simp_all [Resource.settle])
    (fun _ h => h) (fun _ h => h)

private theorem settle_bill (e : Env) (key k : ResourceKey) (n : Nat) (p : Bool) :
    ((e.setRes key ((e.res key).settle n p)).res k).status = (e.res k).status := by
  rw [res_setRes]; split
  · rename_i he; rw [he]; rfl
  · rfl

private theorem CreatesOk.drop {db db' : Db} (h : CreatesOk db)
    (hu : ∀ r ∈ db'.unresolved, r ∈ db.unresolved) (hd : db'.dispatched = db.dispatched) :
    CreatesOk db' :=
  ⟨fun x hx => hd ▸ h.1 x (hu x hx), fun x hx y hy => h.2 x (hu x hx) y (hu y hy)⟩

private theorem endWait_order (order : OperationId) (n : Nat) (r : ParkedCreate) :
    (r.endWait order n).order = r.order ∧ (r.endWait order n).key = r.key := by
  unfold ParkedCreate.endWait; split <;> exact ⟨rfl, rfl⟩

private theorem cmdEndWait_ok {s : SystemState} {eff : Effect} {acked : Bool} {order : OperationId}
    (hwf : StateWf s) (h : cmdEndWait current s order = some eff) : EffectOk s eff acked := by
  unfold cmdEndWait at h
  split at h
  · cases h
  · split at h
    · cases h
      have hl := hwf.live
      generalize (s.env.waitEnd order).getD s.env.now = at_
      have hmem : ∀ x ∈ s.db.unresolved.map (ParkedCreate.endWait order at_),
          ∃ y ∈ s.db.unresolved, x = y.endWait order at_ := fun x hx => by
        obtain ⟨y, hy, he⟩ := List.mem_map.mp hx; exact ⟨y, hy, he.symm⟩
      have hcre : CreatesOk { s.db with
          unresolved := s.db.unresolved.map (ParkedCreate.endWait order at_) } := by
        refine ⟨fun x hx => ?_, fun x hx y hy he => ?_⟩
        · obtain ⟨x', hx', rfl⟩ := hmem x hx
          rw [(endWait_order _ _ _).1]; exact hl.runway.creates.1 x' hx'
        · obtain ⟨x', hx', rfl⟩ := hmem x hx
          obtain ⟨y', hy', rfl⟩ := hmem y hy
          rw [(endWait_order _ _ _).1, (endWait_order _ _ _).1] at he
          rw [hl.runway.creates.2 x' hx' y' hy' he]
      refine .side (eff := { env := s.env, db := _, dispatched := [] }) (.store hwf
        (hl.frame₀ hl.books rfl rfl rfl (fun _ h => h)
          (hl.runway.frame hl.rate rfl (fun _ _ _ => .of_eq rfl) hcre)
          (fun k _ ⟨x, hx, he⟩ => by
            obtain ⟨x', hx', rfl⟩ := hmem x hx
            exact ⟨x', hx', (endWait_order _ _ _).2.symm.trans he⟩))
        (.same rfl rfl (fun o ho => ⟨ho.1, fun x hx => ?_⟩)) (fun k _ hk => ?_) rfl)
        (fun _ => rfl) rfl rfl rfl rfl rfl
      · obtain ⟨x', hx', rfl⟩ := hmem x hx
        rw [(endWait_order _ _ _).1]; exact ho.2 x' hx'
      · refine hk.imp_right (Or.imp_left (fun ⟨x, hx, he⟩ =>
          ⟨_, List.mem_map.mpr ⟨x, hx, rfl⟩, ?_⟩))
        rw [(endWait_order _ _ _).2]; exact he
    · cases h

/-- What a recorded lookup that resolves a create says, with the wait it was measured from. -/
private theorem evidenced_some {e : Env} {r : ParkedCreate} {secs : Nat} {p : Finding → Bool}
    (h : evidenced current e r secs p = true) :
    ∃ w f, r.waitEndedAt = some w ∧ f ∈ e.findings ∧ f.order = r.order ∧ f.key = r.key ∧
      w + secs ≤ f.askedAt ∧ p f.result = true := by
  unfold evidenced at h
  split at h
  · cases h
  · rename_i w hw
    obtain ⟨f, hf, h⟩ := List.any_eq_true.mp h
    simp only [Bool.and_eq_true, decide_eq_true_eq] at h
    exact ⟨w, f, by simpa [ParkedCreate.windowStart, current] using hw, hf, h.1.1.1, h.1.1.2,
      h.1.2, h.2⟩

private theorem found_status {e : Env} (h : FactsOk e) {r : ParkedCreate} {secs : Nat}
    (hev : evidenced current e r secs (fun f =>
      decide (f = .found) || (!current.observeConfirmsPresence && decide (f = .gone))) = true) :
    (e.res r.key).status ≠ .absent ∧ (e.res r.key).order = some r.order := by
  obtain ⟨_, f, _, hf, ho, hk, _, hp⟩ := evidenced_some hev
  have := h.facts f hf
  simp only [current, Bool.not_true, Bool.false_and, Bool.or_false, decide_eq_true_eq] at hp
  simpa only [Evidence.Stands, hp, ho, hk] using this

private theorem gone_status {e : Env} (h : FactsOk e) {r : ParkedCreate} {secs : Nat}
    (hev : evidenced current e r secs (fun f => decide (f = .gone)) = true) :
    (e.res r.key).status = .stopped ∧ (e.res r.key).order = some r.order := by
  obtain ⟨_, f, _, hf, ho, hk, _, hp⟩ := evidenced_some hev
  have := h.facts f hf
  simp only [decide_eq_true_eq] at hp
  simpa only [Evidence.Stands, hp, ho, hk] using this

/-- An authoritative search asked past the negative window that came back empty means nothing of the
order was ever placed, and that it is no longer on its way, unless a lookup matched the order. -/
private theorem empty_status {e : Env} {db : Db} (h : FactsOk e) (hpk : ParkedOk e db)
    {r : ParkedCreate} (hr : r ∈ db.unresolved) (hno : matchRecorded e r = false)
    (hev : evidenced current e r e.negativeWindowSecs (fun f => decide (f = .empty true)) = true) :
    (e.res r.key).status = .absent ∧ ∀ q ∈ e.creates, q.order ≠ r.order := by
  obtain ⟨w, f, hw, hf, ho, hk, hask, hp⟩ := evidenced_some hev
  have hst := h.facts f hf
  simp only [decide_eq_true_eq] at hp
  simp only [Evidence.Stands, hp, ho, hk] at hst
  have hout := (hst.resolve_left (fun ⟨w₁, h1, h2⟩ => by
    rw [hpk.ended r hr w hw] at h1; cases h1
    omega)).resolve_left (fun h => by
      rw [show e.matched r.order r.key = false from hno] at h; cases h)
  refine ⟨?_, hout.1⟩
  apply Classical.byContradiction
  intro hne
  exact hout.2.elim hne (fun h => h (hpk.landed r hr hne))

/-- A create that landed is no longer on its way. -/
private theorem landed_left {e : Env} {db : Db} (h : FactsOk e) (hpk : ParkedOk e db)
    (hcr : CreatesOk db) {r : ParkedCreate} (hr : r ∈ db.unresolved)
    (hne : (e.res r.key).status ≠ .absent) : ∀ q ∈ e.creates, q.order ≠ r.order := fun q hq he => by
  obtain ⟨x, h1, h2, h3⟩ := hpk.inFlight q hq
  have hx := hcr.2 x h1 r hr (h2.trans he)
  subst hx
  exact hne (h3 ▸ (h.waiting q hq).1)

private theorem mem_of_dropped {l : List ParkedCreate} {r x : ParkedCreate}
    (h : x ∈ l.filter (fun y => decide (y ≠ r))) : x ∈ l := (List.mem_filter.mp h).1

/-- What was recorded of a machine is what the provider has of it. -/
private theorem seenFor_eq {e : Env} (h : FactsOk e) (r : ParkedCreate) :
    e.seenFor r = (e.res r.key).seen := by
  unfold Env.seenFor
  cases hs : e.findings.findSome? (fun f =>
      if f.order = r.order ∧ f.key = r.key then f.seen else none) with
  | none => rfl
  | some sn =>
    obtain ⟨f, hf, hsn⟩ := List.exists_of_findSome?_eq_some hs
    split at hsn
    · rename_i hk
      rw [h.seen f hf] at hsn
      split at hsn
      · cases hsn; rw [hk.2]; rfl
      · cases hsn
    · cases hsn

private theorem cmdObserved_ok {s : SystemState} {eff : Effect} {acked : Bool} {order : OperationId}
    {credit : Rat} {att : Nat} {cleanup : EpisodeId} (hwf : StateWf s)
    (h : cmdObserved current s acked order credit att cleanup = some eff) :
    EffectOk s eff acked := by
  unfold cmdObserved at h
  split at h
  · cases h
  · rename_i r hr
    rw [seenFor_eq hwf.facts r] at h
    split at h
    · rename_i hc
      obtain ⟨hm, hcr, hev, _, hno, hfresh⟩ := hc
      have hst := (found_status hwf.facts (hev rfl)).1
      cases hb : bookCreateFees current s.db.books r with
      | none => simp [hb] at h
      | some b =>
        simp only [hb, Option.map_some, Option.some.injEq] at h
        subst h
        have hp := bookCreateFees_posted hwf.live.books hb
        have hl := hwf.live
        have heps : ∀ (p : Bool) eid ep, assocGet s.db.episodeList eid = some ep →
            assocGet (if p then s.db.episodeList else assocSet s.db.episodeList cleanup
              ⟨r.machine, .attempting, 0, none⟩) eid = some ep := by
          intro p eid ep he
          cases p with
          | true => exact he
          | false =>
            have hne : eid ≠ cleanup := by rintro rfl; rw [hfresh] at he; cases he
            simp only [Bool.false_eq_true, if_false]
            rw [assocGet_set_other _ _ _ _ hne]; exact he
        generalize ((b.commitment r.tenant (r.machine, r.order)).isSome ||
            !current.lateAttachEnqueuesCleanup) = late at heps ⊢
        generalize hdb : ({ s.db with
            books := b
            machineList := assocSet s.db.machineList r.machine
              (freshRow s.env.now b r (s.env.res r.key).seen credit att)
            episodeList := if late then s.db.episodeList else assocSet s.db.episodeList cleanup
              ⟨r.machine, .attempting, 0, none⟩
            unresolved := s.db.unresolved.filter (fun x => decide (x ≠ r)) } : Db) = db
        have hbk : db.books = b := by rw [← hdb]
        have hml : db.machineList = assocSet s.db.machineList r.machine
            (freshRow s.env.now b r (s.env.res r.key).seen credit att) := by rw [← hdb]
        have hpast := hwf.world.past _ hst
        have hs1 : SnapOk s.env db :=
          hl.addRow hm hno hml (Int.natCast_nonneg r.fees) (by subst hdb; exact hp)
            (by subst hdb; rfl) ⟨hst, rfl, rfl, rfl⟩ (hwf.world.unrated _)
            (fun d => (hwf.world.dated _ d).2.1) (by subst hdb; rfl)
            ⟨rfl, rfl⟩ rfl
            ⟨Rat.le_of_lt (hwf.world.rated _ hst), hcr⟩
            (runway_fresh hl.runway hl.rate (by rw [hml, hbk])
              (hbk ▸ bookCreateFees_shrinks hl.books hb)
              (show (s.env.res r.key).startedAt ≤ s.env.now by omega)
              (hl.runway.creates.drop (fun x hx => by subst hdb; exact mem_of_dropped hx)
                (by subst hdb; rfl)))
            ((hl.uncarried r.key (fun _ _ hx => noRowFor_iff hno hx)).resolve_right
              (fun h => h.2.2 ⟨r, (parkedFor_some hr).1, rfl⟩))
            (fun x hx => by subst hdb; exact mem_of_dropped hx)
        have hfee : db.books.feeComputed r.key = s.db.books.feeComputed r.key + r.fees := by
          rw [hbk]; simpa using hp.fees r.key
        refine .of hwf (hs1.recount (key := r.key) (r := (s.env.res r.key).settle r.fees acked)
            (fun k => res_setRes _ _ _ _) rfl rfl rfl ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩
            (fun m' x hx hk => ?_) (fun hu => ?_) ?_)
          (fun ha => by subst ha; exact envMono_settle _ _ _)
          (hwf.world.recount hst ⟨rfl, rfl, rfl, rfl, rfl, rfl⟩) (fun k hk => settle_bill _ _ _ _ _ ▸ hk)
          (.add hm hml (fun eid ep he => by subst hdb; exact heps late eid ep he)
            (.keep (by subst hdb; rfl) (fun x hx => by subst hdb; exact mem_of_dropped hx)))
          rfl (fun k _ hk => covered_addRow hm hml (fun x hx => ?_)
            (by subst hdb; rfl) hk)
          (fun h => by subst hdb; exact h) (fun inc' hi hc => ⟨inc', by subst hdb; exact hi, hc, rfl⟩)
        · have := hs1.gap m' x hx; rw [hk] at this; exact this
        · exact hs1.gapNoRow r.key hu
        · have := hl.fees r.key
          rw [hfee]
          simp only [Resource.settle]
          split <;> omega
        · by_cases he : x = r
          · exact .inl (by rw [he]; rfl)
          · exact .inr (by subst hdb; exact List.mem_filter.mpr ⟨hx, by simpa using he⟩)
    · cases h

private theorem bookReleaseOwn_cases (b : Books) (r : ParkedCreate) :
    bookReleaseOwn b r = b ∨ ∃ b', bookRelease b r.tenant (r.machine, r.order) = some b' ∧
      bookReleaseOwn b r = b' := by
  unfold bookReleaseOwn
  cases hb : bookRelease b r.tenant (r.machine, r.order) with
  | none => exact .inl rfl
  | some b' => exact .inr ⟨b', rfl, rfl⟩

/-- A resource whose create settles on its machine being gone carries its whole outage from then on. -/
private theorem SnapOk.outage {e : Env} {db : Db} {o : Obligation} (h : SnapOk e db)
    (hno : Unrecorded db o.resource) (hst : (e.res o.resource).status = .stopped)
    (h0 : db.books.outageSecs o.resource = 0) (ha : ¬db.Awaits o.resource) :
    SnapOk e { db with books := bookOutage db.books o (e.res o.resource).unratedSecs } := by
  have hsecs := bookOutage_outageSecs db.books o (e.res o.resource).unratedSecs
  have hw := bookOutage_wf h.books o (e.res o.resource).unratedSecs
  obtain ⟨l, hl⟩ := bookOutage_eq db.books o (e.res o.resource).unratedSecs
  rw [hl] at hsecs hw ⊢
  exact { h with
    books := hw
    split := fun m mr hm => by
      dsimp only
      rw [hsecs, if_neg (hno m mr hm), Nat.add_zero]; exact h.split m mr hm
    uncarried := fun k hk => by
      dsimp only
      rw [hsecs]; split
      · rename_i he; subst he; exact .inr ⟨hst, by rw [h0, Nat.zero_add], ha⟩
      · exact h.uncarried k hk
    runway := h.runway.frame h.rate rfl (fun _ _ _ => .of_eq rfl) h.runway.creates }

private theorem cmdAbsent_ok {s : SystemState} {eff : Effect} {acked : Bool} {order : OperationId}
    (hwf : StateWf s) (h : cmdAbsent current s acked order = some eff) : EffectOk s eff acked := by
  unfold cmdAbsent at h
  split at h
  · cases h
  · rename_i r hr
    dsimp only at h
    split at h
    · cases h
    · rename_i hno
      obtain ⟨hno, hrow⟩ := not_or.mp hno
      have hrow : noRowFor s.db r.key = true := by simpa using hrow
      have hin := (parkedFor_some hr).1
      have hl := hwf.live
      have hrel : (BooksWf (bookReleaseOwn s.db.books r) ∧
          (bookReleaseOwn s.db.books r).record = s.db.books.record) ∧
          ∀ m mr, s.db.machines m = some mr →
            RowBooks s.db.books (bookReleaseOwn s.db.books r) m mr := by
        rcases bookReleaseOwn_cases s.db.books r with he | ⟨b', hb, he⟩ <;> rw [he]
        · exact ⟨⟨hl.books, rfl⟩, fun _ _ _ => .of_eq rfl⟩
        · refine ⟨bookRelease_wf hl.books hb, fun m mr hm => release_rows hl.books hb ?_⟩
          intro hk _
          obtain ⟨rfl, hf⟩ := Prod.mk.inj hk
          exact absurd (by rw [hm]; simp [hf]) hno
      obtain ⟨⟨hrw, hrp⟩, hrb⟩ := hrel
      generalize bookReleaseOwn s.db.books r = b₀ at h hrw hrp hrb
      have hcre : ∀ {b : Books}, CreatesOk { s.db with
          books := b, unresolved := s.db.unresolved.filter (fun x => decide (x ≠ r)) } :=
        hl.runway.creates.drop (fun x hx => mem_of_dropped hx) rfl
      have hkeep : ∀ {b : Books}, Keeps s.db { s.db with
          books := b, unresolved := s.db.unresolved.filter (fun x => decide (x ≠ r)) } :=
        .same rfl rfl (.keep rfl (fun x hx => mem_of_dropped hx))
      have hcov : (s.env.res r.key).status ≠ .billing → ∀ {b : Books} (k : ResourceKey),
          (s.env.res k).status = .billing → Covered s.db k → Covered { s.db with
            books := b
            unresolved := s.db.unresolved.filter (fun x => decide (x ≠ r)) } k := by
        intro hnb b k hb hk
        refine hk.imp_right (Or.imp_left (fun ⟨x, hx, he⟩ => ⟨x, List.mem_filter.mpr ⟨hx, ?_⟩, he⟩))
        simp only [decide_eq_true_eq]
        rintro rfl
        exact hnb (he ▸ hb)
      have hs0 : SnapOk s.env { s.db with
          books := b₀, unresolved := s.db.unresolved.filter (fun x => decide (x ≠ r)) } :=
        hl.frame₀ hrw hrp rfl rfl (fun _ h => h) (hl.runway.frame hl.rate rfl hrb hcre)
          (fun _ _ ⟨x, hx, he⟩ => ⟨x, mem_of_dropped hx, he⟩)
      split at h
      · rename_i hev
        rw [if_pos (show current.matchedGoneBooksOutage = true from rfl)] at h
        have hst := (gone_status hwf.facts hev).1
        have hnb : (s.env.res r.key).status ≠ .billing := by rw [hst]; decide
        cases h
        have hp := bookAbsorbed_posted r hrw
        have hpaid : (bookAbsorbed b₀ r).customerDebited r.key = b₀.customerDebited r.key := by
          simp [Books.customerDebited, bookAbsorbed, sumPostings]
        have hs1 : SnapOk s.env { s.db with
            books := bookAbsorbed b₀ r
            unresolved := s.db.unresolved.filter (fun x => decide (x ≠ r)) } :=
          hs0.frame hp (Int.natCast_nonneg _) (fun hu => hpaid.trans (hs0.unpaid _ hu)) rfl rfl
            (fun _ h => h) (hs0.runway.frame hs0.rate rfl (fun _ _ _ => .of_eq rfl) hcre)
        have habs : (s.env.res r.key).status ≠ .absent := by rw [hst]; decide
        have hun : Unrecorded s.db r.key := fun _ _ hx => noRowFor_iff hrow hx
        have hs2 := hs1.outage (o := r.owes .usage) hun hst
          (((hp.outages _).trans (by simp only [Books.outageSecs, (Books.record_eq hrp).2]; rfl)).trans
            ((hl.uncarried r.key hun).resolve_right (fun h => h.2.2 ⟨r, hin, rfl⟩)))
          (fun ⟨x, hx, he⟩ => by
            obtain ⟨h1, h2⟩ := List.mem_filter.mp hx
            exact absurd (hwf.orders.keys x h1 r hin he) (by simpa using h2))
        have hfee : ∀ k, (bookOutage (bookAbsorbed b₀ r) (r.owes .usage)
            (s.env.res r.key).unratedSecs).feeComputed k = (bookAbsorbed b₀ r).feeComputed k := by
          obtain ⟨l, hl⟩ := bookOutage_eq (bookAbsorbed b₀ r) (r.owes .usage)
            (s.env.res r.key).unratedSecs
          rw [hl]; exact fun _ => rfl
        refine .of hwf (hs2.recount (key := r.key) (r := (s.env.res r.key).settle r.fees acked)
            (fun k => res_setRes _ _ _ _) rfl rfl rfl ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩
            (fun m' x hx hk => ?_) (fun hu => hs2.gapNoRow r.key hu) ?_)
          (fun ha => by subst ha; exact envMono_settle _ _ _)
          (hwf.world.recount habs ⟨rfl, rfl, rfl, rfl, rfl, rfl⟩) (fun k hk => settle_bill _ _ _ _ _ ▸ hk)
          hkeep rfl (fun k hk => hcov hnb k (settle_bill _ _ _ _ _ ▸ hk)) (fun h => h)
          (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩)
        · have := hs1.gap m' x hx; rw [hk] at this; exact this
        · have := hs0.fees r.key
          have := hp.fees r.key
          simp only [if_true] at this
          simp only [Resource.settle]
          dsimp only at *
          rw [hfee]
          split <;> omega
      · split at h
        · rename_i hev
          have hst := (empty_status hwf.facts hwf.orders hin (hev.1 rfl) (hev.2 rfl)).1
          have hnb : (s.env.res r.key).status ≠ .billing := by rw [hst]; decide
          cases h
          exact .store hwf hs0 hkeep (fun k => hcov hnb k) rfl
        · cases h

private theorem cmdDismiss_ok {s : SystemState} {eff : Effect} {acked : Bool} {key : ResourceKey}
    (hwf : StateWf s) (h : cmdDismiss s key = some eff) : EffectOk s eff acked := by
  unfold cmdDismiss at h
  split at h
  · rename_i hnb
    cases h
    refine .store hwf (hwf.live.frame₀ hwf.live.books rfl rfl rfl (fun _ h => h)
      (hwf.live.runway.same rfl rfl rfl rfl)) (.same rfl rfl (fun _ h => h))
      (fun k hb hk => ?_) rfl
    have hne : k ≠ key := fun he => hnb (he ▸ hb)
    exact hk.imp_right (Or.imp_right (fun h => List.mem_filter.mpr ⟨h, by simpa using hne⟩))
  · cases h

/-- A command that touches neither rows, books, records, statuses nor the incident, and takes no
episode away. -/
private theorem aside_ok {s : SystemState} {acked : Bool} {db : Db} {d : List AccountId}
    (hwf : StateWf s) (hb : db.books = s.db.books) (hl : db.machineList = s.db.machineList)
    (hs : db.statusList = s.db.statusList) (hu : db.unresolved = s.db.unresolved)
    (hr : db.reports = s.db.reports) (hi : db.incident = s.db.incident)
    (ho : db.orders = s.db.orders) (hd : db.dispatched = s.db.dispatched)
    (hheld : ∀ eid m, Held s.db eid m → Held db eid m) (hshut : ∀ eid, Shut s.db eid → Shut db eid) :
    EffectOk s { env := s.env, db := db, dispatched := d } acked :=
  .store hwf (hwf.live.frame₀ (hb ▸ hwf.live.books) (by rw [hb]) hl ho
      (fun _ h => by simpa only [Db.status, hs] using h) (hwf.live.runway.same hb hl hu hd)
      (fun _ _ h => by simpa only [Db.Awaits, hu] using h))
    ⟨fun _ mr hm => ⟨mr, by simpa only [Db.machines, hl] using hm, rfl⟩, hheld,
      .keep hd (fun _ h => hu ▸ h), hshut⟩
    (fun _ _ h => by simpa only [Covered, Db.Awaits, Db.machines, hl, hu, hr] using h) hi

private theorem cmdSweep_ok {s : SystemState} {eff : Effect} {acked : Bool} {m : MachineId}
    {eid : EpisodeId} (hwf : StateWf s) (h : cmdSweep current s m eid = some eff) :
    EffectOk s eff acked := by
  unfold cmdSweep at h
  split at h
  · rename_i hfresh
    split at h
    · cases h
      have hkeep : ∀ e ep, assocGet s.db.episodeList e = some ep →
          assocGet (assocSet s.db.episodeList eid ⟨m, .attempting, 0, none⟩) e = some ep := fun e ep h1 => by
        have hne : e ≠ eid := by rintro rfl; rw [hfresh] at h1; cases h1
        rw [assocGet_set_other _ _ _ _ hne]; exact h1
      exact aside_ok hwf rfl rfl rfl rfl rfl rfl rfl rfl
        (fun e m' ⟨ep, h1, h2⟩ => ⟨ep, hkeep e ep h1, h2⟩)
        (fun e ⟨ep, r, h1, h2⟩ => ⟨ep, r, hkeep e ep h1, h2⟩)
    · cases h
  · cases h

/-- What a change of one episode and of its machine's row owes a cancellation: that episode, if it
stood, still does; and the row keeps a fence that is not this episode's. -/
private theorem held_set {db db' : Db} {eid : EpisodeId} {ep ep' : EpisodeRecord}
    {mr mr' : MachineRecord} (hep : assocGet db.episodeList eid = some ep)
    (hmach : ep'.machine = ep.machine) (hm : db.machines ep.machine = some mr)
    (he : db'.episodeList = assocSet db.episodeList eid ep')
    (hl : db'.machineList = assocSet db.machineList ep.machine mr')
    (hself : (∃ r, ep.state = .closed r ∧ r ≠ .funded) ∨
        (ep.state.isOpen = true ∧ mr.fencedBy = some eid) →
      (∃ r, ep'.state = .closed r ∧ r ≠ .funded) ∨
        (ep'.state.isOpen = true ∧ mr'.fencedBy = some eid))
    (hother : ∀ e, e ≠ eid → mr.fencedBy = some e → mr'.fencedBy = some e) :
    ∀ e m, Held db e m → Held db' e m := by
  rintro e m ⟨x, h1, h2, h3⟩
  by_cases hee : e = eid
  · subst hee
    rw [hep] at h1; cases h1
    subst h2
    refine ⟨ep', by rw [he, assocGet_set_self], hmach, ?_⟩
    refine (hself (h3.imp_right (fun ⟨ho, r, hr, hf⟩ => ⟨ho, ?_⟩))).imp_right
      (fun ⟨ho, hf⟩ => ⟨ho, mr', by rw [machines_set hl]; simp, hf⟩)
    rw [hm] at hr; cases hr; exact hf
  · refine ⟨x, by rw [he, assocGet_set_other _ _ _ _ hee]; exact h1, h2,
      h3.imp_right (fun ⟨ho, r, hr, hf⟩ => ⟨ho, ?_⟩)⟩
    by_cases hmm : m = ep.machine
    · subst hmm
      rw [hm] at hr; cases hr
      exact ⟨mr', by rw [machines_set hl]; simp, hother e hee hf⟩
    · exact ⟨r, by rw [machines_set hl]; simp [hmm, hr], hf⟩

private theorem shut_set {db db' : Db} {eid : EpisodeId} {ep ep' : EpisodeRecord}
    (hep : assocGet db.episodeList eid = some ep)
    (he : db'.episodeList = assocSet db.episodeList eid ep')
    (hself : ∀ r, ep.state = .closed r → ep'.state = .closed r) :
    ∀ e, Shut db e → Shut db' e := by
  rintro e ⟨x, r, h1, h2⟩
  by_cases hee : e = eid
  · subst hee
    rw [hep] at h1; cases h1
    exact ⟨ep', r, by rw [he, assocGet_set_self], hself r h2⟩
  · exact ⟨x, r, by rw [he, assocGet_set_other _ _ _ _ hee]; exact h1, h2⟩

private theorem cmdDecide_ok {s : SystemState} {eff : Effect} {acked : Bool} {eid : EpisodeId}
    (hwf : StateWf s) (h : cmdDecide current s eid = some eff) : EffectOk s eff acked := by
  unfold cmdDecide at h
  split at h
  · cases h
  · rename_i ep hep
    split at h
    · cases h
    · rename_i mr hm
      have hrun := hwf.live.runway
      have hw : workerDate current s.env.now s.db.books ep.machine mr =
          mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr) := rfl
      have hk := hrun.marked _ mr hm
      split at h
      · rename_i hc
        obtain ⟨hatt, hg, hfen, _⟩ := hc
        rw [hw] at h
        split at h
        · rename_i hlt
          cases h
          have hnone : mr.fencedBy = none := by
            apply Classical.byContradiction
            intro hf
            have := hrun.spent _ mr hm hf
            simp only [MachineRecord.deriveRunway] at hlt
            omega
          refine row_ok (mr' := { mr with
              runwayUntil := mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr)
              fencedBy := none }) hwf hm rfl rfl ⟨rfl, rfl, rfl⟩ rfl
            (hwf.live.meter _ _ hm).2.1 Rat.le_refl (hwf.live.gone _ mr hm) rfl rfl rfl rfl rfl rfl
            rfl rfl (fun _ hd => funding_of_derived (mr := mr) hk hd) (fun hf => absurd rfl hf)
            (held_set hep (by rfl) hm rfl rfl (fun hs => ?_) (fun e _ hf => ?_))
            (shut_set hep rfl (fun r hr => by rw [hatt] at hr; cases hr))
          · rcases hs with ⟨r, hr, _⟩ | ⟨_, hf⟩
            · rw [hatt] at hr; cases hr
            · rw [hnone] at hf; cases hf
          · rw [hnone] at hf; cases hf
        · rename_i hge
          split at h
          · cases h
            refine row_ok (mr' := { mr with fencedBy := some eid }) hwf hm rfl rfl ⟨rfl, rfl, rfl⟩ rfl
              (hwf.live.meter _ _ hm).2.1 Rat.le_refl (hwf.live.gone _ mr hm) rfl rfl rfl rfl rfl rfl
              rfl rfl (hrun.backed _ mr hm) (fun _ => ?_)
              (held_set (ep' := { ep with decided := some ep.attempt }) hep (by rfl) hm rfl rfl
                (fun hs => ?_) (fun e hne hf => ?_)) (shut_set hep rfl (fun _ hr => hr))
            · have h1 : mr.secondsBought (s.db.books.usable ep.machine mr) = 0 := by
                simp only [MachineRecord.deriveRunway] at hge
                omega
              exact h1
            · exact hs.imp_right (fun ⟨ho, _⟩ => ⟨ho, rfl⟩)
            · rcases hfen with h | h <;> rw [h] at hf <;> cases hf
              exact absurd rfl hne
          · cases h
      · cases h

private theorem settleCall_eq (e : Env) (eid : EpisodeId) (ev : Tables.Event) :
    ∃ l l', e.settleCall eid ev = { e with calls := l, settled := l' } ∧ (∀ c ∈ l, c ∈ e.calls) ∧
      ∀ c ∈ l', c ∈ e.calls ++ e.settled := by
  unfold Env.settleCall
  split
  · refine ⟨_, _, rfl, fun c hc => (List.mem_filter.mp hc).1, fun c hc => ?_⟩
    rcases List.mem_append.mp hc with hc | hc
    · exact List.mem_append_left _ (List.mem_filter.mp hc).1
    · exact List.mem_append_right _ hc
  · exact ⟨e.calls, e.settled, rfl, fun _ h => h, fun _ h => List.mem_append_right _ h⟩

private theorem cmdEpisode_ok {s : SystemState} {eff : Effect} {acked : Bool} {eid : EpisodeId}
    {ev : Tables.Event} (hwf : StateWf s) (h : cmdEpisode current s eid ev = some eff) :
    EffectOk s eff acked := by
  unfold cmdEpisode at h
  split at h
  · cases h
  · rename_i ep hep
    split at h
    · cases h
    · rename_i mr hm
      dsimp only at h
      split at h
      · rename_i hc
        cases h
        have hrun := hwf.live.runway
        obtain ⟨l, l', hl, _⟩ := settleCall_eq s.env eid ev
        rw [hl]
        refine .side (eff := { env := s.env, db := _, dispatched := [] }) (row_ok (mr' := { mr with
            runwayUntil :=
              if ev = .keep ∧ mr.currency ∈ s.env.rated then
                mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr)
              else mr.runwayUntil
            endsAt := (mr.dated s.env ep.machine).endsAt
            fencedBy := if (Tables.episodeStep Tables.currentRows ep.state ev).2 = true ∧
              mr.fencedBy = some eid then none else mr.fencedBy }) hwf hm rfl rfl ⟨rfl, rfl, rfl⟩ rfl
          (hwf.live.meter _ _ hm).2.1 Rat.le_refl (fun hg => by
            have h1 := hwf.live.gone _ mr hm hg
            have h2 := late_dated mr s.env ep.machine (s.env.res mr.key) true
            have h3 := late_dated mr s.env ep.machine (s.env.res mr.key) false
            exact ⟨h1.1, Nat.le_trans h1.2.1 (Nat.add_le_add_left h3 _),
              Nat.le_zero.mp (Nat.le_trans (chargeable_anti h2 h3) (Nat.le_of_eq h1.2.2))⟩)
          rfl rfl rfl rfl rfl rfl rfl rfl (fun hg hd => ?_) (fun hf => ?_)
          (held_set hep (by rfl) hm rfl rfl (fun hs => ?_) (fun e hne hf => ?_))
          (shut_set hep rfl (fun r hr => absurd (by rw [hr]; rfl) hc.2.1)))
          (fun _ => rfl) rfl rfl rfl rfl rfl
        · dsimp only at hd hg
          split at hd
          · exact funding_of_derived (mr := mr) (hrun.marked _ mr hm) hd
          · exact hrun.backed _ mr hm hg hd
        · dsimp only at hf
          split at hf
          · exact absurd rfl hf
          · exact hrun.spent _ mr hm hf
        · obtain ⟨_, hne, hnm, _⟩ := hc
          rcases hs with ⟨r, hr, _⟩ | ⟨ho, hf⟩
          · exfalso; apply hne; rw [hr]; rfl
          · dsimp only
            cases hst : (Tables.episodeStep Tables.currentRows ep.state ev).1.isOpen with
            | false =>
              left
              cases hcl : (Tables.episodeStep Tables.currentRows ep.state ev).1 with
              | closed r =>
                refine ⟨r, rfl, ?_⟩
                rintro rfl
                exact hnm (Tables.funded_only_from_its_rows _ _ ho hcl)
              | _ => rw [hcl] at hst; cases hst
            | true =>
              right
              refine ⟨rfl, ?_⟩
              rw [if_neg]
              · exact hf
              · intro ⟨h2, _⟩
                have := ((Tables.fence_cleared_iff_closes true false ep.state ev).mp h2).2
                have h3 : (Tables.episodeStep Tables.currentRows ep.state ev).1.isOpen = false := this
                rw [hst] at h3; cases h3
        · dsimp only
          rw [if_neg]
          · exact hf
          · intro ⟨_, h2⟩; rw [hf] at h2; cases h2; exact hne rfl
      · cases h

private theorem cmdGone_ok {s : SystemState} {eff : Effect} {acked : Bool} {m : MachineId}
    (hwf : StateWf s) (h : cmdGone current s acked m = some eff) : EffectOk s eff acked := by
  unfold cmdGone at h
  split at h
  · cases h
  · rename_i mr₁ hm₁
    obtain ⟨mr, hm, rfl⟩ := Option.map_eq_some_iff.mp hm₁
    dsimp only [MachineRecord.dated] at h
    generalize mr.endsAt.or (s.env.heardDate m) = ends at h
    rw [show (if current.exitPostsIncrement = true then
      MachineRecord.chargeable current { mr with endsAt := ends } (s.env.res mr.key) else 0) =
      MachineRecord.chargeable current { mr with endsAt := ends } (s.env.res mr.key) from rfl] at h
    split at h
    · rename_i hst
      have hl := hwf.live
      have hsp := hl.split m mr hm
      obtain ⟨hr0, hc0, hc1, hbound⟩ := hl.meter m mr hm
      have hdt : MachineRecord.chargeable current { mr with endsAt := ends } (s.env.res mr.key) ≤
          (s.env.res mr.key).billedSecs - (s.env.res mr.key).unratedSecs -
            (s.env.res mr.key).late current ends true - mr.meteredSecs := chargeable_le_priced _ _
      have hleft : ∀ x : MachineRecord, x.billableFrom = mr.billableFrom → x.endsAt = ends →
          x.meteredSecs = mr.meteredSecs +
            MachineRecord.chargeable current { mr with endsAt := ends } (s.env.res mr.key) →
          mr.absorbedSecs ≤ x.absorbedSecs → x.chargeable current (s.env.res mr.key) = 0 :=
        fun x h1 h2 h3 h4 => Nat.le_zero.mp (Nat.le_trans
          (chargeable_after (mr := { mr with endsAt := ends }) h1 h2 h3 h4)
          (Nat.le_of_eq (Nat.sub_self _)))
      generalize MachineRecord.chargeable current { mr with endsAt := ends }
        (s.env.res mr.key) = dt at h hdt hleft
      split at h
      · cases h
      rename_i b hb
      cases h
      obtain ⟨hbw, hbo, _, hp⟩ := bookIncrement_wf hl.books hr0 hc0 hc1 hb
      have hsh := bookIncrement_shrinks hl.books hr0 hc1 hb
      have husage : b.usageComputed mr.key = s.db.books.usageComputed mr.key +
          Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit := by
        simpa using hp.usage mr.key
      have hcred : Meter.nextCredit (mr.providerRate * (dt : Rat)) mr.roundingCredit =
          mr.roundingCredit +
            ((Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit : Int) : Rat) -
            mr.providerRate * (dt : Rat) := rfl
      have hget := assocGet_map_val (fun (_ : EpisodeId) (x : EpisodeRecord) =>
        if x.machine = m then
          { x with state := (Tables.episodeStep Tables.currentRows x.state .goneWrite).1 } else x)
        s.db.episodeList
      have hout : MachineRecord.outageOwed current { mr with endsAt := ends } (s.env.res mr.key) =
          (s.env.res mr.key).unratedSecs - (s.env.res mr.key).late current ends false -
            mr.absorbedSecs := rfl
      generalize MachineRecord.outageOwed current { mr with endsAt := ends }
        (s.env.res mr.key) = out at hout ⊢
      rw [show MachineRecord.usage { mr with endsAt := ends } m = mr.usage m from rfl]
      have hsecs := bookOutage_outageSecs b (mr.usage m) out
      have hbw := bookOutage_wf hbw (mr.usage m) out
      obtain ⟨l, hl'⟩ := bookOutage_eq b (mr.usage m) out
      rw [hl'] at hsecs hbw ⊢
      generalize s.db.episodeList.map (fun p => (p.1,
        if p.2.machine = m then
          { p.2 with state := (Tables.episodeStep Tables.currentRows p.2.state .goneWrite).1 }
        else p.2)) = eps at hget ⊢
      let mr' : MachineRecord :=
        { mr with
          endsAt := ends
          gone := true, fencedBy := none
          meteredSecs := mr.meteredSecs + dt
          absorbedSecs := mr.absorbedSecs + out
          roundingCredit := Meter.nextCredit (mr.providerRate * (dt : Rat)) mr.roundingCredit }
      have hsh' : Shrinks s.db.books { b with outages := l } := hsh
      have hset : SnapOk s.env { s.db with
          books := { b with outages := l }
          machineList := assocSet s.db.machineList m mr'
          episodeList := eps } := by
        refine hl.setRow (mr' := mr') hm rfl ⟨rfl, rfl, rfl⟩ rfl hp hbw rfl (fun k => ?_)
          (Nat.le_add_right _ _) ⟨by dsimp only [mr']; omega, by dsimp only [mr']; omega⟩
          (clipped_step (hl.clipped m mr hm) hdt hout)
          ⟨hr0, Meter.nextCredit_nonneg _ _, Meter.nextCredit_lt_one _ _, ?_⟩ (Nat.le_add_right _ _)
          (fun _ => ⟨hst, by dsimp only [mr']; omega,
            hleft mr' rfl rfl rfl (Nat.le_add_right _ _)⟩) rfl rfl
          (hl.runway.put (mr' := mr') hl.rate rfl (fun m₁ r₁ _ _ => hsh'.row m₁ r₁) ?_
            (fun hg => by cases hg) (fun hf => absurd rfl hf) hl.runway.creates)
        · have h1 := hsecs k
          have h2 : b.outageSecs k = s.db.books.outageSecs k := by simp only [Books.outageSecs, hbo]
          have h3 : (mr.usage m).resource = mr.key := rfl
          dsimp only [mr'] at h1 ⊢
          rw [h1, h2, h3]; split <;> omega
        · dsimp only [mr']
          rw [husage, Rat.intCast_add, rat_natCast_add, hcred]
          grind
        · have h1 := hl.runway.marked m mr hm
          obtain ⟨h2, _, h3, _⟩ := hl.row m mr hm
          have h4 := hwf.world.past _ h2
          have h5 := hwf.world.unrated mr.key
          simp only [MachineRecord.mark, mr'] at h1 ⊢
          omega
      have hrows : Keeps s.db { s.db with
          books := { b with outages := l }
          machineList := assocSet s.db.machineList m mr'
          episodeList := eps } := by
        refine .setWith (mr' := mr') hm rfl rfl (fun e m' ⟨ep, h1, h2, h3⟩ => ?_) (fun _ h => h)
          (fun e ⟨ep, r, h1, h2⟩ => ⟨_, r, by rw [hget e, h1]; rfl, by
            dsimp only; split
            · rw [h2]; rfl
            · exact h2⟩)
        replace hget := hget e
        rw [h1] at hget
        refine ⟨_, hget, ?_, ?_⟩
        · dsimp only; split <;> exact h2
        · by_cases hmm : ep.machine = m
          · simp only [hmm, if_true]
            left
            rcases h3 with ⟨r, hr, hne⟩ | ⟨ho, _⟩
            · exact ⟨r, by rw [hr]; rfl, hne⟩
            · exact ⟨.resourceGone, by rw [Tables.gone_closes_and_clears _ ho], by decide⟩
          · simp only [hmm, if_false]
            refine h3.imp_right (fun ⟨ho, r, hr, hf⟩ => ⟨ho, r, ?_, hf⟩)
            rw [machines_set (mr' := mr') rfl, if_neg (fun he => hmm (h2.trans he))]; exact hr
      have hkeep : ∀ key, Covered s.db key → Covered { s.db with
          books := { b with outages := l }
          machineList := assocSet s.db.machineList m mr'
          episodeList := eps } key :=
        fun _ hcov => covered_setRow (mr' := mr') hm rfl (by rfl) (by rfl) (by rfl) hcov
      cases acked with
      | false => exact .store hwf hset hrows (fun key _ => hkeep key) rfl
      | true =>
        refine .of hwf (hset.recount (key := mr.key) (r := (s.env.res mr.key).consume (dt + out))
            (fun k => ?_) rfl rfl rfl ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩ (fun m' r hr hk => ?_)
            (fun hu => ?_) ?_)
          (fun h => Bool.noConfusion h) ?_ (fun key hb => ?_) hrows rfl (fun key _ => hkeep key)
          (fun h => h) (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩)
        · simp only [if_true]; exact res_setRes _ _ _ _
        · have hmm : m' = m := hset.uniqueKey m' m r mr' hr
            (by rw [machines_set (mr' := mr') rfl]; exact if_pos rfl) hk
          subst hmm
          rw [machines_set (mr' := mr') rfl, if_pos rfl] at hr
          cases hr
          have := hl.gap m' mr hm
          simp only [Resource.consume, mr']
          omega
        · exact absurd rfl (hu m mr' (by rw [machines_set (mr' := mr') rfl]; exact if_pos rfl))
        · exact hset.fees mr.key
        · simp only [if_true]
          exact hwf.world.recount (hl.row m mr hm).1 ⟨rfl, rfl, rfl, rfl, rfl, rfl⟩
        · simp only [if_true, res_setRes] at hb
          split at hb
          · rename_i he; rw [he]; exact hb
          · exact hb
    · cases h

private theorem status_cons (db : Db) (acc acc' : AccountId) (st : AccountState) :
    (setStatus db acc st).status acc' = if acc' = acc then st else db.status acc' := by
  simp only [Db.status, setStatus, assocGet]
  split <;> rfl

private theorem cmdStatus_ok {s : SystemState} {eff : Effect} {acked : Bool} {acc : AccountId}
    {was now : AccountState} (hn : now ≠ .terminated) (hwf : StateWf s)
    (h : cmdStatus s acc was now = some eff) : EffectOk s eff acked := by
  unfold cmdStatus at h
  split at h
  · cases h
    refine .store hwf (hwf.live.frame₀ hwf.live.books rfl rfl rfl (fun a ha => ?_)
      (hwf.live.runway.same rfl rfl rfl rfl)) (.same rfl rfl (fun _ h => h))
      (fun _ _ h => h) rfl
    rw [status_cons] at ha
    split at ha
    · exact absurd ha hn
    · exact ha
  · cases h

private theorem cmdTerminated_ok {s : SystemState} {eff : Effect} {acked : Bool} {acc : AccountId}
    (hwf : StateWf s) (h : cmdTerminated s acc = some eff) : EffectOk s eff acked := by
  unfold cmdTerminated at h
  split at h
  · cases h
    generalize he : ({ s.env with
        terminated := acc :: s.env.terminated
        resources := s.env.resources.map (fun p => (p.1,
          if p.1.1 = acc ∧ p.2.status = .billing then { p.2 with status := .stopped }
          else p.2)) } : Env) = e'
    have hres : ∀ key, e'.res key =
        if key.1 = acc ∧ (s.env.res key).status = .billing then
          { s.env.res key with status := .stopped } else s.env.res key := by
      intro key
      subst he
      simp only [Env.res]
      rw [assocGet_map_val (fun (k : ResourceKey) (r : Resource) =>
        if k.1 = acc ∧ r.status = .billing then { r with status := .stopped } else r)]
      cases assocGet s.env.resources key <;> simp
    have hterm : e'.terminated = acc :: s.env.terminated := by subst he; rfl
    have hcred : e'.credentials = s.env.credentials := by subst he; rfl
    have hmono : EnvMono s.env e' := by
      refine ⟨by subst he; exact Nat.le_refl _, fun key => ?_, fun key => ?_, fun key hk => ?_,
        fun key => ?_, fun key hk => ?_, fun a ha => by
        rw [hterm]; exact List.mem_cons_of_mem _ ha, fun o ho => by subst he; exact ho,
        fun key d => ?_⟩
      · rw [hres]; split <;> (try dsimp only) <;> omega
      · rw [hres]; split <;> (try dsimp only) <;> omega
      · rw [hres]; split
        · exact ⟨by simp, rfl, rfl, rfl⟩
        · exact ⟨hk, rfl, rfl, rfl⟩
      · rw [hres]; split <;> (try dsimp only) <;> omega
      · rw [hres]; split
        · exact ⟨rfl, rfl, rfl, rfl⟩
        · exact ⟨hk, rfl, rfl, rfl⟩
      · rw [hres]; split <;> exact ⟨Nat.le_refl _, .inl (Nat.le_refl _)⟩
    have hnb : ∀ key, (e'.res key).status = .billing →
        (s.env.res key).status = .billing ∧ e'.res key = s.env.res key ∧ key.1 ≠ acc := by
      intro key hb
      rw [hres] at hb ⊢; split at hb
      · cases hb
      · rename_i hno; exact ⟨hb, if_neg hno, fun ha => hno ⟨ha, hb⟩⟩
    refine .of hwf ?_ (fun _ => hmono) ⟨fun key hk hb => ?_, fun key hb => ?_, fun key hk => ?_,
        fun key => ?_, fun key hb => ?_, fun key => ?_, fun key => ?_, fun key d => ?_⟩
      (fun key hb => (hnb key hb).1)
      (.same rfl rfl (fun _ h => h)) (by subst he; rfl) (fun _ _ h => h) (fun h => h)
      (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩)
    · have hm := hwf.live.mono hmono
      have hs := hm.frame₀ (db' := { s.db with statusList := s.db.statusList }) hm.books rfl rfl rfl
        (fun _ h => h) (hm.runway.same rfl rfl rfl rfl)
      refine { hs with
        terminated := fun a ha => ?_
        runway := hs.runway.same rfl rfl rfl rfl }
      rw [status_cons] at ha
      split at ha
      · rename_i h; rw [hterm, h]; exact List.mem_cons_self
      · exact hm.terminated a ha
    · dsimp only at hk hb
      rw [hterm] at hk
      rcases List.mem_cons.mp hk with hk | hk
      · exact (hnb key hb).2.2 hk
      · exact hwf.world.ended key hk (hnb key hb).1
    · simpa only [Env.credentialOf, hcred] using hwf.world.configured key (hnb key hb).1
    · dsimp only at hk ⊢
      rw [hres] at hk ⊢; split at hk
      · cases hk
      · rename_i hno; rw [if_neg hno]; exact hwf.world.idle key hk
    · dsimp only
      rw [hres]; split
      · rename_i hy; intro _; exact hwf.world.rated key (by rw [hy.2]; decide)
      · exact hwf.world.rated key
    · have hn : e'.now = s.env.now := by subst he; rfl
      dsimp only
      rw [(hnb key hb).2.1, hn]; exact hwf.world.clock key (hnb key hb).1
    · have hn : e'.now = s.env.now := by subst he; rfl
      dsimp only
      rw [hres, hn]; split
      · rename_i hy; intro _; exact hwf.world.past key (by rw [hy.2]; decide)
      · exact hwf.world.past key
    · dsimp only
      rw [hres]; split <;> exact hwf.world.unrated key
    · dsimp only
      rw [hres]; split <;> exact hwf.world.dated key d
  · cases h

private theorem assocGet_const [DecidableEq K] {l : List K} {v w : V} {k : K}
    (h : assocGet (l.map (fun x => (x, v))) k = some w) : w = v := by
  induction l with
  | nil => simp [assocGet] at h
  | cons x xs ih =>
    simp only [List.map_cons, assocGet] at h
    split at h
    · cases h; rfl
    · exact ih h

private theorem assocGet_const_mem [DecidableEq K] {l : List K} {v : V} {k : K} (h : k ∈ l) :
    assocGet (l.map (fun x => (x, v))) k = some v := by
  induction l with
  | nil => cases h
  | cons x xs ih =>
    simp only [List.map_cons, assocGet]
    split
    · rfl
    · rename_i hne
      exact ih ((List.mem_cons.mp h).resolve_left hne)

private theorem refused_eq (s : SystemState) (acc : AccountId) (cred : CredentialId) :
    refusedAccounts current s acc cred =
      ((s.env.credentials.filter (fun p => decide (p.2 = cred) &&
        decide (s.db.status p.1 ≠ .terminated))).map (·.1)).map (fun a => (a, .authHalted)) := by
  simp [refusedAccounts, current, List.map_map, Function.comp_def]

/-- After a refusal's record, an account's status is `authHalted` or what it was. -/
private theorem status_refused {s : SystemState} {acc : AccountId} {cred : CredentialId} {db : Db}
    (hs : db.statusList = refusedAccounts current s acc cred ++ s.db.statusList)
    (acc' : AccountId) : db.status acc' = .authHalted ∨ db.status acc' = s.db.status acc' := by
  have hst : db.status acc' = ((assocGet (refusedAccounts current s acc cred) acc').or
      (assocGet s.db.statusList acc')).getD .healthy := by rw [Db.status, hs, assocGet_append]
  rw [hst]
  cases h : assocGet (refusedAccounts current s acc cred) acc' with
  | none => exact .inr rfl
  | some w =>
    rw [refused_eq] at h
    exact .inl (assocGet_const h)

private theorem refuseCall_eq (e : Env) (k : RequestKind) :
    ∃ l, e.refuseCall k = { e with calls := l } := by
  unfold Env.refuseCall Env.onCall
  split
  · exact ⟨_, rfl⟩
  · exact ⟨e.calls, rfl⟩

private theorem cmdRefusal_ok {s : SystemState} {eff : Effect} {acked : Bool} {req : Request}
    (hwf : StateWf s) (h : cmdRefusal current s req = some eff) : EffectOk s eff acked := by
  unfold cmdRefusal at h
  split at h
  · cases h
  · rename_i cred _
    split at h
    · cases h
      obtain ⟨l, hl⟩ := refuseCall_eq { s.env with
        pending := s.env.pending.erase req
        stoppedCredentials := cred :: s.env.stoppedCredentials } req.kind
      rw [hl]
      refine .side (eff := { env := s.env, db := _, dispatched := [] }) (.store hwf
        (hwf.live.frame₀ hwf.live.books rfl rfl rfl (fun a ha => ?_)
          (hwf.live.runway.same rfl rfl rfl rfl)) (.same rfl rfl (fun _ h => h))
        (fun _ _ h => h) rfl) (fun _ => rfl) rfl rfl rfl rfl rfl
      rcases status_refused (s := s) (acc := req.account) (cred := cred) (db := { s.db with
        statusList := refusedAccounts current s req.account cred ++ s.db.statusList }) rfl a with h | h
      · rw [h] at ha; cases ha
      · exact h ▸ ha
    · cases h

private theorem cmdReplace_ok {s : SystemState} {eff : Effect} {acked : Bool} {acc : AccountId}
    {cred : CredentialId} (hwf : StateWf s) (h : cmdReplace s acc cred = some eff) :
    EffectOk s eff acked := by
  unfold cmdReplace at h
  split at h
  · cases h
    have hmono : EnvMono s.env
        (Env.newProcess { s.env with credentials := assocSet s.env.credentials acc cred }) :=
      .of_res (Nat.le_refl _) (fun _ => rfl) (fun _ h => h) (fun _ h => h)
    refine .of hwf ?_ (fun _ => hmono) (hwf.world.aside (fun _ => rfl) rfl rfl (fun a h => ?_))
      (fun _ h => h) (.same rfl rfl (fun _ h => h)) rfl (fun _ _ h => h) (fun h => h)
      (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩)
    · refine (hwf.live.mono hmono).frame₀ hwf.live.books rfl rfl rfl (fun a ha => ?_)
        (hwf.live.runway.same rfl rfl rfl rfl)
      rw [status_cons] at ha
      split at ha
      · cases ha
      · exact ha
    · simp only [Env.credentialOf, Env.newProcess] at h ⊢
      by_cases he : a = acc
      · subst he; simp [assocGet_set_self]
      · rw [assocGet_set_other _ _ _ _ he]; exact h
  · cases h

/-- An update of the open incident that keeps it open and keeps its completed passes. -/
private theorem incident_ok {s : SystemState} {acked : Bool} {inc inc' : RecoveryIncident}
    {db : Db} {d : List AccountId} (hwf : StateWf s) (hi : s.db.incident = some inc)
    (ho : inc.closedAt = none) (ho' : inc'.closedAt = none)
    (hp : inc'.secondPass = inc.secondPass) (hdb : db.incident = some inc')
    (hb : db.books = s.db.books) (hl : db.machineList = s.db.machineList)
    (hs : db.statusList = s.db.statusList) (hu : db.unresolved = s.db.unresolved)
    (hr : db.reports = s.db.reports) (hor : db.orders = s.db.orders)
    (hd : db.dispatched = s.db.dispatched) (he : db.episodeList = s.db.episodeList) :
    EffectOk s { env := s.env, db := db, dispatched := d } acked :=
  .of hwf (hwf.live.frame₀ (hb ▸ hwf.live.books) (by rw [hb]) hl hor
      (fun _ h => by simpa only [Db.status, hs] using h) (hwf.live.runway.same hb hl hu hd)
      (fun _ _ h => by simpa only [Db.Awaits, hu] using h))
    (fun _ => .refl _) hwf.world (fun _ h => h) (.same hl he (.keep hd (fun _ h => hu ▸ h))) rfl
    (fun _ _ h => by simpa only [Covered, Db.Awaits, Db.machines, hl, hu, hr] using h)
    (fun _ => ⟨inc', hdb, ho'⟩)
    (fun i h _ => by
      dsimp only at h; rw [hdb] at h; cases h; exact ⟨inc, hi, ho, hp⟩)

private theorem cmdMarkStep_ok {s : SystemState} {eff : Effect} {acked : Bool}
    (hwf : StateWf s) (h : cmdMarkStep s = some eff) : EffectOk s eff acked := by
  unfold cmdMarkStep at h
  split at h
  · cases h
  · rename_i inc hi
    split at h
    · rename_i hc
      dsimp only at h
      split at h
      · cases h
        exact incident_ok hwf hi hc.1 (by exact hc.1) (by rfl) rfl rfl rfl rfl rfl rfl rfl rfl rfl
      · split at h
        · cases h
          exact incident_ok hwf hi hc.1 (by exact hc.1) (by rfl) rfl rfl rfl rfl rfl rfl rfl rfl rfl
        · cases h
          exact incident_ok hwf hi hc.1 (by exact hc.1) (by rfl) rfl rfl rfl rfl rfl rfl rfl rfl rfl
    · cases h

/-- After a complete second pass nothing the provider bills on the account is without a record. -/
private theorem unrecordedOn_covers {s : SystemState} (hwf : StateWf s) {db : Db}
    {key : ResourceKey} (hb : (s.env.res key).status = .billing)
    (hl : db.machineList = s.db.machineList)
    (hr : db.reports = unrecordedOn s key.1 ++ s.db.reports) : Covered db key := by
  by_cases hno : noRowFor s.db key = true
  · right; right
    rw [hr]
    refine List.mem_append_left _ (List.mem_map.mpr ?_)
    simp only [Env.res] at hb
    cases hg : assocGet s.env.resources key with
    | none => rw [hg] at hb; cases hb
    | some r => exact ⟨(key, r), List.mem_filter.mpr ⟨assocGet_mem hg, by simp [hno]⟩, rfl⟩
  · left
    simp only [noRowFor, List.all_eq_true, decide_eq_true_eq] at hno
    have ⟨p, hp, hk⟩ : ∃ p ∈ s.db.machineList, p.2.key = key := by
      apply Classical.byContradiction
      intro hx
      exact hno (fun p hp he => hx ⟨p, hp, he⟩)
    exact ⟨p.1, p.2, by
      simpa only [Db.machines, hl] using mem_assocGet hwf.live.noDupMachines hp, hk⟩

private theorem cmdPass_ok {s : SystemState} {eff : Effect} {acked : Bool} {acc : AccountId}
    (hwf : StateWf s) (h : cmdPass current s acc = some eff) : EffectOk s eff acked := by
  unfold cmdPass at h
  split at h
  · cases h
  · rename_i inc hi
    split at h
    · rename_i hc
      split at h
      · cases h
        exact .accept (eff := { env := s.env, db := _, dispatched := [acc] }) acc
          (by exact incident_ok hwf hi hc.1 (by exact hc.1) (by rfl) rfl rfl rfl rfl rfl rfl rfl rfl rfl)
      · split at h
        · cases h
          have hcov : ∀ k, Covered s.db k → Covered { s.db with
              incident := some { inc with secondPass := acc :: inc.secondPass }
              reports := unrecordedOn s acc ++ s.db.reports } k :=
            fun k h => h.imp_right (Or.imp_right (List.mem_append_right _))
          refine .accept (eff := { env := s.env, db := _, dispatched := [acc] }) acc {
            snap := hwf.live.frame₀ hwf.live.books rfl rfl rfl (fun _ h => h)
              (hwf.live.runway.same rfl rfl rfl rfl)
            old := fun _ => .refl _
            world := hwf.world
            rows := .same rfl rfl (fun _ h => h)
            sends := rfl
            covered := fun _ _ => .inr ⟨_, rfl, hc.1⟩
            passed := by
              intro i h1 h2 key hk hb
              cases h1
              rcases List.mem_cons.mp hk with hk | hk
              · subst hk; exact unrecordedOn_covers hwf hb rfl rfl
              · exact hcov key (hwf.passed inc hi hc.1 key hk hb) }
        · cases h
    · cases h

private theorem onIncident_some {s : SystemState} {eff : Effect}
    {f : RecoveryIncident → Option RecoveryIncident} (h : onIncident s f = some eff) :
    ∃ inc inc', s.db.incident = some inc ∧ inc.closedAt = none ∧ f inc = some inc' ∧
      eff = { env := s.env, db := { s.db with incident := some inc' } } := by
  unfold onIncident at h
  split at h
  · cases h
  · rename_i inc hi
    split at h
    · rename_i hc
      cases hf : f inc with
      | none => simp [hf] at h
      | some inc' =>
        simp only [hf, Option.map_some, Option.some.injEq] at h
        exact ⟨inc, inc', hi, hc, hf, h.symm⟩
    · cases h

/-- What an admitted close found on the live store. -/
theorem cmdClose_some {g : Guards} {s : SystemState} {eff : Effect} {id : Nat}
    (h : cmdClose g s id = some eff) :
    ∃ inc, s.db.incident = some inc ∧ inc.closedAt = none ∧ inc.incidentId = id ∧
      inc.stepsCompleted = 3 ∧ (∃ t ∈ inc.graceEndsAt, t ≤ s.env.now) ∧
      s.db.waitingParents = [] ∧
      (if g.everyAccountDischarged then
          s.env.credentials.all (fun p => accountDischarged g s inc p.1)
        else s.env.credentials.any (fun p => accountDischarged g s inc p.1)) = true ∧
      (∀ p ∈ s.db.machineList, CurrencyDischarged s inc p.2.currency) ∧
      eff = { env := s.env, db := { s.db with
        incident := some { inc with closedAt := some s.env.now } } } := by
  unfold cmdClose at h
  obtain ⟨inc, inc', hi, ho, hf, he⟩ := onIncident_some h
  simp only [Option.ite_none_right_eq_some] at hf
  obtain ⟨⟨h1, h2, h3, h4, h5, h6⟩, hf⟩ := hf
  cases hf
  exact ⟨inc, hi, ho, h1, h2, h3, h4, h5, h6, he⟩

private theorem cmdClose_ok {s : SystemState} {eff : Effect} {acked : Bool} {id : Nat}
    (hwf : StateWf s) (h : cmdClose current s id = some eff) : EffectOk s eff acked := by
  obtain ⟨inc, hi, ho, _, _, _, _, hall, _, he⟩ := cmdClose_some h
  subst he
  exact {
    snap := hwf.live.frame₀ hwf.live.books rfl rfl rfl (fun _ h => h)
      (hwf.live.runway.same rfl rfl rfl rfl)
    old := fun _ => .refl _
    world := hwf.world
    rows := .same rfl rfl (fun _ h => h)
    sends := rfl
    covered := by
      intro key hb
      left
      cases hcr : s.env.credentialOf key.1 with
      | none => have := hwf.world.configured key hb; rw [hcr] at this; cases this
      | some cred =>
        simp only [current, ite_true, List.all_eq_true] at hall
        have hd := hall (key.1, cred) (assocGet_mem hcr)
        simp only [accountDischarged, Bool.or_eq_true, Bool.and_eq_true, decide_eq_true_eq,
          List.contains_iff_mem] at hd
        rcases hd with hd | hd
        · exact hwf.passed inc hi ho key hd hb
        · exact absurd hb (hwf.world.ended key (hwf.live.terminated _ hd.1.1))
    passed := by
      intro i h1 h2
      cases h1; cases h2 }

private theorem applyCommand_ok {s : SystemState} {eff : Effect} {acked : Bool} {cmd : Command}
    (hwf : StateWf s) (h : applyCommand current s acked cmd = some eff) :
    EffectOk s eff acked := by
  have hbk := hwf.live.books
  cases cmd with
  | enrolTenant tid =>
    exact onBooks_ok hwf h (fun _ hb => ⟨bookEnrol_wf hbk hb, fun m mr _ =>
      (bookEnrol_shrinks hb).row m mr⟩)
  | deposit tid amount =>
    exact onBooks_ok hwf h (fun _ hb => ⟨bookDeposit_wf hbk hb, fun m mr _ =>
      (bookDeposit_shrinks hb).row m mr⟩)
  | attributeDeposit src dst amount =>
    exact onBooks_ok hwf h (fun _ hb => ⟨bookAttribute_wf hbk hb, fun m mr _ =>
      (bookAttribute_shrinks hb).row m mr⟩)
  | takeSnapshot tid =>
    exact onBooks_ok hwf h (fun _ hb => ⟨bookSnapshot_wf hbk hb, fun m mr _ =>
      (bookSnapshot_shrinks hb).row m mr⟩)
  | openCommitment tid m order acc purpose amount => exact cmdOpen_ok hwf h
  | extendCommitment tid m amount => exact cmdExtend_ok hwf h
  | openRunway tid m order amount => exact cmdOpenRunway_ok hwf h
  | releaseCommitment tid m order => exact cmdRelease_ok hwf h
  | postFee order amount => exact cmdFee_ok hwf h
  | meterMachine m dt => exact cmdMeter_ok hwf h
  | resetMeterPeriod m =>
    exact onRow_ok hwf h (fun _ _ hf => by
      cases hf; exact ⟨rfl, rfl, ⟨rfl, rfl, rfl, rfl⟩, rfl, rfl, .inr rfl, ⟨rfl, rfl, rfl⟩, .inl rfl⟩)
  | rederiveRunway m =>
    refine onRow_ok hwf h (fun mr mr' hf => ?_)
    split at hf
    · cases hf; exact ⟨rfl, rfl, ⟨rfl, rfl, rfl, rfl⟩, rfl, rfl, .inl rfl, ⟨rfl, rfl, rfl⟩, .inr rfl⟩
    · cases hf
  | provisionMachine tid m order key cur rate credit att setup unit => exact cmdProvision_ok hwf h
  | ambiguousCreate tid m order key cur rate setup unit => exact cmdAmbiguous_ok hwf h
  | endCreateWait order => exact cmdEndWait_ok hwf h
  | resolveObserved order credit att cleanup => exact cmdObserved_ok hwf h
  | resolveAbsent order => exact cmdAbsent_ok hwf h
  | dismissReport key => exact cmdDismiss_ok hwf h
  | sweepExhausted m eid => exact cmdSweep_ok hwf h
  | decideCancellation eid => exact cmdDecide_ok hwf h
  | episodeEvent eid ev => exact cmdEpisode_ok hwf h
  | recordGone m => exact cmdGone_ok hwf h
  | releaseAttachment m =>
    refine onRow_ok hwf h (fun mr mr' hf => ?_)
    split at hf
    · cases hf
    · cases hf; exact ⟨rfl, rfl, ⟨rfl, rfl, rfl, rfl⟩, rfl, rfl, .inl rfl, ⟨rfl, rfl, rfl⟩, .inl rfl⟩
  | recordUnreachable acc => exact cmdStatus_ok (by decide) hwf h
  | recordHealthy acc => exact cmdStatus_ok (by decide) hwf h
  | recordTerminated acc => exact cmdTerminated_ok hwf h
  | authRefusal req => exact cmdRefusal_ok hwf h
  | replaceCredential acc cred => exact cmdReplace_ok hwf h
  | startParent op =>
    cases h; exact aside_ok hwf rfl rfl rfl rfl rfl rfl rfl rfl (fun _ _ h => h) (fun _ h => h)
  | resolveParent op =>
    cases h; exact aside_ok hwf rfl rfl rfl rfl rfl rfl rfl rfl (fun _ _ h => h) (fun _ h => h)
  | markStep => exact cmdMarkStep_ok hwf h
  | accountPass acc => exact cmdPass_ok hwf h
  | recordAttestation att =>
    obtain ⟨inc, inc', hi, ho, hf, he⟩ := onIncident_some h
    subst he
    split at hf
    · cases hf
      exact incident_ok hwf hi ho (by exact ho) (by rfl) rfl rfl rfl rfl rfl rfl rfl rfl rfl
    · cases hf
  | closeIncident id => exact cmdClose_ok hwf h

/-! ## What is with the provider -/

/-- Every resource kept its order, what a read shows of it and its place in life: absent stayed absent,
and nothing stopped came back. -/
private structure SameLife (e e' : Env) : Prop where
  absent  : ∀ key, (e'.res key).status = .absent ↔ (e.res key).status = .absent
  stopped : ∀ key, (e.res key).status = .stopped → (e'.res key).status = .stopped
  order   : ∀ key, (e'.res key).order = (e.res key).order
  seen    : ∀ key, (e'.res key).seen = (e.res key).seen

private theorem SameLife.start {e e' : Env} (h : SameLife e e') (key : ResourceKey) :
    (e'.res key).startedAt = (e.res key).startedAt := congrArg Seen.startedAt (h.seen key)

private theorem SameLife.of_res {e e' : Env} (h : ∀ key, e'.res key = e.res key) : SameLife e e' :=
  ⟨fun k => by rw [h], fun k => by rw [h]; exact id, fun k => by rw [h], fun k => by rw [h]⟩

private theorem SameLife.setRes {e : Env} {key : ResourceKey} {r : Resource}
    (h : r.status = (e.res key).status ∧ r.order = (e.res key).order ∧
      r.seen = (e.res key).seen) : SameLife e (e.setRes key r) := by
  refine ⟨fun k => ?_, fun k => ?_, fun k => ?_, fun k => ?_⟩ <;> rw [res_setRes] <;> split
  · rename_i he; rw [he, h.1]
  · exact Iff.rfl
  · rename_i he; rw [he, h.1]; exact id
  · exact id
  · rename_i he; rw [he, h.2.1]
  · rfl
  · rename_i he; rw [he, h.2.2]
  · rfl

/-- A recorded end of a wait stands; the only new one is recorded now. -/
private def WaitsOn (e e' : Env) : Prop :=
  ∀ o, e'.waitEnd o = e.waitEnd o ∨ (e.waitEnd o = none ∧ e'.waitEnd o = some e'.now)

private theorem WaitsOn.within {e e' : Env} (h : WaitsOn e e')
    (hn : e'.negativeWindowSecs = e.negativeWindowSecs) {o : OperationId} {t : Nat}
    (hw : e.withinWindow o t) : e'.withinWindow o t := by
  obtain ⟨w, h1, h2⟩ := hw
  rcases h o with h | ⟨h, _⟩
  · exact ⟨w, by rw [h]; exact h1, by rw [hn]; exact h2⟩
  · rw [h] at h1; cases h1

/-- A recorded lookup is one more; what the earlier ones matched is matched still. -/
private theorem matched_cons {e e' : Env} {f : Evidence} (h : e'.findings = f :: e.findings)
    {o : OperationId} {k : ResourceKey} (hm : e.matched o k = true) : e'.matched o k = true := by
  unfold Env.matched at hm ⊢
  rw [h, List.any_cons, hm, Bool.or_true]

/-- Forgetting one order leaves what was matched of every other. -/
private theorem forget_matched {e : Env} {order o : OperationId} {k : ResourceKey} (h : o ≠ order)
    (hm : e.matched o k = true) : (e.forget order).matched o k = true := by
  obtain ⟨g, hg, hd⟩ := List.any_eq_true.mp hm
  refine List.any_eq_true.mpr ⟨g, List.mem_filter.mpr ⟨hg, ?_⟩, hd⟩
  have := (of_decide_eq_true hd).1
  simpa [this] using h

private theorem FactsOk.quiet {e e' : Env} (h : FactsOk e) (hl : SameLife e e')
    (hc : ∀ q ∈ e'.creates, q ∈ e.creates) (hf : ∀ f ∈ e'.findings, f ∈ e.findings)
    (hn : e'.negativeWindowSecs = e.negativeWindowSecs)
    (hw : WaitsOn e e' := by exact fun _ => .inl rfl)
    (hle : e.now ≤ e'.now := by first | exact Nat.le_refl _ | exact Nat.le_add_right _ _)
    (hm : ∀ o k, e.matched o k = true → e'.matched o k = true := by exact fun _ _ h => h) :
    FactsOk e' := by
  refine ⟨fun q hq => ?_, fun f hf' => ?_, fun f hf' => by rw [h.seen f (hf f hf'), hl.seen],
    fun o w ho => ?_⟩
  · have := h.waiting q (hc q hq)
    exact ⟨(hl.absent _).mpr this.1, this.2⟩
  · have := h.facts f (hf f hf')
    unfold Evidence.Stands at this ⊢
    split <;> rename_i hr <;> rw [hr] at this <;> dsimp only at this
    · exact ⟨fun ha => this.1 ((hl.absent _).mp ha), (hl.order _).trans this.2⟩
    · exact ⟨hl.stopped _ this.1, (hl.order _).trans this.2⟩
    · rw [hl.absent, hl.order]
      exact this.imp (hw.within hn) (Or.imp (hm _ _) (fun h => ⟨fun q hq => h.1 q (hc q hq), h.2⟩))
    · trivial
    · trivial
  · rcases hw o with h1 | ⟨_, h1⟩
    · exact Nat.le_trans (h.ended o w (h1 ▸ ho)) hle
    · rw [h1] at ho; cases ho; exact Nat.le_refl _

private theorem ParkedOk.quiet {e e' : Env} {db : Db} (h : ParkedOk e db) (hl : SameLife e e')
    (hc : ∀ q ∈ e'.creates, q ∈ e.creates) (hi : ∀ o ∈ e.issued, o ∈ e'.issued)
    (hw : WaitsOn e e' := by exact fun _ => .inl rfl) : ParkedOk e' db where
  slots := fun tid k c hk => hi _ (h.slots tid k c hk)
  funded := fun m mr hm => hi _ (h.funded m mr hm)
  parked := fun r hr => hi _ (h.parked r hr)
  keys := h.keys
  landed := fun r hr hne => by
    rw [hl.order]
    exact h.landed r hr (fun ha => hne ((hl.absent _).mpr ha))
  inFlight := fun q hq => h.inFlight q (hc q hq)
  ended := fun r hr w hr' => by
    have h1 := h.ended r hr w hr'
    refine (hw r.order).elim (fun h => h.trans h1) (fun h => ?_)
    rw [h.1] at h1; cases h1

/-- The store changed in nothing `ParkedOk` reads, or only gave commitments up. -/
private theorem ParkedOk.store {e : Env} {db db' : Db} (h : ParkedOk e db)
    (hb : ∀ tid k c, db'.books.commitment tid k = some c → ∃ c₀, db.books.commitment tid k = some c₀)
    (hm : ∀ m mr', db'.machines m = some mr' → ∃ mr, db.machines m = some mr ∧
      mr'.fundedBy = mr.fundedBy)
    (hu : db'.unresolved = db.unresolved) : ParkedOk e db' where
  slots := fun tid k c hk => by obtain ⟨c₀, h₀⟩ := hb tid k c hk; exact h.slots tid k c₀ h₀
  funded := fun m mr' hm' => by obtain ⟨mr, h₀, he⟩ := hm m mr' hm'; exact he ▸ h.funded m mr h₀
  parked := hu ▸ h.parked
  keys := hu ▸ h.keys
  landed := hu ▸ h.landed
  inFlight := hu ▸ h.inFlight
  ended := hu ▸ h.ended

private theorem Shrinks.back {b b' : Books} (h : Shrinks b b') (tid : TenantId) (k : Slot)
    (c : Commitment) (hc : b'.commitment tid k = some c) : ∃ c₀, b.commitment tid k = some c₀ := by
  rcases h tid k with h | ⟨c₀, _, h1, _, _⟩
  · exact ⟨c, h ▸ hc⟩
  · exact ⟨c₀, h1⟩

private theorem CallsOk.same {e e' : Env} (h : CallsOk e) (hc : ∀ c ∈ e'.calls, c ∈ e.calls)
    (hn : e'.now = e.now) (hv : e'.visibilitySecs = e.visibilitySecs)
    (hs : ∀ c ∈ e'.settled, c ∈ e.calls ++ e.settled := by
      exact fun _ h => List.mem_append_right _ h)
    (hx : e'.cancelsSent = e.cancelsSent := by rfl) : CallsOk e' :=
  ⟨fun c h1 c' h2 => h.single c (hc c h1) c' (hc c' h2), fun c h1 => h.told c (hc c h1),
    fun c h1 => by rw [hn, hv]; exact h.late c (hc c h1), hx ▸ h.once, fun c h1 => by
      rw [hx]
      exact h.logged c ((List.mem_append.mp h1).elim
        (fun h => List.mem_append_left _ (hc c h)) (hs c)),
    fun c h1 => (List.mem_append.mp (hs c h1)).elim (h.told c) (h.kept c)⟩

/-- Every call was rewritten by one rule that keeps its episode, machine and attempt. -/
private theorem CallsOk.map {e e' : Env} (h : CallsOk e) (f : CancelCall → CancelCall)
    (hc : e'.calls = e.calls.map f)
    (hid : ∀ c, (f c).episode = c.episode ∧ (f c).machine = c.machine ∧ (f c).attempt = c.attempt)
    (hok : ∀ c ∈ e.calls, (∀ o, (f c).known = .answered o → (f c).fate = some o) ∧
      ∀ t, (f c).known = .lost t → t + e'.visibilitySecs ≤ e'.now → (f c).fate ≠ none)
    (hs : e'.settled = e.settled := by rfl) (hx : e'.cancelsSent = e.cancelsSent := by rfl) :
    CallsOk e' ∧ ∀ c ∈ e'.calls, ∃ c₀ ∈ e.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine := by
  have hmem : ∀ c ∈ e'.calls, ∃ c₀ ∈ e.calls, f c₀ = c := fun c hx => by
    rw [hc] at hx; exact List.mem_map.mp hx
  refine ⟨⟨fun c h1 c' h2 he => ?_, fun c h1 => ?_, fun c h1 => ?_, hx ▸ h.once, fun c h1 => ?_,
    hs ▸ h.kept⟩, fun c h1 => ?_⟩
  · obtain ⟨c₀, m₀, rfl⟩ := hmem c h1
    obtain ⟨c₁, m₁, rfl⟩ := hmem c' h2
    rw [(hid c₀).1, (hid c₁).1] at he
    rw [h.single c₀ m₀ c₁ m₁ he]
  · obtain ⟨c₀, m₀, rfl⟩ := hmem c h1; exact (hok c₀ m₀).1
  · obtain ⟨c₀, m₀, rfl⟩ := hmem c h1; exact (hok c₀ m₀).2
  · rw [hx]
    rcases List.mem_append.mp h1 with h1 | h1
    · obtain ⟨c₀, m₀, rfl⟩ := hmem c h1
      rw [(hid c₀).1, (hid c₀).2.1, (hid c₀).2.2]
      exact h.logged c₀ (List.mem_append_left _ m₀)
    · exact h.logged c (List.mem_append_right _ (hs ▸ h1))
  · obtain ⟨c₀, m₀, rfl⟩ := hmem c h1; exact ⟨c₀, m₀, (hid c₀).1.symm, (hid c₀).2.1.symm⟩

private theorem expire_id (now vis : Nat) (c : CancelCall) :
    (c.expire now vis).episode = c.episode ∧ (c.expire now vis).machine = c.machine ∧
      (c.expire now vis).attempt = c.attempt ∧ (c.expire now vis).known = c.known := by
  unfold CancelCall.expire
  split
  · split <;> exact ⟨rfl, rfl, rfl, rfl⟩
  · exact ⟨rfl, rfl, rfl, rfl⟩

private theorem expire_ok {now vis : Nat} {c : CancelCall}
    (h : ∀ o, c.known = .answered o → c.fate = some o) :
    (∀ o, (c.expire now vis).known = .answered o → (c.expire now vis).fate = some o) ∧
      ∀ t, (c.expire now vis).known = .lost t → t + vis ≤ now → (c.expire now vis).fate ≠ none := by
  refine ⟨fun o ho => ?_, fun t ht hle => ?_⟩
  · rw [(expire_id _ _ _).2.2.2] at ho
    unfold CancelCall.expire; rw [ho]; exact h o ho
  · rw [(expire_id _ _ _).2.2.2] at ht
    unfold CancelCall.expire; rw [ht]; dsimp only
    split
    · simp
    · rename_i hn; exact fun hf => hn ⟨hf, hle⟩

private theorem lose_id (now vis : Nat) (c : CancelCall) :
    (c.lose now vis).episode = c.episode ∧ (c.lose now vis).machine = c.machine ∧
      (c.lose now vis).attempt = c.attempt := by
  unfold CancelCall.lose
  split
  · exact ⟨(expire_id _ _ _).1, (expire_id _ _ _).2.1, (expire_id _ _ _).2.2.1⟩
  · exact ⟨rfl, rfl, rfl⟩

private theorem lose_ok {now vis : Nat} {c : CancelCall}
    (h : ∀ o, c.known = .answered o → c.fate = some o)
    (hl : ∀ t, c.known = .lost t → t + vis ≤ now → c.fate ≠ none) :
    (∀ o, (c.lose now vis).known = .answered o → (c.lose now vis).fate = some o) ∧
      ∀ t, (c.lose now vis).known = .lost t → t + vis ≤ now → (c.lose now vis).fate ≠ none := by
  unfold CancelCall.lose
  split
  · exact expire_ok (fun o ho => by cases ho)
  · exact ⟨h, hl⟩

private theorem CallsOk.newProcess {e : Env} (h : CallsOk e) :
    CallsOk e.newProcess ∧ ∀ c ∈ e.newProcess.calls,
      ∃ c₀ ∈ e.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine :=
  h.map (CancelCall.lose e.now e.visibilitySecs) rfl (lose_id _ _)
    (fun c hc => lose_ok (h.told c hc) (h.late c hc))

private theorem CallsOk.elapse {e : Env} (h : CallsOk e) (dt : Nat) (outage : Bool)
    (priced : List CurrencyId) :
    CallsOk (e.elapse dt outage priced) ∧ ∀ c ∈ (e.elapse dt outage priced).calls,
      ∃ c₀ ∈ e.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine :=
  h.map (CancelCall.expire (e.now + dt) e.visibilitySecs) rfl
    (fun c => ⟨(expire_id _ _ c).1, (expire_id _ _ c).2.1, (expire_id _ _ c).2.2.1⟩) (fun c hc => expire_ok (h.told c hc))

/-- One episode's call was rewritten, by the provider's answer or by its silence. -/
private theorem CallsOk.onCall {e e₀ : Env} (h : CallsOk e) (hc : e₀.calls = e.calls)
    (hn : e₀.now = e.now) (hv : e₀.visibilitySecs = e.visibilitySecs)
    (eid : EpisodeId) (f : CancelCall → CancelCall)
    (hid : ∀ c, (f c).episode = c.episode ∧ (f c).machine = c.machine ∧ (f c).attempt = c.attempt)
    (hok : ∀ c ∈ e.calls, (∀ o, (f c).known = .answered o → (f c).fate = some o) ∧
      ∀ t, (f c).known = .lost t → t + e.visibilitySecs ≤ e.now → (f c).fate ≠ none)
    (hs : e₀.settled = e.settled := by rfl) (hx : e₀.cancelsSent = e.cancelsSent := by rfl) :
    CallsOk (e₀.onCall eid f) ∧ ∀ c ∈ (e₀.onCall eid f).calls,
      ∃ c₀ ∈ e.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine := by
  refine h.map (fun c => if c.episode = eid then f c else c)
    (by simp only [Env.onCall, hc]) (fun c => ?_) (fun c hm => ?_) hs hx
  · dsimp only; split
    · exact hid c
    · exact ⟨rfl, rfl, rfl⟩
  · dsimp only
    rw [show (e₀.onCall eid f).visibilitySecs = e.visibilitySecs from hv,
      show (e₀.onCall eid f).now = e.now from hn]
    split
    · exact hok c hm
    · exact ⟨h.told c hm, h.late c hm⟩

private theorem callFor_some {e : Env} {eid : EpisodeId} {c : CancelCall}
    (h : e.callFor eid = some c) : c ∈ e.calls ∧ c.episode = eid :=
  ⟨List.mem_of_find?_eq_some h, by simpa using List.find?_some h⟩

private theorem callFor_none {e : Env} {eid : EpisodeId} (h : e.callFor eid = none) :
    ∀ c ∈ e.calls, c.episode ≠ eid := by
  simpa [Env.callFor] using List.find?_eq_none.mp h

/-- One row was replaced: its fence stood and a recorded absence was kept; no episode went away. -/
private theorem Stands.set {db db' : Db} {m : MachineId} {mr mr' : MachineRecord}
    (hm : db.machines m = some mr) (hf : mr'.fencedBy = mr.fencedBy)
    (hg : mr.gone = true → mr'.gone = true)
    (hl : db'.machineList = assocSet db.machineList m mr') (he : db'.episodeList = db.episodeList)
    {eid : EpisodeId} {m' : MachineId} (h : Stands db eid m') : Stands db' eid m' := by
  obtain ⟨r, h1, h2⟩ := h
  by_cases e' : m' = m
  · subst e'
    rw [hm] at h1; cases h1
    exact ⟨mr', by rw [machines_set hl]; simp, h2.imp hg (fun h => ⟨hf.trans h.1, he ▸ h.2⟩)⟩
  · exact ⟨r, by rw [machines_set hl]; simp [e', h1], h2.imp_right (fun h => ⟨h.1, he ▸ h.2⟩)⟩

private theorem Stands.keep {db db' : Db}
    (hm : ∀ m mr, db.machines m = some mr → db'.machines m = some mr)
    (he : ∀ eid ep, assocGet db.episodeList eid = some ep → assocGet db'.episodeList eid = some ep)
    {eid : EpisodeId} {m : MachineId} (h : Stands db eid m) : Stands db' eid m := by
  obtain ⟨r, h1, h2⟩ := h
  exact ⟨r, hm m r h1, h2.imp_right (fun ⟨h3, ep, h4, h5⟩ => ⟨h3, ep, he eid ep h4, h5⟩)⟩

/-- One episode and its machine's row were replaced together. -/
private theorem Stands.pair {db db' : Db} {eid : EpisodeId} {ep ep' : EpisodeRecord}
    {mr mr' : MachineRecord} (hep : assocGet db.episodeList eid = some ep)
    (hmach : ep'.machine = ep.machine) (hm : db.machines ep.machine = some mr)
    (he : db'.episodeList = assocSet db.episodeList eid ep')
    (hl : db'.machineList = assocSet db.machineList ep.machine mr')
    (hg : mr.gone = true → mr'.gone = true) {e : EpisodeId} {m : MachineId}
    (hself : e = eid → mr.fencedBy = some eid → ep.state.isOpen = true →
      mr'.fencedBy = some eid ∧ ep'.state.isOpen = true)
    (hother : e ≠ eid → mr.fencedBy = some e → mr'.fencedBy = some e)
    (h : Stands db e m) : Stands db' e m := by
  obtain ⟨r, h1, h2⟩ := h
  by_cases hmm : m = ep.machine
  · subst hmm
    rw [hm] at h1; cases h1
    refine ⟨mr', by rw [machines_set hl]; simp, h2.imp hg (fun ⟨h3, x, h4, h5, h6⟩ => ?_)⟩
    by_cases hee : e = eid
    · subst hee
      rw [hep] at h4; cases h4
      obtain ⟨k1, k2⟩ := hself rfl h3 h6
      exact ⟨k1, ep', by rw [he, assocGet_set_self], hmach, k2⟩
    · exact ⟨hother hee h3, x, by rw [he, assocGet_set_other _ _ _ _ hee]; exact h4, h5, h6⟩
  · refine ⟨r, by rw [machines_set hl]; simp [hmm, h1], h2.imp_right (fun ⟨h3, x, h4, h5, h6⟩ => ?_)⟩
    have hee : e ≠ eid := by rintro rfl; rw [hep] at h4; cases h4; exact hmm h5.symm
    exact ⟨h3, x, by rw [he, assocGet_set_other _ _ _ _ hee]; exact h4, h5, h6⟩

private theorem StateWf.standsLive {s : SystemState} (hwf : StateWf s) :
    ∀ c ∈ s.env.calls, Stands s.db c.episode c.machine :=
  fun c hc => hwf.stands c hc _ (retains_live hwf.acksRecord)

/-- An effect that sends the provider nothing and drops nothing it was sent. -/
private theorem SentOk.of {s : SystemState} {eff : Effect} {acked : Bool} (hwf : StateWf s)
    (hl : SameLife s.env eff.env) (hc : ∀ q ∈ eff.env.creates, q ∈ s.env.creates)
    (hf : ∀ f ∈ eff.env.findings, f ∈ s.env.findings)
    (hk : ∀ c ∈ eff.env.calls, c ∈ s.env.calls) (hi : ∀ o ∈ s.env.issued, o ∈ eff.env.issued)
    (hn : eff.env.now = s.env.now ∧ eff.env.visibilitySecs = s.env.visibilitySecs ∧
      eff.env.negativeWindowSecs = s.env.negativeWindowSecs)
    (hp : ParkedOk eff.env s.db → ParkedOk eff.env eff.db)
    (hst : ∀ c ∈ eff.env.calls, Stands s.db c.episode c.machine → Stands eff.db c.episode c.machine)
    (hw : WaitsOn s.env eff.env := by exact fun _ => .inl rfl)
    (hs : ∀ c ∈ eff.env.settled, c ∈ s.env.calls ++ s.env.settled := by
      exact fun _ h => List.mem_append_right _ h)
    (hx : eff.env.cancelsSent = s.env.cancelsSent := by rfl)
    (hm : ∀ o k, s.env.matched o k = true → eff.env.matched o k = true := by
      exact fun _ _ h => h) : SentOk s eff acked where
  calls := hwf.calls.same hk hn.1 hn.2.1 hs hx
  facts := hwf.facts.quiet hl hc hf hn.2.2 hw (Nat.le_of_eq hn.1.symm) hm
  parked := hp (hwf.orders.quiet hl hc hi hw)
  old := fun _ _ h => h.quiet hl hc hi hw
  from_ := fun c h => ⟨c, hk c h, rfl, rfl⟩
  stands := fun c h => hst c h (hwf.standsLive c (hk c h))

/-- The same with the world as it was, outside the accepted credentials. -/
private theorem SentOk.store {s : SystemState} {eff : Effect} {acked : Bool} (hwf : StateWf s)
    (he : ∃ l, eff.env = { s.env with accepted := l })
    (hp : ParkedOk s.env s.db → ParkedOk s.env eff.db)
    (hst : ∀ c ∈ s.env.calls, Stands s.db c.episode c.machine → Stands eff.db c.episode c.machine) :
    SentOk s eff acked := by
  obtain ⟨l, he⟩ := he
  refine .of hwf (by rw [he]; exact .of_res (fun _ => rfl)) (by rw [he]; exact fun _ h => h)
    (by rw [he]; exact fun _ h => h) (by rw [he]; exact fun _ h => h)
    (by rw [he]; exact fun _ h => h) (by rw [he]; exact ⟨rfl, rfl, rfl⟩) (fun _ => ?_)
    (by rw [he]; exact hst) (by rw [he]; exact fun _ => .inl rfl)
    (by rw [he]; exact fun _ h => List.mem_append_right _ h) (by rw [he])
    (by rw [he]; exact fun _ _ h => h)
  rw [he]
  exact (hp hwf.orders).quiet (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h)

/-- The same when neither rows, episodes, unresolved creates nor commitments moved. -/
private theorem SentOk.plain {s : SystemState} {eff : Effect} {acked : Bool} (hwf : StateWf s)
    (he : ∃ l, eff.env = { s.env with accepted := l })
    (hb : ∀ tid k c, eff.db.books.commitment tid k = some c →
      ∃ c₀, s.db.books.commitment tid k = some c₀)
    (hm : eff.db.machineList = s.db.machineList) (hu : eff.db.unresolved = s.db.unresolved)
    (hep : ∀ eid ep, assocGet s.db.episodeList eid = some ep →
      assocGet eff.db.episodeList eid = some ep) : SentOk s eff acked :=
  .store hwf he
    (fun h => h.store hb (fun m mr hx => ⟨mr, by simpa only [Db.machines, hm] using hx, rfl⟩) hu)
    (fun _ _ h => h.keep (fun m mr hx => by simpa only [Db.machines, hm] using hx) hep)

/-- The same when one row was replaced and its fence, its funding order and a recorded absence kept. -/
private theorem SentOk.row {s : SystemState} {db : Db} {acked : Bool} {d : List AccountId}
    {m : MachineId} {mr mr' : MachineRecord} {e : Env} (hwf : StateWf s)
    (hm : s.db.machines m = some mr) (hf : mr'.fencedBy = mr.fencedBy)
    (hfu : mr'.fundedBy = mr.fundedBy) (hg : mr.gone = true → mr'.gone = true)
    (hl : db.machineList = assocSet s.db.machineList m mr') (hep : db.episodeList = s.db.episodeList)
    (hu : db.unresolved = s.db.unresolved)
    (hb : ∀ tid k c, db.books.commitment tid k = some c → ∃ c₀, s.db.books.commitment tid k = some c₀)
    (hlife : SameLife s.env e) (he : e.creates = s.env.creates ∧ e.findings = s.env.findings ∧
      e.calls = s.env.calls ∧ e.issued = s.env.issued ∧ e.now = s.env.now ∧
      e.visibilitySecs = s.env.visibilitySecs ∧ e.negativeWindowSecs = s.env.negativeWindowSecs)
    (hw : WaitsOn s.env e := by exact fun _ => .inl rfl)
    (hs : ∀ c ∈ e.settled, c ∈ s.env.calls ++ s.env.settled := by
      exact fun _ h => List.mem_append_right _ h)
    (hx : e.cancelsSent = s.env.cancelsSent := by rfl) :
    SentOk s { env := e, db := db, dispatched := d } acked := by
  obtain ⟨h1, h2, h3, h4, h5, h6, h7⟩ := he
  refine .of hwf hlife (fun _ h => h1 ▸ h) (fun _ h => h2 ▸ h) (fun _ h => h3 ▸ h)
    (fun _ h => h4 ▸ h) ⟨h5, h6, h7⟩ (fun h => h.store hb (fun m' r hr => ?_) hu)
    (fun _ _ h => h.set hm hf hg hl hep) hw hs hx
    (fun _ _ h => by simpa only [Env.matched, h2, h3] using h)
  rw [machines_set hl] at hr
  split at hr
  · rename_i he; cases hr; exact ⟨mr, he ▸ hm, hfu⟩
  · exact ⟨r, hr, rfl⟩

private theorem onBooks_sent {s : SystemState} {eff : Effect} {acked : Bool} {ob : Option Books}
    (hwf : StateWf s) (h : onBooks s ob = some eff)
    (hb : ∀ b, ob = some b → ∀ tid k c, b.commitment tid k = some c →
      ∃ c₀, s.db.books.commitment tid k = some c₀) : SentOk s eff acked := by
  cases ob with
  | none => simp [onBooks] at h
  | some b =>
    simp only [onBooks, Option.map_some, Option.some.injEq] at h
    subst h
    exact .plain hwf ⟨s.env.accepted, rfl⟩ (hb b rfl) rfl rfl (fun _ _ h => h)

private theorem cmdOpen_sent {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} {acc : AccountId} {purpose : CommitmentPurpose}
    {amount : Int} (hwf : StateWf s)
    (h : cmdOpen current s tid m order acc purpose amount = some eff) : SentOk s eff acked := by
  unfold cmdOpen at h
  split at h
  · cases h
  · obtain ⟨b, hb, rfl⟩ := Option.map_eq_some_iff.mp h
    obtain ⟨_, _, c2⟩ := bookOpen_commitment hb
    refine .of hwf (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) (fun _ h => h)
      (fun _ h => List.mem_cons_of_mem _ h) ⟨rfl, rfl, rfl⟩ (fun h => ?_) (fun _ _ h => h)
    refine { h with slots := fun tid' k c hk => ?_ }
    by_cases he : k = (m, order)
    · rw [he]; exact List.mem_cons_self
    · rw [c2 tid' k (.inl he)] at hk; exact h.slots tid' k c hk

private theorem cmdExtend_sent {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {amount : Int} (hwf : StateWf s) (h : cmdExtend s tid m amount = some eff) :
    SentOk s eff acked := by
  unfold cmdExtend at h
  split at h
  · cases h
  · rename_i mr hm
    split at h
    · obtain ⟨b, hb, rfl⟩ := Option.map_eq_some_iff.mp h
      obtain ⟨_, ⟨c, c0, _⟩, c2⟩ := bookExtend_commitment hb
      refine .row (mr' := mr.rederived s.env.now b m) hwf hm rfl rfl id rfl rfl rfl
        (fun tid' k c' hk => ?_) (.of_res (fun _ => rfl)) ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩
      by_cases he : k = (m, mr.fundedBy) ∧ tid' = tid
      · exact ⟨c, by rw [he.1, he.2]; exact c0⟩
      · exact ⟨c', (c2 tid' k (Classical.not_and_iff_not_or_not.mp he)).symm.trans hk⟩
    · cases h

private theorem cmdOpenRunway_sent {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} {amount : Int} (hwf : StateWf s)
    (h : cmdOpenRunway current s tid m order amount = some eff) : SentOk s eff acked := by
  unfold cmdOpenRunway at h
  split at h
  · cases h
  · rename_i mr hm
    split at h
    · obtain ⟨b, hb, rfl⟩ := Option.map_eq_some_iff.mp h
      obtain ⟨_, _, c2⟩ := bookOpen_commitment hb
      refine .of hwf (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) (fun _ h => h)
        (fun _ h => List.mem_cons_of_mem _ h) ⟨rfl, rfl, rfl⟩ (fun h => ?_)
        (fun _ _ h => by
          refine h.set (mr' := MachineRecord.rederived { mr with fundedBy := order }
            s.env.now b m) hm rfl id ?_ ?_ <;> rfl)
      refine { h with slots := fun tid' k c hk => ?_, funded := fun m' r hr => ?_ }
      · by_cases he : k = (m, order)
        · rw [he]; exact List.mem_cons_self
        · rw [c2 tid' k (.inl he)] at hk; exact h.slots tid' k c hk
      · rw [machines_set rfl] at hr
        split at hr
        · cases hr; exact List.mem_cons_self
        · exact h.funded m' r hr
    · cases h

private theorem release_back {b b' : Books} {tid : TenantId} {k : Slot} (hwf : BooksWf b)
    (h : bookRelease b tid k = some b') (tid' : TenantId) (k' : Slot) (c : Commitment)
    (hc : b'.commitment tid' k' = some c) : ∃ c₀, b.commitment tid' k' = some c₀ := by
  obtain ⟨c1, c2⟩ := bookRelease_commitment hwf h
  by_cases he : k' = k ∧ tid' = tid
  · rw [he.1, he.2, c1] at hc; cases hc
  · exact ⟨c, (c2 tid' k' (Classical.not_and_iff_not_or_not.mp he)).symm.trans hc⟩

private theorem cmdRelease_sent {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} (hwf : StateWf s)
    (h : cmdRelease current s tid m order = some eff) : SentOk s eff acked := by
  unfold cmdRelease at h
  split at h
  · exact onBooks_sent hwf h (fun b hb => release_back hwf.live.books hb)
  · cases h

private theorem cmdFee_sent {s : SystemState} {eff : Effect} {acked : Bool} {order : OperationId}
    {amount : Nat} (hwf : StateWf s) (h : cmdFee current s acked order amount = some eff) :
    SentOk s eff acked := by
  unfold cmdFee at h
  split at h
  · cases h
  · split at h
    · cases h
    · rename_i mr hm
      split at h
      · obtain ⟨b, hb, rfl⟩ := Option.map_eq_some_iff.mp h
        refine .of hwf (.setRes ⟨rfl, rfl, rfl⟩) (fun _ h => h) (fun _ h => h) (fun _ h => h)
          (fun _ h => h) ⟨rfl, rfl, rfl⟩ (fun h => h.store
            (bookDebit_shrinks hwf.live.books (Int.natCast_nonneg _) hb).back
            (fun _ r hr => ⟨r, hr, rfl⟩) rfl) (fun _ _ h => h)
      · cases h

private theorem cmdMeter_sent {s : SystemState} {eff : Effect} {acked : Bool} {m : MachineId}
    {dt : Nat} (hwf : StateWf s) (h : cmdMeter current s acked m dt = some eff) :
    SentOk s eff acked := by
  unfold cmdMeter at h
  split at h
  · cases h
  · rename_i mr₁ hm₁
    obtain ⟨mr, hm, rfl⟩ := Option.map_eq_some_iff.mp hm₁
    dsimp only [MachineRecord.dated] at h
    split at h
    · split at h
      · cases h
      · rename_i b hb
        cases h
        obtain ⟨hr0, _, hc1, _⟩ := hwf.live.meter m mr hm
        have hsh := (bookIncrement_shrinks hwf.live.books hr0 hc1 hb).back
        obtain ⟨l, hl⟩ := bookOutage_eq b
          (MachineRecord.usage { mr with endsAt := mr.endsAt.or (s.env.heardDate m) } m)
          (MachineRecord.outageOwed current { mr with endsAt := mr.endsAt.or (s.env.heardDate m) }
            (s.env.res mr.key))
        rw [hl]
        cases acked with
        | true =>
          refine .row hwf hm ?_ ?_ ?_ rfl rfl rfl hsh (.setRes ⟨rfl, rfl, rfl⟩)
            ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩ <;> first | rfl | exact id
        | false =>
          refine .row hwf hm ?_ ?_ ?_ rfl rfl rfl hsh (.of_res (fun _ => rfl))
            ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩ <;> first | rfl | exact id
    · cases h

private theorem onRow_sent {s : SystemState} {eff : Effect} {acked : Bool} {m : MachineId}
    {f : MachineRecord → Option MachineRecord} (hwf : StateWf s) (h : onRow s m f = some eff)
    (hf : ∀ mr mr', f mr = some mr' → mr'.fencedBy = mr.fencedBy ∧ mr'.fundedBy = mr.fundedBy ∧
      mr'.gone = mr.gone) : SentOk s eff acked := by
  unfold onRow at h
  split at h
  · cases h
  · rename_i mr hm
    obtain ⟨mr', hfm, rfl⟩ := Option.map_eq_some_iff.mp h
    obtain ⟨h1, h2, h3⟩ := hf mr mr' hfm
    exact .row hwf hm h1 h2 (fun hg => h3.trans hg) rfl rfl rfl (fun _ _ c hc => ⟨c, hc⟩)
      (.of_res (fun _ => rfl)) ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩

private theorem noneAwaits_iff {db : Db} {key : ResourceKey} (h : noneAwaits db key = true) :
    ∀ r ∈ db.unresolved, r.key ≠ key := by
  simpa [noneAwaits] using h

/-- Billing starts under `order` on a blank resource. What was recorded of any other order is still
true. -/
private theorem facts_start {e e' : Env} (h : FactsOk e) {key : ResourceKey} {r : Resource}
    (ha : (e.res key).status = .absent) {order : OperationId} (hr : r.order = some order)
    (hres : ∀ k, e'.res k = if k = key then r else e.res k)
    (hc : ∀ q ∈ e'.creates, q ∈ e.creates ∧ q.key ≠ key)
    (hf : ∀ f ∈ e'.findings, f ∈ e.findings ∧ (f.key = key → f.result = .empty true →
      (∀ q ∈ e.creates, q.order ≠ f.order) → f.order ≠ order))
    (hw : ∀ f ∈ e'.findings, ∀ t, e.withinWindow f.order t → e'.withinWindow f.order t)
    (hm : ∀ f ∈ e'.findings, e.matched f.order f.key = true → e'.matched f.order f.key = true)
    (he : ∀ o w, e'.waitEnd o = some w → w ≤ e'.now) : FactsOk e' := by
  have hseen : ∀ f ∈ e'.findings,
      f.seen = if f.result = .found then some (e'.res f.key).seen else none := fun f hf' => by
    have hin := (hf f hf').1
    rw [h.seen f hin]
    split
    · rename_i hfd
      have hst := h.facts f hin
      simp only [Evidence.Stands, hfd] at hst
      have hk : f.key ≠ key := fun hk => hst.1 (hk ▸ ha)
      rw [hres, if_neg hk]
    · rfl
  refine ⟨fun q hq => ?_, fun f hf' => ?_, hseen, he⟩
  · obtain ⟨h1, h2⟩ := hc q hq
    rw [hres, if_neg h2]; exact h.waiting q h1
  · obtain ⟨h1, h2⟩ := hf f hf'
    have := h.facts f h1
    unfold Evidence.Stands at this ⊢
    by_cases hk : f.key = key
    · rw [hres, if_pos hk]
      split <;> rename_i hres' <;> rw [hres'] at this <;> dsimp only at this
      · rw [hk] at this; exact absurd ha this.1
      · rw [hk, ha] at this; cases this.1
      · refine this.imp (hw f hf' _) (Or.imp (hk ▸ hm f hf') (fun h =>
          ⟨fun q hq => h.1 q (hc q hq).1, .inr ?_⟩))
        rw [hr]; intro he; exact h2 hk hres' h.1 (Option.some.inj he).symm
      · trivial
      · trivial
    · rw [hres, if_neg hk]
      split <;> rename_i hres' <;> rw [hres'] at this <;> dsimp only at this
      · exact this
      · exact this
      · exact this.imp (hw f hf' _) (Or.imp (hm f hf') (fun h =>
          ⟨fun q hq => h.1 q (hc q hq).1, h.2⟩))
      · trivial
      · trivial

private theorem forget_waitEnd (e : Env) (order o : OperationId) :
    (e.forget order).waitEnd o = if o = order then none else e.waitEnd o := by
  unfold Env.waitEnd Env.forget
  dsimp only
  induction e.waitEnds with
  | nil => simp [assocGet]
  | cons p rest ih =>
    rcases p with ⟨k, v⟩
    by_cases hk : k = order
    · subst hk
      rw [List.filter_cons_of_neg (by simp), ih]
      by_cases ho : o = k <;> simp [assocGet, ho]
    · rw [List.filter_cons_of_pos (by simpa using hk)]
      by_cases ho : o = k
      · subst ho; simp [assocGet, hk]
      · simp only [assocGet, ho, if_false, ih]

private theorem endWait_waitEnd (e : Env) (order o : OperationId) :
    (e.endWait current order).waitEnd o =
      if o = order ∧ e.waitEnd order = none then some e.now else e.waitEnd o := by
  cases h : e.waitEnd order with
  | some w =>
    simp [Env.endWait, Env.waitEnd, current, show assocGet e.waitEnds order = some w from h]
  | none =>
    by_cases ho : o = order
    · subst ho
      simp [Env.endWait, Env.waitEnd, show assocGet e.waitEnds o = none from h, assocGet]
    · simp [Env.endWait, Env.waitEnd, show assocGet e.waitEnds order = none from h, assocGet, ho]

private theorem cmdProvision_sent {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} {key : ResourceKey} {cur : CurrencyId} {rate credit : Rat}
    {att setup unit : Nat} (hwf : StateWf s)
    (h : cmdProvision current s acked tid m order key cur rate credit att setup unit =
      some eff) : SentOk s eff acked := by
  unfold cmdProvision at h
  split at h
  · cases h
  · rename_i c hslot
    split at h
    · rename_i hc
      obtain ⟨⟨_, _, ha, hm, _, hna, _, _, hnd, _⟩, _, _, hack⟩ := hc
      dsimp only at h
      obtain ⟨b, hb, rfl⟩ := Option.map_eq_some_iff.mp h
      have hna := noneAwaits_iff hna
      have hpk := hwf.orders
      have hres : ∀ k, (Env.accept ((s.env.setRes key (.start order cur rate s.env.now
          (ParkedCreate.fees ⟨order, tid, m, key, cur, s.env.now, none, setup, unit⟩) acked)).forget
            order) key.1).res k = if k = key then (.start order cur rate s.env.now
          (ParkedCreate.fees ⟨order, tid, m, key, cur, s.env.now, none, setup, unit⟩) acked)
            else s.env.res k := fun k => by
        obtain ⟨l, hl⟩ := accept_eq ((s.env.setRes key (.start order cur rate s.env.now
          (ParkedCreate.fees ⟨order, tid, m, key, cur, s.env.now, none, setup, unit⟩) acked)).forget
            order) key.1
        rw [hl]; exact res_setRes _ _ _ _
      generalize hst : (Resource.start order cur rate s.env.now
        (ParkedCreate.fees ⟨order, tid, m, key, cur, s.env.now, none, setup, unit⟩) acked) = st
        at hres ⊢
      have hso : st.order = some order := by rw [← hst]; rfl
      obtain ⟨l, hl⟩ := accept_eq ((s.env.setRes key st).forget order) key.1
      rw [hl] at hres ⊢
      have hrow : ∀ m' r, s.db.machines m' = some r →
          assocGet (assocSet s.db.machineList m (freshRow s.env.now b
            ⟨order, tid, m, key, cur, s.env.now, none, setup, unit⟩ st.seen credit att)) m' = some r :=
        fun m' r hr => by
          have hne : m' ≠ m := by rintro rfl; rw [hm] at hr; cases hr
          rw [assocGet_set_other _ _ _ _ hne]; exact hr
      exact {
        calls := hwf.calls.same (fun _ h => h) rfl rfl
        facts := facts_start hwf.facts ha hso hres
          (fun q hq => ⟨hq, fun he => by
            obtain ⟨r, h1, _, h2⟩ := hpk.inFlight q hq
            exact hna r h1 (h2.trans he)⟩)
          (fun f hf => by
            obtain ⟨h1, h2⟩ := List.mem_filter.mp hf
            exact ⟨h1, fun _ _ _ => by simpa using h2⟩)
          (fun f hf t ⟨w, h1, h2⟩ => by
            have hne : f.order ≠ order := by simpa using (List.mem_filter.mp hf).2
            exact ⟨w, ((forget_waitEnd s.env order f.order).trans (if_neg hne)).trans h1, h2⟩)
          (fun f hf => forget_matched (by simpa using (List.mem_filter.mp hf).2))
          (fun o w h => by
            have h : (s.env.forget order).waitEnd o = some w := h
            rw [forget_waitEnd] at h
            split at h
            · cases h
            · exact hwf.facts.ended o w h)
        parked := {
          slots := fun tid' k c' hk => by
            obtain ⟨c₀, h₀⟩ := (bookCreateFees_shrinks hwf.live.books hb).back tid' k c' hk
            exact hpk.slots tid' k c₀ h₀
          funded := fun m' r hr => by
            rw [machines_set rfl] at hr
            split at hr
            · cases hr; exact hpk.slots tid (m, order) c hslot
            · exact hpk.funded m' r hr
          parked := hpk.parked
          keys := hpk.keys
          landed := fun r hr hne => by
            rw [hres, if_neg (hna r hr)] at hne ⊢; exact hpk.landed r hr hne
          inFlight := hpk.inFlight
          ended := fun r hr w hw => by
            have hne : r.order ≠ order := fun he => hnd (he ▸ hwf.live.runway.creates.1 r hr)
            exact ((forget_waitEnd s.env order r.order).trans (if_neg hne)).trans
              (hpk.ended r hr w hw) }
        old := fun h => by rw [hack rfl] at h; cases h
        from_ := fun c h => ⟨c, h, rfl, rfl⟩
        stands := fun c h => by
          refine (hwf.standsLive c h).keep ?_ ?_
          · exact hrow
          · exact fun _ _ h => h }
    · cases h

private theorem cmdAmbiguous_sent {s : SystemState} {eff : Effect} {acked : Bool} {tid : TenantId}
    {m : MachineId} {order : OperationId} {key : ResourceKey} {cur : CurrencyId} {rate : Rat}
    {setup unit : Nat} (hwf : StateWf s)
    (h : cmdAmbiguous current s acked tid m order key cur rate setup unit = some eff) :
    SentOk s eff acked := by
  unfold cmdAmbiguous at h
  split at h
  · cases h
  · rename_i c hslot
    split at h
    · rename_i hc
      obtain ⟨⟨hr, _, ha, _, _, hna, _, _, hnd, _⟩, hack⟩ := hc
      simp only [current, ite_true, Option.some.injEq] at h
      subst h
      have hna := noneAwaits_iff hna
      have hpk := hwf.orders
      exact {
        calls := hwf.calls.same (fun _ h => h) rfl rfl
        facts := by
          refine ⟨fun q hq => ?_, fun f hf => ?_,
            fun f hf => hwf.facts.seen f (List.mem_filter.mp hf).1, fun o w h => ?_⟩
          · rcases List.mem_cons.mp hq with rfl | hq
            · exact ⟨ha, hr⟩
            · exact hwf.facts.waiting q hq
          · obtain ⟨h1, h2⟩ := List.mem_filter.mp hf
            have := hwf.facts.facts f h1
            unfold Evidence.Stands at this ⊢
            split <;> rename_i hres <;> rw [hres] at this <;> dsimp only at this
            · exact this
            · exact this
            · have h2 : f.order ≠ order := by simpa using h2
              refine this.imp (fun ⟨w, h3, h4⟩ =>
                ⟨w, ((forget_waitEnd s.env order f.order).trans (if_neg h2)).trans h3, h4⟩)
                (Or.imp (forget_matched h2) (fun h => ⟨fun q hq => ?_, h.2⟩))
              rcases List.mem_cons.mp hq with rfl | hq
              · exact fun he => h2 he.symm
              · exact h.1 q hq
            · trivial
            · trivial
          · have h : (s.env.forget order).waitEnd o = some w := h
            rw [forget_waitEnd] at h
            split at h
            · cases h
            · exact hwf.facts.ended o w h
        parked := {
          slots := hpk.slots
          funded := hpk.funded
          parked := fun r hr => by
            rcases List.mem_cons.mp hr with rfl | hr
            · exact hpk.slots tid (m, order) c hslot
            · exact hpk.parked r hr
          keys := fun r hr r' hr' he => by
            rcases List.mem_cons.mp hr with h1 | h1 <;> rcases List.mem_cons.mp hr' with h2 | h2
            · rw [h1, h2]
            · rw [h1] at he; exact absurd he.symm (hna r' h2)
            · rw [h2] at he; exact absurd he (hna r h1)
            · exact hpk.keys r h1 r' h2 he
          landed := fun r hr hne => by
            rcases List.mem_cons.mp hr with rfl | hr
            · exact absurd ha hne
            · exact hpk.landed r hr hne
          inFlight := fun q hq => by
            rcases List.mem_cons.mp hq with rfl | hq
            · exact ⟨_, List.mem_cons_self, rfl, rfl⟩
            · obtain ⟨r, h1, h2⟩ := hpk.inFlight q hq
              exact ⟨r, List.mem_cons_of_mem _ h1, h2⟩
          ended := fun r hr w hw => by
            rcases List.mem_cons.mp hr with rfl | hr
            · cases hw
            · have hne : r.order ≠ order := fun he => hnd (he ▸ hwf.live.runway.creates.1 r hr)
              exact ((forget_waitEnd s.env order r.order).trans (if_neg hne)).trans
                (hpk.ended r hr w hw) }
        old := fun h => by rw [hack rfl] at h; cases h
        from_ := fun c h => ⟨c, h, rfl, rfl⟩
        stands := fun c h => hwf.standsLive c h }
    · cases h

private theorem cmdEndWait_sent {s : SystemState} {eff : Effect} {acked : Bool} {order : OperationId}
    (hwf : StateWf s) (h : cmdEndWait current s order = some eff) : SentOk s eff acked := by
  unfold cmdEndWait at h
  split at h
  · cases h
  · split at h
    · cases h
      have hend : ∀ o, (s.env.endWait current order).waitEnd o =
          if o = order ∧ s.env.waitEnd order = none then some s.env.now else s.env.waitEnd o :=
        endWait_waitEnd s.env order
      refine .of hwf (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h)
        (fun _ h => h) (fun _ h => h) ⟨rfl, rfl, rfl⟩ (fun hpk => ?_) (fun _ _ h => h) (fun o => ?_)
      rotate_left
      · refine (Classical.em (o = order ∧ s.env.waitEnd order = none)).elim (fun h => .inr ?_)
          (fun h => .inl ((hend o).trans (if_neg h)))
        exact ⟨h.1 ▸ h.2, (hend o).trans (if_pos h)⟩
      exact {
        slots := hpk.slots
        funded := hpk.funded
        parked := fun r hr => by
          obtain ⟨x, hx, rfl⟩ := List.mem_map.mp hr
          rw [(endWait_order _ _ _).1]; exact hpk.parked x hx
        keys := fun r hr r' hr' he => by
          obtain ⟨x, hx, rfl⟩ := List.mem_map.mp hr
          obtain ⟨y, hy, rfl⟩ := List.mem_map.mp hr'
          rw [(endWait_order _ _ _).2, (endWait_order _ _ _).2] at he
          rw [hpk.keys x hx y hy he]
        landed := fun r hr hne => by
          obtain ⟨x, hx, rfl⟩ := List.mem_map.mp hr
          rw [(endWait_order _ _ _).2] at hne ⊢
          rw [(endWait_order _ _ _).1]; exact hpk.landed x hx hne
        inFlight := fun q hq => by
          obtain ⟨r, h3, h4, h5⟩ := hwf.orders.inFlight q hq
          exact ⟨_, List.mem_map.mpr ⟨r, h3, rfl⟩, (endWait_order _ _ _).1.trans h4,
            (endWait_order _ _ _).2.trans h5⟩
        ended := fun r hr w hw => by
          obtain ⟨x, hx, rfl⟩ := List.mem_map.mp hr
          rw [(endWait_order _ _ _).1]
          unfold ParkedCreate.endWait at hw
          split at hw
          · rename_i he
            cases hw
            rw [he]
            cases hn : s.env.waitEnd order with
            | none => exact (hend order).trans (if_pos ⟨rfl, hn⟩)
            | some w₀ => exact ((hend order).trans (if_neg (fun h => by rw [hn] at h; cases h.2))).trans hn
          · exact hpk.ended x hx w hw }
    · cases h

/-- Dropping a create that is no longer on its way drops none that may still land. -/
private theorem ParkedOk.drop {e : Env} {db db' : Db} {r : ParkedCreate} (h : ParkedOk e db)
    (hu : db'.unresolved = db.unresolved.filter (fun x => decide (x ≠ r)))
    (hw : ∀ q ∈ e.creates, q.order ≠ r.order)
    (hb : ∀ tid k c, db'.books.commitment tid k = some c → ∃ c₀, db.books.commitment tid k = some c₀)
    (hm : ∀ m mr, db'.machines m = some mr → mr.fundedBy ∈ e.issued) : ParkedOk e db' where
  slots := fun tid k c hk => by obtain ⟨c₀, h₀⟩ := hb tid k c hk; exact h.slots tid k c₀ h₀
  funded := hm
  parked := fun x hx => h.parked x (mem_of_dropped (hu ▸ hx))
  keys := fun x hx y hy => h.keys x (mem_of_dropped (hu ▸ hx)) y (mem_of_dropped (hu ▸ hy))
  landed := fun x hx => h.landed x (mem_of_dropped (hu ▸ hx))
  inFlight := fun q hq => by
    obtain ⟨x, h1, h2, h3⟩ := h.inFlight q hq
    exact ⟨x, by
      rw [hu]
      exact List.mem_filter.mpr ⟨h1, by simp only [decide_eq_true_eq]; rintro rfl; exact hw q hq h2.symm⟩,
      h2, h3⟩
  ended := fun x hx => h.ended x (mem_of_dropped (hu ▸ hx))

private theorem cmdObserved_sent {s : SystemState} {eff : Effect} {acked : Bool} {order : OperationId}
    {credit : Rat} {att : Nat} {cleanup : EpisodeId} (hwf : StateWf s)
    (h : cmdObserved current s acked order credit att cleanup = some eff) :
    SentOk s eff acked := by
  unfold cmdObserved at h
  split at h
  · cases h
  · rename_i r hr
    split at h
    · rename_i hc
      obtain ⟨hm, _, hev, _, _, hfresh⟩ := hc
      obtain ⟨b, hb, rfl⟩ := Option.map_eq_some_iff.mp h
      have hin := (parkedFor_some hr).1
      refine .of hwf (.setRes ⟨rfl, rfl, rfl⟩) (fun _ h => h) (fun _ h => h) (fun _ h => h)
        (fun _ h => h) ⟨rfl, rfl, rfl⟩ (fun h => h.drop rfl
          (landed_left hwf.facts hwf.orders hwf.live.runway.creates hin
            (found_status hwf.facts (hev rfl)).1)
          (bookCreateFees_shrinks hwf.live.books hb).back (fun m' x hx => ?_))
        (fun _ _ h => h.keep (fun m' x hx => ?_) (fun e ep he => ?_))
      · rw [machines_set rfl] at hx
        split at hx
        · cases hx; exact h.parked r hin
        · exact h.funded m' x hx
      · have hne : m' ≠ r.machine := by rintro rfl; rw [hm] at hx; cases hx
        rw [machines_set rfl, if_neg hne]; exact hx
      · dsimp only
        split
        · exact he
        · have hne : e ≠ cleanup := by rintro rfl; rw [hfresh] at he; cases he
          rw [assocGet_set_other _ _ _ _ hne]; exact he
    · cases h

private theorem cmdAbsent_sent {s : SystemState} {eff : Effect} {acked : Bool} {order : OperationId}
    (hwf : StateWf s) (h : cmdAbsent current s acked order = some eff) : SentOk s eff acked := by
  unfold cmdAbsent at h
  split at h
  · cases h
  · rename_i r hr
    have hin := (parkedFor_some hr).1
    dsimp only at h
    have hback : ∀ tid k c, (bookReleaseOwn s.db.books r).commitment tid k = some c →
        ∃ c₀, s.db.books.commitment tid k = some c₀ := by
      rcases bookReleaseOwn_cases s.db.books r with he | ⟨b', hb, he⟩ <;> rw [he]
      · exact fun _ _ c h => ⟨c, h⟩
      · exact release_back hwf.live.books hb
    split at h
    · cases h
    · split at h
      · rename_i hev
        obtain ⟨l, hl⟩ := bookOutage_eq (bookAbsorbed (bookReleaseOwn s.db.books r) r)
          (r.owes .usage) (s.env.res r.key).unratedSecs
        rw [if_pos (show current.matchedGoneBooksOutage = true from rfl), hl] at h
        cases h
        exact .of hwf (.setRes ⟨rfl, rfl, rfl⟩) (fun _ h => h) (fun _ h => h) (fun _ h => h)
          (fun _ h => h) ⟨rfl, rfl, rfl⟩ (fun h => h.drop rfl
            (landed_left hwf.facts hwf.orders hwf.live.runway.creates hin
              (by rw [(gone_status hwf.facts hev).1]; decide)) hback h.funded)
          (fun _ _ h => h)
      · split at h
        · rename_i hev
          cases h
          exact .of hwf (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) (fun _ h => h)
            (fun _ h => h) ⟨rfl, rfl, rfl⟩
            (fun h => h.drop rfl (empty_status hwf.facts hwf.orders hin (hev.1 rfl) (hev.2 rfl)).2
              hback h.funded) (fun _ _ h => h)
        · cases h

private theorem cmdSweep_sent {s : SystemState} {eff : Effect} {acked : Bool} {m : MachineId}
    {eid : EpisodeId} (hwf : StateWf s) (h : cmdSweep current s m eid = some eff) :
    SentOk s eff acked := by
  unfold cmdSweep at h
  split at h
  · rename_i hfresh
    split at h
    · cases h
      refine .plain hwf ⟨s.env.accepted, rfl⟩ (fun _ _ c h => ⟨c, h⟩) rfl rfl (fun e ep h1 => ?_)
      have hne : e ≠ eid := by rintro rfl; rw [hfresh] at h1; cases h1
      dsimp only; rw [assocGet_set_other _ _ _ _ hne]; exact h1
    · cases h
  · cases h

/-- A worker with a cancellation still unsettled finds its fence in place, so it never aborts. -/
private theorem cmdDecide_sent {s : SystemState} {eff : Effect} {acked : Bool} {eid : EpisodeId}
    (hwf : StateWf s) (h : cmdDecide current s eid = some eff) : SentOk s eff acked := by
  unfold cmdDecide at h
  split at h
  · cases h
  · rename_i ep hep
    split at h
    · cases h
    · rename_i mr hm
      have hrun := hwf.live.runway
      have hk := hrun.marked _ mr hm
      split at h
      · rename_i hc
        obtain ⟨hatt, hg, hfen, _⟩ := hc
        have hfund : ∀ {db : Db} {mr' : MachineRecord}, mr'.fundedBy = mr.fundedBy →
            db.machineList = assocSet s.db.machineList ep.machine mr' → ∀ m r,
            db.machines m = some r → ∃ r₀, s.db.machines m = some r₀ ∧ r.fundedBy = r₀.fundedBy := by
          intro db mr' hf hl m r hr
          rw [machines_set hl] at hr
          split at hr
          · rename_i he; cases hr; exact ⟨mr, he ▸ hm, hf⟩
          · exact ⟨r, hr, rfl⟩
        split at h
        · rename_i hlt
          cases h
          have hnone : mr.fencedBy = none := by
            apply Classical.byContradiction
            intro hf
            have := hrun.spent _ mr hm hf
            have hw : workerDate current s.env.now s.db.books ep.machine mr =
              mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr) := rfl
            rw [hw] at hlt
            simp only [MachineRecord.deriveRunway] at hlt
            omega
          exact .store hwf ⟨s.env.accepted, rfl⟩ (fun h => h.store (fun _ _ c h => ⟨c, h⟩)
              (hfund (mr' := { mr with
                runwayUntil := workerDate current s.env.now s.db.books ep.machine mr
                fencedBy := none }) rfl rfl) rfl)
            (fun _ _ h => h.pair (mr' := { mr with
                runwayUntil := workerDate current s.env.now s.db.books ep.machine mr
                fencedBy := none }) hep (by rfl) hm rfl rfl id
              (fun _ hf => by rw [hnone] at hf; cases hf) (fun _ hf => by rw [hnone] at hf; cases hf))
        · split at h
          · cases h
            refine .store hwf ⟨s.env.accepted, rfl⟩ (fun h => h.store (fun _ _ c h => ⟨c, h⟩)
                (hfund (mr' := { mr with fencedBy := some eid }) rfl rfl) rfl) (fun _ _ h => ?_)
            refine h.pair (ep' := { ep with decided := some ep.attempt })
              (mr' := { mr with fencedBy := some eid }) hep (by rfl) hm rfl rfl id
              (fun _ _ ho => ⟨rfl, ho⟩) (fun hne hf => ?_)
            · rcases hfen with h | h <;> rw [h] at hf <;> cases hf
              exact absurd rfl hne
          · cases h
      · cases h

/-- An event that needs an unsettled call, and does not settle it for good, closes nothing. -/
private theorem unsettled_stays_open {st : Tables.Episode} {ev : Tables.Event}
    (ho : st.isOpen = true) (hne : (Tables.episodeStep Tables.currentRows st ev).1 ≠ st)
    (hadm : ev = .settled .scheduled ∨ ev = .resolved .applied true ∨
      ev = .settled .needsReconciliation) :
    (Tables.episodeStep Tables.currentRows st ev).1.isOpen = true := by
  rcases hadm with rfl | rfl | rfl <;> cases st <;> first | rfl | exact absurd rfl hne | cases ho

/-- `OPS-48`: an episode gives its fence up only once its cancellation is settled, so every call still
listed keeps its fence. -/
private theorem cmdEpisode_sent {s : SystemState} {eff : Effect} {acked : Bool} {eid : EpisodeId}
    {ev : Tables.Event} (hwf : StateWf s) (h : cmdEpisode current s eid ev = some eff) :
    SentOk s eff acked := by
  unfold cmdEpisode at h
  split at h
  · cases h
  · rename_i ep hep
    split at h
    · cases h
    · rename_i mr hm
      dsimp only at h
      split at h
      · rename_i hc
        cases h
        obtain ⟨_, hne, _, hadm⟩ := hc
        have hadm := hadm rfl
        obtain ⟨l, l', hl, hsub, hsub'⟩ := settleCall_eq s.env eid ev
        have hleft : ∀ c ∈ (s.env.settleCall eid ev).calls, c.episode = eid →
            settlesCall ev = false ∨ c.fate = none := by
          intro c hc he
          cases hs : settlesCall ev with
          | false => exact .inl rfl
          | true =>
            simp only [Env.settleCall, hs, if_true] at hc
            have := (List.mem_filter.mp hc).2
            exact .inr (by simpa [he] using this)
        have hcalls : (s.env.settleCall eid ev).calls = l := by rw [hl]
        rw [hcalls] at hleft
        rw [hl]
        have hkeepf : ∀ c ∈ l, c.episode = eid → mr.fencedBy = some eid → ep.state.isOpen = true →
            (if (Tables.episodeStep Tables.currentRows ep.state ev).2 = true ∧
              mr.fencedBy = some eid then none else mr.fencedBy) = some eid ∧
            (Tables.episodeStep Tables.currentRows ep.state ev).1.isOpen = true := by
          intro c hcl hself hf ho
          have hin := hsub c hcl
          have hopen : (Tables.episodeStep Tables.currentRows ep.state ev).1.isOpen = true := by
            unfold outcomeAdmits at hadm
            split at hadm
            rotate_left
            · rename_i hnone; exact absurd hself (callFor_none hnone c hin)
            · rename_i c' hc'
              have hadm := (Bool.and_eq_true _ _ ▸ hadm).2
              unfold CancelCall.admits at hadm
              obtain ⟨h1, h2⟩ := callFor_some hc'
              have hcc : c = c' := hwf.calls.single c hin c' h1 (hself.trans h2.symm)
              subst hcc
              have hl := hleft c hcl hself
              split at hadm
              · have := hwf.calls.told c hin _ (of_decide_eq_true hadm)
                rcases hl with h | h
                · cases h
                · rw [h] at this; cases this
              · have := hwf.calls.told c hin _ (of_decide_eq_true hadm)
                rcases hl with h | h
                · cases h
                · rw [h] at this; cases this
              · exact unsettled_stays_open ho hne (.inl rfl)
              · exact unsettled_stays_open ho hne (.inr (.inl rfl))
              · exact unsettled_stays_open ho hne (.inr (.inr rfl))
              · rcases hl with h | h
                · cases h
                · unfold CancelCall.overdue at hadm
                  split at hadm
                  · rename_i t ht
                    exact absurd h (hwf.calls.late c hin t ht (of_decide_eq_true hadm))
                  · cases hadm
              · cases hadm
          refine ⟨?_, hopen⟩
          rw [if_neg]
          · exact hf
          · intro ⟨h2, _⟩
            have h3 : (Tables.episodeStep Tables.currentRows ep.state ev).1.isOpen = false :=
              ((Tables.fence_cleared_iff_closes true false ep.state ev).mp h2).2
            rw [hopen] at h3; cases h3
        refine .of hwf (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) hsub (fun _ h => h)
          ⟨rfl, rfl, rfl⟩ (fun h => h.store (fun _ _ c h => ⟨c, h⟩) (fun m' r hr => ?_) rfl)
          (fun c hcl h => by
            refine h.pair (ep' := { ep with
                state := (Tables.episodeStep Tables.currentRows ep.state ev).1
                attempt := if ev = .retry then s.env.freshAttempt eid ep.attempt else ep.attempt
                decided := if ev = .retry then none else ep.decided })
              (mr' := { mr with
                runwayUntil :=
                  if ev = .keep ∧ mr.currency ∈ s.env.rated then
                    mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr)
                  else mr.runwayUntil
                endsAt := (mr.dated s.env ep.machine).endsAt
                fencedBy := if (Tables.episodeStep Tables.currentRows ep.state ev).2 = true ∧
                  mr.fencedBy = some eid then none else mr.fencedBy })
              hep rfl hm ?_ ?_ id (fun hself hf ho => ?_) (fun hother hf => ?_)
            · rfl
            · rfl
            · exact hkeepf c hcl hself hf ho
            · dsimp only
              rw [if_neg]
              · exact hf
              · intro ⟨_, h2⟩; rw [hf] at h2; cases h2; exact hother rfl) (fun _ => .inl rfl) hsub'
        · rw [machines_set rfl] at hr
          split at hr
          · rename_i he; cases hr; exact ⟨mr, he ▸ hm, rfl⟩
          · exact ⟨r, hr, rfl⟩
      · cases h

private theorem cmdGone_sent {s : SystemState} {eff : Effect} {acked : Bool} {m : MachineId}
    (hwf : StateWf s) (h : cmdGone current s acked m = some eff) : SentOk s eff acked := by
  unfold cmdGone at h
  split at h
  · cases h
  · rename_i mr₁ hm₁
    obtain ⟨mr, hm, rfl⟩ := Option.map_eq_some_iff.mp hm₁
    dsimp only [MachineRecord.dated] at h
    generalize mr.endsAt.or (s.env.heardDate m) = ends at h
    generalize (if current.exitPostsIncrement = true then
      MachineRecord.chargeable current { mr with endsAt := ends } (s.env.res mr.key) else 0) = dt at h
    split at h
    · obtain ⟨hr0, _, hc1, _⟩ := hwf.live.meter m mr hm
      generalize MachineRecord.outageOwed current { mr with endsAt := ends }
        (s.env.res mr.key) = out at h
      split at h
      · cases h
      rename_i b hb
      cases h
      have hback := (bookIncrement_shrinks hwf.live.books hr0 hc1 hb).back
      obtain ⟨l, hl⟩ := bookOutage_eq b (MachineRecord.usage { mr with endsAt := ends } m) out
      rw [hl]
      let mr' : MachineRecord := { mr with
        endsAt := ends
        gone := true, fencedBy := none
        meteredSecs := mr.meteredSecs + dt
        absorbedSecs := mr.absorbedSecs + out
        roundingCredit := Meter.nextCredit (mr.providerRate * (dt : Rat)) mr.roundingCredit }
      have hlife : SameLife s.env (if acked = true then
          s.env.setRes mr.key ((s.env.res mr.key).consume (dt + out)) else s.env) := by
        split
        · exact .setRes ⟨rfl, rfl, rfl⟩
        · exact .of_res (fun _ => rfl)
      have hrest : ∃ l, (if acked = true then
          s.env.setRes mr.key ((s.env.res mr.key).consume (dt + out)) else s.env) =
          { s.env with resources := l } := by
        split <;> exact ⟨_, rfl⟩
      obtain ⟨res, hrest⟩ := hrest
      rw [hrest] at hlife ⊢
      refine .of hwf hlife (fun _ h => h) (fun _ h => h) (fun _ h => h) (fun _ h => h)
        ⟨rfl, rfl, rfl⟩ (fun h => h.store hback
        (fun m' r hr => ?_) rfl) (fun c _ ⟨r, h1, h2⟩ => ?_)
      · rw [machines_set (mr' := mr') rfl] at hr
        split at hr
        · rename_i he; cases hr; exact ⟨mr, he ▸ hm, rfl⟩
        · exact ⟨r, hr, rfl⟩
      · by_cases he : c.machine = m
        · exact ⟨mr', by
            rw [machines_set (mr' := mr') rfl, if_pos he],
            .inl rfl⟩
        · refine ⟨r, by
            rw [machines_set (mr' := mr') rfl, if_neg he]
            exact h1, h2.imp_right (fun ⟨h3, ep, h4, h5, h6⟩ => ⟨h3, ep, ?_, h5, h6⟩)⟩
          have hget := assocGet_map_val (fun (_ : EpisodeId) (x : EpisodeRecord) =>
            if x.machine = m then
              { x with state := (Tables.episodeStep Tables.currentRows x.state .goneWrite).1 }
            else x) s.db.episodeList c.episode
          rw [h4] at hget
          exact hget.trans (by simp only [Option.map_some, h5, he, if_false])
    · cases h

private theorem cmdTerminated_sent {s : SystemState} {eff : Effect} {acked : Bool} {acc : AccountId}
    (hwf : StateWf s) (h : cmdTerminated s acc = some eff) : SentOk s eff acked := by
  unfold cmdTerminated at h
  split at h
  · cases h
    have hres : ∀ key, Env.res { s.env with
        terminated := acc :: s.env.terminated
        resources := s.env.resources.map (fun p => (p.1,
          if p.1.1 = acc ∧ p.2.status = .billing then { p.2 with status := .stopped }
          else p.2)) } key =
        if key.1 = acc ∧ (s.env.res key).status = .billing then
          { s.env.res key with status := .stopped } else s.env.res key := by
      intro key
      simp only [Env.res]
      rw [assocGet_map_val (fun (k : ResourceKey) (r : Resource) =>
        if k.1 = acc ∧ r.status = .billing then { r with status := .stopped } else r)]
      cases assocGet s.env.resources key <;> simp
    refine .of hwf ⟨fun k => ?_, fun k hk => ?_, fun k => ?_, fun k => ?_⟩ (fun _ h => h)
      (fun _ h => h) (fun _ h => h) (fun _ h => h) ⟨rfl, rfl, rfl⟩
      (fun h => h.store (fun _ _ c h => ⟨c, h⟩) (fun _ r h => ⟨r, h, rfl⟩) rfl) (fun _ _ h => h)
    all_goals dsimp only; rw [hres]; split
    · rename_i hy; rw [hy.2]; simp
    · exact Iff.rfl
    · rfl
    · exact hk
    all_goals rfl
  · cases h

private theorem cmdRefusal_sent {s : SystemState} {eff : Effect} {acked : Bool} {req : Request}
    (hwf : StateWf s) (h : cmdRefusal current s req = some eff) : SentOk s eff acked := by
  unfold cmdRefusal at h
  split at h
  · cases h
  · rename_i cred _
    split at h
    · cases h
      have hcalls : CallsOk (Env.refuseCall { s.env with
          pending := s.env.pending.erase req
          stoppedCredentials := cred :: s.env.stoppedCredentials } req.kind) ∧
          ∀ c ∈ (Env.refuseCall { s.env with
            pending := s.env.pending.erase req
            stoppedCredentials := cred :: s.env.stoppedCredentials } req.kind).calls,
          ∃ c₀ ∈ s.env.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine := by
        unfold Env.refuseCall
        split
        · refine hwf.calls.onCall ?_ ?_ ?_ _
            (fun c => { c with known := .answered .refused, fate := some .refused })
            (fun _ => ⟨rfl, rfl, rfl⟩) (fun c _ => ⟨fun o h => by cases h; rfl, fun t h => by cases h⟩) <;>
            rfl
        · exact ⟨hwf.calls.same (fun _ h => h) rfl rfl, fun c h => ⟨c, h, rfl, rfl⟩⟩
      obtain ⟨l, hl⟩ := refuseCall_eq { s.env with
        pending := s.env.pending.erase req
        stoppedCredentials := cred :: s.env.stoppedCredentials } req.kind
      rw [hl] at hcalls ⊢
      exact {
        calls := hcalls.1
        facts := hwf.facts.quiet (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) rfl
        parked := by
          refine ParkedOk.quiet (e := s.env) ?_ (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h)
          exact hwf.orders.store (fun _ _ c h => ⟨c, h⟩) (fun _ r h => ⟨r, h, rfl⟩) rfl
        old := fun _ _ h => h.quiet (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h)
        from_ := hcalls.2
        stands := fun c hc => by
          obtain ⟨c₀, h1, h2, h3⟩ := hcalls.2 c hc
          rw [← h2, ← h3]; exact hwf.standsLive c₀ h1 }
    · cases h

private theorem cmdReplace_sent {s : SystemState} {eff : Effect} {acked : Bool} {acc : AccountId}
    {cred : CredentialId} (hwf : StateWf s) (h : cmdReplace s acc cred = some eff) :
    SentOk s eff acked := by
  unfold cmdReplace at h
  split at h
  · cases h
    have hcalls := (hwf.calls.same (e' := { s.env with
      credentials := assocSet s.env.credentials acc cred }) (fun _ h => h) rfl rfl).newProcess
    exact {
      calls := hcalls.1
      facts := hwf.facts.quiet (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) rfl
      parked := by
        refine ParkedOk.quiet (e := s.env) ?_ (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h)
        exact hwf.orders.store (fun _ _ c h => ⟨c, h⟩) (fun _ r h => ⟨r, h, rfl⟩) rfl
      old := fun _ _ h => h.quiet (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h)
      from_ := hcalls.2
      stands := fun c hc => by
        obtain ⟨c₀, h1, h2, h3⟩ := hcalls.2 c hc
        rw [← h2, ← h3]; exact hwf.standsLive c₀ h1 }
  · cases h

/-- A command on the incident, a report, a status or a parent operation. -/
private theorem SentOk.aside {s : SystemState} {eff : Effect} {acked : Bool} (hwf : StateWf s)
    (h : (∃ l, eff.env = { s.env with accepted := l }) ∧ eff.db.books = s.db.books ∧
      eff.db.machineList = s.db.machineList ∧ eff.db.unresolved = s.db.unresolved ∧
      eff.db.episodeList = s.db.episodeList) : SentOk s eff acked :=
  .plain hwf h.1 (fun _ _ c hc => ⟨c, h.2.1 ▸ hc⟩) h.2.2.1 h.2.2.2.1
    (fun _ _ he => h.2.2.2.2 ▸ he)

private theorem applyCommand_sent {s : SystemState} {eff : Effect} {acked : Bool} {cmd : Command}
    (hwf : StateWf s) (h : applyCommand current s acked cmd = some eff) :
    SentOk s eff acked := by
  cases cmd with
  | enrolTenant tid => exact onBooks_sent hwf h (fun _ hb => (bookEnrol_shrinks hb).back)
  | deposit tid amount => exact onBooks_sent hwf h (fun _ hb => (bookDeposit_shrinks hb).back)
  | attributeDeposit src dst amount =>
    exact onBooks_sent hwf h (fun _ hb => (bookAttribute_shrinks hb).back)
  | takeSnapshot tid => exact onBooks_sent hwf h (fun _ hb => (bookSnapshot_shrinks hb).back)
  | openCommitment tid m order acc purpose amount => exact cmdOpen_sent hwf h
  | extendCommitment tid m amount => exact cmdExtend_sent hwf h
  | openRunway tid m order amount => exact cmdOpenRunway_sent hwf h
  | releaseCommitment tid m order => exact cmdRelease_sent hwf h
  | postFee order amount => exact cmdFee_sent hwf h
  | meterMachine m dt => exact cmdMeter_sent hwf h
  | resetMeterPeriod m => exact onRow_sent hwf h (fun _ _ hf => by cases hf; exact ⟨rfl, rfl, rfl⟩)
  | rederiveRunway m =>
    refine onRow_sent hwf h (fun mr mr' hf => ?_)
    split at hf
    · cases hf; exact ⟨rfl, rfl, rfl⟩
    · cases hf
  | provisionMachine tid m order key cur rate credit att setup unit => exact cmdProvision_sent hwf h
  | ambiguousCreate tid m order key cur rate setup unit => exact cmdAmbiguous_sent hwf h
  | endCreateWait order => exact cmdEndWait_sent hwf h
  | resolveObserved order credit att cleanup => exact cmdObserved_sent hwf h
  | resolveAbsent order => exact cmdAbsent_sent hwf h
  | dismissReport key =>
    simp only [applyCommand, cmdDismiss] at h
    split at h
    · cases h; exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩
    · cases h
  | sweepExhausted m eid => exact cmdSweep_sent hwf h
  | decideCancellation eid => exact cmdDecide_sent hwf h
  | episodeEvent eid ev => exact cmdEpisode_sent hwf h
  | recordGone m => exact cmdGone_sent hwf h
  | releaseAttachment m =>
    refine onRow_sent hwf h (fun mr mr' hf => ?_)
    split at hf
    · cases hf
    · cases hf; exact ⟨rfl, rfl, rfl⟩
  | recordUnreachable acc =>
    simp only [applyCommand, cmdStatus] at h
    split at h
    · cases h; exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩
    · cases h
  | recordHealthy acc =>
    simp only [applyCommand, cmdStatus] at h
    split at h
    · cases h; exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩
    · cases h
  | recordTerminated acc => exact cmdTerminated_sent hwf h
  | authRefusal req => exact cmdRefusal_sent hwf h
  | replaceCredential acc cred => exact cmdReplace_sent hwf h
  | startParent op => cases h; exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩
  | resolveParent op => cases h; exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩
  | markStep =>
    simp only [applyCommand, cmdMarkStep] at h
    split at h
    · cases h
    · split at h
      · split at h
        · cases h; exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩
        · split at h <;> cases h <;> exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩
      · cases h
  | accountPass acc =>
    simp only [applyCommand, cmdPass] at h
    split at h
    · cases h
    · split at h
      · split at h
        · cases h; exact .aside hwf ⟨accept_eq _ _, rfl, rfl, rfl, rfl⟩
        · split at h
          · cases h; exact .aside hwf ⟨accept_eq _ _, rfl, rfl, rfl, rfl⟩
          · cases h
      · cases h
  | recordAttestation att =>
    obtain ⟨_, _, _, _, _, he⟩ := onIncident_some h
    subst he; exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩
  | closeIncident id =>
    obtain ⟨_, _, _, _, _, _, _, _, _, he⟩ := cmdClose_some h
    subst he; exact .aside hwf ⟨⟨_, rfl⟩, rfl, rfl, rfl, rfl⟩

/-! ## Failover and time keep the invariant -/

theorem res_elapse (e : Env) (dt : Nat) (outage : Bool) (priced : List CurrencyId)
    (key : ResourceKey) :
    (e.elapse dt outage priced).res key = (e.res key).elapse dt outage priced := by
  simp only [Env.res, Env.elapse]
  rw [assocGet_map_val (fun _ => Resource.elapse dt outage priced)]
  cases assocGet e.resources key with
  | none => simp [Resource.elapse]
  | some r => rfl

private theorem elapse_status (r : Resource) (dt : Nat) (outage : Bool) (priced : List CurrencyId) :
    (r.elapse dt outage priced).status = r.status := by
  unfold Resource.elapse; split <;> rfl

private theorem sameLife_elapse (e : Env) (dt : Nat) (outage : Bool) (priced : List CurrencyId) :
    SameLife e (e.elapse dt outage priced) := by
  refine ⟨fun k => ?_, fun k => ?_, fun k => ?_, fun k => ?_⟩ <;> rw [res_elapse]
  · rw [elapse_status]
  · rw [elapse_status]; exact id
  · unfold Resource.elapse; split <;> rfl
  · unfold Resource.elapse; split <;> rfl

private theorem envMono_elapse {e : Env} (he : EnvOk e) (dt : Nat) (outage : Bool)
    (priced : List CurrencyId) : EnvMono e (e.elapse dt outage priced) := by
  refine ⟨Nat.le_add_right _ _, fun key => ?_, fun key => ?_, fun key h => ?_, fun key => ?_,
    fun key h => ?_, fun _ h => h, fun _ h => h, fun key d => ?_⟩ <;> rw [res_elapse]
  · unfold Resource.elapse
    split
    · cases outage <;> simp <;> omega
    · omega
  · unfold Resource.elapse; split <;> (try dsimp only) <;> omega
  · unfold Resource.elapse; split <;> exact ⟨h, rfl, rfl, rfl⟩
  · unfold Resource.elapse; split
    · dsimp only; split <;> omega
    · omega
  · rw [elapse_status]
    refine ⟨h, ?_⟩
    unfold Resource.elapse; rw [if_neg (by rw [h]; decide)]; exact ⟨rfl, rfl, rfl⟩
  · have := he.dated key d
    unfold Resource.elapse; split
    · dsimp only
      by_cases hp : (e.res key).currency ∈ priced <;> simp only [secsPast, hp, decide_true,
        decide_false, ite_true, ite_false, Bool.true_eq_false, Bool.false_eq_true] <;> omega
    · exact ⟨Nat.le_refl _, .inl (Nat.le_refl _)⟩

private theorem EnvOk.elapse {e : Env} (h : EnvOk e) (dt : Nat) (outage : Bool)
    (priced : List CurrencyId) : EnvOk (e.elapse dt outage priced) := by
  refine ⟨fun key hk => ?_, fun key hb => ?_, fun key hk => ?_, fun key hk => ?_, fun key hb => ?_,
    fun key hk => ?_, fun key => ?_, fun key d => ?_⟩
  · rw [res_elapse, elapse_status]; exact h.ended key hk
  · rw [res_elapse, elapse_status] at hb; exact h.configured key hb
  · rw [res_elapse, elapse_status] at hk
    rw [res_elapse, h.idle key hk]; rfl
  · rw [res_elapse, elapse_status] at hk
    have := h.rated key hk
    rw [res_elapse]; unfold Resource.elapse; split <;> exact this
  · rw [res_elapse, elapse_status] at hb
    have := h.clock key hb
    have hn : (e.elapse dt outage priced).now = e.now + dt := rfl
    rw [hn, res_elapse]
    simp only [Resource.elapse, hb, if_true]; omega
  · rw [res_elapse, elapse_status] at hk
    have := h.past key hk
    have hn : (e.elapse dt outage priced).now = e.now + dt := rfl
    rw [hn, res_elapse]
    unfold Resource.elapse; split <;> (try dsimp only) <;> omega
  · have := h.unrated key
    rw [res_elapse]
    unfold Resource.elapse; split
    · dsimp only; split <;> omega
    · exact this
  · have := h.dated key d
    rw [res_elapse]
    unfold Resource.elapse; split
    · dsimp only
      by_cases hp : (e.res key).currency ∈ priced <;> simp only [secsPast, hp, decide_true,
        decide_false, ite_true, ite_false, Bool.true_eq_false, Bool.false_eq_true] <;> omega
    · exact this

/-- What a move of the world owes the calls, the orders and the lookups in flight. -/
private structure Moves (e e' : Env) : Prop where
  mono  : EnvMono e e'
  world : EnvOk e'
  calls : CallsOk e' ∧
    ∀ c ∈ e'.calls, ∃ c₀ ∈ e.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine
  facts : FactsOk e'

/-- The world moves and the history does not. -/
private theorem world_wf {s : SystemState} {e : Env} {d : List AccountId} (hwf : StateWf s)
    (hmv : Moves s.env e)
    (hbill : ∀ key, (e.res key).status = .billing → (s.env.res key).status = .billing)
    (hpark : ∀ db, ParkedOk s.env db → ParkedOk e db)
    (hsent : e.cancelsSent = s.env.cancelsSent) :
    StateWf { s with env := e, lastDispatches := d } where
  sent := fun p hp => hwf.sent p (hsent ▸ hp)
  snaps := fun n hn => (hwf.snaps n hn).mono hmv.mono
  acksRecord := hwf.acksRecord
  world := hmv.world
  calls := hmv.calls.1
  facts := hmv.facts
  parked := fun n hn => hpark _ (hwf.parked n hn)
  stands := fun c hc n hn => by
    obtain ⟨c₀, h1, h2, h3⟩ := hmv.calls.2 c hc
    rw [← h2, ← h3]; exact hwf.stands c₀ h1 n hn
  rows := hwf.rows
  covered := fun key hb => hwf.covered key (hbill key hb)
  passed := fun inc hi hc key hk hb => hwf.passed inc hi hc key hk (hbill key hb)
  heldStopped := hwf.heldStopped

/-- A move that touches no resource. -/
private theorem aside_wf {s : SystemState} {e : Env} {d : List AccountId} (hwf : StateWf s)
    (hr : ∀ key, e.res key = s.env.res key) (hn : e.now = s.env.now)
    (ht : e.terminated = s.env.terminated) (hi : e.issued = s.env.issued)
    (hcr : e.credentials = s.env.credentials) (hs : e.cancelsSent = s.env.cancelsSent)
    (hc : ∀ q ∈ e.creates, q ∈ s.env.creates)
    (hcalls : CallsOk e ∧
      ∀ c ∈ e.calls, ∃ c₀ ∈ s.env.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine)
    (hf : FactsOk e) (hw : e.waitEnds = s.env.waitEnds := by rfl) :
    StateWf { s with env := e, lastDispatches := d } :=
  world_wf hwf ⟨.of_res (by omega) hr (fun _ h => ht ▸ h) (fun _ h => hi ▸ h),
      hwf.world.aside hr ht hn (fun _ h => by simpa only [Env.credentialOf, hcr] using h), hcalls, hf⟩
    (fun key hb => hr key ▸ hb) (fun _ h => h.quiet (.of_res hr) hc (fun _ h => hi ▸ h)
      (fun o => .inl (by simp only [Env.waitEnd, hw]))) hs

/-- The same for the credentials the provider has accepted. -/
private theorem accept_wf {s : SystemState} {e : Env} {d : List AccountId} (acc : AccountId)
    (h : StateWf { s with env := e, lastDispatches := d }) :
    StateWf { s with env := e.accept acc, lastDispatches := d } := by
  obtain ⟨l, hl⟩ := accept_eq e acc
  rw [hl]
  exact aside_wf (s := { s with env := e, lastDispatches := d }) h (fun _ => rfl) rfl rfl rfl rfl rfl
    (fun _ h => h) ⟨h.calls.same (fun _ h => h) rfl rfl, fun c h => ⟨c, h, rfl, rfl⟩⟩
    (h.facts.quiet (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) rfl)

private theorem stopAt_res (e : Env) (key k : ResourceKey) :
    (e.stopAt key).res k = if k = key ∧ (e.res key).status = .billing then
      { e.res key with status := .stopped } else e.res k := by
  unfold Env.stopAt
  split
  · rename_i h; rw [res_setRes]; simp only [h, and_true]
  · rename_i h; simp only [h, and_false, if_false]

private theorem stopAt_rest (e : Env) (key : ResourceKey) :
    ∃ l, e.stopAt key = { e with resources := l } := by
  unfold Env.stopAt Env.setRes; split
  · exact ⟨_, rfl⟩
  · exact ⟨e.resources, rfl⟩

/-- The provider stops billing one resource. -/
private theorem stopAt_wf {s : SystemState} {d d' : List AccountId} {e : Env} (key : ResourceKey)
    (h : StateWf { s with env := e, lastDispatches := d }) :
    StateWf { s with env := e.stopAt key, lastDispatches := d' } := by
  have hr := stopAt_res e key
  obtain ⟨l, hl⟩ := stopAt_rest e key
  have hw : EnvOk e := h.world
  have hst : ∀ k, ((e.stopAt key).res k).status = .billing →
      (e.res k).status = .billing ∧ (e.stopAt key).res k = e.res k := by
    intro k hk
    rw [hr] at hk ⊢; split at hk
    · cases hk
    · rename_i hn; exact ⟨hk, if_neg hn⟩
  have hlife : SameLife e (e.stopAt key) := by
    refine ⟨fun k => ?_, fun k hk => ?_, fun k => ?_, fun k => ?_⟩ <;> rw [hr] <;> split
    · rename_i hy; rw [hy.1, hy.2]; simp
    · exact Iff.rfl
    · rfl
    · exact hk
    · rename_i hy; rw [hy.1]
    · rfl
    · rename_i hy; rw [hy.1]; rfl
    · rfl
  have hn : (e.stopAt key).now = e.now := by rw [hl]
  have hc : (e.stopAt key).creates = e.creates := by rw [hl]
  have hcl : (e.stopAt key).calls = e.calls := by rw [hl]
  have hwo : WaitsOn e (e.stopAt key) := fun o => .inl (by simp only [Env.waitEnd, hl])
  refine world_wf (s := { s with env := e, lastDispatches := d }) h ⟨⟨by rw [hn]; exact Nat.le_refl _,
      fun k => ?_, fun k => ?_, fun k hk => ?_, fun k => ?_, fun k hk => ⟨hlife.stopped k hk, ?_⟩,
      by rw [hl]; exact fun _ h => h,
      by rw [hl]; exact fun _ h => h, fun k d => ?_⟩,
      ⟨fun k hk hs => ?_, fun k hs => ?_, fun k hk => ?_, fun k => ?_,
      fun k hs => ?_, fun k => ?_, fun k => ?_, fun k d => ?_⟩,
      ⟨h.calls.same (by rw [hcl]; exact fun _ h => h) hn
      (by rw [hl]) (by rw [hl]; exact fun _ h => List.mem_append_right _ h) (by rw [hl]), fun c hx => ⟨c, by rw [hcl] at hx; exact hx, rfl, rfl⟩⟩,
      h.facts.quiet hlife (by rw [hc]; exact fun _ h => h) (by rw [hl]; exact fun _ h => h)
        (by rw [hl]) hwo (by rw [hn]; exact Nat.le_refl _) (by rw [hl]; exact fun _ _ h => h)⟩
    (fun k hk => (hst k hk).1)
    (fun _ h => h.quiet hlife (by rw [hc]; exact fun _ h => h) (by rw [hl]; exact fun _ h => h) hwo)
    (by rw [hl])
  · dsimp only; rw [hr]; split
    · rename_i hy; rw [hy.1]; dsimp only; omega
    · omega
  · dsimp only; rw [hr]; split
    · rename_i hy; rw [hy.1]; dsimp only; omega
    · omega
  · dsimp only at hk ⊢; rw [hr]; split
    · rename_i hy; rw [hy.1]; exact ⟨by simp, rfl, rfl, rfl⟩
    · exact ⟨hk, rfl, rfl, rfl⟩
  · dsimp only; rw [hr]; split
    · rename_i hy; rw [hy.1]; dsimp only; omega
    · omega
  · dsimp only; rw [hr]; split
    · rename_i hy; rw [hy.1]; exact ⟨rfl, rfl, rfl⟩
    · exact ⟨rfl, rfl, rfl⟩
  · dsimp only; rw [hr]; split
    · rename_i hy; rw [hy.1]; exact ⟨Nat.le_refl _, .inl (Nat.le_refl _)⟩
    · exact ⟨Nat.le_refl _, .inl (Nat.le_refl _)⟩
  · exact hw.ended k (by rw [hl] at hk; exact hk) (hst k hs).1
  · have := hw.configured k (hst k hs).1
    rw [hl]; exact this
  · rw [hr] at hk ⊢; split at hk
    · cases hk
    · rename_i hy; rw [if_neg hy]; exact hw.idle k hk
  · rw [hr]; split
    · rename_i hy; intro _; exact hw.rated key (by rw [hy.2]; decide)
    · exact hw.rated k
  · rw [(hst k hs).2, hn]; exact hw.clock k (hst k hs).1
  · rw [hr, hn]; split
    · rename_i hy; intro _; exact hw.past key (by rw [hy.2]; decide)
    · exact hw.past k
  · rw [hr]; split
    · exact hw.unrated key
    · exact hw.unrated k
  · rw [hr]; split
    · exact hw.dated key d
    · exact hw.dated k d

theorem fencedUnder_held {db : Db} {eid : EpisodeId} {n : Nat} {m : MachineId}
    (h : fencedUnder current db eid n m = true) : Held db eid m := by
  simp only [fencedUnder, Bool.and_eq_true] at h
  obtain ⟨h1, h2⟩ := h
  split at h1
  · cases h1
  · rename_i ep hep
    simp only [Bool.and_eq_true, decide_eq_true_eq] at h1
    split at h2
    · cases h2
    · rename_i mr hm
      exact ⟨ep, hep, h1.1.1, .inr ⟨h1.2, mr, hm, by simpa using h2⟩⟩

/-- An acknowledged fence is in every prefix a promotion may keep, and stands there. -/
private theorem fenceAcknowledged_held {s : SystemState} {eid : EpisodeId} {m : MachineId}
    {n k : Nat}
    (hrows : ∀ i j, i ≤ j → j ≤ s.wal.length →
      Keeps (snapAt s.base s.wal i) (snapAt s.base s.wal j))
    (h : fenceAcknowledged current s eid k m = true) (hn : Retains s n) :
    Held (snapAt s.base s.wal n) eid m := by
  obtain ⟨ack, hack, h⟩ := List.any_eq_true.mp h
  simp only [Bool.and_eq_true] at h
  have := hn.2 ack hack h.1
  exact (hrows (ack.index + 1) n (by omega) hn.1).held _ _ (fencedUnder_held h.2)

private theorem stepFailover_wf {s s' : SystemState} {req : Establishment} {outageSecs : Nat}
    {replica : WalHistory.Replica} {acked : Bool} (hwf : StateWf s)
    (h : stepFailover current s req outageSecs replica acked = some s') : StateWf s' := by
  have hmono : EnvMono s.env (outageEnv s.env outageSecs) := by
    have := envMono_elapse hwf.world outageSecs true []
    exact ⟨this.now, this.charged, this.fees, this.kept, this.rated, this.stopped, this.terminated,
      this.issued, this.passed⟩
  have hlife : SameLife s.env (outageEnv s.env outageSecs) :=
    have := sameLife_elapse s.env outageSecs true []
    ⟨this.absent, this.stopped, this.order, this.seen⟩
  have hfacts : FactsOk (outageEnv s.env outageSecs) :=
    hwf.facts.quiet hlife (fun _ h => h) (fun _ h => h) rfl
  have hpark : ∀ db, ParkedOk s.env db → ParkedOk (outageEnv s.env outageSecs) db :=
    fun _ h => h.quiet hlife (fun _ h => h) (fun _ h => h)
  have hcalls : CallsOk (outageEnv s.env outageSecs) ∧ ∀ c ∈ (outageEnv s.env outageSecs).calls,
      ∃ c₀ ∈ s.env.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine := by
    obtain ⟨h1, h2⟩ := hwf.calls.elapse outageSecs true []
    obtain ⟨h3, h4⟩ := h1.newProcess
    refine ⟨h3, fun c hc => ?_⟩
    obtain ⟨c₁, k1, k2, k3⟩ := h4 c hc
    obtain ⟨c₀, j1, j2, j3⟩ := h2 c₁ k1
    exact ⟨c₀, j1, j2.trans k2, j3.trans k3⟩
  have hstands : ∀ c ∈ (outageEnv s.env outageSecs).calls, ∀ n, Retains s n →
      Stands (snapAt s.base s.wal n) c.episode c.machine := fun c hc n hn => by
    obtain ⟨c₀, h1, h2, h3⟩ := hcalls.2 c hc
    rw [← h2, ← h3]; exact hwf.stands c₀ h1 n hn
  have hworld : EnvOk (outageEnv s.env outageSecs) :=
    (hwf.world.elapse outageSecs true []).aside (fun _ => rfl) rfl rfl (fun _ h => h)
  have hbill : ∀ key, ((outageEnv s.env outageSecs).res key).status = .billing →
      (s.env.res key).status = .billing := by
    intro key hb
    have : (outageEnv s.env outageSecs).res key = (s.env.elapse outageSecs true []).res key := rfl
    rw [this, res_elapse, elapse_status] at hb
    exact hb
  unfold stepFailover at h
  dsimp only at h
  split at h
  · split at h
    · simp only [current, ite_true, Option.some.injEq] at h
      subst h
      refine commit_wf (fun _ n hn => (hwf.snaps n hn).mono hmono) hwf.acksRecord hwf.rows hwf.sent
        (fun _ n hn => hpark _ (hwf.parked n hn)) hstands
        (.of hwf (hwf.live.mono hmono) (fun _ => hmono) hworld hbill (.refl _) rfl (fun _ _ h => h)
          (fun h => h) (fun inc' hi hc => ⟨inc', hi, hc, rfl⟩))
        ⟨hcalls.1, hfacts, hpark _ hwf.orders, fun _ => hpark, hcalls.2,
          fun c hc => hstands c hc _ (retains_live hwf.acksRecord)⟩
        (fun hr => hwf.heldStopped ?_)
      simp only [Bool.or_eq_false_iff] at hr
      exact hr.1
    · cases h
  · split at h
    · rename_i hc
      cases h
      obtain ⟨⟨⟨hprefix, hsync⟩, _⟩, _⟩ := hc
      have hkeep : Retains s replica.reportedEnd := by
        refine ⟨?_, fun ack ha hr => (hsync rfl ack ha hr).2⟩
        simpa [SystemState.history] using hprefix.1
      have hsnap := (hwf.snaps _ hkeep).mono hmono
      have hback : ∀ n, Retains (truncate s (outageEnv s.env outageSecs) replica.reportedEnd) n →
          n ≤ replica.reportedEnd ∧ Retains s n := by
        intro n ⟨hle, hret⟩
        simp only [truncate, List.length_take] at hle hret
        refine ⟨by omega, by omega, fun ack ha hr => ?_⟩
        exact hret ack (List.mem_filter.mpr ⟨ha, by simpa using hkeep.2 ack ha hr⟩) hr
      refine commit_wf ?_ ?_ ?_ ?_ ?_ ?_ ?_ ?_ (fun _ => ⟨_, rfl, rfl⟩)
      · intro _ n hn
        obtain ⟨hle, hret⟩ := hback n hn
        simp only [truncate]
        rw [snapAt_take hle]
        exact (hwf.snaps n hret).mono hmono
      · intro ack ha
        simp only [truncate, List.mem_filter, decide_eq_true_eq] at ha
        have hr := hwf.acksRecord ack ha.1
        simp only [truncate, SystemState.history, List.map_take, WalHistory.CommitAt] at hr ⊢
        rw [List.getElem?_take_of_lt ha.2]
        exact hr
      · intro i j hij hj
        simp only [truncate, List.length_take] at hj ⊢
        rw [snapAt_take (by omega), snapAt_take (by omega)]
        exact hwf.rows i j hij (by omega)
      · intro p hp n hn
        obtain ⟨hle, hret⟩ := hback n hn
        simp only [truncate]
        rw [snapAt_take hle]
        exact hwf.sent p hp n hret
      · intro _ n hn
        obtain ⟨hle, hret⟩ := hback n hn
        simp only [truncate]
        rw [snapAt_take hle]
        exact hpark _ (hwf.parked n hret)
      · intro c hc n hn
        obtain ⟨hle, hret⟩ := hback n hn
        simp only [truncate]
        rw [snapAt_take hle]
        exact hstands c hc n hret
      · have hlive : (truncate s (outageEnv s.env outageSecs) replica.reportedEnd).db =
            snapAt s.base s.wal replica.reportedEnd := by
          simp only [SystemState.db, truncate, List.length_take, Nat.min_eq_left hkeep.1]
          exact snapAt_take (Nat.le_refl _)
        exact {
          snap := hsnap.frame₀ hsnap.books rfl rfl rfl (fun _ h => h)
            (hsnap.runway.same rfl rfl rfl rfl)
          old := fun _ => .refl _
          world := hworld
          rows := by rw [hlive]; exact .same rfl rfl (fun _ h => h)
          sends := rfl
          covered := fun _ _ => .inr ⟨_, rfl, rfl⟩
          passed := by
            intro inc hi _ key hk
            simp only [establish, Option.some.injEq] at hi
            subst hi
            cases hk }
      · exact {
          calls := hcalls.1
          facts := hfacts
          parked := (hpark _ (hwf.parked _ hkeep)).store (fun _ _ c h => ⟨c, h⟩)
            (fun _ r h => ⟨r, h, rfl⟩) rfl
          old := fun _ _ h => h
          from_ := fun c h => ⟨c, h, rfl, rfl⟩
          stands := fun c hc => (hstands c hc _ hkeep).keep (fun _ _ h => h) (fun _ _ h => h) }
    · cases h

/-- Only the calls moved, and what else the process keeps of its requests. -/
private theorem calls_wf {s : SystemState} {e : Env} {d : List AccountId} (hwf : StateWf s)
    (hr : e.resources = s.env.resources)
    (he : e.now = s.env.now ∧ e.terminated = s.env.terminated ∧ e.issued = s.env.issued ∧
      e.credentials = s.env.credentials ∧ e.cancelsSent = s.env.cancelsSent ∧
      e.creates = s.env.creates ∧ e.findings = s.env.findings ∧
      e.negativeWindowSecs = s.env.negativeWindowSecs ∧ e.visibilitySecs = s.env.visibilitySecs ∧
      e.rated = s.env.rated)
    (hcalls : CallsOk e ∧
      ∀ c ∈ e.calls, ∃ c₀ ∈ s.env.calls, c₀.episode = c.episode ∧ c₀.machine = c.machine)
    (hw : e.waitEnds = s.env.waitEnds := by rfl) :
    StateWf { s with env := e, lastDispatches := d } := by
  obtain ⟨h1, h2, h3, h4, h5, h6, h7, h8, _⟩ := he
  have hres : ∀ key, e.res key = s.env.res key := fun key => by simp only [Env.res, hr]
  exact aside_wf hwf hres h1 h2 h3 h4 h5 (fun _ h => h6 ▸ h) hcalls
    (hwf.facts.quiet (.of_res hres) (fun _ h => h6 ▸ h) (fun _ h => h7 ▸ h) h8
      (fun o => .inl (by simp only [Env.waitEnd, hw])) (Nat.le_of_eq h1.symm)
      (fun _ _ h => by simpa only [Env.matched, h7] using h)) hw

/-- One episode's call was rewritten and one request retired. -/
private theorem call_wf {s : SystemState} {e₀ : Env} {l : List Request} {d : List AccountId}
    (hwf : StateWf s) (he : e₀ = { s.env with pending := l }) (eid : EpisodeId)
    (f : CancelCall → CancelCall)
    (hid : ∀ c, (f c).episode = c.episode ∧ (f c).machine = c.machine ∧ (f c).attempt = c.attempt)
    (hok : ∀ c ∈ s.env.calls, (∀ o, (f c).known = .answered o → (f c).fate = some o) ∧
      ∀ t, (f c).known = .lost t → t + s.env.visibilitySecs ≤ s.env.now → (f c).fate ≠ none) :
    StateWf { s with env := e₀.onCall eid f, lastDispatches := d } := by
  subst he
  refine calls_wf hwf rfl ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩ ?_
  refine hwf.calls.onCall ?_ ?_ ?_ eid f hid hok <;> rfl

private theorem pending_wf {s : SystemState} {d : List AccountId} (hwf : StateWf s)
    (l : List Request) : StateWf { s with env := { s.env with pending := l }, lastDispatches := d } :=
  calls_wf hwf rfl ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩
    ⟨hwf.calls.same (fun _ h => h) rfl rfl, fun c h => ⟨c, h, rfl, rfl⟩⟩

/-- An order in flight lands. Every store a promotion may keep still has it unresolved, whether or not
its wait has ended there, so whichever is promoted accounts for it. -/
private theorem land_wf {s : SystemState} {order : OperationId} {q : CreateCall} {d : List AccountId}
    (hwf : StateWf s) (hq : s.env.creates.find? (fun q => decide (q.order = order)) = some q)
    (hne : q.key.1 ∉ s.env.terminated) (hc : (s.env.credentialOf q.key.1).isSome = true) :
    StateWf { s with
      env := { s.env.setRes q.key (.start q.order q.currency q.rate s.env.now q.fees false) with
        creates := s.env.creates.filter (fun x => decide (x.order ≠ order)) }
      lastDispatches := d } := by
  have hin := List.mem_of_find?_eq_some hq
  have hqo : q.order = order := by simpa using List.find?_some hq
  obtain ⟨ha, hrate⟩ := hwf.facts.waiting q hin
  have hres : ∀ k, Env.res { s.env.setRes q.key
      (.start q.order q.currency q.rate s.env.now q.fees false) with
        creates := s.env.creates.filter (fun x => decide (x.order ≠ order)) } k =
      if k = q.key then .start q.order q.currency q.rate s.env.now q.fees false
      else s.env.res k := fun k => res_setRes _ _ _ _
  have hmono : EnvMono s.env { s.env.setRes q.key
      (.start q.order q.currency q.rate s.env.now q.fees false) with
        creates := s.env.creates.filter (fun x => decide (x.order ≠ order)) } := by
    have := envMono_start hwf.world q.order q.currency q.rate q.fees ha
    exact ⟨this.now, this.charged, this.fees, this.kept, this.rated, this.stopped, this.terminated,
      this.issued, this.passed⟩
  have hsub : ∀ x ∈ s.env.creates.filter (fun x => decide (x.order ≠ order)),
      x ∈ s.env.creates ∧ x.order ≠ q.order := fun x hx => by
    obtain ⟨h1, h2⟩ := List.mem_filter.mp hx
    exact ⟨h1, by rw [hqo]; simpa using h2⟩
  have hother : ∀ {db : Db}, ParkedOk s.env db → ∀ x ∈ s.env.creates, x.order ≠ q.order →
      x.key ≠ q.key := fun hp x hx ho he => by
    obtain ⟨r, h1, h2, h3⟩ := hp.inFlight x hx
    obtain ⟨r', k1, k2, k3⟩ := hp.inFlight q hin
    have := hp.keys r h1 r' k1 (h3.trans (he.trans k3.symm))
    exact ho (h2.symm.trans (this ▸ k2))
  have hcov : ∀ k, (if k = q.key then
      (Resource.start q.order q.currency q.rate s.env.now q.fees false)
      else s.env.res k).status = .billing → (s.env.res k).status = .billing ∨ Covered s.db k := by
    intro k hk
    split at hk
    · rename_i he
      obtain ⟨r, h1, _, h2⟩ := hwf.orders.inFlight q hin
      exact .inr (.inr (.inl ⟨r, h1, h2.trans he.symm⟩))
    · exact .inl hk
  exact {
    snaps := fun n hn => (hwf.snaps n hn).mono hmono
    acksRecord := hwf.acksRecord
    world := (hwf.world.start (key := q.key) (order := q.order) (cur := q.currency)
      (fees := q.fees) (posted := false) hrate hne hc).aside (fun _ => rfl) rfl rfl (fun _ h => h)
    calls := hwf.calls.same (fun _ h => h) rfl rfl
    facts := facts_start hwf.facts ha (order := q.order) (r := .start q.order q.currency q.rate
      s.env.now q.fees false) rfl hres
      (fun x hx => ⟨(hsub x hx).1, hother hwf.orders x (hsub x hx).1 (hsub x hx).2⟩)
      (fun f hf => ⟨hf, fun _ _ h => (h q hin).symm⟩) (fun _ _ _ h => h) (fun _ _ h => h)
      hwf.facts.ended
    parked := fun n hn => by
      have hp := hwf.parked n hn
      exact {
        slots := hp.slots
        funded := hp.funded
        parked := hp.parked
        keys := hp.keys
        landed := fun r hr hne => by
          dsimp only at hne ⊢
          rw [hres] at hne ⊢
          split
          · rename_i he
            obtain ⟨r', k1, k2, k3⟩ := hp.inFlight q hin
            have := hp.keys r hr r' k1 (he.trans k3.symm)
            subst this
            exact congrArg some k2.symm
          · rename_i he; rw [if_neg he] at hne; exact hp.landed r hr hne
        inFlight := fun x hx => hp.inFlight x (hsub x hx).1
        ended := hp.ended }
    stands := hwf.stands
    rows := hwf.rows
    sent := hwf.sent
    covered := fun k hk => by
      dsimp only at hk
      rw [hres] at hk
      rcases hcov k hk with h | h
      · exact hwf.covered k h
      · exact .inl h
    passed := fun inc hi hcl k hk hb => by
      dsimp only at hb
      rw [hres] at hb
      rcases hcov k hb with h | h
      · exact hwf.passed inc hi hcl k hk h
      · exact h
    heldStopped := hwf.heldStopped }

private theorem step_wf {s s' : SystemState} {ev : Event} (hwf : StateWf s)
    (h : Step current s ev s') : StateWf s' := by
  unfold Step at h
  cases ev with
  | exec cmd acked =>
    simp only [step?] at h
    split at h
    · rename_i hrun
      cases he : applyCommand current s acked cmd with
      | none => simp [he] at h
      | some eff =>
        simp only [he, Option.map_some, Option.some.injEq] at h
        subst h
        have hok := applyCommand_ok hwf he
        have hsn := applyCommand_sent hwf he
        have := commit_wf (running := s.running) (fun hack n hn => (hwf.snaps n hn).mono
          (hok.old hack)) hwf.acksRecord hwf.rows hwf.sent
          (fun hack n hn => hsn.old hack _ (hwf.parked n hn)) (fun c hc n hn => by
            obtain ⟨c₀, h1, h2, h3⟩ := hsn.from_ c hc
            rw [← h2, ← h3]; exact hwf.stands c₀ h1 n hn) hok hsn
          (fun hr => by rw [hrun] at hr; cases hr)
        exact this
    · cases h
  | elapse dt priced =>
    cases h
    have hl := sameLife_elapse s.env dt false priced
    refine world_wf hwf ⟨envMono_elapse hwf.world _ _ _, hwf.world.elapse _ _ _, hwf.calls.elapse _ _ _,
      hwf.facts.quiet hl (fun _ h => h) (fun _ h => h) rfl⟩ (fun key hb => ?_)
      (fun _ h => h.quiet hl (fun _ h => h) (fun _ h => h)) rfl
    rw [res_elapse, elapse_status] at hb; exact hb
  | request acc =>
    simp only [step?] at h
    split at h
    · cases h; exact pending_wf hwf _
    · cases h
  | reply req answered =>
    simp only [step?] at h
    split at h
    · cases h
      cases answered with
      | false => exact pending_wf hwf _
      | true => exact accept_wf _ (pending_wf hwf _)
    · cases h
  | createLands order =>
    simp only [step?, stepLand] at h
    split at h
    · cases h
    · rename_i q hq
      split at h
      · rename_i hc; cases h; exact land_wf hwf hq hc.1 hc.2
      · cases h
  | lookup order =>
    simp only [step?, stepLookup] at h
    split at h
    · cases h
    · split at h
      · cases h; exact pending_wf hwf _
      · cases h
  | lookupReply order key askedAt result =>
    simp only [step?, stepLookupReply] at h
    split at h
    · rename_i hc
      cases h
      have hbase := hwf.facts.quiet (e' := { s.env with creates := s.env.creates.filter (fun q =>
          decide (q.order ≠ order ∨ ¬result.final current s.env order key askedAt)) })
        (.of_res (fun _ => rfl))
        (fun _ h => (List.mem_filter.mp h).1) (fun _ h => h) rfl
      refine accept_wf _ (aside_wf hwf (fun _ => rfl) rfl rfl rfl rfl rfl
        (fun _ h => (List.mem_filter.mp h).1)
        ⟨hwf.calls.same (fun _ h => h) rfl rfl, fun c h => ⟨c, h, rfl, rfl⟩⟩
        ⟨hbase.waiting, fun f hf => ?_, fun f hf => (List.mem_cons.mp hf).elim
          (fun he => by rw [he]; rfl) (hwf.facts.seen f), hwf.facts.ended⟩)
      rcases List.mem_cons.mp hf with rfl | hf
      · have ht := hc.2
        cases result with
        | found =>
          have h1 : (s.env.res key).status ≠ .absent := by rw [ht.1]; decide
          exact ⟨h1, ht.2⟩
        | gone => exact ht
        | provisioning => trivial
        | empty b => cases b with
          | true =>
            by_cases hw : s.env.withinWindow order askedAt
            · exact .inl hw
            · cases hmt : s.env.matched order key with
              | true => exact .inr (.inl (matched_cons rfl hmt))
              | false =>
                refine .inr (.inr ⟨fun q hq => ?_, ht.resolve_left hw⟩)
                have := (List.mem_filter.mp hq).2
                simpa [Finding.final, hw, hmt] using this
          | false => trivial
      · have := hbase.facts f hf
        unfold Evidence.Stands at this ⊢
        split <;> rename_i hr <;> rw [hr] at this <;> dsimp only at this
        · exact this
        · exact this
        · exact this.imp_right (Or.imp_left (matched_cons rfl))
        · trivial
        · trivial
    · cases h
  | dispatchCancellation eid =>
    simp only [step?, stepCancel] at h
    split at h
    · cases h
    · rename_i ep hep
      split at h
      · cases h
      · rename_i mr hm
        split at h
        · rename_i hc
          cases h
          obtain ⟨_, hatt, _, _, _, _, hack, hone, _⟩ := hc
          obtain ⟨hone, hnew⟩ := hone rfl
          have hone := callFor_none hone
          have hheld := fun n (hn : Retains s n) => fenceAcknowledged_held hwf.rows (hack rfl) hn
          exact {
            snaps := fun n hn => (hwf.snaps n hn).mono
              (.of_res (Nat.le_refl _) (fun _ => rfl) (fun _ h => h) (fun _ h => h))
            acksRecord := hwf.acksRecord
            world := hwf.world.aside (fun _ => rfl) rfl rfl (fun _ h => h)
            calls := by
              refine ⟨fun c h1 c' h2 he => ?_, fun c h1 => ?_, fun c h1 => ?_, ⟨hnew, hwf.calls.once⟩,
                fun c h1 => ?_, hwf.calls.kept⟩
              · rcases List.mem_cons.mp h1 with k1 | k1 <;> rcases List.mem_cons.mp h2 with k2 | k2
                · rw [k1, k2]
                · rw [k1] at he; exact absurd he.symm (hone c' k2)
                · rw [k2] at he; exact absurd he (hone c k1)
                · exact hwf.calls.single c k1 c' k2 he
              · rcases List.mem_cons.mp h1 with rfl | h1
                · exact fun _ h => by cases h
                · exact hwf.calls.told c h1
              · rcases List.mem_cons.mp h1 with rfl | h1
                · exact fun _ h => by cases h
                · exact hwf.calls.late c h1
              · rcases List.mem_cons.mp h1 with rfl | h1
                · simp [assocGet]
                · have := hwf.calls.logged c h1
                  simp only [assocGet]
                  split
                  · rename_i he; rw [he, hnew] at this; cases this
                  · exact this
            facts := hwf.facts.quiet (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) rfl
            parked := fun n hn => (hwf.parked n hn).quiet (.of_res (fun _ => rfl)) (fun _ h => h)
              (fun _ h => h)
            stands := fun c hc n hn => by
              rcases List.mem_cons.mp hc with rfl | hc
              · obtain ⟨x, h1, h2, h3⟩ := hheld n hn
                rcases h3 with ⟨r, h3, _⟩ | ⟨h3, r, h4, h5⟩
                · obtain ⟨x', r', h6, h7⟩ := (hwf.rows n _ hn.1 (Nat.le_refl _)).shut eid ⟨x, r, h1, h3⟩
                  have h6 : assocGet s.db.episodeList eid = some x' := h6
                  rw [hep] at h6; cases h6
                  rw [hatt] at h7; cases h7
                · exact ⟨r, h4, .inr ⟨h5, x, h1, h2, h3⟩⟩
              · exact hwf.stands c hc n hn
            rows := hwf.rows
            sent := fun p hp n hn => by
              rcases List.mem_cons.mp hp with rfl | hp
              · exact hheld n hn
              · exact hwf.sent p hp n hn
            covered := hwf.covered
            passed := hwf.passed
            heldStopped := hwf.heldStopped }
        · cases h
  | cancelAnswered eid o =>
    simp only [step?, stepCancelAnswered] at h
    split at h
    · cases h
    · rename_i c _
      split at h
      · cases h
        have hw := call_wf (d := []) (l := s.env.pending.erase ⟨c.key.1, .cancel eid⟩) hwf rfl eid
          (fun c => { c with known := .answered o, fate := some o }) (fun _ => ⟨rfl, rfl, rfl⟩)
          (fun c _ => ⟨fun o h => by cases h; rfl, fun t h => by cases h⟩)
        refine accept_wf _ ?_
        split
        · exact stopAt_wf _ hw
        · exact hw
      · cases h
  | cancelLost eid =>
    simp only [step?, stepCancelLost] at h
    split at h
    · cases h
    · rename_i c _
      split at h
      · cases h
        exact call_wf (l := s.env.pending.erase ⟨c.key.1, .cancel eid⟩) hwf rfl eid _ (lose_id _ _)
          (fun c hc => lose_ok (hwf.calls.told c hc) (hwf.calls.late c hc))
      · cases h
  | cancelActs eid o =>
    simp only [step?, stepCancelActs] at h
    split at h
    · cases h
    · rename_i c hc
      split at h
      · rename_i hf
        cases h
        obtain ⟨h1, h2⟩ := callFor_some hc
        have hw := calls_wf (d := []) hwf (e := s.env.onCall eid (fun c => { c with fate := some o }))
          rfl ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩
          (hwf.calls.map (fun c => if c.episode = eid then { c with fate := some o } else c) rfl
            (fun c => by dsimp only; split <;> exact ⟨rfl, rfl, rfl⟩) (fun x hx => by
              dsimp only; split
              · rename_i he
                have hxc : x = c := hwf.calls.single x hx c h1 (he.trans h2.symm)
                subst hxc
                refine ⟨fun o' hk => ?_, fun _ _ _ => by simp⟩
                have := hwf.calls.told x hx o' hk
                rw [hf] at this; cases this
              · exact ⟨hwf.calls.told x hx, hwf.calls.late x hx⟩))
        split
        · exact stopAt_wf _ hw
        · exact hw
      · cases h
  | readCancellation eid =>
    simp only [step?, stepReadCancel] at h
    split at h
    · cases h
    · split at h
      · cases h; exact pending_wf hwf _
      · cases h
  | cancellationRead eid =>
    simp only [step?, stepCancelRead] at h
    split at h
    · cases h
    · split at h
      · cases h
      · split at h
        · cases h
          refine accept_wf _ (call_wf hwf (e₀ := { s.env with pending := _ }) (l := _) rfl eid _
            (fun _ => ⟨?_, ?_, ?_⟩) (fun c _ => ⟨fun o h => ?_, fun t h => ?_⟩))
          · rfl
          · rfl
          · rfl
          · cases h; rfl
          · cases h
        · cases h
  | providerStop key =>
    simp only [step?] at h
    split at h
    · cases h; exact stopAt_wf (d := s.lastDispatches) key hwf
    · cases h
  | processRestart =>
    cases h
    exact aside_wf hwf (fun _ => rfl) rfl rfl rfl rfl rfl (fun _ h => h) hwf.calls.newProcess
      (hwf.facts.quiet (.of_res (fun _ => rfl)) (fun _ h => h) (fun _ h => h) rfl)
  | crashAndFailover req outageSecs replica acked => exact stepFailover_wf hwf h

/-- Every state reachable under `current` keeps the invariant. -/
theorem reach_wf {s : SystemState} (hr : Reach current s) : StateWf s := by
  induction hr with
  | init credentials rederivationSecs visibilitySecs negativeWindowSecs =>
    have hdb : ∀ n, snapAt (SystemState.init credentials rederivationSecs visibilitySecs
        negativeWindowSecs).base (SystemState.init credentials rederivationSecs visibilitySecs
        negativeWindowSecs).wal n = .empty := by
      intro n; cases n <;> rfl
    exact {
      snaps := fun n _ => by
        rw [hdb n]
        exact {
          books := booksWf_empty
          noDupMachines := trivial
          uniqueKey := fun _ _ _ _ h => by cases h
          row := fun _ _ h => by cases h
          meter := fun _ _ h => by cases h
          gap := fun _ _ h => by cases h
          split := fun _ _ h => by cases h
          clipped := fun _ _ h => by cases h
          gapNoRow := fun _ _ => Nat.le_refl 0
          uncarried := fun _ _ => .inl rfl
          fees := fun _ => Int.le_refl 0
          unpaid := fun _ _ => rfl
          gone := fun _ _ h => by cases h
          terminated := fun _ h => by cases h
          orders := fun _ h => by cases h
          runway := {
            marked := fun _ _ h => by cases h
            backed := fun _ _ h => by cases h
            spent := fun _ _ h => by cases h
            creates := ⟨fun _ h => (by cases h), fun _ h => (by cases h)⟩ } }
      acksRecord := fun _ h => by cases h
      world := {
        ended := fun _ h => by cases h
        configured := fun _ h => by cases h
        idle := fun _ _ => rfl
        rated := fun _ h => absurd rfl h
        clock := fun _ h => by cases h
        past := fun _ h => absurd rfl h
        unrated := fun _ => Nat.le_refl 0
        dated := fun _ _ => ⟨(Nat.zero_min _).symm, Nat.le_refl 0, Nat.le_refl 0⟩ }
      calls := ⟨fun _ h => (by cases h), fun _ h => (by cases h), fun _ h => (by cases h), trivial,
        fun _ h => (by cases h), fun _ h => (by cases h)⟩
      facts := ⟨fun _ h => (by cases h), fun _ h => (by cases h), fun _ h => (by cases h),
        fun _ _ h => (by cases h)⟩
      parked := fun n _ => by
        rw [hdb n]
        exact ⟨fun _ _ _ h => (by cases h), fun _ _ h => (by cases h), fun _ h => (by cases h),
          fun _ h => (by cases h), fun _ h => (by cases h), fun _ h => (by cases h),
          fun _ h => (by cases h)⟩
      stands := fun _ h => by cases h
      sent := fun _ h => by cases h
      rows := fun i j _ _ => by rw [hdb i, hdb j]; exact .refl _
      covered := fun _ h => by cases h
      passed := fun _ h => by cases h
      heldStopped := fun h => by cases h }
  | step _ hstep ih => exact step_wf ih hstep

private theorem accept_keeps (e : Env) (acc : AccountId) :
    (e.accept acc).findings = e.findings ∧ (e.accept acc).cancelsSent = e.cancelsSent := by
  obtain ⟨l, hl⟩ := accept_eq e acc; rw [hl]; exact ⟨rfl, rfl⟩

private theorem stopAt_keeps (e : Env) (key : ResourceKey) :
    (e.stopAt key).findings = e.findings ∧ (e.stopAt key).cancelsSent = e.cancelsSent := by
  obtain ⟨l, hl⟩ := stopAt_rest e key; rw [hl]; exact ⟨rfl, rfl⟩

/-- No command but the order going out as a new request takes a finding away. -/
private theorem command_keeps_findings {g : Guards} {s : SystemState} {eff : Effect} {acked : Bool}
    {cmd : Command} (h : applyCommand g s acked cmd = some eff) {f : Evidence}
    (hf : f ∈ s.env.findings) (hd : f.order ∈ s.db.dispatched) : f ∈ eff.env.findings := by
  have books : ∀ {ob : Option Books}, onBooks s ob = some eff → f ∈ eff.env.findings := by
    intro ob ho
    cases ob with
    | none => cases ho
    | some b => cases ho; exact hf
  have row : ∀ {m f'}, onRow s m f' = some eff → f ∈ eff.env.findings := by
    intro m f' ho
    unfold onRow at ho
    split at ho
    · cases ho
    · obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp ho; exact hf
  cases cmd <;> simp only [applyCommand] at h
  case closeIncident id =>
    obtain ⟨_, _, _, _, _, _, _, _, _, he⟩ := cmdClose_some h
    subst he; exact hf
  case recordAttestation att =>
    obtain ⟨_, _, _, _, _, he⟩ := onIncident_some h
    subst he; exact hf
  case provisionMachine =>
    unfold cmdProvision at h
    split at h
    · cases h
    · split at h
      · rename_i hc
        obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h
        dsimp only
        rw [(accept_keeps _ _).1]
        refine List.mem_filter.mpr ⟨hf, ?_⟩
        simp only [decide_eq_true_eq]
        exact fun he => hc.1.2.2.2.2.2.2.2.2.1 (he ▸ hd)
      · cases h
  case ambiguousCreate =>
    unfold cmdAmbiguous at h
    split at h
    · cases h
    · split at h
      · rename_i hc
        cases h
        refine List.mem_filter.mpr ⟨hf, ?_⟩
        simp only [decide_eq_true_eq]
        exact fun he => hc.1.2.2.2.2.2.2.2.2.1 (he ▸ hd)
      · cases h
  case authRefusal req =>
    unfold cmdRefusal at h
    split at h
    · cases h
    · split at h
      · cases h
        obtain ⟨l, hl⟩ := refuseCall_eq { s.env with
          pending := s.env.pending.erase req
          stoppedCredentials := _ :: s.env.stoppedCredentials } req.kind
        dsimp only at hl ⊢
        rw [hl]; exact hf
      · cases h
  case episodeEvent eid ev =>
    simp only [cmdEpisode] at h
    split at h
    · cases h
    · split at h
      · cases h
      · split at h
        · cases h
          dsimp only
          unfold Env.settleCall
          split <;> exact hf
        · cases h
  case accountPass acc =>
    unfold cmdPass at h
    repeat' split at h
    all_goals first
      | (cases h; done)
      | (cases h; dsimp only; rw [(accept_keeps _ _).1]; exact hf)
  all_goals first
    | exact books h
    | exact row h
    | (simp only [cmdOpen, cmdExtend, cmdOpenRunway, cmdRelease, cmdFee, cmdMeter, cmdEndWait,
        cmdObserved, cmdAbsent, cmdDismiss, cmdSweep, cmdDecide, cmdGone, cmdStatus,
        cmdTerminated, cmdReplace, cmdMarkStep] at h
       repeat' split at h
       all_goals first
         | (cases h; done)
         | exact books h
         | (obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h; exact hf)
         | (cases h; first | exact hf | (dsimp only; split <;> exact hf)))
    | (cases h; exact hf)

private theorem step_keeps_findings {s s' : SystemState} {ev : Event}
    (hStep : Step current s ev s') {f : Evidence} (hf : f ∈ s.env.findings)
    (hd : f.order ∈ s.db.dispatched) : f ∈ s'.env.findings := by
  unfold Step at hStep
  cases ev with
  | exec cmd acked =>
    simp only [step?] at hStep
    split at hStep
    · obtain ⟨eff, he, rfl⟩ := Option.map_eq_some_iff.mp hStep
      exact command_keeps_findings he hf hd
    · cases hStep
  | elapse dt priced => cases hStep; exact hf
  | processRestart => cases hStep; exact hf
  | crashAndFailover req outageSecs replica acked =>
    simp only [step?, stepFailover] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; exact hf)
  | request | createLands | lookup | dispatchCancellation | cancelLost | readCancellation =>
    simp only [step?, stepLand, stepLookup, stepCancel, stepCancelLost, stepReadCancel] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; exact hf)
  | reply req answered =>
    simp only [step?] at hStep
    split at hStep
    · cases hStep; dsimp only; split
      · rw [(accept_keeps _ _).1]; exact hf
      · exact hf
    · cases hStep
  | lookupReply =>
    simp only [step?, stepLookupReply] at hStep
    split at hStep
    · cases hStep; dsimp only; rw [(accept_keeps _ _).1]; exact List.mem_cons_of_mem _ hf
    · cases hStep
  | cancelAnswered | cancelActs | cancellationRead | providerStop =>
    simp only [step?, stepCancelAnswered, stepCancelActs, stepCancelRead] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep
         simp only [accept_keeps, stopAt_keeps]
         first
           | exact hf
           | (split <;> (try simp only [stopAt_keeps]) <;> exact hf))

/-! ## Money: every tenant, every debit kind -/

/-- `LDG-9`: in every reachable state each commitment is nonnegative, each tenant's available
balance is its ledger sum less its open commitments, and deposits less every customer debit, of
whatever kind, are what the tenants hold. -/
@[req "LDG-9"]
theorem multi_tenant_ledger_conservation {s : SystemState} (hr : Reach current s) :
    (∀ tid t, s.db.tenants tid = some t →
      (∀ m c, t.commitments m = some c → 0 ≤ c.reserved) ∧
      t.available = t.ledgerSum - sumReserved t.commitmentList) ∧
    s.db.books.totalDeposits - s.db.books.customerDebits = s.db.books.tenantBalances := by
  have hb := (reach_wf hr).live.books
  exact ⟨fun tid t ht => ⟨(hb.tenantsWf tid t ht).reservedNonneg,
    (hb.tenantsWf tid t ht).availableEq⟩, hb.balance⟩

/-- `LDG-31` over usage, setup, operation and first-unit debits: no tenant falls below zero, no
customer pays more than was computed, and what was computed is what customers paid plus what the
operator absorbed. -/
@[req "LDG-31"]
theorem multi_tenant_clamping_and_solvency_floor {s : SystemState} (hr : Reach current s) :
    (∀ tid t, s.db.tenants tid = some t →
      (∀ m c, t.commitments m = some c → 0 ≤ c.reserved) ∧ 0 ≤ t.available) ∧
    (∀ p ∈ s.db.books.postings, 0 ≤ p.customer ∧ p.customer ≤ p.computed) ∧
    s.db.books.customerDebits + s.db.books.operatorDeficiency =
      sumPostings (·.computed) s.db.books.postings := by
  have hb := (reach_wf hr).live.books
  refine ⟨fun tid t ht => ⟨(hb.tenantsWf tid t ht).reservedNonneg,
    (hb.tenantsWf tid t ht).availableNonneg⟩, hb.postingsWf, ?_⟩
  simp only [Books.customerDebits, Books.operatorDeficiency]
  induction s.db.books.postings with
  | nil => rfl
  | cons p ps ih => simp only [sumPostings, Posting.absorbed] at ih ⊢; omega

/-- `LDG-31` for one debit of any kind against the commitment of its own order: ledger and commitment
fall together by the clamped amount, `available` and every other commitment stay as they were, and the
excess is the operator's. -/
@[req "LDG-31"]
theorem paired_debit_clamps {b b' : Books} {o : Obligation} {t : TenantState} {c : Commitment}
    {computed : Int} (ht : assocGet b.tenantList o.tenant = some t)
    (hc : t.commitments (o.machine, o.order) = some c)
    (h : bookDebit current b o computed = some b') :
    let customer := (Ledger.clamp c.reserved computed).1
    (∃ t', assocGet b'.tenantList o.tenant = some t' ∧ t'.available = t.available ∧
      t'.ledgerSum = t.ledgerSum - customer ∧
      t'.commitments (o.machine, o.order) = some { c with reserved := c.reserved - customer } ∧
      ∀ k, k ≠ (o.machine, o.order) → t'.commitments k = t.commitments k) ∧
    b'.customerDebits = b.customerDebits + customer ∧
    b'.operatorDeficiency = b.operatorDeficiency + (computed - customer) := by
  have hg : current.clampAtCommitment = true := rfl
  have hp : t.payer current o = some ((o.machine, o.order), c) := by
    simp [TenantState.payer, current, hc]
  simp only [bookDebit, ht, hp, hg, ite_true, Option.some.injEq] at h
  subst h
  refine ⟨⟨_, assocGet_set_self _ _ _, rfl, rfl, assocGet_set_self _ _ _,
    fun k hk => assocGet_set_other _ _ _ _ hk⟩, ?_, ?_⟩
  · simp only [Books.customerDebits, sumPostings]; omega
  · simp only [Books.operatorDeficiency, sumPostings, Posting.absorbed]; omega

/-- `LDG-39`: the only commitment any debit draws on is the one opened for its machine under its own
order. Another order's never pays, whatever its purpose and although it is under the same machine
id. -/
@[req "LDG-39"]
theorem another_orders_commitment_never_pays {t : TenantState} {o : Obligation} {k : Slot}
    {c : Commitment} (h : t.payer current o = some (k, c)) :
    k.1 = o.machine ∧ k.2 = o.order ∧ t.commitments k = some c := by
  obtain ⟨rfl, hc⟩ := payer_current h
  exact ⟨rfl, rfl, hc⟩

private theorem bookDebit_isolated {b b' : Books} {o : Obligation} {computed : Int}
    (h : bookDebit current b o computed = some b') (tid : TenantId) (k : Slot)
    (hk : k ≠ (o.machine, o.order)) : b'.commitment tid k = b.commitment tid k := by
  unfold bookDebit at h
  split at h
  · cases h
  · rename_i t ht
    split at h
    · cases h
      rw [commitment_set (b := b) rfl]
      split
      · rename_i he; subst he; exact (commitment_of k ht).symm
      · rfl
    · rename_i k' c hp
      obtain ⟨rfl, hc⟩ := payer_current hp
      cases h
      rw [commitment_set (b := b) rfl]
      split
      · rename_i he; subst he
        rw [commitment_of k ht]
        exact assocGet_set_other _ _ _ _ hk
      · rfl

private theorem bookDebit_unpaid {b : Books} {o : Obligation} {t : TenantState} {computed : Int}
    (ht : assocGet b.tenantList o.tenant = some t)
    (hc : t.commitments (o.machine, o.order) = none) :
    ∃ b', bookDebit current b o computed = some b' ∧
      (∀ tid, assocGet b'.tenantList tid = assocGet b.tenantList tid) ∧
      b'.customerDebits = b.customerDebits ∧
      b'.operatorDeficiency = b.operatorDeficiency + computed := by
  have hp : t.payer current o = none := by simp [TenantState.payer, current, hc]
  refine ⟨bookUnpaired current b t o computed, ?_, fun tid => ?_, ?_, ?_⟩
  · simp only [bookDebit, ht, hp]
  · by_cases he : tid = o.tenant
    · subst he; simp [bookUnpaired, current, assocGet_set_self, ht]
    · simp [bookUnpaired, assocGet_set_other _ _ _ _ he]
  · simp [bookUnpaired, current, Books.customerDebits, sumPostings]
  · simp only [bookUnpaired, current, ite_true, Books.operatorDeficiency, sumPostings,
      Posting.absorbed]
    omega

/-- `LDG-39`: a fee whose own commitment is no longer open leaves every tenant exactly as it was and
is the operator's in full, whatever else is open for the machine. -/
@[req "LDG-39"]
theorem late_fee_is_operator_deficiency {s s' : SystemState} {order : OperationId}
    {o : OrderRecord} {t : TenantState} {amount : Nat} {acked : Bool}
    (hStep : Step current s (.exec (.postFee order amount) acked) s')
    (ho : assocGet s.db.orders order = some o) (ht : s.db.tenants o.tenant = some t)
    (hc : s.db.books.commitment o.tenant (o.machine, order) = none) :
    (∀ tid, s'.db.tenants tid = s.db.tenants tid) ∧
    s'.db.books.customerDebits = s.db.books.customerDebits ∧
    s'.db.books.operatorDeficiency = s.db.books.operatorDeficiency + amount := by
  rw [commitment_of _ ht] at hc
  unfold Step at hStep
  simp only [step?, applyCommand, cmdFee, ho] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i mr hm
      split at hStep
      · obtain ⟨b, hb, h1, h2, h3⟩ := bookDebit_unpaid (b := s.db.books)
          (o := ⟨o.tenant, o.machine, order, mr.key, .operationFee⟩) (computed := amount) ht hc
        simp only [hb, Option.map_some, Option.some.injEq] at hStep
        subst hStep
        simp only [db_commit]
        exact ⟨h1, h2, h3⟩
      · cases hStep
  · cases hStep

/-- `LDG-39`, both ways round: a fee leaves every commitment but its own order's exactly as it was. A
replacement create's is untouched by the earlier order's fees, an extension's by its machine's own
create, and the reverse. -/
@[req "LDG-39"]
theorem fee_touches_no_other_orders_commitment {s s' : SystemState} {order : OperationId}
    {o : OrderRecord} {amount : Nat} {acked : Bool}
    (hStep : Step current s (.exec (.postFee order amount) acked) s')
    (ho : assocGet s.db.orders order = some o) (tid : TenantId) (k : Slot)
    (hk : k ≠ (o.machine, order)) :
    s'.db.books.commitment tid k = s.db.books.commitment tid k := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdFee, ho] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i mr hm
      split at hStep
      · cases hb : bookDebit current s.db.books
            ⟨o.tenant, o.machine, order, mr.key, .operationFee⟩ amount with
        | none => simp [hb] at hStep
        | some b =>
          simp only [hb, Option.map_some, Option.some.injEq] at hStep
          subst hStep
          rw [db_commit]
          exact bookDebit_isolated hb tid k hk
      · cases hStep
  · cases hStep

/-- An operation id is never issued twice, and that holds across failovers: a new commitment's order
is one no surviving store has a record of. -/
@[req "LDG-39"]
theorem new_commitment_takes_an_unused_order {s s' : SystemState} {tid : TenantId} {m : MachineId}
    {order order' : OperationId} {o : OrderRecord} {acc : AccountId} {purpose : CommitmentPurpose}
    {amount : Int} {acked : Bool} (hr : Reach current s)
    (ho : assocGet s.db.orders order = some o)
    (hStep : Step current s (.exec (.openCommitment tid m order' acc purpose amount) acked) s') :
    order' ≠ order ∧ assocGet s'.db.orders order = some o := by
  have hin : order ∈ s.env.issued := (reach_wf hr).live.orders _ (assocGet_mem ho)
  unfold Step at hStep
  simp only [step?, applyCommand, cmdOpen] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i hni
      have hne : order' ≠ order := fun he => hni (.inl (he ▸ hin))
      cases hb : bookOpen current s.db.books tid (m, order') acc purpose amount with
      | none => simp [hb] at hStep
      | some b =>
        simp only [hb, Option.map_some, Option.some.injEq] at hStep
        subst hStep
        refine ⟨hne, ?_⟩
        simp [assocGet, Ne.symm hne, ho]
  · cases hStep

private theorem holds_none {b : Books} {tid : TenantId} {m : MachineId} (h : ¬b.holds tid m = true)
    (order : OperationId) : b.commitment tid (m, order) = none := by
  cases hc : b.commitment tid (m, order) with
  | none => rfl
  | some c =>
    obtain ⟨t, ht, hct⟩ := Option.bind_eq_some_iff.mp hc
    refine absurd ?_ h
    simp only [Books.holds, ht, Option.any_some, List.any_eq_true]
    exact ⟨_, assocGet_mem hct, by simp⟩

/-- `LDG-39`, for the whole sequence: whatever commitment is opened for a machine after an order's own
one was released, a fee that then arrives for the earlier order does not touch it. The tenant is left
as the replacement left them and the fee is operator deficiency. -/
@[req "LDG-39"]
theorem late_fee_never_draws_on_a_replacement {s s₁ s₂ : SystemState} {order order' : OperationId}
    {o : OrderRecord} {acc : AccountId} {purpose : CommitmentPurpose} {reserve : Int}
    {amount : Nat} {a₁ a₂ : Bool} (hr : Reach current s)
    (ho : assocGet s.db.orders order = some o)
    (hOpen : Step current s
      (.exec (.openCommitment o.tenant o.machine order' acc purpose reserve) a₁) s₁)
    (hFee : Step current s₁ (.exec (.postFee order amount) a₂) s₂) :
    (∀ tid, s₂.db.tenants tid = s₁.db.tenants tid) ∧
    s₂.db.books.customerDebits = s₁.db.books.customerDebits ∧
    s₂.db.books.operatorDeficiency = s₁.db.books.operatorDeficiency + amount := by
  obtain ⟨hne, ho₁⟩ := new_commitment_takes_an_unused_order hr ho hOpen
  have ht : (∃ t, s₁.db.tenants o.tenant = some t) ∧
      s₁.db.books.commitment o.tenant (o.machine, order) = none := by
    unfold Step at hOpen
    simp only [step?, applyCommand, cmdOpen] at hOpen
    split at hOpen
    · split at hOpen
      · cases hOpen
      · rename_i hno
        cases hb : bookOpen current s.db.books o.tenant (o.machine, order') acc purpose reserve with
        | none => simp [hb] at hOpen
        | some b =>
          simp only [hb, Option.map_some, Option.some.injEq] at hOpen
          subst hOpen
          obtain ⟨_, h2, h3⟩ := bookOpen_commitment hb
          rw [db_commit]
          obtain ⟨t, ht, _⟩ := Option.bind_eq_some_iff.mp h2
          refine ⟨⟨t, ht⟩, ?_⟩
          have hsl : (o.machine, order) ≠ ((o.machine, order') : Slot) :=
            fun he => hne (congrArg Prod.snd he).symm
          exact (h3 _ _ (.inl hsl)).trans
            (holds_none (fun h => hno (.inr (.inr (.inr h)))) order)
    · cases hOpen
  obtain ⟨⟨t, ht⟩, hc⟩ := ht
  exact late_fee_is_operator_deficiency hFee ho₁ ht hc

private theorem observed_some {s s' : SystemState} {order : OperationId}
    {credit : Rat} {att : Nat} {cleanup : EpisodeId} {acked : Bool} {r : ParkedCreate}
    (hStep : Step current s (.exec (.resolveObserved order credit att cleanup) acked) s')
    (hr : parkedFor s.db order = some r) :
    ∃ b, bookCreateFees current s.db.books r = some b ∧ s'.db.books = b ∧
      s'.db.machines r.machine = some (freshRow s.env.now b r (s.env.seenFor r) credit att) ∧
      r ∉ s'.db.unresolved ∧ evidenced current s.env r 0 (fun f =>
        decide (f = .found) || (!current.observeConfirmsPresence && decide (f = .gone))) = true := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdObserved, hr] at hStep
  split at hStep
  · split at hStep
    · rename_i hc
      cases hb : bookCreateFees current s.db.books r with
      | none => simp [hb] at hStep
      | some b =>
        simp only [hb, Option.map_some, Option.some.injEq] at hStep
        subst hStep
        refine ⟨b, rfl, by rw [db_commit], ?_, ?_, hc.2.2.1 rfl⟩
        · rw [db_commit]; exact assocGet_set_self _ _ _
        · simp [db_commit]
    · cases hStep
  · cases hStep

/-- `LDG-39`, resolved *observed* after the release: the parked setup fee and prepaid unit settle in
the resolution's own commit, both as operator deficiency. No tenant changes, even where a replacement
commitment is open for the same machine, and nothing stays parked. -/
@[req "LDG-39"]
theorem observed_after_release_is_operator_deficiency {s s' : SystemState} {order : OperationId}
    {credit : Rat} {att : Nat} {cleanup : EpisodeId} {acked : Bool} {r : ParkedCreate}
    {t : TenantState}
    (hStep : Step current s (.exec (.resolveObserved order credit att cleanup) acked) s')
    (hr : parkedFor s.db order = some r) (ht : s.db.tenants r.tenant = some t)
    (hc : s.db.books.commitment r.tenant (r.machine, r.order) = none) :
    (∀ tid, s'.db.tenants tid = s.db.tenants tid) ∧
    s'.db.books.customerDebits = s.db.books.customerDebits ∧
    s'.db.books.operatorDeficiency = s.db.books.operatorDeficiency + r.fees ∧
    r ∉ s'.db.unresolved := by
  obtain ⟨b, hb, hb', _, hun, _⟩ := observed_some hStep hr
  rw [commitment_of _ ht] at hc
  obtain ⟨b₁, h1, t1, c1, d1⟩ := bookDebit_unpaid (b := s.db.books) (o := r.owes .setupFee)
    (computed := r.setupFee) ht hc
  obtain ⟨b₂, h2, t2, c2, d2⟩ := bookDebit_unpaid (b := b₁) (o := r.owes .firstUnit)
    (computed := r.firstUnit) ((t1 _).trans ht) hc
  simp only [bookCreateFees, h1, Option.bind_some, h2, Option.some.injEq] at hb
  subst hb
  simp only [Db.tenants, hb']
  refine ⟨fun tid => (t2 tid).trans (t1 tid), c2.trans c1, ?_, hun⟩
  rw [d2, d1]; simp only [ParkedCreate.fees]; omega

/-- `LDG-39`, resolved *observed* with the create's own commitment still open: "debit against it". The
two parked fees draw on it together and on nothing else, up to what it holds, and only the excess is
the operator's. -/
@[req "LDG-39"]
theorem observed_draws_on_its_own_commitment {s s' : SystemState} {order : OperationId}
    {credit : Rat} {att : Nat} {cleanup : EpisodeId} {acked : Bool} {r : ParkedCreate}
    {t : TenantState} {c : Commitment} (hreach : Reach current s)
    (hStep : Step current s (.exec (.resolveObserved order credit att cleanup) acked) s')
    (hr : parkedFor s.db order = some r) (ht : s.db.tenants r.tenant = some t)
    (hc : t.commitments (r.machine, r.order) = some c) :
    let paid := min c.reserved (r.fees : Int)
    (∃ t', s'.db.tenants r.tenant = some t' ∧ t'.available = t.available ∧
      t'.ledgerSum = t.ledgerSum - paid ∧
      t'.commitments (r.machine, r.order) = some { c with reserved := c.reserved - paid } ∧
      ∀ k, k ≠ (r.machine, r.order) → t'.commitments k = t.commitments k) ∧
    s'.db.books.customerDebits = s.db.books.customerDebits + paid ∧
    s'.db.books.operatorDeficiency = s.db.books.operatorDeficiency + (r.fees - paid) ∧
    r ∉ s'.db.unresolved := by
  obtain ⟨b, hb, hb', _, hun, _⟩ := observed_some hStep hr
  have h0 := ((reach_wf hreach).live.books.tenantsWf _ t ht).reservedNonneg _ c hc
  obtain ⟨b₁, h1, h2⟩ := Option.bind_eq_some_iff.mp hb
  obtain ⟨⟨t₁, ht₁, a₁, l₁, m₁, o₁⟩, c₁, d₁⟩ :=
    paired_debit_clamps (o := r.owes .setupFee) ht hc h1
  obtain ⟨⟨t₂, ht₂, a₂, l₂, m₂, o₂⟩, c₂, d₂⟩ :=
    paired_debit_clamps (o := r.owes .firstUnit) ht₁ m₁ h2
  simp only [Ledger.clamp] at l₁ c₁ d₁ m₁ l₂ c₂ d₂ m₂
  simp only [Db.tenants, hb', ParkedCreate.fees]
  refine ⟨⟨t₂, ht₂, a₂.trans a₁, by omega, ?_, fun k hk => (o₂ k hk).trans (o₁ k hk)⟩,
    by omega, by omega, hun⟩
  have : t₂.commitments (r.machine, r.order) = _ := m₂
  rw [this]
  simp only [Option.some.injEq, Commitment.mk.injEq, true_and]
  omega

/-- `LDG-62`, `LDG-39`: an extension that opens a commitment for a present machine opens it under an
operation id nothing used before, on the account the machine bills to, holding the whole amount, and
from then on that commitment funds the row. Every other commitment, a replacement create's under the
same machine id included, stays exactly as it was, and the earlier orders keep their records. -/
@[req "LDG-62"]
theorem extension_opens_its_own_commitment {s s' : SystemState} {tid : TenantId} {m : MachineId}
    {order : OperationId} {amount : Int} {acked : Bool} (hr : Reach current s)
    (hStep : Step current s (.exec (.openRunway tid m order amount) acked) s') :
    ∃ mr, s.db.machines m = some mr ∧ extendable s tid mr ∧ 0 < amount ∧
      s.db.books.commitment tid (m, mr.fundedBy) = none ∧
      s'.db.books.commitment tid (m, order) = some ⟨mr.key.1, .extension, amount⟩ ∧
      (∀ tid' k, k ≠ (m, order) → s'.db.books.commitment tid' k = s.db.books.commitment tid' k) ∧
      s'.db.machines m = some
        (MachineRecord.rederived { mr with fundedBy := order } s.env.now s'.db.books m) ∧
      s'.db.episodeList = s.db.episodeList ∧ s'.env.now = s.env.now ∧
      ∀ order₀ o, assocGet s.db.orders order₀ = some o →
        order ≠ order₀ ∧ assocGet s'.db.orders order₀ = some o := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdOpenRunway] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i mr hm
      split at hStep
      · rename_i hc
        cases hb : bookOpen current s.db.books tid (m, order) mr.key.1 .extension amount with
        | none => simp [hb] at hStep
        | some b =>
          simp only [hb, Option.map_some, Option.some.injEq] at hStep
          subst hStep
          obtain ⟨_, c2, c3⟩ := bookOpen_commitment hb
          refine ⟨mr, hm, hc.1, hc.2.2.2, hc.2.1, by rw [db_commit]; exact c2,
            fun tid' k hk => by rw [db_commit]; exact c3 tid' k (.inl hk), ?_, by rw [db_commit], rfl,
            fun order₀ o ho => ?_⟩
          · rw [db_commit]; exact assocGet_set_self _ _ _
          · have hin : order₀ ∈ s.env.issued := (reach_wf hr).live.orders _ (assocGet_mem ho)
            have hne : order ≠ order₀ := fun he => hc.2.2.1 (he ▸ hin)
            refine ⟨hne, ?_⟩
            rw [db_commit]
            simp [assocGet, Ne.symm hne, ho]
      · cases hStep
  · cases hStep

/-- `LDG-39` after `OPS-36`: runway bought for a late-attached machine is out of the earlier order's
reach. A fee that then arrives for that order leaves the extension's commitment as it was opened, and
where the order's own commitment is gone it leaves every tenant alone and is operator deficiency. -/
@[req "LDG-39"]
theorem late_fee_never_draws_on_an_extension {s s₁ s₂ : SystemState} {order order' : OperationId}
    {o : OrderRecord} {reserve : Int} {amount : Nat} {a₁ a₂ : Bool} (hr : Reach current s)
    (ho : assocGet s.db.orders order = some o)
    (hOpen : Step current s (.exec (.openRunway o.tenant o.machine order' reserve) a₁) s₁)
    (hFee : Step current s₁ (.exec (.postFee order amount) a₂) s₂) :
    (∃ acc, s₂.db.books.commitment o.tenant (o.machine, order') = some ⟨acc, .extension, reserve⟩) ∧
    (s.db.books.commitment o.tenant (o.machine, order) = none →
      (∀ tid, s₂.db.tenants tid = s₁.db.tenants tid) ∧
      s₂.db.books.customerDebits = s₁.db.books.customerDebits ∧
      s₂.db.books.operatorDeficiency = s₁.db.books.operatorDeficiency + amount) := by
  obtain ⟨mr, _, _, _, _, hc, hoth, _, _, _, hkeep⟩ := extension_opens_its_own_commitment hr hOpen
  obtain ⟨hne, ho₁⟩ := hkeep order o ho
  have hsl : ((o.machine, order') : Slot) ≠ (o.machine, order) :=
    fun he => hne (congrArg Prod.snd he)
  refine ⟨⟨mr.key.1, (fee_touches_no_other_orders_commitment hFee ho₁ _ _ hsl).trans hc⟩,
    fun hno => ?_⟩
  obtain ⟨t, ht, _⟩ := Option.bind_eq_some_iff.mp hc
  exact late_fee_is_operator_deficiency hFee ho₁ ht ((hoth _ _ (Ne.symm hsl)).trans hno)

/-- `OPS-36`: every attach leaves the machine funded by its create's own commitment, or leaves the
cleanup cancellation's episode open on it, in the one commit. The row it writes is present and
unfenced. -/
@[req "OPS-36"]
theorem attach_is_funded_or_has_its_cleanup {s s' : SystemState} {order : OperationId}
    {credit : Rat} {att : Nat} {cleanup : EpisodeId} {acked : Bool} {r : ParkedCreate}
    (hStep : Step current s (.exec (.resolveObserved order credit att cleanup) acked) s')
    (hr : parkedFor s.db order = some r) :
    ∃ mr, s'.db.machines r.machine = some mr ∧ mr.gone = false ∧ mr.fencedBy = none ∧
      (Funding s'.db.books r.machine mr ∨
        assocGet s'.db.episodeList cleanup = some ⟨r.machine, .attempting, 0, none⟩) := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdObserved, hr] at hStep
  split at hStep
  · split at hStep
    · cases hb : bookCreateFees current s.db.books r with
      | none => simp [hb] at hStep
      | some b =>
        simp only [hb, Option.map_some, Option.some.injEq] at hStep
        subst hStep
        rw [db_commit]
        refine ⟨_, assocGet_set_self _ _ _, rfl, rfl, ?_⟩
        dsimp only
        cases hbc : b.commitment r.tenant (r.machine, r.order) with
        | some c => exact .inl ⟨c, hbc⟩
        | none => right; simp [current, assocGet_set_self]
    · cases hStep
  · cases hStep

/-- `OPS-36`, where "the original commitment is gone": the attach opens the cleanup episode in its
own commit. The old order's commitment is not reopened, and a replacement's under the same machine id
is not borrowed. -/
@[req "OPS-36"]
theorem late_attach_enqueues_its_cleanup {s s' : SystemState} {order : OperationId}
    {credit : Rat} {att : Nat} {cleanup : EpisodeId} {acked : Bool} {r : ParkedCreate}
    (hStep : Step current s (.exec (.resolveObserved order credit att cleanup) acked) s')
    (hr : parkedFor s.db order = some r)
    (hc : s.db.books.commitment r.tenant (r.machine, r.order) = none) (hwf : Reach current s) :
    assocGet s'.db.episodeList cleanup = some ⟨r.machine, .attempting, 0, none⟩ ∧
    openEpisodeOn s'.db r.machine = true ∧
    ∃ mr, s'.db.machines r.machine = some mr ∧ mr.gone = false ∧ mr.fencedBy = none := by
  obtain ⟨mr, hm, hg, hfe, h⟩ := attach_is_funded_or_has_its_cleanup hStep hr
  obtain ⟨b, hb, hb', hm', _⟩ := observed_some hStep hr
  have he : assocGet s'.db.episodeList cleanup = some ⟨r.machine, .attempting, 0, none⟩ := by
    refine h.resolve_left ?_
    rintro ⟨c, hcm⟩
    rw [hm] at hm'; cases hm'
    rw [hb'] at hcm
    obtain ⟨c₀, h0⟩ := (bookCreateFees_shrinks (reach_wf hwf).live.books hb).back _ _ c hcm
    have h0 : s.db.books.commitment r.tenant (r.machine, r.order) = some c₀ := h0
    rw [hc] at h0; cases h0
  refine ⟨he, ?_, mr, hm, hg, hfe⟩
  simp only [openEpisodeOn, List.any_eq_true]
  exact ⟨_, assocGet_mem he, by simp [Tables.Episode.isOpen]⟩

/-- `OPS-43`: "Step 9 MUST begin only after step 8's transaction is acknowledged." Whichever way a
create ends, the commit that records its order is acknowledged, so no failover leaves an order the
promoted store never heard of. -/
@[req "OPS-43"]
theorem create_waits_for_an_acknowledged_record {s s' : SystemState} {tid : TenantId} {m : MachineId}
    {order : OperationId} {key : ResourceKey} {cur : CurrencyId} {rate : Rat} {acked : Bool}
    {cmd : Command}
    (hcmd : (∃ credit att setup unit,
        cmd = .provisionMachine tid m order key cur rate credit att setup unit) ∨
      ∃ setup unit, cmd = .ambiguousCreate tid m order key cur rate setup unit)
    (hStep : Step current s (.exec cmd acked) s') : acked = true := by
  unfold Step at hStep
  rcases hcmd with ⟨credit, att, setup, unit, rfl⟩ | ⟨setup, unit, rfl⟩
  · simp only [step?, applyCommand, cmdProvision] at hStep
    split at hStep
    · split at hStep
      · cases hStep
      · split at hStep
        · rename_i hc; exact hc.2.2.2 rfl
        · cases hStep
    · cases hStep
  · simp only [step?, applyCommand, cmdAmbiguous] at hStep
    split at hStep
    · split at hStep
      · cases hStep
      · split at hStep
        · rename_i hc; exact hc.2 rfl
        · cases hStep
    · cases hStep

/-- `OPS-27`: a create attaches on a recorded lookup that found the machine under its order by a direct
read, asked after the create's wait had ended. The answer has to be there already, and the row's first
billed instant, currency and rate are the ones that read showed. Nothing the engine has not been told
decides the attach or is written by it, and what it was told is so. -/
@[req "OPS-27"]
theorem attach_needs_a_recorded_match {s s' : SystemState} {order : OperationId}
    {credit : Rat} {att : Nat} {cleanup : EpisodeId} {acked : Bool} {r : ParkedCreate}
    (hreach : Reach current s)
    (hStep : Step current s (.exec (.resolveObserved order credit att cleanup) acked) s')
    (hr : parkedFor s.db order = some r) :
    (∃ w f mr, r.waitEndedAt = some w ∧ f ∈ s.env.findings ∧ f.order = r.order ∧ f.key = r.key ∧
      w ≤ f.askedAt ∧ f.result = .found ∧ s'.db.machines r.machine = some mr ∧
      f.seen = some ⟨mr.billableFrom, mr.currency, mr.providerRate⟩) ∧
    (s.env.res r.key).status ≠ .absent ∧ (s.env.res r.key).order = some r.order := by
  obtain ⟨_, _, _, hrow, _, hev⟩ := observed_some hStep hr
  have hfacts := (reach_wf hreach).facts
  refine ⟨?_, found_status hfacts hev⟩
  obtain ⟨w, f, h1, h2, h3, h4, h5, h6⟩ := evidenced_some hev
  have h6 : f.result = .found := by simpa [current] using h6
  refine ⟨w, f, _, h1, h2, h3, h4, h5, h6, hrow, ?_⟩
  rw [seenFor_eq hfacts, hfacts.seen f h2, if_pos h6, h4]; rfl

/-- `OPS-27` and `PRV-36` on a create resolved *absent*: the recorded lookup behind it found the
machine gone and was asked past the visibility window, or was an authoritative search that came back
empty and was asked past the negative window. Both windows count from the end of the create's wait. A
lookup that was refused or never sent is neither. -/
@[req "OPS-27"]
theorem absent_needs_recorded_absence {s s' : SystemState} {order : OperationId} {acked : Bool}
    {r : ParkedCreate} (hStep : Step current s (.exec (.resolveAbsent order) acked) s')
    (hr : parkedFor s.db order = some r) :
    ∃ w f, r.waitEndedAt = some w ∧ f ∈ s.env.findings ∧ f.order = r.order ∧ f.key = r.key ∧
      ((f.result = .gone ∧ w + s.env.visibilitySecs ≤ f.askedAt) ∨
        (f.result = .empty true ∧ w + s.env.negativeWindowSecs ≤ f.askedAt)) := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdAbsent, hr] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · split at hStep
      · rename_i hev
        obtain ⟨w, f, h1, h2, h3, h4, h5, h6⟩ := evidenced_some hev
        exact ⟨w, f, h1, h2, h3, h4, .inl ⟨of_decide_eq_true h6, h5⟩⟩
      · split at hStep
        · rename_i hev
          obtain ⟨w, f, h1, h2, h3, h4, h5, h6⟩ := evidenced_some (hev.2 rfl)
          exact ⟨w, f, h1, h2, h3, h4, .inr ⟨of_decide_eq_true h6, h5⟩⟩
        · cases hStep
  · cases hStep

/-- `OPS-33`: while a create is unresolved, its commitment goes back only on a search that came back
empty and was asked past the negative window, counted from the end of the create's wait, and not where
any lookup has matched the order, its machine found or still being provisioned. -/
@[req "OPS-33"]
theorem early_release_waits_for_the_negative_window {s s' : SystemState} {tid : TenantId}
    {m : MachineId} {order : OperationId} {acked : Bool} {r : ParkedCreate}
    (hStep : Step current s (.exec (.releaseCommitment tid m order) acked) s')
    (hr : r ∈ s.db.unresolved) (ho : r.order = order) :
    (∃ w f, r.waitEndedAt = some w ∧ f ∈ s.env.findings ∧ f.order = r.order ∧ f.key = r.key ∧
      w + s.env.negativeWindowSecs ≤ f.askedAt ∧ (f.result = .empty true ∨ f.result = .empty false)) ∧
    matchRecorded s.env r = false := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdRelease] at hStep
  split at hStep
  · split at hStep
    · rename_i hrel
      obtain ⟨hev, hno⟩ := hrel.1 r hr ho
      obtain ⟨w, f, h1, h2, h3, h4, h5, h6⟩ := evidenced_some hev
      exact ⟨⟨w, f, h1, h2, h3, h4, h5, by simpa using h6⟩, hno rfl⟩
    · cases hStep
  · cases hStep

/-- `PRV-36`: a resolution's lookup is sent no earlier than the visibility window after the create's
wait ended, and not at all while the engine still waits. -/
@[req "PRV-36"]
theorem lookup_waits_for_the_visibility_window {s s' : SystemState} {order : OperationId}
    (hStep : Step current s (.lookup order) s') :
    ∃ r w, parkedFor s.db order = some r ∧ r.waitEndedAt = some w ∧
      w + s.env.visibilitySecs ≤ s.env.now ∧ DispatchedToProvider s' r.key.1 ∧ s'.db = s.db := by
  unfold Step at hStep
  simp only [step?, stepLookup] at hStep
  split at hStep
  · cases hStep
  · rename_i r hr
    split at hStep
    · rename_i hc
      obtain ⟨w, hw, hle⟩ := hc.2.1
      cases hStep
      exact ⟨r, w, hr, hw, hle, List.mem_singleton.mpr rfl, rfl⟩
    · cases hStep

/-- `LDG-32` and `LDG-39` on a create resolved *absent*, landed and gone or never landed: its own
commitment closes in the resolution's commit and all of it returns to `available`. The ledger does
not move, no customer is debited, every other commitment stays, and the order is resolved. -/
@[req "LDG-32"]
theorem absent_releases_the_commitment {s s' : SystemState} {order : OperationId} {acked : Bool}
    {r : ParkedCreate} {c : Commitment} (hreach : Reach current s)
    (hStep : Step current s (.exec (.resolveAbsent order) acked) s')
    (hr : parkedFor s.db order = some r)
    (hc : s.db.books.commitment r.tenant (r.machine, r.order) = some c) :
    s'.db.books.commitment r.tenant (r.machine, r.order) = none ∧
    (∃ t t', s.db.tenants r.tenant = some t ∧ s'.db.tenants r.tenant = some t' ∧
      t'.available = t.available + c.reserved ∧ t'.ledgerSum = t.ledgerSum) ∧
    (∀ tid k, k ≠ (r.machine, r.order) →
      s'.db.books.commitment tid k = s.db.books.commitment tid k) ∧
    s'.db.books.customerDebits = s.db.books.customerDebits ∧ Resolved s'.db r.order := by
  have hl := (reach_wf hreach).live
  obtain ⟨t, ht, hct⟩ := Option.bind_eq_some_iff.mp hc
  have hrel : bookRelease s.db.books r.tenant (r.machine, r.order) = some { s.db.books with
      tenantList := assocSet s.db.books.tenantList r.tenant
        { t with
          available := t.available + c.reserved
          commitmentList := assocErase t.commitmentList (r.machine, r.order) } } := by
    simp only [bookRelease, ht, hct]
  have hown : bookReleaseOwn s.db.books r = { s.db.books with
      tenantList := assocSet s.db.books.tenantList r.tenant
        { t with
          available := t.available + c.reserved
          commitmentList := assocErase t.commitmentList (r.machine, r.order) } } := by
    simp only [bookReleaseOwn, hrel, Option.getD_some]
  obtain ⟨hnone, hoth⟩ := bookRelease_commitment hl.books hrel
  have hin := List.mem_of_find?_eq_some hr
  have hres : ∀ b, Resolved { s.db with
      books := b, unresolved := s.db.unresolved.filter (fun x => decide (x ≠ r)) } r.order :=
    fun b => ⟨hl.runway.creates.1 r hin, fun x hx he => by
      obtain ⟨h1, h2⟩ := List.mem_filter.mp hx
      exact absurd (hl.runway.creates.2 x h1 r hin he) (by simpa using h2)⟩
  unfold Step at hStep
  simp only [step?, applyCommand, cmdAbsent, hr, hown] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · split at hStep
      · cases hStep
        rw [db_commit, (bookOutage_eq _ _ _).choose_spec]
        exact ⟨hnone, ⟨t, _, ht, assocGet_set_self _ _ _, rfl, rfl⟩,
          fun tid k hk => hoth tid k (.inl hk),
          by simp [Books.customerDebits, bookAbsorbed, sumPostings], hres _⟩
      · split at hStep
        · cases hStep
          rw [db_commit]
          exact ⟨hnone, ⟨t, _, ht, assocGet_set_self _ _ _, rfl, rfl⟩,
            fun tid k hk => hoth tid k (.inl hk), rfl, hres _⟩
        · cases hStep
  · cases hStep

/-- `OPS-27`: once a lookup of the order has read its machine gone, no *observed* resolution of it is
admitted, whatever an earlier lookup had found: no row is written and no customer is debited. -/
@[req "OPS-27"]
theorem recorded_gone_never_attaches {s : SystemState} {order : OperationId} {r : ParkedCreate}
    (hr : parkedFor s.db order = some r) (hg : goneRecorded s.env r = true) :
    ∀ credit att cleanup acked s',
      ¬Step current s (.exec (.resolveObserved order credit att cleanup) acked) s' := by
  intro credit att cleanup acked s' hStep
  unfold Step at hStep
  simp only [step?, applyCommand, cmdObserved, hr] at hStep
  split at hStep
  · split at hStep
    · rename_i hc
      have := hc.2.2.2.1 rfl
      rw [hg] at this; cases this
    · cases hStep
  · cases hStep

/-- And it stays recorded. No step takes a finding away, a failover included, except the order going out
as a new request, which no store that still holds its record admits. -/
@[req "OPS-27"]
theorem recorded_gone_is_kept {s s' : SystemState} {ev : Event} {r : ParkedCreate}
    (hStep : Step current s ev s') (hg : goneRecorded s.env r = true)
    (hnew : r.order ∈ s.db.dispatched) : goneRecorded s'.env r = true := by
  obtain ⟨f, hf, h1⟩ := List.any_eq_true.mp hg
  have ho : f.order = r.order := (of_decide_eq_true h1).1
  exact List.any_eq_true.mpr ⟨f, step_keeps_findings hStep hf (ho ▸ hnew), h1⟩

/-- `LDG-39` and `OPS-27`: what is left for that order is the *absent* resolution, and it settles on the
operator. The parked fees are operator deficiency, no customer is debited, and the create's own
commitment is closed (`absent_releases_the_commitment` returns it to `available`). -/
@[req "LDG-39"]
theorem recorded_gone_settles_on_the_operator {s s' : SystemState} {order : OperationId}
    {acked : Bool} {r : ParkedCreate} (hreach : Reach current s)
    (hStep : Step current s (.exec (.resolveAbsent order) acked) s')
    (hr : parkedFor s.db order = some r) (hg : goneRecorded s.env r = true) :
    s'.db.books.operatorDeficiency = s.db.books.operatorDeficiency + r.fees ∧
    s'.db.books.customerDebits = s.db.books.customerDebits ∧
    s'.db.books.commitment r.tenant (r.machine, r.order) = none ∧ Resolved s'.db r.order := by
  have hwf := reach_wf hreach
  have hl := hwf.live
  have hin := (parkedFor_some hr).1
  have hrec : (bookReleaseOwn s.db.books r).record = s.db.books.record ∧
      (bookReleaseOwn s.db.books r).commitment r.tenant (r.machine, r.order) = none := by
    unfold bookReleaseOwn
    cases hb : bookRelease s.db.books r.tenant (r.machine, r.order) with
    | none =>
      refine ⟨rfl, ?_⟩
      unfold bookRelease at hb
      simp only [Option.getD_none, Books.commitment]
      cases ht : assocGet s.db.books.tenantList r.tenant with
      | none => rfl
      | some t =>
        simp only [ht] at hb
        cases hc : t.commitments (r.machine, r.order) with
        | none => simpa using hc
        | some c => simp [hc] at hb
    | some b => exact ⟨(bookRelease_wf hl.books hb).2, (bookRelease_commitment hl.books hb).1⟩
  have hpost : (bookReleaseOwn s.db.books r).postings = s.db.books.postings :=
    (Books.record_eq hrec.1).1
  unfold Step at hStep
  simp only [step?, applyCommand, cmdAbsent, hr] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · split at hStep
      · cases hStep
        rw [db_commit, (bookOutage_eq _ _ _).choose_spec]
        refine ⟨?_, ?_, hrec.2, hl.runway.creates.1 r hin, fun x hx he => ?_⟩
        · simp only [Books.operatorDeficiency, bookAbsorbed, hpost, sumPostings, Posting.absorbed,
            ParkedCreate.fees]
          omega
        · simp [Books.customerDebits, bookAbsorbed, sumPostings, hpost]
        · obtain ⟨h1, h2⟩ := List.mem_filter.mp hx
          exact absurd (hl.runway.creates.2 x h1 r hin he) (by simpa using h2)
      · split at hStep
        · rename_i hev
          exfalso
          have hab := (empty_status hwf.facts hwf.orders hin (hev.1 rfl) (hev.2 rfl)).1
          obtain ⟨f, hf, h1⟩ := List.any_eq_true.mp hg
          obtain ⟨_, hk, hres⟩ := of_decide_eq_true h1
          have := hwf.facts.facts f hf
          simp only [Evidence.Stands, hres, hk, hab] at this
          cases this.1
        · cases hStep
  · cases hStep

/-- `LDG-64`: a machine that landed, ran into a rate outage and exited before any row held it. The
*absent* resolution its recorded match settles on books every no-rate second the provider billed for it
as `rate_outage` deficiency, so none is left unbooked. -/
@[req "LDG-64"]
theorem matched_gone_order_leaves_no_unbooked_outage {s s' : SystemState} {order : OperationId}
    {acked : Bool} {r : ParkedCreate} (hreach : Reach current s)
    (hStep : Step current s (.exec (.resolveAbsent order) acked) s')
    (hr : parkedFor s.db order = some r) (hg : goneRecorded s.env r = true) :
    s'.db.books.outageSecs r.key = (s'.env.res r.key).unratedSecs := by
  have hwf := reach_wf hreach
  have hin := (parkedFor_some hr).1
  have hrec : (bookReleaseOwn s.db.books r).outages = s.db.books.outages := by
    rcases bookReleaseOwn_cases s.db.books r with he | ⟨b, hb, he⟩ <;> rw [he]
    exact (Books.record_eq (bookRelease_wf hwf.live.books hb).2).2
  unfold Step at hStep
  simp only [step?, applyCommand, cmdAbsent, hr] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i hno
      have hrow : noRowFor s.db r.key = true := by simpa using (not_or.mp hno).2
      have h0 := (hwf.live.uncarried r.key (fun _ _ hx => noRowFor_iff hrow hx)).resolve_right
        (fun h => h.2.2 ⟨r, hin, rfl⟩)
      split at hStep
      · cases hStep
        rw [db_commit]
        dsimp only [commit]
        rw [if_pos (show current.matchedGoneBooksOutage = true from rfl),
          bookOutage_outageSecs, if_pos (show r.key = (r.owes .usage).resource from rfl),
          show (bookAbsorbed (bookReleaseOwn s.db.books r) r).outageSecs r.key =
            s.db.books.outageSecs r.key by simp only [Books.outageSecs, bookAbsorbed, hrec],
          h0, Nat.zero_add]
        simp only [res_setRes, if_true, Resource.settle]
      · split at hStep
        · rename_i hev
          exfalso
          have hab := (empty_status hwf.facts hwf.orders hin (hev.1 rfl) (hev.2 rfl)).1
          obtain ⟨f, hf, h1⟩ := List.any_eq_true.mp hg
          obtain ⟨_, hk, hres⟩ := of_decide_eq_true h1
          have := hwf.facts.facts f hf
          simp only [Evidence.Stands, hres, hk, hab] at this
          cases this.1
        · cases hStep
  · cases hStep

/-- `OPS-33`: a lookup that matched the order while its machine was still being provisioned holds the
order's commitment, whatever a later search says. No release closes it while the order is unresolved,
and an *absent* resolution of it has a read of that machine gone behind it. It attaches nothing
either: only a machine read as found does (`attach_needs_a_recorded_match`). -/
@[req "OPS-33"]
theorem in_progress_match_holds_the_commitment {s : SystemState} {r : ParkedCreate} {f : Evidence}
    (hin : r ∈ s.db.unresolved) (hf : f ∈ s.env.findings) (ho : f.order = r.order)
    (hk : f.key = r.key) (hp : f.result = .provisioning) :
    (∀ tid m acked s', ¬Step current s (.exec (.releaseCommitment tid m r.order) acked) s') ∧
    ∀ acked s', parkedFor s.db r.order = some r →
      Step current s (.exec (.resolveAbsent r.order) acked) s' → goneRecorded s.env r = true := by
  have hm : matchRecorded s.env r = true :=
    List.any_eq_true.mpr ⟨f, hf, decide_eq_true ⟨ho, hk, .inr hp⟩⟩
  refine ⟨fun tid m acked s' h => ?_, fun acked s' hr h => ?_⟩
  · have := (early_release_waits_for_the_negative_window h hin rfl).2
    rw [hm] at this; cases this
  · unfold Step at h
    simp only [step?, applyCommand, cmdAbsent, hr, hm] at h
    split at h
    · split at h
      · cases h
      · split at h
        · rename_i hev
          obtain ⟨_, g, _, h2, h3, h4, _, h6⟩ := evidenced_some hev
          exact List.any_eq_true.mpr ⟨g, h2, decide_eq_true ⟨h3, h4, of_decide_eq_true h6⟩⟩
        · split at h
          · rename_i hev; cases hev.1 rfl
          · cases h
    · cases h

/-- `PRV-36`: a create's wait ends once. Whatever failover took the record away and however late the
replay, the stored end is the one instant the engine's wait really ended at. -/
@[req "PRV-36"]
theorem a_wait_ends_at_one_instant {s : SystemState} {r : ParkedCreate} {w : Nat}
    (hr : Reach current s) (hin : r ∈ s.db.unresolved) (hw : r.waitEndedAt = some w) :
    s.env.waitEnd r.order = some w :=
  (reach_wf hr).orders.ended r hin w hw

/-- `PRV-36`: so a replayed wait-end leaves timely evidence timely. A lookup asked past the window from
the wait's real end settles the order again once the wait-end is written again, with no new lookup. -/
@[req "PRV-36"]
theorem a_replayed_wait_end_keeps_timely_evidence {s s' : SystemState} {order : OperationId}
    {acked : Bool} {r : ParkedCreate} {w secs : Nat} {f : Evidence} {p : Finding → Bool}
    (hStep : Step current s (.exec (.endCreateWait order) acked) s')
    (hw : s.env.waitEnd order = some w) (hr : parkedFor s'.db order = some r)
    (hf : f ∈ s.env.findings) (ho : f.order = order) (hk : f.key = r.key)
    (ht : w + secs ≤ f.askedAt) (hp : p f.result = true) :
    evidenced current s'.env r secs p = true := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdEndWait, hw] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · split at hStep
      · cases hStep
        rw [db_commit] at hr
        obtain ⟨h1, h2⟩ := parkedFor_some hr
        obtain ⟨x, _, rfl⟩ := List.mem_map.mp h1
        have hx : x.order = order := (endWait_order _ _ _).1.symm.trans h2
        have hwin : (x.endWait order w).windowStart current = some w := by
          simp [ParkedCreate.windowStart, current, ParkedCreate.endWait, hx]
        simp only [show current.waitEndsOnce = true from rfl, ite_true, Option.getD_some] at hk h2 ⊢
        unfold evidenced
        rw [hwin]
        refine List.any_eq_true.mpr ⟨f, hf, ?_⟩
        simp only [Bool.and_eq_true, decide_eq_true_eq]
        exact ⟨⟨⟨ho.trans h2.symm, hk⟩, ht⟩, hp⟩
      · cases hStep
  · cases hStep

/-- `PRV-36` and `OPS-27`: ending the wait ends nothing at the provider. An order that was in flight is
in flight still, and where its account can bill it is admitted to land straight afterwards. -/
@[req "PRV-36"]
theorem an_order_can_land_after_its_wait_ends {s s' : SystemState} {order : OperationId}
    {acked : Bool} {q : CreateCall}
    (hStep : Step current s (.exec (.endCreateWait order) acked) s')
    (hq : s.env.creates.find? (fun q => decide (q.order = order)) = some q)
    (hacc : q.key.1 ∉ s.env.terminated ∧ (s.env.credentialOf q.key.1).isSome = true) :
    s'.env.creates = s.env.creates ∧ (∃ r, parkedFor s'.db order = some r ∧ r.waitEndedAt ≠ none) ∧
    ∃ s'', Step current s' (.createLands order) s'' ∧
      (s''.env.res q.key).status = .billing ∧ (s''.env.res q.key).order = some q.order ∧
      (s''.env.res q.key).startedAt = s'.env.now := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdEndWait] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i r hr
      split at hStep
      · cases hStep
        refine ⟨rfl, ?_, ?_⟩
        · rw [db_commit]
          have hor := (parkedFor_some hr)
          have hsome : (parkedFor { s.db with
              unresolved := s.db.unresolved.map
                (ParkedCreate.endWait order ((s.env.waitEnd order).getD s.env.now)) } order).isSome =
              true := by
            simp only [parkedFor, List.find?_isSome]
            exact ⟨_, List.mem_map.mpr ⟨r, hor.1, rfl⟩, by
              simpa only [(endWait_order _ _ _).1, decide_eq_true_eq] using hor.2⟩
          obtain ⟨r', hr'⟩ := Option.isSome_iff_exists.mp hsome
          refine ⟨r', hr', ?_⟩
          obtain ⟨h1, h2⟩ := parkedFor_some hr'
          obtain ⟨x, _, rfl⟩ := List.mem_map.mp h1
          have hx : x.order = order := (endWait_order _ _ _).1.symm.trans h2
          simp [ParkedCreate.endWait, hx]
        · simp only [Step, step?, stepLand, commit, Env.endWait, hq]
          split <;> split
          all_goals first
            | (next hno => exact absurd hacc hno)
            | (refine ⟨_, rfl, ?_⟩
               simp only [Env.res, Env.setRes, assocGet_set_self]
               exact ⟨rfl, rfl, rfl⟩)
      · cases hStep
  · cases hStep

/-- `OPS-27`: a search answered inside the negative window, or one that cannot be made authoritative,
leaves the order on its way: it can still land after the answer. -/
@[req "OPS-27"]
theorem an_order_can_land_after_a_search {s s' : SystemState} {order : OperationId}
    {key : ResourceKey} {askedAt : Nat} {result : Finding}
    (hStep : Step current s (.lookupReply order key askedAt result) s')
    (hf : ¬result.final current s.env order key askedAt) : s'.env.creates = s.env.creates := by
  unfold Step at hStep
  simp only [step?, stepLookupReply] at hStep
  split at hStep
  · cases hStep
    obtain ⟨l, hl⟩ := accept_eq { s.env with
      pending := s.env.pending.erase ⟨key.1, .lookup order key askedAt⟩
      creates := s.env.creates.filter (fun q =>
        decide (q.order ≠ order ∨ ¬result.final current s.env order key askedAt))
      findings := ⟨order, key, askedAt, result,
        if result = .found then some (s.env.res key).seen else none⟩ :: s.env.findings } key.1
    rw [hl]
    exact List.filter_eq_self.mpr (fun _ _ => by simp [hf])
  · cases hStep

/-- `OPS-33`: "the negative window MUST NOT run against a matched order that is still in progress". Once a
lookup has matched the order, its machine found or still being provisioned, no later answer to a search
takes it out of the orders on their way, an empty one that could be made authoritative and was asked long
past the negative window included. The store is untouched and the match stays on record. -/
@[req "OPS-33"]
theorem a_matched_order_outlives_an_empty_search {s s' : SystemState} {order : OperationId}
    {key : ResourceKey} {askedAt : Nat} {result : Finding}
    (hStep : Step current s (.lookupReply order key askedAt result) s')
    (hm : s.env.matched order key = true) :
    s'.env.creates = s.env.creates ∧ s'.db = s.db ∧ s'.env.matched order key = true := by
  refine ⟨an_order_can_land_after_a_search hStep (fun h => ?_), ?_⟩
  · rw [h.2.2 rfl] at hm; cases hm
  · unfold Step at hStep
    simp only [step?, stepLookupReply] at hStep
    split at hStep
    · cases hStep
      obtain ⟨l, hl⟩ := accept_eq { s.env with
        pending := s.env.pending.erase ⟨key.1, .lookup order key askedAt⟩
        creates := s.env.creates.filter (fun q =>
          decide (q.order ≠ order ∨ ¬result.final current s.env order key askedAt))
        findings := ⟨order, key, askedAt, result,
          if result = .found then some (s.env.res key).seen else none⟩ :: s.env.findings } key.1
      rw [hl]
      exact ⟨rfl, matched_cons rfl hm⟩
    · cases hStep

/-- `OPS-33`, for every answer that names a match, its machine found, still being provisioned or read gone:
once one is recorded, no answer to a search takes any order out of those on their way. -/
@[req "OPS-33"]
theorem no_recorded_match_is_erased_by_a_search {s s' : SystemState} {order : OperationId}
    {key : ResourceKey} {askedAt : Nat} {result : Finding} {f : Evidence} (hr : Reach current s)
    (hStep : Step current s (.lookupReply order key askedAt result) s')
    (hf : f ∈ s.env.findings) (ho : f.order = order) (hk : f.key = key)
    (hres : f.result = .provisioning ∨ f.result = .found ∨ f.result = .gone) :
    s'.env.creates = s.env.creates := by
  refine an_order_can_land_after_a_search hStep (fun h => ?_)
  obtain ⟨rfl, hw, hno⟩ := h
  have hmatch : ∀ h : f.result = .found ∨ f.result = .provisioning, False := fun h => by
    have : s.env.matched order key = true := List.any_eq_true.mpr ⟨f, hf, by simp [ho, hk, h]⟩
    rw [hno rfl] at this; cases this
  rcases hres with h | h | h
  · exact hmatch (.inr h)
  · exact hmatch (.inl h)
  · have hst := (reach_wf hr).facts.facts f hf
    simp only [Evidence.Stands, h, ho, hk] at hst
    unfold Step at hStep
    simp only [step?, stepLookupReply] at hStep
    split at hStep
    · rename_i hc
      rcases Or.resolve_left hc.2 hw with h1 | h1
      · rw [hst.1] at h1; cases h1
      · exact h1 hst.2
    · cases hStep

/-- `OPS-33`, in the order the two answers come: a lookup finds the machine still being provisioned, and a
later search comes back empty. The order can land all the same, and once it does the resource bills under
that order, with its unresolved record still there to resolve it. -/
@[req "OPS-33"]
theorem an_in_progress_order_can_land_after_an_empty_search {s s₁ s₂ : SystemState}
    {order : OperationId} {q : CreateCall} {askedAt laterAt : Nat} {authoritative : Bool}
    (hr : Reach current s)
    (hMatch : Step current s (.lookupReply order q.key askedAt .provisioning) s₁)
    (hEmpty : Step current s₁ (.lookupReply order q.key laterAt (.empty authoritative)) s₂)
    (hq : s.env.creates.find? (fun q => decide (q.order = order)) = some q)
    (hacc : q.key.1 ∉ s₂.env.terminated ∧ (s₂.env.credentialOf q.key.1).isSome = true) :
    ∃ s₃, Step current s₂ (.createLands order) s₃ ∧ (s₃.env.res q.key).status = .billing ∧
      (s₃.env.res q.key).order = some q.order ∧
      ∃ r ∈ s₃.db.unresolved, r.order = q.order ∧ r.key = q.key := by
  have h1 := an_order_can_land_after_a_search hMatch (fun h => by cases h.1)
  have hm : s₁.env.matched order q.key = true := by
    have h := hMatch
    unfold Step at h
    simp only [step?, stepLookupReply] at h
    split at h
    · cases h
      obtain ⟨l, hl⟩ := accept_eq { s.env with
        pending := s.env.pending.erase ⟨q.key.1, .lookup order q.key askedAt⟩
        creates := s.env.creates.filter (fun x =>
          decide (x.order ≠ order ∨ ¬Finding.provisioning.final current s.env order q.key askedAt))
        findings := ⟨order, q.key, askedAt, .provisioning,
          if Finding.provisioning = .found then some (s.env.res q.key).seen else none⟩ ::
            s.env.findings } q.key.1
      rw [hl]
      exact List.any_eq_true.mpr ⟨_, List.mem_cons_self, by simp⟩
    · cases h
  have h2 := (a_matched_order_outlives_an_empty_search hEmpty hm).1
  have hq₂ : s₂.env.creates.find? (fun q => decide (q.order = order)) = some q := by
    rw [h2, h1]; exact hq
  have hpk := (reach_wf ((hr.step hMatch).step hEmpty)).orders
  have hin := hpk.inFlight q (List.mem_of_find?_eq_some hq₂)
  simp only [Step, step?, stepLand, hq₂, if_pos hacc]
  refine ⟨_, rfl, ?_, ?_, hin⟩ <;> simp only [Env.res, Env.setRes, assocGet_set_self] <;> rfl

/-- `OPS-27`: a create is resolved, either way, only when its order is no longer on its way. What an
order still in flight becomes is accounted for by the unresolved record. -/
@[req "OPS-27"]
theorem no_create_resolves_while_its_order_is_in_flight {s s' : SystemState} {order : OperationId}
    {acked : Bool} {cmd : Command} (hreach : Reach current s)
    (hcmd : cmd = .resolveAbsent order ∨
      ∃ credit att cleanup, cmd = .resolveObserved order credit att cleanup)
    (hStep : Step current s (.exec cmd acked) s') : ∀ q ∈ s.env.creates, q.order ≠ order := by
  have hwf := reach_wf hreach
  cases hr : parkedFor s.db order with
  | none =>
    exfalso
    unfold Step at hStep
    rcases hcmd with rfl | ⟨_, _, _, rfl⟩
    · simp [step?, applyCommand, cmdAbsent, hr] at hStep
    · simp [step?, applyCommand, cmdObserved, hr] at hStep
  | some r =>
    obtain ⟨hin, ho⟩ := parkedFor_some hr
    rw [← ho]
    rcases hcmd with rfl | ⟨_, _, _, rfl⟩
    · unfold Step at hStep
      simp only [step?, applyCommand, cmdAbsent, hr] at hStep
      split at hStep
      · split at hStep
        · cases hStep
        · split at hStep
          · rename_i hev
            exact landed_left hwf.facts hwf.orders hwf.live.runway.creates hin
              (by rw [(gone_status hwf.facts hev).1]; decide)
          · split at hStep
            · rename_i hev
              exact (empty_status hwf.facts hwf.orders hin (hev.1 rfl) (hev.2 rfl)).2
            · cases hStep
      · cases hStep
    · obtain ⟨_, _, _, _, _, hev⟩ := observed_some hStep hr
      exact landed_left hwf.facts hwf.orders hwf.live.runway.creates hin
        (found_status hwf.facts hev).1

/-- A resolved order debits nothing through a create again: no later resolution finds it parked, so
neither *observed* nor *absent* is admitted on it. -/
@[req "OPS-27"]
theorem resolved_order_never_attaches {s : SystemState} {order : OperationId}
    (h : Resolved s.db order) :
    (∀ credit att cleanup acked s',
      ¬Step current s (.exec (.resolveObserved order credit att cleanup) acked) s') ∧
    (∀ acked s', ¬Step current s (.exec (.resolveAbsent order) acked) s') := by
  have hn : parkedFor s.db order = none := by
    unfold parkedFor
    rw [List.find?_eq_none]
    intro r hr; simpa using h.2 r hr
  refine ⟨fun _ _ _ _ s' hStep => ?_, fun _ s' hStep => ?_⟩ <;> unfold Step at hStep
  · simp [step?, applyCommand, cmdObserved, hn] at hStep
  · simp [step?, applyCommand, cmdAbsent, hn] at hStep

/-- The same for good: once an acknowledged commit resolved an order, it is resolved in every state
reached from there, across any run of failovers. No replayed or late *observed* attaches it, and no
second create is sent under it. -/
@[req "OPS-27"]
theorem acknowledged_resolution_is_permanent {s : SystemState} {ack : WalHistory.Ack}
    {order : OperationId} (hr : Reach current s) (hmem : ack ∈ s.acks)
    (hAck : WalHistory.Acknowledged ack)
    (h : Resolved (snapAt s.base s.wal (ack.index + 1)) order) :
    Resolved s.db order ∧ (∀ credit att cleanup acked s',
      ¬Step current s (.exec (.resolveObserved order credit att cleanup) acked) s') := by
  have hwf := reach_wf hr
  have := (retains_live hwf.acksRecord).2 ack hmem hAck
  have hd := (hwf.rows (ack.index + 1) s.wal.length (by omega) (Nat.le_refl _)).resolved _ h
  exact ⟨hd, (resolved_order_never_attaches hd).1⟩

/-! ## Rate outages -/

/-- `LDG-64`, in every reachable state: what a machine has been metered for and the seconds its
currency had no rate for are separate parts of what the provider billed, so no metered second is a
no-rate second. What the row counts as absorbed is exactly the recorded `rate_outage` deficiency, and
is never more than the no-rate time there was. -/
@[req "LDG-64"]
theorem metered_time_never_includes_an_outage {s : SystemState} {m : MachineId} {mr : MachineRecord}
    (hr : Reach current s) (hm : s.db.machines m = some mr) :
    mr.meteredSecs + (s.env.res mr.key).unratedSecs ≤ (s.env.res mr.key).billedSecs ∧
    mr.absorbedSecs = s.db.books.outageSecs mr.key ∧
    mr.absorbedSecs ≤ (s.env.res mr.key).unratedSecs := by
  obtain ⟨h1, h2, h3⟩ := (reach_wf hr).live.split m mr hm
  exact ⟨h1, h3, h2⟩

/-- `LDG-64`: "charge the customer nothing for that window". Time passing while the machine's currency
has no rate leaves what the meter may charge for exactly where it was, and every second of it before an
accepted cancellation's date is owed as operator deficiency instead. -/
@[req "LDG-64"]
theorem outage_time_is_not_chargeable {s s' : SystemState} {m : MachineId} {mr : MachineRecord}
    {dt : Nat} {priced : List CurrencyId} (hr : Reach current s)
    (hm : s.db.machines m = some mr) (hout : mr.currency ∉ priced)
    (hStep : Step current s (.elapse dt priced) s') :
    mr.chargeable current (s'.env.res mr.key) = mr.chargeable current (s.env.res mr.key) ∧
    ((s.env.res mr.key).status = .billing → mr.endsAt = none →
      mr.outageOwed current (s'.env.res mr.key) =
        mr.outageOwed current (s.env.res mr.key) + dt) := by
  have hl := (reach_wf hr).live
  have hcur := (hl.row m mr hm).2.2.2
  obtain ⟨h1, h2, _⟩ := hl.split m mr hm
  have hw := (reach_wf hr).world.dated mr.key
  cases hStep
  dsimp only
  rw [res_elapse]
  rw [hcur] at hout
  by_cases hb : (s.env.res mr.key).status = .billing
  · refine ⟨?_, fun _ hn => ?_⟩
    · cases he : mr.endsAt with
      | none =>
        rw [chargeable_eq, chargeable_eq]
        simp only [Resource.late, current, ite_true, Resource.elapse, hb, if_neg hout, he]
        omega
      | some d =>
        have := hw d
        rw [chargeable_eq, chargeable_eq]
        simp only [Resource.late, current, ite_true, Resource.elapse, hb, if_neg hout, he, secsPast,
          decide_eq_false hout, Bool.false_eq_true, ite_false]
        omega
    · simp only [MachineRecord.outageOwed, Resource.late, current, ite_true, Resource.elapse, hb,
        if_neg hout, hn]
      omega
  · exact ⟨by simp [Resource.elapse, hb], fun h => absurd h hb⟩

private theorem outage_booked {b b' : Books} (ho : b.outages = b'.outages) (mr : MachineRecord)
    (m : MachineId) (n : Nat) :
    (bookOutage b (mr.usage m) n).outageSecs mr.key = b'.outageSecs mr.key + n := by
  rw [bookOutage_outageSecs, if_pos (show mr.key = (mr.usage m).resource from rfl)]
  simp only [Books.outageSecs, ho]

/-- One meter posting, in full (`LDG-38`, `LDG-64`). It charges for `dt` seconds that had a rate and came
before any accepted cancellation's date, and for none at all while the currency has no rate now. An
increment of no seconds is discarded; any other is one usage posting of those seconds at the machine's
rate. The no-rate seconds up to that date not accounted for yet are recorded as `rate_outage`
deficiency, with no posting and no customer debit behind them: all there are, where no cancellation has a
date. -/
@[req "LDG-64"]
theorem meter_charges_rated_time_alone {s s' : SystemState} {m : MachineId} {dt : Nat} {acked : Bool}
    (hr : Reach current s) (hStep : Step current s (.exec (.meterMachine m dt) acked) s') :
    ∃ mr mr', s.db.machines m = some mr ∧ s'.db.machines m = some mr' ∧
      dt ≤ (mr.dated s.env m).chargeable current (s.env.res mr.key) ∧
      mr'.meteredSecs = mr.meteredSecs + dt ∧
      ((dt = 0 ∧ s'.db.books.postings = s.db.books.postings) ∨
        (dt ≠ 0 ∧ ∃ customer paired, s'.db.books.postings =
          ⟨mr.usage m, Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit, customer,
            paired⟩ :: s.db.books.postings)) ∧
      s'.db.books.outageSecs mr.key = max (s.db.books.outageSecs mr.key)
        ((s.env.res mr.key).unratedSecs -
          (s.env.res mr.key).late current (mr.dated s.env m).endsAt false) ∧
      ((mr.dated s.env m).endsAt = none →
        s'.db.books.outageSecs mr.key = (s.env.res mr.key).unratedSecs) ∧
      (mr.currency ∈ s.env.rated ∨ dt = 0) := by
  have hwf := reach_wf hr
  unfold Step at hStep
  simp only [step?, applyCommand, cmdMeter] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i mr₁ hm₁
      obtain ⟨mr, hm, rfl⟩ := Option.map_eq_some_iff.mp hm₁
      split at hStep
      · rename_i hc
        obtain ⟨hr0, hc0, hc1, _⟩ := hwf.live.meter m mr hm
        obtain ⟨_, h2, h3⟩ := hwf.live.split m mr hm
        split at hStep
        · cases hStep
        · rename_i b hb
          obtain ⟨_, ho, hpost, _⟩ := bookIncrement_wf hwf.live.books hr0 hc0 hc1 hb
          cases hStep
          rw [db_commit]
          have hbooked := outage_booked ho (mr.dated s.env m) m
            ((mr.dated s.env m).outageOwed current (s.env.res mr.key))
          have howed : (mr.dated s.env m).outageOwed current (s.env.res mr.key) =
              (s.env.res mr.key).unratedSecs -
                (s.env.res mr.key).late current (mr.dated s.env m).endsAt false -
                mr.absorbedSecs := rfl
          replace hbooked := hbooked.trans (show _ = max (s.db.books.outageSecs mr.key)
              ((s.env.res mr.key).unratedSecs -
                (s.env.res mr.key).late current (mr.dated s.env m).endsAt false) by
            rw [howed, show s.db.books.outageSecs (mr.dated s.env m).key =
              s.db.books.outageSecs mr.key from rfl, ← h3]
            omega)
          refine ⟨mr, _, hm, assocGet_set_self _ _ _, hc.1, rfl, ?_, hbooked, fun hn => ?_, hc.2⟩
          · obtain ⟨l, hl⟩ := bookOutage_eq b ((mr.dated s.env m).usage m)
              ((mr.dated s.env m).outageOwed current (s.env.res (mr.dated s.env m).key))
            dsimp only
            rw [hl]
            exact hpost.imp (fun ⟨h4, h5⟩ => ⟨h4, show b.postings = _ by rw [h5]⟩) id
          · refine hbooked.trans ?_
            rw [hn, ← h3, show (s.env.res mr.key).late current none false = 0 from rfl]
            omega
      · cases hStep
  · cases hStep

/-- `LDG-64`: the meter needs no rate to keep the record. A posting made while the machine's currency has
none debits no customer anything, and leaves every no-rate second so far recorded as the operator's, up
to an accepted cancellation's date where there is one. -/
@[req "LDG-64"]
theorem meter_in_an_outage_debits_nobody {s s' : SystemState} {m : MachineId} {mr : MachineRecord}
    {dt : Nat} {acked : Bool} (hr : Reach current s) (hm : s.db.machines m = some mr)
    (hout : mr.currency ∉ s.env.rated)
    (hStep : Step current s (.exec (.meterMachine m dt) acked) s') :
    dt = 0 ∧ s'.db.books.customerDebits = s.db.books.customerDebits ∧
      s'.db.books.outageSecs mr.key = max (s.db.books.outageSecs mr.key)
        ((s.env.res mr.key).unratedSecs -
          (s.env.res mr.key).late current (mr.dated s.env m).endsAt false) ∧
      ((mr.dated s.env m).endsAt = none →
        s'.db.books.outageSecs mr.key = (s.env.res mr.key).unratedSecs) := by
  obtain ⟨mr₁, _, h1, _, _, _, hp, ho, hn, hdt⟩ := meter_charges_rated_time_alone hr hStep
  rw [hm] at h1; cases h1
  have hdt := hdt.resolve_left hout
  exact ⟨hdt, by
    simp only [Books.customerDebits, (hp.resolve_right (fun h => h.1 hdt)).2], ho, hn⟩

private theorem nextCredit_zero {rate credit : Rat} (h0 : 0 ≤ credit) (h1 : credit < 1) :
    Meter.nextCredit (rate * ((0 : Nat) : Rat)) credit = credit := by
  have hx : rate * ((0 : Nat) : Rat) = 0 := Rat.mul_zero _
  have h2 := postedDebit_zero (rate := rate) h0 h1
  show credit + ((Meter.postedDebit (rate * ((0 : Nat) : Rat)) credit : Int) : Rat) -
    rate * ((0 : Nat) : Rat) = credit
  rw [h2, hx]
  have : ((0 : Int) : Rat) = 0 := rfl
  grind

/-- `LDG-38` and `LDG-64`: the gone-write is the machine's last meter posting. In that one commit it
posts the priced seconds the provider billed up to the stop boundary and no posting had covered, at the
machine's rate and with the credit carried over from the last one, and records the no-rate seconds up to
there as the operator's. The row it leaves has no second of either kind left to account for. Where every
priced second was posted already, or the mark is at the boundary, there is no increment: "an increment
whose end instant is at or before that mark MUST be discarded, not posted", so no posting is made and the
credit stands. Without a cancellation date the boundary is the stop itself, and the row accounts for every
billed second. -/
@[req "LDG-38"]
theorem machine_exit_posts_its_priced_increment {s s' : SystemState} {m : MachineId}
    {mr : MachineRecord} {acked : Bool} {dt : Nat} (hr : Reach current s)
    (hm : s.db.machines m = some mr)
    (hdt : dt = (mr.dated s.env m).chargeable current (s.env.res mr.key))
    (hStep : Step current s (.exec (.recordGone m) acked) s') :
    ∃ mr', s'.db.machines m = some mr' ∧ mr'.gone = true ∧ mr'.key = mr.key ∧
      mr'.endsAt = (mr.dated s.env m).endsAt ∧ mr'.meteredSecs = mr.meteredSecs + dt ∧
      mr'.chargeable current (s.env.res mr.key) = 0 ∧ mr'.outageOwed current (s.env.res mr.key) = 0 ∧
      ((dt = 0 ∧ s'.db.books.postings = s.db.books.postings ∧
          mr'.roundingCredit = mr.roundingCredit) ∨
        (dt ≠ 0 ∧ ∃ customer paired, s'.db.books.postings =
          ⟨mr.usage m, Meter.postedDebit (mr.providerRate * (dt : Rat)) mr.roundingCredit, customer,
            paired⟩ :: s.db.books.postings)) ∧
      s'.db.books.outageSecs mr.key = max (s.db.books.outageSecs mr.key)
        ((s.env.res mr.key).unratedSecs -
          (s.env.res mr.key).late current (mr.dated s.env m).endsAt false) ∧
      ((mr.dated s.env m).endsAt = none →
        mr'.meteredSecs + (s.env.res mr.key).unratedSecs = (s.env.res mr.key).billedSecs ∧
        s'.db.books.outageSecs mr.key = (s.env.res mr.key).unratedSecs) := by
  have hwf := reach_wf hr
  obtain ⟨h1, h2, h3⟩ := hwf.live.split m mr hm
  obtain ⟨hr0, hc0, hc1, _⟩ := hwf.live.meter m mr hm
  have hch : dt = min ((s.env.res mr.key).billedSecs - (s.env.res mr.key).unratedSecs -
        (s.env.res mr.key).late current (mr.dated s.env m).endsAt true - mr.meteredSecs)
      (mr.billableFrom + ((s.env.res mr.key).billedSecs -
        (s.env.res mr.key).late current (mr.dated s.env m).endsAt true -
        (s.env.res mr.key).late current (mr.dated s.env m).endsAt false) -
        (mr.billableFrom + mr.meteredSecs + mr.absorbedSecs)) := hdt
  have howed : (mr.dated s.env m).outageOwed current (s.env.res mr.key) =
      (s.env.res mr.key).unratedSecs -
        (s.env.res mr.key).late current (mr.dated s.env m).endsAt false - mr.absorbedSecs := rfl
  unfold Step at hStep
  simp only [step?, applyCommand, cmdGone, hm, Option.map_some] at hStep
  rw [if_pos (show current.exitPostsIncrement = true from rfl),
    show (mr.dated s.env m).chargeable current (s.env.res (mr.dated s.env m).key) = dt from
      hdt.symm] at hStep
  split at hStep
  · split at hStep
    · split at hStep
      · cases hStep
      · rename_i b hb
        obtain ⟨_, ho, hpost, _⟩ := bookIncrement_wf hwf.live.books hr0 hc0 hc1 hb
        cases hStep
        rw [db_commit]
        have hbooked := outage_booked ho (mr.dated s.env m) m
          ((mr.dated s.env m).outageOwed current (s.env.res mr.key))
        replace hbooked := hbooked.trans (show _ = max (s.db.books.outageSecs mr.key)
            ((s.env.res mr.key).unratedSecs -
              (s.env.res mr.key).late current (mr.dated s.env m).endsAt false) by
          rw [howed, show s.db.books.outageSecs (mr.dated s.env m).key =
            s.db.books.outageSecs mr.key from rfl, ← h3]
          omega)
        refine ⟨_, assocGet_set_self _ _ _, rfl, rfl, rfl, rfl, ?_, ?_, ?_, hbooked, fun hn => ⟨?_, ?_⟩⟩
        · exact Nat.le_zero.mp (Nat.le_trans
            (chargeable_after (mr := mr.dated s.env m) (dt := dt) rfl rfl rfl (Nat.le_add_right _ _))
            (Nat.le_of_eq (by rw [← hdt]; exact Nat.sub_self _)))
        · show (s.env.res mr.key).unratedSecs -
            (s.env.res mr.key).late current (mr.dated s.env m).endsAt false -
            (mr.absorbedSecs + (mr.dated s.env m).outageOwed current (s.env.res mr.key)) = 0
          omega
        · obtain ⟨l, hl⟩ := bookOutage_eq b ((mr.dated s.env m).usage m)
            ((mr.dated s.env m).outageOwed current (s.env.res (mr.dated s.env m).key))
          dsimp only
          rw [hl]
          refine hpost.imp (fun ⟨h4, h5⟩ => ⟨h4, show b.postings = _ by rw [h5], ?_⟩) id
          rw [h4]; exact nextCredit_zero hc0 hc1
        · rw [hn, show (s.env.res mr.key).late current none true = 0 from rfl,
            show (s.env.res mr.key).late current none false = 0 from rfl] at hch
          show mr.meteredSecs + dt + (s.env.res mr.key).unratedSecs = (s.env.res mr.key).billedSecs
          omega
        · refine hbooked.trans ?_
          rw [hn, ← h3, show (s.env.res mr.key).late current none false = 0 from rfl]
          omega
    · cases hStep
  · cases hStep

/-- `LDG-38`, in every reachable state, failovers included: a machine recorded gone has no priced second
left between its mark and its stop boundary that no posting covers. -/
@[req "LDG-38"]
theorem gone_machine_has_no_unposted_priced_time {s : SystemState} {m : MachineId}
    {mr : MachineRecord} (hr : Reach current s) (hm : s.db.machines m = some mr)
    (hg : mr.gone = true) : mr.chargeable current (s.env.res mr.key) = 0 :=
  ((reach_wf hr).live.gone m mr hm hg).2.2

/-- `LDG-38`: a gone-write replayed on a machine already recorded gone finds its mark at the last
increment's end. It posts nothing at all, not even a posting of zero, records no second twice and leaves
the row's marks and its rounding credit as they were. -/
@[req "LDG-38"]
theorem replayed_exit_posts_nothing {s s' : SystemState} {m : MachineId} {mr : MachineRecord}
    {acked : Bool} (hr : Reach current s) (hm : s.db.machines m = some mr) (hg : mr.gone = true)
    (hStep : Step current s (.exec (.recordGone m) acked) s') :
    s'.db.books.postings = s.db.books.postings ∧
    s'.db.books.outageSecs mr.key = s.db.books.outageSecs mr.key ∧
    ∃ mr', s'.db.machines m = some mr' ∧ mr'.gone = true ∧ mr'.meteredSecs = mr.meteredSecs ∧
      mr'.roundingCredit = mr.roundingCredit := by
  obtain ⟨_, h1, h2⟩ := (reach_wf hr).live.gone m mr hm hg
  have h3 := ((reach_wf hr).live.split m mr hm).2.2
  have h4 := late_dated mr s.env m (s.env.res mr.key) true
  have h5 := late_dated mr s.env m (s.env.res mr.key) false
  have hz : 0 = (mr.dated s.env m).chargeable current (s.env.res mr.key) :=
    (Nat.le_zero.mp (Nat.le_trans (chargeable_anti h4 h5) (Nat.le_of_eq h2))).symm
  obtain ⟨mr', k1, k2, _, _, k3, _, _, k4, k5, _⟩ :=
    machine_exit_posts_its_priced_increment hr hm hz hStep
  obtain ⟨_, k6, k7⟩ := k4.resolve_right (fun h => h.1 rfl)
  exact ⟨k6, by rw [k5]; omega, mr', k1, k2, k3, k7⟩

/-- What a meter posting or a gone-write does to its row and its books: `dt` seconds charged, no more than
may be, and every no-rate second still owed. With neither the books are not touched. -/
private theorem increment_moves_the_mark {s s' : SystemState} {m : MachineId} {mr : MachineRecord}
    {cmd : Command} {acked : Bool} (hm : s.db.machines m = some mr)
    (hcmd : cmd = .recordGone m ∨ ∃ dt, cmd = .meterMachine m dt)
    (hStep : Step current s (.exec cmd acked) s') :
    ∃ mr' dt, s'.db.machines m = some mr' ∧
      dt ≤ (mr.dated s.env m).chargeable current (s.env.res mr.key) ∧
      mr'.billableFrom = mr.billableFrom ∧ mr'.meteredSecs = mr.meteredSecs + dt ∧
      mr'.absorbedSecs = mr.absorbedSecs + (mr.dated s.env m).outageOwed current (s.env.res mr.key) ∧
      (dt = 0 → (mr.dated s.env m).outageOwed current (s.env.res mr.key) = 0 →
        s'.db.books = s.db.books) := by
  have hbooks : ∀ {b : Books} {dt : Nat},
      bookIncrement current s.db.books m (mr.dated s.env m) dt = some b → dt = 0 →
      (mr.dated s.env m).outageOwed current (s.env.res mr.key) = 0 →
      bookOutage b ((mr.dated s.env m).usage m)
        ((mr.dated s.env m).outageOwed current (s.env.res mr.key)) = s.db.books := by
    intro b dt hb h0 h1
    subst h0
    cases (hb : some s.db.books = some b)
    rw [h1]; rfl
  unfold Step at hStep
  rcases hcmd with rfl | ⟨dt, rfl⟩
  · simp only [step?, applyCommand, cmdGone, hm, Option.map_some] at hStep
    split at hStep
    · split at hStep
      · split at hStep
        · cases hStep
        · rename_i b hb
          cases hStep
          rw [db_commit]
          exact ⟨_, _, assocGet_set_self _ _ _, Nat.le_refl _, rfl, rfl, rfl, hbooks hb⟩
      · cases hStep
    · cases hStep
  · simp only [step?, applyCommand, cmdMeter, hm, Option.map_some] at hStep
    split at hStep
    · split at hStep
      · rename_i hc
        split at hStep
        · cases hStep
        · rename_i b hb
          cases hStep
          rw [db_commit]
          exact ⟨_, _, assocGet_set_self _ _ _, hc.1, rfl, rfl, rfl, hbooks hb⟩
      · cases hStep
    · cases hStep

/-- Charging what may be charged and booking what is owed never crosses the earlier of the cancellation's
date and the last second billed. -/
private theorem increment_within_the_boundary {s : SystemState} {m : MachineId} {mr : MachineRecord}
    {d dt : Nat} (hr : Reach current s) (hm : s.db.machines m = some mr)
    (hd : (mr.dated s.env m).endsAt = some d)
    (hdt : dt ≤ (mr.dated s.env m).chargeable current (s.env.res mr.key)) :
    mr.mark + dt + (mr.dated s.env m).outageOwed current (s.env.res mr.key) ≤
      max mr.mark (min d ((s.env.res mr.key).startedAt + (s.env.res mr.key).billedSecs)) := by
  have hwf := reach_wf hr
  obtain ⟨h1, h2, h3⟩ := hwf.world.dated mr.key d
  have h4 := hwf.live.clipped m mr hm d
  have h5 := (hwf.live.row m mr hm).2.2.1
  have howed : (mr.dated s.env m).outageOwed current (s.env.res mr.key) =
      (s.env.res mr.key).unratedSecs - secsPast d false (s.env.res mr.key).spans -
        mr.absorbedSecs := by
    show (s.env.res mr.key).unratedSecs -
      (s.env.res mr.key).late current (mr.dated s.env m).endsAt false - mr.absorbedSecs = _
    rw [hd]; rfl
  replace hdt : dt ≤ min ((s.env.res mr.key).billedSecs - (s.env.res mr.key).unratedSecs -
        secsPast d true (s.env.res mr.key).spans - mr.meteredSecs)
      (mr.billableFrom + ((s.env.res mr.key).billedSecs -
        secsPast d true (s.env.res mr.key).spans - secsPast d false (s.env.res mr.key).spans) -
        (mr.billableFrom + mr.meteredSecs + mr.absorbedSecs)) := by
    rw [chargeable_eq, hd] at hdt; exact hdt
  rw [howed]
  unfold Clipped at h4
  unfold MachineRecord.mark
  omega

/-- `LDG-38`: "the stop boundary is the earlier of its `effective_cancellation_date` and any gone
observation". Once the provider has answered a cancellation with a date, neither the meter nor the
gone-write takes the machine's mark past the earlier of that date and the last second the provider
billed. The mark counts every second closed, the ones charged and the ones booked as an outage, so no
outage makes room for a debit. It never moves back: one already past the date when the answer came stays
where it is. -/
@[req "LDG-38"]
theorem no_posting_past_the_cancellation_date {s s' : SystemState} {m : MachineId}
    {mr : MachineRecord} {d : Nat} {cmd : Command} {acked : Bool} (hr : Reach current s)
    (hm : s.db.machines m = some mr) (hd : (mr.dated s.env m).endsAt = some d)
    (hcmd : cmd = .recordGone m ∨ ∃ dt, cmd = .meterMachine m dt)
    (hStep : Step current s (.exec cmd acked) s') :
    ∃ mr', s'.db.machines m = some mr' ∧ mr.mark ≤ mr'.mark ∧
      mr'.mark ≤ max mr.mark
        (min d ((s.env.res mr.key).startedAt + (s.env.res mr.key).billedSecs)) := by
  obtain ⟨mr', dt, k1, k2, k3, k4, k5, _⟩ := increment_moves_the_mark hm hcmd hStep
  have h := increment_within_the_boundary hr hm hd k2
  refine ⟨mr', k1, ?_, ?_⟩ <;> unfold MachineRecord.mark at h ⊢ <;> omega

/-- `LDG-38`: "an increment whose end instant is at or before that mark MUST be discarded, not posted".
With the mark at or past the earlier of the cancellation's date and the last second billed, nothing is
chargeable and no outage is owed. A meter posting or a gone-write then leaves every book as it was and
the mark where it stands, whatever priced seconds before the date were never posted. -/
@[req "LDG-38"]
theorem closed_boundary_discards_the_increment {s s' : SystemState} {m : MachineId}
    {mr : MachineRecord} {d : Nat} {cmd : Command} {acked : Bool} (hr : Reach current s)
    (hm : s.db.machines m = some mr) (hd : (mr.dated s.env m).endsAt = some d)
    (hclosed : min d ((s.env.res mr.key).startedAt + (s.env.res mr.key).billedSecs) ≤ mr.mark)
    (hcmd : cmd = .recordGone m ∨ ∃ dt, cmd = .meterMachine m dt)
    (hStep : Step current s (.exec cmd acked) s') :
    (mr.dated s.env m).chargeable current (s.env.res mr.key) = 0 ∧
    (mr.dated s.env m).outageOwed current (s.env.res mr.key) = 0 ∧
    s'.db.books = s.db.books ∧
    ∃ mr', s'.db.machines m = some mr' ∧ mr'.mark = mr.mark ∧ mr'.meteredSecs = mr.meteredSecs := by
  have h := increment_within_the_boundary hr hm hd (Nat.le_refl _)
  obtain ⟨mr', dt, k1, k2, k3, k4, k5, k6⟩ := increment_moves_the_mark hm hcmd hStep
  refine ⟨by omega, by omega, k6 (by omega) (by omega), mr', k1, ?_, by omega⟩
  unfold MachineRecord.mark at h hclosed ⊢
  omega

/-- `LDG-38`: what the provider bills past the cancellation's date is the operator's exposure alone. Time
passing from then on, with a rate or without one, adds nothing to what the meter or the gone-write may
charge the customer. -/
@[req "LDG-38"]
theorem time_past_the_cancellation_date_is_never_chargeable {s s' : SystemState} {m : MachineId}
    {mr : MachineRecord} {d dt : Nat} {priced : List CurrencyId} (hr : Reach current s)
    (hd : (mr.dated s.env m).endsAt = some d) (hpast : d ≤ s.env.now)
    (hStep : Step current s (.elapse dt priced) s') :
    (mr.dated s.env m).chargeable current (s'.env.res mr.key) =
      (mr.dated s.env m).chargeable current (s.env.res mr.key) ∧
    (mr.dated s.env m).outageOwed current (s'.env.res mr.key) =
      (mr.dated s.env m).outageOwed current (s.env.res mr.key) := by
  have hw := (reach_wf hr).world
  obtain ⟨h1, h2, h3⟩ := hw.dated mr.key d
  cases hStep
  dsimp only
  rw [res_elapse]
  by_cases hb : (s.env.res mr.key).status = .billing
  · have hclock := hw.clock mr.key hb
    rw [chargeable_eq, chargeable_eq]
    by_cases hp : (s.env.res mr.key).currency ∈ priced <;>
      simp only [MachineRecord.outageOwed, Resource.late, current, ite_true,
        Resource.elapse, hb, hp, hd, secsPast, decide_true, decide_false, Bool.false_eq_true,
        Bool.true_eq_false, ite_false] <;>
      exact ⟨by omega, by omega⟩
  · simp [Resource.elapse, hb]

private theorem heardDate_map {e e' : Env} {f : CancelCall → CancelCall}
    (hc : e'.calls = e.calls.map f)
    (hf : ∀ c, (f c).machine = c.machine ∧
      ((f c).known = c.known ∨ (c.known = .waiting ∧ ∃ t, (f c).known = .lost t)))
    (m : MachineId) : e'.heardDate m = e.heardDate m := by
  unfold Env.heardDate
  rw [hc, List.findSome?_map]
  congr 1
  funext c
  obtain ⟨h1, h2⟩ := hf c
  simp only [Function.comp, h1]
  rcases h2 with h2 | ⟨h2, t, h3⟩
  · rw [h2]
  · rw [h2, h3]

private theorem expire_known (now v : Nat) (c : CancelCall) :
    (c.expire now v).machine = c.machine ∧ (c.expire now v).known = c.known := by
  unfold CancelCall.expire
  split
  · split <;> exact ⟨rfl, rfl⟩
  · exact ⟨rfl, rfl⟩

private theorem lose_known (now v : Nat) (c : CancelCall) :
    (c.lose now v).machine = c.machine ∧ ((c.lose now v).known = c.known ∨
      (c.known = .waiting ∧ ∃ t, (c.lose now v).known = .lost t)) := by
  unfold CancelCall.lose
  split
  · rename_i h
    obtain ⟨h1, h2⟩ := expire_known now v { c with known := .lost now }
    exact ⟨h1, .inr ⟨h, now, h2⟩⟩
  · exact ⟨rfl, .inl rfl⟩

/-- `LDG-38`: the boundary "MUST be re-read inside the same" commit that charges, and a failover cannot
take it away. The provider's answer is recorded outside the store, so a promoted store that lost the
commit with the date reads the same date again. -/
@[req "LDG-38"]
theorem a_heard_date_survives_a_failover {s s' : SystemState} {req : Establishment}
    {outageSecs : Nat} {replica : WalHistory.Replica} {acked : Bool}
    (hStep : Step current s (.crashAndFailover req outageSecs replica acked) s') (m : MachineId) :
    s'.env.heardDate m = s.env.heardDate m := by
  have ho : (outageEnv s.env outageSecs).heardDate m = s.env.heardDate m :=
    (heardDate_map (e := s.env.elapse outageSecs true [])
      (f := CancelCall.lose (s.env.now + outageSecs) s.env.visibilitySecs) rfl
      (lose_known _ _) m).trans
    (heardDate_map (f := CancelCall.expire (s.env.now + outageSecs) s.env.visibilitySecs) rfl
      (fun c => ⟨(expire_known _ _ c).1, .inl (expire_known _ _ c).2⟩) m)
  unfold Step at hStep
  simp only [step?, stepFailover] at hStep
  split at hStep
  · split at hStep
    · split at hStep <;> cases hStep <;> exact ho
    · cases hStep
  · split at hStep
    · cases hStep; exact ho
    · cases hStep

/-- `LDG-38`: no machine's funding goes back while any priced second of it may still be posted. The
commitment its row spends is released only once it is gone with its last increment posted. -/
@[req "LDG-38"]
theorem no_release_with_unposted_priced_time {s s' : SystemState} {m : MachineId}
    {mr : MachineRecord} {acked : Bool} (hm : s.db.machines m = some mr)
    (hStep : Step current s (.exec (.releaseCommitment mr.tenant m mr.fundedBy) acked) s') :
    mr.gone = true ∧ mr.chargeable current (s.env.res mr.key) = 0 := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdRelease] at hStep
  split at hStep
  · split at hStep
    · rename_i hrel
      have := hrel.2 mr hm rfl rfl
      exact ⟨this.1, this.2.1 rfl⟩
    · cases hStep
  · cases hStep

/-- `LDG-64`: the gone-write closes the machine's account of its outages. Whether or not its currency
has a rate, every no-rate second the provider billed is recorded as the operator's in that commit, up to
an accepted cancellation's date where there is one. -/
@[req "LDG-64"]
theorem machine_exit_closes_the_rate_outage {s s' : SystemState} {m : MachineId} {mr : MachineRecord}
    {acked : Bool} (hr : Reach current s) (hm : s.db.machines m = some mr)
    (hStep : Step current s (.exec (.recordGone m) acked) s') :
    s'.db.books.outageSecs mr.key = max (s.db.books.outageSecs mr.key)
      ((s.env.res mr.key).unratedSecs -
        (s.env.res mr.key).late current (mr.dated s.env m).endsAt false) ∧
    ((mr.dated s.env m).endsAt = none →
      s'.db.books.outageSecs mr.key = (s.env.res mr.key).unratedSecs) := by
  obtain ⟨_, _, _, _, _, _, _, _, _, h, hn⟩ :=
    machine_exit_posts_its_priced_increment hr hm rfl hStep
  exact ⟨h, fun h => (hn h).2⟩

/-- `LDG-64`: the provider having stopped the machine of an enrolled tenant is all the gone-write waits
for. No rate is asked of its currency, so a store whose rate never returns still books the outage. -/
@[req "LDG-64"]
theorem machine_exit_needs_no_rate {s : SystemState} {m : MachineId} {mr : MachineRecord}
    (hrun : s.running = true) (hm : s.db.machines m = some mr)
    (ht : s.db.tenants mr.tenant ≠ none) (hst : (s.env.res mr.key).status = .stopped)
    (acked : Bool) : ∃ s', Step current s (.exec (.recordGone m) acked) s' := by
  obtain ⟨t, ht⟩ := Option.ne_none_iff_exists'.mp ht
  have hb : ∀ x, ∃ b, bookDebit current s.db.books ((mr.dated s.env m).usage m) x = some b :=
    fun x => by
      unfold bookDebit
      rw [show assocGet s.db.books.tenantList ((mr.dated s.env m).usage m).tenant = some t from ht]
      dsimp only
      split <;> exact ⟨_, rfl⟩
  have hb : ∀ dt, ∃ b, bookIncrement current s.db.books m (mr.dated s.env m) dt = some b :=
    fun dt => by
      unfold bookIncrement
      split
      · exact ⟨_, rfl⟩
      · exact hb _
  obtain ⟨b, hb⟩ := hb ((mr.dated s.env m).chargeable current (s.env.res mr.key))
  simp only [Step, step?, hrun, if_true, applyCommand, cmdGone, hm, Option.map_some]
  rw [if_pos (show (s.env.res (mr.dated s.env m).key).status = .stopped from hst),
    if_pos (show current.exitPostsIncrement = true from rfl),
    show (s.env.res (mr.dated s.env m).key) = s.env.res mr.key from rfl, hb]
  exact ⟨_, rfl⟩

/-- `LDG-64`, in every reachable state, failovers included: a machine recorded gone has no no-rate
second before its stop boundary left unrecorded, and none at all where no cancellation has a date. -/
@[req "LDG-64"]
theorem gone_machine_has_no_open_outage {s : SystemState} {m : MachineId} {mr : MachineRecord}
    (hr : Reach current s) (hm : s.db.machines m = some mr) (hg : mr.gone = true) :
    mr.outageOwed current (s.env.res mr.key) = 0 ∧
    (mr.endsAt = none → s.db.books.outageSecs mr.key = (s.env.res mr.key).unratedSecs) := by
  have hl := (reach_wf hr).live
  obtain ⟨_, h1, h2⟩ := hl.split m mr hm
  have h3 := (hl.gone m mr hm hg).2.1
  refine ⟨?_, fun hn => ?_⟩
  · show (s.env.res mr.key).unratedSecs - (s.env.res mr.key).late current mr.endsAt false -
      mr.absorbedSecs = 0
    omega
  · rw [hn, show (s.env.res mr.key).late current none false = 0 from rfl] at h3
    omega

/-- `LDG-64` for an outage that ends in the machine's exit and not in a returning rate, with no
cancellation date before it. Let `dt` seconds pass with no rate, let the provider stop the machine, and
record it gone: every one of those steps is admitted, the whole outage is on record as the operator's,
and the exit's posting covers just the seconds that were chargeable before the outage began. Where there
were none, it posts nothing. -/
@[req "LDG-64"]
theorem outage_ending_in_exit_is_recorded_in_full {s : SystemState} {m : MachineId}
    {mr : MachineRecord} {dt : Nat} {priced : List CurrencyId} (hr : Reach current s)
    (hrun : s.running = true) (hm : s.db.machines m = some mr)
    (ht : s.db.tenants mr.tenant ≠ none) (hdate : (mr.dated s.env m).endsAt = none)
    (hlive : (s.env.res mr.key).status = .billing) (hout : mr.currency ∉ priced) (acked : Bool) :
    ∃ s₁ s₂ s₃, Step current s (.elapse dt priced) s₁ ∧ Step current s₁ (.providerStop mr.key) s₂ ∧
      Step current s₂ (.exec (.recordGone m) acked) s₃ ∧ mr.currency ∉ s₂.env.rated ∧
      s₃.db.books.outageSecs mr.key = (s.env.res mr.key).unratedSecs + dt ∧
      ((mr.chargeable current (s.env.res mr.key) = 0 ∧
          s₃.db.books.postings = s.db.books.postings) ∨
        (mr.chargeable current (s.env.res mr.key) ≠ 0 ∧ ∃ customer paired, s₃.db.books.postings =
          ⟨mr.usage m, Meter.postedDebit (mr.providerRate *
            (mr.chargeable current (s.env.res mr.key) : Rat)) mr.roundingCredit, customer, paired⟩ ::
            s.db.books.postings)) := by
  have hcur := ((reach_wf hr).live.row m mr hm).2.2.2
  have hb : ((s.env.elapse dt false priced).res mr.key).status = .billing := by
    rw [res_elapse, elapse_status]; exact hlive
  have hs1 : Step current s (.elapse dt priced)
      { s with env := s.env.elapse dt false priced, lastDispatches := [] } := rfl
  have hs2 : Step current { s with env := s.env.elapse dt false priced, lastDispatches := [] }
      (.providerStop mr.key) { s with
        env := (s.env.elapse dt false priced).stopAt mr.key, lastDispatches := [] } := by
    simp only [Step, step?]; exact if_pos hb
  have hres : ((s.env.elapse dt false priced).stopAt mr.key).res mr.key =
      { (s.env.res mr.key).elapse dt false priced with status := .stopped } := by
    rw [stopAt_res, if_pos ⟨rfl, hb⟩, res_elapse]
  obtain ⟨hnone, hheard⟩ := Option.or_eq_none_iff.mp
    (show mr.endsAt.or (s.env.heardDate m) = none from hdate)
  have hheard' : ((s.env.elapse dt false priced).stopAt mr.key).heardDate m = none := by
    obtain ⟨l, hl⟩ := stopAt_rest (s.env.elapse dt false priced) mr.key
    rw [hl]
    exact (heardDate_map (e := s.env) (f := CancelCall.expire (s.env.now + dt) s.env.visibilitySecs)
      rfl (fun c => ⟨(expire_known _ _ c).1, .inl (expire_known _ _ c).2⟩) m).trans hheard
  have hrow : mr.dated ((s.env.elapse dt false priced).stopAt mr.key) m = mr := by
    unfold MachineRecord.dated
    rw [hheard', hnone]
    show ({ mr with endsAt := none } : MachineRecord) = mr
    rw [← hnone]
  obtain ⟨s₃, hs3⟩ := machine_exit_needs_no_rate (s := { s with
    env := (s.env.elapse dt false priced).stopAt mr.key, lastDispatches := [] }) hrun hm ht
    (by rw [hres]) acked
  have hdt : (s.env.res mr.key).elapse dt false priced = { s.env.res mr.key with
      billedSecs := (s.env.res mr.key).billedSecs + dt
      unratedSecs := (s.env.res mr.key).unratedSecs + dt
      spans := ((s.env.res mr.key).elapse dt false priced).spans
      outageUnmetered := ((s.env.res mr.key).elapse dt false priced).outageUnmetered
      runUnmetered := ((s.env.res mr.key).elapse dt false priced).runUnmetered } := by
    simp [Resource.elapse, hlive, ← hcur, hout]
  have hch : mr.chargeable current { (s.env.res mr.key).elapse dt false priced with
      status := .stopped } = mr.chargeable current (s.env.res mr.key) := by
    have := ((reach_wf hr).live.split m mr hm).2.1
    rw [hdt, chargeable_eq, chargeable_eq]
    simp only [Resource.late, current, ite_true, hnone]
    omega
  obtain ⟨_, _, _, _, _, _, _, _, h2, _, h1⟩ :=
    machine_exit_posts_its_priced_increment (dt := mr.chargeable current (s.env.res mr.key))
      ((hr.step hs1).step hs2) hm (by dsimp only; rw [hrow, hres, hch]) hs3
  refine ⟨_, _, s₃, hs1, hs2, hs3, ?_, ?_, ?_⟩
  · obtain ⟨l, hl⟩ := stopAt_rest (s.env.elapse dt false priced) mr.key
    dsimp only
    rw [hl]; exact hout
  · rw [(h1 (by dsimp only; rw [hrow]; exact hnone)).2]
    dsimp only
    rw [hres, hdt]
  · exact h2.imp (fun h => ⟨h.1, h.2.1⟩) id

/-- `LDG-64`: "Deferred satoshi debits at a later rate MUST NOT be posted". Take any outage of
`outageSecs` seconds, then `dt` seconds with whatever rates there are: a meter posting made then
charges for at most what could be charged before the outage plus `dt`. None of the outage is ever
debited, however long it was and whenever the rate returned. -/
@[req "LDG-64"]
theorem rate_outage_is_never_debited_later {s s₁ s₂ s₃ : SystemState} {m : MachineId}
    {mr : MachineRecord} {outageSecs dt charged : Nat} {priced priced' : List CurrencyId}
    {acked : Bool} (hr : Reach current s) (hm : s.db.machines m = some mr)
    (hout : mr.currency ∉ priced)
    (hOutage : Step current s (.elapse outageSecs priced) s₁)
    (hReturn : Step current s₁ (.elapse dt priced') s₂)
    (hMeter : Step current s₂ (.exec (.meterMachine m charged) acked) s₃) :
    charged ≤ mr.chargeable current (s.env.res mr.key) + dt := by
  have h1 := (outage_time_is_not_chargeable hr hm hout hOutage).1
  obtain ⟨mr₂, _, hm₂, _, hle, _⟩ :=
    meter_charges_rated_time_alone ((hr.step hOutage).step hReturn) hMeter
  have hdb : s₂.db = s.db := by cases hReturn; cases hOutage; rfl
  rw [hdb, hm] at hm₂; cases hm₂
  have h2 : (s₂.env.res mr.key) = (s₁.env.res mr.key).elapse dt false priced' := by
    cases hReturn; exact res_elapse _ _ _ _ _
  have h3 := late_dated mr s₂.env m (s₂.env.res mr.key)
  have h4 : ∀ rated, (s₁.env.res mr.key).late current mr.endsAt rated ≤
      (s₂.env.res mr.key).late current mr.endsAt rated := by
    intro rated
    rw [h2]
    unfold Resource.elapse
    split
    · cases mr.endsAt with
      | none => exact Nat.le_refl _
      | some d => exact Nat.le_add_left _ _
    · exact Nat.le_refl _
  have h6 : (s₂.env.res mr.key).billedSecs ≤ (s₁.env.res mr.key).billedSecs + dt := by
    rw [h2]
    unfold Resource.elapse
    split
    · exact Nat.le_refl _
    · exact Nat.le_add_right _ _
  have h5 : (s₂.env.res mr.key).billedSecs - (s₂.env.res mr.key).unratedSecs ≤
      (s₁.env.res mr.key).billedSecs - (s₁.env.res mr.key).unratedSecs + dt := by
    rw [h2]
    unfold Resource.elapse
    split
    · dsimp only; split <;> omega
    · omega
  have h7 := Nat.le_trans hle (chargeable_anti (h3 true) (h3 false))
  have h8 := h4 true
  have h9 := h4 false
  rw [← h1]
  rw [chargeable_eq] at h7 ⊢
  omega

/-! ## Nothing bills unseen -/

private theorem floor_natDiv (a b : Nat) : ((((a : Int) : Rat) / (b : Rat)).floor).toNat = a / b := by
  have h : ((a : Int) : Rat) / (b : Rat) = Rat.divInt (a : Int) (b : Int) := by
    rw [Rat.divInt_eq_div]; rfl
  have hf : (Rat.divInt (a : Int) (b : Int)).floor = (a : Int) / (b : Int) := by
    rcases Nat.eq_zero_or_pos b with rfl | hb
    · simp [Rat.floor_def]
    · have hb' : (0 : Rat) < ((b : Int) : Rat) := Rat.intCast_pos.mpr (by omega)
      have hle : (a : Int) / (b : Int) * (b : Int) ≤ (a : Int) :=
        Int.ediv_mul_le _ (by omega)
      have hlt : (a : Int) < ((a : Int) / (b : Int) + 1) * (b : Int) :=
        Int.lt_ediv_add_one_mul_self _ (by omega)
      have h1 : (a : Int) / (b : Int) ≤ (Rat.divInt (a : Int) (b : Int)).floor := by
        rw [Rat.le_floor_iff, Rat.divInt_eq_div, ← Rat.not_lt, Rat.div_lt_iff hb', Rat.not_lt,
          ← Rat.intCast_mul, Rat.intCast_le_intCast]
        exact hle
      have h2 : (Rat.divInt (a : Int) (b : Int)).floor < (a : Int) / (b : Int) + 1 := by
        rw [Rat.floor_lt_iff, Rat.divInt_eq_div, Rat.div_lt_iff hb', ← Rat.intCast_mul,
          Rat.intCast_lt_intCast]
        exact hlt
      omega
  rw [h, hf]
  exact Int.toNat_natCast (a / b)

/-- `LDG-33`: at a whole rate the date every writer stores, and the cancellation worker compares
with the clock, is `Provisiond.Runway.runwayUntil` at the derivation's own instant and the meter's
mark, with nothing protected, under any parameters whose derivation starts at the mark. The clock and the
mark are separate arguments on both sides: a mark behind the clock never stands in for it. -/
@[req "LDG-33"]
theorem runway_until_is_the_ldg33_derivation {p : Runway.Params} (hp : p.startAtMark = true)
    {mr : MachineRecord} {rate : Nat} (now reserved : Nat) (h : mr.providerRate = (rate : Rat)) :
    mr.deriveRunway now (reserved : Int) =
      Runway.runwayUntil p now (some mr.mark) reserved 0 rate := by
  simp only [MachineRecord.deriveRunway, MachineRecord.secondsBought, h, floor_natDiv,
    Runway.runwayUntil, Runway.runwayStart, hp, ite_true, Option.getD_some,
    Runway.runwaySeconds, Runway.usableSats, Nat.sub_zero]

/-- `OPS-41`: the worker's comparison is `Provisiond.Runway.abortDate`, "strictly in the future", at
the instant it reads the clock. -/
@[req "OPS-41"]
theorem worker_abort_is_ops41 {p : Runway.Params} (hp : p.startAtMark = true)
    {mr : MachineRecord} {rate : Nat} (now reserved : Nat) (h : mr.providerRate = (rate : Rat)) :
    decide (now < mr.deriveRunway now (reserved : Int)) =
      Runway.abortDate p now (some mr.mark) reserved 0 rate := by
  rw [runway_until_is_the_ldg33_derivation hp now reserved h]; rfl

/-- What a date is worth in money: from the instant it was derived, or from the mark if that is
later, up to the date, every second is already reserved at the machine's rate. Seconds the meter had
not posted by then are not in it: they fall on the same commitment first, and the clamp leaves what
it cannot pay to the operator. -/
@[req "LDG-33"]
theorem derived_runway_is_paid_from_the_derivation_on {mr : MachineRecord} {now t : Nat} {usable : Int}
    (hpos : 0 < mr.providerRate) (h0 : 0 ≤ usable) (ht : t ≤ mr.deriveRunway now usable) :
    mr.providerRate * ((t - max now mr.mark : Nat) : Rat) ≤ (usable : Rat) := by
  have h0 := rat_intCast_nonneg h0
  simp only [MachineRecord.deriveRunway, MachineRecord.secondsBought] at ht
  generalize hq : (usable : Rat) / mr.providerRate = q at ht
  have hle : t - max now mr.mark ≤ q.floor.toNat := by omega
  have hmul : mr.providerRate * q = (usable : Rat) := by
    rw [← hq, Rat.mul_comm, Rat.div_mul_cancel (by grind)]
  have hq0 : 0 ≤ q := by
    apply Classical.byContradiction
    intro hn
    have := Rat.mul_pos hpos (show 0 < -q by grind)
    grind
  have hfl : ((q.floor.toNat : Nat) : Rat) ≤ q := by
    have h1 : (0 : Int) ≤ q.floor := Rat.le_floor_iff.mpr (by simpa using hq0)
    rw [rat_natCast_eq_intCast, Int.toNat_of_nonneg h1]
    exact Rat.floor_le q
  have := rat_mul_le_mul_of_nonneg_left (Rat.le_of_lt hpos) (Rat.le_trans (rat_natCast_mono hle) hfl)
  rwa [hmul] at this

/-- `LDG-16`: runway is a date. Once the stored one is reached, the resource is not covered,
whatever amount is still written in its commitment, and with no episode open the sweep takes it. A
machine no open commitment funds is in the same place: its date is never ahead of the clock,
whoever's commitment is open under its id. -/
@[req "LDG-16"]
theorem expired_or_unrelated_runway_is_due_for_the_sweep {s : SystemState} {m : MachineId}
    {mr : MachineRecord} (hr : Reach current s) (hm : s.db.machines m = some mr)
    (hLive : (s.env.res mr.key).status = .billing)
    (hc : mr.runwayUntil ≤ s.env.now ∨ ¬Funding s.db.books m mr)
    (he : openEpisodeOn s.db m = false) :
    ¬TrackedWithActiveRunway s mr.key ∧ SweepDue s mr.key := by
  have hl := (reach_wf hr).live
  have hg : mr.gone = false := by
    cases hg : mr.gone with
    | false => rfl
    | true => have := (hl.gone m mr hm hg).1; rw [hLive] at this; cases this
  have hd : mr.runwayUntil ≤ s.env.now := hc.elim id (fun hn =>
    Nat.le_of_not_lt (fun hlt => hn (hl.runway.backed m mr hm hg hlt)))
  refine ⟨?_, m, mr, hm, rfl, hg, hd, he⟩
  rintro ⟨m', mr', hm', hk, hf⟩
  obtain rfl := hl.uniqueKey m' m mr' mr hm' hm hk
  rw [hm] at hm'; cases hm'
  have := hf.2; omega

/-- Time alone ends runway. With no meter posting and nothing written to the store, the resource
stops being covered at the instant the stored date is reached. -/
@[req "LDG-16"]
theorem runway_expires_without_a_posting {s : SystemState} {m : MachineId} {mr : MachineRecord}
    {dt : Nat} {priced : List CurrencyId} (hr : Reach current s)
    (hm : s.db.machines m = some mr) (hLive : (s.env.res mr.key).status = .billing)
    (hdate : mr.runwayUntil ≤ s.env.now + dt) (he : openEpisodeOn s.db m = false) :
    ∃ s', Step current s (.elapse dt priced) s' ∧ s'.db = s.db ∧
      ¬TrackedWithActiveRunway s' mr.key ∧ SweepDue s' mr.key := by
  have hstep : Step current s (.elapse dt priced)
      { s with env := s.env.elapse dt false priced, lastDispatches := [] } := rfl
  refine ⟨_, hstep, rfl, expired_or_unrelated_runway_is_due_for_the_sweep (hr.step hstep) hm ?_
    (.inl hdate) he⟩
  dsimp only; rw [res_elapse, elapse_status]; exact hLive

/-- `OPS-48`: whatever the provider bills has a row with runway left on the clock, an open episode, an
unresolved create or report, or is what the exhaustion sweep selects next; failing all of those a
recovery incident's alarm is up. A halted account is not accepted as cover. -/
@[req "OPS-48"]
theorem no_silent_zombie_billing {s : SystemState} {key : ResourceKey} (hr : Reach current s)
    (hLive : (s.env.res key).status = .billing) :
    TrackedWithActiveRunway s key ∨ HasOpenEpisodeOrReconciliation s.db key ∨
    SweepDue s key ∨ IncidentAlarmActive s.db := by
  have hwf := reach_wf hr
  rcases hwf.covered key hLive with (⟨m, mr, hm, hk⟩ | h | h) | h
  · by_cases hf : Funded s.env.now s.db.books m mr
    · exact .inl ⟨m, mr, hm, hk, hf⟩
    · cases he : openEpisodeOn s.db m with
      | true => exact .inr (.inl (.inl ⟨m, mr, hm, hk, he⟩))
      | false =>
        have hg : mr.gone = false := by
          cases hg : mr.gone with
          | false => rfl
          | true =>
            have := (hwf.live.gone m mr hm hg).1
            rw [hk, hLive] at this
            cases this
        refine .inr (.inr (.inl ⟨m, mr, hm, hk, hg, Nat.le_of_not_lt (fun hlt => hf ?_), he⟩))
        exact ⟨hwf.live.runway.backed m mr hm hg hlt, hlt⟩
  · exact .inr (.inl (.inr (.inl h)))
  · exact .inr (.inl (.inr (.inr h)))
  · exact .inr (.inr (.inr h))

private theorem openEpisode_set {db db' : Db} {m : MachineId} {eid : EpisodeId}
    (h : db'.episodeList = assocSet db.episodeList eid ⟨m, .attempting, 0, none⟩) :
    openEpisodeOn db' m = true := by
  simp only [openEpisodeOn, h, List.any_eq_true]
  exact ⟨_, assocGet_mem (assocGet_set_self _ _ _), by simp [Tables.Episode.isOpen]⟩

/-- Some episode id is always unused. -/
theorem fresh_episode_id (l : List (EpisodeId × EpisodeRecord)) :
    ∃ eid, assocGet l eid = none := by
  have hb : ∃ n, ∀ p ∈ l, p.1.n < n := by
    induction l with
    | nil => exact ⟨0, fun _ h => by cases h⟩
    | cons p ps ih =>
      obtain ⟨n, hn⟩ := ih
      refine ⟨max n (p.1.n + 1), fun q hq => ?_⟩
      rcases List.mem_cons.mp hq with rfl | hq
      · omega
      · have := hn q hq; omega
  obtain ⟨n, hn⟩ := hb
  refine ⟨⟨n⟩, ?_⟩
  cases h : assocGet l ⟨n⟩ with
  | none => rfl
  | some v => exact absurd (hn _ (assocGet_mem h)) (Nat.lt_irrefl n)

/-- `SweepDue` is acted on: outside an incident, and while the machine's currency has a rate, the
sweep is admitted on that machine under any unused id, and it leaves an open episode. This is
`OPS-48`'s "a later sweep may open a fresh episode". -/
@[req "OPS-48"]
theorem sweep_opens_an_episode {s : SystemState} {key : ResourceKey} (hr : Reach current s)
    (hDue : SweepDue s key) (hNoAlarm : ¬IncidentAlarmActive s.db)
    (hRate : ∀ m mr, s.db.machines m = some mr → mr.key = key → mr.currency ∈ s.env.rated) :
    ∃ m eid, assocGet s.db.episodeList eid = none ∧ ∀ acked, ∃ s',
      Step current s (.exec (.sweepExhausted m eid) acked) s' ∧
      HasOpenEpisodeOrReconciliation s'.db key := by
  obtain ⟨m, mr, hm, hk, hg, hf, he⟩ := hDue
  obtain ⟨eid, hfresh⟩ := fresh_episode_id s.db.episodeList
  refine ⟨m, eid, hfresh, fun acked => ?_⟩
  have hrun : s.running = true := by
    cases h : s.running with
    | true => rfl
    | false => exact absurd ((reach_wf hr).heldStopped h) hNoAlarm
  have hfro : sweepFrozen s = false := by
    unfold sweepFrozen
    cases hi : s.db.incident with
    | none => rfl
    | some inc =>
      cases hc : inc.closedAt with
      | none => exact absurd ⟨inc, hi, hc⟩ hNoAlarm
      | some _ => simp [hc]
  have hfb : datePassed current s.env.now s.db.books m mr = true := by simp [datePassed, current, hf]
  have hcur := hRate m mr hm hk
  refine ⟨commit s { env := s.env, db := { s.db with
    episodeList := assocSet s.db.episodeList eid ⟨m, .attempting, 0, none⟩ } } acked, by
    simp only [Step, step?, hrun, ite_true, applyCommand, cmdSweep, hm, hfresh, hg, hfb, hcur, he,
      hfro, and_self, Option.map_some], ?_⟩
  simp only [db_commit]
  exact .inl ⟨m, mr, hm, hk, openEpisode_set rfl⟩

/-- `OPS-48`'s abandoned row on a resource that may still be billing. Once the visibility window has
passed since this attempt's cancellation was lost, it can no longer act, and the close is admitted: from
the unsettled call, or from the record of a settled one where a failover lost the settlement. It is
permanent, the fence its episode holds is cleared with it, and the resource is still not silent
afterwards. -/
@[req "OPS-48"]
theorem abandoned_close_is_admitted_and_not_silent {s : SystemState} {eid : EpisodeId}
    {ep : EpisodeRecord} {mr : MachineRecord} (hr : Reach current s) (hrun : s.running = true)
    (hep : assocGet s.db.episodeList eid = some ep) (hst : ep.state = .uncertain)
    (hm : s.db.machines ep.machine = some mr)
    {c : CancelCall} (hcall : (s.env.callFor eid = some c ∧ c.attempt = ep.attempt) ∨
      (s.env.callFor eid = none ∧ s.env.settledFor eid ep.attempt = some c))
    (hlost : c.overdue s.env.now s.env.visibilitySecs = true)
    (acked dated : Bool) :
    ∃ s', Step current s (.exec (.episodeEvent eid (.resolved .abandoned dated)) acked) s' ∧
      assocGet s'.db.episodeList eid = some { ep with state := .closed .abandoned } ∧
      s'.db.machines ep.machine =
        some { mr.dated s.env ep.machine with
          fencedBy := if mr.fencedBy = some eid then none else mr.fencedBy } ∧
      ((s'.env.res mr.key).status = .billing →
        TrackedWithActiveRunway s' mr.key ∨ HasOpenEpisodeOrReconciliation s'.db mr.key ∨
        SweepDue s' mr.key ∨ IncidentAlarmActive s'.db) := by
  have hadm : outcomeAdmits s eid ep.attempt (.resolved .abandoned dated) = true := by
    unfold outcomeAdmits
    rcases hcall with ⟨h1, h2⟩ | ⟨h1, h2⟩
    · simp [h1, h2, CancelCall.admits, hlost]
    · simp [h1, h2, CancelCall.admits, hlost]
  have hstep : Step current s (.exec (.episodeEvent eid (.resolved .abandoned dated)) acked)
      (commit s { env := s.env.settleCall eid (.resolved .abandoned dated), db := { s.db with
        episodeList := assocSet s.db.episodeList eid { ep with state := .closed .abandoned }
        machineList := assocSet s.db.machineList ep.machine
          { mr.dated s.env ep.machine with
            fencedBy := if mr.fencedBy = some eid then none else mr.fencedBy } } } acked) := by
    simp [Step, step?, hrun, applyCommand, cmdEpisode, hep, hm, hst, saysGone, Tables.episodeStep,
      Tables.close, hadm, MachineRecord.dated]
  refine ⟨_, hstep, ?_, ?_, fun hb => no_silent_zombie_billing (hr.step hstep) hb⟩
  · simp only [db_commit, assocGet_set_self]
  · simp only [db_commit, Db.machines, assocGet_set_self]

/-! ## The operator's exposure -/

/-- The operator's whole exposure on a resource is the provider charge nothing in the store accounts
for, plus what the operator absorbed in satoshis, plus the provider's charge for recorded rate outages
(`LDG-64`). The absorbed parts are terms of their own: a clamp, a late fee or an outage can never make
the exposure look smaller. -/
@[req "LDG-66"]
theorem operator_exposure_is_unbilled_plus_absorbed (s : SystemState) (key : ResourceKey) :
    operatorExposure s key = unbilledProviderCost s key + (s.db.books.absorbedOn key : Rat) +
      rateOutageCost s key := by
  have h : ((s.db.books.usageComputed key + s.db.books.feeComputed key : Int) : Rat) =
      ((s.db.books.customerDebited key + s.db.books.absorbedOn key : Int) : Rat) :=
    congrArg _ (sumPostings_split s.db.books.postings key)
  rw [Rat.intCast_add, Rat.intCast_add] at h
  simp only [operatorExposure, unbilledProviderCost]
  grind

/-- `LDG-35`, for every provider resource and across any run of failovers. No row is assumed: a
resource whose create was lost with an unacknowledged commit is bounded by the same expression, and
its whole time since the order is in the two clocks. For whatever outage length `outageSecs`, metering
or recovery lag `lagSecs` and unposted fees `lateFees` the deployment kept to, unbilled provider cost
is at most the rate over both durations plus those fees plus one satoshi of rounding, and the
operator's whole exposure is at most that plus what it absorbed and the recorded rate outages.
The three are hypotheses about the world. No transition refuses to exceed them:
`elapsed_time_is_never_refused`. -/
@[req "LDG-35"]
theorem bounded_operator_exposure_under_crash_failover {s : SystemState} {key : ResourceKey}
    {outageSecs lagSecs lateFees : Nat} (hr : Reach current s)
    (hOutage : (s.env.res key).outageUnmetered ≤ outageSecs)
    (hLag : (s.env.res key).runUnmetered ≤ lagSecs)
    (hFees : (s.env.res key).feesUnposted ≤ lateFees) :
    unbilledProviderCost s key ≤
      (s.env.res key).rate * ((outageSecs + lagSecs : Nat) : Rat) + ((lateFees : Int) : Rat) + 1 ∧
    operatorExposure s key ≤
      (s.env.res key).rate * ((outageSecs + lagSecs : Nat) : Rat) + ((lateFees : Int) : Rat) + 1 +
        (s.db.books.absorbedOn key : Rat) + rateOutageCost s key ∧
    0 ≤ s.db.books.absorbedOn key := by
  have hwf := reach_wf hr
  have hl := hwf.live
  have hrate : 0 ≤ (s.env.res key).rate := by
    by_cases ha : (s.env.res key).status = .absent
    · rw [hwf.world.idle key ha]; decide
    · exact Rat.le_of_lt (hwf.world.rated key ha)
  have hfee : ((s.env.res key).feesCharged : Int) ≤ s.db.books.feeComputed key + (lateFees : Int) := by
    have := hl.fees key; omega
  have hfee := Rat.intCast_le_intCast.mpr hfee
  rw [Rat.intCast_add] at hfee
  have htime : (s.env.res key).rate * ((s.env.res key).billedSecs : Rat) ≤
      (s.env.res key).rate * ((outageSecs + lagSecs : Nat) : Rat) +
        (s.db.books.usageComputed key : Rat) + rateOutageCost s key + 1 := by
    by_cases hrow : ∃ m mr, s.db.machines m = some mr ∧ mr.key = key
    · obtain ⟨m, mr, hm, rfl⟩ := hrow
      obtain ⟨_, hc0, _, hbound⟩ := hl.meter m mr hm
      rw [(hl.row m mr hm).2.1] at hbound
      have hgap := hl.gap m mr hm
      have habs := (hl.split m mr hm).2.2
      have hle : (s.env.res mr.key).billedSecs ≤
          mr.meteredSecs + s.db.books.outageSecs mr.key + (outageSecs + lagSecs) := by omega
      have hcast := rat_natCast_mono hle
      rw [rat_natCast_add, rat_natCast_add] at hcast
      have hmul := rat_mul_le_mul_of_nonneg_left hrate hcast
      rw [Rat.mul_add, Rat.mul_add] at hmul
      simp only [rateOutageCost]
      grind
    · have hgap := hl.gapNoRow key (fun m mr hm hk => hrow ⟨m, mr, hm, hk⟩)
      have hle : (s.env.res key).billedSecs ≤ outageSecs + lagSecs := by omega
      have hmul := rat_mul_le_mul_of_nonneg_left hrate (rat_natCast_mono hle)
      have hu := rat_intCast_nonneg (usageComputed_nonneg hl.books key)
      have ho := rat_mul_le_mul_of_nonneg_left hrate (rat_natCast_nonneg (s.db.books.outageSecs key))
      rw [Rat.mul_zero] at ho
      simp only [rateOutageCost]
      grind
  have hub : unbilledProviderCost s key ≤
      (s.env.res key).rate * ((outageSecs + lagSecs : Nat) : Rat) + ((lateFees : Int) : Rat) + 1 := by
    simp only [unbilledProviderCost, Resource.charged]
    grind
  refine ⟨hub, ?_, sumPostings_nonneg (fun p hp => ?_)⟩
  · rw [operator_exposure_is_unbilled_plus_absorbed]; grind
  · have := hl.books.postingsWf p hp
    simp only [Posting.absorbed]; split <;> omega

/-- A resource with no row is exposed in full: everything the provider charged for it, time and fees,
is the operator's, it is positive as soon as a second has been billed, and it is not silent. An
unresolved create or a pass's report names it, or a recovery incident is still open and its pass has
yet to look. -/
@[req "OPS-48"]
theorem unrecorded_resource_is_exposed_in_full {s : SystemState} {key : ResourceKey}
    (hr : Reach current s) (hno : Unrecorded s.db key) :
    operatorExposure s key = (s.env.res key).charged ∧
    ((s.env.res key).status = .billing →
      (0 < (s.env.res key).billedSecs → 0 < operatorExposure s key) ∧
      (s.db.Awaits key ∨ key ∈ s.db.reports ∨ IncidentAlarmActive s.db)) := by
  have hwf := reach_wf hr
  have he : operatorExposure s key = (s.env.res key).charged := by
    have h0 : ((0 : Int) : Rat) = 0 := rfl
    rw [operatorExposure, hwf.live.unpaid key hno, h0]; grind
  refine ⟨he, fun hb => ⟨fun hsecs => ?_, ?_⟩⟩
  · have hrate := hwf.world.rated key (by rw [hb]; decide)
    have hs : (0 : Rat) < ((s.env.res key).billedSecs : Rat) := by
      have h1 := rat_natCast_mono (show 1 ≤ (s.env.res key).billedSecs from hsecs)
      have h2 : ((1 : Nat) : Rat) = 1 := rfl
      grind
    have hm := Rat.mul_pos hrate hs
    have hf := rat_intCast_nonneg (Int.natCast_nonneg (s.env.res key).feesCharged)
    rw [he, Resource.charged]; grind
  · rcases hwf.covered key hb with (⟨m, mr, hm, hk⟩ | h | h) | h
    · exact absurd hk (hno m mr hm)
    · exact .inl h
    · exact .inr (.inl h)
    · exact .inr (.inr h)

/-- Provider time passes under every guard setting, account status and store, and every billing
resource is charged for all of it. -/
@[req "LDG-35"]
theorem elapsed_time_is_never_refused (g : Guards) (s : SystemState) (dt : Nat)
    (priced : List CurrencyId) :
    ∃ s', Step g s (.elapse dt priced) s' ∧ ∀ key, (s.env.res key).status = .billing →
      (s'.env.res key).billedSecs = (s.env.res key).billedSecs + dt := by
  refine ⟨_, rfl, fun key hb => ?_⟩
  dsimp only
  rw [res_elapse]
  simp [Resource.elapse, hb]

/-! ## Failover -/

/-- `STO-54`: a caught-up standby is promoted whatever the outage's length, with the account's state
playing no part. The guard that keeps acknowledged commits never bounds time. -/
@[req "STO-54"]
theorem caught_up_failover_admits_any_outage {s : SystemState} {req : Establishment}
    (hr : Reach current s)
    (hfresh : ∀ inc ∈ s.db.incident.toList ++ s.db.pastIncidents, inc.incidentId ≠ req.incidentId)
    (hpred : (openIncident s.db).map (·.incidentId) = req.predecessor)
    (outageSecs : Nat) (hnow : req.restoreInstant = s.env.now + outageSecs) (acked : Bool) :
    ∃ s', Step current s
      (.crashAndFailover req outageSecs ⟨s.history, s.wal.length⟩ acked) s' := by
  have hwf := reach_wf hr
  have hnone : (retryCandidates current s.db).find?
      (fun inc => decide (inc.incidentId = req.incidentId)) = none := by
    rw [List.find?_eq_none]
    intro inc hi; simpa using hfresh inc (List.mem_append_left _ hi)
  have hpast : s.db.pastIncidents.all
      (fun inc => decide (inc.incidentId ≠ req.incidentId)) = true := by
    rw [List.all_eq_true]
    intro inc hi; simpa using hfresh inc (List.mem_append_right _ hi)
  have hlen : s.history.length = s.wal.length := by simp [SystemState.history]
  have hprem : PromotionPremise current s ⟨s.history, s.wal.length⟩ := by
    refine ⟨⟨by simp [hlen], by rw [← hlen]; simp⟩, fun _ ack ha hrec => ?_⟩
    exact ⟨hwf.acksRecord ack ha, (retains_live hwf.acksRecord).2 ack ha hrec⟩
  exact ⟨_, by
    simp only [Step, step?, stepFailover, hnone]
    exact if_pos ⟨⟨hprem, hpred⟩, hnow, hpast⟩⟩

/-- `STO-7`: after any failover or establishment retry, every acknowledged commit is in the
surviving history and leaves there exactly the store it left before. On a promotion the membership
is `Provisiond.WalHistory.acknowledged_in_designated_prefix`, applied to the promoted replica; the
unacknowledged tail may be lost. -/
@[req "STO-7"]
theorem sync_failover_preserves_acknowledged_commits {s s' : SystemState} {req : Establishment}
    {outageSecs : Nat} {replica : WalHistory.Replica} {acked : Bool} {ack : WalHistory.Ack}
    (hr : Reach current s)
    (hStep : Step current s (.crashAndFailover req outageSecs replica acked) s')
    (hmem : ack ∈ s.acks) (hAck : WalHistory.Acknowledged ack) :
    ack.commit ∈ s'.history ∧
    snapAt s'.base s'.wal (ack.index + 1) = snapAt s.base s.wal (ack.index + 1) := by
  have hwf := reach_wf hr
  have hidx := (retains_live hwf.acksRecord).2 ack hmem hAck
  unfold Step at hStep
  simp only [step?, stepFailover] at hStep
  split at hStep
  · split at hStep
    · simp only [current, ite_true, Option.some.injEq] at hStep
      subst hStep
      refine ⟨?_, snapAt_append (by omega)⟩
      simp only [SystemState.history, commit, List.map_append]
      exact List.mem_append_left _ (List.mem_of_getElem? (hwf.acksRecord ack hmem))
    · cases hStep
  · split at hStep
    · rename_i hc
      cases hStep
      obtain ⟨⟨⟨hprefix, hsync⟩, _⟩, _⟩ := hc
      have hrep : WalHistory.Replicated ack.commit replica :=
        WalHistory.acknowledged_in_designated_prefix hAck (hsync rfl ack hmem) hprefix
      have hlt := (hsync rfl ack hmem hAck).2
      constructor
      · simp only [SystemState.history, commit, truncate, List.map_append, List.map_take]
        refine List.mem_append_left _ ?_
        have hin : ack.commit ∈ replica.durable := hrep
        rw [hprefix.2] at hin
        simpa only [SystemState.history, List.map_take] using hin
      · simp only [commit, truncate]
        rw [snapAt_append (by simp only [List.length_take]; omega), snapAt_take (by omega)]
    · cases hStep

/-- The consequence for money: when the last commit was acknowledged, a failover leaves every
ledger, posting and meter position where it was. -/
@[req "STO-7"]
theorem sync_failover_preserves_metered_commits {s s' : SystemState} {req : Establishment}
    {outageSecs : Nat} {replica : WalHistory.Replica} {acked : Bool} {ack : WalHistory.Ack}
    (hr : Reach current s)
    (hStep : Step current s (.crashAndFailover req outageSecs replica acked) s')
    (hmem : ack ∈ s.acks) (hAck : WalHistory.Acknowledged ack)
    (hlast : ack.index + 1 = s.wal.length) :
    s'.db.books = s.db.books ∧ s'.db.machineList = s.db.machineList := by
  have hkeep := (sync_failover_preserves_acknowledged_commits hr hStep hmem hAck).2
  unfold Step at hStep
  simp only [step?, stepFailover] at hStep
  split at hStep
  · split at hStep
    · simp only [current, ite_true, Option.some.injEq] at hStep
      subst hStep
      rw [db_commit_running]; exact ⟨rfl, rfl⟩
    · cases hStep
  · split at hStep
    · rename_i hc
      cases hStep
      obtain ⟨⟨⟨hprefix, hsync⟩, _⟩, _⟩ := hc
      have hlt := (hsync rfl ack hmem hAck).2
      have hle : replica.reportedEnd ≤ s.wal.length := by
        simpa [SystemState.history] using hprefix.1
      have heq : replica.reportedEnd = s.wal.length := by omega
      rw [db_commit_running, heq]
      exact ⟨rfl, rfl⟩
    · cases hStep

/-- An acknowledged commit stays acknowledged through a failover. -/
private theorem ack_survives {s s' : SystemState} {req : Establishment} {outageSecs : Nat}
    {replica : WalHistory.Replica} {acked : Bool} {ack : WalHistory.Ack}
    (hStep : Step current s (.crashAndFailover req outageSecs replica acked) s')
    (hmem : ack ∈ s.acks) (hAck : WalHistory.Acknowledged ack) : ack ∈ s'.acks := by
  unfold Step at hStep
  simp only [step?, stepFailover] at hStep
  split at hStep
  · split at hStep
    · simp only [current, ite_true, Option.some.injEq] at hStep
      subst hStep
      exact List.mem_append_left _ hmem
    · cases hStep
  · split at hStep
    · rename_i hc
      cases hStep
      refine List.mem_append_left _ (List.mem_filter.mpr ⟨hmem, ?_⟩)
      simpa using (hc.1.1.2 rfl ack hmem hAck).2
    · cases hStep

/-- A row an acknowledged commit left is in every later store, for the same resource. -/
@[req "STO-7"]
theorem acknowledged_row_is_never_lost {s : SystemState} {ack : WalHistory.Ack} {m : MachineId}
    {mr : MachineRecord} (hr : Reach current s) (hmem : ack ∈ s.acks)
    (hAck : WalHistory.Acknowledged ack)
    (hrow : (snapAt s.base s.wal (ack.index + 1)).machines m = some mr) :
    ∃ mr', s.db.machines m = some mr' ∧ mr'.key = mr.key := by
  have hwf := reach_wf hr
  have := (retains_live hwf.acksRecord).2 ack hmem hAck
  exact (hwf.rows (ack.index + 1) s.wal.length (by omega) (Nat.le_refl _)).rows m mr hrow

/-- `STO-7` and `LDG-35` together: a machine whose provisioning commit was acknowledged still has its
row after any failover, at the rate the provider bills, so its exposure is the unmetered part only.
The rows a failover can lose are the unacknowledged ones, and
`unrecorded_resource_is_exposed_in_full` says what those cost. -/
@[req "STO-7"]
theorem acknowledged_machine_exposure_after_failover {s s' : SystemState} {req : Establishment}
    {down : Nat} {replica : WalHistory.Replica} {acked : Bool} {ack : WalHistory.Ack}
    {m : MachineId} {mr : MachineRecord} {outageSecs lagSecs lateFees : Nat} (hr : Reach current s)
    (hStep : Step current s (.crashAndFailover req down replica acked) s')
    (hmem : ack ∈ s.acks) (hAck : WalHistory.Acknowledged ack)
    (hrow : (snapAt s.base s.wal (ack.index + 1)).machines m = some mr)
    (hOutage : (s'.env.res mr.key).outageUnmetered ≤ outageSecs)
    (hLag : (s'.env.res mr.key).runUnmetered ≤ lagSecs)
    (hFees : (s'.env.res mr.key).feesUnposted ≤ lateFees) :
    ∃ mr', s'.db.machines m = some mr' ∧ mr'.key = mr.key ∧
      operatorExposure s' mr.key ≤
        mr'.providerRate * ((outageSecs + lagSecs : Nat) : Rat) + ((lateFees : Int) : Rat) + 1 +
          (s'.db.books.absorbedOn mr.key : Rat) + rateOutageCost s' mr.key := by
  have hr' := hr.step hStep
  obtain ⟨mr', hm', hk⟩ := acknowledged_row_is_never_lost hr' (ack_survives hStep hmem hAck) hAck
    ((sync_failover_preserves_acknowledged_commits hr hStep hmem hAck).2 ▸ hrow)
  refine ⟨mr', hm', hk, ?_⟩
  rw [((reach_wf hr').live.row m mr' hm').2.1, hk]
  exact (bounded_operator_exposure_under_crash_failover hr' hOutage hLag hFees).2.1

/-- `STO-56`: repeating establishment with the id the store holds, on any replica and after any
delay, leaves the whole store as it was: step marks, passes, grace and evidence included. -/
@[req "STO-56"]
theorem matching_establishment_changes_nothing {s s' : SystemState} {req : Establishment}
    {outageSecs : Nat} {replica : WalHistory.Replica} {acked : Bool} {inc : RecoveryIncident}
    (hi : s.db.incident = some inc) (hid : inc.incidentId = req.incidentId)
    (hStep : Step current s (.crashAndFailover req outageSecs replica acked) s') :
    s'.db = s.db ∧ inc.restoreInstant = req.restoreInstant ∧ inc.supersedes = req.predecessor := by
  unfold Step at hStep
  have hfind : (retryCandidates current s.db).find?
      (fun inc => decide (inc.incidentId = req.incidentId)) = some inc := by
    simp [retryCandidates, current, hi, hid]
  simp only [step?, stepFailover, hfind] at hStep
  split at hStep
  · rename_i hc
    simp only [current, ite_true, Option.some.injEq] at hStep
    subst hStep
    exact ⟨db_commit_running _ _ _ _, hc.2, hc.1⟩
  · cases hStep

/-- `STO-56`: a retry that names the latest incident with another restore instant or another
predecessor is refused. -/
@[req "STO-56"]
theorem mismatched_retry_is_refused {s s' : SystemState} {req : Establishment} {outageSecs : Nat}
    {replica : WalHistory.Replica} {acked : Bool} {inc : RecoveryIncident}
    (hi : s.db.incident = some inc) (hid : inc.incidentId = req.incidentId)
    (hne : inc.restoreInstant ≠ req.restoreInstant ∨ inc.supersedes ≠ req.predecessor) :
    ¬Step current s (.crashAndFailover req outageSecs replica acked) s' := fun hStep => by
  obtain ⟨_, h1, h2⟩ := matching_establishment_changes_nothing hi hid hStep
  exact hne.elim (· h1) (· h2)

/-- `STO-56`: a superseded incident's establishment cannot be replayed. Whatever instant and
predecessor it brings, and whether or not the newer incident was ever acknowledged, it is refused. -/
@[req "STO-56"]
theorem superseded_incident_retry_is_refused {s s' : SystemState} {req : Establishment}
    {outageSecs : Nat} {replica : WalHistory.Replica} {acked : Bool} {old : RecoveryIncident}
    (hold : old ∈ s.db.pastIncidents) (hid : old.incidentId = req.incidentId)
    (hcur : ∀ inc, s.db.incident = some inc → inc.incidentId ≠ req.incidentId) :
    ¬Step current s (.crashAndFailover req outageSecs replica acked) s' := by
  intro hStep
  unfold Step at hStep
  have hnone : (retryCandidates current s.db).find?
      (fun inc => decide (inc.incidentId = req.incidentId)) = none := by
    rw [List.find?_eq_none]
    intro inc hi
    simpa using hcur inc (by simpa [retryCandidates, current] using hi)
  simp only [step?, stepFailover, hnone] at hStep
  split at hStep
  · rename_i hc
    have := List.all_eq_true.mp hc.2.2 old hold
    simp [hid] at this
  · cases hStep

/-- `STO-56`: "No component starts between closing R and establishing the new record." Stopped
components start on one kind of step alone: an acknowledged establishment, first or repeated, of the
incident that is then the store's latest, naming its own restore instant and predecessor. -/
@[req "STO-56"]
theorem components_start_only_on_the_latest_incident {s s' : SystemState} {ev : Event}
    (hStep : Step current s ev s') (hstopped : s.running = false) (hrun : s'.running = true) :
    ∃ req outageSecs replica inc, ev = .crashAndFailover req outageSecs replica true ∧
      s'.db.incident = some inc ∧ inc.incidentId = req.incidentId ∧
      inc.restoreInstant = req.restoreInstant ∧ inc.supersedes = req.predecessor := by
  unfold Step at hStep
  cases ev with
  | exec cmd acked => simp [step?, hstopped] at hStep
  | elapse dt priced => cases hStep; rw [hstopped] at hrun; cases hrun
  | request acc => simp [step?, hstopped] at hStep
  | reply | createLands | lookup | lookupReply | dispatchCancellation | cancelAnswered | cancelLost
  | cancelActs | readCancellation | cancellationRead | providerStop =>
    simp only [step?, stepLand, stepLookup, stepLookupReply, stepCancel, stepCancelAnswered,
      stepCancelLost, stepCancelActs, stepReadCancel, stepCancelRead] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; exact absurd (hstopped.symm.trans hrun) (by decide))
  | processRestart => cases hStep; rw [hstopped] at hrun; cases hrun
  | crashAndFailover req outageSecs replica acked =>
    simp only [step?, stepFailover] at hStep
    split at hStep
    · rename_i held hf
      split at hStep
      · rename_i hc
        simp only [current, ite_true, Option.some.injEq] at hStep
        subst hStep
        simp only [hstopped, Bool.false_or] at hrun
        subst hrun
        have hin := List.mem_of_find?_eq_some hf
        have hid := List.find?_some hf
        refine ⟨req, outageSecs, replica, held, rfl, ?_, by simpa using hid, hc.2, hc.1⟩
        rw [db_commit_running]
        simpa [retryCandidates, current] using hin
      · cases hStep
    · split at hStep
      · cases hStep
        dsimp only at hrun
        subst hrun
        exact ⟨req, outageSecs, replica, _, rfl, by rw [db_commit_running]; rfl, rfl, rfl, rfl⟩
      · cases hStep

/-! ## The recovery close -/

theorem Attestation.qualifies_iff {s : SystemState} {inc : RecoveryIncident} {att : Attestation} :
    att.qualifies s inc = true ↔ att.Qualifies s inc := by
  simp only [Attestation.qualifies, Attestation.Qualifies, List.any_eq_true, List.mem_range]
  constructor
  · rintro ⟨i, hi, h⟩
    cases hw : s.wal[i]? with
    | none => simp [hw] at h
    | some p =>
      simp only [hw, Bool.and_eq_true, decide_eq_true_eq] at h
      exact ⟨i, hi, p.2, by rw [hw, ← h.1], h.2⟩
  · rintro ⟨i, hi, db, hw, hst⟩
    exact ⟨i, hi, by simp [hw, hst]⟩

theorem terminationEvidence_iff {s : SystemState} {inc : RecoveryIncident} {acc : AccountId} :
    terminationEvidence s inc acc = true ↔ TerminationEvidence s inc acc := by
  unfold terminationEvidence TerminationEvidence
  cases inc.terminatedAtEstablishment with
  | some accs => simp
  | none => simp [Attestation.qualifies_iff]

/-- `STO-56`, for an actual close. The step closes the one open incident it names, and on the live
store: step (3) is marked, the grace has ended, no parent waits, every configured account has its
second pass or is terminated on establishment evidence with nothing outstanding, and every currency
with a machine priced in it is discharged. -/
@[req "STO-56"]
theorem recovery_close_requires_valid_attestation {s s' : SystemState} {id : Nat} {acked : Bool}
    (hStep : Step current s (.exec (.closeIncident id) acked) s') :
    ∃ inc, s.db.incident = some inc ∧ inc.incidentId = id ∧ inc.closedAt = none ∧
      s'.db.incident = some { inc with closedAt := some s.env.now } ∧
      inc.stepsCompleted = 3 ∧ (∃ t, inc.graceEndsAt = some t ∧ t ≤ s.env.now) ∧
      s.db.waitingParents = [] ∧
      (∀ acc, (s.env.credentialOf acc).isSome = true →
        acc ∈ inc.secondPass ∨
        (s.db.status acc = .terminated ∧ TerminationEvidence s inc acc ∧
          ¬OutstandingWork s.db acc)) ∧
      (∀ m mr, s.db.machines m = some mr → CurrencyDischarged s inc mr.currency) := by
  unfold Step at hStep
  simp only [step?, applyCommand] at hStep
  split at hStep
  · cases hc : cmdClose current s id with
    | none => simp [hc] at hStep
    | some eff =>
      simp only [hc, Option.map_some, Option.some.injEq] at hStep
      subst hStep
      obtain ⟨inc, hi, ho, h1, h2, ⟨t, ht, hle⟩, h4, h5, h6, he⟩ := cmdClose_some hc
      subst he
      refine ⟨inc, hi, h1, ho, by rw [db_commit], h2, ⟨t, ht, hle⟩, h4, fun acc hacc => ?_,
        fun m mr hm => h6 (m, mr) (assocGet_mem hm)⟩
      cases hcr : s.env.credentialOf acc with
      | none => rw [hcr] at hacc; cases hacc
      | some cred =>
        simp only [current, ite_true, List.all_eq_true] at h5
        have hd := h5 (acc, cred) (assocGet_mem hcr)
        simp only [accountDischarged, Bool.not_true, Bool.false_or, Bool.or_eq_true,
          Bool.and_eq_true, decide_eq_true_eq, List.contains_iff_mem, Bool.not_eq_true',
          decide_eq_false_iff_not, terminationEvidence_iff] at hd
        exact hd.imp_right (fun h => ⟨h.1.1, h.1.2, h.2⟩)
  · cases hStep

/-- `STO-56` and `OPS-48` together: the step that closes an incident takes the alarm down, and
everything the provider still bills is covered without it. -/
@[req "STO-56"]
theorem no_silent_zombie_billing_after_recovery_close {s s' : SystemState} {id : Nat}
    {acked : Bool} {key : ResourceKey} (hr : Reach current s)
    (hStep : Step current s (.exec (.closeIncident id) acked) s')
    (hLive : (s'.env.res key).status = .billing) :
    ¬IncidentAlarmActive s'.db ∧
    (TrackedWithActiveRunway s' key ∨ HasOpenEpisodeOrReconciliation s'.db key ∨
      SweepDue s' key) := by
  obtain ⟨inc, _, _, _, hi', _⟩ := recovery_close_requires_valid_attestation hStep
  have hno : ¬IncidentAlarmActive s'.db := by
    rintro ⟨i, h1, h2⟩
    rw [hi'] at h1; cases h1; cases h2
  refine ⟨hno, ?_⟩
  rcases no_silent_zombie_billing (hr.step hStep) hLive with h | h | h | h
  · exact .inl h
  · exact .inr (.inl h)
  · exact .inr (.inr h)
  · exact absurd h hno

private theorem grace_ended {s : SystemState} {inc : RecoveryIncident} (h : sweepFrozen s = false)
    (hi : s.db.incident = some inc) (ho : inc.closedAt = none) :
    ∃ t, inc.graceEndsAt = some t ∧ t ≤ s.env.now := by
  simp only [sweepFrozen, hi, ho, Option.isNone_none, Bool.true_and] at h
  cases hg : inc.graceEndsAt with
  | none => simp [hg] at h
  | some t => simp only [hg, decide_eq_false_iff_not] at h; exact ⟨t, rfl, by omega⟩

private theorem grace_spent {s : SystemState} {inc : RecoveryIncident} {cur : CurrencyId}
    (h : pausedGraceOver s cur = true) (hi : s.db.incident = some inc) (ho : inc.closedAt = none) :
    RateGraceSpent s inc cur := by
  simpa only [pausedGraceOver, hi, ho, Option.isSome_none, Bool.false_or, decide_eq_true_eq] using h

/-- `OPS-41` step 3, in full: the decision follows the date derived from the later of now and the
mark, not the stored one the sweep read. Strictly in the future, the date is written, the episode
closes as `funded` and the row is left unfenced. Otherwise the commitment buys not one second from
now on, and the row is fenced under the episode with the attempt that was decided. No other outcome is
admitted. -/
@[req "OPS-41"]
theorem decision_follows_the_rederived_date {s s' : SystemState} {eid : EpisodeId} {acked : Bool}
    (hStep : Step current s (.exec (.decideCancellation eid) acked) s') :
    ∃ ep mr, assocGet s.db.episodeList eid = some ep ∧ s.db.machines ep.machine = some mr ∧
      mr.gone = false ∧ sweepFrozen s = false ∧ s'.env = s.env ∧ s'.db.books = s.db.books ∧
      ((s.env.now < mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr) ∧
          assocGet s'.db.episodeList eid = some { ep with state := .closed .funded } ∧
          s'.db.machineList = assocSet s.db.machineList ep.machine
            { mr with
              runwayUntil := mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr)
              fencedBy := none }) ∨
        (mr.mark ≤ s.env.now ∧ mr.secondsBought (s.db.books.usable ep.machine mr) = 0 ∧
          pausedGraceOver s mr.currency = true ∧
          s'.db.episodeList =
            assocSet s.db.episodeList eid { ep with decided := some ep.attempt } ∧
          s'.db.machineList = assocSet s.db.machineList ep.machine
            { mr with fencedBy := some eid })) := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdDecide] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i ep hep
      split at hStep
      · cases hStep
      · rename_i mr hm
        have hw : workerDate current s.env.now s.db.books ep.machine mr =
            mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr) := rfl
        rw [hw] at hStep
        split at hStep
        · rename_i hc
          refine ⟨ep, mr, hep, hm, hc.2.1, hc.2.2.2.1, ?_⟩
          split at hStep
          · rename_i hlt
            simp only [Option.map_some, Option.some.injEq] at hStep
            subst hStep
            rw [db_commit]
            exact ⟨rfl, rfl, .inl ⟨hlt, assocGet_set_self _ _ _, rfl⟩⟩
          · rename_i hge
            split at hStep
            · rename_i hp
              simp only [Option.map_some, Option.some.injEq] at hStep
              subst hStep
              rw [db_commit]
              simp only [MachineRecord.deriveRunway] at hge
              exact ⟨rfl, rfl, .inr ⟨by omega, by omega, hp rfl, rfl, rfl⟩⟩
            · cases hStep
        · cases hStep
  · cases hStep

/-- `OPS-41`: while the commitment buys a single second from now, the worker never fences, however
far the meter lags and however long ago the stored date passed. -/
@[req "OPS-41"]
theorem worker_never_fences_a_machine_with_runway {s s' : SystemState} {eid : EpisodeId}
    {acked : Bool} {ep : EpisodeRecord} {mr : MachineRecord}
    (hStep : Step current s (.exec (.decideCancellation eid) acked) s')
    (hep : assocGet s.db.episodeList eid = some ep) (hm : s.db.machines ep.machine = some mr)
    (hb : 0 < mr.secondsBought (s.db.books.usable ep.machine mr)) :
    assocGet s'.db.episodeList eid = some { ep with state := .closed .funded } ∧
    ∃ mr', s'.db.machines ep.machine = some mr' ∧ mr'.fencedBy = none ∧
      s'.env.now < mr'.runwayUntil := by
  obtain ⟨ep', mr', hep', hm', _, _, he, _, h⟩ := decision_follows_the_rederived_date hStep
  rw [hep] at hep'; cases hep'
  rw [hm] at hm'; cases hm'
  rcases h with ⟨hlt, h1, h2⟩ | ⟨_, h0, _⟩
  · exact ⟨h1, _, by rw [machines_set h2, if_pos rfl], rfl, by rw [he]; exact hlt⟩
  · omega

/-- `OPS-36`'s survival: an extension that commits before the fence aborts the cleanup. The machine
is then funded by the extension's own commitment, holding exactly what it was opened with, with its
date ahead of the clock and no fence. Every other commitment, a replacement create's included, is as
it was, and every ledger still balances against the deposits. -/
@[req "OPS-36"]
theorem extension_before_the_fence_aborts_cleanup {s s₁ s₂ : SystemState} {tid : TenantId}
    {order : OperationId} {amount : Int} {a₁ a₂ : Bool} {eid : EpisodeId} {ep : EpisodeRecord}
    {mr : MachineRecord} (hr : Reach current s)
    (hep : assocGet s.db.episodeList eid = some ep) (hm : s.db.machines ep.machine = some mr)
    (hExt : Step current s (.exec (.openRunway tid ep.machine order amount) a₁) s₁)
    (hbuys : 0 < mr.secondsBought amount)
    (hDec : Step current s₁ (.exec (.decideCancellation eid) a₂) s₂) :
    assocGet s₂.db.episodeList eid = some { ep with state := .closed .funded } ∧
    (∃ mr₂, s₂.db.machines ep.machine = some mr₂ ∧ mr₂.key = mr.key ∧ mr₂.fundedBy = order ∧
      mr₂.fencedBy = none ∧ Funded s₂.env.now s₂.db.books ep.machine mr₂) ∧
    s₂.db.books.commitment tid (ep.machine, order) = some ⟨mr.key.1, .extension, amount⟩ ∧
    (∀ tid' k, k ≠ (ep.machine, order) →
      s₂.db.books.commitment tid' k = s.db.books.commitment tid' k) ∧
    s₂.db.books.totalDeposits - s₂.db.books.customerDebits = s₂.db.books.tenantBalances := by
  obtain ⟨mr₀, hm₀, hx, _, _, hc, hoth, hm₁, he₁, _, _⟩ := extension_opens_its_own_commitment hr hExt
  rw [hm] at hm₀; cases hm₀
  have hr₂ := (hr.step hExt).step hDec
  have hus : s₁.db.books.usable ep.machine
      (MachineRecord.rederived { mr with fundedBy := order } s.env.now s₁.db.books ep.machine) =
        amount := by
    have hc' : s₁.db.books.commitment mr.tenant (ep.machine, order) = _ := hx.1 ▸ hc
    simp [Books.usable, MachineRecord.rederived, hc']
  obtain ⟨h1, _⟩ := worker_never_fences_a_machine_with_runway hDec (he₁ ▸ hep) hm₁ (by
    rw [hus]; exact hbuys)
  obtain ⟨ep', mr', hep', hm', _, _, he, hbk, h⟩ := decision_follows_the_rederived_date hDec
  rw [he₁, hep] at hep'; cases hep'
  rw [hm₁] at hm'; cases hm'
  refine ⟨h1, ?_, hbk ▸ hc, fun tid' k hk => hbk ▸ hoth tid' k hk, (reach_wf hr₂).live.books.balance⟩
  rcases h with ⟨hlt, _, h2⟩ | ⟨_, h0, _⟩
  · have hm₂ := (machines_set h2 ep.machine).trans (if_pos rfl)
    have hc₂ : s₂.db.books.commitment mr.tenant (ep.machine, order) =
        some ⟨mr.key.1, .extension, amount⟩ := by rw [hbk, hx.1]; exact hc
    exact ⟨_, hm₂, rfl, rfl, rfl, ⟨_, hc₂⟩, by rw [he]; exact hlt⟩
  · have hb : 0 < (MachineRecord.rederived { mr with fundedBy := order } s.env.now s₁.db.books
      ep.machine).secondsBought amount := hbuys
    rw [hus] at h0; omega

/-- That extension is admitted: before the fence, on a machine whose own commitment is gone, any unused
order and any positive amount the tenant has available will do. An open cleanup episode does not
refuse it. Neither does another commitment open under the same machine id, such as a replacement
create's: nothing is asked about it, and it is still there, unchanged, afterwards. -/
@[req "LDG-62"]
theorem extension_is_admitted_before_the_fence {s : SystemState} {tid : TenantId} {m : MachineId}
    {mr : MachineRecord} {t : TenantState} {order : OperationId} {amount : Int} (acked : Bool)
    (hr : Reach current s) (hrun : s.running = true) (hm : s.db.machines m = some mr)
    (hx : extendable s tid mr) (ht : s.db.tenants tid = some t)
    (hown : t.commitments (m, mr.fundedBy) = none) (ho : order ∉ s.env.issued)
    (h0 : 0 < amount) (hle : amount ≤ t.available) :
    ∃ s', Step current s (.exec (.openRunway tid m order amount) acked) s' ∧
      s'.db.books.commitment tid (m, order) = some ⟨mr.key.1, .extension, amount⟩ ∧
      ∀ k c, t.commitments k = some c → s'.db.books.commitment tid k = some c := by
  have ht' : assocGet s.db.books.tenantList tid = some t := ht
  have hfree : t.commitments (m, order) = none := by
    cases hc : t.commitments (m, order) with
    | none => rfl
    | some c =>
      have hin := (reach_wf hr).orders.slots tid (m, order) c ((commitment_of _ ht').trans hc)
      exact absurd hin ho
  have hown' := (commitment_of (m, mr.fundedBy) ht').trans hown
  have hb : ∃ b, bookOpen current s.db.books tid (m, order) mr.key.1 .extension amount = some b := by
    simp only [bookOpen, ht', hfree, current, ite_true]
    exact ⟨_, if_pos ⟨by omega, hle⟩⟩
  obtain ⟨b, hb⟩ := hb
  have hstep : ∃ s', Step current s (.exec (.openRunway tid m order amount) acked) s' := ⟨_, by
    simp only [Step, step?, hrun, ite_true, applyCommand, cmdOpenRunway, hm, hb, Option.map_some]
    rw [if_pos ⟨hx, hown', ho, h0⟩]; rfl⟩
  obtain ⟨s', hstep⟩ := hstep
  obtain ⟨mr', hm', _, _, _, h1, h2, _⟩ := extension_opens_its_own_commitment hr hstep
  rw [hm] at hm'; cases hm'
  refine ⟨s', hstep, h1, fun k c hc => ?_⟩
  have hk : k ≠ (m, order) := fun he => by rw [he, hfree] at hc; cases hc
  exact (h2 tid k hk).trans ((commitment_of k ht').trans hc)

/-- The same where the machine's own commitment is still open: it is extended in place, whatever else is
open under the machine id, and nothing but that one commitment changes. -/
@[req "LDG-62"]
theorem own_runway_extends_beside_a_replacement {s : SystemState} {tid : TenantId} {m : MachineId}
    {mr : MachineRecord} {t : TenantState} {c : Commitment} {amount : Int} (acked : Bool)
    (hrun : s.running = true) (hm : s.db.machines m = some mr) (hx : extendable s tid mr)
    (ht : s.db.tenants tid = some t) (hown : t.commitments (m, mr.fundedBy) = some c)
    (h0 : 0 < amount) (hle : amount ≤ t.available) :
    ∃ s', Step current s (.exec (.extendCommitment tid m amount) acked) s' ∧
      s'.db.books.commitment tid (m, mr.fundedBy) = some { c with reserved := c.reserved + amount } ∧
      ∀ k, k ≠ (m, mr.fundedBy) →
        s'.db.books.commitment tid k = s.db.books.commitment tid k := by
  have ht' : assocGet s.db.books.tenantList tid = some t := ht
  have hb : bookExtend s.db.books tid (m, mr.fundedBy) amount = some { s.db.books with
      tenantList := assocSet s.db.books.tenantList tid
        { t with
          available := t.available - amount
          commitmentList := assocSet t.commitmentList (m, mr.fundedBy)
            { c with reserved := c.reserved + amount } } } := by
    simp only [bookExtend, ht', hown]
    exact if_pos ⟨h0, hle⟩
  refine ⟨_, by
    simp only [Step, step?, hrun, ite_true, applyCommand, cmdExtend, hm, if_pos hx, hb,
      Option.map_some]; rfl, ?_, fun k hk => ?_⟩
  · rw [db_commit]
    simp only [Books.commitment, assocGet_set_self, Option.bind_some, TenantState.commitments]
  · rw [db_commit, commitment_of k ht']
    simp only [Books.commitment, assocGet_set_self, Option.bind_some, TenantState.commitments]
    exact assocGet_set_other _ _ _ _ hk

/-- `OPS-42` and `STO-7`: the provider call comes after an acknowledged fence. Whatever sent it,
some acknowledged commit already holds the row fenced under this very episode, with this very attempt
decided by the worker. -/
@[req "STO-7"]
theorem cancellation_waits_for_an_acknowledged_fence {s s' : SystemState} {eid : EpisodeId}
    (hStep : Step current s (.dispatchCancellation eid) s') :
    ∃ ep mr ack, assocGet s.db.episodeList eid = some ep ∧ s.db.machines ep.machine = some mr ∧
      mr.fencedBy = some eid ∧ ep.decided = some ep.attempt ∧
      ack ∈ s.acks ∧ WalHistory.Acknowledged ack ∧
      fencedUnder current (snapAt s.base s.wal (ack.index + 1)) eid ep.attempt ep.machine = true ∧
      sweepFrozen s = false ∧ pausedGraceOver s mr.currency = true ∧
      DispatchedToProvider s' mr.key.1 ∧
      s'.env.cancelsSent = ((eid, ep.attempt), ep.machine) :: s.env.cancelsSent ∧ s'.db = s.db := by
  unfold Step at hStep
  simp only [step?, stepCancel] at hStep
  split at hStep
  · cases hStep
  · rename_i ep hep
    split at hStep
    · cases hStep
    · rename_i mr hm
      split at hStep
      · rename_i hc
        obtain ⟨_, _, _, hf, hz, hp, ha, _⟩ := hc
        cases hStep
        obtain ⟨ack, hack, h⟩ := List.any_eq_true.mp (ha rfl)
        simp only [Bool.and_eq_true] at h
        exact ⟨ep, mr, ack, hep, hm, hf.1, hf.2 rfl, hack, h.1, h.2, hz, hp rfl,
          List.mem_singleton.mpr rfl, rfl, rfl⟩
      · cases hStep

/-- `STO-7` and `OPS-42`: a cancellation once sent stands in every state reached afterwards,
failovers included. Its episode is still there for its machine, open with the row fenced under it,
or closed for a reason other than fresh funding. -/
@[req "STO-7"]
theorem sent_cancellation_keeps_its_fence {s : SystemState} {eid : EpisodeId} {n : Nat}
    {m : MachineId} (hr : Reach current s) (h : ((eid, n), m) ∈ s.env.cancelsSent) :
    ∃ ep, assocGet s.db.episodeList eid = some ep ∧ ep.machine = m ∧
      ((∃ r, ep.state = .closed r ∧ r ≠ .funded) ∨
        (ep.state.isOpen = true ∧ ∃ mr, s.db.machines m = some mr ∧ mr.fencedBy = some eid)) :=
  (reach_wf hr).sent _ h _ (retains_live (reach_wf hr).acksRecord)

/-- `OPS-42`'s race, closed for good: while any cancellation sent for a machine is unsettled, waiting,
lost, scheduled or answered, no extension of either form is admitted on that machine. Nothing is
assumed about its episode or the row. `undecided_cancellation_keeps_its_fence` says a cancellation the
provider may still act on stays on that list through every step. -/
@[req "OPS-42"]
theorem no_extension_races_a_sent_cancellation {s : SystemState} {c : CancelCall}
    (hr : Reach current s) (h : c ∈ s.env.calls) :
    (∀ tid amount acked s',
      ¬Step current s (.exec (.extendCommitment tid c.machine amount) acked) s') ∧
    (∀ tid order amount acked s',
      ¬Step current s (.exec (.openRunway tid c.machine order amount) acked) s') := by
  obtain ⟨mr, hm, hs⟩ := (reach_wf hr).standsLive c h
  have hx : ∀ tid, ¬extendable s tid mr := fun tid hx => by
    rcases hs with hg | ⟨hf, _⟩
    · have := hx.2.1; rw [hg] at this; cases this
    · have := hx.2.2.1; rw [hf] at this; cases this
  refine ⟨fun tid amount acked s' hStep => ?_, fun tid order amount acked s' hStep => ?_⟩ <;>
    unfold Step at hStep
  · simp [step?, applyCommand, cmdExtend, hm, hx] at hStep
  · simp [step?, applyCommand, cmdOpenRunway, hm, hx] at hStep

/-- `OPS-42`: an attempt has one cancellation at most. While the one it sent is unsettled, whether its
reply is awaited, lost, or here and not yet recorded, no second is sent, by this process or by any
later one. -/
@[req "OPS-42"]
theorem no_second_cancellation_while_one_is_unsettled {s s' : SystemState} {c : CancelCall}
    (h : c ∈ s.env.calls) : ¬Step current s (.dispatchCancellation c.episode) s' := by
  intro hStep
  unfold Step at hStep
  simp only [step?, stepCancel] at hStep
  repeat' split at hStep
  all_goals first
    | (cases hStep; done)
    | (rename_i hc
       exact callFor_none (hc.2.2.2.2.2.2.2.1 rfl).1 c h rfl)

/-- `OPS-42`: what was sent stays on record. No step takes an attempt off it: not a settlement, whether or
not its commit was acknowledged, and not a failover. -/
@[req "OPS-42"]
theorem a_sent_attempt_is_never_forgotten {s s' : SystemState} {ev : Event} (hr : Reach current s)
    (hStep : Step current s ev s') {eid : EpisodeId} {n : Nat} (h : s.env.attemptSent eid n) :
    s'.env.attemptSent eid n := by
  unfold Env.attemptSent at h ⊢
  unfold Step at hStep
  cases ev with
  | exec cmd acked =>
    simp only [step?] at hStep
    split at hStep
    · obtain ⟨eff, he, rfl⟩ := Option.map_eq_some_iff.mp hStep
      exact (applyCommand_ok (reach_wf hr) he).sends ▸ h
    · cases hStep
  | elapse dt priced => cases hStep; exact h
  | processRestart => cases hStep; exact h
  | crashAndFailover req outageSecs replica acked =>
    simp only [step?, stepFailover] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; exact h)
  | dispatchCancellation e =>
    simp only [step?, stepCancel] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep
         simp only [assocGet]
         split
         · simp
         · exact h)
  | request | createLands | lookup | cancelLost | readCancellation =>
    simp only [step?, stepLand, stepLookup, stepCancelLost, stepReadCancel] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; exact h)
  | reply req answered =>
    simp only [step?] at hStep
    split at hStep
    · cases hStep; dsimp only; split
      · rw [(accept_keeps _ _).2]; exact h
      · exact h
    · cases hStep
  | lookupReply | cancelAnswered | cancelActs | cancellationRead | providerStop =>
    simp only [step?, stepLookupReply, stepCancelAnswered, stepCancelActs, stepCancelRead] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep
         simp only [accept_keeps, stopAt_keeps]
         first
           | exact h
           | (split <;> (try simp only [stopAt_keeps]) <;> exact h))

/-- `OPS-42`, across any run whatever: once an attempt of an episode has sent its cancellation, that
attempt sends no other. The run may settle the attempt, lose that settlement in a failover and find the
episode `attempting` again; it may do so any number of times. -/
@[req "OPS-42"]
theorem no_attempt_is_ever_sent_twice {s s' : SystemState} {evs : List Event} {eid : EpisodeId}
    {ep : EpisodeRecord} (hr : Reach current s) (hrun : run? current s evs = some s')
    (hep : assocGet s'.db.episodeList eid = some ep) (hsent : s.env.attemptSent eid ep.attempt) :
    ∀ s'', ¬Step current s' (.dispatchCancellation eid) s'' := by
  have hsent : s'.env.attemptSent eid ep.attempt := by
    clear hep
    induction evs generalizing s with
    | nil => cases hrun; exact hsent
    | cons ev evs ih =>
      obtain ⟨s₁, h1, h2⟩ := Option.bind_eq_some_iff.mp hrun
      exact ih (hr.step h1) h2 (a_sent_attempt_is_never_forgotten hr h1 hsent)
  intro s'' hStep
  unfold Step at hStep
  simp only [step?, stepCancel, hep] at hStep
  repeat' split at hStep
  all_goals first
    | (cases hStep; done)
    | (rename_i hc
       exact hsent (hc.2.2.2.2.2.2.2.1 rfl).2)

/-- The record itself holds no attempt twice, in any reachable state, and every cancellation the engine
still follows or has settled is on it, for its own machine. -/
@[req "OPS-42"]
theorem every_cancellation_is_on_record_once {s : SystemState} (hr : Reach current s) :
    NoDupKeys s.env.cancelsSent ∧ ∀ c ∈ s.env.calls ++ s.env.settled,
      assocGet s.env.cancelsSent (c.episode, c.attempt) = some c.machine :=
  ⟨(reach_wf hr).calls.once, (reach_wf hr).calls.logged⟩

private theorem freshAttempt_above (e : Env) (eid : EpisodeId) (n : Nat) :
    n < e.freshAttempt eid n ∧ ∀ p ∈ e.cancelsSent, p.1.1 = eid → p.1.2 < e.freshAttempt eid n := by
  unfold Env.freshAttempt
  induction e.cancelsSent with
  | nil => exact ⟨Nat.lt_succ_self n, fun _ h => by cases h⟩
  | cons q rest ih =>
    simp only [List.foldr_cons]
    refine ⟨by split <;> omega, fun p hp he => ?_⟩
    rcases List.mem_cons.mp hp with rfl | hp
    · rw [if_pos he]; omega
    · have := ih.2 p hp he
      split <;> omega

/-- `OPS-48`'s "a fresh attempt": an operator's `retry` puts the episode on an attempt that no
cancellation was ever sent on, whatever failovers came before it. -/
@[req "OPS-48"]
theorem a_retry_takes_a_new_attempt {s s' : SystemState} {eid : EpisodeId} {acked : Bool}
    (hr : Reach current s) (hStep : Step current s (.exec (.episodeEvent eid .retry) acked) s') :
    ∃ ep ep', assocGet s.db.episodeList eid = some ep ∧ assocGet s'.db.episodeList eid = some ep' ∧
      ep'.state = .attempting ∧ ep'.machine = ep.machine ∧ ep.attempt < ep'.attempt ∧
      ep'.decided = none ∧ ¬s'.env.attemptSent eid ep'.attempt := by
  have hsends : s'.env.cancelsSent = s.env.cancelsSent := by
    have h := hStep
    unfold Step at h
    simp only [step?] at h
    split at h
    · obtain ⟨eff, he, rfl⟩ := Option.map_eq_some_iff.mp h
      exact (applyCommand_ok (reach_wf hr) he).sends
    · cases h
  unfold Step at hStep
  simp only [step?, applyCommand, cmdEpisode] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i ep hep
      split at hStep
      · cases hStep
      · split at hStep
        · rename_i hc
          cases hStep
          obtain ⟨h1, h2⟩ := freshAttempt_above s.env eid ep.attempt
          refine ⟨ep, { ep with
              state := (Tables.episodeStep Tables.currentRows ep.state .retry).1
              attempt := s.env.freshAttempt eid ep.attempt
              decided := none },
            hep, by rw [db_commit]; exact assocGet_set_self _ _ _, ?_, rfl, h1, rfl, ?_⟩
          · have hne := hc.2.1
            dsimp only
            cases hst : ep.state <;> rw [hst] at hne <;> first | rfl | exact absurd rfl hne
          · intro hs
            unfold Env.attemptSent at hs
            rw [hsends] at hs
            cases hg : assocGet s.env.cancelsSent (eid, s.env.freshAttempt eid ep.attempt) with
            | none => exact hs hg
            | some m => exact Nat.lt_irrefl _ (h2 _ (assocGet_mem hg) rfl)
        · cases hStep
  · cases hStep

/-- `OPS-41` and `OPS-42`: a retry waits for its own decision. Right after it no cancellation is
admitted, though the row is still fenced under the episode: the attempt it opened is decided by nobody.
What decides it is the worker's step 3 and nothing else (`only_the_worker_decides_an_attempt`), and the
cancellation waits for that commit's acknowledgement (`cancellation_waits_for_an_acknowledged_fence`). -/
@[req "OPS-42"]
theorem a_retry_waits_for_its_own_decision {s s' : SystemState} {eid : EpisodeId} {acked : Bool}
    (hr : Reach current s) (hStep : Step current s (.exec (.episodeEvent eid .retry) acked) s') :
    ∀ s'', ¬Step current s' (.dispatchCancellation eid) s'' := by
  intro s'' h
  obtain ⟨_, ep', _, he, _, _, _, hd, _⟩ := a_retry_takes_a_new_attempt hr hStep
  obtain ⟨ep, _, _, hep, _, _, h2, _⟩ := cancellation_waits_for_an_acknowledged_fence h
  rw [he] at hep; cases hep
  rw [hd] at h2; cases h2

/-- What a command does to an episode's attempt and to the worker's decision on it. -/
private theorem episode_marks {s s' : SystemState} {cmd : Command} {acked : Bool}
    {eid : EpisodeId} {ep ep' : EpisodeRecord} (hStep : Step current s (.exec cmd acked) s')
    (h₀ : assocGet s.db.episodeList eid = some ep)
    (h₁ : assocGet s'.db.episodeList eid = some ep') :
    (ep'.attempt = ep.attempt ∧ ep'.decided = ep.decided) ∨
      (cmd = .episodeEvent eid .retry ∧ ep'.decided = none) ∨
      (cmd = .decideCancellation eid ∧ ep'.attempt = ep.attempt ∧
        ep'.decided = some ep.attempt) := by
  unfold Step at hStep
  simp only [step?] at hStep
  split at hStep
  rotate_left
  · cases hStep
  obtain ⟨eff, h, rfl⟩ := Option.map_eq_some_iff.mp hStep
  rw [db_commit] at h₁
  generalize hG : (_ ∨ _ : Prop) = G
  have same : eff.db.episodeList = s.db.episodeList → G := fun he => by
    rw [he, h₀] at h₁; cases h₁; rw [← hG]; exact .inl ⟨rfl, rfl⟩
  have set : ∀ {e : EpisodeId} {x x' : EpisodeRecord}, assocGet s.db.episodeList e = some x →
      x'.attempt = x.attempt → x'.decided = x.decided →
      eff.db.episodeList = assocSet s.db.episodeList e x' → G := fun {e x x'} hx ha hd he => by
    rw [he] at h₁
    by_cases hee : eid = e
    · subst hee
      rw [assocGet_set_self] at h₁; rw [h₀] at hx
      cases h₁; cases hx; rw [← hG]; exact .inl ⟨ha, hd⟩
    · rw [assocGet_set_other _ _ _ _ hee, h₀] at h₁; cases h₁; rw [← hG]; exact .inl ⟨rfl, rfl⟩
  have add : ∀ {e : EpisodeId} {x' : EpisodeRecord}, assocGet s.db.episodeList e = none →
      eff.db.episodeList = assocSet s.db.episodeList e x' → G := fun {e x'} hx he => by
    rw [he] at h₁
    have hee : eid ≠ e := by rintro rfl; rw [hx] at h₀; cases h₀
    rw [assocGet_set_other _ _ _ _ hee, h₀] at h₁; cases h₁; rw [← hG]; exact .inl ⟨rfl, rfl⟩
  have books : ∀ {ob : Option Books}, onBooks s ob = some eff → G := by
    intro ob ho
    cases ob with
    | none => cases ho
    | some b => cases ho; exact same rfl
  have row : ∀ {m f}, onRow s m f = some eff → G := by
    intro m f ho
    unfold onRow at ho
    split at ho
    · cases ho
    · obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp ho; exact same rfl
  cases cmd <;> simp only [applyCommand] at h
  case closeIncident id =>
    obtain ⟨_, _, _, _, _, _, _, _, _, he⟩ := cmdClose_some h
    subst he; exact same rfl
  case recordAttestation att =>
    obtain ⟨_, _, _, _, _, he⟩ := onIncident_some h
    subst he; exact same rfl
  case sweepExhausted m e =>
    unfold cmdSweep at h
    split at h
    · rename_i hf
      split at h
      · cases h; exact add hf rfl
      · cases h
    · cases h
  case resolveObserved order credit att cleanup =>
    unfold cmdObserved at h
    split at h
    · cases h
    · split at h
      · rename_i hc
        obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h
        dsimp only at same add
        split at same
        · exact same rfl
        · exact add hc.2.2.2.2.2 (by rw [if_neg ‹_›])
      · cases h
  case decideCancellation e =>
    unfold cmdDecide at h
    split at h
    · cases h
    · rename_i x hx
      repeat' split at h
      all_goals first
        | (cases h; done)
        | (cases h; exact same rfl)
        | (cases h; exact set (x' := { x with state := .closed .funded }) hx rfl rfl rfl)
        | (cases h
           by_cases hee : eid = e
           · subst hee
             rw [assocGet_set_self] at h₁; rw [h₀] at hx
             cases h₁; cases hx; rw [← hG]; exact .inr (.inr ⟨rfl, rfl, rfl⟩)
           · rw [assocGet_set_other _ _ _ _ hee, h₀] at h₁; cases h₁
             rw [← hG]; exact .inl ⟨rfl, rfl⟩)
  case episodeEvent e ev =>
    simp only [cmdEpisode] at h
    split at h
    · cases h
    · rename_i x hx
      split at h
      · cases h
      · split at h
        · cases h
          by_cases hev : ev = .retry
          · subst hev
            rw [← hG]
            by_cases hee : eid = e
            · subst hee
              rw [assocGet_set_self] at h₁; cases h₁; exact .inr (.inl ⟨rfl, rfl⟩)
            · rw [assocGet_set_other _ _ _ _ hee, h₀] at h₁; cases h₁; exact .inl ⟨rfl, rfl⟩
          · exact set hx (if_neg hev) (if_neg hev) rfl
        · cases h
  case recordGone m =>
    simp only [cmdGone] at h
    split at h
    · cases h
    · split at h
      · split at h
        · cases h
        · cases h
          have hget := assocGet_map_val (fun (_ : EpisodeId) (x : EpisodeRecord) =>
            if x.machine = m then
              { x with state := (Tables.episodeStep Tables.currentRows x.state .goneWrite).1 }
            else x) s.db.episodeList eid
          rw [h₀] at hget
          have h₁ := hget.symm.trans h₁
          simp only [Option.map_some, Option.some.injEq] at h₁
          subst h₁
          rw [← hG]
          exact .inl ⟨by split <;> rfl, by split <;> rfl⟩
      · cases h
  all_goals first
    | exact books h
    | exact row h
    | (simp only [cmdOpen, cmdExtend, cmdOpenRunway, cmdRelease, cmdFee, cmdMeter, cmdProvision,
        cmdAmbiguous, cmdEndWait, cmdAbsent, cmdDismiss, cmdStatus, cmdTerminated, cmdRefusal,
        cmdReplace, cmdMarkStep, cmdPass] at h
       repeat' split at h
       all_goals first
         | (cases h; done)
         | exact books h
         | (obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h; exact same rfl)
         | (cases h; exact same rfl))
    | (cases h; exact same rfl)

/-- And nothing else does. A command that changes an episode's attempt is an operator's `retry` of that
episode, so with `no_attempt_is_ever_sent_twice` a second cancellation always has a `retry` behind it. -/
@[req "OPS-48"]
theorem only_a_retry_moves_the_attempt {s s' : SystemState} {cmd : Command} {acked : Bool}
    {eid : EpisodeId} {ep ep' : EpisodeRecord} (hStep : Step current s (.exec cmd acked) s')
    (h₀ : assocGet s.db.episodeList eid = some ep) (h₁ : assocGet s'.db.episodeList eid = some ep')
    (hne : ep'.attempt ≠ ep.attempt) : cmd = .episodeEvent eid .retry := by
  rcases episode_marks hStep h₀ h₁ with h | h | h
  · exact absurd h.1 hne
  · exact h.1
  · exact absurd h.2.1 hne

/-- `OPS-41`: an attempt is decided by the worker's step 3 on that attempt and by no other command, a
`retry`'s attempt included. -/
@[req "OPS-41"]
theorem only_the_worker_decides_an_attempt {s s' : SystemState} {cmd : Command} {acked : Bool}
    {eid : EpisodeId} {ep ep' : EpisodeRecord} {n : Nat}
    (hStep : Step current s (.exec cmd acked) s')
    (h₀ : assocGet s.db.episodeList eid = some ep) (h₁ : assocGet s'.db.episodeList eid = some ep')
    (hold : ep.decided ≠ some n) (hnew : ep'.decided = some n) :
    cmd = .decideCancellation eid ∧ ep'.attempt = n := by
  rcases episode_marks hStep h₀ h₁ with h | h | h
  · exact absurd (h.2.symm.trans hnew) hold
  · rw [h.2] at hnew; cases hnew
  · exact ⟨h.1, h.2.1.trans (Option.some.inj (h.2.2.symm.trans hnew))⟩

private theorem episode_admitted {s s' : SystemState} {eid : EpisodeId} {ev : Tables.Event}
    {acked : Bool} (hStep : Step current s (.exec (.episodeEvent eid ev) acked) s') :
    ∃ ep, assocGet s.db.episodeList eid = some ep ∧ outcomeAdmits s eid ep.attempt ev = true := by
  unfold Step at hStep
  simp only [step?, applyCommand, cmdEpisode] at hStep
  split at hStep
  · split at hStep
    · cases hStep
    · rename_i ep hep
      split at hStep
      · cases hStep
      · split at hStep
        · rename_i hc; exact ⟨ep, hep, hc.2.2.2 rfl⟩
        · cases hStep
  · cases hStep

private theorem settledFor_some {e : Env} {eid : EpisodeId} {n : Nat} {c : CancelCall}
    (h : e.settledFor eid n = some c) : c ∈ e.settled ∧ c.episode = eid ∧ c.attempt = n :=
  ⟨List.mem_of_find?_eq_some h, by simpa using List.find?_some h⟩

/-- `OPS-48`: `failed`, "deterministic; the provider did not act", is accepted on the provider's own
recorded refusal of that attempt's cancellation and on nothing else, and so is `not_applied`. While
the cancellation is waiting, or its reply was lost, both are refused. An episode that a failover put
back is settled again on the same recorded refusal. -/
@[req "OPS-48"]
theorem failed_needs_the_providers_refusal {s s' : SystemState} {eid : EpisodeId}
    {ev : Tables.Event} {acked : Bool} (hr : Reach current s)
    (hev : ev = .settled .failed ∨ ∃ dated, ev = .resolved .notApplied dated)
    (hStep : Step current s (.exec (.episodeEvent eid ev) acked) s') :
    ∃ ep, assocGet s.db.episodeList eid = some ep ∧ ∃ c ∈ s.env.calls ++ s.env.settled,
      c.episode = eid ∧ c.attempt = ep.attempt ∧ c.known = .answered .refused ∧
      c.fate = some .refused := by
  obtain ⟨ep, hep, h⟩ := episode_admitted hStep
  refine ⟨ep, hep, ?_⟩
  unfold outcomeAdmits at h
  cases hc : s.env.callFor eid with
  | none =>
    cases hs : s.env.settledFor eid ep.attempt with
    | none => rcases hev with rfl | ⟨dated, rfl⟩ <;> simp [hc, hs] at h
    | some c =>
      obtain ⟨hin, he, ha⟩ := settledFor_some hs
      have hk : c.known = .answered .refused := by
        rcases hev with rfl | ⟨dated, rfl⟩ <;> simpa [hc, hs, CancelCall.admits] using h
      exact ⟨c, List.mem_append_right _ hin, he, ha, hk, (reach_wf hr).calls.kept c hin _ hk⟩
  | some c =>
    obtain ⟨hin, he⟩ := callFor_some hc
    have hk : c.attempt = ep.attempt ∧ c.known = .answered .refused := by
      rcases hev with rfl | ⟨dated, rfl⟩ <;> simpa [hc, CancelCall.admits] using h
    exact ⟨c, List.mem_append_left _ hin, he, hk.1, hk.2, (reach_wf hr).calls.told c hin _ hk.2⟩

/-- `API-68`'s `keep` and `retry` are refused while any cancellation of the episode is unsettled. A
cancellation another episode has standing against the machine keeps its own fence, which a keep does
not touch: `undecided_cancellation_keeps_its_fence`. -/
@[req "OPS-48"]
theorem keep_needs_every_cancellation_settled {s s' : SystemState} {eid : EpisodeId}
    {ev : Tables.Event} {acked : Bool} (hev : ev = .keep ∨ ev = .retry)
    (hStep : Step current s (.exec (.episodeEvent eid ev) acked) s') :
    ∀ c ∈ s.env.calls, c.episode ≠ eid := by
  obtain ⟨ep, _, h⟩ := episode_admitted hStep
  unfold outcomeAdmits at h
  cases hc : s.env.callFor eid with
  | none => exact callFor_none hc
  | some c => rcases hev with rfl | rfl <;> simp [hc, CancelCall.admits] at h

/-- `OPS-41`: with an incident open, a cancellation that is fenced found both ends of the grace
past: `grace_ends_at` on the wall clock, and one re-derivation interval of rate-present time in that
machine's currency. While either is short the worker "writes no new fence, makes no provider call".
An abort, which fences nothing, waits for the first alone. -/
@[req "OPS-41"]
theorem cancellation_waits_for_unspent_grace {s s' : SystemState} {eid : EpisodeId} {acked : Bool}
    {inc : RecoveryIncident}
    (hStep : Step current s (.exec (.decideCancellation eid) acked) s')
    (hi : s.db.incident = some inc) (ho : inc.closedAt = none) :
    ∃ ep mr, assocGet s.db.episodeList eid = some ep ∧ s.db.machines ep.machine = some mr ∧
      mr.gone = false ∧ (∃ t, inc.graceEndsAt = some t ∧ t ≤ s.env.now) ∧ s'.env = s.env ∧
      ((RateGraceSpent s inc mr.currency ∧ s'.db.machineList =
          assocSet s.db.machineList ep.machine { mr with fencedBy := some eid }) ∨
        s'.db.machineList = assocSet s.db.machineList ep.machine
          { mr with
            runwayUntil := mr.deriveRunway s.env.now (s.db.books.usable ep.machine mr)
            fencedBy := none }) := by
  obtain ⟨ep, mr, hep, hm, hg, hz, he, _, h⟩ := decision_follows_the_rederived_date hStep
  refine ⟨ep, mr, hep, hm, hg, grace_ended hz hi ho, he, ?_⟩
  rcases h with ⟨_, _, h⟩ | ⟨_, _, hp, _, h⟩
  · exact .inr h
  · exact .inl ⟨grace_spent hp hi ho, h⟩

/-- The same for the provider call itself, which after a failover may be made under an incident its
fence never saw. -/
@[req "OPS-41"]
theorem dispatch_waits_for_unspent_grace {s s' : SystemState} {eid : EpisodeId}
    {inc : RecoveryIncident} (hStep : Step current s (.dispatchCancellation eid) s')
    (hi : s.db.incident = some inc) (ho : inc.closedAt = none) :
    ∃ ep mr, assocGet s.db.episodeList eid = some ep ∧ s.db.machines ep.machine = some mr ∧
      (∃ t, inc.graceEndsAt = some t ∧ t ≤ s.env.now) ∧ RateGraceSpent s inc mr.currency := by
  obtain ⟨ep, mr, _, hep, hm, _, _, _, _, _, hz, hp, _⟩ :=
    cancellation_waits_for_an_acknowledged_fence hStep
  exact ⟨ep, mr, hep, hm, grace_ended hz hi ho, grace_spent hp hi ho⟩

private theorem mem_assocSet_of_ne [DecidableEq K] {l : List (K × V)} {k : K} {v : V} {p : K × V}
    (hp : p ∈ l) (hne : p.1 ≠ k) : p ∈ assocSet l k v := by
  induction l with
  | nil => cases hp
  | cons q rest ih =>
    simp only [assocSet]
    rcases List.mem_cons.mp hp with rfl | hp
    · rw [if_neg (Ne.symm hne)]; exact List.mem_cons_self
    · split
      · exact List.mem_cons_of_mem _ hp
      · exact List.mem_cons_of_mem _ (ih hp)

/-- `STO-56` and `OPS-41`: "Closing at the original end alone MUST NOT disable unspent paused grace
for a currency with a live unfenced machine", and a fence is no way round it. If a currency meets
the close's condition after a cancellation's decision, it met it before: the cancellation's own
fence never clears the alarm. -/
@[req "STO-56"]
theorem cancellation_never_discharges_a_currency {s s' : SystemState} {eid : EpisodeId}
    {acked : Bool} {inc : RecoveryIncident} {cur : CurrencyId} (hr : Reach current s)
    (hStep : Step current s (.exec (.decideCancellation eid) acked) s')
    (hi : s.db.incident = some inc) (ho : inc.closedAt = none)
    (hd : CurrencyDischarged s' inc cur) : CurrencyDischarged s inc cur := by
  obtain ⟨ep, mr, _, hm, hg, _, henv, h⟩ := cancellation_waits_for_unspent_grace hStep hi ho
  have hm' : assocGet s.db.machineList ep.machine = some mr := hm
  rcases hd with hd | hd
  · left; simpa only [RateGraceSpent, henv] using hd
  · by_cases hcur : mr.currency = cur
    · rcases h with ⟨hspent, _⟩ | hl
      · exact .inl (hcur ▸ hspent)
      · have hin := assocGet_mem (l := s'.db.machineList) (k := ep.machine)
          (by rw [hl]; exact assocGet_set_self _ _ _)
        rcases hd _ hin hcur with h | h
        · exact absurd h (by simp [hg])
        · exact absurd h (by simp [MachineRecord.fenced])
    · refine .inr (fun p hp hpc => hd p ?_ hpc)
      have hne : p.1 ≠ ep.machine := fun he => hcur (by
        have := mem_assocGet (reach_wf hr).live.noDupMachines (show (p.1, p.2) ∈ _ from hp)
        rw [he, hm'] at this; cases this
        exact hpc)
      rcases h with ⟨_, hl⟩ | hl <;> rw [hl] <;> exact mem_assocSet_of_ne hp hne

private theorem command_keeps_alarm {g : Guards} {s : SystemState} {eff : Effect} {acked : Bool}
    {cmd : Command} (h : applyCommand g s acked cmd = some eff)
    (hne : ∀ id, cmd ≠ .closeIncident id) (ha : IncidentAlarmActive s.db) :
    IncidentAlarmActive eff.db := by
  obtain ⟨inc, hi, ho⟩ := ha
  have same : ∀ {db : Db}, db.incident = s.db.incident → IncidentAlarmActive db :=
    fun hd => ⟨inc, hd ▸ hi, ho⟩
  have books : ∀ {ob : Option Books}, onBooks s ob = some eff → IncidentAlarmActive eff.db := by
    intro ob ho
    cases ob with
    | none => cases ho
    | some b => cases ho; exact same rfl
  have row : ∀ {m f}, onRow s m f = some eff → IncidentAlarmActive eff.db := by
    intro m f ho
    unfold onRow at ho
    split at ho
    · cases ho
    · rename_i mr _
      cases hf : f mr with
      | none => simp [hf] at ho
      | some _ => simp only [hf, Option.map_some, Option.some.injEq] at ho; subst ho; exact same rfl
  cases cmd <;> simp only [applyCommand] at h
  case closeIncident id => exact absurd rfl (hne id)
  case recordAttestation att =>
    obtain ⟨i, i', h1, h2, h3, h4⟩ := onIncident_some h
    subst h4
    split at h3
    · cases h3; exact ⟨_, rfl, h2⟩
    · cases h3
  case markStep =>
    simp only [cmdMarkStep, hi, ho] at h
    split at h
    · split at h
      · cases h; exact ⟨_, rfl, by first | rfl | exact ho⟩
      · split at h
        · cases h; exact ⟨_, rfl, by first | rfl | exact ho⟩
        · cases h; exact ⟨_, rfl, by first | rfl | exact ho⟩
    · cases h
  case accountPass acc =>
    simp only [cmdPass, hi] at h
    split at h
    · split at h
      · cases h; exact ⟨_, rfl, ho⟩
      · split at h
        · cases h; exact ⟨_, rfl, ho⟩
        · cases h
    · cases h
  all_goals first
    | exact books h
    | exact row h
    | (try simp only [cmdOpen, cmdExtend, cmdOpenRunway, cmdRelease, cmdFee, cmdMeter, cmdProvision,
        cmdAmbiguous, cmdEndWait, cmdObserved, cmdAbsent, cmdDismiss, cmdSweep, cmdDecide,
        cmdEpisode, cmdGone, cmdStatus, cmdTerminated, cmdRefusal, cmdReplace] at h
       repeat' split at h
       all_goals first
         | exact books h
         | (obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h; exact same rfl)
         | (cases h; exact same rfl)
         | cases h
         | (cases h; split <;> exact same rfl))

/-- `STO-56`: nothing but an admitted close takes the alarm down. No pass, attestation, step mark,
failover, restart or passage of time does. -/
@[req "STO-56"]
theorem alarm_clears_only_at_the_close {s s' : SystemState} {ev : Event}
    (hStep : Step current s ev s') (ha : IncidentAlarmActive s.db)
    (hn : ¬IncidentAlarmActive s'.db) : ∃ id acked, ev = .exec (.closeIncident id) acked := by
  unfold Step at hStep
  cases ev with
  | exec cmd acked =>
    simp only [step?] at hStep
    split at hStep
    · cases he : applyCommand current s acked cmd with
      | none => simp [he] at hStep
      | some eff =>
        simp only [he, Option.map_some, Option.some.injEq] at hStep
        subst hStep
        rw [db_commit] at hn
        apply Classical.byContradiction
        intro hx
        exact hn (command_keeps_alarm he (fun id hc => hx ⟨id, acked, by rw [hc]⟩) ha)
    · cases hStep
  | elapse dt priced => cases hStep; exact absurd ha hn
  | request | reply | createLands | lookup | lookupReply | dispatchCancellation | cancelAnswered
  | cancelLost | cancelActs | readCancellation | cancellationRead | providerStop =>
    simp only [step?, stepLand, stepLookup, stepLookupReply, stepCancel, stepCancelAnswered,
      stepCancelLost, stepCancelActs, stepReadCancel, stepCancelRead] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; exact absurd ha hn)
  | processRestart => cases hStep; exact absurd ha hn
  | crashAndFailover req outageSecs replica acked =>
    exfalso
    simp only [step?, stepFailover] at hStep
    split at hStep
    · split at hStep
      · simp only [current, ite_true, Option.some.injEq] at hStep
        subst hStep
        rw [db_commit_running] at hn
        exact hn ha
      · cases hStep
    · split at hStep
      · cases hStep
        rw [db_commit_running] at hn
        exact hn ⟨_, rfl, rfl⟩
      · cases hStep

/-! ## Refused credentials -/

private theorem command_dispatch {g : Guards} {s : SystemState} {eff : Effect} {acked : Bool}
    {cmd : Command} {acc : AccountId} (h : applyCommand g s acked cmd = some eff)
    (hd : acc ∈ eff.dispatched) : mayDispatch g s acc = true := by
  have books : ∀ {ob : Option Books}, onBooks s ob = some eff → eff.dispatched = [] := by
    intro ob ho
    cases ob with
    | none => cases ho
    | some b => cases ho; rfl
  have row : ∀ {m f}, onRow s m f = some eff → eff.dispatched = [] := by
    intro m f ho
    unfold onRow at ho
    split at ho
    · cases ho
    · rename_i mr _
      cases hf : f mr with
      | none => simp [hf] at ho
      | some _ => simp only [hf, Option.map_some, Option.some.injEq] at ho; subst ho; rfl
  cases cmd <;> simp only [applyCommand] at h
  case closeIncident id =>
    obtain ⟨_, _, _, _, _, _, _, _, _, he⟩ := cmdClose_some h
    subst he; cases hd
  case recordAttestation att =>
    obtain ⟨_, _, _, _, _, he⟩ := onIncident_some h
    subst he; cases hd
  case provisionMachine =>
    unfold cmdProvision at h
    split at h
    · cases h
    · split at h
      · rename_i hc
        obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h
        cases List.mem_singleton.mp hd; exact hc.1.2.1
      · cases h
  case ambiguousCreate =>
    unfold cmdAmbiguous at h
    split at h
    · cases h
    · split at h
      · rename_i hc; cases h; cases List.mem_singleton.mp hd; exact hc.1.2.1
      · cases h
  case accountPass =>
    unfold cmdPass at h
    split at h
    · cases h
    · split at h
      · rename_i hc
        split at h
        · cases h; cases List.mem_singleton.mp hd; exact hc.2
        · split at h
          · cases h; cases List.mem_singleton.mp hd; exact hc.2
          · cases h
      · cases h
  all_goals first
    | (rw [books h] at hd; cases hd)
    | (rw [row h] at hd; cases hd)
    | (try simp only [cmdOpen, cmdExtend, cmdOpenRunway, cmdRelease, cmdFee, cmdMeter, cmdEndWait,
        cmdObserved, cmdAbsent, cmdDismiss, cmdSweep, cmdDecide, cmdEpisode, cmdGone, cmdStatus,
        cmdTerminated, cmdRefusal, cmdReplace, cmdMarkStep] at h
       repeat' split at h
       all_goals first
         | (rw [books h] at hd; cases hd)
         | (obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h; cases hd)
         | (cases h; cases hd)
         | cases h)

/-- Every request any transition sends passed `mayDispatch`: an order, a lookup, a cancellation
and an account pass alike. -/
theorem dispatch_was_permitted {g : Guards} {s s' : SystemState} {ev : Event} {acc : AccountId}
    (hStep : Step g s ev s') (hd : DispatchedToProvider s' acc) : mayDispatch g s acc = true := by
  unfold Step at hStep
  unfold DispatchedToProvider at hd
  cases ev with
  | exec cmd acked =>
    simp only [step?] at hStep
    split at hStep
    · cases he : applyCommand g s acked cmd with
      | none => simp [he] at hStep
      | some eff =>
        simp only [he, Option.map_some, Option.some.injEq] at hStep
        subst hStep
        exact command_dispatch he hd
    · cases hStep
  | elapse dt priced => cases hStep; cases hd
  | reply | createLands | lookupReply | cancelAnswered | cancelLost | cancelActs | cancellationRead
  | providerStop =>
    simp only [step?, stepLand, stepLookupReply, stepCancelAnswered, stepCancelLost, stepCancelActs,
      stepCancelRead] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; cases hd)
  | lookup order =>
    simp only [step?, stepLookup] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · rename_i hc; cases hStep; cases List.mem_singleton.mp hd; exact hc.2.2
      · cases hStep
  | readCancellation eid =>
    simp only [step?, stepReadCancel] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · rename_i hc; cases hStep; cases List.mem_singleton.mp hd; exact hc.2.2
      · cases hStep
  | dispatchCancellation eid =>
    simp only [step?, stepCancel] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · cases hStep
      · split at hStep
        · rename_i hc; cases hStep; cases List.mem_singleton.mp hd; exact hc.2.2.2.2.2.2.2.2
        · cases hStep
  | request a =>
    simp only [step?] at hStep
    split at hStep
    · rename_i hc; cases hStep; cases List.mem_singleton.mp hd; exact hc.2
    · cases hStep
  | processRestart => cases hStep; cases hd
  | crashAndFailover req outageSecs replica acked =>
    simp only [step?, stepFailover] at hStep
    split at hStep
    · split at hStep
      · split at hStep <;> (cases hStep; cases hd)
      · cases hStep
    · split at hStep
      · cases hStep; cases hd
      · cases hStep

/-- `PRV-41`: while an account is recorded `credentials_rejected`, no transition sends it a
request, in or out of recovery, and closing an incident sends nothing to anyone. -/
@[req "PRV-41"]
theorem auth_halted_refuses_recovery_dispatch {s s' : SystemState} {ev : Event} {acc : AccountId}
    (hAuth : s.db.status acc = .authHalted) (hStep : Step current s ev s') :
    ¬DispatchedToProvider s' acc := by
  intro hd
  have := (mayDispatch_current (dispatch_was_permitted hStep hd)).1
  rw [hAuth] at this
  cases this

/-- `PRV-41`: one refusal stops the credential. Every account configured with it is recorded
`credentials_rejected`, or was already `terminated`, and no later transition from there reaches any
of them: not an order, not a lookup, not a cancellation, not a recovery pass. -/
@[req "PRV-41"]
theorem refusal_stops_every_account_on_the_credential {s s' : SystemState} {req : Request}
    {cred : CredentialId} {acked : Bool} (hc : s.env.credentialOf req.account = some cred)
    (hStep : Step current s (.exec (.authRefusal req) acked) s') :
    ∀ sib, s.env.credentialOf sib = some cred →
      (s'.db.status sib = .authHalted ∨ s'.db.status sib = .terminated) ∧
      cred ∈ s'.env.stoppedCredentials ∧
      ∀ ev s'', Step current s' ev s'' → ¬DispatchedToProvider s'' sib := by
  intro sib hs
  unfold Step at hStep
  simp only [step?, applyCommand, cmdRefusal, hc] at hStep
  split at hStep
  · split at hStep
    case isFalse => cases hStep
    simp only [Option.map_some, Option.some.injEq] at hStep
    have hstat : s'.db.status sib = .authHalted ∨ s'.db.status sib = .terminated := by
      subst hStep
      rw [db_commit]
      by_cases ht : s.db.status sib = .terminated
      · rcases status_refused (s := s) (acc := req.account) (cred := cred) (db := { s.db with
          statusList := refusedAccounts current s req.account cred ++ s.db.statusList }) rfl sib with h | h
        · exact .inl h
        · exact .inr (h.trans ht)
      · left
        have hin : sib ∈ (s.env.credentials.filter (fun p => decide (p.2 = cred) &&
            decide (s.db.status p.1 ≠ .terminated))).map (·.1) :=
          List.mem_map.mpr ⟨(sib, cred), List.mem_filter.mpr ⟨assocGet_mem hs, by simp [ht]⟩, rfl⟩
        simp only [Db.status, assocGet_append]
        rw [refused_eq, assocGet_const_mem hin]
        rfl
    refine ⟨hstat, ?_, fun ev s'' h hd => ?_⟩
    · subst hStep
      show cred ∈ (Env.refuseCall _ _).stoppedCredentials
      obtain ⟨l, hl⟩ := refuseCall_eq { s.env with
        pending := s.env.pending.erase req
        stoppedCredentials := cred :: s.env.stoppedCredentials } req.kind
      rw [hl]; exact List.mem_cons_self
    have := (mayDispatch_current (dispatch_was_permitted h hd)).1
    rcases hstat with h | h <;> rw [h] at this <;> cases this
  · cases hStep

/-- The process's own stop, read by credential: while it stands, an account configured with the
credential is not reached even if the store says nothing about it. -/
@[req "PRV-41"]
theorem stopped_credential_refuses_dispatch {s s' : SystemState} {ev : Event} {acc : AccountId}
    {cred : CredentialId} (hc : s.env.credentialOf acc = some cred)
    (hStop : cred ∈ s.env.stoppedCredentials) (hStep : Step current s ev s') :
    ¬DispatchedToProvider s' acc := fun hd =>
  ((mayDispatch_current (dispatch_was_permitted hStep hd)).2 cred hc).1 hStop

/-- `PRV-41`: a halted account sends no resolution lookup. The create stays parked with what was
recorded before. -/
@[req "PRV-41"]
theorem halted_account_sends_no_lookup {s s' : SystemState} {order : OperationId} {r : ParkedCreate}
    (hr : parkedFor s.db order = some r) (hAuth : s.db.status r.key.1 = .authHalted) :
    ¬Step current s (.lookup order) s' := by
  intro hStep
  obtain ⟨r', _, hr', _, _, hd, _⟩ := lookup_waits_for_the_visibility_window hStep
  rw [hr] at hr'; cases hr'
  exact auth_halted_refuses_recovery_dispatch hAuth hStep hd

/-! ### What a step may add to the engine's knowledge -/

/-- What one step does to the requests outstanding, to the lookup answers and to the unsettled
cancellations. It may retire requests, accept a credential, start a process afresh, or send one request
that `mayDispatch` allows. A new lookup answer is to a request that was outstanding, and a cancellation
the provider may still act on is never dropped. -/
structure Sends (g : Guards) (s : SystemState) (e : Env) : Prop where
  findings : ∀ f ∈ e.findings, f ∈ s.env.findings ∨
    ⟨f.key.1, .lookup f.order f.key f.askedAt⟩ ∈ s.env.pending
  calls    : ∀ c ∈ s.env.calls, c.fate = none →
    ∃ c' ∈ e.calls, c'.episode = c.episode ∧ c'.machine = c.machine ∧ c'.key = c.key
  requests : e.pending = [] ∨ (e.credentials = s.env.credentials ∧
    (∀ c ∈ s.env.accepted, c ∈ e.accepted) ∧ (e.pending.Sublist s.env.pending ∨
      ∃ q, e.pending = q :: s.env.pending ∧ mayDispatch g s q.account = true))

private theorem Sends.same {g : Guards} {s : SystemState} {e : Env}
    (h1 : e.credentials = s.env.credentials) (h2 : e.accepted = s.env.accepted)
    (h3 : e.pending = s.env.pending) (h4 : e.findings = s.env.findings)
    (h5 : e.calls = s.env.calls) : Sends g s e :=
  ⟨fun _ h => .inl (h4 ▸ h), fun c h _ => ⟨c, h5 ▸ h, rfl, rfl, rfl⟩,
    .inr ⟨h1, fun _ h => h2 ▸ h, .inl (h3 ▸ List.Sublist.refl _)⟩⟩

private theorem Sends.drop (g : Guards) (s : SystemState) (q : Request) :
    Sends g s { s.env with pending := s.env.pending.erase q } :=
  ⟨fun _ h => .inl h, fun c h _ => ⟨c, h, rfl, rfl, rfl⟩,
    .inr ⟨rfl, fun _ h => h, .inl List.erase_sublist⟩⟩

private theorem Sends.accept {g : Guards} {s : SystemState} {e : Env} (acc : AccountId)
    (h : Sends g s e) : Sends g s (e.accept acc) := by
  unfold Env.accept
  split
  · exact h
  · exact ⟨h.findings, h.calls, h.requests.imp id
      (fun ⟨h1, h2, h3⟩ => ⟨h1, fun c hc => List.mem_cons_of_mem _ (h2 c hc), h3⟩)⟩

private theorem Sends.stopAt {g : Guards} {s : SystemState} {e : Env} (key : ResourceKey)
    (h : Sends g s e) : Sends g s (e.stopAt key) := by
  obtain ⟨l, hl⟩ := stopAt_rest e key
  rw [hl]; exact ⟨h.findings, h.calls, h.requests⟩

private theorem Sends.map {g : Guards} {s : SystemState} {e e' : Env} (h : Sends g s e)
    (f : CancelCall → CancelCall) (hc : e'.calls = e.calls.map f)
    (hf : ∀ c, (f c).episode = c.episode ∧ (f c).machine = c.machine ∧ (f c).key = c.key)
    (hfi : e'.findings = e.findings) (hr : e'.pending = [] ∨ (e'.credentials = e.credentials ∧
      e'.accepted = e.accepted ∧ e'.pending = e.pending)) : Sends g s e' := by
  refine ⟨fun x hx => h.findings x (hfi ▸ hx), fun c hin hn => ?_, ?_⟩
  · obtain ⟨c', h1, h2, h3, h4⟩ := h.calls c hin hn
    obtain ⟨g1, g2, g3⟩ := hf c'
    exact ⟨f c', hc ▸ List.mem_map_of_mem h1, g1.trans h2, g2.trans h3, g3.trans h4⟩
  · rcases hr with hr | ⟨h1, h2, h3⟩
    · exact .inl hr
    · rw [h1, h2, h3]; exact h.requests

private theorem Sends.onCall {g : Guards} {s : SystemState} {e : Env} (eid : EpisodeId)
    (f : CancelCall → CancelCall)
    (hf : ∀ c, (f c).episode = c.episode ∧ (f c).machine = c.machine ∧ (f c).key = c.key)
    (h : Sends g s e) : Sends g s (e.onCall eid f) :=
  h.map (fun c => if c.episode = eid then f c else c) rfl
    (fun c => by
      dsimp only
      split
      · exact hf c
      · exact ⟨rfl, rfl, rfl⟩) rfl (.inr ⟨rfl, rfl, rfl⟩)

private theorem expire_same (now vis : Nat) (c : CancelCall) :
    (c.expire now vis).episode = c.episode ∧ (c.expire now vis).machine = c.machine ∧
      (c.expire now vis).key = c.key := by
  unfold CancelCall.expire
  split
  · split <;> exact ⟨rfl, rfl, rfl⟩
  · exact ⟨rfl, rfl, rfl⟩

private theorem lose_same (now vis : Nat) (c : CancelCall) :
    (c.lose now vis).episode = c.episode ∧ (c.lose now vis).machine = c.machine ∧
      (c.lose now vis).key = c.key := by
  unfold CancelCall.lose
  split
  · exact expire_same now vis _
  · exact ⟨rfl, rfl, rfl⟩

private theorem command_sends {g : Guards} {s : SystemState} {eff : Effect} {acked : Bool}
    {cmd : Command} (h : applyCommand g s acked cmd = some eff) : Sends g s eff.env := by
  have books : ∀ {ob : Option Books}, onBooks s ob = some eff → eff.env = s.env := by
    intro ob ho
    cases ob with
    | none => cases ho
    | some b => cases ho; rfl
  have row : ∀ {m f}, onRow s m f = some eff → eff.env = s.env := by
    intro m f ho
    unfold onRow at ho
    split at ho
    · cases ho
    · rename_i mr _
      cases hf : f mr with
      | none => simp [hf] at ho
      | some _ => simp only [hf, Option.map_some, Option.some.injEq] at ho; subst ho; rfl
  have refl : Sends g s s.env := .same rfl rfl rfl rfl rfl
  cases cmd <;> simp only [applyCommand] at h
  case closeIncident id =>
    obtain ⟨_, _, _, _, _, _, _, _, _, he⟩ := cmdClose_some h
    subst he; exact refl
  case recordAttestation att =>
    obtain ⟨_, _, _, _, _, he⟩ := onIncident_some h
    subst he; exact refl
  case authRefusal req =>
    unfold cmdRefusal at h
    split at h
    · cases h
    · split at h
      · cases h
        have hd := Sends.drop g s req
        cases hk : req.kind with
        | cancel eid =>
          exact .onCall (e := { s.env with
            pending := s.env.pending.erase req, stoppedCredentials := _ }) eid _
            (fun _ => ⟨rfl, rfl, rfl⟩) ⟨hd.findings, hd.calls, hd.requests⟩
        | _ => exact ⟨hd.findings, hd.calls, hd.requests⟩
      · cases h
  case replaceCredential a cred =>
    unfold cmdReplace at h
    split at h
    · cases h
      exact refl.map _ rfl (lose_same _ _) rfl (.inl rfl)
    · cases h
  case provisionMachine =>
    unfold cmdProvision at h
    split at h
    · cases h
    · split at h
      · obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h
        exact .accept _ ⟨fun _ h => .inl (List.mem_filter.mp h).1, refl.calls, refl.requests⟩
      · cases h
  case ambiguousCreate =>
    unfold cmdAmbiguous at h
    split at h
    · cases h
    · split at h
      · rename_i hc
        cases h
        exact ⟨fun _ h => .inl (List.mem_filter.mp h).1, refl.calls,
          .inr ⟨rfl, fun _ h => h, .inr ⟨_, rfl, hc.1.2.1⟩⟩⟩
      · cases h
  case endCreateWait =>
    unfold cmdEndWait at h
    split at h
    · cases h
    · split at h
      · cases h
        exact ⟨refl.findings, refl.calls, .inr ⟨rfl, fun _ h => h, .inl List.erase_sublist⟩⟩
      · cases h
  case episodeEvent eid ev =>
    simp only [cmdEpisode] at h
    split at h
    · cases h
    · split at h
      · cases h
      · split at h
        · cases h
          dsimp only
          unfold Env.settleCall
          split
          · exact ⟨refl.findings, fun c h hf =>
              ⟨c, List.mem_filter.mpr ⟨h, by simp [hf]⟩, rfl, rfl, rfl⟩, refl.requests⟩
          · exact refl
        · cases h
  all_goals first
    | (rw [books h]; exact refl)
    | (rw [row h]; exact refl)
    | (try simp only [cmdOpen, cmdExtend, cmdOpenRunway, cmdRelease, cmdFee, cmdMeter, cmdObserved,
        cmdAbsent, cmdDismiss, cmdSweep, cmdDecide, cmdGone, cmdStatus, cmdTerminated, cmdMarkStep,
        cmdPass] at h
       repeat' split at h
       all_goals first
         | (cases h; done)
         | (rw [books h]; exact refl)
         | (obtain ⟨_, _, rfl⟩ := Option.map_eq_some_iff.mp h; exact .same rfl rfl rfl rfl rfl)
         | (cases h; first
             | exact .same rfl rfl rfl rfl rfl
             | exact .accept _ (.same rfl rfl rfl rfl rfl)
             | (split <;> exact .same rfl rfl rfl rfl rfl)))

theorem step_sends {g : Guards} {s s' : SystemState} {ev : Event} (hStep : Step g s ev s') :
    Sends g s s'.env := by
  have refl : Sends g s s.env := .same rfl rfl rfl rfl rfl
  unfold Step at hStep
  cases ev with
  | exec cmd acked =>
    simp only [step?] at hStep
    split at hStep
    · cases he : applyCommand g s acked cmd with
      | none => simp [he] at hStep
      | some eff =>
        simp only [he, Option.map_some, Option.some.injEq] at hStep
        subst hStep
        exact command_sends he
    · cases hStep
  | elapse dt priced =>
    cases hStep; exact refl.map _ rfl (expire_same _ _) rfl (.inr ⟨rfl, rfl, rfl⟩)
  | processRestart => cases hStep; exact refl.map _ rfl (lose_same _ _) rfl (.inl rfl)
  | crashAndFailover req outageSecs replica acked =>
    have hout : Sends g s (outageEnv s.env outageSecs) :=
      (refl.map (e' := s.env.elapse outageSecs true []) _ rfl (expire_same _ _) rfl
        (.inr ⟨rfl, rfl, rfl⟩)).map _ rfl (lose_same _ _) rfl (.inl rfl)
    simp only [step?, stepFailover] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; exact hout)
  | request a =>
    simp only [step?] at hStep
    split at hStep
    · rename_i hc
      cases hStep
      exact ⟨refl.findings, refl.calls, .inr ⟨rfl, fun _ h => h, .inr ⟨_, rfl, hc.2⟩⟩⟩
    · cases hStep
  | lookup order =>
    simp only [step?, stepLookup] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · rename_i hc
        cases hStep
        exact ⟨refl.findings, refl.calls, .inr ⟨rfl, fun _ h => h, .inr ⟨_, rfl, hc.2.2⟩⟩⟩
      · cases hStep
  | readCancellation eid =>
    simp only [step?, stepReadCancel] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · rename_i hc
        cases hStep
        exact ⟨refl.findings, refl.calls, .inr ⟨rfl, fun _ h => h, .inr ⟨_, rfl, hc.2.2⟩⟩⟩
      · cases hStep
  | dispatchCancellation eid =>
    simp only [step?, stepCancel] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · cases hStep
      · split at hStep
        · rename_i hc
          cases hStep
          exact ⟨refl.findings, fun c h _ => ⟨c, List.mem_cons_of_mem _ h, rfl, rfl, rfl⟩,
            .inr ⟨rfl, fun _ h => h, .inr ⟨_, rfl, hc.2.2.2.2.2.2.2.2⟩⟩⟩
        · cases hStep
  | reply req answered =>
    simp only [step?] at hStep
    split at hStep
    · cases hStep
      dsimp only
      split
      · exact .accept _ (.drop g s req)
      · exact .drop g s req
    · cases hStep
  | createLands order =>
    simp only [step?, stepLand] at hStep
    repeat' split at hStep
    all_goals first
      | (cases hStep; done)
      | (cases hStep; exact .same rfl rfl rfl rfl rfl)
  | lookupReply order key askedAt result =>
    simp only [step?, stepLookupReply] at hStep
    split at hStep
    · rename_i hc
      cases hStep
      refine .accept _ ⟨fun f hf => ?_, refl.calls, (Sends.drop g s _).requests⟩
      rcases List.mem_cons.mp hf with rfl | hf
      · exact .inr hc.1
      · exact .inl hf
    · cases hStep
  | cancelAnswered eid o =>
    simp only [step?, stepCancelAnswered] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · cases hStep
        refine .accept _ ?_
        split
        · exact .stopAt _ (.onCall eid _ (fun _ => ⟨rfl, rfl, rfl⟩) (.drop g s _))
        · exact .onCall eid _ (fun _ => ⟨rfl, rfl, rfl⟩) (.drop g s _)
      · cases hStep
  | cancelLost eid =>
    simp only [step?, stepCancelLost] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · cases hStep; exact .onCall eid _ (lose_same _ _) (.drop g s _)
      · cases hStep
  | cancelActs eid o =>
    simp only [step?, stepCancelActs] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · cases hStep
        dsimp only
        split
        · exact .stopAt _ (.onCall eid _ (fun _ => ⟨rfl, rfl, rfl⟩) refl)
        · exact .onCall eid _ (fun _ => ⟨rfl, rfl, rfl⟩) refl
      · cases hStep
  | cancellationRead eid =>
    simp only [step?, stepCancelRead] at hStep
    split at hStep
    · cases hStep
    · split at hStep
      · cases hStep
      · split at hStep
        · cases hStep
          exact .accept _ (.onCall eid _ (fun _ => ⟨rfl, rfl, rfl⟩) (.drop g s _))
        · cases hStep
  | providerStop key =>
    simp only [step?] at hStep
    split at hStep
    · cases hStep; exact .stopAt _ refl
    · cases hStep

/-- `OPS-42` and `STO-7`: a cancellation the provider may still act on is never lost sight of. No
command, reply, restart, failover or passage of time takes it off the unsettled list before its outcome
is decided, and after every step its machine is still fenced under its own episode, or recorded
gone. With `no_extension_races_a_sent_cancellation`, that leaves no moment at which it races an
extension. -/
@[req "OPS-42"]
theorem undecided_cancellation_keeps_its_fence {s s' : SystemState} {ev : Event} {c : CancelCall}
    (hr : Reach current s) (hStep : Step current s ev s') (h : c ∈ s.env.calls)
    (hn : c.fate = none) :
    (∃ c' ∈ s'.env.calls, c'.episode = c.episode ∧ c'.machine = c.machine ∧ c'.key = c.key) ∧
    ∃ mr, s'.db.machines c.machine = some mr ∧ (mr.gone = true ∨ mr.fencedBy = some c.episode) := by
  obtain ⟨c', h1, h2, h3, h4⟩ := (step_sends hStep).calls c h hn
  obtain ⟨mr, hm, hs⟩ := (reach_wf (hr.step hStep)).standsLive c' h1
  exact ⟨⟨c', h1, h2, h3, h4⟩, mr, h3 ▸ hm, hs.imp id (fun h => h2 ▸ h.1)⟩

/-- `PRV-41`: a step on a halted account gains nothing about it. No request to it goes out, so none is
outstanding that was not before, and a lookup answer about it that is new answers one of those. -/
@[req "PRV-41"]
theorem halted_account_gains_no_evidence {s s' : SystemState} {ev : Event} {acc : AccountId}
    (hAuth : s.db.status acc = .authHalted) (hStep : Step current s ev s') :
    (∀ q ∈ s'.env.pending, q.account = acc → q ∈ s.env.pending) ∧
    ∀ f ∈ s'.env.findings, f.key.1 = acc → f ∈ s.env.findings ∨
      ⟨acc, .lookup f.order f.key f.askedAt⟩ ∈ s.env.pending := by
  have h := step_sends hStep
  refine ⟨fun q hq ha => ?_, fun f hf ha => ha ▸ h.findings f hf⟩
  rcases h.requests with h | ⟨_, _, h | ⟨q', h, hd⟩⟩
  · rw [h] at hq; cases hq
  · exact h.subset hq
  · rw [h] at hq
    rcases List.mem_cons.mp hq with rfl | hq
    · have := (mayDispatch_current hd).1
      rw [ha, hAuth] at this; cases this
    · exact hq

/-- Any run of steps through which an account stays recorded `credentials_rejected`. -/
@[req "PRV-41"]
inductive HaltedRun (acc : AccountId) (s : SystemState) : SystemState → Prop
  | start : s.db.status acc = .authHalted → HaltedRun acc s s
  | step {s₁ s₂ : SystemState} {ev : Event} : HaltedRun acc s s₁ → Step current s₁ ev s₂ →
      s₂.db.status acc = .authHalted → HaltedRun acc s s₂

private theorem HaltedRun.evidence {acc : AccountId} {s s₁ : SystemState} (h : HaltedRun acc s s₁) :
    s₁.db.status acc = .authHalted ∧
    (∀ q ∈ s₁.env.pending, q.account = acc → q ∈ s.env.pending) ∧
    ∀ f ∈ s₁.env.findings, f.key.1 = acc → f ∈ s.env.findings ∨
      ⟨acc, .lookup f.order f.key f.askedAt⟩ ∈ s.env.pending := by
  induction h with
  | start h => exact ⟨h, fun _ hq _ => hq, fun _ hf _ => .inl hf⟩
  | step _ hStep h2 ih =>
    obtain ⟨h1, hq, hf⟩ := ih
    obtain ⟨gq, gf⟩ := halted_account_gains_no_evidence h1 hStep
    exact ⟨h2, fun q hin ha => hq q (gq q hin ha) ha, fun f hin ha =>
      (gf f hin ha).elim (fun h => hf f h ha) (fun h => .inr (hq _ h rfl))⟩

/-- `PRV-41`: "a create or delete already accepted or ambiguous keeps its evidence and its original
error". However long an account has been halted, an unresolved create on it resolves, either way, only
on a lookup that had been answered, or at least sent, when the halt was recorded. -/
@[req "PRV-41"]
theorem halted_create_resolves_on_earlier_evidence {s s₁ s₂ : SystemState} {order : OperationId}
    {r : ParkedCreate} {cmd : Command} {acked : Bool} (hrun : HaltedRun r.key.1 s s₁)
    (hr : parkedFor s₁.db order = some r)
    (hcmd : (∃ credit att cleanup, cmd = .resolveObserved order credit att cleanup) ∨
      cmd = .resolveAbsent order)
    (hStep : Step current s₁ (.exec cmd acked) s₂) :
    ∃ f, f ∈ s₁.env.findings ∧ f.order = r.order ∧ f.key = r.key ∧ (f ∈ s.env.findings ∨
      ⟨r.key.1, .lookup f.order f.key f.askedAt⟩ ∈ s.env.pending) := by
  have key : ∃ f ∈ s₁.env.findings, f.order = r.order ∧ f.key = r.key := by
    rcases hcmd with ⟨credit, att, cleanup, rfl⟩ | rfl
    · obtain ⟨_, _, _, _, _, hev⟩ := observed_some hStep hr
      obtain ⟨_, f, _, h2, h3, h4, _⟩ := evidenced_some hev
      exact ⟨f, h2, h3, h4⟩
    · obtain ⟨_, f, _, h2, h3, h4, _⟩ := absent_needs_recorded_absence hStep hr
      exact ⟨f, h2, h3, h4⟩
  obtain ⟨f, h1, h2, h3⟩ := key
  exact ⟨f, h1, h2, h3, hrun.evidence.2.2 f h1 (by rw [h3])⟩

/-! ### Before the first acceptance -/

/-- The requests outstanding on a credential, over every account configured with it. -/
@[req "PRV-41"]
def Env.requestsOn (e : Env) (cred : CredentialId) : List Request :=
  e.pending.filter (fun q => decide (e.credentialOf q.account = some cred))

private theorem requestsOn_nil {e : Env} {cred : CredentialId} (h : e.outstandingOn cred = false) :
    e.requestsOn cred = [] := by
  simp only [Env.outstandingOn, List.any_eq_false] at h
  exact List.filter_eq_nil_iff.mpr h

private theorem requestsOn_mono {e e' : Env} {cred : CredentialId}
    (hc : e'.credentials = e.credentials) (hp : e'.pending.Sublist e.pending) :
    (e'.requestsOn cred).length ≤ (e.requestsOn cred).length := by
  have : ∀ a, e'.credentialOf a = e.credentialOf a := fun a => by simp only [Env.credentialOf, hc]
  simp only [Env.requestsOn, this]
  exact (hp.filter _).length_le

/-- Sending one more is allowed only where the credential is accepted or has none outstanding. -/
private theorem requestsOn_send {s : SystemState} {e : Env} {q : Request} {cred : CredentialId}
    (hc : e.credentials = s.env.credentials) (hp : e.pending = q :: s.env.pending)
    (hd : mayDispatch current s q.account = true) (hn : cred ∉ s.env.accepted)
    (ih : (s.env.requestsOn cred).length ≤ 1) : (e.requestsOn cred).length ≤ 1 := by
  have hcr : ∀ a, e.credentialOf a = s.env.credentialOf a := fun a => by
    simp only [Env.credentialOf, hc]
  simp only [Env.requestsOn, hcr, hp, List.filter_cons]
  split
  · rename_i hc
    have := ((mayDispatch_current hd).2 cred (of_decide_eq_true hc)).2.resolve_left hn
    have := requestsOn_nil this
    simp only [Env.requestsOn] at this
    rw [this]; exact Nat.le_refl 1
  · exact ih

/-- `PRV-41`: until the provider has accepted a credential in this process, at most one request is
outstanding on it, counted over every account that shares it and every kind of request: a create, a
lookup that resolves one, a cancellation, its read and an account pass alike. A restart, a failover and
a replaced credential all start the count and the acceptance afresh. -/
@[req "PRV-41"]
theorem unproven_credential_carries_one_request {s : SystemState} (hr : Reach current s) :
    ∀ cred, cred ∉ s.env.accepted → (s.env.requestsOn cred).length ≤ 1 := by
  induction hr with
  | init => exact fun cred _ => by simp [Env.requestsOn, SystemState.init]
  | step hr hStep ih =>
    intro cred hn
    rcases (step_sends hStep).requests with h | ⟨h1, h2, h3 | ⟨q, h3, hd⟩⟩
    · simp [Env.requestsOn, h]
    · exact Nat.le_trans (requestsOn_mono h1 h3) (ih cred (fun h => hn (h2 _ h)))
    · exact requestsOn_send h1 h3 hd (fun h => hn (h2 _ h)) (ih cred (fun h => hn (h2 _ h)))

/-- `PRV-41`: while that one request is outstanding, nothing else goes out on the credential,
whatever the kind of request and whichever of its accounts it is for: not an order, not a lookup, not
a cancellation, not an account pass. -/
@[req "PRV-41"]
theorem unproven_credential_refuses_a_second_request {s s' : SystemState} {ev : Event}
    {acc : AccountId} {q : Request} {cred : CredentialId} (hc : s.env.credentialOf acc = some cred)
    (hs : s.env.credentialOf q.account = some cred) (hn : cred ∉ s.env.accepted)
    (hp : q ∈ s.env.pending) (hStep : Step current s ev s') : ¬DispatchedToProvider s' acc := by
  intro hd
  have h := ((mayDispatch_current (dispatch_was_permitted hStep hd)).2 cred hc).2.resolve_left hn
  simp only [Env.outstandingOn, List.any_eq_false] at h
  exact h q hp (by simpa using hs)

/-- `PRV-41`: a new process, by restart or by the operator's new credential, starts with no
credential proven and nothing outstanding. -/
@[req "PRV-41"]
theorem new_process_has_proven_no_credential {s s' : SystemState} {ev : Event}
    (hev : ev = .processRestart ∨ ∃ acc cred acked, ev = .exec (.replaceCredential acc cred) acked)
    (hStep : Step current s ev s') : s'.env.accepted = [] ∧ s'.env.pending = [] := by
  unfold Step at hStep
  rcases hev with rfl | ⟨acc, cred, acked, rfl⟩
  · cases hStep; exact ⟨rfl, rfl⟩
  · simp only [step?, applyCommand, cmdReplace] at hStep
    split at hStep
    · split at hStep
      · cases hStep; exact ⟨rfl, rfl⟩
      · cases hStep
    · cases hStep

/-! ## Checking traces -/

/-- Run a finite trace and evaluate a decidable predicate on the state it reaches. -/
def runSatisfies (g : Guards) (s0 : SystemState) (evs : List Event)
    (p : SystemState → Bool) : Bool :=
  match run? g s0 evs with
  | none => false
  | some s => p s

theorem runSatisfies_sound {g : Guards} {s0 : SystemState} {evs : List Event}
    {p : SystemState → Bool} (hr0 : Reach g s0) (hok : runSatisfies g s0 evs p = true) :
    ∃ s, run? g s0 evs = some s ∧ Reach g s ∧ p s = true := by
  unfold runSatisfies at hok
  cases hrun : run? g s0 evs with
  | none => simp [hrun] at hok
  | some s =>
    rw [hrun] at hok
    exact ⟨s, rfl, reach_of_run? hr0 hrun, hok⟩

end Provisiond.Solvency
