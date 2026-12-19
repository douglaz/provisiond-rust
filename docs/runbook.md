# Operator runbook

This page is for the person on duty for a local deployment: one engine, one API, one primary
and its designated synchronous standby, with the provider and payment rail simulated on
loopback ([scope](scope.md)). It covers the stop lever, operation resolution, delete episodes,
provider billing, and what to do when each reconciliation alarm fires. A second person should
be able to stop orders, resolve an operation and record provider billing from this page alone.

Nothing here calls a real provider or moves real funds. On the loopback stack the provider is a
simulator and every payment is a test payment.

## Before you start

You need:

- a running stack, deployed as in [release](release.md), with the operator listener on
  (`PROVISIOND_OPERATOR_LISTEN`, for example `127.0.0.1:8081`);
- an operator token named in the `PROVISIOND_OPERATOR_AUTHORITY` file (API-4). Admin
  principals may act on any tenant; others act only within their scope;
- `curl` and `jq`;
- the engine's standard error, where alarms appear. Under the release's systemd units that is
  the engine unit's journal; the per-instance event file holds traces, not alarms.

Set these in your shell. Read the token from its file without printing it, and never paste a
token into a ticket or chat:

```sh
OP=http://127.0.0.1:8081
TOKEN=$(cat /path/to/operator-token-file)   # placeholder: use your token file
auth() { printf 'Authorization: Bearer %s' "$TOKEN"; }
```

Every mutating operator call needs an `Idempotency-Key` header: 8 to 200 characters of letters,
digits, `.`, `_`, `:` or `-`. Repeating a call with the same key and the same body returns the
stored result and changes nothing. The same key with a different body is refused with `409`
and `details.reason: "idempotency_mismatch"`. Use a fresh key for each new decision, and reuse
the old key only to retry a call whose answer you did not see.

Free-text references (`operator_ref`, `external_id`, `provider_ref`) are opaque tokens: 1 to 128
characters of letters, digits, `.`, `_`, `:` or `-`. Put a ticket number there, not a name, an
e-mail address or prose.

The customer listener never serves these routes. A customer token gets `404` there, and a
browser preflight gets no CORS headers (WIR-34).

## Stop new orders (the stop lever)

Use this first whenever money or provider state looks wrong and you are not sure why.

The lever is the provider account's `allow_orders` flag (DOM-16, OPS-43, CNF-55). With it
false, new creates for that account are refused as `unsupported`, and any create already
queued is refused at its next claim, before any provider request, with its reservation
released. Existing machines keep running, are still read, and can still be deleted.

1. Stop the engine, then the API:

   ```sh
   systemctl --user stop "$ENGINE_UNIT" "$API_UNIT"
   ```

2. As the schema owner, set the flag on the account. Replace `lab` with the account name:

   ```sh
   psql "$OPERATOR_DATABASE_URL" -c "UPDATE provisiond.provider_accounts
     SET descriptor = jsonb_set(descriptor, '{allow_orders}', 'false') WHERE account = 'lab'"
   ```

3. Start the API, then the engine. Both read the descriptor at startup.
4. Check: `curl -s -H "$(auth)" "$OP/v1/providers" | jq` shows the account, and a test create
   for it is refused with `kind: "unsupported"` and `capability: "provision_virtual"`.

For the pay-first pilot, also stop the external payer. It reads only the payable view, so with
orders stopped it receives no new invoice, but an invoice it already holds is still payable until
it expires.

To lift the lever, repeat with `'true'` once the cause is understood and written down.

## Resolve an operation

An operation in `needs_reconciliation` waits for an operator decision (API-64, OPS-23). Read it
first:

```sh
curl -s -H "$(auth)" "$OP/v1/operations" | jq '.operations[] | select(.status == "needs_reconciliation")'
curl -s -H "$(auth)" "$OP/v1/operations/$ID" | jq
```

Decide from the provider's own record, not from the operation's last guess. For the simulator
the provider record is its state; for a real provider it is the provider's console or API read by
you, outside provisiond.

| Kind | Resolution | When | Body fields |
|---|---|---|---|
| create | `observed` | the provider has the machine | `external_id` (the provider's id), optional `kept_duplicate`, `operator_ref` |
| create | `absent` | the provider has no such machine | `operator_ref` |
| create | `abandoned` | you cannot tell, and stop trying | `operator_ref` |
| delete | `applied` | the machine is gone at the provider | `operator_ref` |
| delete | `not_applied` | the machine is still there | `operator_ref` |
| delete | `abandoned` | you cannot tell, and stop trying | `operator_ref` |

```sh
curl -s -X POST -H "$(auth)" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: resolve-ticket-123' \
  -d '{"resolution":"absent","operator_ref":"ticket-123"}' \
  "$OP/v1/operations/$ID/actions/resolve" | jq
```

A pay-first create abandoned while its invoice is unpaid is no cost. If the provider later shows
that invoice paid, the engine values it at the rational accepted with the order and opens one
operator deficiency for it, even after the operation row has been pruned (LDG-39, STO-61). You do
not need to act again; the billing read below shows the link.

## Keep or retry a delete episode

A delete that stalls opens an episode (OPS-45/48, API-68). List and read them:

```sh
curl -s -H "$(auth)" "$OP/v1/episodes" | jq
curl -s -H "$(auth)" "$OP/v1/episodes/$EPISODE" | jq
```

- **Keep** the machine, only for a `stalled` episode: the episode closes as `kept`, the machine
  stays, and its runway is derived again from the tenant's balance. Nothing is sent to the
  provider. Body `{"operator_ref":"ticket-124"}` to `POST $OP/v1/episodes/$EPISODE/actions/keep`.
  Any other episode state is refused with `409`, `reason: "state"`.
- **Retry** the delete: body `{"reason":"provider recovered after incident 7"}` to
  `POST $OP/v1/episodes/$EPISODE/actions/retry`. The reason is 1 to 1,024 characters; only its
  digest is logged.

Both need an `Idempotency-Key`.

## Deposit attribution and tenant suspend or resume

These operator verbs are reserved on the operator listener but **not implemented** in this
prototype: `POST /v1/deposits/{id}/actions/attribute`, `POST /v1/tenants/{id}/actions/suspend`
and `.../resume` answer `unsupported` (see [scope](scope.md)). There is no supported way to
attribute an unmatched deposit or to suspend a tenant here. Record the case with its deposit or
tenant id and stop orders with the lever if a tenant must not buy. Do not edit tenant or deposit
rows by hand.

## Record provider billing

The provider's invoices, payments and voids are recorded facts (API-66, WIR-53, STO-57). Record
each document once, in the currency the provider bills, in minor units (cents for EUR,
millisatoshis for BTC). Recording calls no provider, pays nothing and moves no tenant balance.
It is accepted during a solvency halt and without a rate.

Every field is sent, `null` where it does not apply:

| Field | invoice | payment | void |
|---|---|---|---|
| `kind` | `"invoice"` | `"payment"` | `"void"` |
| `currency` | three capital letters | same | the voided row's currency |
| `amount_minor` | signed integer; negative is a credit note | positive integer | `null` |
| `provider_ref` | the provider's document number | the provider's payment number | `null` |
| `billing_period` | the UTC month it covers, `YYYY-MM` | `null` | `null` |
| `occurred_at` | UTC, `YYYY-MM-DDTHH:MM:SSZ` | same | same |
| `voids_row_id` | `null` | `null` | the row id to void |
| `operator_ref` | your ticket | same | same |

```sh
curl -s -X POST -H "$(auth)" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: bill-lab-inv-2027-01' \
  -d '{"kind":"invoice","currency":"EUR","amount_minor":450,"provider_ref":"INV-1001",
       "billing_period":"2027-01","occurred_at":"2027-02-01T09:00:00Z","voids_row_id":null,
       "operator_ref":"ticket-125"}' \
  "$OP/v1/provider-accounts/lab/actions/record-billing" | jq
```

The answer has the stored `row` and, for an invoice, `true_up_minor`: the invoice less the cost
it newly covers. `null` means a rate outage still touches that month, so the cost is not final.

Mistakes are corrected with a void, never by editing:

- To correct a row, void it, then record the corrected document under its **new** provider
  reference. A reference stays reserved after a void; recording it again under a fresh key is
  refused with `409`, `reason: "state"`.
- A row can be voided once. A second void of it is refused with `409`, `reason: "state"`.
- A void of a void, or of a row of another account or currency, is refused with `400` and the
  pointer `/voids_row_id`.

## Read provider billing

```sh
curl -s -H "$(auth)" "$OP/v1/provider-accounts/lab/billing?limit=50" | jq
```

The read (API-67, WIR-54) uses one snapshot and calls no provider:

- `rows`: recorded rows, newest first. Follow `next_cursor` for more; it is `null` on the last
  page.
- `currencies`: per currency, `balance_minor` is what you owe the provider (invoices less
  payments, plus recorded cost no invoice covers yet), `accrual_minor` is that uncovered cost,
  and `accrued_months` lists it by UTC month. These cover all rows, not just the page.
- `coverage`: whether the held satoshis cover customer balances plus what is owed. `held_sats`
  is the `held_sats` value stated in the local profile (0 when absent). `required_sats` is the
  right-hand side; `headroom_sats` is the surplus, never negative. `complete: false` lists
  `omitted_currencies` that could not be valued (no rate, or an open rate outage). Headroom is
  deployment-wide: never add it up across accounts.
- `pay_first_orders`: every pay-first order of the account, even after its operation row was
  pruned, with the provider order, payment hash, decoded invoice amount, native amount, accepted
  conversion (`null` for BTC), first confirmed payment, and the ledger entry or deficiency that
  carries its first-unit and setup costs. Large amounts here are decimal strings.

A paid pay-first order discharges its own cost only. An unpaid order in the same month stays in
`accrued_months` until a provider invoice covers that month.

## Alarms

Each reconciliation alarm is one JSON line on the engine's standard error:

```json
{"event":"alarm","component":"engine","name":"spend_window_ceiling","message":"...","threshold_ms":0,
 "operator_action_required":true,"details":{"provider_account":"lab","operation_id":"...","reason":"daily_ceiling"}}
```

The engine checks after each resolve pass. Each condition alarms once per episode: it does not
repeat while the condition holds, including across restarts, and alarms again only if it clears
and comes back. The open episodes are in `provisiond.alarm_episodes`.

| `name` | Meaning | First action |
|---|---|---|
| `provider_payment_unrecorded` | The provider shows a payment on this order that no payable decision or recorded payment of ours matches. | Pull the lever. Read the order in the billing read and the payer's own record. If our payer paid it, find why the record is missing; if not, treat it as a payment from outside and escalate. |
| `provider_credit_or_saved_method` | The provider account has a saved payment method, or provider credit set to apply automatically. The worker refused to invoice. | Remove the saved method or turn off automatic credit at the provider. Then resolve the order (usually `absent` or `abandoned`). |
| `paid_undelivered_past_expiry` | A confirmed payment, no machine delivered to the customer, and the paid period has ended. | Resolve the create from the provider's record. Record the provider's invoice and any refund as billing rows. The cost appears as an operator deficiency. |
| `payables_headroom_shortfall` | Held satoshis are below customer balances plus what is owed to providers. `details` has both numbers and any omitted currencies. | Pull the lever on accounts that buy. Check the billing read for unrecorded invoices or payments, then add funds or correct `held_sats`. |
| `ledger_audit_mismatch` | The ledger audit found a mismatch and latched spending off (LDG-70). Spending stays stopped. | Do not restart to clear it: the latch persists. Keep the database, collect the audit output, and escalate. Repair is an offline operator task. |
| `spend_window_ceiling` | A pay-first invoice was refused because it would cross the UTC day or month ceiling (`details.reason`). | Nothing was paid. Decide whether the order should proceed in the next window or be resolved `abandoned`. Change a ceiling only by a reviewed configuration change. |

## Profile parameters used here

`held_sats` in the local parameters file is the satoshis held for customer balances and provider
payables. It is optional; when absent, the billing read reports `held_sats: 0` and the engine
does not check headroom. Both the API and the engine read it at startup, so restart both after
changing it.
