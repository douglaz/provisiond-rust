import Provisiond.Solvency

/-! Replays the history a store recorded through the books of `Provisiond.Solvency`, and names the first
row that the model cannot write. `tests/postgres/oracle.py` exports the history; `docs/testing.md` says
how each row becomes an event.

Every amount is decided by the model's own `bookDeposit`, `bookAttribute`, `bookOpen`, `bookExtend`,
`bookRelease`, `bookDebit` and `bookOutage`, and every second by `MachineRecord.chargeable`,
`MachineRecord.outageOwed` and `MachineRecord.mark`. This file only looks up what a row names, calls them and
compares. One second of the model is one microsecond of the store. -/

open Lean (Json)
open Provisiond Provisiond.Solvency

namespace Provisiond.Oracle

/-- The first row the model refuses, and why. -/
structure Refusal where
  row : String
  why : String

abbrev Result := Except Refusal

/-- Where an open commitment of the store stands in the model's books. -/
structure Held where
  tenant : TenantId
  slot   : Slot

structure State where
  books  : Books := .empty
  names  : Std.HashMap String Nat := {}
  held   : Std.HashMap String Held := {}
  /-- `MachineRecord.fundedBy`: the operation whose commitment was last opened for the machine. -/
  funder : Std.HashMap Nat OperationId := {}
  issued : List OperationId := []

abbrev Replay := StateT State Result

def refuse (row why : String) : Replay α := throw ⟨row, why⟩

/-- The model names things by number: the same name always gives the same one. -/
def ident (name : String) : Replay Nat :=
  modifyGet fun s => match s.names[name]? with
    | some n => (n, s)
    | none => (s.names.size, { s with names := s.names.insert name s.names.size })

section Fields
variable (j : Json)

def field (α) [Lean.FromJson α] (name : String) : Result α :=
  match j.getObjValAs? α name with
  | .ok v => .ok v
  | .error e => .error ⟨(j.getObjValAs? String "row").toOption.getD "?", s!"{name}: {e}"⟩

/-- A field that may be absent or null. -/
def field? (α) [Lean.FromJson α] (name : String) : Result (Option α) :=
  match j.getObjVal? name with
  | .ok .null | .error _ => .ok none
  | .ok _ => some <$> field j α name

end Fields

/-- The tenant's state, enrolling it at its first row. -/
def enrolled (row : String) (tid : TenantId) : Replay TenantState := do
  if (assocGet (← get).books.tenantList tid).isNone then
    let some b := bookEnrol (← get).books tid | refuse row "the tenant cannot be enrolled"
    modify ({ · with books := b })
  let some t := assocGet (← get).books.tenantList tid | refuse row "unknown tenant"
  return t

/-- Keep the books a model function returned, or refuse the row it was asked for. -/
def write (row why : String) (b : Option Books) : Replay Unit := do
  let some b := b | refuse row why
  modify ({ · with books := b })

/-- `LDG-1`: the balance a ledger entry states is the model's after it. -/
def balance (row : String) (tid : TenantId) (stated : Option Int) : Replay Unit := do
  let t ← enrolled row tid
  if let some stated := stated then
    if t.ledgerSum ≠ stated then
      refuse row s!"the entry states a balance of {stated}, the model has {t.ledgerSum}"

def debitKind (row : String) : String → Replay DebitKind
  | "usage" => return .usage
  | "setup_fee" => return .setupFee
  | "first_unit" => return .firstUnit
  | "operation_fee" => return .operationFee
  | k => refuse row s!"no debit kind {k}"

def purpose (row : String) : String → Replay CommitmentPurpose
  | "create" => return .create
  | "extension" => return .extension
  | "wind_down" => return .windDown
  | p => refuse row s!"no purpose {p}"

/-- Set a commitment to an amount through the model's own close and open, for a write that no component
made. -/
def reset (row : String) (h : Held) (amount : Int) : Replay Unit := do
  let some c := (← get).books.commitment h.tenant h.slot | refuse row "no such open commitment"
  write row "the commitment cannot close" (bookRelease (← get).books h.tenant h.slot)
  let t ← enrolled row h.tenant
  write row s!"{amount} sat reserved with {t.available} available"
    (bookOpen current (← get).books h.tenant h.slot c.account c.purpose amount)

/-- One row of the store's money, in the order its transactions committed. -/
def step (j : Json) : Replay Unit := do
  let kind ← field j String "event"
  let row ← field j String "row"
  let tid : TenantId := ⟨← ident ("tenant " ++ (← field j String "tenant"))⟩
  let _ ← enrolled row tid
  match kind with
  | "deposit" =>
    if let some paid := ← field? j Int "paid" then
      if paid ≠ (← field j Int "sats") ∨ (← field j String "paid_to") ≠ (← field j String "tenant") then
        refuse row "LDG-47: the credit is not its payment's"
    write row "not a deposit" (bookDeposit (← get).books tid (← field j Int "sats"))
    balance row tid (← field? j Int "balance")
  | "entry_by_hand" =>
    -- No component writes such an entry, so the balance it states proves nothing; the next one's does.
    -- It moves between the tenant and one outside the store.
    let sats ← field j Int "sats"
    let outside : TenantId := ⟨← ident "outside"⟩
    let _ ← enrolled row outside
    if 0 ≤ sats then
      write row "not an amount" (bookDeposit (← get).books tid sats)
    else
      write row "more than is available" (bookAttribute (← get).books tid outside (-sats))
  | "open" =>
    let owner ← field? j String "order_tenant"
    if let some owner := owner then
      if (← ident ("tenant " ++ owner)) ≠ tid.n then
        refuse row "LDG-39: the commitment's tenant is not its order's"
    let m : MachineId := ⟨← ident ("machine " ++ (← field j String "machine"))⟩
    if let some owner := ← field? j String "order_machine" then
      if (← ident ("machine " ++ owner)) ≠ m.n then
        refuse row "LDG-39: the commitment's machine is not its order's"
    let order : OperationId := ⟨← ident ("order " ++ (← field j String "order"))⟩
    if order ∈ (← get).issued then refuse row "LDG-39: a second commitment under one operation"
    let s ← get
    if s.books.holds tid m then refuse row "a second open commitment for one machine"
    let amount ← field j Int "sats"
    let t ← enrolled row tid
    write row s!"LDG-9: {amount} sat reserved with {t.available} available"
      (bookOpen current s.books tid (m, order) ⟨← ident ("account " ++ (← field j String "account"))⟩
        (← purpose row (← field j String "purpose")) amount)
    let commitment ← field j String "commitment"
    modify fun s => { s with
      issued := order :: s.issued
      held := s.held.insert commitment ⟨tid, (m, order)⟩
      funder := s.funder.insert m.n order }
  | "extend" =>
    let some h := (← get).held[(← field j String "commitment")]? | refuse row "no such commitment"
    let some c := (← get).books.commitment h.tenant h.slot | refuse row "the commitment is closed"
    let amount := (← field j Int "reserved") - c.reserved
    let t ← enrolled row tid
    write row s!"LDG-62: an extension by {amount} sat with {t.available} available"
      (bookExtend (← get).books h.tenant h.slot amount)
  | "reserve_by_hand" =>
    let some h := (← get).held[(← field j String "commitment")]? | refuse row "no such commitment"
    reset row h (← field j Int "reserved")
  | "debit" =>
    let m : MachineId := ⟨← ident ("machine " ++ (← field j String "machine"))⟩
    let kind ← debitKind row (← field j String "kind")
    let s ← get
    let order ← match kind with
      | .usage => pure (s.funder[m.n]?.getD ⟨← ident ("no funder")⟩)
      | _ => pure ⟨← ident ("order " ++ (← field j String "order"))⟩
    let key : ResourceKey := (⟨← ident ("account " ++ (← field j String "account"))⟩, ⟨m.n⟩)
    let customer ← field j Int "customer"
    let absorbed ← field j Int "absorbed"
    write row "no such tenant" (bookDebit current (← get).books ⟨tid, m, order, key, kind⟩ (customer + absorbed))
    let some p := (← get).books.postings.head? | refuse row "nothing was posted"
    if p.customer ≠ customer then
      refuse row (s!"LDG-31: of {p.computed} sat computed the customer owes {p.customer} and the operator " ++
        s!"{p.absorbed}, but the store has {customer} and {absorbed}")
    if let some paired := ← field? j Bool "paired" then
      if p.paired ≠ paired then
        refuse row s!"LDG-39: the commitment of its order is {if p.paired then "open" else "not open"}"
    if let some name := ← field? j String "commitment" then
      let some h := (← get).held[name]? | refuse row "the debit names no known commitment"
      if h.tenant ≠ tid ∨ h.slot ≠ (m, order) then
        refuse row "LDG-39: another order's commitment paid"
    balance row tid (← field? j Int "balance")
  | "close" =>
    let some h := (← get).held[(← field j String "commitment")]? | refuse row "no such commitment"
    write row "LDG-32: the commitment is not open" (bookRelease (← get).books h.tenant h.slot)
  | k => refuse row s!"no event {k}"

/-- The reserve each commitment ends with. -/
def finalReserve (j : Json) : Replay Unit := do
  let row ← field j String "row"
  let stated ← field j Int "reserved"
  let isOpen ← field j Bool "open"
  let some h := (← get).held[(← field j String "commitment")]? | refuse row "no such commitment"
  match (← get).books.commitment h.tenant h.slot with
  | some c =>
    if !isOpen then refuse row "the commitment is closed in the store alone"
    if c.reserved ≠ stated then
      refuse row s!"LDG-9: the store reserves {stated} sat, the model {c.reserved}"
  | none =>
    if isOpen then refuse row "the commitment is open in the store alone"
    if stated ≠ 0 then refuse row s!"LDG-32: a closed commitment still holds {stated} sat"

/-- `BooksWf`'s sums over what was replayed. The model keeps them by proof; this checks the fold. -/
def conserved : Replay Unit := do
  let b := (← get).books
  if b.totalDeposits - b.customerDebits ≠ b.tenantBalances then
    refuse "all tenants" "LDG-9: deposits less debits are not the balances"
  for (_, t) in b.tenantList do
    if t.available ≠ t.ledgerSum - sumReserved t.commitmentList ∨ t.available < 0 then
      refuse "all tenants" "LDG-9: available is not the balance less what is reserved"

/-- A stretch without a rate, as the store recorded it. -/
structure Outage where
  row   : String
  start : Nat
  stop  : Option Nat
  secs  : Nat

def Outage.of (j : Json) : Result Outage := do
  return ⟨← field j String "row", ← field j Nat "from", ← field? j Nat "until", ← field j Nat "seconds"⟩

/-- What the outages take of the time from `a` to `b`. Two rows of one machine never overlap. -/
def unratedIn (os : List Outage) (a b : Nat) : Nat :=
  (os.map fun o => min b (o.stop.getD b) - max a o.start).sum

/-- One machine's marks and stop through `LDG-38` and `LDG-64`. The provider's side is what the store says
of it: billing from the seed to the stop, without a rate during the outages. -/
def machine (j : Json) : Replay Unit := do
  let row ← field j String "row"
  let m : MachineId := ⟨← ident ("machine " ++ (← field j String "machine"))⟩
  let tid : TenantId := ⟨← ident ("tenant " ++ (← field j String "tenant"))⟩
  let key : ResourceKey := (⟨← ident ("account " ++ (← field j String "account"))⟩, ⟨m.n⟩)
  let seed ← field j Nat "seed"
  let stop ← field? j Nat "stop"
  let mark ← field j Nat "mark"
  let outages ← (← field j (Array Json) "outages").toList.mapM (Outage.of ·)
  for o in outages do
    match o.stop with
    | none => if stop.isSome then refuse o.row "LDG-64: an outage outlives its machine"
    | some e =>
      if e < o.start ∨ o.secs ≠ (e - o.start + 999999) / 1000000 then
        refuse o.row "LDG-64: the absorbed seconds are not the outage's"
  let ends := stop.getD mark
  let unrated := unratedIn outages seed ends
  let res : Resource := { status := if stop.isSome then .stopped else .billing, startedAt := seed,
                          billedSecs := ends - seed, unratedSecs := unrated }
  let mut mr : MachineRecord := {
    tenant := tid, key, order := ⟨0⟩, fundedBy := ⟨0⟩, billableFrom := seed, currency := ⟨0⟩,
    providerRate := 0, meteredSecs := 0, absorbedSecs := 0, roundingCredit := 0, gone := stop.isSome,
    runwayUntil := 0, endsAt := none, fencedBy := none, unreleasedAttachments := 0 }
  let last := Json.mkObj [("row", ← field j String "mark_row"), ("end", mark)]
  for inc in (← field j (Array Json) "increments").toList ++ [last] do
    let at_ ← field inc String "row"
    let upTo ← field inc Nat "end"
    if upTo < mr.mark then refuse at_ "LDG-38: the time to this mark was charged before"
    if let some o := outages.find? (fun o => o.start < upTo ∧ upTo < o.stop.getD upTo) then
      if at_ ≠ (← field j String "mark_row") then
        refuse at_ s!"LDG-64: charged up to an instant without a rate ({o.row})"
    let out := unratedIn outages mr.mark upTo
    let dt := upTo - mr.mark - out
    if dt > mr.chargeable current res then
      refuse at_ s!"LDG-38: {dt - mr.chargeable current res} microseconds past the meter's stop"
    if out > mr.outageOwed current res then refuse at_ "LDG-64: more time without a rate than there was"
    modify fun s => { s with books := bookOutage s.books (mr.usage m) out }
    mr := { mr with meteredSecs := mr.meteredSecs + dt, absorbedSecs := mr.absorbedSecs + out }
  if mr.gone ∧ (mr.chargeable current res ≠ 0 ∨ mr.outageOwed current res ≠ 0) then
    refuse row s!"LDG-38: the machine's stop is {ends - mr.mark} microseconds after its last mark"
  if (← get).books.outageSecs key ≠ mr.absorbedSecs then refuse row "LDG-64: outages are not all booked"

def episodeState (row state : String) (reason : Option String) : Result Tables.Episode :=
  match state, reason with
  | "attempting", none => .ok .attempting
  | "uncertain", none => .ok .uncertain
  | "stalled", none => .ok .stalled
  | "scheduled", none => .ok .scheduled
  | "closed", some "resource_gone" => .ok (.closed .resourceGone)
  | "closed", some "funded" => .ok (.closed .funded)
  | "closed", some "abandoned" => .ok (.closed .abandoned)
  | "closed", some "kept" => .ok (.closed .kept)
  | s, r => .error ⟨row, s!"OPS-48: no episode is {s} for {r}"⟩

/-- `OPS-42`, `OPS-48`: a fence is an open episode's of the same machine, and a gone machine has neither. -/
def fence (j : Json) : Result Unit := do
  let row ← field j String "row"
  let episodes ← (← field j (Array Json) "episodes").toList.mapM fun e => do
    let at_ ← field e String "row"
    return (at_, ← episodeState at_ (← field e String "state") (← field? e String "reason"))
  let gone := (← field? j Nat "stop").isSome
  if gone then
    if let some (at_, _) := episodes.find? (·.2.isOpen) then
      throw ⟨at_, "OPS-48: an open episode on a machine that is gone"⟩
  if let some f := ← field? j String "fence" then
    if gone then throw ⟨row, "OPS-42: a fence on a machine that is gone"⟩
    if !episodes.any (fun e => e.1 = f ∧ e.2.isOpen) then
      throw ⟨row, "OPS-42: the fence is no open episode's of this machine"⟩

def replay (j : Json) : Result Unit := do
  let run : Replay Unit := do
    for e in ← field j (Array Json) "events" do step e
    for c in ← field j (Array Json) "reserves" do finalReserve c
    conserved
    for m in ← field j (Array Json) "machines" do
      if ← field m Bool "metered" then machine m
      if (← field? m (Array Json) "episodes").isSome then fence m
  (·.1) <$> run.run {}

/-- `sync_failover_preserves_acknowledged_commits`, on two exports: every row acknowledged before the
promotion is in the promoted store unchanged and in the same order, no mark went back, and no stop
moved (`Keeps`). -/
def retained (before after : Json) : Result Unit := do
  let mut rest := (← field after (Array Json) "events").toList
  for e in ← field before (Array Json) "events" do
    match rest.dropWhile (· != e) with
    | [] => throw ⟨← field e String "row", "STO-7: an acknowledged row is not in the promoted history"⟩
    | _ :: later => rest := later
  let machines ← field after (Array Json) "machines"
  for m in ← field before (Array Json) "machines" do
    let row ← field m String "row"
    if !(← field m Bool "metered") then continue
    let some m' := machines.find? (fun m' => (field m' String "row").toOption = some row)
      | throw ⟨row, "STO-7: an acknowledged machine is not in the promoted history"⟩
    if ((← field? m' Nat "mark").getD 0) < (← field m Nat "mark") then
      throw ⟨← field m String "mark_row", "STO-7: the mark went back"⟩
    if let some stop := ← field? m Nat "stop" then
      if (← field? m' Nat "stop") ≠ some stop then throw ⟨row, "STO-7: the meter's stop moved"⟩

def main (args : List String) : IO UInt32 := do
  let load (path : String) : IO Json := do IO.ofExcept (Json.parse (← IO.FS.readFile path))
  let verdict ← match args with
    | ["replay", path] => pure (replay (← load path))
    | ["retained", before, after] => pure (retained (← load before) (← load after))
    | _ => throw (IO.userError "usage: oracle replay HISTORY | oracle retained BEFORE AFTER")
  match verdict with
  | .ok () => IO.println (Json.mkObj [("accepted", true)]).compress; return 0
  | .error r =>
    IO.println (Json.mkObj [("accepted", false), ("row", r.row), ("why", r.why)]).compress; return 1

end Provisiond.Oracle

def main (args : List String) : IO UInt32 := Provisiond.Oracle.main args
