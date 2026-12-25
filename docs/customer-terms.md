# What a customer is told about a machine's end

These are the statements LDG-14 requires in the terms. They describe this software as it is now.
The operator who sells machines publishes them with the rest of the terms.

- **Use is charged while the machine exists.** The charge runs from the end of the prepaid first
  unit, at the current rate, to the second. A powered-off machine costs the same: powering off does
  not stop it. Only deleting it does.
- **The runway is a reservation, not a payment.** Buying or extending a machine reserves balance for
  it. Deleting it early returns what was not used.
- **When the runway ends, the machine is cancelled and its disk is destroyed with it.** There is no
  grace period after that and no copy of the disk is kept. Nothing is sent as a warning.
  `runway_until` in the machine view is the date, and it moves when the exchange rate moves.
- **Extending in time keeps the machine.** Once a cancellation has committed, an extension is refused
  and no balance is taken.
- **While there is no exchange rate for the machine's currency,** use is not charged, now or later.
  A machine whose runway ends in that time is not cancelled then: the cancellation waits for the rate
  to return and is decided at the new rate. Extensions and purchases are refused until it returns.
  You can still delete the machine.

A limit on how long that wait can last is required ([LDG-64](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/12-billing-and-ledger.md#L1541)) and is not built yet. When it is, a machine that
reaches the limit is cancelled without a rate, and this page must say so with the number.
