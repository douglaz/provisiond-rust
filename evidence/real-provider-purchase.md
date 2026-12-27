# Whole purchases from the real provider software, in regtest

A customer enrols, deposits, buys a machine, logs in to it and deletes it. The provider is the unchanged LNVPS software at
commit `4da5d8a2a28a7dd72567e1cc1ecbc0b2c4191d1b` (2026-12-11), in a virtual machine that also runs the machine it sells;
the deposit and the provider's invoice are paid over one private Lightning network in regtest
([D-136](../docs/decisions.md#d-136-a-whole-purchase-from-the-real-provider-software-in-regtest)). The coins have no
value, and no hosted provider was called.

The [recorded manifest](runs/real-provider-purchase/manifest.json) binds 72 passing scenarios to clean commit
`9be82be64fd2f77ab6b35676ecde23d683f6538f`, from 2026-12-27T14:12:02Z to 15:13:08Z. They
include every scenario of the items that are demonstrated as a whole, so this manifest replaces the earlier one. The nodes
are bitcoind 31.1 and LND 0.21.3-beta. The record of a purchase leaves out the acknowledged transactions of the engine's
polling, and says how many.

## The cases

The scenario `purchase_real_provider` runs five cases. After each one, four records agree to the millisatoshi:

1. the ledger: what the customer paid, and the cost that was booked for the provider;
2. the operator's LND: its balance grew by the deposits, less the provider's invoices and the routing fees that it names;
3. the provider's own database: orders, paid invoices, its credit for unused time, and the machines it deleted;
4. the hypervisor's own list of machines.

The holdings check reads the nodes' real balances throughout, and its coverage must be complete each time.

| Case | What happens | Result |
|---|---|---|
| `purchase_whole` | Deposit, order, payment by the separate payer, login with the customer's key, deletion, absence. The payer refuses another hash, another payee, an amount over its limit, an invoice replaced or withdrawn after the approval, and another operation for a hash that is paid; three approvals make one payment | Pass |
| `purchase_credit` | A deletion returns unused time as the provider's credit. No ledger entry, cost, tenant balance or solvency figure changes with it | Pass |
| `purchase_crash` | The engine is killed after the payment and before the delivery is recorded. It repeats nothing. The paid machine is reported as unrecorded, and the solvency check is incomplete, until an operator resolves the order as `observed`. One machine, one payment, one charge | Pass |
| `purchase_outage` | The customer deletes while the provider's software is stopped. The engine does not repeat the call; after the provider is back an operator records `not_applied`, the customer asks again, and the provider deletes once | Pass |
| `purchase_unpaid` | Nobody pays. After the provider's record shows the invoice expired an operator records `absent`, the whole reserve is released, and the provider removes the order itself. It never had a machine | Pass |

An interrupted create and a deletion whose reply was lost wait for an operator by design (PRV-51, OPS-31): the engine
never repeats a call that may have had an effect.

## Items

| Item | Shown here | Missing |
|---|---|---|
| CNF-375 | One order, one invoice, one payment by somebody else, one machine, one charge; the unpaid order; the kill; the credit | A payment below the parked amount, the remaining faults and the omitted leg in bitcoin. The item stays partial |
| CNF-376 | One new account at a provider that has never seen the key, and nothing else, before and after a restart | A failure during that first pass. The item stays partial |

## What the real software showed

Two defects of the product, and one in a correction, each corrected with a case that failed first:

| Defect | Case | Failed on |
|---|---|---|
| Every order was reported as a machine that nobody recorded until it was delivered, so the solvency check was incomplete in the meantime | `test_listed_order_is_unrecorded_only_once_its_reserve_is_released` | a report exists for the order that waits for its payer |
| The first form of that correction also hid a paid machine whose create had stopped before the machine got its row | `test_paid_reserve_survives_expiry_gap_through_settlement` | no report for the paid machine |
| The provider lists its credit after a deletion as a paid entry. An order whose machine was deleted before its cost was booked never got its cost | `test_internal_pilot_paid_loss_without_invoice_reply` | the paid amount is never confirmed |

The other differences between the software, the driver and the stand-in are listed in
[local tests](../docs/testing.md#a-purchase-from-the-real-provider-software). Two are open: `pvr-dlzb` and `pvr-zyu5`.

## The closed virtual machine

- **First build:** 212 seconds for the LNVPS software with 12 build processors, 27 seconds for the rest, and the time
  to download about 2 GB. **Later starts:** 32 to 45 seconds for the network and the provider, about a minute
  with the service, and up to two and a half on a machine loaded far beyond its processors.
- **Without a network:** the same start in a network namespace that has only a loopback device was ready in 32 seconds.
- **Nothing leaves it.** Calls from inside to an outside address, to the host's other listening ports through
  each address of QEMU's user network, and to its name server failed. The packet filter counted them, and four more
  that the software itself made at its start, to a price service and a tax-rate service. With the packet filter
  removed, the same calls still failed. The one permitted port, the provider's own LND, answered.
- **Nothing stays.** After a stop no process, disk layer or folder of the run was left.

## The pinned version and today's

Compared with `34a6ac6de7095ed9a4dd0c99526fc13953031a79` (2026-12-24, 24 commits later), only for the routes, fields and
rules that the driver uses:

- A subscription's reply has two more fields, `interval_amount` and `interval_type`. The driver ignores unknown fields.
- A deletion also removes the machine's packet filter at the hypervisor, and a failure of that is tried again. The
  machine's absence may therefore come later; the driver waits for it anyway.
- New machines call their network device `eth0`.

The routes, the signature, the payment, state and expiry fields, and the rules for an order, a payment and
a deletion are the same. The pin did not move.

## Not shown

The hosted service, its other payment methods and currencies, its load, a renewal, an upgrade, a second region or
hypervisor, and a machine that fails while it is made.
