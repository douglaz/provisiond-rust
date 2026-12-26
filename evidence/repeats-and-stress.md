# Allowed repeats and the forward stress term

Stage served is M16d of P1, between batches 3 and 4. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md).
The choices are in [D-124](../docs/decisions.md#d-124-allowed-repeats-and-the-forward-stress-term).

The [current recording](runs/m16e-credential-boundary/manifest.json) repeats all 34 scenarios of
this page. The manifest in commit `52e5f48` records them on clean commit
`46e65576e67a90b547fec73d891dd8d274086d11`. The run started at `2026-12-24T23:55:22Z` and finished
at `2026-12-25T00:58:42Z` with PostgreSQL 18.6 and Rust 1.97.1. The manifest SHA-256 is
`c02160ce6580c953ef060d6876f484bb1bc71cf9f910f84edefea7244d911e5c`.

It replaces the first recording, which is in commit `9d786fe` and ran on
`f59482c1c94d6ea8d7f480c71a5944ef1f063872`. All 34 scenarios were repeated because
[D-125](../docs/decisions.md#d-125-margins-haircuts-and-unreadable-offers-in-the-forward-stress-term)
corrected the stress term.

CNF-311 was new as a whole item in the first recording. The required-item count then stayed
47 of 213.

## CNF-32

This item stays partial. The prototype can send neither an attachment release nor a power call, so
those two arms are not run.

| Clause | Witness |
|---|---|
| Requests are counted as they reach the fixtures, by kind and by the identifier each names | `test_repeat_journey.py` reads the arrivals the provider and rail simulators journal before they apply anything. The hosted-provider fixture counts each request line it receives. |
| A create's order and a machine delete, the reply dropped once before and once after the effect | `test_ambiguous_order_and_delete_are_sent_once` drops four replies, runs worker, resolution and sweep passes around one engine kill, and counts one request for each. The provider state shows that one order and one delete of each pair took effect. |
| A pay-first invoice request, once on each side of its effect | `test_ambiguous_pay_first_invoice_is_requested_once` counts one invoice request in each arm across the same passes and restart. |
| An attachment release and a power call | Not run. |
| Further cancellations of the same unsettled invoice, which ends cancelled | `test_allowed_repeats_name_the_same_invoice_and_registration` drops the reply on each side of the effect and restarts the API. Every later cancellation names the same invoice, and the deposit reads cancelled. |
| A payment that settles before the cancellation takes effect | The same test settles the payment as the cancellation arrives and drops the reply. The deposit has one payment and one ledger entry of 60 sats, and is not cancelled. |
| The sweep's deletion of a store-bound key registration | The first deletion's reply is dropped without removing the key. The next complete pass deletes it, and both requests name the provider's identifier. |
| Negatives | The counter rejects another invoice, another registration, the key's fingerprint, a second order, a second pay-first invoice request and a second delete, one at a time. |

## CNF-311

| Clause | Witness |
|---|---|
| Credit −100 in one account and debt +60 in another; repeat across currencies | `test_payable_floors_payment_and_omission` requires 189 in both cases: float 100, payable 60 and stress 29. |
| Held 200 gives headroom 11 | The same test reads headroom 11. |
| Drawing 60 first fails; paying and recording first passes | Holding 140 against 189 starts a halt. After the recorded payment, 118 is required and 140 passes, both from that halt and from a separate passing check at 200. |
| A paid-but-unrecorded amount remains payable, and provider credit is no asset | The requirement stays 189 at a holding of 140 until the payment is recorded, and other accounts' credits never lower it. |
| Partial payment reduces only its own balance | A payment of 25 leaves 35 in that account and currency and changes no other balance. |
| One deployment pool, whatever the account or page | Every coverage read in these journeys compares both accounts, with and without a page limit, and checks the headroom. |
| An unrated currency, and a rated one with an open outage row, is omitted and named | USD is omitted in both cases with `complete: false`, beside finalized USD costs. |
| No prior halt, incomplete cost with a rate: no halt at 189 of 200 | `test_open_outage_cost_neither_starts_nor_hides_a_halt` mints a fresh deposit, and the existing one reads `gate: null` and `cancelled: false`. |
| The same condition with a payable of 100: 236 is required and a halt starts | Minting and a purchase return the `solvency` gate, the existing invoice is cancelled, and a caller's deletion and the system's cancellation both remove their machine. |
| On-chain and racing Lightning payments are still credited | An on-chain payment of 55 sats and a Lightning payment that settles as its cancellation arrives, 60 sats, are credited. |
| The open USD row is unchanged | The stored row is compared before and after both arms. |
| Funded, short | `test_funded_halt_needs_every_stress_input_to_clear` holds 1,253,884 against 1,253,885: the check is complete and a halt starts. |
| Cleared | One more satoshi lifts the halt, and a deposit mints. |
| Undeclared | At 2,000,000 the requirement is 1,200,000 with `complete: false` and no omitted currency. A halt in force stays, and none starts. At 1,199,999 a halt starts. |
| No double count | Committing 400,000 leaves the requirement unchanged. After the first debit, the float is lower by the consumption and the payable higher by its native cost. |
| Most expensive currency | A second declared account priced in BTC changes nothing. Alone, with the same payable in BTC, it needs 1,200,000. |
| Setup fee | The balance part rises to 120,449. |
| Withdrawn offer | With the whole balance committed to an unsettled create and an empty listing stored, 1,253,885 is still required and the check is complete. |
| Missing listing | Without the stored listing the check is incomplete and the halt stays. |
| Lowered margin | With the offer withdrawn and the account's margin lowered from 1000 to 0 basis points, the unsettled create needs 1,355,744. |
| Pay-first account | Sold without a haircut, the same balance and payable need 1,304,814. |
| Offer without a currency | Beside the readable offers, the requirement stays 1,253,885 and the check is incomplete. |
