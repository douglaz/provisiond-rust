#!/usr/bin/env bash
# The repository gate: format, lint, tests, Lean source hashes, and the spec lock's shape.
# CI runs this same script.
set -euo pipefail
cd "$(dirname "$0")/.."

export LEAN_ABORT_ON_PANIC=1

python3 - <<'PY'
import hashlib
import json
from pathlib import Path

d = json.load(open("spec-lock.json"))
commit = d["specification"]["commit"]
assert len(commit) == 40 and all(c in "0123456789abcdef" for c in commit), commit
assert d["files"] and all(len(f["sha256"]) == 64 for f in d["files"])

lean_dir = Path("lean")
manifest = lean_dir / "sources.sha256"
rows = [line.strip().split() for line in manifest.read_text().splitlines() if line.strip()]
assert len(rows) == 9, rows
for expected, rel in rows:
    assert len(expected) == 64 and all(c in "0123456789abcdef" for c in expected), expected
    actual = hashlib.sha256((lean_dir / rel).read_bytes()).hexdigest()
    assert actual == expected, f"lean/{rel}: expected {expected}, got {actual}"
# D-141: the service links what these two files import. The oracle's modules stay out of it.
linked = {line for name in ("Provisiond.lean", "GuardFfi.lean")
          for line in (lean_dir / name).read_text().splitlines() if line.startswith("import ")}
assert linked == {f"import Provisiond.{name}" for name in ("Req", "Meter", "Runway", "Claim")}, linked
PY

# OVR-9/10a, D-131: the module edges, read from the source.
python3 -B tools/boundary.py
cargo fmt --all --check
# The guard crate must also build alone, without features another workspace member turns on.
cargo check -p provisiond-guard-ffi --locked
cargo clippy --workspace --all-targets --all-features --locked -- -D warnings
# The same edges, refused by the compiler.
python3 -B tools/boundary_compile.py
cargo test --workspace --all-targets --all-features --locked
echo "check.sh: all checks passed"
