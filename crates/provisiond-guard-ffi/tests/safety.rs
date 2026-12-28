use provisiond_guard_ffi::{
    BigNat, Error, MeterStepRequest, PROVISIOND_GUARD_PANIC_SETTING, RunwayDeriveRequest,
    derive_runway, ensure_started, meter_step,
};
#[cfg(all(unix, feature = "test-controls"))]
use std::os::unix::process::ExitStatusExt;
use std::{process::Command, thread};

const CHILD_MODE_ENV: &str = "PROVISIOND_GUARD_SAFETY_CHILD_MODE";

fn run_child(mode: &str, panic_setting: Option<&str>) -> std::process::Output {
    let exe = std::env::current_exe().expect("test binary path");
    let mut cmd = Command::new(exe);
    cmd.args([
        "--exact",
        "safety_child_entrypoint",
        "--ignored",
        "--nocapture",
    ])
    .env(CHILD_MODE_ENV, mode)
    .env_remove("LEAN_ABORT_ON_PANIC");
    if let Some(value) = panic_setting {
        cmd.env("LEAN_ABORT_ON_PANIC", value);
    }
    cmd.output().expect("spawn safety child process")
}

/// Helper invoked in a fresh child process by the subprocess tests below so each test observes an
/// uninitialized `OnceLock` and its own `LEAN_ABORT_ON_PANIC` environment variable.
#[test]
#[ignore = "subprocess helper invoked by panic-setting and SIGABRT tests"]
fn safety_child_entrypoint() {
    let mode = std::env::var(CHILD_MODE_ENV).expect("child mode env");
    match mode.as_str() {
        "start" => match ensure_started() {
            Ok(()) => std::process::exit(0),
            Err(Error::Start(code)) => std::process::exit(code as i32),
            Err(other) => {
                eprintln!("unexpected start error: {other}");
                std::process::exit(99);
            }
        },
        #[cfg(feature = "test-controls")]
        "panic_probe" => {
            ensure_started().expect("start guard before panic probe");
            let _ = provisiond_guard_ffi::panic_probe();
            // Must never be reached when LEAN_ABORT_ON_PANIC=1.
            std::process::exit(98);
        }
        other => {
            eprintln!("unknown child mode: {other}");
            std::process::exit(97);
        }
    }
}

#[test]
fn subprocess_refuses_missing_or_wrong_lean_abort_on_panic() {
    for setting in [None, Some("0"), Some("true"), Some("")] {
        let out = run_child("start", setting);
        assert_eq!(
            out.status.code(),
            Some(PROVISIOND_GUARD_PANIC_SETTING as i32),
            "setting={setting:?} out={out:?}"
        );
    }
    let ok = run_child("start", Some("1"));
    assert!(ok.status.success(), "expected clean startup: {ok:?}");
}

#[cfg(all(unix, feature = "test-controls"))]
#[test]
fn subprocess_panic_probe_aborts_with_sigabrt() {
    let out = run_child("panic_probe", Some("1"));
    assert_eq!(
        out.status.signal(),
        Some(6),
        "expected SIGABRT (6), got {out:?}"
    );
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        stderr.contains("deliberate provisiond guard panic probe"),
        "expected panic message in stderr, got: {stderr}"
    );
}

#[cfg(feature = "test-controls")]
#[test]
fn raw_frame_malformed_bounds_version_and_trailing_byte_controls() {
    use provisiond_guard_ffi::{
        MAX_FRAME_BYTES, MeterStreamRequest, PROVISIOND_GUARD_BOUNDS, PROVISIOND_GUARD_MALFORMED,
        RetryClass, RetryRequest, eval_raw, meter_stream,
        wire::{
            MAGIC, STATUS_BAD_VERSION, STATUS_MALFORMED, WIRE_VERSION, encode_meter_step,
            encode_retry, encode_runway_derive,
        },
    };

    ensure_started().expect("guard start");

    // Empty, short, and oversized frames are rejected in shim.c before entering Lean.
    assert_eq!(
        eval_raw(vec![]),
        Err(Error::Transport(PROVISIOND_GUARD_MALFORMED))
    );
    assert_eq!(
        eval_raw(vec![0u8; 5]),
        Err(Error::Transport(PROVISIOND_GUARD_MALFORMED))
    );
    assert_eq!(
        eval_raw(vec![0u8; MAX_FRAME_BYTES + 1]),
        Err(Error::Transport(PROVISIOND_GUARD_BOUNDS))
    );
    // The encoder refuses the same frame: 17 magnitudes of 65,535 bytes pass 1 MiB.
    let widest = BigNat::from_be_bytes_canonical(&[0xff; 65_535]).unwrap();
    assert_eq!(
        meter_stream(&MeterStreamRequest {
            credit_num: BigNat::zero(),
            credit_den: BigNat::from_u64(1),
            exacts: vec![(widest.clone(), widest); 9],
        }),
        Err(Error::Bounds)
    );

    let assert_lean_status = |frame: Vec<u8>, expected_status: u8, label: &str| {
        let reply = eval_raw(frame).unwrap_or_else(|e| panic!("{label}: transport error {e}"));
        assert_eq!(
            reply,
            vec![
                MAGIC[0],
                MAGIC[1],
                MAGIC[2],
                MAGIC[3],
                WIRE_VERSION,
                expected_status
            ],
            "{label}: unexpected reply"
        );
    };

    // A frame at the bound passes the shim and is read by Lean.
    assert_lean_status(
        vec![0u8; MAX_FRAME_BYTES],
        STATUS_MALFORMED,
        "largest frame",
    );
    // Bad magic
    assert_lean_status(b"XXXX\x01\x01".to_vec(), STATUS_MALFORMED, "bad magic");
    // Bad wire version
    assert_lean_status(
        b"PRVD\x02\x01".to_vec(),
        STATUS_BAD_VERSION,
        "bad version 2",
    );
    assert_lean_status(
        b"PRVD\x00\x01".to_vec(),
        STATUS_BAD_VERSION,
        "bad version 0",
    );
    // Unknown op
    assert_lean_status(b"PRVD\x01\xff".to_vec(), STATUS_MALFORMED, "unknown op");

    // Trailing byte on valid METER_STEP frame
    let mut meter_trailing = encode_meter_step(&MeterStepRequest {
        exact_num: BigNat::from_u64(5),
        exact_den: BigNat::from_u64(2),
        credit_num: BigNat::zero(),
        credit_den: BigNat::from_u64(1),
    })
    .unwrap();
    meter_trailing.push(0x00);
    assert_lean_status(meter_trailing, STATUS_MALFORMED, "meter trailing byte");

    // Trailing byte on valid RUNWAY_DERIVE frame
    let mut runway_trailing = encode_runway_derive(&runway(100, None, 10, 0, 1, 1)).unwrap();
    runway_trailing.push(0x00);
    assert_lean_status(runway_trailing, STATUS_MALFORMED, "runway trailing byte");

    // Non-canonical VarNat with leading 0x00 byte
    let non_canonical = vec![
        b'P', b'R', b'V', b'D', 1, 1, // header: METER_STEP
        0, 2, 0x00, 0x01, // non-canonical exact_num = [0x00, 0x01]
        0, 1, 0x01, // exact_den = 1
        0, 0, // credit_num = 0
        0, 1, 0x01, // credit_den = 1
    ];
    assert_lean_status(non_canonical, STATUS_MALFORMED, "non-canonical VarNat");

    // RUNWAY_DERIVE whose last rate byte is missing, then with a non-canonical denominator
    let valid = encode_runway_derive(&runway(100, None, 10, 0, 1, 1)).unwrap();
    assert_lean_status(
        valid[..valid.len() - 1].to_vec(),
        STATUS_MALFORMED,
        "runway truncated rate",
    );
    let mut wide_den = valid[..valid.len() - 3].to_vec();
    wide_den.extend_from_slice(&[0, 2, 0x00, 0x01]);
    assert_lean_status(wide_den, STATUS_MALFORMED, "runway non-canonical rate");

    // RUNWAY_DERIVE with reserved flag bit set (bit 2 = 0x04)
    let mut bad_flags = encode_runway_derive(&runway(100, None, 10, 0, 1, 1)).unwrap();
    bad_flags[6] |= 0x04;
    assert_lean_status(bad_flags, STATUS_MALFORMED, "runway reserved flag bit");

    // RETRY_DECIDE with an unknown class, a reserved flag, a missing byte and a byte too many
    let retry = encode_retry(&RetryRequest {
        class: RetryClass::LostClaimReply,
        spent_us: 1,
        elapsed_us: 2,
        standby_us: 0,
        bound_us: 9,
        later_stop: false,
    });
    for (at, value) in [(6, 0x06), (7, 0x02)] {
        let mut bad = retry.clone();
        bad[at] = value;
        assert_lean_status(bad, STATUS_MALFORMED, "retry class or flag");
    }
    assert_lean_status(retry[..39].to_vec(), STATUS_MALFORMED, "retry truncated");
    assert_lean_status(
        [&retry[..], &[0]].concat(),
        STATUS_MALFORMED,
        "retry trailing byte",
    );

    // RUNWAY_DERIVE with has_mark == 0 but non-zero mark_us
    let mut bad_mark = encode_runway_derive(&runway(100, None, 10, 0, 1, 1)).unwrap();
    bad_mark[15..23].copy_from_slice(&42u64.to_be_bytes());
    assert_lean_status(
        bad_mark,
        STATUS_MALFORMED,
        "runway nonzero mark with has_mark=0",
    );
}

#[test]
fn concurrency_stress_16_threads_x_2000_calls() {
    ensure_started().expect("guard start");

    let handles: Vec<_> = (0..16u64)
        .map(|tid| {
            thread::spawn(move || {
                for iter in 0..2_000u64 {
                    if (iter + tid) % 2 == 0 {
                        // Exact (3 * (tid + 1) + iter) / 4 with credit 1/4:
                        // (3*k + iter - 1) / 4 -> check deterministic formula.
                        let num = 3 * (tid + 1) + iter + 1;
                        let resp = meter_step(&MeterStepRequest {
                            exact_num: BigNat::from_u64(num),
                            exact_den: BigNat::from_u64(4),
                            credit_num: BigNat::from_u64(1),
                            credit_den: BigNat::from_u64(4),
                        })
                        .expect("meter_step");
                        let diff = num - 1;
                        let exp_posted = diff.div_ceil(4);
                        let exp_rem = exp_posted * 4 - diff;
                        let g = gcd_u64(exp_rem, 4);
                        assert_eq!(resp.posted_debit, BigNat::from_u64(exp_posted));
                        assert_eq!(resp.next_credit_num, BigNat::from_u64(exp_rem / g));
                        assert_eq!(resp.next_credit_den, BigNat::from_u64(4 / g));
                    } else {
                        let now = 1_700_000_000_000_000u64 + tid * 1_000_000 + iter;
                        let mark = Some(now + 500_000);
                        let reserved = 100 + iter;
                        let prot = 50;
                        let resp = derive_runway(&runway(now, mark, reserved, prot, 2, 1))
                            .expect("derive_runway");
                        let usable = reserved - prot;
                        let secs = usable / 2;
                        assert_eq!(resp.usable_sats, usable);
                        assert_eq!(resp.runway_seconds, BigNat::from_u64(secs));
                        assert_eq!(
                            resp.runway_until_us,
                            BigNat::from_u64(now + 500_000 + secs * 1_000_000)
                        );
                        assert!(resp.abort_date);
                        assert!(!resp.routed);
                    }
                }
            })
        })
        .collect();

    for handle in handles {
        handle.join().expect("stress worker thread panicked");
    }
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

fn gcd_u64(mut a: u64, mut b: u64) -> u64 {
    while b != 0 {
        let r = a % b;
        a = b;
        b = r;
    }
    a
}
