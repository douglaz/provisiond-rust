use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};

const REQUIRED_LEAN_VERSION: &str = "4.30.0";

fn checked(command: &mut Command) {
    let status = command
        .status()
        .unwrap_or_else(|err| panic!("failed to start {command:?}: {err}"));
    assert!(status.success(), "{command:?} failed with {status}");
}

/// Minimal SHA-256 (FIPS 180-4) for verifying vendored Lean specification sources without extra
/// build dependencies.
fn sha256_hex(data: &[u8]) -> String {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut buf = Vec::with_capacity(data.len() + 72);
    buf.extend_from_slice(data);
    buf.push(0x80);
    while (buf.len() % 64) != 56 {
        buf.push(0);
    }
    buf.extend_from_slice(&bit_len.to_be_bytes());
    for chunk in buf.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes(chunk[i * 4..i * 4 + 4].try_into().unwrap());
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (slot, delta) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *slot = slot.wrapping_add(delta);
        }
    }
    let mut hex = String::with_capacity(64);
    for word in h {
        use std::fmt::Write;
        let _ = write!(&mut hex, "{word:08x}");
    }
    hex
}

fn verify_lean_sources(lean_dir: &Path) {
    let manifest =
        fs::read_to_string(lean_dir.join("sources.sha256")).expect("read lean/sources.sha256");
    let mut seen = 0usize;
    for raw in manifest.lines() {
        let line = raw.trim();
        if line.is_empty() {
            continue;
        }
        let mut parts = line.split_whitespace();
        let expected = parts.next().expect("expected sha256 hex");
        let rel = parts.next().expect("expected relative path");
        assert!(
            parts.next().is_none(),
            "malformed sources.sha256 line: {line}"
        );
        assert_eq!(expected.len(), 64, "invalid sha256 length for {rel}");
        let bytes = fs::read(lean_dir.join(rel))
            .unwrap_or_else(|err| panic!("read vendored Lean source {rel}: {err}"));
        let actual = sha256_hex(&bytes);
        assert_eq!(
            actual, expected,
            "vendored Lean source {rel} drifted from lean/sources.sha256"
        );
        seen += 1;
    }
    assert_eq!(seen, 9, "expected exactly 9 verified Lean spec sources");
}

fn main() {
    let manifest_dir = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").unwrap());
    let lean_dir = manifest_dir.join("../../lean");
    let out_dir = PathBuf::from(env::var_os("OUT_DIR").unwrap());

    println!("cargo:rerun-if-env-changed=PROVISIOND_LEAN_TOOLCHAIN");
    println!("cargo:rerun-if-env-changed=CC");
    println!("cargo:rerun-if-env-changed=AR");
    for rel in [
        "Provisiond/Req.lean",
        "Provisiond/Meter.lean",
        "Provisiond/Runway.lean",
        "Provisiond/Types.lean",
        "Provisiond/Claim.lean",
        "Provisiond.lean",
        "GuardFfi.lean",
        "GuardFfi/shim.c",
        "GuardFfi/provisiond_guard.h",
        "lakefile.toml",
        "lean-toolchain",
        "sources.sha256",
    ] {
        println!("cargo:rerun-if-changed={}", lean_dir.join(rel).display());
    }

    verify_lean_sources(&lean_dir);

    let toolchain = PathBuf::from(
        env::var_os("PROVISIOND_LEAN_TOOLCHAIN")
            .filter(|v| !v.is_empty())
            .expect("PROVISIOND_LEAN_TOOLCHAIN must point to the pinned Lean 4.30.0 prefix"),
    );
    let lean_bin = toolchain.join("bin/lean");
    let lake_bin = toolchain.join("bin/lake");
    let version_out = Command::new(&lean_bin)
        .arg("--version")
        .output()
        .unwrap_or_else(|err| panic!("failed to run {}: {err}", lean_bin.display()));
    assert!(
        version_out.status.success(),
        "{} --version failed",
        lean_bin.display()
    );
    let version = String::from_utf8_lossy(&version_out.stdout);
    assert!(
        version.contains(REQUIRED_LEAN_VERSION),
        "expected Lean {REQUIRED_LEAN_VERSION}, got: {version}"
    );

    // Lake takes no lock and rewrites its archives in place, and Cargo locks only its own target
    // directory. Hold one lock across the build and the copy, so that a concurrent build in this
    // checkout can neither remove an archive being copied nor leave a partial one staged.
    let lake_dir = lean_dir.join(".lake");
    fs::create_dir_all(&lake_dir).expect("create lean/.lake");
    let lake_lock =
        fs::File::create(lake_dir.join("guard-build.lock")).expect("open the Lean build lock");
    lake_lock.lock().expect("take the Lean build lock");
    checked(
        Command::new(&lake_bin)
            .args(["build", "Provisiond:static", "GuardFfi:static"])
            .current_dir(&lean_dir),
    );

    let archives = lean_dir.join(".lake/build/lib");
    for archive in ["libprovisiond_Provisiond.a", "libprovisiond_GuardFfi.a"] {
        fs::copy(archives.join(archive), out_dir.join(archive))
            .unwrap_or_else(|err| panic!("stage {archive}: {err}"));
    }
    drop(lake_lock);

    let cc = env::var_os("CC").unwrap_or_else(|| "cc".into());
    let ar = env::var_os("AR").unwrap_or_else(|| "ar".into());
    let shim_obj = out_dir.join("shim.o");
    checked(
        Command::new(&cc)
            .args([
                "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2", "-fPIC", "-c",
            ])
            .arg("-I")
            .arg(toolchain.join("include"))
            .arg(lean_dir.join("GuardFfi/shim.c"))
            .arg("-o")
            .arg(&shim_obj),
    );
    checked(
        Command::new(&ar)
            .arg("crs")
            .arg(out_dir.join("libprovisiond_guard_shim.a"))
            .arg(&shim_obj),
    );

    let lean_lib = toolchain.join("lib/lean");
    println!("cargo:lean_lib_dir={}", lean_lib.display());
    println!("cargo:rustc-link-search=native={}", out_dir.display());
    println!("cargo:rustc-link-search=native={}", lean_lib.display());
    println!("cargo:rustc-link-lib=static=provisiond_guard_shim");
    println!("cargo:rustc-link-lib=static=provisiond_GuardFfi");
    println!("cargo:rustc-link-lib=static=provisiond_Provisiond");
    println!("cargo:rustc-link-lib=dylib=leanshared");
    println!("cargo:rustc-link-arg=-Wl,-rpath,{}", lean_lib.display());
}
