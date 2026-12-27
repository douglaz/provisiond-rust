# M16e part 4. Cover and sellable offers

The acceptance set uses the pinned checklist and loopback rails and providers, with PostgreSQL
18.6, Rust 1.97.1, Cargo 1.97.0 and Python 3.14.7. Each result below names the witness or the
clause that remains open.

The [recorded manifest](runs/m16e-cover-and-offers/manifest.json) binds 70 passing scenarios to clean
commit `1ea8cb3d26430a305b0fde4620cd036a44ff6aa7`, from 2026-12-27T01:45:10Z to 02:30:48Z. They are every
scenario of the items that are demonstrated as a whole, so this manifest replaces the earlier one. The long
suites passed on `2c2a29d2764ad3c5533e06c948686c2338937df3`; the only later change makes one test count the
rows a posting reads and not index entries of dead row versions.

## CNF-126

| Clause | Result |
|---|---|
| Count local channel balances and confirmed watch-only outputs together | Pass in `test_read_only_holdings`. The 90-sat local channel balance and 40-sat confirmed output give 130. Remote channel funds and an unconfirmed output contribute zero. |
| Follow the stated treatment of encumbrance | Pass in the same case. The 40-sat encumbrance counts at face value and contributes zero under `exclude_encumbered`. The resulting 90 sats fail coverage. |
| Preserve the stored verdict with old or unavailable holdings | Pass in the same case. A refused channel read and a stopped funding API each raise an alarm with either verdict in force. An unsettled invoice stays payable while the passing verdict is preserved. A complete check clears a computed halt after enough current holdings return. |

## CNF-134

| Clause | Result |
|---|---|
| Complete the check without spending keys | Pass in `test_read_only_holdings`. The funding client uses the two read endpoints in the rail simulator and the solvency pass receives their totals from PostgreSQL. The fixture contains no spending key. |

## CNF-101

| Clause | Result |
|---|---|
| Refuse all implemented bill-increasing operations on a failing check | Pass in `test_open_outage_cost_neither_starts_nor_hides_a_halt` and `test_funded_halt_needs_every_stress_input_to_clear`. Deposit minting, create and runway extension are refused. |
| Continue to admit cancellation and delete | Pass in the same journeys. The system cancellation and caller deletion both finish with the solvency halt still in force. |
| Stop minting, end unsettled invoices, and credit payments that still arrive | Pass in `test_open_outage_cost_neither_starts_nor_hides_a_halt`. An existing invoice is cancelled, a payment that races cancellation is credited, and a confirmed on-chain payment is credited. |

## CNF-92

| Clause | Result |
|---|---|
| Refuse addition across currencies | Pass in `test_mixed_currency_addition` with an exact same-currency addition and a mixed pair that is refused. |

## CNF-219

| Clause | Result |
|---|---|
| Read the latest balance in a read-only request, including with a commitments page | Pass in `test_balance_audit` on the unpaged read. The same endpoint uses the retained one-snapshot path for commitment pages, exercised by `w4_balance_snapshot`. |
| Audit agrees with the independent sum and fails closed on disagreement | Pass in `test_balance_audit`. The audit agrees on an intact ledger, fails after a seeded mismatch, and both REST balance forms return the halt. |

## CNF-313

| Clause | Result |
|---|---|
| Read an explicit billing span and nullable money floor from the descriptor or the offer, and withhold a missing unit | Pass in `test_declared_offer_terms` with a 60-second descriptor unit and string floor, and a withheld unit. The pay-first adapter reports the pinned 31-day bound for a calendar month. |
| Demonstrate the named hourly and floored terms on each launch driver | Missing. The Cloud, Robot and DigitalOcean drivers are outside this build. This item stays partial. |

## CNF-340

| Clause | Result |
|---|---|
| List unlimited terms and reach admission, disclose price and install eligibility, omit allowance and missing-bound cases on both routes | Pass on the simulator in `test_declared_offer_terms`. |
| Reject every remembered withheld ID before provider work or money writes | Pass in the same case. It checks the offer tail, provider journal, operations, commitments and receipts. |
| Use changed provider terms and require dated proof of a throttle without overage | Pass in `test_standard_throttle_change_refuses_claim_before_mutation`. A new provider quota appears after refresh with matching dated terms. A further changed quota with stale terms withholds the offer. |
| Demonstrate the named Cloud, Robot and DigitalOcean products and future allowance readmission | Missing. Their drivers and the live counter and current overage-price gate are outside this build. This item stays partial. |

## CNF-18

| Clause | Result |
|---|---|
| Declared listing, virtual creation and deletion have working paths and undeclared paths are refused | The available driver journeys are the witnesses. A table-driven capability run for all launch drivers is missing. |
| Iterate descriptor fields, every ordering channel and its validated budget, and evidence sources | The effective declaration projects the account, channel, budget and visibility configuration. The simulator searches its declared channels. A field-by-field run for both drivers is missing. There is no surviving attachment or rescue path in either pilot driver. This item stays partial. |

## CNF-282

| Clause | Result |
|---|---|
| Treat the transaction-listing 404 with the authoritative empty answer as an empty result | Pass in `w6_empty`. The first search after the fixture's 404 is authoritative with zero matches. |
| Only resolve absent after the negative window, release the full commitment and avoid a `not_found` refusal | Pass in `w6_empty`. The pre-window hold remains open, the post-window search closes and releases it, and the engine reports no search refusal. The fixture reproduces the provider's search response on the simulator boundary. |

## CNF-278

| Clause | Result |
|---|---|
| Retain and meter for both recoverable statuses, recover `account_unreachable` to `healthy` with no restoration | Pass in `test_account_status_retains_meters_and_reports_distinct_tenants` for posting, retained commitments and recovery without a restored commitment. The full runway re-derivation fixture was not run. |
| Termination closes and releases, with distinct affected and assigned tenant lists | Pass in the same case with one reassigned tenant that has a machine and one assigned tenant with no machine. |
| Exact ordered stop, exit posting and release for all affected subjects, and no later posting or sweeps | Earlier meter and termination runs cover selected machine cases. The two-tenant short-life and zero-entry races, scheduled and quarantined combinations, outage traces and attachments are missing from this packet. |
| Refusal, assignment, account-read, step-8, queued retry and episode races | Earlier startup, meter and status runs cover selected machine paths. The automatic assignment retry after activation without a healthy account is unbuilt (`pvr-hsh`). The full independent barrier matrix, auction and standard repeats, and all episode and retry conditions were not run together. This item stays partial. |

## CNF-233

| Clause | Result |
|---|---|
| Unmapped or clear readings stay unknown; positive mapped evidence has provider provenance | Pass in `test_network_evidence_does_not_pause_billing_or_invent_clearance` on the simulator machine view. |
| Operator, case and provider-specific mapping traces | Missing. Operator recording and withdrawal, abuse cases and Cloud, Robot and DigitalOcean drivers are outside this build. This item stays partial. |

## CNF-250

| Clause | Result |
|---|---|
| A fresh or clear machine has unknown status with null source and time. A positive observation has both. | Pass in the network fixture, which reads these machine states. |
| Closed system reasons | The pinned enum is checked by `the_closed_sets_are_the_pinned_ones`. The PostgreSQL HTTP fixture parses the reasons on operation views it receives. |
| Operator-only record after withdrawal | Missing. Operator recording and withdrawal are outside this build. This item stays partial. |

## CNF-228

| Clause | Result |
|---|---|
| A provider-restricted machine keeps billing and accepts delete. An unmapped lock leaves the machine unknown. | Pass for the structured state, usage debit, commitment decay and deletion in the network fixture. It checks a runway value is present while restricted. A changed deadline is not asserted. |
| Case views, operator-only restrictions and the complete whole-server-lock billing trace | Missing. Abuse cases and operator recording are outside this build. The simulator lock was checked for the machine view only. This item stays partial. |
