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

- a running stack, deployed as in [release](release.md), with the operator listener on: its
  `host:port` is the API unit's `PROVISIOND_OPERATOR_LISTEN` value;
- an operator token named in the `PROVISIOND_OPERATOR_AUTHORITY` file (API-4). Admin
  principals may act on any tenant; others act only within their scope;
- `curl` and `jq`;
- the engine's standard error, where alarms appear. Under the release's systemd units that is
  the engine unit's journal; the per-instance event file holds traces, not alarms.

Set these in your shell. Read the token from its file without printing it, and never paste a
token into a ticket or chat:

```sh
OPERATOR_LISTEN=host:port                   # placeholder: the API unit's PROVISIOND_OPERATOR_LISTEN
OP="http://$OPERATOR_LISTEN"
TOKEN=$(cat /path/to/operator-token-file)   # placeholder: use your token file
: "${ENGINE_UNIT:?Set ENGINE_UNIT to the deployed engine unit from the release inventory}"
: "${API_UNIT:?Set API_UNIT to the deployed API unit from the release inventory}"
auth() { printf 'Authorization: Bearer %s\n' "$TOKEN"; }
```

Every call below pipes that header into curl, which reads it from standard input (`-H @-`,
curl 7.55 or later). `printf` is a shell builtin, so the token never enters any process's
argument list. Never pass it as `-H "Authorization: ..."` or `-H "$(auth)"`: while the command
runs, its arguments are visible to every local user.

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

1. For the pay-first pilot, stop the external payer first. It reads only the payable view, so
   with orders stopped it receives no new invoice, but an invoice it already holds is still
   payable until it expires. Treat a payment it had already sent as in flight, and reconcile it
   before the payer runs again. Then stop the engine, then the API. The units declare no
   ordering between them, so one `systemctl stop` naming both gives no ordering guarantee. Stop them
   one at a time: `systemctl stop` waits for the stop to finish, and the engine must be
   inactive before the API stops:

   ```sh
   systemctl --user stop "$ENGINE_UNIT" &&
     test "$(systemctl --user show --property=ActiveState --value "$ENGINE_UNIT")" = inactive &&
     systemctl --user stop "$API_UNIT" &&
     test "$(systemctl --user show --property=ActiveState --value "$API_UNIT")" = inactive &&
     echo stopped
   ```

   Go on only when it prints `stopped`.

2. As the schema owner, list the accounts that should stop buying. When unsure, include every
   account that buys. Before first disabling each account, record whether its `allow_orders`
   flag was true. Preserve that original record across retries. With the services stopped,
   set the flag on all intended accounts in one statement, replacing `('lab')` with the full
   list, for example `('lab', 'lab-2')`.
   Connect through a libpq service so that no password is in the command or the environment:
   define `[provisiond-owner]` (host, port, dbname, user) in `~/.pg_service.conf`, and keep its
   password in `~/.pgpass` with mode `0600`, or use peer authentication on the local socket.
   Never put a password-bearing connection URL on the command line.

   ```sh
   psql -v ON_ERROR_STOP=1 service=provisiond-owner -c "UPDATE provisiond.provider_accounts
     SET descriptor = jsonb_set(descriptor, '{allow_orders}', 'false')
     WHERE account IN ('lab')
     RETURNING account, descriptor->'allow_orders' AS allow_orders"
   ```

3. Keep the API, engine and external payer stopped until the update succeeds and returns every
   intended account with `allow_orders` set to `false`. Start only `"$API_UNIT"` and confirm
   `"$ENGINE_UNIT"` is still inactive. Keep the external payer stopped throughout this procedure.
4. Use `GET /v1/providers` on the operator listener to confirm that every intended account is
   present. For each account, use the customer listener (`PROVISIOND_API_LISTEN`) and the
   spending token of an active test tenant authorized for that account. Read the token from its
   file without printing it and pipe the Authorization header into curl with `-H @-`.

   Fetch `GET /v1/providers/$ACCOUNT/offers` and select a listed virtual offer. Send
   `POST /v1/machines` to the same customer listener with a fresh `Idempotency-Key` and a valid
   JSON create body. Set `provider_account` to `$ACCOUNT`, `offer` to the listed ID,
   `runway_seconds` to the offer's `min_runway_seconds`, and `acknowledge_purchase` to `true`.
   Include a test hostname, a test SSH public key in `ssh_public_keys`, and a `provider_options`
   object valid for the account.

   The account passes only on HTTP `501` with `kind` equal to `unsupported`,
   `details.capability` equal to `provision_virtual`, and `details.provider_account` equal to
   `$ACCOUNT`. Record a successful empty listing as unverified. Keep the engine stopped if any
   account is unverified. If a response is lost, retry the same body with the same key to
   resolve the outcome.

   If the API returns `202`, record the operation ID, stop the API, confirm it is inactive, and
   repeat steps 2–4. The accepted create is queued while the engine is stopped. With ordering
   disabled, the claim cannot proceed to a provider request. Start the engine only after every
   intended account passes. Before lifting the stop, confirm any accepted test operation has
   reached a terminal failure and its reservation has been released.

To lift the lever, first document the cause. Stop the services as in step 1 and keep the external
payer stopped. Use the `UPDATE` from step 2 with `'true'` and list only the accounts recorded as
originally enabled that are approved to buy again. Keep the services stopped until the statement
succeeds and returns every account on the restore list with `allow_orders` true. Then start the
API, followed by the engine.

For the pay-first pilot, reconcile every payment submitted before the stop and discard any held
invoice that has settled or is absent from the current payable view. Start the external payer
last, once both services are running and every invoice the payer may still act on remains payable.

## Resolve an operation

An operation in `needs_reconciliation` waits for an operator decision (API-64, OPS-23). Read it
first:

```sh
auth | curl -s -H @- "$OP/v1/operations" | jq '.operations[] | select(.status == "needs_reconciliation")'
auth | curl -s -H @- "$OP/v1/operations/$ID" | jq
```

A create or a deletion that is `failed` with `details.never_sent: true` needs no resolution: its request never left this host,
so the provider has seen nothing. It is not repeated by itself. Restore the connection to the provider, then ask again.

Decide from the provider's own record, not from the operation's last guess. For the simulator
the provider record is its state; for a real provider it is the provider's console or API read by
you, outside provisiond.

| Kind | Resolution | When | Body fields |
|---|---|---|---|
| create | `observed` | the provider has the machine | `external_id` (the provider's id), optional `kept_duplicate`, `operator_ref` |
| create | `absent` | the provider has no such machine | `operator_ref`; for [an unpaid order that the provider removed](#an-unpaid-order-that-the-provider-removed) also `payer_evidence` |
| create | `abandoned` | you cannot tell, and stop trying | `operator_ref` |
| delete | `applied` | the machine is gone at the provider | `operator_ref` |
| delete | `not_applied` | the machine is still there | `operator_ref` |
| delete | `abandoned` | you cannot tell, and stop trying | `operator_ref` |

```sh
auth | curl -s -X POST -H @- -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: resolve-ticket-123' \
  -d '{"resolution":"absent","operator_ref":"ticket-123"}' \
  "$OP/v1/operations/$ID/actions/resolve" | jq
```

A pay-first create abandoned while its invoice is unpaid is no cost. If the provider later shows
that invoice paid, the engine values it at the rational accepted with the order and opens one
operator deficiency for it, even after the operation row has been pruned (LDG-39, STO-61). You do
not need to act again; the billing read below shows the link.

For a pay-first create, choose `absent` only when a provider read shows that no invoice of the order
can still settle and the payer's own record shows no payment to any of them (PRV-51 step 6). The
engine refuses it until its own read agrees. An order killed before its invoice was requested
qualifies once a complete invoice list comes back empty.

#### An unpaid order that the provider removed

A provider can remove an unpaid order, with its invoice, before the engine reads that the invoice has expired. LNVPS
does so about an hour after the order. The engine can then prove nothing, and `absent` alone is refused. Your own paying
node can take the place of the provider's record (PRV-51). Work in this order:

1. Read the invoice's hash and expiry from the restricted record. Without a recorded invoice this way is closed, and only
   `abandoned` is left.

   ```sh
   psql -X -v ON_ERROR_STOP=1 -v id="$ID" service=provisiond-owner <<'SQL'
   SELECT outcome->'decoded'->>'payment_hash' AS hash, outcome->'decoded'->>'expires_at' AS expires_at
   FROM provisiond.pay_first_steps WHERE operation_id=:'id'::uuid AND step='invoice';
   SQL
   ```

2. Stop the payer from paying that hash, and withdraw any open approval of it. Write down the time: it is
   `no_authorization_since`.
3. Wait until the expiry is more than 300 seconds past. Then read all payments of that hash from the paying node, and
   write down that time as `read_at`. With LND, run `lncli listpayments --include_incomplete` and search every page
   for the hash.
4. Choose `payment` from what the node shows: `none`, `failed` (every attempt has finally failed), `in_flight`, or
   `succeeded`. Use `unknown` if the node was restored from a copy, its failed payments were deleted, or the list
   is not whole. Only `none` and `failed` can end the order.

```sh
auth | curl -s -X POST -H @- -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: resolve-ticket-124' \
  -d '{"resolution":"absent","operator_ref":"ticket-124","payer_evidence":{"payment_hash":"'"$HASH"'","payment":"none","no_authorization_since":"2026-12-28T10:00:00Z","read_at":"2026-12-28T10:05:00Z"}}' \
  "$OP/v1/operations/$ID/actions/resolve" | jq
```

The answer is `409` with `details.reason: "state"` while a condition is not met. The usual ones are a `read_at` inside the
300 seconds, and an engine that has not yet read, after them, that the provider shows no invoice and no machine for the
order. Let the engine run for a few sweeps and send it again with a new key. The customer gets the whole reserve back and
nothing is charged. The service trusts your statement about the node: if the order was paid, that cost is yours.

## Unpaid orders and the queue

A create on an account that is paid first keeps its worker until its invoice is paid or expires. One worker always
stays free of them, so at most `PROVISIOND_WORKERS` less one such orders are open at a time. The next one stays
`queued`, is not sent to the provider and has no invoice yet. It goes on when an open one ends. If customers wait for
their invoices, raise `PROVISIOND_WORKERS` and restart the engine; each worker needs one more database connection.
The engine does not start with one worker and such an account.

## After an engine start

Every start, planned or after a crash, lists each provider account in full before it buys on it
(OPS-15). Until an account's first complete pass ends, its queued creates stay `queued` with their
money reserved. Deletes, and creates on other accounts, go ahead. There is no timeout: an account that cannot
be listed buys nothing until it can.

When every account's first pass has ended, the engine writes one `startup_summary` line to its
event file. Empty entries always read `"none"`.

| Field | What it lists | What to do |
|---|---|---|
| `needs_reconciliation` | operations whose outcome is uncertain, by id and kind | [Resolve](#resolve-an-operation) each one that does not settle by itself within a few passes. |
| `unowned_resources` | machines and keys at the provider that the store owns nothing for: the provider's identifier, or a count where that identifier is only a name or fingerprint | See `unowned_provider_key` and `unrecorded_provider_resource` under [Alarms](#alarms). |
| `open_rate_outages` | open rate-outage deficiencies | Restore the rate source; the cost stays provisional until then. |
| `invoices_for_payer_review` | creates outside the internal pilot that hold a payable invoice with no payment recorded | Check the payer's record before paying: a payment may already be in flight. |
| `closed_ordering_channels` | ordering channels closed by the provider, and until when | Wait, or order on another account. |
| `accounts_waiting` | accounts still not listed in full, with the error kind | `authentication`: see below. Anything else: check the provider. Creates there keep waiting and each later sweep tries again. |
| `meter_quarantines` | subjects by kind and identifier | Inspect the meter audit before resuming usage posting. Caller deletion is still possible. |
| `solvency_halt` | `"solvency"` while halted | Check holdings, missing rates, open outages, undeclared accounts and missing listings under [Read provider billing](#read-provider-billing). Only a complete passing check clears the halt. |

No `startup_summary` within a minute or so of a start means that a first pass is still running, or that the
engine stopped. Check the unit before anything else.

## Replace a refused provider credential

In the [cluster package](kubernetes.md), follow [its own page](provider-token.md) instead.

After one authentication refusal the engine sends nothing more with that credential, on any account
that uses it, and records each of those accounts `credentials_rejected` (PRV-41). Once that is
recorded, restarting does not try the credential again. If the engine exits before the record commits,
the next start can present it once more. Operations already at the provider keep their evidence and wait.

1. Replace the credential at its source. For an LNVPS account that is the signing key the engine reads
   once, at start, from the file named by the account's `credential_name` in the directory systemd
   names in `CREDENTIALS_DIRECTORY` ([release](release.md)). Change the file that the engine unit's
   `LoadCredential=` line for that name copies in; the shipped unit has no such line, so a deployment
   adds it. The provider simulator has no credential.
2. Restart the engine. It still sends nothing: the recorded status stops it.
3. Record each affected account `healthy`, with a fresh `Idempotency-Key` for each. Take the list
   from the alarms, one per account. The schema 14 migration emits no `provider_credential_refused`
   alarm. A refusal of a credential presented by the running service still raises the alarm.
   In the first [startup summary](#after-an-engine-start), check `accounts_waiting` for entries with
   `error_kind: authentication`. This is the startup wait list. To find all accounts whose recorded
   stop still needs action, check `provisiond.provider_account_status` for `credentials_rejected`.
   For an account whose credential was never refused, record `healthy`. Set `observed_at` to the
   time you checked.

   ```sh
   auth | curl -s -X POST -H @- -H 'Content-Type: application/json' \
     -H 'Idempotency-Key: healthy-lab-ticket-126' \
     -d '{"status":"healthy","observed_at":"2027-02-01T09:00:00Z","operator_ref":"ticket-126"}' \
     "$OP/v1/provider-accounts/lab/actions/record-status" | jq
   ```

The order matters. An engine that still holds the refused credential keeps its stop in memory, so
`healthy` without a restart sends nothing. If the new credential is refused too, the
engine asks once, records the stop again and alarms again.

`record-status` also takes `account_unreachable`, `credentials_rejected` and `terminated`. It is
refused with `409`, `reason: "state"`, over a status the engine recorded, except for `healthy` and
`terminated`. `terminated` is final. It records the account's known machines gone, stops their
meters, and releases their open commitments. It fails never-claimed queued creates and releases
their commitments, and fails eligible never-claimed queued cancellations and episode retries. A
potentially dispatched create keeps its commitment at termination and follows the ordinary
resolution rules. Record this status only when the provider account is lost.

A `409` with `reason: "state"` and `retryable: true` means that the meter is still charging a long gap of one of the machines.
Nothing was recorded. Send the same request again after a few seconds. The resolution of a delete as `applied` can answer the same
([D-161](decisions.md#d-161-one-transaction-of-the-meter-posts-at-most-32-increments)).

If such a create is resolved `observed` later, its machine's cleanup cannot reach the provider: the
attempt fails with reason `account_terminated` and the episode waits as `stalled`
([episodes](#keep-or-retry-a-delete-episode)).

## Keep or retry a delete episode

A cancellation by the system runs in an episode (OPS-45/48, API-68). One that stalls, or whose outcome is unknown, raises
`cancellation_unfinished` and is not repeated. List and read them:

```sh
auth | curl -s -H @- "$OP/v1/episodes" | jq
auth | curl -s -H @- "$OP/v1/episodes/$EPISODE" | jq
```

- **Keep** the machine, only for a `stalled` episode: the episode closes as `kept`, the machine
  stays, and its runway is derived again from the tenant's balance. Nothing is sent to the
  provider. Body `{"operator_ref":"ticket-124"}` to `POST $OP/v1/episodes/$EPISODE/actions/keep`.
  Any other episode state is refused with `409`, `reason: "state"`.
- **Retry** the delete: body `{"reason":"provider recovered after incident 7"}` to
  `POST $OP/v1/episodes/$EPISODE/actions/retry`. The reason is 1 to 1,024 characters; only its
  digest is logged.

Both need an `Idempotency-Key`, and each has its own [ceiling](#operator-ceilings).

## Operator ceilings

Each verb that changes something has its own limit for each operator principal, counted over
`ceiling_seconds` (SEC-39). All of them are stated in the local parameters file and none has a default,
so the API and the engine do not start without them:

| Parameter | Verb | `ceiling` in the refusal |
|---|---|---|
| `operator_resolution_limit` | resolve an operation | `operator_resolutions` |
| `operator_retry_limit` | retry a delete episode | `operator_retries` |
| `operator_keep_limit` | keep a machine | `operator_keeps` |
| `operator_suspension_limit` | suspend a tenant, or lift a suspension | `operator_suspensions` |
| `operator_account_status_limit` | record a provider account's status | `operator_account_statuses` |
| `operator_billing_limit` | record provider billing | `operator_billing_records` |

Each tenant has three more, counted over the same interval and stated the same way:

| Parameter | What it counts | `ceiling` in the refusal |
|---|---|---|
| `created_limit` | machines created | `machines_created` |
| `destroyed_limit` | deletes | `machines_destroyed` |
| `spend_limit` | satoshis reserved by creates and runway extensions | `spend` |

This control plane enforces all nine itself. The API counts the use in the transaction that admits the
request, after the replay of an earlier key and before any other write. Nothing in front of the API
enforces one.

A use past the limit answers `429`, `ceiling_exceeded`, with the ceiling, its limit, its interval and
`retry_after_ms`. Nothing was written. A replay of an earlier key spends nothing. First ask why the
limit was reached: a loop in a script is the case it exists for. Then wait for the interval to end, or
state an override in the parameters file and restart the API:

```json
"operator_ceiling_override": {"principal": "local-operator", "incident": "incident-7", "until": "2027-01-05T18:00:00Z"}
```

It lets one principal pass every operator ceiling until that instant, which is at most one day ahead at
the start. The principal must be one the operator authority names. Uses are still counted. Remove it
when the incident ends: after `until` it has no effect, and an API that starts with it says so.

## Records and events of the API

The API writes one JSON line an event on its standard output:

| `event` | Meaning |
|---|---|
| `audit_before_commit` | The record of a change with the outcome `intent`, written before its COMMIT is sent. This line alone does not show that a COMMIT was sent: a change that was rolled back because the line was late can still leave one. With no outcome line after it, read the operation or the row to learn whether the change landed. |
| `customer_audit`, `operator_decision` | The one record of the request, with the observed `outcome`. An operator use past its limit has `ceiling_override` with the incident, the ceiling, the limit and the use. |
| `operator_ceiling_override` | At the start: the stated override and whether it is `open`. |
| `read_asked_for_write_transaction` | A `GET` asked for a write transaction and was refused. It is a defect: report it with the `http_response` lines around it. |

- **Every change answers `500`, `internal`, retryable, and reads still work.** The API cannot write its
  output, so it refuses changes: the disk that holds the events file is full, or whatever read the
  output has gone. Free space or repair the destination, then restart the API. It does not try a
  broken output again by itself. The refused changes were rolled back and the same keys can be sent.
- **The API stops at its start with "the credential … was delivered to the API".** A provider account's
  credential is in the API unit's environment or among its credentials. Remove it from that unit: only
  the engine reads it. Treat it as exposed to the customer surface and replace it at the provider.
- **"unrecognized status of operation …"**, from a read or from an engine that does not start. A stored
  status is none of the five the release knows. Do not edit the row. Check that the running release
  matches the schema, stop, and escalate.

## Suspend a tenant

One request deletes every machine of a tenant and stops everything that the tenant can spend (API-58, WIR-39). [Abuse notices](abuse.md) has the commands.

- **From the answer on** the tenant cannot buy, extend or deposit. Reading, revoking a stolen token and logging in to a machine that still runs go on. A new token can spend no more than the old one.
- **Every machine is deleted**, with its disk, also one in a runway grace. One that is being ordered is deleted when it is there, and an order that nobody began fails without a charge.
- **The answer and `GET $OP/v1/operations/$ID`** show each machine. `gone` is the time of the provider's reading that proved it, else `null`. `succeeded` means that every deletion
  has ended, also one that failed.
- **A deletion that the provider refused** is `cancellation_unfinished`, as for any other. The same request with a new key tries every one of them again. One whose request was lost,
  for example because the engine died, is sent again by itself once a reading shows the server still there.
- **The money:** use is charged to that reading, the rest goes back to the balance, and the balance stays the tenant's. A payment that still comes is added.

**After a mistake,** lift the suspension. The balance can be spent again, and the customer buys new machines. **The deleted disks do not come back.** Until the suspension has settled, the
answer is `409`, `reason: "suspension_in_flight"`: a machine bought before that would be deleted too. To save a machine whose deletion has stalled, [keep its episode](#keep-or-retry-a-delete-episode) first.

```sh
auth | curl -s -H @- -H "Idempotency-Key: resume-$NOTICE" -H 'Content-Type: application/json' -d '{}' "$OP/v1/tenants/$TENANT/actions/resume" | jq
```

## Deposit attribution

`POST /v1/deposits/{id}/actions/attribute` is reserved on the operator listener but **not implemented**: it answers `unsupported` (see [scope](scope.md)).
There is no supported way to attribute an unmatched deposit. Record the case with its deposit id. Do not edit tenant or deposit rows by hand.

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
auth | curl -s -X POST -H @- -H 'Content-Type: application/json' \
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
- Every amount the API returns is an integer within ±(2⁵³−1) (WIR-1a). A row that would put
  its true-up, the account's balance, accrual or a month's amount, or the deployment's
  `required_sats` outside that range, or further outside it, is refused with `400` at
  `/amount_minor` (at `/voids_row_id` for a void) and nothing is stored. Check the amount and
  its minor unit. A row that brings an out-of-range amount back towards the range is accepted.
  A void's target may be written in upper or lower case; either names the same row and is
  checked the same way.
- That check runs against one database snapshot when the row is recorded. Funding credits, the
  engine's costs and pay-first discharges keep changing the same totals afterwards and are
  never refused for it, so a later change can still push an amount out of range. The read then
  fails with `500` `internal` instead of returning a wrong number; find the out-of-range
  account or cost and correct it with a void or credit note.

Do not record a pay-first order's invoice or its payment here. The retained order already
accounts for both: its confirmed payment discharges its own first-unit and setup cost, and the
pair must not be re-entered as a monthly invoice and payment (LDG-75). Record a separate
provider credit note under its own reference.

## Read provider billing

```sh
auth | curl -s -H @- "$OP/v1/provider-accounts/lab/billing?limit=50" | jq
```

The read (API-67, WIR-54) uses one snapshot and calls no provider:

- `rows`: recorded rows, newest first. Follow `next_cursor` for more; it is `null` on the last
  page. A `limit` or `cursor` whose percent-encoding does not decode is `400` at that field.
- `currencies`: per currency, `balance_minor` is what you owe the provider (invoices less
  payments, plus recorded cost no invoice covers yet), `accrual_minor` is that uncovered cost,
  and `accrued_months` lists it by UTC month. These cover all rows, not just the page.
- `coverage`: whether the held satoshis cover customer balances plus what is owed. `held_sats`
  is the observed total from the channel and watch-only output reads (0 when unavailable). `required_sats` is the
  right-hand side over the terms it could value; `headroom_sats` is the surplus, never
  negative. It includes the forward stress term: what customer balances and payables would cost
  if bitcoin lost 15% of its value. `complete` requires current holdings, every currency valued,
  every account [declared as paid directly in bitcoin](#declare-an-account-paid-directly-in-bitcoin)
  and a stored offer listing for each account a customer balance can buy from (D-124).
  `omitted_currencies` lists the currencies whose payables could not be valued (no rate, or an
  open rate outage). It stays empty when only a stress input is missing. Headroom
  is deployment-wide: never add it up across accounts, and never read it as assurance.
  `halt_in_force` reports the stored verdict. With the check enabled, the engine sets it
  on a computed shortfall, including during a rate outage. Missing or expired holdings
  preserve the verdict. Only a complete passing check with current holdings lifts it.
  An alarm clearing can therefore leave new deposits and creates blocked.
- `pay_first_orders`: every pay-first order of the account, even after its operation row was
  pruned, with the provider order, payment hash, decoded invoice amount, native amount, accepted
  conversion (`null` for BTC), the first confirmed payment of its own invoice, and the ledger
  entry or deficiency that carries its first-unit and setup costs. Large amounts here are
  decimal strings. A payment's `confirmed_at` is its first confirmation; its `amount_msat` is
  `null` until a provider read supplies the amount, and is filled in then without changing
  `confirmed_at`.

A pay-first order's cost is discharged only by a confirmed full payment of its own invoice: the
worker's paid record for that invoice's payment hash, or a provider read that lists that invoice
as paid, with the invoice's decoded amount known and the payment's amount at least that. An
invoice without a decoded amount is never discharged, whatever was paid. That includes an invoice the worker refused and someone paid outside the deployment: it
shows as the order's payment, but it never settles the customer's create, and it raises
`provider_payment_unrecorded`. Other payments on the same provider subscription do not discharge
it and are not shown as its payment; they raise `provider_payment_unrecorded`. An unpaid order in the same month stays
in `accrued_months` until a provider invoice covers that month.

## Declare an account paid directly in bitcoin

`bitcoin_direct` in a provider account's descriptor is your statement that the held bitcoin pays
that provider directly, with no exchange in between
([LDG-76](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/12-billing-and-ledger.md#L2350)). The software cannot check it.

**A wrong `true` is dangerous.** The solvency check then passes, lifts a halt and takes new
deposits although the held bitcoin could not pay that provider while an exchange is closed.

- The default is `false`. The deployment starts without the declaration.
- An account that needs an exchange must stay `false`. The check then stays incomplete: a halt
  that has started does not lift. A shortfall on the terms that can be valued still starts one.
- Every configured account counts, including one that takes no orders. One undeclared account keeps
  the whole deployment's check incomplete.
- The value must be the JSON boolean `true` or `false`. The API and the engine refuse to start on
  any other value.

Set it as the database owner, for one account you have confirmed:

```sh
psql -v ON_ERROR_STOP=1 service=provisiond-owner -c "UPDATE provisiond.provider_accounts
  SET descriptor = jsonb_set(descriptor, '{bitcoin_direct}', 'true')
  WHERE account = 'lab'
  RETURNING account, descriptor->'bitcoin_direct' AS bitcoin_direct"
```

The next check uses it, with no restart. Set it back to `false` before the account starts to be
paid through an exchange. A halt that the declaration lifted does not come back by itself.

## Alarms

Each reconciliation alarm is one JSON line on the engine's standard error:

```json
{"event":"alarm","component":"engine","name":"spend_window_ceiling","episode_id":"...","message":"...",
 "threshold_ms":0,"operator_action_required":true,
 "details":{"provider_account":"lab","operation_id":"...","reason":"daily_ceiling"}}
```

The engine checks after each resolve pass, from the current evidence: a later provider read that
settles a condition clears it. Each condition alarms once per episode: it does not repeat while
the condition holds and alarms again only if it clears and comes back. The open episodes are in
`provisiond.alarm_episodes`. The engine commits an episode before writing its line and marks it
written afterwards, so an engine stopped between the two writes the line again after restart
with the same `episode_id`, even if the condition cleared in the meantime. Treat two lines with
one `episode_id` as one alarm. A condition that comes back right after such a line, even before
the next pass, is a new episode with a new `episode_id`.

| `name` | Meaning | First action |
|---|---|---|
| `provider_payment_unrecorded` | Either of two triggers. (1) The latest provider page that decides, from the worker's own polls or a reconciliation read, lists a paid payment on this order's subscription other than the order's own invoice; a complete page without one clears this trigger, an incomplete one leaves it as it was. (2) The order has paid evidence and no payable decision, for example a refused invoice someone paid; that evidence is history, so no later page clears it. | Pull the lever. Read the order in the billing read and the payer's own record. If our payer paid it, find why the record is missing; if not, treat it as a payment from outside and escalate. |
| `provider_credit_or_saved_method` | The provider account has a saved payment method, or provider credit set to apply automatically. The worker refused to invoice. | Remove the saved method or turn off automatic credit at the provider. Then resolve the order (usually `absent` or `abandoned`). |
| `paid_undelivered_past_expiry` | The order's invoice is confirmed paid, the latest paid expiry the provider recorded for its machine (`details.paid_expiry`, even if shorter than an earlier one) has passed, and no delivery was observed while its paid period ran. A delivery counts whether or not the invoice was payable. An expiry that is not an RFC 3339 instant (`infinity`, a bare date) is ignored. | Resolve the create from the provider's record. Reconcile the payment and cost against the retained pay-first order. Record any separate provider credit note under its own reference. |
| `payables_headroom_shortfall` | Held satoshis are below customer balances, what is owed to providers and the forward stress term. `details` has both numbers and any omitted currencies. The same transaction halts new deposits, creates and extensions. Unsettled invoices on unexpired deposits are cancelled. On-chain credits can still increase the float. A shortfall that only payments credited since the last holdings read explain starts no halt: the next read decides. | Pull the lever on accounts that buy. Reconcile invoices and payments against the billing read and check the holdings on each rail. A [complete](#read-provider-billing) passing check lifts the halt. |
| `holdings_unavailable` | At least one funding-side holding read failed or the pair is beyond the transport deadline. The stored verdict stays in force. | Check the API funding watcher and restore both read-only endpoints. A complete passing check lifts an existing halt. Once the last counted check is older than `solvency_check_age_seconds`, `solvency_check_stale` follows and sales stop. |
| `solvency_check_stale` | No solvency check has counted for longer than `solvency_check_age_seconds` (LDG-40), or none has yet. `details` has `checked_at`, `null` if there never was one, and `max_age_seconds`. New deposits, creates and extensions are refused with the gate `solvency_check_stale`. This is no halt: invoices stay payable and are credited, metering, deletions and cancellations go on. | Look for `holdings_unavailable` first, and restore the balance reads. Otherwise check that the engine runs and how long a resolution pass takes (`resolution_sweep_complete`). Sales resume by themselves at the next counted check. If the alarm comes and goes, the parameter is too short: see [the solvency check](#the-solvency-check). In a profile without `channel_balance_treatment` no check runs, and the alarm stays. |
| `ledger_audit_mismatch` | The ledger audit found a mismatch and latched spending admission and balance reads off (LDG-70). A create admitted before the mismatch can still reach the provider's order call. | Pull the lever on every account that buys before collecting evidence, so a create already queued is refused at its next claim. Do not restart to clear the latch: it persists. Keep the database, collect the audit output, and escalate. Repair is an offline operator task. |
| `spend_window_ceiling` | A pay-first invoice was refused because it would cross the UTC day or month ceiling (`details.reason`). | Nothing was paid. Decide whether the order should proceed in the next window or be resolved `abandoned`. Change a ceiling only by a reviewed configuration change. |
| `unowned_provider_key` | A complete account pass found a temporary key the store binds to no operation (`details.provider_account`, `details.registration`, `details.tag`, `details.fingerprint`): a tag alone, a fingerprint-only provider, a lost registration reply or a pruned operation row. The sweep never deletes it. | Check whether the key is still needed, for example by a live machine or an operator. Remove it at the provider by hand if it is not; the episode clears at the next complete pass that no longer lists it. |
| `meter_late` | The usage meter of an account's machines is more than one cadence behind an increment that fell due (LDG-37). `details` has the account, its `cadence_seconds`, how many machines were behind and the oldest due time. Usage is not lost: the next pass charges the whole span, up to each machine's commitment. Past the commitment the cost is ours. An engine that was stopped for longer than two cadences writes this when it starts. | After a planned stop, none. Otherwise check that the engine runs and its passes complete (`meter_pass_complete`), then the database load. If it comes back, state a longer cadence. See [Metering cadence](#metering-cadence). |
| `rate_outage` | A billing currency has no rate (LDG-64). `details` has the currency, when the outage started, how many machines are priced in it and the earliest `deadline`. Customers are charged nothing in that time and we carry the provider's cost. Sales and extensions in the currency are refused. At the deadline every one of those machines is cancelled and its disk destroyed. A `started_at` of `null` means the store holds no observation that ever gave a rate, as after a loss of history. Each machine's outage then counts from the time it was last charged through, so **the deadlines hold all the same** and each machine has its own. Machines sold for a prepaid term are not in the count and are not cancelled. | Find why no pass accepts: see [The exchange rate](#the-exchange-rate). With no source configured this alarm is expected, and it is written once. Act before the deadline. |
| `cancellation_unfinished` | A cancellation that the system asked for (no runway, a suspended tenant, a rate outage past its bound) ended without proof that the machine is gone, and nothing repeats it. `details` has the episode, its `state`, the machine, the operation, the reasons and the account. `stalled`: the attempt failed. `uncertain`: its outcome is not known yet; the engine still reads, and it can settle or stall by itself. The machine may run on at our cost. One line for each attempt; it clears when the episode is retried or closes. | Read the machine at the provider. `stalled`: [keep the machine or retry the delete](#keep-or-retry-a-delete-episode). `uncertain` and not settled after a few passes: [resolve the operation](#resolve-an-operation). |
| `runway_grace_not_off` | The server of a machine whose paid time is over could not be switched off in the account's wind-down (D-181). `details` has the machine, the account, `since` and `delete_at`. Its customer uses it for nothing, at our cost. The engine asks again each minute, and the alarm clears when the server is read as off. | Switch the server off in the provider's console. If the account's calls fail, look for `provider_credential_refused` and `subject_skipped`. |
| `runway_grace_switched_on` | The server of a machine in a runway grace was off and is running again (D-181). Nobody asked the service for it. `details` has the machine, the account and `since`. The engine switches it off again. One line each time. | Find out who uses the provider's console or the project's token. If nobody of yours did it, replace the token. |
| `runway_revival_failed` | A customer extended a machine in a runway grace, and its server did not start in the account's wind-down (D-183). `details` has the machine, the account and `since`, when the customer paid. The reservation goes back as soon as the server is read as off, and until then it stays held. | Read the server in the provider's console. If it cannot start there either, tell the customer. The deletion waits an hour after the last failure. |
| `traffic_counter_unread` | The provider's traffic counter of a machine with a limit could not be read for `traffic_unread_seconds` (D-153). `details` has the machine, the account and `read_at`, the last reading. Until it is read, the machine is not stopped at its limit, and traffic over the provider's allowance is our cost. | Look for `subject_skipped` and `provider_credential_refused`, and see the machine's traffic in the provider's console. If it is near the allowance and the counter stays unread, delete the machine. |
| `traffic_allowance_smaller` | The provider states a smaller traffic allowance for this one server than for its type (D-153). `details` has the machine, the account, `allowance_bytes` of the server and `limit_bytes`, the bound that its customer accepted. The machine is stopped at that bound, so the headroom is smaller than planned, and gone where the bound is over the allowance. | Compare both numbers. If the bound is over the allowance, watch the machine's traffic in the provider's console. [Raise the headroom](hetzner.md#raise-the-headroom) before more is sold. |
| `subject_skipped` | One account, machine, operation or currency has data that a periodic pass cannot process, so the pass goes on without it. `details` has the pass, the subject and the error. The pass tries again each time; the alarm clears when it works or the subject is gone. Until then that subject is behind: `metering` is not charged, `exhausted` and `outage_bound` are not cancelled, `runway` has old dates, `offers` keeps the old listing. The API writes the same name with the pass `recovery_replay` when its recovery passes over a payment that can never be credited: `details` has the deposit, the incident, the rail, the error and a digest of the observation. That one is no episode, and a repeated recovery writes it again. | For `recovery_replay`, compare the wallet's record with the deposit and correct the balance by hand if the customer paid. Otherwise find the record or the provider's reply and correct it at its source. For a machine that is not charged or not cancelled, act before its paid time ends: the provider goes on billing. |
| `rate_source_excluded` | One source was left out of three or more passes in a row (LDG-60). `details` has the source, the currency, the first pass's time, the count, and the last reason: `silent` (no usable answer), `stale` (its price has reached the bound, is dated in the future or has no time) or `deviating` (outside the band around the median). | Compare the source with the others. The source set can only be changed in the configuration, with a restart. It clears when the source counts again. |
| `provider_credential_refused` | The provider refused the credential this account uses (`details.provider_account`). One line for each account configured with it. The engine sends nothing more on them. It is not an episode: each refusal writes its own line, with its own `episode_id`. | [Replace the credential](#replace-a-refused-provider-credential). |
| `provider_project_unproven` | The provider accepts the token of `details.provider_account`, but its project has no SSH key with the name in `project_marker` (D-151). Its machines are neither read as gone nor deleted, and nothing is bought. They run on and are charged. It is not an episode: the engine writes one line when it finds the key missing. | See in the provider's console whether the token's project is the right one. If it is, add the key again, and the next account pass goes on. If it is not, [replace the token](#replace-a-refused-provider-credential). |
| `unrecorded_provider_resource` | A complete account pass listed a billable machine that no `machines` row records, or on a Hetzner Cloud account one that was recorded gone before (`details.provider_account`, `details.external_id`). It is never auto-attached. | Identify the machine at the provider. Attach it to a tenant only as an operator action, or delete it at the provider; the episode clears when a complete pass no longer lists it unrecorded. On a Hetzner Cloud account it also stops all sales until then (D-152). |

The engine also writes one line with no episode when the store itself waits: "The designated synchronous standby has confirmed no COMMIT for
2000 ms, and every write waits for it: restore the standby". Requests then hang or time out, and nothing is lost: a caller that repeats its
request with the same idempotency key gets the first answer. Restore the standby as in [recovery.md](recovery.md). Do not remove it
from `synchronous_standby_names` to make the writes go on.

### The events in the log

The API and the engine print one JSON line for each event. `PROVISIOND_EVENTS=outcomes` leaves out what every transaction writes when it goes well, and keeps each commit that was rejected or is
unresolved, each discarded session and everything else. `all`, the default, prints every line. Use it while you look for a fault in the store itself. Any other value stops the start ([D-210](decisions.md#d-210-the-log-of-an-idle-service-reaches-back-days-and-the-stock-is-read-more-often)).

### The status page

With `PROVISIOND_STATUS_LISTEN=ADDRESS:PORT` the API and the engine each serve `GET /status` there: the open alarms as JSON, by kind, with
their count and the time of the oldest. It needs no login and names nobody. Keep it on a private address. [Its fields](kubernetes.md#the-status-page),
[why](decisions.md#d-193-a-status-page-for-the-open-alarms).

- `PROVISIOND_STATUS_ENGINE=HOST:PORT` is where the API finds the engine's page.
- `PROVISIOND_STATUS_DUMP=FILE` is the state of the database dumps, `{"last_good": TIME, "failed_since": TIME, "interval_seconds": NUMBER}`. A dump is late 30 minutes after its interval.
- `PROVISIOND_STATUS_TEST_ALARM=FILE` is where `api --test-alarm SECONDS` raises a test alarm, which ends by itself.

The API with a page needs all three, and does not start without them.

Four kinds are on this page only: `engine_round_late` (no resolution sweep without an error for 5 minutes: look at the engine), `dump_late` and `dump_failed` (look at the last dump), and `test_alarm`.
`standby_not_confirming`, `commit_observer_lost` and `database_checkout_failing` are the store's own conditions: look at the two database servers first.

## Machines in a runway grace

Where a Hetzner Cloud account states `grace_seconds`, a machine whose paid time is over is switched off and kept for a while at our cost (D-181).
The customer sees `ends_at`. The deletion begins two hours later, and later still while the service could not have sold an extension: an hour after the last such moment, and
at most 24 hours after `delete_at` (D-182). The customer's view does not show these times, so do not promise them.

```sql
SELECT g.machine_id, m.tenant_id, g.ends_at, g.delete_at, g.refused_at, g.off_at, g.revive_at,
       e.deletes_from
  FROM provisiond.runway_graces g JOIN provisiond.machines m ON m.id = g.machine_id
  LEFT JOIN provisiond.runway_grace_ends e ON e.machine_id = g.machine_id
 WHERE g.closed_at IS NULL ORDER BY e.deletes_from;
```

`refused_at` is the last moment at which an extension would have been refused on our side. `off_at` is `null` while the server is not proven off. `revive_at` is set while
a customer's extension switches the server on, and nothing is deleted in that time: `deletes_from` is `null`. When the
engine has not looked for three minutes, it is `delete_at` and 24 hours, the latest that it can be, until the engine looks again. What the graces cost us is in
`provisiond.operator_deficiencies` with the cause `runway_grace`. Each machine in a grace holds its place under `max_servers` and `max_month_cents`.

To end a grace sooner, delete the server in the provider's console: the engine finds it gone and closes the books. Its disk is lost. Taking `grace_seconds` out of the descriptor and restarting
the engine stops new graces, and those that are open keep their end.

## Metering cadence

The engine charges each machine once every `meter_seconds` of its provider account's descriptor
(OVR-19, LDG-37), powered off or not. It is the same number the wind-down reserve counts as usage
that may not be charged yet, so a longer cadence also reserves more for each new machine. The value
is at least one second. The engine reads it from the stored account on every pass, and it does not
change what a customer pays: the rounding is carried from one charge to the next.

A machine that is due and one that is late:

```sql
SELECT machine_id, cadence_seconds, mark, due_at FROM provisiond.meter_schedule ORDER BY due_at;
SELECT * FROM provisiond.meter_lateness;
```

While a machine's currency has no rate, its mark still moves and the customer is charged nothing.
The span is one `rate_outage` row in `provisiond.operator_deficiencies`, open until the rate returns.

## The exchange rate

The engine reads its sources once every `cadence_seconds`, leaves out the stale and the deviating ones,
and accepts the median if at least `quorum` sources remain. The rate is the lower median of the accepted
observations inside the window, worked out at that pass and stored with it. A pass below the quorum
changes nothing. When the newest observation passes its bound there is no rate, with or without a pass.

The sources are trading venues, read for the last trade of BTC/EUR: `kraken`, `bitvavo`, `binance`, `bitstamp` and
`okx`. For an account billed in USD each of these prices is multiplied by one EUR/USD trade, so without a usable one no source has a price. The [rate feed](rate-feed-proposal.md) page has an example configuration, the default set and what must be settled for any other
venue. With no source named there is no rate, nothing priced in a billed currency is sold, and the
engine says so at startup with `rate_sources_absent`.

**With three sources, one failure stops new sales until it returns.** Machines keep running meanwhile, their customers are
not charged for that time, and at `max_rate_outage_seconds` they are cancelled. Five sources tolerate two failures.
The first rate of a new deployment needs three accepted passes. A restart keeps the stored window.

These are in the local parameters file. The engine reads them once, at startup, and refuses to start if one
is missing. None has a default.

| Parameter | Meaning | What a change does |
|---|---|---|
| `rederivation_seconds` | The longest a live machine's `runway_until` may go without being worked out again (PRV-13e). Give the [recovery](recovery.md) commands the same number as `PROVISIOND_RECOVERY_INTERVAL_SECONDS`: it is the length of the grace after a restore. | A longer interval reacts later to a rising rate, so more of a machine's reservation can be spent before it is cancelled |
| `rates.sources` | The fixed source set (LDG-61): an odd number, three or more, or none. The engine does not start with a name it does not know. | Only at a restart. With a venue in the set, `rates.currencies` may state `EUR` and `USD` alone. |
| `rates.cadence_seconds` | Time between passes. A window must hold at least three of them. | |
| `rates.staleness_seconds` | The age at which a source's price no longer counts, from the source's own time for it. An accepted observation gives a rate until its oldest counted price reaches that age (LDG-59). State at least the usual age of a price when it is read, plus the time between passes, plus the passes that may fail in a row: with prices up to 60 seconds old, a pass every 60 seconds and two failures, 240. | Applies to observations accepted from then on. A longer bound does not bring an ended rate back. |
| `rates.deviation_band_bps` | How far from the median a source may be, in hundredths of a percent (LDG-60) | |
| `rates.usd_per_eur` | Needed when a venue prices USD. `reference` is what a euro costs in dollars, as text such as `"1.06"`; `band_bps`, at most 1000, is how far from it Kraken's last EUR/USD trade may be; `staleness_seconds` is the age at which that trade no longer counts. | Only at a restart. **Correct `reference` when the market has moved by half the band**, or sales in USD stop at its edge. |
| `rates.currencies.<code>.window_seconds` | The length of the window (LDG-58) | Takes effect at the next accepting pass. A larger one never ends an outage by itself. |
| `rates.currencies.<code>.quorum` | How many sources must remain, three or more | |
| `rates.currencies.<code>.minor_scale`, `haircut_bps` | The currency's decimal places, and the conversion margin stored with each observation (LDG-4). The margin is 0 to 10000. | The engine does not start while a currency that an account bills in has none, or one out of range. The error names `rates.currencies.<code>.haircut_bps`. Not needed for BTC, nor for a pay-first account. |

How long an outage may last is `max_rate_outage_seconds` in each provider account's descriptor. Customers
see it in every offer, except one sold for a prepaid term, which says `null` because no outage cancels it. All accounts must state the same value or the engine refuses to start. A new value
moves the deadline of an outage already running, so lowering it can cancel machines at once.

Change this value, and any part of a descriptor that sets a price such as `margin_bps`, with the API and the
engine stopped. Each reads the descriptors once, at startup, while the solvency check and the deadlines read
the stored row. An API that keeps running sells at the old margin.

What the rate is, and when each machine would be cancelled:

```sql
SELECT currency, available, value FROM provisiond.current_rates;
SELECT accepted_at, observed_at, staleness_bound_seconds, source, rate_num, rate_den, window_rate_num, window_rate_den
FROM provisiond.rate_observations WHERE currency = 'USD' ORDER BY acceptance_order DESC LIMIT 5;
SELECT machine_id, deadline FROM provisiond.outage_deadlines ORDER BY deadline;
SELECT currency, source, reason, passes, since FROM provisiond.rate_source_exclusions;
```

Never write to `provisiond.rate_observations`. Its rows decide what past time was charged.

Each pass writes one `rate_pass` line with what every source answered:

```json
{"event": "rate_pass", "currency": "EUR", "accepted": false, "median": null,
 "quotes": [{"source": "kraken", "price": "45310.00", "quoted_at": "2026-12-29T17:15:29Z", "age_ms": 2100, "left_out": null},
            {"source": "bitvavo", "left_out": "status_503"}]}
```

For USD the line also has the trade that converts, and `refused` says why it does not count:

```json
"usd_per_eur": {"price": "1.06264", "quoted_at": "2026-12-30T06:20:11Z", "age_ms": 9400, "refused": null}
```

`price` is the price of one bitcoin, `age_ms` the age of that trade, and `left_out` why the source did not count:

| `left_out` | Meaning |
|---|---|
| `stale` | The last trade is older than `staleness_seconds`, or later than the pass |
| `deviating` | Outside the band around the median |
| `usd_per_eur_outside_band` | The EUR/USD trade is outside the band around `rates.usd_per_eur.reference`. Look at the market first. If the market has moved, correct `reference` and restart the engine. If it has not, leave it: the trade is wrong. |
| `usd_per_eur_stale` | The EUR/USD trade is older than its own `staleness_seconds` |
| `usd_per_eur_` and any reason below | Kraken gave no EUR/USD trade, for that reason |
| `resting` | The venue asked for a pause, and it is not over |
| `deadline`, `unreachable` | No whole reply within 5 seconds, or no verified connection |
| `status_NNN`, `refused` | The venue refused. A redirect is `status_30x`. |
| `unreadable_reply`, `not_json`, `unexpected_reply`, `wrong_pair` | Not the reply this venue is known for. If it lasts, the venue has changed its interface: that needs a new release. |
| `no_trade`, `no_trade_time`, `trade_in_the_future`, `no_usable_price` | A reply without a trade that can be used |

### Watch the sources before go-live

This reads the venues for a stated number of seconds, as the engine would, and prints one line for each pass:

```bash
PROVISIOND_LOCAL_PARAMETERS=/path/to/parameters.json engine --watch-rates 10800
```

It opens no database and starts no engine. It reads the `rates` block after validating a complete local parameters file. The last line,
`rate_watch_ended`, counts the passes, the accepted ones, how often each source was left out and why (the reasons of the table above), and in
`lapsed_before_a_pass` how often an accepted price had run out before the next pass. In service each of those is a short
time in which nothing is sold and nothing is charged. If the count is not close to zero, raise `staleness_seconds`
or add two sources.

## Shared Lightning and customer API ingress

Use the [Lightning rail runbook](lightning.md) to set up the node identity, four-method credential
and invoice replay. Use the [invitation runbook](invitations.md) to admit customers.

`PROVISIOND_API_CONNECTIONS` defaults to 128 and `PROVISIOND_OPERATOR_CONNECTIONS` to 16. Each
listener stops accepting while its own slots are occupied. Headers have a 16 KiB bound and the
request must reach the API within five seconds. One address
holds at most an eighth of the customer connections, and at least four. Bodies have an 8 KiB limit.
Authenticated machine creation accepts up to 2 MiB, one at a time for each customer and two for
all. Replies have a five-second write deadline.

Set `PROVISIOND_TRUSTED_PROXIES` to comma-separated CIDRs or `none`. Mainnet and non-loopback
customer binds require an explicit value. The operator listener remains loopback. The trusted
proxy must append its observed upstream address to `X-Forwarded-For`. Trust only the proxy's own
addresses. Use network rules to let only the HTTPS proxy reach the cleartext customer API port.
Keep other workloads and translated peers outside the trusted ranges, or shut them out of the port as
the [cluster package](kubernetes.md#who-reaches-what) does. The API uses the last entry for a trusted
peer and refuses a request without a usable one ([D-195](decisions.md#d-195-the-last-forwarded-address)). Direct peers'
forwarding headers are ignored. Source limits group IPv6 callers by /64. Each listener applies
source limits before credential lookup and keeps source counters apart from principal counters.
Each source table holds 4,096 counters and replaces the oldest when full. Tenants sharing a
source address, such as behind one NAT, share its allowance. `read_limit` and `write_limit` are
those of one customer. Set `source_read_limit` and `source_write_limit` for the combined traffic
expected at a shared address. Without them an address has the allowance of one customer, and one
customer can use it up for the others ([D-211](decisions.md#d-211-an-address-and-a-customer-have-separate-allowances)).

Each API replica needs `PROVISIOND_API_READ_REQUESTS + PROVISIOND_API_WRITE_REQUESTS + 6` ordinary
PostgreSQL connections. Both settings default to 1. A public deployment must raise both request
settings above 1 so a busy customer checkout leaves capacity for other requests. The ordinary pools
serve both listeners. The six cover the two periodic read checkouts,
three periodic write checkouts and one checked-message connection. Add all API replicas, the
engine's budget and other ordinary users before setting PostgreSQL's connection limit. Keep the
reserved administrative connections outside the sum. The checkout deadline remains 250 ms.

`PROVISIOND_PENDING_DEPOSIT_LIMIT` defaults to 2 and `PROVISIOND_ACTIVE_DEPOSIT_LIMIT` to 4. The
limits include in-flight mint reservations. The Lightning rail watches 32 deposits for all customers. The
last eight of them are for customers with a machine. The dual-rail regtest configuration can declare
`watch_range_end` as the inclusive high index of the imported range, default 9999.

## Profile parameters used here

The six limits and the override of [operator ceilings](#operator-ceilings) are in the local parameters
file, with `destroyed_limit`. Restart the API after changing one.

### The solvency check

Set `channel_balance_treatment` to `exclude_encumbered` or `face_value` in the local parameters
file to enable the rail-backed solvency check. Each enabled profile must choose a treatment.
`face_value` includes what the node has in payments that it is still sending, and can show coverage
when the funds are unavailable for immediate use. `exclude_encumbered` leaves that part out. Neither
counts a payment that is still arriving.
Both include watch-only outputs at or above `confirmation_depth`. The old `held_sats` input
is refused at startup. The API and engine both read the setting on startup. A profile without
the check reports an incomplete holding, preserves any stored halt and sells nothing.

`solvency_check_age_seconds` is the greatest age of the last counted check at which a deposit, a create or an
extension is still accepted (LDG-40). It is required, in whole seconds, and has no default. Restart both processes
after changing it. A check runs a second after each resolution pass and uses balances up to two seconds old,
so the age in normal operation is a few seconds plus the length of a pass. The pass waits for each provider's
replies: take the longest time between two `resolution_sweep_complete` events, slow providers included, and state several
times that. If every check takes longer than the parameter, sales never resume. A long value sells for that
much longer after the balances can no longer be read. The time of the last counted check:

```sql
SELECT solvency_halt, solvency_checked_at, clock_timestamp() - solvency_checked_at AS age FROM provisiond.funding_health;
```

A solvency refusal is `503 halted` with `details.gate: "solvency"` on deposit creation, machine
creation and runway extension, or `"solvency_check_stale"` when the last check is too old. Cancellation and deletion are still available. A destination
already issued on-chain remains payable. The deposit view reports both the gate and whether
its unsettled Lightning invoice was cancelled. See [D-133](decisions.md#d-133-observed-holdings-for-the-local-solvency-check).

For LDG-70, run `recovery audit-ledger TENANT_ID` with the usual recovery database settings.
It checks the running balance against the independently summed ledger under the tenant lock.
A mismatch records the latch and exits 1. After the latch, balance reads return `503 halted`
with the solvency gate. Repair the ledger offline before restoring admission.

Offer billing units, traffic limits and cancellation bounds may be stated per offer under
`billing_unit`, `traffic_bound` and `cancellation_bound` in the account descriptor or reported
with the offer. The billing unit has `seconds` and an explicit string or null `native_floor`.
State the LNVPS cancellation bound per offer using its provider-local date. Missing required
terms withhold the offer. A create naming the account of a remembered withheld offer returns
`400 invalid_request` with `details.reason: "offer_not_sellable"`. If the account is omitted and
no eligible account can supply the offer, the response is `409 conflict` with
`details.reason: "no_eligible_provider_account"`.
