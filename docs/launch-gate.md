# Launch gate

What has to be settled before this service goes past its one constrained internal pilot, and what is
true of each condition today. The specification owns every condition quoted here. This page only
reports.

Each row ends with a link to the evidence or with the word "open". A link shows where today's facts
come from; it does not say the condition is met. "Open" means nothing in this repository or the
pinned specification settles it. `tests/entry_points.rs` fails when a row has neither, when a local
link fails to resolve, or when a pinned specification file is missing from the lock.

| Condition | What is true today | Evidence |
|---|---|---|
| **Customers and growth.** [OVR-20](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/00-overview.md#L368): "Every item, waiting ones included, is demonstrated before the deployment accepts customer money, admits a customer, has a second machine in any provider account, or uses a second provider account." | Not met. 150 items are demonstrated as a whole. The counts are in the [open items](open-items.md). 20 of the items required first are needed only [in part](open-items.md#required-in-part-for-the-pilot) for the pilot, and 9 more [wait](open-items.md#waiting-as-a-whole-since-2026-12-25). All 29 are required in full before the features they cover are sold. | [Open items](open-items.md), [conformance map](conformance-map.md) |
| **Pay-first bounds.** One invoice request per order, and no payable invoice above the accepted price or either cap. | Proved in Lean. [ADR-0025](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/docs/adr/0025-a-formalized-clause-lives-in-lean-and-the-markdown-renders-it.md): "A theorem is never conformance." Loopback tests cover the same limits. | [`PayFirst`](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/tools/formal/Provisiond/PayFirst.lean#L660), [`PayFirstPilot`](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/tools/formal/Provisiond/PayFirstPilot.lean#L213), [D-110](decisions.md#d-110-hosted-lnvps-invoice-and-traffic-terms) |
| **Stop lever.** Turning the pilot off bounds what can still be spent. | Proved in Lean, which is not conformance. A create already claimed can still place an unpaid order. | [`PilotStop`](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/tools/formal/Provisiond/PilotStop.lean#L324), [conformance map](conformance-map.md) |
| **Day and month ceilings** ([OVR-21](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/00-overview.md#L613)). | Proved in Lean, which is not conformance. PostgreSQL tests cover the window edges, races, restart and promotion. | [`SpendCap`](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/tools/formal/Provisiond/SpendCap.lean#L322), [D-112](decisions.md#d-112-utc-pilot-spend-and-invoice-guards) |
| **Account selection.** A create that names no account is admitted on one the tenant may use. | Built, and run against simulators with two accounts. | [Selection run](../evidence/m12b/selection.json), [D-113](decisions.md#d-113-multi-provider-catalogue-and-create-admission) |
| **Account spread** ([SEC-43](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/07-security-requirements.md#L333)). Tenants are spread over several accounts at a provider. | Not arranged. [SEC-44](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/07-security-requirements.md#L341) is still marked `[verify]`: nobody has checked whether a provider treats separately registered accounts as separate. | open |
| **Billing read and alerts.** The operator can read costs, orders and payables, and is alerted when records disagree. | Built and exercised on loopback. The simulator supplies the holdings. A computed shortfall halts purchases and top-ups. A missing read raises an alarm and preserves the stored verdict. The check includes the forward stress term for accounts declared as paid directly in bitcoin. No alert has been delivered to a person. | [D-114](decisions.md#d-114-operator-billing-payables-and-reconciliation-alarms), [runbook](runbook.md) |
| **Offline canary and cleanup.** Order, pay, deliver, delete and clean up, with the engine killed part way. | Done on loopback fixtures only. | [Drill report](../evidence/m15b/canary-drill-report.json), [cleanup journeys](../evidence/m15b/cleanup-journeys.json) |
| **Live canary.** The same drill against the real provider. | Not run and not approved. | open |
| **Restart without an operator.** After a crash the engine settles its work, and orders nothing on an account until it has read that account in full. | The startup wait and delete recovery ran on loopback fixtures. Recovery without an operator remains open for interrupted pay-first creates. | [Restart journeys](../evidence/m15b/restart-journey-report.json), [D-116](decisions.md#d-116-the-startup-wait-its-summary-and-the-recorded-credential-stop) |
| **Recovery and cancellation rehearsed on separate hosts.** | Not run. Every recovery test used one host, and no person has followed the [recovery](recovery.md) or [release](release.md) procedure. The fleet stays at one small machine until this has run ([decision](exposure.md#maximum-initial-fleet-and-resource-count)). | open |
| **Rate for customer sales** ([LDG-58](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/12-billing-and-ledger.md#L1471)): "The rate MUST be the median of at least three independent sources." | The sources are built: public trades of BTC/EUR at named venues ([rate feed](rate-feed-proposal.md)). None is on by default, and none has run in service. The terms of Kraken, Bitvavo and Binance, the default set, are accepted. Open: a watch of a few hours with the final configuration. The median, the window, an outage's bound and the runway dates ran against a simulator ([D-130](decisions.md#d-130-the-rate-window-and-time-without-a-rate)). The pilot uses the provider's own rate, which never enters the customer rate. | open |
| **Hosted provider facts.** The [provider notes](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/08-provider-notes.md#hosted-lnvps-pilot) list what must be verified for each offer and account. | One offer's quote, order, payment and cleanup were observed on 2026-12-17. Exclusive funding over time, other possible liabilities, visibility bounds and account linkage "still need evidence for the selected provider account". | open |
| **Key left behind after settlement** (`pvr-tb4o`, P1). | The provider refuses to delete a login key while a running machine uses it, so the key outlives the point where it should go. It is deleted after the machine is gone. | open |
| **Queued create with no end** (`pv-pjoj`, P2). | A caller cannot cancel a queued create and no deadline ends one. While an account stays unreachable after a start, the tenant's satoshis stay committed. | open |
| **Stored quarantine and halt** (`pv-ca0g`). | Both survive ordinary restart in the machine-only profile. | [Restart evidence](../evidence/m16b.md) |
| **Forward stress valuation.** | Built, and run on loopback. A funded halt lifts once every account is [declared](runbook.md#declare-an-account-paid-directly-in-bitcoin) and every input exists. Each real account still needs the operator's declaration. How often the check must run is not specified (`pv-rkf3`). | [D-124](decisions.md#d-124-allowed-repeats-and-the-forward-stress-term) |
| **Fixed BTC unit conversion** (`pv-7zgx`, P1). | The conversion is specified, built and tested on loopback. What is open is a demonstration on the pilot's exact profile. No code is missing. | open |
| **Test gate gap** (`pvr-ic6h`, P1). | One late-attachment test can stop before its witness appears. Its cause is not known. | open |
| **Security items.** | Security items tracked privately: open. | open |
| **Who is called.** | No person, role or contact is named ([escalation ownership](exposure.md#escalation-ownership)). The operator answers this. | open |
| **Exposure accepted.** | No figure and no rule for one ([acceptable exposure](exposure.md#acceptable-exposure)). The operator answers this. | open |

## Signature

Unsigned. No step against a real provider is approved, and this page authorizes nothing.

| | |
|---|---|
| Open items today | 56 of the 204 required first, and 11 of the 13 added since ([list](open-items.md)) |
| Exposure accepted | |
| Who is called | |
| Name | |
| Date | |

The pilot does not close any of this. [OVR-20](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/00-overview.md#L368): "A waiting item is not
demonstrated, the pilot is not conformance, and no set of items it leaves waiting is a launch tier".
