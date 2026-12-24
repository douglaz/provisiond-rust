# Open conformance items for the pilot

How much of the checklist that a first pilot needs is demonstrated here, read from the
[conformance map](conformance-map.md) on 2026-12-24. It counts records and judges no item's difficulty.

On 2026-12-15 the checklist's 264 items were sorted for the pilot: 213 to be demonstrated first, 40 that
may wait under [OVR-20](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/00-overview.md#L368),
and 11 that do not apply to it. The sort was not redone.

## The 213 required first

| State | Items |
|---|---:|
| Demonstrated as a whole | 46 |
| Partial: the map names the item and a recorded run shows some of it | 29 |
| Partial: only a requirement the item cites has a recorded run | 91 |
| Open: no recorded run for the item or for a requirement it cites | 47 |
| **Not demonstrated as a whole** | **167** |

An item counts as demonstrated only where the map says the whole item is, and the map says that of
46. The second kind of partial is weak evidence: the run was made for the requirement, and nobody has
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

CNF-3, CNF-7, CNF-9, CNF-21, CNF-22, CNF-24, CNF-25, CNF-26, CNF-30, CNF-33, CNF-35, CNF-59, CNF-62,
CNF-74, CNF-76, CNF-84, CNF-87, CNF-88, CNF-89, CNF-93, CNF-95, CNF-96, CNF-103, CNF-106, CNF-107,
CNF-109, CNF-110, CNF-150, CNF-154, CNF-158, CNF-163, CNF-164, CNF-165, CNF-168, CNF-178, CNF-190,
CNF-196, CNF-199, CNF-203, CNF-259, CNF-327, CNF-345, CNF-359, CNF-364, CNF-368, CNF-369.

### Partial, named by the map

CNF-32, CNF-55, CNF-56, CNF-57, CNF-85, CNF-99, CNF-160, CNF-162, CNF-188, CNF-218, CNF-236,
CNF-245, CNF-271, CNF-274, CNF-278, CNF-284, CNF-290, CNF-294, CNF-295, CNF-296, CNF-298, CNF-299,
CNF-308, CNF-312, CNF-362, CNF-365, CNF-366, CNF-367, CNF-373.

### Partial, through a cited requirement only

CNF-8, CNF-23, CNF-27, CNF-29, CNF-34, CNF-61, CNF-63, CNF-64, CNF-69, CNF-70, CNF-71, CNF-73,
CNF-78, CNF-80, CNF-82, CNF-91, CNF-130, CNF-144, CNF-151, CNF-153, CNF-159, CNF-161, CNF-174,
CNF-175, CNF-179, CNF-187, CNF-189, CNF-191, CNF-197, CNF-198, CNF-206, CNF-211, CNF-212, CNF-214,
CNF-216, CNF-217, CNF-219, CNF-220, CNF-233, CNF-235, CNF-237, CNF-238, CNF-241, CNF-242, CNF-247,
CNF-248, CNF-251, CNF-253, CNF-257, CNF-260, CNF-262, CNF-275, CNF-277, CNF-279, CNF-282, CNF-286,
CNF-288, CNF-289, CNF-291, CNF-292, CNF-303, CNF-304, CNF-305, CNF-307, CNF-309, CNF-310, CNF-311,
CNF-313, CNF-315, CNF-316, CNF-317, CNF-318, CNF-319, CNF-322, CNF-323, CNF-324, CNF-325, CNF-328,
CNF-329, CNF-330, CNF-339, CNF-340, CNF-342, CNF-343, CNF-352, CNF-354, CNF-358, CNF-360, CNF-361,
CNF-371, CNF-374.

### Open

CNF-1, CNF-2, CNF-10, CNF-11, CNF-14, CNF-15, CNF-16, CNF-18, CNF-19, CNF-20, CNF-31a, CNF-31b,
CNF-54, CNF-58, CNF-60, CNF-65, CNF-72, CNF-79, CNF-81, CNF-86, CNF-90, CNF-92, CNF-97, CNF-100,
CNF-101, CNF-102, CNF-104, CNF-108, CNF-125, CNF-126, CNF-134, CNF-142, CNF-149, CNF-152, CNF-155,
CNF-157, CNF-166, CNF-169, CNF-171, CNF-173, CNF-176, CNF-228, CNF-250, CNF-293, CNF-326, CNF-344,
CNF-347.

## Added to the checklist since the sort

These apply to the pilot and are not in the 213. The state is the map's.

| Item | What it asserts | State in the map |
|---|---|---|
| [CNF-375](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5168) | A pay-first create is paid outside the engine and charges a customer only when paid and delivered | not implemented |
| [CNF-376](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5222) | A first-contact account record is the driver's own request and creates nothing else | not implemented |
| [CNF-377](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5235) | A throttle limit has a distinct declared and disclosed bound | implemented |
| [CNF-378](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5243) | Traffic admission follows the dated throttle terms | implemented |
| [CNF-379](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5252) | The invoice ceiling uses the claim-rechecked native price and hard cap | implemented |
| [CNF-380](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5266) | The single-source EUR basis stays inside the opted-in pilot | implemented |
| [CNF-381](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5291) | The opt-in's payable invoices stop at the UTC day ceiling | implemented |
| [CNF-382](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5308) | The month ceiling holds across days, restarts and a promotion | implemented |
| [CNF-385](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5398) | A billing read keeps each pay-first order's attribution, and a payment discharges only its own order | implemented |
| [CNF-386](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5421) | The offline canary drill ends with an empty account and balanced books on each of five paths | partial |
| [CNF-387](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5461) | One complete pass removes an owned settled key, and keeps and reports a key no record owns | implemented |
| [CNF-388](https://github.com/douglaz/provisiond/blob/9180ff3eb8d281632e9e8c6c6366c1209203eff8/10-conformance-checklist.md#L5486) | A restart converges each provider account before it buys on it, and says what needs a person | partial |

CNF-383 and CNF-384 were also added. They need a second provider account, so they do not apply to a
pilot on one account. The map marks both `implemented`.
