# Hetzner Cloud machines

How to sell Hetzner Cloud servers from one project, with limits on what they can cost. The reasons are in
[D-151 to D-154](decisions.md#d-151-a-driver-for-hetzner-cloud). The tests run against
[a stand-in](regtest.md#hetzner-cloud-machines-that-do-not-exist). [One real server](#what-the-first-live-server-showed) was bought, used and deleted on 2026-12-30.

## The project and its token

Make one project at Hetzner that is used for nothing else. The engine reports every server in it that it did not order, and the caps count only
its own. Make one API token there with **Read & Write**. A token belongs to one project and reaches no other.

Mark the project: add one SSH key to it in the console, with a name that no other project has, and state that name as `project_marker`. Make a new key pair for this
and throw the private half away, because the provider takes each public key once in a project and nobody has to log in with it. The engine looks for this key at its start and in each account
pass. If the token belongs to another project, the key is not there. The engine then believes no answer, buys and deletes nothing, and raises
`provider_project_unproven`. Leave the key there while the account exists.

Put the token alone in a file of the engine's credentials directory (`CREDENTIALS_DIRECTORY`), for example with systemd's `LoadCredential=`.
`credential_name` is the file's name. The engine reads it once, at its start, and sends it to `api.hetzner.cloud` only. The API process does not need it.

When the provider refuses the token, the engine stops all calls on the account and raises `provider_credential_refused`: see
[the runbook](runbook.md#replace-a-refused-provider-credential). Machines that run go on running and costing money until then.

## The account

One row in `provisiond.provider_accounts` for the project. Two rows with the same token or the same marker do not start, because each row has caps of its own. Its descriptor:

```json
{
  "kind": "hetzner_cloud",
  "project_marker": "provisiond-pilot",
  "credential_name": "hetzner",
  "allow_orders": true,
  "currency": "USD",
  "price_basis": "net",
  "max_servers": 5,
  "max_month_cents": 3000,
  "traffic_headroom_percent": 50,
  "traffic_unread_seconds": 600,
  "offers": [
    {"id": "small-cx", "name": "2 shared cores, 4 GB, 40 GB", "server_type": "cx23", "location": "nbg1", "image": "ubuntu-26.04"},
    {"id": "small", "name": "2 cores, 4 GB, 80 GB", "server_type": "cpx22", "location": "hel1", "image": "ubuntu-26.04"}
  ],
  "margin_bps": 1000,
  "meter_seconds": 60, "call_seconds": 60, "read_seconds": 10, "visibility_seconds": 60, "resolution_seconds": 10,
  "hold_seconds": 5, "margin_seconds": 60, "negative_seconds": 900, "max_rate_outage_seconds": 21600,
  "grace_seconds": 259200
}
```

| Setting | What it is |
|---|---|
| `project_marker` | The name of the SSH key that marks the project: letters, digits, `_` and `-`, at most 63 |
| `currency` | What the provider bills the account in, `EUR` or `USD`. If the provider's API states another one, nothing is sold. The [rate feed](rate-feed-proposal.md) must price it |
| `price_basis` | `net` if the invoice has no tax that you must bear, else `gross`. It decides the cost that prices and caps start from |
| `max_servers` | The most servers at once. It counts those that run, those being ordered, those with an unknown outcome and those whose deletion is not confirmed |
| `max_month_cents` | The most that a UTC month can cost, in cents of `currency`. This month: what it cost so far and the worst case to its end. The next one: every server for the whole month |
| `traffic_headroom_percent` | The part of the provider's allowance that is not sold. A machine is deleted at the rest. 50 if it is not stated |
| `grace_seconds` | How long a machine is kept, switched off and at your cost, after its paid time: 1 second to 30 days, and never longer than was paid for it. Without it the machine is deleted at once |
| `traffic_unread_seconds` | After how long without a reading `traffic_counter_unread` is raised |
| `offers` | What is sold. Price, stock, allowance and processor come from the provider. A type that is missing, deprecated or not available there is sold out |

The month's cap often comes before the count. **The provider's API and price list leave the IPv4 address out: it costs $0.0010 an hour and
$0.60 a month more.** The driver adds it, and so does this table, for servers in Helsinki in an account billed in USD without tax, as the API gave them on 2026-12-30.
[One command](#read-the-project-before-you-sell) reads the prices of today:

| Type | An hour | A whole month in the caps | $30 holds | $100 holds | A grace of 72 hours costs us |
|---|---|---|---|---|---|
| `cpx02` | $0.0106 | $6.74 | 4 | 14 | $0.77 |
| `cpx12` | $0.0186 | $11.74 | 2 | 8 | $1.34 |
| `cpx22` | $0.0322 | $20.24 | **1** | 4 | $2.32 |
| `cx23` | $0.0114 | $7.24 | 4 | 13 | $0.83 |
| `cax11` | $0.0122 | $7.74 | 3 | 12 | $0.88 |

A whole month here is the server's monthly price and 744 hours of its address. `max_servers` can hold less. In Nuremberg and Falkenstein the `cpx` types cost more,
`cpx22` for example $0.0378 an hour, and `cx23` and `cax11` the same. An offer in a place where its type is not in stock is sold out. **Stock changes within hours,** in each place by itself: the command shows it.

**What the caps do not hold:** traffic over the allowance, and a price that the provider raises for servers that already run. When a price rises, read the new sum in the
console and delete what is too much.

**A server or an address that the engine does not know stops all sales** of the account, because it costs money that no cap counts. The alarm
`unrecorded_provider_resource` names it. Remove it at the provider: the next account pass sells again. After a deletion the provider can take a moment to remove
the address, and a pass in that moment stops sales until the next one.

The two caps have no default, and an account without both does not start. `account_sweep_seconds` in the parameters is the interval of the
traffic readings: use 60.

An image has the same name for both processors, and the server gets the one of its type. The provider refuses an image that it no longer has, and the create then fails without a
charge. The listing does not check images. The command below does.

## Read the project before you sell

```sh
CREDENTIALS_DIRECTORY=/path/to/credentials engine --check-provider hetzner < descriptor.json
```

It reads the provider's real API once, with the descriptor above and the token in the file `credential_name`. It needs no database, and it cannot change anything, whatever the token may do: its
client has no way to send a request but `GET` (D-205). One line for each offer has the account's currency, the price with the IPv4 address, stock, allowance and `architecture`, `image_exists`: whether the provider has the image for
that processor, and `caps_hold`: how many the two caps hold in an empty project. The last line counts the project's servers, keys and addresses. It ends with an error if the provider
refuses the token, if no key has the name in `project_marker`, or if the account is billed in another currency than the descriptor states. The error names the right one.

## What a customer gets

- **An order** has one Ed25519 key, an optional `user_data` of at most 32 KiB, and `image` `null` or the offer's own. Labels are kept in the service and
  not sent to the provider. The server's name is the first part of `hostname` with 8 characters of the operation's identifier.
- **The offer** has `image`, `architecture` (`x86_64` or `aarch64`, and `null` from a provider that does not say),
  `"size": {"cpus": 2, "cpus_shared": true, "memory_gb": 4, "disk_gb": 40}` as the provider's list has it (`null` where it is not known), `"traffic_bound": {"limit_bytes": N}` and says in `traffic_disclosure` that a machine that reaches it is deleted.
- **The machine view** has `"traffic": {"limit_bytes": N, "used_bytes": N, "observed_at": "…"}` for this month's outgoing traffic, and `end_reason`:
  `null`, `customer`, `runway_over`, `rate_outage`, `traffic_limit` or `other`.
- **"Sold out"** is `invalid_request` with `details.sold_out` `true`. It means that a cap is reached, that the project holds something unknown, or that the provider has none left.
- **The same key twice:** a second order with a key that is still registered fails with a conflict that says so. The key is free again about a minute after
  the first machine runs.

### When the paid time is over

With `grace_seconds`, the machine is switched off and not deleted. Its view then has `"state": "stopped"` and

```json
"grace": {"ends_at": "2027-01-04T10:00:00Z"}
```

- **`grace` is `null` at all other times.** `ends_at` never moves. Show it as the last moment to renew. For some seconds after the end of
  the paid time the state can still be `running`, and `committed_sats` goes to 0 when the machine is seen off.
- **Nothing is charged while it is off,** and what was reserved and not used is in the balance again.
- **To renew, send `extend-runway`** ([the request](local-prototype.md#extending-a-runway)) as for a running machine, after a deposit if the balance is too low. It costs the added time at the present
  rate and, as in a purchase, what the end of the machine needs. The reply is `200` with the machine view: `grace` is `null` and the state is still `stopped`. Read the view until the state is `running`: same
  server, disk and address. The bought time counts from that moment, so read `runway_until` again then.
- **If `grace` comes back** with the same `ends_at` and `committed_sats` is 0, the machine could not be switched on. Nothing was charged. Send a new request with a new key.
- **Deleting it** works at once, as for a running machine, and `end_reason` is `customer`. Otherwise it is deleted after `ends_at`, and `end_reason` is `runway_over`.

`extend-runway` is refused in a grace for the same reasons as at any other time:

| Reply | What it means here |
|---|---|
| `409 conflict`, `reason: cancellation_committed` | The deletion has begun. The machine is lost |
| `409 conflict`, `reason: state` | The machine is gone, or it still exists and its usage cannot be counted reliably, which only the operator can repair. Read the view: only `deleted` means that it is gone |
| `402 insufficient_balance` | `available_sats` and `required_sats` say how much to pay in first |
| `400 invalid_request` with `required_sats` | `max_commitment_sats` is lower than the price |
| `400 invalid_request` with `field` | The request itself is wrong, or the time is too long to price |
| `403 suspended` | The tenant is suspended |
| `429 ceiling_exceeded` | The tenant's spending limit for this interval is used up. `retry_after_ms` says when to try again |
| `503 halted`, `gate: solvency`, `solvency_check_stale` or `rate_unavailable` | The service cannot sell now. Try again. The machine is not deleted while this lasts and for an hour after it, up to a day |

A refusal takes no money. **A payment that comes after all of this stays as balance** of the tenant and can buy another machine: it brings no deleted machine back.

`user_data` can hold a secret, for example a one-time key. The provider gets exactly the customer's text, and nothing is joined to it. It is in the
stored request until the create settles, and then in no table. No log and no answer shows it. It is in the database's write-ahead log and in
backups made in that time, and the server's own metadata service shows it to every program on the machine. PostgreSQL must not log the parameters of statements, or the text can reach its log:
set `log_parameter_max_length = 0` and `log_parameter_max_length_on_error = 0`. A text with U+0000 is refused.

## Stop selling

This stops at once every order that has no licence yet, also those that wait in the queue, and touches no machine:

```sql
UPDATE provisiond.provider_accounts SET descriptor = descriptor || '{"max_servers": 0}' WHERE account = 'hetzner';
```

An order that was licensed seconds before can still be sent, so read the project once afterwards.

`"allow_orders": false` with a restart of the API and the engine also refuses any order in the driver itself. Reading, metering and deletion go on in both cases.

To delete every machine of one customer, see [abuse notices](abuse.md).

If the service cannot run, delete the servers in Hetzner's console: the engine then finds them gone and stops their meters. If the token may have leaked, delete it
there first.

A deletion that ends without proof raises `cancellation_unfinished` when the system asked for it, and nothing repeats it: see
[the runbook](runbook.md#alarms).

## Raise the headroom

The engine reads `traffic_headroom_percent` at its start. Set `max_servers` to 0, change it, restart the engine, and read the offer: `limit_bytes` must be the new one. Then
set `max_servers` back and sell again. A machine that runs keeps the limit that its customer accepted.

## Check that the project is empty

After the last machine is deleted, the console must show **no server, no Primary IP and no SSH key but the marker**. An address without a server costs money, and the engine never
deletes one: remove it by hand.
The engine compares the project with its records in each account pass and raises `unrecorded_provider_resource` for a server or an address
(`primary_ip-…`), and `unowned_provider_key` for a key. A key is left over when the reply to its registration was lost. Remove it by hand: until then
nobody can order with that public key.

```sql
SELECT resource_kind, resource_id, observed_at FROM provisiond.cleanup_reports WHERE provider_account = 'hetzner';
SELECT id, state, end_reason FROM provisiond.machines WHERE provider_account = 'hetzner' AND meter_stopped_at IS NULL;
```

Both must be empty.

## What the first live test must read

A real account, order or payment needs an explicit approval first: see [what is claimed](scope.md). Do it with `max_servers` 1 and a small `max_month_cents`, and record each answer with its date.

1. **Counter freshness.** Send a known amount, for example 20 GB, and note when `outgoing_traffic` shows it. Do it once with one long connection
   and once with many. The age decides whether [D-153](decisions.md#d-153-a-machine-with-a-traffic-allowance-is-sold-and-deleted-at-half-of-it) can end.
   Note the speed too: the provider publishes none. Read `included_traffic` of the server itself: if a server that is made during the month has
   less than its type states, [raise the headroom](#raise-the-headroom) before anything is sold. At the end of a month, note when the counter goes back to zero: the engine expects
   it within six hours after midnight UTC.
2. **Price.** Compare the offer's cost with the console's price for the server and the address, and see whether the invoice adds tax.
3. **The billed hour.** Delete a machine after some minutes and read what the console charges. The caps assume a whole begun hour for the server and for the address.
4. **Deletion.** After `succeeded`, look in the console for the server, both addresses and the key. Note how long it took,
   and how long an address stays in the list after its server.
5. **The replies' form.** See how long a new server takes to appear in the list and in a direct read. The first complete account pass shows that the lists are read. A `404` must be accepted as absence: the deletion above shows it.
6. **The login.** Log in with the customer's key over IPv4 and IPv6, and see that `user_data` ran. Note the time from the accepted create until port 22 answers.
7. **Who can still read `user_data`.** See whether any reply of the provider's API gives it back, and whether the metadata service on the
   machine still gives it a day later and after a restart. A one-time key in it must be of no use by then.

## What the first live server showed

One `cx23` in Nuremberg, 2026-12-30, 31 minutes, in an account billed in USD. One measurement each, so no promise.

| Question | Answer |
|---|---|
| From the accepted order | in the project's list after 7 s, `running` after 9 s, port 22 after 36 s, a login after 41 s, over IPv4. Port 22 answers over IPv6 too |
| Deletion | the server left the list after 3 s, its addresses after 10 s, the engine's key after 13 s |
| Price | the console showed $0.01 for the project, without tax. The price list says $0.0114 for the begun hour |
| `included_traffic` | 0 in the first seconds, then the allowance of the type. The driver reads the 0 as "not stated yet" |
| `outgoing_traffic` | **still 0 when the last byte of 2 GB was 25 minutes old.** Its real age is not known, so point 1 above is open and the headroom stays |
| `user_data` | it ran. The API's reply for the server does not have it. **The metadata service on the machine still gives it to every program, also after a restart** |
| The addresses | not in the project's list in the first seconds |

After its start the engine sold nothing for about two minutes: a price needs three readings, one each `cadence_seconds`.

## Published facts

Read on 2026-12-29 at docs.hetzner.cloud and docs.hetzner.com:

- "Your server's bill will never exceed its monthly price cap." and "We always round up the hourly usage of a server."
- "We only bill for outgoing traffic. Incoming and internal traffic is free." The allowance is `included_traffic` of the server type in its location.
  Whether a server that lives for a part of the month has the whole allowance is not stated.
- An IPv4 Primary IP costs money also when no server uses it. An IPv6 network is free.
- 3600 requests an hour for each project, one more each second.
