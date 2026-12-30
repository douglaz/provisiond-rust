# When an abuse notice arrives

For the person on duty. The commands use `$OP` and `auth` from [the runbook](runbook.md#before-you-start), and the database service
`provisiond-owner` from [the stop lever](runbook.md#stop-new-orders-the-stop-lever). Keep the notices in the mailbox: the service stores no abuse cases (D-204).

## 1. Find the customer

The notice names an address and a time. This also finds a machine that is gone. An IPv6 address may be any one of the machine's /64.

```sh
psql -v ON_ERROR_STOP=1 service=provisiond-owner -v ip='198.51.100.7' -v at='2026-12-30T06:00:00Z' <<'SQL'
SELECT m.id AS machine, m.tenant_id AS tenant, t.status, m.provider_account, m.external_id AS server, m.state, m.created_at, m.meter_stopped_at
  FROM provisiond.machines m JOIN provisiond.tenants t ON t.id = m.tenant_id
 WHERE EXISTS (SELECT FROM jsonb_array_elements_text(m.public_ips) a(ip)
               WHERE :'ip'::inet <<= network(set_masklen(a.ip::inet, CASE family(a.ip::inet) WHEN 6 THEN 64 ELSE 32 END)))
   AND m.created_at <= :'at'::timestamptz + interval '1 hour'
   AND COALESCE(m.meter_stopped_at, 'infinity') >= :'at'::timestamptz - interval '1 hour'
 ORDER BY m.created_at;
SQL
```

Two rows mean that the address changed hands within that hour: compare the times. No row: the server may be one that no order explains, so look for
`unrecorded_provider_resource` in [the alarms](runbook.md#alarms).

## 2. Suspend the tenant

**This destroys every machine of the tenant, with its disk, and nothing brings a disk back.** The tenant can buy, extend and deposit nothing from the moment of the answer.
It works while sales are stopped, in a solvency halt, without a rate and with the Lightning node away. `reason` is your reference to the notice, with no personal data in it.

```sh
TENANT=...                       # the column `tenant` above
NOTICE=abuse-2026-12-30-1        # letters, digits, `.`, `_`, `:` and `-`
auth | curl -s -H @- -H "Idempotency-Key: suspend-$NOTICE" -H 'Content-Type: application/json' \
  -d "{\"acknowledge_destruction\":true,\"reason\":\"$NOTICE\"}" "$OP/v1/tenants/$TENANT/actions/suspend" | tee suspension.json | jq
```

If the answer is lost, send the same command again.

## 3. Prove that the servers are gone

```sh
SUSPENSION=$(jq -r .id suspension.json)
auth | curl -s -H @- "$OP/v1/operations/$SUSPENSION" | jq '{status, unsettled_creates, machines: [.machines[] | {external_id, public_ips, gone, episode_state}]}'
```

It is done when `status` is `succeeded`, `unsettled_creates` is empty and `gone` is a time for each machine. `gone` is when the provider's own answer showed the server missing.
`succeeded` alone is no proof. Where `gone` stays `null`, `cancellation_unfinished` is raised: repair the cause, then send step 2 again with a new key, which tries again.

To ask the provider yourself, look for the server's number in its console, or read it with the token's file. `404` is gone, if [the project is the right one](hetzner.md#read-the-project-before-you-sell):

```sh
printf 'Authorization: Bearer %s\n' "$(cat "$HETZNER_TOKEN_FILE")" | curl -s -o /dev/null -w '%{http_code}\n' -H @- "https://api.hetzner.cloud/v1/servers/$SERVER"
```

## 4. Answer

Answer in the provider's form, within the time that the notice states: what was reported, that the server is deleted, and when (`gone`). Give no customer data. Note the
notice, the tenant and the suspension's number together in the mailbox. The audit line `operator_decision` holds the same reference.

The balance stays the tenant's and cannot be spent, and a payment that still comes is added to it. If it was a mistake: [lift the suspension](runbook.md#suspend-a-tenant).

## When the service itself is down

1. Delete the server in the provider's console. Do this first: it needs nothing of ours. If you cannot read our database, the server's label `provisiond_operation` names its order.
2. Start the API alone and send step 2. It needs no engine, and without it the tenant can buy again when the service is back.
3. Start the engine. It finds the server gone, stops its meter, returns the rest of the reservation to the balance and deletes the tenant's other machines.
   The customer is charged until that reading, so the time between the console and the engine's start is charged too.

## What the provider does by itself

- **Outgoing mail:** ports 25 and 465 are blocked on every cloud server, and 587 is open. The block is lifted for the whole account on request: do not ask ([Hetzner's FAQ](https://docs.hetzner.com/cloud/servers/faq/), read 2026-12-30).
- **Locks:** it may lock an address or a server without us, for spam, scans and attacks ([DSA page](https://www.hetzner.com/legal/digital-services-act/), [guideline](https://docs.hetzner.com/robot/dedicated-server/troubleshooting/guideline-in-case-of-server-locking/), written for dedicated servers; read 2026-12-30).
