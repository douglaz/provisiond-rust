# Operate the shared Lightning rail

Set exactly one rail. `PROVISIOND_RAIL_LIGHTNING` names a JSON file with these fields.

| Field | Value |
| --- | --- |
| `network` | `bitcoin` for mainnet, `signet`, or `regtest` |
| `address` | LND's host and gRPC port, normally 10009 |
| `tls_server_name` | The DNS name or IP covered by the certificate, independent of the address used to connect |
| `certificate_file` | Path to LND's public PEM certificate. The presented certificate must match it exactly |
| `node_key` | LND's compressed identity public key in hexadecimal |
| `holdings_cap_sats` | Maximum share of local channel holdings provisiond may count. Required on mainnet |
| `invoice_expiry_seconds` | Defaults to 300. Range 10–3600. Signup time remaining can shorten the invoice further |

Provisiond uses TLS and HTTP/2 directly. Bitcoind and LND's REST listener are unnecessary for this
rail. Keep the LND invoice database, including cancelled invoices, through node restarts. Leave
`gc-canceled-invoices-on-startup` and `gc-canceled-invoices-on-the-fly` off. Preserve the configured
node identity and invoice history when moving the service. An invoice unknown to LND keeps its
watch slot until [24 hours after its expiry](#an-invoice-that-the-node-forgot).

## Macaroon and startup

Deliver the binary macaroon encoded as hexadecimal in the private `rail-lnd` systemd credential or
`PROVISIOND_RAIL_LND`. Bake it on the node using only these four URI permissions.

```sh
lncli bakemacaroon --save_to=provisiond.macaroon \
    uri:/lnrpc.Lightning/AddInvoice \
    uri:/lnrpc.Lightning/LookupInvoice \
    uri:/lnrpc.Lightning/GetInfo \
    uri:/lnrpc.Lightning/ChannelBalance
```

Startup checks the exact certificate and its server name before sending the macaroon. Keep its
private key exclusive to this node. The first authenticated call is GetInfo, whose reply supplies
the identity key and network for comparison. The check then reads the local channel balance, makes
a ten-second invoice whose payment
request is never returned to a caller, and reads that invoice by hash. A missing permission names
the method. The check also requires permission refusals from `SendCoins`, `SendPaymentV2`,
`ListInvoices`, `CancelInvoice` and `NewAddress`. The probes use an invalid destination, an invalid
payment request, a one-row list offset past any usable index, a random hash and an invalid address
type, respectively.
The probes supplement the exact URI list used to bake the macaroon. [LND's macaroon guide](https://docs.lightning.engineering/lightning-network-tools/lnd/macaroons)

An offline node allows the API to start on intact history. New deposits return a retryable
`network` error until the node passes the check. An identity or credential failure at startup
refuses startup. A failure discovered later closes new deposits and raises an alarm. Restart the
API after changing its configuration or credential file. For a refusal during operation, the API
retries the entire check once per minute. Deposit minting resumes only after the whole check passes.

## Watching and solvency

Run one funding API replica for this profile. It looks up at most 32 unresolved invoices in a batch,
starting batches at least three seconds apart. Pending tenants share at most 16 of those slots.
Each gRPC call has a two-second deadline and a 256 KiB reply limit. Outstanding invoices count
against the cap even after expiry and across restarts. A slot is freed when LND confirms finality,
or has not known the invoice for 24 hours after its expiry, and PostgreSQL acknowledges the result.
A lost `AddInvoice` reply leaves an invoice that nobody was shown. It expires on LND.

Set `channel_balance_treatment` in the local parameters to enable solvency checks. The shared rail
counts the lower of the cap and the local spendable portion returned by `ChannelBalance`. It
excludes remote, unsettled, pending-open and on-chain holdings. Set the cap to the share available
to provisiond after covering every other user of the node. The counted funds depend on channel
state and force-close timelocks. The node's balance stays out of traces and customer replies.
Missing or stale holdings halt deposits and bill-increasing customer requests. A solvency halt
also stops new invoices. Previously issued invoices stay payable through their expiry and all
settlements are credited.

| Alarm | Meaning and response |
| --- | --- |
| `lightning_rail_unreachable` | No timely answer from LND. Check reachability and readiness. The API retries and emits `lightning_rail_restored` after verification |
| `lightning_rail_refused` | Identity, TLS, credential or RPC contract checks failed. Correct the named check. Restart if the API configuration or credential file changed |
| `lightning_invoice_reply_too_large` | One invoice exceeds the reply cap. Look up the named deposit with the node administrator. Other invoices continue to be credited |
| `lightning_watch_pending` | At least one invoice observation or credit failed. Compare known deposit IDs with LND privately and verify the store and invoice history. A failed lookup stays unresolved |
| `lightning_invoice_not_found` | LND does not know the invoice of the deposit in `details.deposit`. Check at once that the node runs with its own, current data. The alarm ends with any other answer, or with the release |
| `lightning_invoice_released` | LND has not known the invoice for 24 hours after its expiry, and it is no longer watched. [Look for a payment](#an-invoice-that-the-node-forgot), and then delete the alarm. Nothing else ends it |
| `holdings_unavailable`, `solvency_check_stale` | The balance observation or counted verdict expired. Check LND and PostgreSQL |
| `payables_headroom_shortfall` | Counted holdings fell below the required cover. Confirm the allocated cap and liabilities before restoring cover |
| `deposit_address_range_low` | The dual-rail regtest wallet has used at least 70% of its configured range. Import a wider range and update `watch_range_end` together |

## An invoice that the node forgot

LND can lose an invoice: its data was restored from an older copy, or somebody deleted the invoice. The API raises `lightning_invoice_not_found`
with the deposit. **Check at once that the node runs with its own, current data.** With the right data back, the answer changes and nothing was lost.

If LND says "not found" without another answer for 24 hours after the invoice's expiry, the API stops asking and frees the slot. Time in which
the node or the API is down does not count, and a restart of the API starts the 24 hours again ([D-194](decisions.md#d-194-an-invoice-that-the-lightning-node-forgot)). The API then raises `lightning_invoice_released`, which stays until a person ends it:

1. Take the payment hash of the deposit, and look for it in the node's own history and in its backups. The deposit's identifier is in the alarm line, and in the database:

   ```sql
   SELECT d.id, d.payment_hash, d.amount_sats, d.expires_at FROM provisiond.alarm_episodes a
   JOIN provisiond.deposits d ON d.id::text = a.subject WHERE a.name = 'lightning_invoice_released';
   ```

2. **If the running node knows the invoice again,** watch it again. The API asks about it within seconds, and credits a settled one once. An unpaid one ends by itself.
   `UPDATE 0` means that all 32 watch slots are in use, or that the deposit has its payment already. Look which, and repeat it when a slot is free. Go on with step 4 only when the deposit is final again.

   ```sql
   UPDATE provisiond.deposits SET lightning_final = false
   WHERE id = :'deposit_id'::uuid AND lightning_only AND lightning_final
     AND NOT EXISTS (SELECT FROM provisiond.payments p WHERE p.deposit_id = :'deposit_id'::uuid)
     AND (SELECT count(*) FROM provisiond.deposits WHERE lightning_only AND NOT lightning_final) < 32;
   ```

3. **If only a backup shows a payment,** the running node cannot prove it, and the service credits nothing by itself. Keep the record with its preimage, and settle it with the customer
   as in [After a restore](#after-a-restore).
4. End the alarm:

   ```sql
   DELETE FROM provisiond.alarm_episodes WHERE name = 'lightning_invoice_released' AND subject = :'deposit_id';
   ```

## After a restore

Follow the [recovery procedure](recovery.md). The API looks up every Lightning-only invoice in the
restored database before completing the recovery replay. A payment on an invoice issued after the
restore point has no surviving binding. Keep the incident open while you reconcile possible losses.
Use a later durable copy if one exists. Otherwise, with the node administrator, match candidate
settlements to proof of a specific deposit off-service and reconcile manually under the incident.
Escalate an unmatched claim and keep its amount out of automatic attribution. The service's
macaroon cannot enumerate the shared node's invoices.

See the [invitation runbook](invitations.md) and [customer API notes](client-funding.md).
