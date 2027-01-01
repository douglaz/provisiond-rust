# What a customer is told about a machine's end

These are the statements LDG-14 requires in the terms. They describe this software as it is now.
The operator who sells machines publishes them with the rest of the terms.

- **Use is charged while the machine exists.** The charge runs from the end of the prepaid first
  unit, at the current rate, to the second. A powered-off machine costs the same: powering off does
  not stop it. Only deleting it does, or a runway grace.
- **The runway is a reservation, not a payment.** Buying or extending a machine reserves balance for
  it. Deleting it early returns what was not used.
- **When the runway ends, the machine is cancelled and its disk is destroyed with it.** No copy of the
  disk is kept, and nothing is sent as a warning. Only a machine of an account with a runway grace is
  kept a little longer: see the next point.
  `runway_until` in the machine view is the date. It is worked out again at least once every
  re-derivation interval the operator states, so it moves when the exchange rate moves: a higher rate
  brings it closer.
- **With a runway grace, the machine is first switched off and its disk is kept, without a charge.** The
  charge ends when the machine is seen off, and what was reserved and not used returns to the balance.
  `grace.ends_at` in the machine view is how long it is kept: as long as was paid for the machine in all, and
  three days at most where the operator states three days. An extension until then switches the same
  machine on again, and the bought time starts when it runs. After that date the machine is deleted and its
  disk destroyed. A payment that arrives too late stays in the balance.
- **Extending in time keeps the machine.** Once a cancellation has committed, an extension is refused
  and no balance is taken.
- **While there is no exchange rate for the machine's currency,** use is not charged, now or later.
  A machine whose runway ends in that time is not cancelled then: the cancellation waits for the rate
  to return and is decided at the new rate. Extensions and purchases are refused until it returns.
  You can still delete the machine.
- **That time has a limit, and at the limit the machine is cancelled and its disk destroyed, however
  much runway it has.** Nothing you pay prevents it, because extensions are refused until a rate
  returns. The limit is `max_rate_outage_seconds` in each offer. It is the operator's current limit
  and not a term of the purchase: it can change, also during an outage. While there is no rate,
  `rate_outage_deadline` in the machine view is the instant the limit is reached. It is `null` while
  there is a rate, and it goes back to `null` if a rate returns first. A machine sold for a prepaid
  term is not cancelled for this reason: its offer says `null` as the limit.
- **Where an offer has a traffic limit, a machine that reaches it is deleted and its disk destroyed,** however much
  runway it has. The limit is `limit_bytes` in the offer's `traffic_bound`, for the outgoing traffic of a calendar month. `traffic` in the
  machine view shows the use so far and when it was read. The reading can be late, so a machine can pass the limit before it is
  deleted. Nothing is charged for that traffic. A reading of a month's first six hours (UTC) deletes nothing.
- **`end_reason` in the machine view says why a machine ended:** `customer`, `runway_over`, `rate_outage`, `traffic_limit` or `other`.

The operator who publishes these terms states the number behind `max_rate_outage_seconds`
([LDG-64](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L1583)) and the
re-derivation interval. The software has no default for either.


## Deposits

This deployment issues Lightning invoices. Each payment is credited when Lightning settles it,
in whole satoshis. A failed payment has no credit, and one invoice can settle once. The invoice
shows its expiry. If it settles around expiry or while the service is unavailable, the credit may
appear later. Previously issued invoices remain payable during a solvency halt through their
expiry. Payments are non-refundable.

In a test deployment that offers an on-chain address, the address stays payable after expiry and
may no longer be watched. Payments that are observed during a solvency halt are credited as
unsecured claims. A deployment that offers only Lightning displays no on-chain address.
