"""Hand-calculated examples for the W11 worksheet and its command line."""

from copy import deepcopy
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest

import exposure


ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "evidence/w11/inputs.json"


def costs(result):
    return [(row["gross_minor"], row["incremental_minor"]) for row in result["scenarios"]]


class ExposureTest(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(INPUTS.read_text())

    def small_only(self):
        self.data["fleet"]["small-vm"]["count"] = 1
        self.data["fleet"]["large-vm"]["count"] = 0
        self.data["normal_schedule"] = {}
        return self.data["fleet"]["small-vm"]

    def amounts(self):
        return [(gross["USD"], incremental["USD"]) for gross, incremental in costs(exposure.calculate(self.data))]

    def test_reference_inventory(self):
        self.assertEqual(self.amounts(), [(19, 0), (49, 19), (157, 127), (319, 289)])

    def test_prv_44_one_hour_minimum_price_and_one_fixed_fee(self):
        small = self.small_only()
        small["billing"]["first_unit_floor_minor"] = "5"
        self.assertEqual(self.amounts(), [(7, 0), (12, 0), (30, 0), (78, 0)])

    def test_prv_44_billing_unit_boundaries(self):
        small = self.small_only()
        for stop, expected in [
            ("0.99", [3, 3, 3, 3]), ("1", [3, 3, 3, 3]), ("1.01", [3, 4, 4, 4]),
            ("5.99", [3, 8, 8, 8]), ("6", [3, 8, 8, 8]), ("6.01", [3, 8, 9, 9]),
            ("23.99", [3, 8, 26, 26]), ("24", [3, 8, 26, 26]), ("24.01", [3, 8, 26, 27]),
            ("71.99", [3, 8, 26, 74]), ("72", [3, 8, 26, 74]), ("72.01", [3, 8, 26, 74]),
        ]:
            with self.subTest(stop=stop):
                small["scheduled_stop"]["effective_hour"] = stop
                self.assertEqual(self.amounts(), list(zip(expected, [0, 0, 0, 0])))

    def test_prv_13_scheduled_stop_precedes_later_normal_work_and_fee(self):
        small = self.small_only()
        small["pricing"]["fee_due_hour"] = "2.5"
        small["scheduled_stop"]["effective_hour"] = "2.5"
        self.data["normal_schedule"] = {"small-vm": {"effective_hour": "4"}}
        self.assertEqual(self.amounts(), [(1, 0), (3, 0), (3, 0), (3, 0)])

    def test_exact_elapsed_rounds_difference_after_subtraction(self):
        small = self.small_only()
        small["billing"].update(rule="elapsed", unit_hours="0")
        small["pricing"].update(rate_minor="0.25", fixed_fee_minor="0")
        self.data["normal_schedule"] = {"small-vm": {"effective_hour": "0.1"}}
        self.assertEqual(self.amounts(), [(1, 1), (2, 2), (6, 6), (18, 18)])

    def test_prv_44_zero_length_floor_buys_no_time(self):
        small = self.small_only()
        small["billing"].update(rule="elapsed", unit_hours="0", first_unit_floor_minor="5")
        small["pricing"]["fixed_fee_minor"] = "0"
        self.assertEqual(self.amounts(), [(6, 0), (11, 0), (29, 0), (77, 0)])
        self.data["normal_schedule"] = {"small-vm": {"effective_hour": 0}}
        self.assertEqual(self.amounts(), [(6, 1), (11, 6), (29, 24), (77, 72)])

    def test_prv_13b_owed_setup_fee_survives_stop_at_onset(self):
        small = self.small_only()
        self.data["normal_schedule"] = {"small-vm": {"effective_hour": 0}}
        self.assertEqual(self.amounts(), [(3, 0), (8, 5), (26, 23), (74, 71)])
        small["scheduled_stop"]["effective_hour"] = 0
        self.assertEqual(self.amounts(), [(3, 0), (3, 0), (3, 0), (3, 0)])

    def test_prv_13b_attachment_owes_only_its_own_minimum_at_onset(self):
        volume = self.data["fleet"]["large-volume"]
        volume["billing"].update(rule="whole_unit", unit_hours="1")
        self.data["normal_schedule"] = {"large-volume": {"effective_hour": 0}}
        self.assertEqual(self.amounts()[0], (19, 1))
        volume["billing"]["first_unit_floor_minor"] = "2"
        self.assertEqual(self.amounts()[0], (20, 0))

    def test_increment_never_exceeds_gross_or_charges_when_no_change_is_due(self):
        self.data["normal_schedule"] = {}
        self.assertEqual(self.amounts(), [(19, 0), (49, 0), (157, 0), (319, 0)])
        self.data["normal_schedule"] = {kind: {"effective_hour": 0} for kind in self.data["fleet"]}
        self.assertEqual(self.amounts(), [(19, 1), (49, 31), (157, 139), (319, 301)])

    def test_unknown_measurements_propagate(self):
        row = exposure.calculate(self.data)["scenarios"][0]
        self.assertEqual(row["disruption"], {
            "credential_recovery": {"count": 3, "duration_seconds": "unknown"},
            "quarantined_operations": {"count": 1, "duration_seconds": "unknown"},
            "delayed_funding_or_credits": {"count": 2, "duration_seconds": 3600},
            "unresolved_work": {"count": 1, "duration_seconds": "unknown"},
        })
        self.data["measurements"]["credential_recovery"]["seconds"] = "12.5"
        changed = exposure.calculate(self.data)["scenarios"][0]["disruption"]
        self.assertEqual(changed["credential_recovery"], {"count": 3, "duration_seconds": 13})

    def run_cli(self, folder, data, *args):
        input_path = folder / "inputs.json"
        input_path.write_text(json.dumps(data))
        return subprocess.run(
            [sys.executable, str(ROOT / "tools/exposure.py"), str(input_path),
             "--output", str(folder / "result.json"), *args],
            capture_output=True, text=True, check=False,
        )

    def test_refusals_are_named_and_have_no_output(self):
        changes = [
            ("fleet.small-vm.pricing.rate_minor", lambda data: data["fleet"]["small-vm"]["pricing"].update(rate_minor=-1)),
            ("fleet.small-vm.pricing.rate_minor", lambda data: data["fleet"]["small-vm"]["pricing"].update(rate_minor=float("nan"))),
            ("fleet.small-vm.count", lambda data: data["fleet"]["small-vm"].update(count=-1)),
            ("fleet.small-vm.count", lambda data: data["fleet"]["small-vm"].update(count=float("inf"))),
            ("fleet.small-vm.billing", lambda data: data["fleet"]["small-vm"].pop("billing")),
            ("fleet.small-vm.billing.rule", lambda data: data["fleet"]["small-vm"]["billing"].update(rule="unknown")),
            ("scenarios.hours", lambda data: data["scenarios"]["hours"].__setitem__(0, 2)),
            ("normal_schedule.missing", lambda data: data["normal_schedule"].update(missing={"effective_hour": 1})),
        ]
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            for field, change in changes:
                with self.subTest(field=field, change=change):
                    data = deepcopy(self.data)
                    change(data)
                    folder = Path(tmp)
                    run = self.run_cli(folder, data)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn(field, run.stderr)
                    self.assertEqual(run.stdout, "")
                    self.assertFalse((folder / "result.json").exists())

    def test_page_check_fails_on_changed_figure(self):
        real_page = (ROOT / "docs/exposure.md").read_text()
        figure = "| 6 | 49 USD | 19 USD |"
        self.assertEqual(real_page.count(figure), 1)
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            folder = Path(tmp)
            page = folder / "exposure.md"
            page.write_text(real_page)
            self.assertEqual(self.run_cli(folder, self.data, "--check-page", str(page)).returncode, 0)
            page.write_text(real_page.replace(figure, "| 6 | 48 USD | 19 USD |"))
            run = self.run_cli(folder, self.data, "--check-page", str(page))
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("exposure tables differ", run.stderr)
            self.assertEqual(run.stdout, "")


if __name__ == "__main__":
    unittest.main()
