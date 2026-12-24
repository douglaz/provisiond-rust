# Native usage cost maintenance

Specification pin `8f897bb3120968b3a75e4e5c24d4d30b14b2d4cc`.
The harness used PostgreSQL 18.6 and Rust 1.97.1 in a development shell with Lean 4.30.0.
All three manifests identify base `089c501` with local source changes. The native-cost
correction subsequently landed in `da8619e`.

| Run | Harness arguments | Result |
|---|---|---|
| `red-native-reached` | `--phase w6 --case w6_meter_edges --jobs 1` | Fail, exit 1 in 110 s. Provider deletion reached atomic settlement, which rolled back with `out of range integral type conversion attempted`. |
| `green-p1-w6_meter_edges` | `--phase w6 --case w6_meter_edges --jobs 1` | Pass, case exit 0 in 15.757 s. The four-hour increment preserved the exact partition and the billing response enforced the wire range. |
| `green-p1-migrations` | `--phase core --case migrations --jobs 1` | Pass, case exit 0 in 11.365 s. The migration preserved existing native amounts and billing access. |

The command was `python3 tests/postgres/harness.py` with the arguments shown.
The two green cases took 108 s together, including build time.
