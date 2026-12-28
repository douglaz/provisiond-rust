import Provisiond.Meter
import Provisiond.Runway
import Provisiond.Claim

/-! Binary wire-bytes FFI entrypoint for `Provisiond.Meter`, `Provisiond.Runway` and the retry
decision of `Provisiond.Claim`.

Frame layout (big-endian):
- Bytes `0..4`: ASCII magic `"PRVD"` (`0x50 0x52 0x56 0x44`)
- Byte `4`: wire version (`1`)
- Byte `5`: request op (`0x01=METER_STEP`, `0x02=RUNWAY_DERIVE`, `0x03=METER_STREAM`,
            `0x04=RETRY_DECIDE`)
            or response status (`0x00=OK`, `0x01=MALFORMED`, `0x02=DOMAIN`,
            `0x03=BAD_VERSION`, `0x04=BOUNDS`)

`VarNat` encodes an unsigned arbitrary-precision integer as a `u16` big-endian byte length `n`
followed by `n` big-endian magnitude bytes with no leading zero byte (`0` has length `0`).
A PostgreSQL `numeric` has at most 131,072 digits before the point and 16,383 after it, so its
magnitude needs at most 61,233 bytes and two rationals of them fit well inside one frame. -/

namespace Provisiond.GuardFfi

private def maxFrameBytes : Nat := 1048576
private def maxStreamCount : Nat := 1024

private def magic0 : UInt8 := 0x50 -- 'P'
private def magic1 : UInt8 := 0x52 -- 'R'
private def magic2 : UInt8 := 0x56 -- 'V'
private def magic3 : UInt8 := 0x44 -- 'D'
private def wireVersion : UInt8 := 0x01

private def opMeterStep : UInt8 := 0x01
private def opRunwayDerive : UInt8 := 0x02
private def opMeterStream : UInt8 := 0x03
private def opRetryDecide : UInt8 := 0x04

private def statusOk : UInt8 := 0x00
private def statusMalformed : UInt8 := 0x01
private def statusDomain : UInt8 := 0x02
private def statusBadVersion : UInt8 := 0x03
private def statusBounds : UInt8 := 0x04

private def errorFrame (status : UInt8) : ByteArray :=
  ByteArray.mk #[magic0, magic1, magic2, magic3, wireVersion, status]

private def okHeader : Array UInt8 :=
  #[magic0, magic1, magic2, magic3, wireVersion, statusOk]

private def readU8 (bs : ByteArray) (pos : Nat) : Except UInt8 (UInt8 × Nat) :=
  if h : pos < bs.size then
    .ok (bs[pos]'h, pos + 1)
  else
    .error statusMalformed

private def readU16BE (bs : ByteArray) (pos : Nat) : Except UInt8 (Nat × Nat) :=
  if pos + 2 ≤ bs.size then
    let b0 := bs.get! pos
    let b1 := bs.get! (pos + 1)
    .ok ((b0.toNat <<< 8) ||| b1.toNat, pos + 2)
  else
    .error statusMalformed

private def readU64BE (bs : ByteArray) (pos : Nat) : Except UInt8 (Nat × Nat) :=
  if pos + 8 ≤ bs.size then
    let rec go (i : Nat) (acc : Nat) : Nat :=
      if i < 8 then
        go (i + 1) ((acc <<< 8) ||| (bs.get! (pos + i)).toNat)
      else
        acc
    .ok (go 0 0, pos + 8)
  else
    .error statusMalformed

/-- The big-endian magnitude of the `len` bytes at `pos`. Halving the span keeps the shifts
balanced, so a magnitude as wide as `numeric` allows does not cost quadratic time. -/
private def readNat (bs : ByteArray) (pos len : Nat) : Nat :=
  if len ≤ 1 then
    if len = 0 then 0 else (bs.get! pos).toNat
  else
    (readNat bs pos (len - len / 2) <<< (8 * (len / 2))) |||
      readNat bs (pos + (len - len / 2)) (len / 2)
termination_by len
decreasing_by all_goals omega

private def readVarNat (bs : ByteArray) (pos : Nat) : Except UInt8 (Nat × Nat) := do
  let (len, pos) ← readU16BE bs pos
  if pos + len > bs.size then
    throw statusMalformed
  if len == 0 then
    return (0, pos)
  if bs.get! pos == 0 then
    throw statusMalformed
  return (readNat bs pos len, pos + len)

private def pushU16BE (out : Array UInt8) (v : Nat) : Except UInt8 (Array UInt8) :=
  if v > 0xffff then
    throw statusBounds
  else
    .ok (out.push ((v >>> 8) &&& 0xff).toUInt8 |>.push (v &&& 0xff).toUInt8)

private def pushU64BE (out : Array UInt8) (v : Nat) : Except UInt8 (Array UInt8) :=
  if v ≥ (1 <<< 64) then
    throw statusBounds
  else
    let rec go (shift : Nat) (acc : Array UInt8) : Array UInt8 :=
      let b := ((v >>> (shift * 8)) &&& 0xff).toUInt8
      let accNext := acc.push b
      match shift with
      | 0 => accNext
      | s + 1 => go s accNext
    .ok (go 7 out)

private def natByteLength (n : Nat) : Nat :=
  if n = 0 then 0 else Nat.log2 n / 8 + 1

/-- Append the low `len` bytes of `n`, most significant first, halving as `readNat` does. -/
private def pushNat (out : Array UInt8) (n len : Nat) : Array UInt8 :=
  if len ≤ 1 then
    if len = 0 then out else out.push n.toUInt8
  else
    pushNat (pushNat out (n >>> (8 * (len / 2))) (len - len / 2))
      (n % (1 <<< (8 * (len / 2)))) (len / 2)
termination_by len
decreasing_by all_goals omega

private def pushVarNat (out : Array UInt8) (n : Nat) : Except UInt8 (Array UInt8) := do
  let len := natByteLength n
  if out.size + 2 + len > maxFrameBytes then
    throw statusBounds
  let out ← pushU16BE out len
  return pushNat out n len

private def checkNoTrailing (bs : ByteArray) (pos : Nat) : Except UInt8 Unit :=
  if pos == bs.size then .ok () else .error statusMalformed

private def handleMeterStep (bs : ByteArray) : Except UInt8 (Array UInt8) := do
  let (exactNum, pos) ← readVarNat bs 6
  let (exactDen, pos) ← readVarNat bs pos
  let (creditNum, pos) ← readVarNat bs pos
  let (creditDen, pos) ← readVarNat bs pos
  checkNoTrailing bs pos
  if exactDen == 0 || creditDen == 0 || creditNum ≥ creditDen then
    throw statusDomain
  let exact := mkRat (Int.ofNat exactNum) exactDen
  let credit := mkRat (Int.ofNat creditNum) creditDen
  let posted := Provisiond.Meter.postedDebit exact credit
  let next := Provisiond.Meter.nextCredit exact credit
  if posted < 0 || next.num < 0 || next.num.toNat ≥ next.den then
    throw statusDomain
  let out := okHeader
  let out ← pushVarNat out posted.toNat
  let out ← pushVarNat out next.num.toNat
  let out ← pushVarNat out next.den
  return out

private def handleRunwayDerive (bs : ByteArray) : Except UInt8 (Array UInt8) := do
  let (flags, pos) ← readU8 bs 6
  if (flags &&& 0xfc) != 0 then
    throw statusMalformed
  let startAtMark := (flags &&& 0x01) != 0
  let hasMark := (flags &&& 0x02) != 0
  let (nowUs, pos) ← readU64BE bs pos
  let (markUs, pos) ← readU64BE bs pos
  let (reservedSats, pos) ← readU64BE bs pos
  let (protectedSats, pos) ← readU64BE bs pos
  let (rateNum, pos) ← readVarNat bs pos
  let (rateDen, pos) ← readVarNat bs pos
  checkNoTrailing bs pos
  if !hasMark && markUs != 0 then
    throw statusMalformed
  if rateDen == 0 then
    throw statusDomain
  let params : Provisiond.Runway.Params := { startAtMark := startAtMark }
  let mark : Option Nat := if hasMark then some markUs else none
  let usable := Provisiond.Runway.usableSats reservedSats protectedSats
  let runwaySecs := Provisiond.Runway.runwaySecondsRat reservedSats protectedSats rateNum rateDen
  let runwayUntil :=
    Provisiond.Runway.runwayUntilRatUs params nowUs mark reservedSats protectedSats rateNum rateDen
  let abortDate :=
    Provisiond.Runway.abortDateRatUs params nowUs mark reservedSats protectedSats rateNum rateDen
  let routed := decide (runwayUntil ≤ nowUs)
  let verdictFlags : UInt8 :=
    (if abortDate then 0x01 else 0x00) ||| (if routed then 0x02 else 0x00)
  let out := okHeader
  let out ← pushU64BE out usable
  let out ← pushVarNat out runwaySecs
  let out ← pushVarNat out runwayUntil
  if out.size + 1 > maxFrameBytes then
    throw statusBounds
  return out.push verdictFlags

private def readExactPairs (bs : ByteArray) (pos : Nat) :
    Nat → List Rat → Except UInt8 (List Rat × Nat)
  | 0, acc => .ok (acc.reverse, pos)
  | n + 1, acc => do
    let (num, pos) ← readVarNat bs pos
    let (den, pos) ← readVarNat bs pos
    if den == 0 then
      throw statusDomain
    readExactPairs bs pos n (mkRat (Int.ofNat num) den :: acc)

private def handleMeterStream (bs : ByteArray) : Except UInt8 (Array UInt8) := do
  let (creditNum, pos) ← readVarNat bs 6
  let (creditDen, pos) ← readVarNat bs pos
  let (count, pos) ← readU16BE bs pos
  if count > maxStreamCount then
    throw statusBounds
  if creditDen == 0 || creditNum ≥ creditDen then
    throw statusDomain
  let (xs, pos) ← readExactPairs bs pos count []
  checkNoTrailing bs pos
  let r0 := mkRat (Int.ofNat creditNum) creditDen
  let ds := Provisiond.Meter.debits xs r0
  let rFinal := Provisiond.Meter.creditAfter xs r0
  if rFinal.num < 0 || rFinal.num.toNat ≥ rFinal.den then
    throw statusDomain
  let out := okHeader
  let mut out ← pushU16BE out count
  for d in ds do
    if d < 0 then
      throw statusDomain
    out ← pushVarNat out d.toNat
  out ← pushVarNat out rFinal.num.toNat
  out ← pushVarNat out rFinal.den
  return out

open Claim (RetryClass RetryDecision currentRetry retryCharge retryDecision)

private def readRetryClass : UInt8 → Except UInt8 RetryClass
  | 0x00 => .ok .storeError
  | 0x01 => .ok .lostReply
  | 0x02 => .ok .serialization
  | 0x03 => .ok .uniqueOnRepeat
  | 0x04 => .ok .superseded
  | 0x05 => .ok .lostClaimReply
  | _ => .error statusMalformed

private def retryDecisionByte : RetryDecision → UInt8
  | .repeatNow => 0x00
  | .repeatAfterPause => 0x01
  | .landed => 0x02
  | .exit => 0x03

/-- `OPS-49`: charge one failed try, then decide on what is spent with that charge. -/
private def handleRetryDecide (bs : ByteArray) : Except UInt8 (Array UInt8) := do
  let (classByte, pos) ← readU8 bs 6
  let (flags, pos) ← readU8 bs pos
  let (spentUs, pos) ← readU64BE bs pos
  let (elapsedUs, pos) ← readU64BE bs pos
  let (standbyUs, pos) ← readU64BE bs pos
  let (boundUs, pos) ← readU64BE bs pos
  checkNoTrailing bs pos
  if (flags &&& 0xfe) != 0 then
    throw statusMalformed
  let c ← readRetryClass classByte
  let spent := retryCharge currentRetry c spentUs elapsedUs standbyUs
  let decision := retryDecision currentRetry c spent boundUs (flags != 0)
  pushU64BE (okHeader.push (retryDecisionByte decision)) spent

private def evalChecked (input : ByteArray) : Except UInt8 (Array UInt8) := do
  if input.size < 6 then
    throw statusMalformed
  if input.size > maxFrameBytes then
    throw statusBounds
  if input.get! 0 != magic0 || input.get! 1 != magic1 ||
     input.get! 2 != magic2 || input.get! 3 != magic3 then
    throw statusMalformed
  if input.get! 4 != wireVersion then
    throw statusBadVersion
  let op := input.get! 5
  let out ←
    if op == opMeterStep then
      handleMeterStep input
    else if op == opRunwayDerive then
      handleRunwayDerive input
    else if op == opMeterStream then
      handleMeterStream input
    else if op == opRetryDecide then
      handleRetryDecide input
    else
      throw statusMalformed
  if out.size > maxFrameBytes then
    throw statusBounds
  return out

@[export provisiond_lean_eval]
def evalNative (input : ByteArray) : ByteArray :=
  match evalChecked input with
  | .ok out => ByteArray.mk out
  | .error status => errorFrame status

@[export provisiond_lean_panic]
def panicProbe (value : UInt8) : UInt8 :=
  if value == 0 then panic! "deliberate provisiond guard panic probe" else value

end Provisiond.GuardFfi
