# Customer API funding notes

## Lightning-only deployments

`POST /v1/deposits` uses the usual `{"amount_sats": 250000}` body and idempotency key. In the shared
Lightning profile, `onchain` is JSON `null`. `lightning` still carries `invoice`, `floor_sats` and
`enforced`. The deposit's `expires_at` is the expiry encoded in the payment request. The response
keeps the activation and credit recovery disclosures. `test_only` appears on test networks.
Render the Lightning invoice and leave out UI for an absent on-chain destination.

`GET /v1/deposits/{id}` still adds `credits`, `credited_sats`, `expired`, `gate` and
`lightning.cancelled`. Calculate payability from the expiry, the payment state and the customer's
wallet. When `gate` is `solvency`, previously issued Lightning invoices can still be paid up to
expiry. An expired invoice may show a credit later. Each invoice can settle at most once.

| Regtest case | What the customer sees |
| --- | --- |
| Paid at the last second | A credit for the settled amount. The view can become expired before it shows the credit |
| First attempted after expiry | The payer reports a failure. The expired view has no credit |
| Paid less than asked | LND refuses the short fixed-amount payment. No credit appears for a failed payment |
| Paid more than asked | The received whole satoshis appear as one credit. Fractions of a satoshi are dropped |
| Paid twice | The repeat fails. The view contains one credit |
| Two open deposits | Two distinct invoices. Each has its own view and credits |
| Paid while the service is down | The settled credit appears after the API restarts and polls LND |
| Paid while the solvency halt is in force | The existing invoice settles and its credit appears. A new deposit request is refused |

A reachable deposit view with a temporarily closed rail can continue to show existing credits.
A new deposit can return `502 network`. Retry the same request with the same idempotency key.
`429` with `details.reason: "deposit_mint_in_progress"` also permits retrying the same key.
`429 open_deposit_limit` means the tenant has reached its cap. Wait for a deposit to be paid or
expire. `503` with gate `solvency` or `solvency_check_stale` means deposits are gated by the books.

## Enrolment

First obtain the existing admission token. Send the invitation in the JSON body of
`POST /v1/enrol` as `invitation_code`, alongside `admission_token`. The open profile accepts the
request with or without the field and ignores its value. The invitation profile returns
`400 invalid_request` with one of these values in `error.details.reason`.

| Reason | Suggested text |
| --- | --- |
| `invitation_required` | An invitation is required to enrol. |
| `invitation_not_valid` | This invitation cannot be used. |

Enrolment still returns both customer credentials once. If the response is lost, obtain a new
admission token and enrol again with the same unused invitation. Recovery with the recovery
credential keeps its existing request shape and needs no invitation.
