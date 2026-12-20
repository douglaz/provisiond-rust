# Control-plane outage exposure worksheet

The 1, 6, 24 and 72 hour outages are stress scenarios, not predicted outages and not supported
recovery guarantees. The worksheet estimates operational exposure on a synthetic fleet.
Every price and money figure is synthetic. Gross cost includes ordinary running cost and is
never labelled loss. Actual provider invoices and the specified ledger own the accounting
(PRV-44, LDG-38/39/75).

[ADR-0048, Availability and customer-visible costs](https://github.com/douglaz/provisiond/blob/97849f73e51bd8c57ac9d10e8563c10891d8100a/docs/adr/0048-one-designated-standby-offline-releases-and-recovery-on-every-promotion.md):

> This decision accepts greater downtime and operator work in exchange for removing the
> separate durable reservation ledger.

> Machines at providers keep billing during this control-plane outage.

Under STO-7 an unavailable designated standby can stall state-changing commits. Every promotion
opens an incident under STO-54. The operator must fence the old authority, verify a replacement
synchronous peer and obtain the incident transaction's acknowledgment before starting components.
An intact-primary standby rebuild follows STO-7's maintenance procedure without a promotion
incident. [Recovery](recovery.md) and [offline release](release.md) describe the local procedures.

## Inputs

[inputs.json](../evidence/w11/inputs.json) labels each input `synthetic` with a reason,
`repository` with a file and key, or `measured` with evidence keys and sample count. A
`null` measurement is an unknown with its evidence boundary. Durations and stop times
in billing inputs are hours from outage start. Native money inputs are in minor units
(cents for USD), with no currency conversion.

- **Fleet.** Two small virtual machines and one large virtual machine with one volume.
  The small machine uses the simulator's one-cent hourly rate and two-cent setup fee.
  The large machine combines a three-cent hourly listing fixture with a seven-cent
  setup fee and a five-cent first-unit minimum from a separate test offer variant.
  These values come from `tests/postgres/workflow.py` (descriptor and offer),
  `tests/postgres/w4_listing.py` (changed listing) and
  `tests/postgres/w4_regressions.py` (offer with a minimum). The volume is a
  synthetic extension at one cent per hour with no setup fee. The simulator's base
  descriptor declares immediate destroy and no surviving attachments.
- **Billing rules.** Each machine pays for an hourly unit as soon as it starts. For the
  large machine the first unit costs at least five cents. The volume bills exact
  elapsed time and survives its machine until it is released independently. The
  example includes each outstanding setup fee once at hour zero in both schedules,
  even if the normal schedule stops a machine at once. The prepaid first unit also
  remains owed, at the larger of its time price and any monetary floor. Charges already paid before the window are
  outside it. The assumed recurring billing clocks start at hour zero.
  The offer describes the unit and floor but does not establish a successive rounding
  grid or which fees are outstanding during an outage. Whole-unit rounding and counting
  the otherwise uncertain unpaid fees are the higher-exposure readings for this
  assumed start. Some contracts can treat the minimum as a floor on the total usage
  charge. Here it raises the price of the first unit and later units accrue at their
  full price. At six hours, the large machine's running charge is 20 cents under this
  assumption and would be 18 cents under a floor on total usage. An unknown provider
  billing phase or undocumented grid can cost more
  than this example (LDG-75), and would need separate terms before use.
- **Stopping cost.** In both runs a provider-accepted large-machine cancellation takes
  effect at hour 30. Its volume has no accepted release and keeps billing through the
  outage. The normal run stops the small cohort at hour 1.5 and assumes the large
  machine can be stopped earlier at hour 2.25, with a separate volume release at hour 4.
  These are effective times, under assumed terms that allow the earlier stop. A request,
  an earliest permitted date, and an accepted effective date have different meanings
  (PRV-13/13c/31/45). No reduction is assumed in the outage from requests that the
  control plane cannot make. Provider rounding can charge for the last partial unit
  even when a stop cuts the elapsed duration short.
- **Customer workload.** Assume a promotion affects three customers who must reissue
  credentials, one queued operation that is quarantined, two waiting credits and one
  operation still unresolved. The lossy W7 fixture motivates the last two examples.
  These workload counts stay fixed when fleet size changes. The credit duration is the
  modeled wait inside the outage for a credit waiting at onset. End-to-end credit delay,
  including any replay or finality after the outage, remains unknown. The other durations
  depend on measurements that remain unknown. The counts describe distinct categories
  and should not be added into a count of customers.
- **Local deployment context.** OVR-19 registers the recovery point and alarm,
  synchronous peer, physical backup, fencing and rebuild procedures, pool budgets and
  provider call/read timing. [D-6](decisions.md#d-6-provisional-w2-parameters--measured-local-prototype)
  and `src/local.rs` describe the local fixture values and parameter validation.
  The W7 fixture had synchronous commit on, one named peer, a 250 ms store checkout
  bound and provider call, declared visibility and resolution cadence values of one
  second each, with a 60 second negative window. These settings describe the historical
  fixture and supply no outage or human-response bound.

## How the figures are calculated

For the constant-rate case, W11 uses

```text
gross_running_cost(T) = sum(hourly_rate_i * T) + applicable_fixed_fees
incremental_outage_cost(T) = outage_scenario_cost(T) - normal_control_scenario_cost(T)
```

For each machine or attachment, clip the elapsed interval at the earlier of the
horizon and its already accepted stop. The normal run also clips at the normal
schedule's effective time if earlier. A machine owes its prepaid first whole unit at
the larger of its price and floor, including at an hour-zero stop. A whole-unit
attachment stopped at hour zero owes only the minimum specified by its terms.
When time accrues, charge the first whole unit at the larger of its price and floor,
then charge each subsequent whole unit as soon as it starts. For exact elapsed
billing, multiply by the elapsed span and add any first-unit floor once. That
zero-length unit buys no time. A fee outstanding at hour zero remains due in both
schedules. A later fixed fee applies once if its
due time precedes the resource's effective stop and the outage horizon. The model
assumes no new resources start during the outage. Use exact fractions throughout
and round up to whole minor units once per currency for each displayed money
quantity, after subtracting the exact normal cost for the increment. A known
disruption duration is displayed rounded up to whole seconds.

The last table repeats the same rules and schedule for either one, two or three
machines of one kind, with one volume per large machine. The small and large
machine are the cheapest and dearest in these inputs, respectively.

<!-- exposure:begin -->
| Outage (h) | Gross provider cost (native minor units) | Incremental outage cost (native minor units) |
|---:|---:|---:|
| 1 | 19 USD | 0 USD |
| 6 | 49 USD | 19 USD |
| 24 | 157 USD | 127 USD |
| 72 | 319 USD | 289 USD |

| Outage (h) | Customer-visible disruption | Count | Duration per item (s) |
|---:|---|---:|---:|
| 1 | Credential recovery | 3 | unknown |
| 1 | Quarantined operations | 1 | unknown |
| 1 | Delayed funding or credits | 2 | 3600 |
| 1 | Unresolved work | 1 | unknown |
| 6 | Credential recovery | 3 | unknown |
| 6 | Quarantined operations | 1 | unknown |
| 6 | Delayed funding or credits | 2 | 21600 |
| 6 | Unresolved work | 1 | unknown |
| 24 | Credential recovery | 3 | unknown |
| 24 | Quarantined operations | 1 | unknown |
| 24 | Delayed funding or credits | 2 | 86400 |
| 24 | Unresolved work | 1 | unknown |
| 72 | Credential recovery | 3 | unknown |
| 72 | Quarantined operations | 1 | unknown |
| 72 | Delayed funding or credits | 2 | 259200 |
| 72 | Unresolved work | 1 | unknown |

| Outage (h) | Machine kind | Machines | Gross (native minor units) | Incremental (native minor units) |
|---:|---|---:|---:|---:|
| 1 | small-vm | 1 | 3 USD | 0 USD |
| 1 | small-vm | 2 | 6 USD | 0 USD |
| 1 | small-vm | 3 | 9 USD | 0 USD |
| 1 | large-vm | 1 | 13 USD | 0 USD |
| 1 | large-vm | 2 | 26 USD | 0 USD |
| 1 | large-vm | 3 | 39 USD | 0 USD |
| 6 | small-vm | 1 | 8 USD | 4 USD |
| 6 | small-vm | 2 | 16 USD | 8 USD |
| 6 | small-vm | 3 | 24 USD | 12 USD |
| 6 | large-vm | 1 | 33 USD | 11 USD |
| 6 | large-vm | 2 | 66 USD | 22 USD |
| 6 | large-vm | 3 | 99 USD | 33 USD |
| 24 | small-vm | 1 | 26 USD | 22 USD |
| 24 | small-vm | 2 | 52 USD | 44 USD |
| 24 | small-vm | 3 | 78 USD | 66 USD |
| 24 | large-vm | 1 | 105 USD | 83 USD |
| 24 | large-vm | 2 | 210 USD | 166 USD |
| 24 | large-vm | 3 | 315 USD | 249 USD |
| 72 | small-vm | 1 | 74 USD | 70 USD |
| 72 | small-vm | 2 | 148 USD | 140 USD |
| 72 | small-vm | 3 | 222 USD | 210 USD |
| 72 | large-vm | 1 | 171 USD | 149 USD |
| 72 | large-vm | 2 | 342 USD | 298 USD |
| 72 | large-vm | 3 | 513 USD | 447 USD |
<!-- exposure:end -->

## What the local runs measured

W7, W8 and the restart journeys ran on one machine with both database nodes and the simulators on it.
The cited arms used PostgreSQL 18.6, and the restart journeys 18.7. Samples below are individual observations.
They support no percentile, separate-host timing claim or service objective.
Historical timing from another topology cannot fill these gaps.

Each citation of the form `evidence/...json#/json/pointer` followed by an equals
sign and a JSON literal gives a key and its exact value. The file is relative
to the checkout. The fragment is a JSON Pointer with zero-based array indices.
Where a duration is derived, the citations give the raw endpoints from the
same run. The duration table names its input key and rounds to milliseconds.

### Observed

<!-- measurements:begin -->
| Observed interval | Input key | Seconds | Samples |
|---|---|---:|---:|
| W8 scripted safe-write restoration step C15 | `w8_restore_step` | 3.344 | 1 |
| Intact-primary backup and verification | `rebuild_backup` | 1.665 | 1 |
| Intact-primary backup request to verified peer | `rebuild_verified_intact` | 2.938 | 1 |
| Lossless promotion backup and verification | `rebuild_backup_lossless` | 1.028 | 1 |
| Lossless promotion backup request to verified peer | `rebuild_verified_lossless` | 1.815 | 1 |
| Lossy restore backup and verification | `rebuild_backup_lossy` | 0.937 | 1 |
| Lossy restore backup request to verified peer | `rebuild_verified_lossy` | 1.678 | 1 |
| Intact-primary replacement readiness to verified WAL flush and identity | `wal_after_readiness_intact` | 0.056 | 1 |
| Lossless promotion replacement readiness to verified WAL flush and identity | `wal_after_readiness_lossless` | 0.058 | 1 |
| Lossy restore replacement readiness to verified WAL flush and identity | `wal_after_readiness_lossy` | 0.062 | 1 |
| Lossless replacement verification to scripted incident acknowledgment | `scripted_acknowledgment` | 0.182 | 1 |
| Lossy engine launch after hold release to observed ambiguity disposition | `provider_ambiguity_observation_interval` | 13.809 | 1 |
| Engine launch to an account's first complete pass | `startup_to_complete_pass` | 0.629 | 7 |
| Engine launch after a kill to the interrupted operation resolved | `restart_to_resolved_operation` | 5.729 | 3 |
| Engine launch after a kill to the leftover key deleted | `restart_to_orphan_key_deleted` | 1.555 | 1 |
<!-- measurements:end -->

**Restoring safe write service.** W8 step C15 restored the designated standby on unchanged history, passed a fresh
read check and observed the earlier waiting create succeed with its original
transaction ID. This is the wall time of the scripted restoration step, with
checks included. The outage had already begun, so the full failure-to-safe-write
duration remains unknown.

- `evidence/w8/live.json#/steps/14/step` = `"C15"`
- `evidence/w8/live.json#/steps/14/wall_seconds` = `3.344`
- `evidence/w8/live.json#/causal_observations/5/outcome_status` = `"succeeded"`

**Verified standby rebuild.** The intact-primary, lossless-promotion and lossy-restore
fixtures each supply a backup duration and a request-to-verified-peer interval.
None gives the dataset size. The cited end is the harness identity check, which includes
the sampled WAL flush check.

- `evidence/w7/scenario-w7_rebuild.json#/events/31/elapsed` = `5.083353132009506`
- `evidence/w7/scenario-w7_rebuild.json#/events/33/elapsed_seconds` = `1.664841409015935`
- `evidence/w7/scenario-w7_rebuild.json#/events/35/elapsed` = `8.020866489998298`
- `evidence/w7/scenario-w7_lossless.json#/events/149/elapsed` = `7.608541284018429`
- `evidence/w7/scenario-w7_lossless.json#/events/151/elapsed_seconds` = `1.0275316539919004`
- `evidence/w7/scenario-w7_lossless.json#/events/153/elapsed` = `9.423820844007423`
- `evidence/w7/scenario-w7_lossy.json#/events/497/elapsed` = `18.48365369599196`
- `evidence/w7/scenario-w7_lossy.json#/events/499/elapsed_seconds` = `0.9373776909778826`
- `evidence/w7/scenario-w7_lossy.json#/events/501/elapsed` = `20.161268979980377`

**WAL catch-up.** The three readiness-to-verification intervals include the harness's
identity queries and any remaining flush
wait after readiness. Some WAL could already have caught up during server startup.
Pure WAL catch-up time and transferred WAL volume remain unknown.

- `evidence/w7/scenario-w7_rebuild.json#/events/34/elapsed` = `7.96443076300784`
- `evidence/w7/scenario-w7_rebuild.json#/events/35/sampled_primary_flush` = `"0/5000000"`
- `evidence/w7/scenario-w7_lossless.json#/events/152/elapsed` = `9.365463223017287`
- `evidence/w7/scenario-w7_lossy.json#/events/500/elapsed` = `20.098981521994574`

**Acknowledgment.** In the lossless test a scripted operator triggered promotion
and obtained synchronous acknowledgment after replacement verification.
This is a scripted incident transaction and observation,
with zero samples of a person's response time. The attempt without a replacement
refused incident establishment. There is no finite demonstrated end to recovery
without a replacement.

- `evidence/w7/scenario-w7_lossless.json#/events/154/elapsed` = `9.43791603500722`
- `evidence/w7/scenario-w7_lossless.json#/events/163/elapsed` = `9.620026729011443`
- `evidence/w7/scenario-w7_lossless.json#/events/148/replacement_standby_absent` = `true`
- `evidence/w7/scenario-w7_lossless.json#/events/148/incident_acknowledged` = `false`

**Provider ambiguity.** In the lossy test, the final same-run assertion found the
known-correlator create resolved as observed. The interval in the table starts at
the engine launch after hold release and includes other fixture work. The exact
instant of resolution after launch could be earlier. The missing-correlator operation was still unresolved at that
assertion. For exposure purposes, a match, a failed read or a released reservation
alone supplies no end time. An authoritative, durably observed disposition under
OPS-27 is the endpoint. End-to-end ambiguity time and time to settle the unresolved
case both remain unknown.

- `evidence/w7/scenario-w7_lossy.json#/events/633/elapsed` = `22.00642120599514`
- `evidence/w7/scenario-w7_lossy.json#/events/2964/elapsed` = `35.814950050000334`
- `evidence/w7/scenario-w7_lossy.json#/events/2964/restored_create_resolved_observed` = `true`
- `evidence/w7/scenario-w7_lossy.json#/events/2964/missing_correlator_requires_operator` = `true`

**Engine restart and key cleanup.** The CNF-388 journeys killed and restarted the engine against loopback
fixtures. The table gives the longest sample of each interval. All three are local loopback timings:
one machine, a fixture that answers at once and visibility windows of a few seconds. The resolution
interval includes steps the test added: the evidence of delivery held back and an operator's
resolution in two samples, and a second restart in one of them. None of the three says how long a
hosted provider would take.

- `evidence/m15b/restart-journey-report.json#/timings/startup_to_complete_pass/0` = `0.575`
- `evidence/m15b/restart-journey-report.json#/timings/startup_to_complete_pass/1` = `0.476`
- `evidence/m15b/restart-journey-report.json#/timings/startup_to_complete_pass/2` = `0.477`
- `evidence/m15b/restart-journey-report.json#/timings/startup_to_complete_pass/3` = `0.629`
- `evidence/m15b/restart-journey-report.json#/timings/startup_to_complete_pass/4` = `0.475`
- `evidence/m15b/restart-journey-report.json#/timings/startup_to_complete_pass/5` = `0.476`
- `evidence/m15b/restart-journey-report.json#/timings/startup_to_complete_pass/6` = `0.527`
- `evidence/m15b/restart-journey-report.json#/timings/restart_to_resolved_operation/0` = `3.849`
- `evidence/m15b/restart-journey-report.json#/timings/restart_to_resolved_operation/1` = `3.577`
- `evidence/m15b/restart-journey-report.json#/timings/restart_to_resolved_operation/2` = `5.729`
- `evidence/m15b/restart-journey-report.json#/timings/restart_to_orphan_key_deleted/0` = `1.555`

**Customer observations informing the synthetic workload.** W7 demonstrated
credential invalidation and quarantine in one lossless run and two replayed payments
in one lossy run. These observations supply no measured customer wait durations.

- `evidence/w7/scenario-w7_lossless.json#/events/263/credentials_invalidated` = `true`
- `evidence/w7/scenario-w7_lossless.json#/events/263/queued_quarantine` = `true`
- `evidence/w7/scenario-w7_lossy.json#/events/632/payment_replay_count` = `2`

### Not measured

Zero samples are available for standby failure to detection, failure to first safe
write, rebuild duration keyed by dataset size, pure WAL catch-up time, a person's
alarm-to-acknowledgment delay, and end-to-end provider ambiguity. Credential reissue,
quarantine and post-outage credit waits also have no duration samples. W8's primary
shutdown fallback did not run, and the W7 no-peer case establishes a refusal with no
measured endpoint.

The first local follow-up would use one existing bounded case to observe one
ambiguity resolution. In an isolated local harness with a short private root and a
free port slot, the command would be

```sh
nix develop --offline --command python3 tests/postgres/harness.py --phase w6 --case w6_c1 --jobs 1
```

Pair the first ambiguous observation with the terminal observed disposition for
the same operation. That case scripts a confirmation-read failure and then restores
the read path, so its timing would be a local fixture sample. It was not run here.
The other gaps need separately planned observation points or a rehearsal. In
particular, no existing scripted case can sample a human acknowledgment.

## Run the worksheet

From the repository root with Python 3:

```sh
python3 tools/exposure.py evidence/w11/inputs.json
python3 tools/exposure.py evidence/w11/inputs.json --check-page docs/exposure.md
```

The first command prints the tables and writes [exposure.json](../evidence/w11/exposure.json).
The second checks the text between the page's table markers, ignoring surrounding
blank lines. To try a different fleet, copy the inputs, change `fleet.small-vm.count`
and run `python3 tools/exposure.py <inputs-copy> --output <result-copy>`. Update a
changed assumption's source and reason. To vary a date, edit the applicable
`effective_hour`, with `null` for a resource that has no stop in that schedule.
A volume's `per_machine` count scales with its parent and its stop remains independent.

## Decisions for the operator

Each decision has a `###` heading followed by a `**Recorded state:**` line with either
`Decided on 2026-12-08.` or `Open until a pilot is proposed.` The runbooks use the same
label with `Accepted as written on 2026-12-08.` and a separate `**Rehearsal status:**`
line. The `**Pilot authorization:**` line records whether these answers permit a pilot.

The four horizons in the last table show how going from one to two to three machines
multiplies each kind's cost in this workload. Customer delay and unresolved work are
separate from cost. The worksheet computes no threshold.

### Acceptable exposure

**Recorded state:** Open until a pilot is proposed.

The operator chose no figure and no rule for setting one. The earlier proposal was not accepted.
It called for an explicit budget decision before any billable step and
for measuring separate-host failure and recovery with priced, independently stoppable
resources and rehearsing the decision with a second person before accepting a larger exposure.

Even one small machine has 70 cents of modeled incremental cost at 72 hours and one
large machine with its volume has 149. The evidence supplies no finite exposure bound
if a synchronous peer cannot be restored.

### Maximum initial fleet and resource count

**Recorded state:** Decided on 2026-12-08.

One small machine with no attached volume, until a recovery and cancellation rehearsal
has run on separate hosts. This is an upper limit. Starting or growing a fleet requires
permission.

The small machine without a volume is the smallest inventory in the size comparison.
The large kind adds an independently billed resource.

### Escalation ownership

**Recorded state:** Open until a pilot is proposed.

The operator chose no person, role or contact. The earlier proposal was not accepted.
It called for a named operator to take the standby alarm, fence and restore service, and
handle unresolved provider work. It proposed a named backup to rehearse the handoff and a
second person to run separate-host recovery, capture alarm and acknowledgment timestamps,
and demonstrate transfer of ownership before fleet growth.

The growing costs in each column make delay consequential even at one machine. The
acknowledgment timing is scripted.

### When to stop new admission

**Recorded state:** Decided on 2026-12-08.

Stop new admission on loss of the designated standby, or whenever safe writes cannot
be verified. Resume only once a verified standby is back. Keep growth paused while any
provider cleanup or exposure cannot be bounded.

The 72 hour comparison shows continuing cost after the large machine's scheduled stop
because its volume remains. The two-node profile's exposure cannot be bounded from
these samples.

### Runbooks

**Recorded state:** Accepted as written on 2026-12-08.

The operator accepts the written [recovery](recovery.md) and [release](release.md)
procedures for a first one-machine pilot.

**Rehearsal status:** No person has followed the procedures, and they have not been run on separate hosts.

**Pilot authorization:** None.

The project's recorded decision of 2026-12-01 requires
the specification's full conformance checklist before the implementation touches any
real provider account. The first real provider path and its spending limit remain open
under [D-8](decisions.md#open).
