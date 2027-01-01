# Hetzner Robot auction servers

The driver has only been exercised against a local stand-in. It cannot sell dedicated servers
before RB-B supplies operating-system installation.

## Webservice login

Use a dedicated Hetzner account. Robot has one webservice user per account and that login reaches
every dedicated server in the account. An account of its own keeps unrelated contracts outside
the credential's reach and keeps their traffic out of the account's shared request allowance.

In Robot, open **Settings → Web service and app settings** to create the webservice user.
To activate ordering, use **Administration → Settings → Web Service Settings → Ordering**.
Account reads remain available when only the ordering namespace returns HTTP 401.
[Robot webservice reference](https://robot.hetzner.com/doc/webservice/en.html#activation)

Register a separate SSH public key with a unique name and set that name as `project_marker`.
Discard its private key. The engine checks for the marker during account sweeps and before using
an unproven login. Put the username on the first line and the password on the second in one file in
`CREDENTIALS_DIRECTORY`. Set `credential_name` to the file's name. Only the engine needs that file.
It uses HTTP Basic over certificate-verified HTTPS to `robot-ws.your-server.de`.

A login refusal on any path outside `/order/` stops the credential and raises
`provider_credential_refused`. Replace the credential, restart the engine and record the account
as healthy. Three failed logins can lock the source address out for ten minutes.

## Account descriptor

```json
{
  "kind": "hetzner_robot",
  "credential_name": "robot",
  "project_marker": "dedicated-auction",
  "untouchable": [],
  "allow_orders": false,
  "currency": "EUR",
  "price_basis": "net",
  "max_servers": 5,
  "max_month_cents": 20000,
  "max_offer_month_cents": 8000,
  "min_memory_gb": 32,
  "max_offers": 10,
  "image": "ubuntu-24.04",
  "delivery_alarm_seconds": 5400,
  "margin_bps": 1000,
  "meter_seconds": 60,
  "call_seconds": 30,
  "read_seconds": 10,
  "visibility_seconds": 120,
  "resolution_seconds": 120,
  "hold_seconds": 5,
  "margin_seconds": 120,
  "negative_seconds": 5400,
  "max_rate_outage_seconds": 21600
}
```

- `allow_orders` defaults to false. Production rejects true until RB-B. The stand-in may use
  true to exercise real-order behavior using disposable fixtures.
- `untouchable` lists pre-existing foreign server numbers. An unlisted foreign server raises
  `unrecorded_provider_resource` and blocks new orders. Only a store-owned number with durable
  auction transaction attribution is eligible for a changing request. Listed numbers can
  never attach to an order or be cancelled by the driver.
- `max_servers` and `max_month_cents` are hard account caps. The caps count unsettled creates
  and machines whose disappearance has yet to be confirmed. A cap of zero stops new orders.
  Robot's order channel has 20 requests per day. A provider throttle closes the local channel for
  the reported interval and raises `provider_rate_limited` with the account and request path.
- `max_offer_month_cents`, `min_memory_gb`, and `max_offers` select the cheapest eligible auction
  machines, sorted by monthly cost and then hourly cost. The price includes the mandatory Primary
  IPv4 add-on in the offer's region and uses either net or gross invoice amounts.
- Eligible offers have an x86-64 processor, unlimited traffic and zero setup fees. `disk_gb` sums
  the advertised drives. They are several physical disks and the sum is raw capacity. The offer
  uses the region code and lists Ubuntu 24.04 as the image RB-B will install.
- Set `account_sweep_seconds` to 60 in the engine parameters. An order in delivery retains its
  reservation and raises `provider_delivery_overdue` with the operation ID after
  `delivery_alarm_seconds`. Robot publishes no delivery deadline. While it delivers, the
  operation is open and `error.details.reconciliation.in_progress` records the matched order.
- The service keeps `user_data` until the create settles. RB-A sends neither that text nor
  customer access keys to Robot.
- Omit `grace_seconds`. At the end of a machine's runway, the engine routes it for cancellation.

## Cancellation and cleanup

The engine first requests immediate cancellation. A dated cancellation can succeed while the
server remains visible and billable. Read the machine state and `effective_cancellation_date`.
Dates use Europe/Berlin. A future date raises `provider_cancellation_delayed`. A direct
`SERVER_NOT_FOUND` response is the proof of absence. The Primary IPv4 and included IPv6 network
are expected to go with the server. Review any surviving address reported by the account pass.
While a dated cancellation is pending, the engine reserves available funds at the current rate
through the effective instant and records any remaining cost as an operator deficiency.

After the last cancellation, check the account's servers, IPs, subnets and active auction
transactions in Robot. The transaction history can still show a ready order for a machine
that is already gone. Keep the account marker. Compare temporary key names with the operation
IDs in the store. Once an operation has settled and its server has finished provisioning, remove
its throwaway registration in Robot. The sweep reports these keys for manual cleanup because an
SSH fingerprint identifies the public key. It cannot distinguish two registrations of that key.

```sql
SELECT resource_kind, resource_id, observed_at
FROM provisiond.cleanup_reports WHERE provider_account = 'robot';

SELECT id, kind, status, machine_id
FROM provisiond.operations WHERE provider_account = 'robot'
  AND status IN ('queued', 'running', 'needs_reconciliation');

SELECT id, state, effective_cancellation_date
FROM provisiond.machines WHERE provider_account = 'robot' AND meter_stopped_at IS NULL;
```

After cleanup, each query should return zero rows. The decision record covers the request budget
and the departures that keep this stage limited to the stand-in. [D-213 onward](decisions.md#d-213-auction-identity-survives-the-worker)
