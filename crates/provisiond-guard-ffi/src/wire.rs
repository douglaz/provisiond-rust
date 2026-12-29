use std::{cmp::Ordering, fmt};

pub const MAGIC: [u8; 4] = *b"PRVD";
pub const WIRE_VERSION: u8 = 1;
pub const MIN_FRAME_BYTES: usize = 6;
/// Room for two rationals of the widest PostgreSQL `numeric` magnitudes (at most 61,233 bytes
/// each, which a `u16` length also covers). `GuardFfi.lean` and `provisiond_guard.h` hold the
/// same bound.
pub const MAX_FRAME_BYTES: usize = 1_048_576;
pub const MAX_STREAM_COUNT: usize = 1024;

pub const OP_METER_STEP: u8 = 0x01;
pub const OP_RUNWAY_DERIVE: u8 = 0x02;
pub const OP_METER_STREAM: u8 = 0x03;
pub const OP_RETRY_DECIDE: u8 = 0x04;

pub const STATUS_OK: u8 = 0x00;
pub const STATUS_MALFORMED: u8 = 0x01;
pub const STATUS_DOMAIN: u8 = 0x02;
pub const STATUS_BAD_VERSION: u8 = 0x03;
pub const STATUS_BOUNDS: u8 = 0x04;

/// C shim status codes from `provisiond_guard.h`.
pub const PROVISIOND_GUARD_OK: u32 = 0;
pub const PROVISIOND_GUARD_MALFORMED: u32 = 1;
pub const PROVISIOND_GUARD_BOUNDS: u32 = 2;
pub const PROVISIOND_GUARD_PANIC_SETTING: u32 = 3;
pub const PROVISIOND_GUARD_INIT_FAILED: u32 = 4;
pub const PROVISIOND_GUARD_ALLOCATION_FAILED: u32 = 5;
pub const PROVISIOND_GUARD_OUTPUT_INVALID: u32 = 6;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Error {
    Start(u32),
    Transport(u32),
    Malformed,
    Domain,
    BadVersion,
    Bounds,
    UnexpectedResponse,
    Overflow(&'static str),
    OwnerGone,
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Start(code) => write!(f, "guard runtime startup failed with status {code}"),
            Self::Transport(code) => write!(f, "guard FFI transport failed with status {code}"),
            Self::Malformed => write!(f, "malformed guard frame or integer"),
            Self::Domain => write!(f, "guard domain invariant violated"),
            Self::BadVersion => write!(f, "unsupported guard wire version"),
            Self::Bounds => write!(f, "guard frame or stream bounds exceeded"),
            Self::UnexpectedResponse => write!(f, "unexpected guard response payload"),
            Self::Overflow(field) => write!(f, "guard output overflowed {field}"),
            Self::OwnerGone => write!(f, "guard owner thread unavailable"),
        }
    }
}

impl std::error::Error for Error {}

/// Decimal conversions work in base 10^9, the largest power of ten in a `u32` limb.
const DECIMAL_CHUNK_DIGITS: usize = 9;
const DECIMAL_CHUNK: u64 = 1_000_000_000;

/// Arbitrary-precision unsigned integer in canonical big-endian representation (no leading zero
/// bytes; `0` is represented as an empty slice).
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct BigNat {
    bytes: Vec<u8>,
}

impl Ord for BigNat {
    fn cmp(&self, other: &Self) -> Ordering {
        self.bytes
            .len()
            .cmp(&other.bytes.len())
            .then_with(|| self.bytes.cmp(&other.bytes))
    }
}

impl PartialOrd for BigNat {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl BigNat {
    pub fn zero() -> Self {
        Self { bytes: Vec::new() }
    }

    pub fn is_zero(&self) -> bool {
        self.bytes.is_empty()
    }

    pub fn as_be_bytes(&self) -> &[u8] {
        &self.bytes
    }

    pub fn from_be_bytes_canonical(bytes: &[u8]) -> Result<Self, Error> {
        if bytes.first() == Some(&0) {
            return Err(Error::Malformed);
        }
        Ok(Self {
            bytes: bytes.to_vec(),
        })
    }

    pub fn from_u64(value: u64) -> Self {
        if value == 0 {
            return Self::zero();
        }
        let raw = value.to_be_bytes();
        let start = raw.iter().position(|&b| b != 0).unwrap_or(raw.len());
        Self {
            bytes: raw[start..].to_vec(),
        }
    }

    pub fn from_u128(value: u128) -> Self {
        if value == 0 {
            return Self::zero();
        }
        let raw = value.to_be_bytes();
        let start = raw.iter().position(|&b| b != 0).unwrap_or(raw.len());
        Self {
            bytes: raw[start..].to_vec(),
        }
    }

    pub fn from_decimal(text: &str) -> Result<Self, Error> {
        if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit()) {
            return Err(Error::Malformed);
        }
        let trimmed = text.trim_start_matches('0');
        if trimmed.is_empty() {
            return Ok(Self::zero());
        }
        // Accumulate little-endian base-2^32 limbs, nine digits at a time.
        let (head, rest) = trimmed
            .as_bytes()
            .split_at(trimmed.len() % DECIMAL_CHUNK_DIGITS);
        let mut limbs: Vec<u32> = Vec::with_capacity(trimmed.len() / DECIMAL_CHUNK_DIGITS + 1);
        for chunk in std::iter::once(head).chain(rest.chunks(DECIMAL_CHUNK_DIGITS)) {
            let mut carry = chunk
                .iter()
                .fold(0u64, |value, b| value * 10 + u64::from(b - b'0'));
            for limb in &mut limbs {
                let v = u64::from(*limb) * DECIMAL_CHUNK + carry;
                *limb = v as u32;
                carry = v >> 32;
            }
            if carry > 0 {
                limbs.push(carry as u32);
            }
        }
        Ok(Self {
            bytes: limbs
                .iter()
                .rev()
                .flat_map(|limb| limb.to_be_bytes())
                .skip_while(|&b| b == 0)
                .collect(),
        })
    }

    /// The exact product, by schoolbook multiplication: meant for rate-sized factors, not for the
    /// widest magnitudes a frame can carry.
    pub fn mul(&self, other: &Self) -> Self {
        let mut bytes = vec![0u8; self.bytes.len() + other.bytes.len()];
        for (i, &a) in self.bytes.iter().enumerate().rev() {
            let mut carry = 0u32;
            for (j, &b) in other.bytes.iter().enumerate().rev() {
                let v = u32::from(a) * u32::from(b) + u32::from(bytes[i + j + 1]) + carry;
                bytes[i + j + 1] = v as u8;
                carry = v >> 8;
            }
            bytes[i] = carry as u8;
        }
        Self {
            bytes: bytes.into_iter().skip_while(|&b| b == 0).collect(),
        }
    }

    pub fn to_decimal(&self) -> String {
        if self.bytes.is_empty() {
            return "0".to_owned();
        }
        // Long division of big-endian base-2^32 limbs, nine digits at a time.
        let mut limbs: Vec<u32> = self
            .bytes
            .rchunks(4)
            .rev()
            .map(|chunk| chunk.iter().fold(0, |limb, &b| (limb << 8) | u32::from(b)))
            .collect();
        let mut chunks = Vec::with_capacity(limbs.len() * 32 / 29 + 1);
        let mut start = 0;
        while start < limbs.len() {
            let mut rem = 0u64;
            for limb in &mut limbs[start..] {
                let acc = (rem << 32) | u64::from(*limb);
                *limb = (acc / DECIMAL_CHUNK) as u32;
                rem = acc % DECIMAL_CHUNK;
            }
            chunks.push(rem);
            while limbs.get(start) == Some(&0) {
                start += 1;
            }
        }
        let mut chunks = chunks.into_iter().rev();
        let mut text = chunks.next().unwrap_or(0).to_string();
        for chunk in chunks {
            text.push_str(&format!("{chunk:0width$}", width = DECIMAL_CHUNK_DIGITS));
        }
        text
    }

    pub fn to_u64(&self) -> Result<u64, Error> {
        if self.bytes.len() > 8 {
            return Err(Error::Overflow("u64"));
        }
        let mut raw = [0u8; 8];
        let offset = 8 - self.bytes.len();
        raw[offset..].copy_from_slice(&self.bytes);
        Ok(u64::from_be_bytes(raw))
    }

    pub fn to_i64(&self) -> Result<i64, Error> {
        let v = self.to_u64().map_err(|_| Error::Overflow("i64"))?;
        i64::try_from(v).map_err(|_| Error::Overflow("i64"))
    }

    pub fn to_u128(&self) -> Result<u128, Error> {
        if self.bytes.len() > 16 {
            return Err(Error::Overflow("u128"));
        }
        let mut raw = [0u8; 16];
        let offset = 16 - self.bytes.len();
        raw[offset..].copy_from_slice(&self.bytes);
        Ok(u128::from_be_bytes(raw))
    }
}

impl fmt::Display for BigNat {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.to_decimal())
    }
}

impl From<u64> for BigNat {
    fn from(value: u64) -> Self {
        Self::from_u64(value)
    }
}

impl From<u128> for BigNat {
    fn from(value: u128) -> Self {
        Self::from_u128(value)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MeterStepRequest {
    pub exact_num: BigNat,
    pub exact_den: BigNat,
    pub credit_num: BigNat,
    pub credit_den: BigNat,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MeterStepResponse {
    pub posted_debit: BigNat,
    pub next_credit_num: BigNat,
    pub next_credit_den: BigNat,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RunwayDeriveRequest {
    start_at_mark: bool,
    pub now_us: u64,
    pub mark_us: Option<u64>,
    pub reserved_sats: u64,
    pub protected_sats: u64,
    pub rate_num: BigNat,
    pub rate_den: BigNat,
}

impl RunwayDeriveRequest {
    /// Production constructor: `LDG-33` / `ADR-0033` always enforces `start_at_mark = true`.
    pub const fn new(
        now_us: u64,
        mark_us: Option<u64>,
        reserved_sats: u64,
        protected_sats: u64,
        rate_num: BigNat,
        rate_den: BigNat,
    ) -> Self {
        Self {
            start_at_mark: true,
            now_us,
            mark_us,
            reserved_sats,
            protected_sats,
            rate_num,
            rate_den,
        }
    }

    pub const fn start_at_mark(&self) -> bool {
        self.start_at_mark
    }

    /// Test-only negative control allowing `start_at_mark = false` to verify `ADR-0033` guards.
    #[cfg(feature = "test-controls")]
    pub const fn with_start_at_mark(mut self, start_at_mark: bool) -> Self {
        self.start_at_mark = start_at_mark;
        self
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RunwayDeriveResponse {
    pub usable_sats: u64,
    pub runway_seconds: BigNat,
    pub runway_until_us: BigNat,
    pub abort_date: bool,
    pub routed: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MeterStreamRequest {
    pub credit_num: BigNat,
    pub credit_den: BigNat,
    pub exacts: Vec<(BigNat, BigNat)>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MeterStreamResponse {
    pub posted_debits: Vec<BigNat>,
    pub final_credit_num: BigNat,
    pub final_credit_den: BigNat,
}

/// `OPS-49`: what one failed try of a store loop met. `Provisiond.Claim.RetryClass` has no other
/// value, and a caller must not pass an error that is none of these.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum RetryClass {
    StoreError = 0x00,
    LostReply = 0x01,
    Serialization = 0x02,
    /// A constraint violation on a repeat, where an earlier try may have committed.
    UniqueOnRepeat = 0x03,
    Superseded = 0x04,
    LostClaimReply = 0x05,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RetryDecision {
    RepeatNow,
    /// Wait, then ask again with the pause as the time that passed.
    RepeatAfterPause,
    /// An earlier try committed the transaction.
    Landed,
    Exit,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RetryRequest {
    pub class: RetryClass,
    /// What earlier tries and pauses spent.
    pub spent_us: u64,
    /// The whole of the try, or of the pause, that just ended.
    pub elapsed_us: u64,
    /// The part of `elapsed_us` observed waiting for the synchronous standby.
    pub standby_us: u64,
    pub bound_us: u64,
    /// Only the later stop of `OPS-21`.
    pub later_stop: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RetryResponse {
    pub decision: RetryDecision,
    pub spent_us: u64,
}

fn push_var_nat(out: &mut Vec<u8>, value: &BigNat) -> Result<(), Error> {
    let bytes = value.as_be_bytes();
    let len = u16::try_from(bytes.len()).map_err(|_| Error::Bounds)?;
    if out.len() + 2 + bytes.len() > MAX_FRAME_BYTES {
        return Err(Error::Bounds);
    }
    out.extend_from_slice(&len.to_be_bytes());
    out.extend_from_slice(bytes);
    Ok(())
}

fn read_u8(buf: &[u8], pos: &mut usize) -> Result<u8, Error> {
    let b = *buf.get(*pos).ok_or(Error::UnexpectedResponse)?;
    *pos += 1;
    Ok(b)
}

fn read_u16(buf: &[u8], pos: &mut usize) -> Result<u16, Error> {
    let slice = buf.get(*pos..*pos + 2).ok_or(Error::UnexpectedResponse)?;
    *pos += 2;
    Ok(u16::from_be_bytes([slice[0], slice[1]]))
}

fn read_u64(buf: &[u8], pos: &mut usize) -> Result<u64, Error> {
    let slice = buf.get(*pos..*pos + 8).ok_or(Error::UnexpectedResponse)?;
    *pos += 8;
    Ok(u64::from_be_bytes(slice.try_into().unwrap()))
}

fn read_var_nat(buf: &[u8], pos: &mut usize) -> Result<BigNat, Error> {
    let len = usize::from(read_u16(buf, pos)?);
    let slice = buf.get(*pos..*pos + len).ok_or(Error::UnexpectedResponse)?;
    *pos += len;
    BigNat::from_be_bytes_canonical(slice).map_err(|_| Error::UnexpectedResponse)
}

fn check_response_header(buf: &[u8]) -> Result<(), Error> {
    if buf.len() < MIN_FRAME_BYTES || buf.len() > MAX_FRAME_BYTES {
        return Err(Error::UnexpectedResponse);
    }
    if buf[0..4] != MAGIC {
        return Err(Error::UnexpectedResponse);
    }
    if buf[4] != WIRE_VERSION {
        return Err(Error::BadVersion);
    }
    match buf[5] {
        STATUS_OK => Ok(()),
        status => {
            if buf.len() != MIN_FRAME_BYTES {
                return Err(Error::UnexpectedResponse);
            }
            Err(match status {
                STATUS_MALFORMED => Error::Malformed,
                STATUS_DOMAIN => Error::Domain,
                STATUS_BAD_VERSION => Error::BadVersion,
                STATUS_BOUNDS => Error::Bounds,
                _ => Error::UnexpectedResponse,
            })
        }
    }
}

pub fn encode_meter_step(req: &MeterStepRequest) -> Result<Vec<u8>, Error> {
    let mut out = Vec::with_capacity(64);
    out.extend_from_slice(&MAGIC);
    out.push(WIRE_VERSION);
    out.push(OP_METER_STEP);
    push_var_nat(&mut out, &req.exact_num)?;
    push_var_nat(&mut out, &req.exact_den)?;
    push_var_nat(&mut out, &req.credit_num)?;
    push_var_nat(&mut out, &req.credit_den)?;
    Ok(out)
}

pub fn decode_meter_step(buf: &[u8]) -> Result<MeterStepResponse, Error> {
    check_response_header(buf)?;
    let mut pos = MIN_FRAME_BYTES;
    let posted_debit = read_var_nat(buf, &mut pos)?;
    let next_credit_num = read_var_nat(buf, &mut pos)?;
    let next_credit_den = read_var_nat(buf, &mut pos)?;
    if pos != buf.len() {
        return Err(Error::UnexpectedResponse);
    }
    Ok(MeterStepResponse {
        posted_debit,
        next_credit_num,
        next_credit_den,
    })
}

pub fn encode_runway_derive(req: &RunwayDeriveRequest) -> Result<Vec<u8>, Error> {
    let mut out = Vec::with_capacity(64);
    out.extend_from_slice(&MAGIC);
    out.push(WIRE_VERSION);
    out.push(OP_RUNWAY_DERIVE);
    let flags = u8::from(req.start_at_mark) | (u8::from(req.mark_us.is_some()) << 1);
    out.push(flags);
    out.extend_from_slice(&req.now_us.to_be_bytes());
    out.extend_from_slice(&req.mark_us.unwrap_or(0).to_be_bytes());
    out.extend_from_slice(&req.reserved_sats.to_be_bytes());
    out.extend_from_slice(&req.protected_sats.to_be_bytes());
    push_var_nat(&mut out, &req.rate_num)?;
    push_var_nat(&mut out, &req.rate_den)?;
    Ok(out)
}

pub fn decode_runway_derive(buf: &[u8]) -> Result<RunwayDeriveResponse, Error> {
    check_response_header(buf)?;
    let mut pos = MIN_FRAME_BYTES;
    let usable_sats = read_u64(buf, &mut pos)?;
    let runway_seconds = read_var_nat(buf, &mut pos)?;
    let runway_until_us = read_var_nat(buf, &mut pos)?;
    let verdict_flags = read_u8(buf, &mut pos)?;
    if pos != buf.len() || (verdict_flags & 0xfc) != 0 {
        return Err(Error::UnexpectedResponse);
    }
    Ok(RunwayDeriveResponse {
        usable_sats,
        runway_seconds,
        runway_until_us,
        abort_date: (verdict_flags & 0x01) != 0,
        routed: (verdict_flags & 0x02) != 0,
    })
}

pub fn encode_retry(req: &RetryRequest) -> Vec<u8> {
    let mut out = Vec::with_capacity(40);
    out.extend_from_slice(&MAGIC);
    out.extend_from_slice(&[
        WIRE_VERSION,
        OP_RETRY_DECIDE,
        req.class as u8,
        u8::from(req.later_stop),
    ]);
    for value in [req.spent_us, req.elapsed_us, req.standby_us, req.bound_us] {
        out.extend_from_slice(&value.to_be_bytes());
    }
    out
}

pub fn decode_retry(buf: &[u8]) -> Result<RetryResponse, Error> {
    check_response_header(buf)?;
    let mut pos = MIN_FRAME_BYTES;
    let decision = match read_u8(buf, &mut pos)? {
        0x00 => RetryDecision::RepeatNow,
        0x01 => RetryDecision::RepeatAfterPause,
        0x02 => RetryDecision::Landed,
        0x03 => RetryDecision::Exit,
        _ => return Err(Error::UnexpectedResponse),
    };
    let spent_us = read_u64(buf, &mut pos)?;
    if pos != buf.len() {
        return Err(Error::UnexpectedResponse);
    }
    Ok(RetryResponse { decision, spent_us })
}

pub fn encode_meter_stream(req: &MeterStreamRequest) -> Result<Vec<u8>, Error> {
    if req.exacts.len() > MAX_STREAM_COUNT {
        return Err(Error::Bounds);
    }
    let count = u16::try_from(req.exacts.len()).map_err(|_| Error::Bounds)?;
    let mut out = Vec::with_capacity(64 + req.exacts.len() * 16);
    out.extend_from_slice(&MAGIC);
    out.push(WIRE_VERSION);
    out.push(OP_METER_STREAM);
    push_var_nat(&mut out, &req.credit_num)?;
    push_var_nat(&mut out, &req.credit_den)?;
    if out.len() + 2 > MAX_FRAME_BYTES {
        return Err(Error::Bounds);
    }
    out.extend_from_slice(&count.to_be_bytes());
    for (num, den) in &req.exacts {
        push_var_nat(&mut out, num)?;
        push_var_nat(&mut out, den)?;
    }
    Ok(out)
}

pub fn decode_meter_stream(buf: &[u8]) -> Result<MeterStreamResponse, Error> {
    check_response_header(buf)?;
    let mut pos = MIN_FRAME_BYTES;
    let count = usize::from(read_u16(buf, &mut pos)?);
    if count > MAX_STREAM_COUNT {
        return Err(Error::UnexpectedResponse);
    }
    let mut posted_debits = Vec::with_capacity(count);
    for _ in 0..count {
        posted_debits.push(read_var_nat(buf, &mut pos)?);
    }
    let final_credit_num = read_var_nat(buf, &mut pos)?;
    let final_credit_den = read_var_nat(buf, &mut pos)?;
    if pos != buf.len() {
        return Err(Error::UnexpectedResponse);
    }
    Ok(MeterStreamResponse {
        posted_debits,
        final_credit_num,
        final_credit_den,
    })
}
