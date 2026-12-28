use provisiond_guard_ffi::{
    BigNat, Error, MeterStepRequest, MeterStreamRequest, RetryClass, RetryDecision, RetryRequest,
    RetryResponse, RunwayDeriveRequest, derive_runway, derive_runway_async, meter_step,
    meter_step_async, meter_stream, retry_async, wire::encode_meter_step,
};
use std::cmp::Ordering;

/// Independent arbitrary-precision unsigned integer (base 2^32 little-endian limbs) used only as
/// a differential reference oracle against Lean's exact `Rat` and `Nat` implementations.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
struct RefUint {
    limbs: Vec<u32>,
}

impl RefUint {
    fn zero() -> Self {
        Self { limbs: Vec::new() }
    }

    fn one() -> Self {
        Self { limbs: vec![1] }
    }

    fn from_u64(v: u64) -> Self {
        if v == 0 {
            return Self::zero();
        }
        let lo = v as u32;
        let hi = (v >> 32) as u32;
        if hi == 0 {
            Self { limbs: vec![lo] }
        } else {
            Self {
                limbs: vec![lo, hi],
            }
        }
    }

    fn from_u128(v: u128) -> Self {
        let mut limbs = Vec::new();
        let mut cur = v;
        while cur > 0 {
            limbs.push(cur as u32);
            cur >>= 32;
        }
        Self { limbs }
    }

    fn from_decimal(s: &str) -> Self {
        let mut acc = Self::zero();
        for b in s.bytes() {
            assert!(b.is_ascii_digit());
            acc = acc.mul_u32(10).add(&Self::from_u64(u64::from(b - b'0')));
        }
        acc
    }

    fn normalize(&mut self) {
        while self.limbs.last() == Some(&0) {
            self.limbs.pop();
        }
    }

    fn is_zero(&self) -> bool {
        self.limbs.is_empty()
    }

    fn to_bignat(&self) -> BigNat {
        if self.is_zero() {
            return BigNat::zero();
        }
        let mut be = Vec::with_capacity(self.limbs.len() * 4);
        for &limb in self.limbs.iter().rev() {
            be.extend_from_slice(&limb.to_be_bytes());
        }
        let start = be.iter().position(|&b| b != 0).unwrap_or(be.len());
        BigNat::from_be_bytes_canonical(&be[start..]).expect("canonical")
    }

    fn add(&self, other: &Self) -> Self {
        let len = self.limbs.len().max(other.limbs.len());
        let mut out = Vec::with_capacity(len + 1);
        let mut carry = 0u64;
        for i in 0..len {
            let a = u64::from(*self.limbs.get(i).unwrap_or(&0));
            let b = u64::from(*other.limbs.get(i).unwrap_or(&0));
            let sum = a + b + carry;
            out.push(sum as u32);
            carry = sum >> 32;
        }
        if carry > 0 {
            out.push(carry as u32);
        }
        let mut res = Self { limbs: out };
        res.normalize();
        res
    }

    fn sub(&self, other: &Self) -> Self {
        assert!(self >= other, "RefUint underflow");
        let mut out = Vec::with_capacity(self.limbs.len());
        let mut borrow = 0i64;
        for i in 0..self.limbs.len() {
            let a = i64::from(self.limbs[i]);
            let b = i64::from(*other.limbs.get(i).unwrap_or(&0));
            let mut diff = a - b - borrow;
            if diff < 0 {
                diff += 1i64 << 32;
                borrow = 1;
            } else {
                borrow = 0;
            }
            out.push(diff as u32);
        }
        assert_eq!(borrow, 0);
        let mut res = Self { limbs: out };
        res.normalize();
        res
    }

    fn mul_u32(&self, rhs: u32) -> Self {
        if self.is_zero() || rhs == 0 {
            return Self::zero();
        }
        let mut out = Vec::with_capacity(self.limbs.len() + 1);
        let mut carry = 0u64;
        let rhs = u64::from(rhs);
        for &limb in &self.limbs {
            let prod = u64::from(limb) * rhs + carry;
            out.push(prod as u32);
            carry = prod >> 32;
        }
        if carry > 0 {
            out.push(carry as u32);
        }
        Self { limbs: out }
    }

    fn mul(&self, other: &Self) -> Self {
        if self.is_zero() || other.is_zero() {
            return Self::zero();
        }
        let mut out = vec![0u32; self.limbs.len() + other.limbs.len()];
        for (i, &a) in self.limbs.iter().enumerate() {
            let mut carry = 0u64;
            for (j, &b) in other.limbs.iter().enumerate() {
                let prod = u64::from(a) * u64::from(b) + u64::from(out[i + j]) + carry;
                out[i + j] = prod as u32;
                carry = prod >> 32;
            }
            out[i + other.limbs.len()] = carry as u32;
        }
        let mut res = Self { limbs: out };
        res.normalize();
        res
    }

    fn bit_len(&self) -> usize {
        match self.limbs.last() {
            None => 0,
            Some(&top) => (self.limbs.len() - 1) * 32 + (32 - top.leading_zeros() as usize),
        }
    }

    fn bit(&self, idx: usize) -> bool {
        let limb = idx / 32;
        let shift = idx % 32;
        self.limbs
            .get(limb)
            .is_some_and(|&v| ((v >> shift) & 1) != 0)
    }

    fn set_bit(&mut self, idx: usize) {
        let limb = idx / 32;
        let shift = idx % 32;
        if self.limbs.len() <= limb {
            self.limbs.resize(limb + 1, 0);
        }
        self.limbs[limb] |= 1u32 << shift;
    }

    fn shl1_with_bit(&mut self, low: bool) {
        let mut carry = u32::from(low);
        for limb in &mut self.limbs {
            let next_carry = *limb >> 31;
            *limb = (*limb << 1) | carry;
            carry = next_carry;
        }
        if carry != 0 {
            self.limbs.push(carry);
        }
    }

    fn div_rem(&self, divisor: &Self) -> (Self, Self) {
        assert!(!divisor.is_zero(), "division by zero");
        if self < divisor {
            return (Self::zero(), self.clone());
        }
        let mut q = Self::zero();
        let mut r = Self::zero();
        for idx in (0..self.bit_len()).rev() {
            r.shl1_with_bit(self.bit(idx));
            if &r >= divisor {
                r = r.sub(divisor);
                q.set_bit(idx);
            }
        }
        q.normalize();
        r.normalize();
        (q, r)
    }

    fn gcd(mut a: Self, mut b: Self) -> Self {
        while !b.is_zero() {
            let (_, r) = a.div_rem(&b);
            a = b;
            b = r;
        }
        a
    }
}

impl Ord for RefUint {
    fn cmp(&self, other: &Self) -> Ordering {
        self.limbs
            .len()
            .cmp(&other.limbs.len())
            .then_with(|| self.limbs.iter().rev().cmp(other.limbs.iter().rev()))
    }
}

impl PartialOrd for RefUint {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Exact reference matching `LDG-38` SQL CTE + `provisiond.reduced_credit` Euclidean GCD.
fn ref_meter_step(
    exact_num: &RefUint,
    exact_den: &RefUint,
    credit_num: &RefUint,
    credit_den: &RefUint,
) -> (RefUint, RefUint, RefUint) {
    assert!(!exact_den.is_zero() && !credit_den.is_zero() && credit_num < credit_den);
    let d1 = exact_den.mul(credit_den);
    let exact_scaled = exact_num.mul(credit_den);
    let credit_scaled = credit_num.mul(exact_den);
    let (posted, raw_next_num) = if exact_scaled <= credit_scaled {
        (RefUint::zero(), credit_scaled.sub(&exact_scaled))
    } else {
        let n1 = exact_scaled.sub(&credit_scaled);
        let (q, rem) = n1.div_rem(&d1);
        let posted = if rem.is_zero() {
            q
        } else {
            q.add(&RefUint::one())
        };
        let raw_next = posted.mul(&d1).sub(&n1);
        (posted, raw_next)
    };
    let g = RefUint::gcd(raw_next_num.clone(), d1.clone());
    let (next_num, rem_n) = raw_next_num.div_rem(&g);
    let (next_den, rem_d) = d1.div_rem(&g);
    assert!(rem_n.is_zero() && rem_d.is_zero());
    assert!(next_num < next_den);
    (posted, next_num, next_den)
}

/// A runway request at a rate that fits `u64`.
fn runway(
    now_us: u64,
    mark_us: Option<u64>,
    reserved_sats: u64,
    protected_sats: u64,
    rate_num: u64,
    rate_den: u64,
) -> RunwayDeriveRequest {
    RunwayDeriveRequest::new(
        now_us,
        mark_us,
        reserved_sats,
        protected_sats,
        BigNat::from_u64(rate_num),
        BigNat::from_u64(rate_den),
    )
}

/// Exact reference matching `LDG-33` / `LDG-16` / `OPS-41` SQL expressions.
fn ref_runway_derive(
    start_at_mark: bool,
    now_us: u64,
    mark_us: Option<u64>,
    reserved_sats: u64,
    protected_sats: u64,
    rate_num: &RefUint,
    rate_den: &RefUint,
) -> (u64, RefUint, RefUint, bool, bool) {
    assert!(!rate_den.is_zero());
    let usable = reserved_sats.saturating_sub(protected_sats);
    let runway_secs = if rate_num.is_zero() {
        RefUint::zero()
    } else {
        let num = RefUint::from_u64(usable).mul(rate_den);
        num.div_rem(rate_num).0
    };
    let start_us = if start_at_mark {
        mark_us.map_or(now_us, |m| now_us.max(m))
    } else {
        now_us
    };
    let runway_until_us =
        RefUint::from_u64(start_us).add(&runway_secs.mul(&RefUint::from_u64(1_000_000)));
    let now_ref = RefUint::from_u64(now_us);
    let abort_date = runway_until_us > now_ref;
    let routed = runway_until_us <= now_ref;
    (usable, runway_secs, runway_until_us, abort_date, routed)
}

/// Deterministic SplitMix64 PRNG for reproducible 20,000+ differential test cases.
struct Rng(u64);

impl Rng {
    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }

    fn range(&mut self, upper_exclusive: u64) -> u64 {
        self.next_u64() % upper_exclusive
    }

    fn random_uint(&mut self, max_limbs: usize) -> RefUint {
        let n = 1 + (self.next_u64() as usize % max_limbs);
        let mut limbs = Vec::with_capacity(n);
        for _ in 0..n {
            limbs.push(self.next_u64() as u32);
        }
        let mut u = RefUint { limbs };
        u.normalize();
        u
    }
}

fn check_meter_case(
    exact_num: &RefUint,
    exact_den: &RefUint,
    credit_num: &RefUint,
    credit_den: &RefUint,
    label: &str,
) {
    let req = MeterStepRequest {
        exact_num: exact_num.to_bignat(),
        exact_den: exact_den.to_bignat(),
        credit_num: credit_num.to_bignat(),
        credit_den: credit_den.to_bignat(),
    };
    let actual = meter_step(&req).unwrap_or_else(|e| panic!("{label}: meter_step failed: {e}"));
    let (exp_posted, exp_num, exp_den) =
        ref_meter_step(exact_num, exact_den, credit_num, credit_den);
    assert_eq!(
        actual.posted_debit,
        exp_posted.to_bignat(),
        "{label}: posted_debit mismatch"
    );
    assert_eq!(
        actual.next_credit_num,
        exp_num.to_bignat(),
        "{label}: next_credit_num mismatch"
    );
    assert_eq!(
        actual.next_credit_den,
        exp_den.to_bignat(),
        "{label}: next_credit_den mismatch"
    );
    assert!(
        actual.next_credit_num < actual.next_credit_den,
        "{label}: 0 <= r' < 1 invariant violated"
    );
    assert_eq!(
        actual.next_credit_num.to_decimal(),
        BigNat::from_decimal(&actual.next_credit_num.to_decimal())
            .unwrap()
            .to_decimal(),
        "{label}: decimal round-trip"
    );
}

#[test]
fn meter_step_differential_10000_plus_cases() {
    // 1. Targeted adversarial & boundary cases
    let adversarial: Vec<(RefUint, RefUint, RefUint, RefUint, &str)> = vec![
        (
            RefUint::zero(),
            RefUint::one(),
            RefUint::zero(),
            RefUint::one(),
            "zero exact, zero credit",
        ),
        (
            RefUint::from_u64(42),
            RefUint::one(),
            RefUint::zero(),
            RefUint::one(),
            "exact integer 42",
        ),
        (
            RefUint::from_u64(1),
            RefUint::from_u64(1_000_000),
            RefUint::from_u64(999_999),
            RefUint::from_u64(1_000_000),
            "tiny increment exact < r (exact - r in (-1, 0))",
        ),
        (
            RefUint::from_u64(5),
            RefUint::from_u64(12),
            RefUint::from_u64(5),
            RefUint::from_u64(12),
            "exact == r yields posted 0 and credit 0/1",
        ),
        (
            RefUint::from_u64(17),
            RefUint::from_u64(1_000_000_007),
            RefUint::from_u64(999_999_936),
            RefUint::from_u64(999_999_937),
            "large prime denominators",
        ),
        (
            RefUint::from_u128(3_600_000_000u128 * 123_456_789),
            RefUint::from_u128(2_592_000u128 * 1_000_000),
            RefUint::from_u64(1_295_999),
            RefUint::from_u64(2_592_000),
            "EUR monthly rate denominator",
        ),
        // 40+ digit arbitrary precision exceeding u128::MAX (~3.4e38)
        (
            RefUint::from_decimal("123456789012345678901234567890123456789012345"),
            RefUint::from_decimal("98765432109876543210987654321098765432109"),
            RefUint::from_decimal("11111111111111111111111111111111111111111"),
            RefUint::from_decimal("99999999999999999999999999999999999999997"),
            "45-digit arbitrary precision exceeding u128",
        ),
        (
            RefUint::from_decimal("1"),
            RefUint::from_decimal("999999999999999999999999999999999999999999999"),
            RefUint::from_decimal("999999999999999999999999999999999999999999998"),
            RefUint::from_decimal("999999999999999999999999999999999999999999999"),
            "45-digit tiny exact < r",
        ),
    ];
    for (en, ed, cn, cd, label) in &adversarial {
        check_meter_case(en, ed, cn, cd, label);
    }

    // 2. Period-boundary reset property (`reset_never_charges_less`): posted(x, r) <= posted(x, 0)
    let mut rng = Rng(0x2026_1222_0001);
    for i in 0..10_500u32 {
        let (en, ed, cn, cd) = match i % 5 {
            0 => {
                // Small fractions with frequent exact < r and exact == r hits
                let d1 = RefUint::from_u64(1 + rng.range(64));
                let n1 = RefUint::from_u64(rng.range(128));
                let d2 = RefUint::from_u64(1 + rng.range(64));
                let n2 = RefUint::from_u64(rng.range(d2.limbs[0] as u64));
                (n1, d1, n2, d2)
            }
            1 => {
                // Realistic microsecond * rational EUR pricing denominators
                let micros = rng.range(86_400_000_000);
                let rate_num = 1 + rng.range(10_000_000);
                let rate_den = 1 + rng.range(10_000_000);
                let n1 = RefUint::from_u128(u128::from(micros) * u128::from(rate_num));
                let d1 = RefUint::from_u128(u128::from(rate_den) * 1_000_000);
                let d2 = RefUint::from_u64(1 + rng.range(1_000_000_000));
                let n2 = RefUint::from_u64(rng.range(1_000_000_000)).div_rem(&d2).1;
                (n1, d1, n2, d2)
            }
            2 => {
                // Large 64-bit / prime denominators
                let primes = [999_999_937u64, 1_000_000_007, 1_000_000_009, 2_592_000];
                let d1 = RefUint::from_u64(primes[(i as usize) % primes.len()]);
                let n1 = RefUint::from_u64(rng.next_u64());
                let d2 = RefUint::from_u64(primes[((i as usize) + 1) % primes.len()]);
                let n2 = RefUint::from_u64(rng.range(primes[((i as usize) + 1) % primes.len()]));
                (n1, d1, n2, d2)
            }
            3 => {
                // Tiny sub-satoshi increments where exact < r frequently
                let d = 10 + rng.range(1_000_000);
                let n1 = RefUint::from_u64(rng.range(d));
                let n2 = RefUint::from_u64(rng.range(d));
                (n1, RefUint::from_u64(d), n2, RefUint::from_u64(d))
            }
            _ => {
                // Arbitrary-precision multi-limb (> u128, up to ~48 decimal digits)
                let en = rng.random_uint(5);
                let mut ed = rng.random_uint(5);
                if ed.is_zero() {
                    ed = RefUint::one();
                }
                let mut cd = rng.random_uint(5);
                if cd.is_zero() {
                    cd = RefUint::one();
                }
                let cn = rng.random_uint(5).div_rem(&cd).1;
                (en, ed, cn, cd)
            }
        };
        check_meter_case(&en, &ed, &cn, &cd, &format!("meter_case_{i}"));

        if i < 200 {
            let with_credit = meter_step(&MeterStepRequest {
                exact_num: en.to_bignat(),
                exact_den: ed.to_bignat(),
                credit_num: cn.to_bignat(),
                credit_den: cd.to_bignat(),
            })
            .unwrap();
            let after_reset = meter_step(&MeterStepRequest {
                exact_num: en.to_bignat(),
                exact_den: ed.to_bignat(),
                credit_num: BigNat::zero(),
                credit_den: BigNat::from_u64(1),
            })
            .unwrap();
            assert!(
                with_credit.posted_debit <= after_reset.posted_debit,
                "reset_never_charges_less violated at case {i}"
            );
        }
    }
}

/// `head`, then `count` copies of `fill`, then `tail`, as a decimal integer.
fn decimal(head: &str, fill: &str, count: usize, tail: &str) -> BigNat {
    BigNat::from_decimal(&format!("{head}{}{tail}", fill.repeat(count))).expect("decimal digits")
}

#[test]
fn meter_step_carries_credits_as_wide_as_postgres_numeric() {
    // (label, credit numerator, credit denominator, posted debit, next numerator), one 1/2 satoshi
    // increment each. Every fraction is reduced: its numerator ends in 1 or 9 over a power of ten.
    let cases = [
        (
            "(10^80000 + 1) / 10^80001",
            decimal("1", "0", 79_999, "1"),
            decimal("1", "0", 80_001, ""),
            1,
            decimal("6", "0", 79_999, "1"),
        ),
        (
            "(10^131071 - 1) / 10^131071, the widest integers numeric stores",
            decimal("", "9", 131_071, ""),
            decimal("1", "0", 131_071, ""),
            0,
            decimal("4", "9", 131_070, ""),
        ),
    ];
    for (label, credit_num, credit_den, posted, next_num) in cases {
        let request = MeterStepRequest {
            exact_num: BigNat::from_u64(1),
            exact_den: BigNat::from_u64(2),
            credit_num,
            credit_den: credit_den.clone(),
        };
        let frame = encode_meter_step(&request).expect(label);
        assert!(frame.len() > 65_536, "{label}: {} bytes", frame.len());
        let reply = meter_step(&request).expect(label);
        assert_eq!(reply.posted_debit, BigNat::from_u64(posted), "{label}");
        assert!(reply.next_credit_num == next_num, "{label}: numerator");
        assert!(reply.next_credit_den == credit_den, "{label}: denominator");
    }
}

#[test]
fn meter_step_can_return_a_credit_wider_than_postgres_numeric() {
    // 1 - (2/3 - 1/n) = (n + 3) / 3n for n = 10^131072 - 2: 3n has 131,073 digits.
    let reply = meter_step(&MeterStepRequest {
        exact_num: BigNat::from_u64(2),
        exact_den: BigNat::from_u64(3),
        credit_num: BigNat::from_u64(1),
        credit_den: decimal("", "9", 131_071, "8"),
    })
    .unwrap();
    assert_eq!(reply.posted_debit, BigNat::from_u64(1));
    assert!(reply.next_credit_num == decimal("1", "0", 131_071, "1"));
    assert!(reply.next_credit_den == decimal("2", "9", 131_071, "4"));
}

/// A random integer in `2^64..2^128`.
fn past_u64(rng: &mut Rng) -> RefUint {
    let high = 1 + rng.next_u64() / 2;
    RefUint::from_u128((u128::from(high) << 64) | u128::from(rng.next_u64()))
}

#[test]
fn meter_step_takes_rates_past_u64() {
    // A valid bigint rate, 8_999_999_999_999_999_999/1, at one cent an hour plus 10%, for 3 hours.
    let reply = meter_step(&MeterStepRequest {
        exact_num: decimal("98999999999999999989", "", 0, "")
            .mul(&BigNat::from_u64(10_800_000_000)),
        exact_den: BigNat::from_u64(36_000).mul(&BigNat::from_u64(1_000_000)),
        credit_num: BigNat::zero(),
        credit_den: BigNat::from_u64(1),
    })
    .unwrap();
    assert_eq!(reply.posted_debit.to_decimal(), "29699999999999999997");
    assert_eq!(reply.next_credit_num, BigNat::from_u64(3));
    assert_eq!(reply.next_credit_den, BigNat::from_u64(10));

    let mut rng = Rng(0x2026_1224_0004);
    for i in 0..600 {
        let (rate_num, rate_den) = match i % 3 {
            0 => (past_u64(&mut rng), past_u64(&mut rng)),
            1 => (
                past_u64(&mut rng),
                RefUint::from_u64(1 + rng.range(1 << 40)),
            ),
            _ => (RefUint::from_u64(rng.next_u64()), past_u64(&mut rng)),
        };
        let micros = RefUint::from_u64(rng.range(2_678_400_000_000));
        let million = RefUint::from_u64(1_000_000);
        let (exact_num, exact_den) = (rate_num.mul(&micros), rate_den.mul(&million));
        let request = MeterStepRequest {
            exact_num: rate_num.to_bignat().mul(&micros.to_bignat()),
            exact_den: rate_den.to_bignat().mul(&million.to_bignat()),
            credit_num: BigNat::from_u64(1),
            credit_den: BigNat::from_u64(3),
        };
        assert_eq!(request.exact_num, exact_num.to_bignat(), "case {i}");
        assert_eq!(request.exact_den, exact_den.to_bignat(), "case {i}");
        let (posted, num, den) = ref_meter_step(
            &exact_num,
            &exact_den,
            &RefUint::one(),
            &RefUint::from_u64(3),
        );
        let reply = meter_step(&request).unwrap();
        assert_eq!(reply.posted_debit, posted.to_bignat(), "case {i}");
        assert_eq!(reply.next_credit_num, num.to_bignat(), "case {i}");
        assert_eq!(reply.next_credit_den, den.to_bignat(), "case {i}");
    }
}

#[test]
fn runway_takes_rates_as_wide_as_postgres_numeric() {
    let widest = decimal("", "9", 131_072, "");
    // Equal parts make one satoshi per second.
    let one = derive_runway(&RunwayDeriveRequest::new(
        0,
        None,
        7,
        2,
        widest.clone(),
        widest,
    ))
    .unwrap();
    assert_eq!(one.runway_seconds, BigNat::from_u64(5));
    assert!(one.abort_date);
    // A runway wider than one length-prefixed integer is refused, not truncated.
    let den = BigNat::from_be_bytes_canonical(&[0xff; 65_535]).unwrap();
    assert_eq!(
        derive_runway(&RunwayDeriveRequest::new(
            0,
            None,
            u64::MAX,
            0,
            BigNat::from_u64(1),
            den
        )),
        Err(Error::Bounds)
    );
}

#[test]
fn decimal_conversions_match_the_reference_across_chunk_and_limb_edges() {
    let mut rng = Rng(0xdec1_0003);
    for digits in 1..=60 {
        for fill in ["0", "9", "random"] {
            let text: String = (0..digits)
                .map(|i| match fill {
                    "random" => char::from(b'0' + rng.range(10) as u8),
                    _ if i == 0 => '1',
                    _ => char::from(fill.as_bytes()[0]),
                })
                .collect();
            let value = BigNat::from_decimal(&text).unwrap();
            assert_eq!(value, RefUint::from_decimal(&text).to_bignat(), "{text}");
            let canonical = text.trim_start_matches('0');
            let canonical = if canonical.is_empty() { "0" } else { canonical };
            assert_eq!(value.to_decimal(), canonical);
        }
    }
}

#[test]
fn meter_stream_debits_sum_is_ceil_and_subdivision_invariant() {
    let mut rng = Rng(0x57ea_0002);
    for trial in 0..30 {
        let len = if trial == 0 {
            100
        } else {
            1 + (rng.next_u64() as usize % 80)
        };
        let mut exacts_ref = Vec::with_capacity(len);
        let mut exacts_req = Vec::with_capacity(len);
        for _ in 0..len {
            let den = RefUint::from_u64(1 + rng.range(100_000));
            let num = RefUint::from_u64(rng.range(500_000));
            exacts_req.push((num.to_bignat(), den.to_bignat()));
            exacts_ref.push((num, den));
        }

        let stream_resp = meter_stream(&MeterStreamRequest {
            credit_num: BigNat::zero(),
            credit_den: BigNat::from_u64(1),
            exacts: exacts_req.clone(),
        })
        .expect("meter_stream");
        assert_eq!(stream_resp.posted_debits.len(), len);

        // Compare step-by-step against reference and accumulate exact rational sum.
        let mut cur_cn = RefUint::zero();
        let mut cur_cd = RefUint::one();
        let mut sum_debits = RefUint::zero();
        let mut sum_num = RefUint::zero();
        let mut sum_den = RefUint::one();
        for (idx, (en, ed)) in exacts_ref.iter().enumerate() {
            let (posted, next_cn, next_cd) = ref_meter_step(en, ed, &cur_cn, &cur_cd);
            assert_eq!(
                stream_resp.posted_debits[idx],
                posted.to_bignat(),
                "trial {trial} step {idx}"
            );
            sum_debits = sum_debits.add(&posted);
            // sum_num/sum_den + en/ed, reduced by gcd to keep limbs small
            let new_num = sum_num.mul(ed).add(&en.mul(&sum_den));
            let new_den = sum_den.mul(ed);
            let g = RefUint::gcd(new_num.clone(), new_den.clone());
            sum_num = new_num.div_rem(&g).0;
            sum_den = new_den.div_rem(&g).0;
            cur_cn = next_cn;
            cur_cd = next_cd;
        }
        assert_eq!(stream_resp.final_credit_num, cur_cn.to_bignat());
        assert_eq!(stream_resp.final_credit_den, cur_cd.to_bignat());

        // `Provisiond.Meter.debits_sum_is_ceil`: starting from r0 = 0, sum(debits) == ceil(sum(exacts))
        let (q, rem) = sum_num.div_rem(&sum_den);
        let ceil_sum = if rem.is_zero() {
            q
        } else {
            q.add(&RefUint::one())
        };
        assert_eq!(
            sum_debits, ceil_sum,
            "debits_sum_is_ceil failed on trial {trial}"
        );
    }

    // Subdivision invariance: splitting 1000/7 into 1, 7, 31, and 100 equal pieces gives the exact
    // same cumulative debit and final credit.
    let single = meter_step(&MeterStepRequest {
        exact_num: BigNat::from_u64(1000),
        exact_den: BigNat::from_u64(7),
        credit_num: BigNat::zero(),
        credit_den: BigNat::from_u64(1),
    })
    .unwrap();
    for pieces in [7u64, 31, 100] {
        let exacts = vec![(BigNat::from_u64(1000), BigNat::from_u64(7 * pieces)); pieces as usize];
        let resp = meter_stream(&MeterStreamRequest {
            credit_num: BigNat::zero(),
            credit_den: BigNat::from_u64(1),
            exacts,
        })
        .unwrap();
        let total: u64 = resp.posted_debits.iter().map(|d| d.to_u64().unwrap()).sum();
        assert_eq!(total, single.posted_debit.to_u64().unwrap());
        assert_eq!(resp.final_credit_num, single.next_credit_num);
        assert_eq!(resp.final_credit_den, single.next_credit_den);
    }
}

#[test]
fn meter_domain_error_controls() {
    let cases = [
        // exact_den == 0
        (1u64, 0u64, 0u64, 1u64),
        // credit_den == 0
        (1, 1, 0, 0),
        // credit_num == credit_den (r == 1)
        (1, 2, 1, 1),
        (1, 2, 5, 5),
        // credit_num > credit_den (r > 1)
        (1, 2, 2, 1),
        (0, 1, 99, 10),
    ];
    for (en, ed, cn, cd) in cases {
        let err = meter_step(&MeterStepRequest {
            exact_num: BigNat::from_u64(en),
            exact_den: BigNat::from_u64(ed),
            credit_num: BigNat::from_u64(cn),
            credit_den: BigNat::from_u64(cd),
        })
        .expect_err("expected domain error");
        assert_eq!(err, Error::Domain, "case ({en}/{ed}, {cn}/{cd})");
    }

    // Stream domain and bounds controls
    assert_eq!(
        meter_stream(&MeterStreamRequest {
            credit_num: BigNat::from_u64(1),
            credit_den: BigNat::from_u64(1),
            exacts: vec![(BigNat::from_u64(1), BigNat::from_u64(2))],
        }),
        Err(Error::Domain)
    );
    assert_eq!(
        meter_stream(&MeterStreamRequest {
            credit_num: BigNat::zero(),
            credit_den: BigNat::from_u64(1),
            exacts: vec![
                (BigNat::from_u64(1), BigNat::from_u64(2)),
                (BigNat::from_u64(1), BigNat::zero()),
            ],
        }),
        Err(Error::Domain)
    );
    assert_eq!(
        meter_stream(&MeterStreamRequest {
            credit_num: BigNat::zero(),
            credit_den: BigNat::from_u64(1),
            exacts: vec![(BigNat::zero(), BigNat::from_u64(1)); 1025],
        }),
        Err(Error::Bounds)
    );
}

#[test]
fn runway_derive_differential_10000_plus_cases() {
    // 1. Explicit OPS-41 loop regression (`Provisiond.Runway.abortSats_admits_loop`):
    //    reserved=1, prot=0, rate=2/1 -> usable=1, runway_seconds=0, routed=true, abort_date=false.
    let ops41 = derive_runway(&runway(0, None, 1, 0, 2, 1)).unwrap();
    assert_eq!(ops41.usable_sats, 1);
    assert_eq!(ops41.runway_seconds, BigNat::zero());
    assert_eq!(ops41.runway_until_us, BigNat::zero());
    assert!(ops41.routed);
    assert!(!ops41.abort_date);

    // 2. Sub-second `mark > now` (`ADR-0033` prepaid unit interior with usable == 0):
    //    `now = 1_700_000_000_000_000`, `mark = now + 500_000` (+0.5s), usable = 0.
    let now = 1_700_000_000_000_000u64;
    let subsec = derive_runway(&runway(now, Some(now + 500_000), 100, 100, 5, 1)).unwrap();
    assert_eq!(subsec.usable_sats, 0);
    assert_eq!(subsec.runway_seconds, BigNat::zero());
    assert_eq!(subsec.runway_until_us, BigNat::from_u64(now + 500_000));
    assert!(subsec.abort_date);
    assert!(!subsec.routed);

    // 3. Domain error: rate_den == 0
    assert_eq!(
        derive_runway(&runway(now, None, 100, 0, 1, 0)),
        Err(Error::Domain)
    );

    // 4. High-value u64 * u64 overflow-free VarNat check
    let huge = derive_runway(&runway(u64::MAX, Some(u64::MAX), u64::MAX, 0, 1, u64::MAX)).unwrap();
    let (exp_u, exp_s, exp_until, exp_abort, exp_routed) = ref_runway_derive(
        true,
        u64::MAX,
        Some(u64::MAX),
        u64::MAX,
        0,
        &RefUint::one(),
        &RefUint::from_u64(u64::MAX),
    );
    assert_eq!(huge.usable_sats, exp_u);
    assert_eq!(huge.runway_seconds, exp_s.to_bignat());
    assert_eq!(huge.runway_until_us, exp_until.to_bignat());
    assert_eq!(huge.abort_date, exp_abort);
    assert_eq!(huge.routed, exp_routed);

    // 5. 10,500 randomized cases covering mark None/<now/==now/>now (including sub-second),
    //    reserved <= prot, rate_num == 0, fractional rates, rates past u64, and high reserves.
    let mut rng = Rng(0x2026_1222_0002);
    for i in 0..10_500u32 {
        let now_us = 1_700_000_000_000_000u64.wrapping_add(rng.range(100_000_000_000_000));
        let mark_us = match i % 5 {
            0 => None,
            1 => Some(now_us.saturating_sub(1 + rng.range(10_000_000_000))),
            2 => Some(now_us),
            3 => Some(now_us.saturating_add(1 + rng.range(999_999))), // sub-second mark > now
            _ => Some(now_us.saturating_add(1_000_000 + rng.range(86_400_000_000))),
        };
        let (reserved, protected) = match i % 4 {
            0 => {
                let p = rng.range(10_000_000);
                (rng.range(p + 1), p) // reserved <= protected
            }
            1 => (rng.range(100), 0), // small reserves (OPS-41 boundary)
            2 => (rng.range(100_000_000_000_000), rng.range(1_000_000)), // up to 10^14 sats
            _ => (rng.range(10_000_000), rng.range(10_000_000)),
        };
        let small = RefUint::from_u64;
        let (rate_num, rate_den) = match i % 9 {
            0 => (small(0), small(1 + rng.range(1000))), // zero rate
            1 => (small(1 + rng.range(10)), small(1)),   // whole sat/s
            2 => (small(1), small(1 + rng.range(86_400))), // fractional < 1 sat/s
            3 => (small(1 + rng.range(100_000)), small(2_592_000)), // EUR monthly denominator
            4 => (small(1 + rng.range(10_000)), small(1 + rng.range(1000))), // general rational
            5 => (
                small(1 + rng.next_u64() % 1_000_000_000),
                small(1 + rng.next_u64() % 1_000_000_000),
            ),
            6 => (past_u64(&mut rng), past_u64(&mut rng)),
            7 => (past_u64(&mut rng), small(1 + rng.next_u64() / 2)),
            _ => (small(1 + rng.next_u64() / 2), past_u64(&mut rng)),
        };

        let req = RunwayDeriveRequest::new(
            now_us,
            mark_us,
            reserved,
            protected,
            rate_num.to_bignat(),
            rate_den.to_bignat(),
        );
        let actual = derive_runway(&req).unwrap_or_else(|e| panic!("runway_case_{i}: {e}"));
        let (exp_u, exp_s, exp_until, exp_abort, exp_routed) = ref_runway_derive(
            true, now_us, mark_us, reserved, protected, &rate_num, &rate_den,
        );
        assert_eq!(actual.usable_sats, exp_u, "runway_case_{i}: usable_sats");
        assert_eq!(
            actual.runway_seconds,
            exp_s.to_bignat(),
            "runway_case_{i}: runway_seconds"
        );
        assert_eq!(
            actual.runway_until_us,
            exp_until.to_bignat(),
            "runway_case_{i}: runway_until_us"
        );
        assert_eq!(actual.abort_date, exp_abort, "runway_case_{i}: abort_date");
        assert_eq!(actual.routed, exp_routed, "runway_case_{i}: routed");
        assert_eq!(
            actual.abort_date, !actual.routed,
            "runway_case_{i}: abort_date and routed must partition"
        );
    }
}

#[cfg(feature = "test-controls")]
#[test]
fn runway_negative_control_start_at_mark_false() {
    let now = 1_750_000_000_000_000u64;
    let delta = 3_600_000_000u64; // 1 hour prepaid unit remaining
    let mark = Some(now + delta);

    let prod = derive_runway(&runway(now, mark, 0, 0, 1, 1)).unwrap();
    assert_eq!(prod.runway_until_us, BigNat::from_u64(now + delta));
    assert!(prod.abort_date);
    assert!(!prod.routed);

    let weakened = derive_runway(&runway(now, mark, 0, 0, 1, 1).with_start_at_mark(false)).unwrap();
    assert_eq!(weakened.runway_until_us, BigNat::from_u64(now));
    assert!(!weakened.abort_date);
    assert!(weakened.routed);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn async_helpers_match_sync_results() {
    let m_req = MeterStepRequest {
        exact_num: BigNat::from_u64(100),
        exact_den: BigNat::from_u64(3),
        credit_num: BigNat::from_u64(1),
        credit_den: BigNat::from_u64(6),
    };
    let m_sync = meter_step(&m_req).unwrap();
    let m_async = meter_step_async(&m_req).await.unwrap();
    assert_eq!(m_sync, m_async);

    let r_req = runway(
        1_750_000_000_000_000,
        Some(1_750_000_000_500_000),
        10_000,
        1_000,
        3,
        100,
    );
    let r_sync = derive_runway(&r_req).unwrap();
    let r_async = derive_runway_async(&r_req).await.unwrap();
    assert_eq!(r_sync, r_async);
}

/// OPS-49: every class, with the time spent on each side of the bound, against the rule that the
/// engine's loops held by hand until D-144. The one difference is `UniqueOnRepeat`, which they
/// returned as an error.
#[tokio::test]
async fn ops49_the_compiled_decision_agrees_with_the_former_rule() {
    use RetryClass::*;
    const BOUND: u64 = 10_000_000;
    let mut asked = 0;
    for class in [
        StoreError,
        LostReply,
        Serialization,
        UniqueOnRepeat,
        Superseded,
        LostClaimReply,
    ] {
        for before in [0, 1, BOUND - 2, BOUND - 1, BOUND, BOUND + 1] {
            for (elapsed_us, standby_us) in [
                (0, 0),
                (1, 0),
                (2, 1),
                (5, 5),
                (5, 9),
                (2 * BOUND, 2 * BOUND - 1),
            ] {
                for later_stop in [false, true] {
                    let charged = matches!(class, StoreError | LostReply | LostClaimReply);
                    let spent_us = if charged {
                        before + elapsed_us.saturating_sub(standby_us)
                    } else {
                        before
                    };
                    let decision = match class {
                        UniqueOnRepeat => RetryDecision::Landed,
                        Superseded | LostClaimReply => RetryDecision::Exit,
                        _ if later_stop => RetryDecision::Exit,
                        Serialization => RetryDecision::RepeatNow,
                        _ if spent_us >= BOUND => RetryDecision::Exit,
                        _ => RetryDecision::RepeatAfterPause,
                    };
                    let request = RetryRequest {
                        class,
                        spent_us: before,
                        elapsed_us,
                        standby_us,
                        bound_us: BOUND,
                        later_stop,
                    };
                    assert_eq!(
                        retry_async(&request).await,
                        Ok(RetryResponse { decision, spent_us }),
                        "{request:?}"
                    );
                    asked += 1;
                }
            }
        }
    }
    assert_eq!(asked, 432);
    // A time that leaves the frame's range is an error, never a wrapped sum.
    let request = RetryRequest {
        class: StoreError,
        spent_us: u64::MAX,
        elapsed_us: 1,
        standby_us: 0,
        bound_us: BOUND,
        later_stop: false,
    };
    assert_eq!(retry_async(&request).await, Err(Error::Bounds));
}
