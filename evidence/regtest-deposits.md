# Deposits through real nodes, in regtest

Customer deposits through the operator's LND and a watch-only `bitcoind` wallet, on a private regtest network on
loopback ([D-135](../docs/decisions.md#d-135-deposits-through-real-nodes-in-regtest)): bitcoind 31.1, LND
0.21.3-beta, PostgreSQL 18.6. The coins have no value. The nodes ran on the service's own host, so nothing here
shows a separate Lightning host.

The [current recording](runs/price-and-check-ages/manifest.json) repeats the scenario of this page. The
manifest in commit `2027109` binds 71 passing scenarios to clean commit
`78e4b21123fe0362bd7fb0d7f0609e5523b735a0`, from 2026-12-27T05:58:01Z to 06:52:06Z.

The scenario `regtest_deposits` runs seven cases. After each one, every settled invoice of the operator's node and
every output of the wallet that has the stated depth equals one payment and one credit in the ledger, and the
node's channel balance grew by exactly the Lightning credits.

| Item | Clause | Result |
|---|---|---|
| CNF-116 | A payment below the requested amount credits what arrived | Pass in `regtest_payments`: 20,000 sats on the chain for a deposit of 50,000. LND refuses a payment below an invoice's amount |
| | Assert at the call site that the requested amount is not used | Missing. This item stays partial |
| CNF-117 | An overpayment is credited in full on either rail | Pass in `regtest_payments`: 60,000 sats over Lightning and 70,000 on the chain, each for 50,000. The map's older row for the simulated rail has no scenario, so the catalog keeps this item partial |
| CNF-118 | No credit for an unconfirmed payment | Pass in `regtest_depth`. The check waits until the service has read the chain again |
| | A replacement of lower value credits the lower value or nothing | Pass in `regtest_depth`: 46,000 sats replaced by 40,000 credit 40,000 |
| CNF-120 | No two deposits and no two tenants share a destination | Pass in `regtest_payments`: seven deposits, two tenants, both rails |
| CNF-121 | Two requests give two addresses; the same key gives one deposit | Pass in `regtest_payments`, and after a refusal in `regtest_unreachable` |
| | A deposit asked for without a node is refused and leaves nothing | Pass in `regtest_unreachable`: `502` `network`, retryable, with no deposit and no idempotency record |
| CNF-122 | A payment to an expired deposit's address is credited | Pass in `regtest_expiry` |
| CNF-127 | A payment below the disclosed on-chain floor is credited | Pass in `regtest_payments`: 20,000 sats against a floor of 25,000 |
| CNF-128 | A deposit paid on both rails credits both | Pass in `regtest_payments`: one invoice and two outputs |
| CNF-129 | A deposit from before a kill is still credited after it | Pass in `regtest_restarts`, by killing the process between the settlement and the credit |
| CNF-254 | The credential permits the six operations | Pass: the service refuses to start unless it can create, look up, list, cancel and read both balances. Subscribing runs in `regtest_restarts` |
| | Every other operation is refused when it is attempted | Pass in `regtest_permissions`: payment and keysend, on-chain send, channel open and close, message, output and PSBT signature, peer, fee policy, backup, credential, identity and stop |

## What else the cases show

- **A replaced block.** A payment in a block that a longer branch replaces credits nothing. It is credited once after
  it has the depth again (`regtest_depth`).
- **A node that dies during a payment.** The payment reached the last channel, the operator's LND was killed before it answered, and
  came back: the payment completed and was credited once (`regtest_restarts`).
- **Lost positions.** With a settlement index and a block that neither node knows, the service reads both histories
  again and credits the payments that arrived meanwhile (`regtest_restarts`).
- **A settlement nobody told of.** LND numbers settlements without a gap (measured over simultaneous payments,
  cancellations and a restart), so a missing number makes the driver ask again from its position (`regtest_restarts`).
- **An unreachable node.** A stopped or a hanging node refuses the mint within four seconds. Reads and a deletion
  go on, and the same request succeeds once the node is back (`regtest_unreachable`).
- **A halt.** The engine halts on the real balances. LND cancels the open invoice, the customer's payment fails
  and their balance is unchanged. A payment that settled before the cancellation is credited (`regtest_halt`).
- **Wrong configurations.** Another network, another certificate, a wallet with keys, a descriptor the wallet does not
  watch, an unknown setting, both rails, a broad credential and an absent node each stop the service before it
  listens. No output repeats a credential or the descriptor (`regtest_permissions`).

## The cases can fail

Each defect below was planted in a scratch build, and its case failed on the assertion named here.

| Planted defect | Case | Failed on |
|---|---|---|
| Credit at one confirmation | `regtest_depth` | a payment below the depth was credited |
| The deposit's expiry is not the invoice's | `regtest_expiry` | the invoice's end differs from `expires_at` |
| No replay from the stored position | `regtest_restarts` | the payment before the kill is never credited |
| Every refused cancellation counts as cancelled | `regtest_halt` | the paid invoice is shown as cancelled |
| A broad credential is accepted | `regtest_permissions` | the service started with a broad credential |

Seven more were real faults, found by reading the code. The case failed before each repair:

| Fault | Case | Failed on |
|---|---|---|
| New invoices kept putting off the next attempt of a credit that had failed | `regtest_restarts` | the payment is not credited within 8 seconds |
| One invoice that LND had lost kept every later one from its cancellation | `regtest_halt` | the unpaid invoice is never cancelled |
| A settlement that LND did not tell of was passed over for good. The test drops the event inside the service | `regtest_restarts` | the first of two payments is never credited |
| A paid AMP invoice of the operator, which LND shows with index 0, stopped every later credit | `regtest_restarts` | the next deposit's payment is not credited |
| A lost reply to a cancellation left the result unread. The test drops the reply inside the service | `regtest_halt` | the cancellation is reported as pending |
| The start check wrote to LND before it knew the network, and did not try the listing of invoices | `regtest_permissions` | a refused configuration left an invoice at LND |
| The network's launcher gave LND its login to `bitcoind` as an argument | `regtest_permissions` | a login is in the arguments of a process |

Not shown: another network, a separate host, the ceiling and the sweep (SEC-49 to SEC-51), and a chain
replacement deeper than the stated depth, whose credits stay.
