# Hetzner Robot auction servers

The driver exercises auction ordering, Ubuntu installation and cancellation against a local
stand-in. Production refuses `allow_orders: true` pending live verification of the ordering
channel and the included installation.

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
  "rescue_seconds": 900,
  "first_start_seconds": 900,
  "installation_seconds": 3600,
  "min_ready_seconds": 3600,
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

- `allow_orders` defaults to false. The stand-in uses true to exercise ordering with disposable
  servers. Production requires CNF-180 for this channel and a live installation before sales.
- `untouchable` lists pre-existing foreign server numbers. An unlisted foreign server raises
  `unrecorded_provider_resource` and blocks new orders. While a recent order has no matched server,
  a new server is reported only when there are more of them than such orders. Only a store-owned number with durable
  auction transaction attribution is eligible for a changing request. Listed numbers can
  never attach to an order or be cancelled by the driver.
- `max_servers` and `max_month_cents` are hard account caps. The caps count unsettled creates
  and machines whose disappearance has yet to be confirmed. A cap of zero stops new orders.
  Robot's order channel has 20 requests per day. The server paths share 200 requests per hour.
  Rescue boot and reset have separate allowances of 500 and 50 per hour. A throttle raises
  `provider_rate_limited` with account and path. For the order or server paths, wait for the local
  channel closure to expire. For boot or reset, check the affected attempt and provider interval.
- `max_offer_month_cents`, `min_memory_gb`, and `max_offers` select the cheapest eligible auction
  machines, sorted by monthly cost and then hourly cost. The price includes the mandatory Primary
  IPv4 add-on in the offer's region and uses either net or gross invoice amounts.
- Eligible offers have an x86-64 processor, unlimited traffic and zero setup fees. `disk_gb`
  is the total advertised raw capacity. Look for `included_install: "ubuntu-24.04"` in the
  offer. Customers opt in on either list route with `include_kinds=bare_metal`.
- Set `account_sweep_seconds` to 60. Keep PostgreSQL's clock synchronized with a public time
  source. Each create names a UTC `ready_by` at least `min_ready_seconds` ahead at admission
  and again when the engine licenses it. Both list routes state that clock as `now`, so a customer's
  client can correct its own.
- Omit `grace_seconds`. At the end of a machine's runway, the engine routes it for cancellation.

## Included installation

The engine reads the rescue system's disks: NVMe drives first, then the others, each in the order
of their ports. With one disk it installs directly. With two or more disks it uses the first pair
whose larger drive is at most 10 percent larger than the smaller drive. Software RAID 1 uses the
smaller drive's capacity. If no pair fits, the installer uses the first drive. Zero-sized drives
are skipped and unused drives are left untouched.
The engine selects the newest matching Ubuntu 24.04 amd64 base image, keeps the installer's
network configuration and gives root only the supplied public keys. Keep SSH reachable during
the first boot. The engine checks the new SSH host key without logging in.
The engine needs outbound TCP 22 to the server's public address, for the rescue login and for that
check. The Kubernetes package allows it. A firewall of your own has to allow it too. Without it a
server is bought but cannot be installed, and the engine asks for its cancellation at the operator's
cost.

Cloud-init reads the customer's unchanged `user_data` from the root-only
`/var/lib/cloud/seed/nocloud/` directory. The seed identifies the same instance on every
attempt. Until settlement or release, the store retains the hostname, public keys and first-boot
text. The installer's report can include the hostname and public keys. The first-boot text goes
to the new filesystem after the installer exits.

Robot states no maximum delivery time. A rescue boot and the installed start each have a
15-minute default bound, and the installer has a one-hour default bound. The engine can attempt
installation twice. A create that misses `ready_by` releases the full commitment and reports
`not_ready_in_time`. The operation still counts toward the account caps until the server is
gone. A ready server after release is cancelled at the operator's cost.

- `provider_delivery_overdue` names an unresolved operation. Check the auction transaction,
  installation step and server state. The alarm leaves the operation open and polling.
- `provider_installation_attempt_failed` identifies a failed attempt. Check rescue host key
  publication, clock or reachability according to the message. A script failure names the
  phase in `details.phase`.
- `provider_installation_cancellation_scheduled` gives the effective date. Follow the server
  until a direct read confirms it gone.
- `provider_installation_cancellation_unresolved` calls for checking the provider's cancellation
  record and resolving the operation with provider evidence. A lost reply is read back without
  sending another automatic cancellation.
- `provider_delivery_identity_mismatch` calls for comparing the auction transaction's matched
  fingerprint and delivery number and address with the provider's direct server record.

The stand-in exercises the protocol and disk handoff. A rehearsal in virtual machines covered the
provider's published installer, software RAID, BIOS and UEFI starts and the first boot. The
provider's own rescue system and image, real hardware, launch timing, billing and
post-cancellation disk handling still require live verification.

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
IDs in the store. Rescue registrations begin with `rescue-` followed by the operation ID and a
unique suffix. Once an operation has settled and its server has finished provisioning, remove
its throwaway registrations in Robot. The sweep reports these keys for manual cleanup because an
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
