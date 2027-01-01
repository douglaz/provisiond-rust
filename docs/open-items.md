# Open conformance items for the pilot

How much of the checklist that a first pilot needs is demonstrated here, read from the
[conformance map](conformance-map.md) on 2026-12-28. It counts records and judges no item's difficulty.

On 2026-12-15 the checklist's 264 items were sorted for the pilot: 213 to be demonstrated first, 40 that
may wait under [OVR-20](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/00-overview.md#L369),
and 11 that do not apply to it. On 2026-12-25 nine of the 213 joined the items that may wait, and 20 more
were split into a part the pilot needs and a part that waits. That leaves 204 to be demonstrated first,
49 that may wait and 11 that do not apply. Nothing else in the sort was redone.

## The 204 required first

| State | Items |
|---|---:|
| Demonstrated as a whole | 148 |
| Partial: the map names the item and a recorded run shows some of it | 38 |
| Partial: only a requirement the item cites has a recorded run | 15 |
| Open: no recorded run for the item or for a requirement it cites | 3 |
| **Not demonstrated as a whole** | **56** |

An item counts as demonstrated only where the map says the whole item is, and the map says that of
148. The second kind of partial is weak evidence: the run was made for the requirement, and nobody has
checked how much of the item it covers.

**Batch 2 snapshot.** Against the map at `6957ff0`, no item moved between open and partial in batch 2.
7 items that had only a cited requirement's run now have a row and a run of their own:
CNF-55, CNF-188, CNF-236, CNF-245, CNF-278, CNF-294, CNF-362.
35 more gained a recorded run and kept their state:

CNF-29, CNF-56, CNF-63, CNF-88, CNF-164, CNF-199, CNF-218, CNF-237, CNF-248, CNF-253, CNF-284,
CNF-286, CNF-289, CNF-290, CNF-292, CNF-295, CNF-296, CNF-298, CNF-303, CNF-307, CNF-308, CNF-310,
CNF-312, CNF-317, CNF-324, CNF-328, CNF-329, CNF-339, CNF-343, CNF-352, CNF-358, CNF-359, CNF-360,
CNF-361, CNF-374.

### Demonstrated as a whole

CNF-1, CNF-2, CNF-3, CNF-7, CNF-8, CNF-9, CNF-10, CNF-11, CNF-14, CNF-15, CNF-18, CNF-19, CNF-21,
CNF-22, CNF-23, CNF-24, CNF-25, CNF-26, CNF-27, CNF-30, CNF-33, CNF-35, CNF-55, CNF-56, CNF-58,
CNF-59, CNF-60, CNF-61, CNF-62, CNF-70, CNF-71, CNF-72, CNF-73, CNF-74, CNF-76, CNF-78, CNF-79,
CNF-80, CNF-81, CNF-82, CNF-84, CNF-85, CNF-86, CNF-87, CNF-88, CNF-89, CNF-90, CNF-91, CNF-92,
CNF-93, CNF-95, CNF-96, CNF-97, CNF-99, CNF-100, CNF-101, CNF-102, CNF-103, CNF-104, CNF-106,
CNF-107, CNF-109, CNF-110, CNF-125, CNF-126, CNF-130, CNF-134, CNF-142, CNF-144, CNF-149, CNF-150,
CNF-151, CNF-153, CNF-154, CNF-155, CNF-157, CNF-158, CNF-159, CNF-160, CNF-161, CNF-162, CNF-163,
CNF-164, CNF-165, CNF-166, CNF-168, CNF-169, CNF-173, CNF-174, CNF-176, CNF-178, CNF-179, CNF-188,
CNF-189, CNF-190, CNF-191, CNF-196, CNF-197, CNF-199, CNF-203, CNF-211, CNF-212, CNF-216, CNF-217,
CNF-218, CNF-219, CNF-220, CNF-235, CNF-237, CNF-242, CNF-247, CNF-259, CNF-260, CNF-262, CNF-274,
CNF-282, CNF-284, CNF-286, CNF-290, CNF-291, CNF-292, CNF-294, CNF-296, CNF-298, CNF-299, CNF-304,
CNF-307, CNF-308, CNF-309, CNF-311, CNF-315, CNF-317, CNF-319, CNF-324, CNF-325, CNF-327, CNF-343,
CNF-345, CNF-358, CNF-359, CNF-360, CNF-361, CNF-364, CNF-367, CNF-368, CNF-369, CNF-371, CNF-373.

### Partial, named by the map

CNF-16, CNF-20, CNF-31a, CNF-31b, CNF-32, CNF-34, CNF-54, CNF-57, CNF-69, CNF-198, CNF-228, CNF-233,
CNF-236, CNF-238, CNF-245, CNF-248, CNF-250, CNF-251, CNF-253, CNF-257, CNF-271, CNF-275, CNF-278,
CNF-279, CNF-288, CNF-289, CNF-295, CNF-303, CNF-312, CNF-313, CNF-316, CNF-322, CNF-323, CNF-340,
CNF-354, CNF-362, CNF-365, CNF-366.

### Partial, through a cited requirement only

CNF-29, CNF-63, CNF-64, CNF-175, CNF-241, CNF-277, CNF-305, CNF-310, CNF-318, CNF-329, CNF-330,
CNF-339, CNF-342, CNF-352, CNF-374.

### Open

CNF-152, CNF-171, CNF-344.

## Required in part for the pilot

These 20 stay in the 204. Before the pilot's first provider call, everything in the second column is
demonstrated. The third column may wait under reason (a) of OVR-20, "unreachable", for the reasons given
in the next section. An item whose pilot part is shown is still not demonstrated as a whole, and the
conformance map keeps it partial.

| Item | Required for the pilot | Waits |
|---|---|---|
| [CNF-16](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L127) | No private key in any log line, result or error | The rescue password |
| [CNF-20](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L187) | `unsupported` for every operation a driver does not declare; capabilities and the machine read work | The rescue-session refresh |
| [CNF-31a](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L243) | The create rows, on both sides of acceptance | The install rows |
| [CNF-31b](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L262) | Every error kind has a stated class for every kind of operation the engine accepts; the create row on both sides of step 9; the delete cases before and after the marker | Install, rescue, power, reverse DNS and attachment release |
| [CNF-34](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L316) | Both create cases, and the complete create that proceeds | The install cases |
| [CNF-54](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L413) | A delete without the acknowledgement is refused | Install |
| [CNF-69](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L605) | The creation, destruction and spend ceilings: the refusal's kind and details, its place in the pipeline, and the exempt system cancellation | The imaging ceiling |
| [CNF-198](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2581) | Every increment of a machine at a cadence that subdivides the period is posted, and no key drops one | Two attachments on one machine |
| [CNF-236](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L3958) | All four checks, the quarantine, the quarantined deletes and the restart, for a machine | The same for an attachment |
| [CNF-238](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L3932) | A delete of a machine that is already gone succeeds and closes its commitment | The surviving-attachment condition |
| [CNF-245](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L3873) | Pagination, yielding when rate limited, no delay to caller work, the indexed read, and an unrecorded machine that is only reported | Deleting an imported image |
| [CNF-257](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2893) | A machine attached by resolving an ambiguous create keeps the list its create recorded, whatever the offer says now; the machine view always carries the list, `[]` when it is null | Refusing an install that names an absent strategy |
| [CNF-279](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L3481) | A dispatched delete whose reply was lost: `applied` and `not_applied` are both accepted. Both are refused on a create. A retry's markers start unset, and a marker survives the payload purge | Install, rescue, power, reverse DNS and attachment release |
| [CNF-288](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2277) | No route returns a settled create or delete to `queued`; what a restore does to a delete; `retry` starts a fresh attempt on a stalled episode only | Install, rescue, power, reverse DNS and suspension |
| [CNF-289](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L1881) | The summary of a create | The summary of an install |
| [CNF-303](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L3643) | The caller key of a create on the configured provider: kept while its operation is open, deleted by a complete pass once settled and bound, kept and reported when nothing binds it, and the failures before acceptance | Rescue keys, and the cases of Robot, Cloud and DigitalOcean |
| [CNF-323](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L4604) | Create and delete | The other kinds |
| [CNF-354](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L4996) | Inspection that no path the pilot sells can leave a billable attachment | The paths of other providers |
| [CNF-362](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2065) | Create and delete, and refresh or suspension if either is built | Install, rescue inventory, power, reverse DNS and attachment release |
| [CNF-366](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2010) | The same kinds as CNF-362 | The same kinds as CNF-362 |

## Waiting as a whole since 2026-12-25

These 9 are among the 49 that may wait. No path they exercise is reachable in the pilot:

- **No attachment.** `validate_descriptor` (`src/pricing.rs`) refuses an account that declares a
  surviving attachment, and an offer that lists an attachment is not sellable.
- **No install or rescue.** The hosted account declares only listing, ordering and deleting
  (`declaration` in `src/terms.rs`), and the worker runs only creates and deletes.
- **Provider not configured.** The pilot uses one account at one provider.

| Item | Why it cannot be reached | Reason |
|---|---|---|
| [CNF-65](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L596) | It needs a delete that leaves attachments behind | no attachment |
| [CNF-108](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L4543) | It needs a billable attachment that is not released | no attachment |
| [CNF-187](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2497) | It needs a billable attachment that survives its machine | no attachment |
| [CNF-206](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2723) | It needs an account with rescue and an install that writes a disk | no install or rescue |
| [CNF-214](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2863) | It needs a billable attachment metered beside its machine | no attachment |
| [CNF-293](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L2261) | It needs an attachment to release | no attachment |
| [CNF-326](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L4646) | It needs an attachment release to resolve | no attachment |
| [CNF-328](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L4661) | It needs an attachment release that carries a date | no attachment |
| [CNF-347](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L4954) | It asserts the survivor kinds of three providers that are not configured | provider not configured |

All 29 items in these two tables are demonstrated in full before installation, rescue, images or
separately billed attachments are sold.

## Added to the checklist since the sort

These apply to the pilot and are not in the 204. The state is the map's.

| Item | What it asserts | State in the map |
|---|---|---|
| [CNF-375](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5283) | A pay-first create is paid outside the engine and charges a customer only when paid and delivered | partial |
| [CNF-376](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5360) | A first-contact account record is the driver's own request and creates nothing else | partial |
| [CNF-377](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5373) | A throttle limit has a distinct declared and disclosed bound | demonstrated |
| [CNF-378](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5381) | Traffic admission follows the dated throttle terms | implemented |
| [CNF-379](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5390) | The invoice ceiling uses the claim-rechecked native price and hard cap | implemented |
| [CNF-380](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5404) | The single-source EUR basis stays inside the opted-in pilot | implemented |
| [CNF-381](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5429) | The opt-in's payable invoices stop at the UTC day ceiling | implemented |
| [CNF-382](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5446) | The month ceiling holds across days, restarts and a promotion | implemented |
| [CNF-385](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5536) | A billing read keeps each pay-first order's attribution, and a payment discharges only its own order | implemented |
| [CNF-386](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5559) | The offline canary drill ends with an empty account and balanced books on each of five paths | partial |
| [CNF-387](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5599) | One complete pass removes an owned settled key, and keeps and reports a key no record owns | implemented |
| [CNF-388](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5624) | A restart converges each provider account before it buys on it, and says what needs a person | partial |
| [CNF-390](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L1528) | A solvency check past its greatest age stops new sales and nothing else, and one snapshot orders a purchase and a halt | demonstrated |
| [CNF-391](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5726) | An included installation hands over a started system or leaves nothing | implemented |
| [CNF-392](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5743) | Two failed installations leave no server or customer charge | implemented |
| [CNF-393](https://github.com/douglaz/provisiond/blob/575443e7d475a277dace8d072b408e24888b9fad/10-conformance-checklist.md#L5757) | A dedicated server that misses its deadline does not attach or charge | implemented |

CNF-383 and CNF-384 were also added. They need a second provider account, so they do not apply to a
pilot on one account. The map marks both `implemented`.

### Added items partly shown by a recorded run

CNF-378, CNF-379, CNF-380, CNF-381, CNF-382.
