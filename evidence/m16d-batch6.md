# M16d scenario batch 6

Stage served is M16d of P1. The clause tables refer to the
[pinned checklist](https://github.com/douglaz/provisiond/blob/faa3d3e04c6377ce6ae703a92482a42c6d6a0371/10-conformance-checklist.md).

## CNF-55

| Clause | Witness |
|---|---|
| Refused without the acknowledgement: omitted and `false` | `w6_ordering_off`: `400`, `invalid_request` with the field, not retryable. No row and no provider request. |
| Refused without the opt-in, with a new and an old listing, and with a balance too low | The same case: `501`, `unsupported` with the account and `provision_virtual`, not retryable, and no other refusal beside it. The provider list leaves the capability out. |
| The kind is kept | `request_summary` holds `machine_kind` |
| A replay of a create that was admitted before | Its stored result |
| Admitted, then switched off before the claim | `failed` at step 3 with the same error on both views, the commitment released, no debit, the hold on an offer that is one machine freed, and no provider request, not even for the offers. `test_stop_lever_refuses_queued_simulator_order` shows the same on the hosted provider. |
| The stored acknowledgement is removed before the claim | `failed` at step 3 with `/acknowledge_purchase`, and no provider request |
| With both, one order | The simulator records one order and one machine that costs money |

## CNF-70

| Clause | Witness |
|---|---|
| Where ceilings are enforced | [The runbook](../docs/runbook.md#operator-ceilings) says that the API enforces all eight itself, in the transaction that admits the request |
| What each integer is | Its two tables name each parameter and what it counts. The test fails when a ceiling is missing there, or when a start without one succeeds. |

## CNF-82

| Clause | Witness |
|---|---|
| The operation id where a free field exists | `w4_ack` compares the correlator of the received `/order` request with the row as it was before the order |
| Otherwise the artifact of the operation | The hosted provider has no free field. `test_internal_pilot_payer_stop_and_cleanup` reads the row while the provider handles the order: it holds the registration of the key that the order names. |
| In the request that changes something, not in a later one | Both compare the received request, not a listing |

## CNF-149

| Clause | Witness |
|---|---|
| Every row of the surface table is a route, and every route is a row | `test_the_routing_table_is_the_pinned_surface`. Rows without a handler are named by the test. |
| Every endpoint that a requirement names is in the table, and every row has a requirement that names it | `tools/pinned_surface.py` takes the routes that the bodies of nine pinned files name outside the table. The test compares them with the routes, in both directions. A sentence that withdraws a route does not count. |
| The pairs of `DOM-13` against `WIR-20` | The same test |
| The values that requirements emit against `WIR-10a` | Each `requested_by: …` and `system_reason: …` of the text is in its enumeration |
| The two sets of `WIR-35` against the kinds that can wait for a resolution | They cover every kind but `refresh` and `suspend_tenant`, which never do |

## CNF-217

| Clause | Witness |
|---|---|
| It acquires no machine | `Harness.tenant_lock_traffic` reads every statement of every session when a case ends. The case fails when a claim is sent between the statement that takes a tenant's lock and the end of that transaction. A claim is what holds a machine. |
| It makes no provider call | `Component::external` refuses one while its component has a transaction, in every case. [CNF-298](../docs/conformance-map.md) has the run that provokes it. |
| It waits on no child operation | The only kind with children is `suspend_tenant`. This build admits none, and no claim takes one. |
| Over the traffic of the whole suite | The check is in the harness's own cleanup, so each case of each phase holds it. The recorded witness takes tenant locks and claims cancellations. |

## CNF-220

| Clause | Witness |
|---|---|
| The deployment states its longest hold | `hold_seconds`, one of the seven positive terms. An account without one is not sold. |
| `wind_down_cost` includes it | Without the term the same case ends with deficiencies |
| A cancellation against a machine that is held for so long | Another operation holds the machine for the eight seconds that the account states. The cancellation is not claimed before. All that is charged from its admission to the end of the machine fits in what was reserved, and no deficiency is recorded. Of the kinds that this build runs only a deletion holds a machine, so the holder is a row that the case writes. |

## CNF-358

| Clause | Witness |
|---|---|
| Both kinds of channel | An offer that is one machine, whose channel has a correlator, and a product of a catalogue whose channel has none. The first one stands for the auction channel. On both the order path uploads a key, so an early upload would show. |
| Killed in the read of the offers, after step 7, and with step 8 before its commit | `w6_kill_before_order`: the marker is null at each kill. After the restart: `failed`, an `internal` error that names the restart, retryable on the error and the view, the commitment released, no debit, the hold on the offer freed, and only the read of the offers at the provider. |
| With an error already recorded | It survives unchanged, and the view is not retryable |
| Killed after the commit, and after the order | The marker is unchanged, and the create waits for a resolution with its commitment open |
| The restore | `w7_step8_restore`: the backup is of a create that waits before step 8. The order goes through, the backup replaces the history, and both ends of the lost window are unknown with their reasons. The create waits for a resolution: after a start that was killed before its startup pass, and again when the freeze has lifted while the record is open. |

## CNF-360

| Clause | Witness |
|---|---|
| The reply of the commit is lost | `w4_ack`: no key and no order before the repeat, and the whole row is the same after it |
| Another status, and another claim number | `w6_step8_guards`: no marker, no step 9, and the worker ends with the row as it was |
| The account changes after step 1: `credentials_rejected`, `account_unreachable`, `terminated`, on each channel | The same case: `failed`, `conflict` with `state` and retryable, or `account_terminated` and not retryable, on both views. The commitment is released, no marker is stored, and there is no key and no order. |
| Killed between the two halves of a restart's settlement | Neither is there. The next start commits both. |
| The guarded write takes no row | No money is released, and the ordinary write moves the create to `needs_reconciliation` |

## CNF-361

| Clause | Witness |
|---|---|
| Each of five errors in the read of the offers, on both channels | `failed` with that kind, retryable on both views, the commitment released, no debit, the hold on the offer freed, no key, no order and no search |
| A stop at each of steps 1 to 8, and after step 8 | `conflict` with `cut_off`. The one record lands before the exit. After step 8 the marker is set. |
| A stop while step 8 is in flight, and in its repeat after a refused and after a lost commit | The same, and no step 8 starts after the stop. The proxy sees each one. |
| Controls after step 9 has begun | A timeout of the key upload and of the order, and one with a marker that reads as null, all wait for a resolution. None has `never_sent`. |
| A failure between step 8 and step 9 | `failed` with the marker set. A restart there waits for a resolution: `w6_kill_before_order`. |
| The account ends between the lost reply and the repeat | `failed` with the marker of the first commit, `account_terminated` and not retryable |

## CNF-371

| Clause | Witness |
|---|---|
| One listed order has the create's fingerprint | The simulator holds one resource and one key of this create, and the reply was dropped |
| Unresolved, with escalation and no attachment | After two complete listings and a restart the create still waits, no machine exists, and no direct read was made. The startup summary names the operation, and an alarm the resource. |
| After the negative window | The commitment is closed, and the rest is unchanged |

## CNF-367

| Clause | Witness |
|---|---|
| A run for each write path of `OPS-50` | `w5_superseded` drives eleven paths: the startup pass, a create, a deletion, the passes for metering, runways, cancellations, open operations, one account, alarms and rates, and the refresh of the listings. An undisturbed run shows the transactions of each, and each kind of them that writes, or that permits a deletion at the provider, gets a run of its own. `w5_generation_record` has the record of a stop. |
| The generation moves without a second engine | One statement, while the first statement of the chosen transaction is on its way |
| It commits nothing | A digest of every table is the same afterwards |
| It logs "superseded" and exits non-zero | The alarm on standard error, and status 71 |
| No transaction repeats | No retry and no other transaction follows, and no provider request |
