#!/usr/bin/env python3
"""Tests of the evidence compiler: each refusal has one negative control beside a passing run."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
import contextlib
import copy
import dataclasses
import functools
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence_compiler as ec  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SPEC = json.loads((ROOT / "spec-lock.json").read_text())["specification"]["commit"]
OTHER = "1" * 40
CANARY = "offline_canary_drill_five_paths"
ISOLATION = "external_call_isolation"  # claims CNF-298 on ENG-08, one of the item's three map rows
OVERLOAD = "overload_and_lost_reply_replay"
COMMITS = "commit_lifecycle"
BILLING = "billing_payables_and_alarms"  # claims CNF-310 and CNF-385, both `implemented` in the map
RESTART = "startup_wait_and_restart_journeys"
CHECKS = "connection_checks"  # claims CNF-56 and CNF-365
MESSAGE = "connection_check_message"  # claims CNF-389 on the seven arms of check_message
CHECKOUT_DEADLINE = "whole pool checkout deadline (waiting/create/admission): deadline has elapsed"
EPISODES = "termination_episodes"
PROMOTION = "recovery_promotion_and_close"  # all of W7: one child for each case
LATE_POLL = "w7_lossy_late_poll"  # the child that holds a poll until its time limit
MULTI_PROVIDER = "multi_provider_selection"  # a journey of the harness, whose manifest holds its report
FIRST_BATCH = {f"CNF-{n}" for n in (25, 35, 88, 89, 93, 103, 109, 158, 368)}
SECOND_BATCH = {f"CNF-{n}" for n in (
    7, 9, 21, 24, 26, 30, 33, 59, 74, 95, 107, 110, 150, 154, 178, 190, 196, 203,
)}
THIRD_BATCH = {f"CNF-{n}" for n in (
    3, 22, 62, 76, 84, 87, 96, 106, 163, 164, 165, 168, 199, 259, 327, 345, 359, 364, 369,
)}
FORWARD_STRESS = {"CNF-311"}
PERIODIC_METERING = {"CNF-100", "CNF-260", "CNF-299", "CNF-307"}
FOURTH_BATCH = {f"CNF-{n}" for n in (159, 160, 161, 162, 211, 212, 216, 235, 262, 291, 304, 309, 315, 317)}
RATE_WINDOW = {"CNF-99", "CNF-218", "CNF-308", "CNF-319"}
CREDENTIAL_BOUNDARY = {f"CNF-{n}" for n in (58, 60, 61, 71, 72, 73, 81, 102, 104, 142, 151, 153, 157, 173)}
COVER_AND_OFFERS = {f"CNF-{n}" for n in (92, 101, 126, 134, 219, 282)}
REGTEST_DEPOSITS = {"CNF-118", "CNF-120", "CNF-121", "CNF-122", "CNF-127", "CNF-128", "CNF-129", "CNF-254"}
FIFTH_BATCH = {f"CNF-{n}" for n in (
    1, 2, 8, 10, 11, 14, 15, 19, 23, 27, 78, 79, 85, 86, 90, 91, 97, 125, 130, 155, 166, 169, 174, 176, 179, 189, 197,
    237, 242, 247, 274, 286, 292, 324, 325, 343,
)}
SIXTH_BATCH = {f"CNF-{n}" for n in (
    18, 55, 56, 70, 80, 82, 144, 149, 188, 191, 217, 220, 284, 290, 294, 296, 298, 358, 360, 361, 367, 371, 373,
)}
ADDED_WHOLE = {"CNF-377", "CNF-390"}  # added since the sort
PRICE_AND_CHECK_AGES = {"CNF-139"} | ADDED_WHOLE
SCENARIO_COUNT = 131
REPORT_FILES = {CANARY: "canary-drill-report.json", RESTART: "restart-journey-report.json"}


def git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=Example", "-c", "user.email=example@example.invalid", "-c", "commit.gpgsign=false",
                "-c", "maintenance.auto=false"]  # its background lock file vanishes while a template is copied
    return subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True).stdout


def commit(root: Path) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "fixture")
    return git(root, "rev-parse", "HEAD").strip()


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert text.count(old) == 1, (path.name, text.count(old), old)
    path.write_text(text.replace(old, new))


def nested(field: str, value, siblings: dict | None = None) -> dict:
    """The smallest object with `value`, and `siblings` beside it, at a field path of the catalog, where [] stands
    for one list item."""
    *path, last = field.replace("[]", ".[]").split(".")
    value = [value] if last == "[]" else {**(siblings or {}), last: value}
    for part in reversed(path):
        value = [value] if part == "[]" else {part: value}
    return value


def command_of(rule: dict) -> list[str]:
    """A command that a catalog rule describes."""
    return [f"<run-dir>/bin/{rule['command']}", *shlex.split(rule["arguments"].replace("*", "25500"))]


UNKNOWN = object()


class HarnessPath:
    """Follows one harness command from harness.dispatch and lists the records that path appends.

    It evaluates only what selects a path: the phase, the case, constants, and loops over them. A
    branch it cannot decide counts, unless it ends by raising. Names from elsewhere never do.
    """

    folder = ROOT / "tests/postgres"

    def __init__(self, command: str) -> None:
        argv = command.split()
        options = dict(zip(argv[2::2], argv[3::2]))
        self.args = {"phase": options["--phase"], "case": options.get("--case"), "defect": None}
        self.records: list[tuple[str, object]] = []
        self.active: set[tuple] = set()
        self.call("harness", "dispatch", [])

    @staticmethod
    @functools.lru_cache(maxsize=None)
    def module(name: str):
        """(functions, imported names) of one harness module."""
        tree = ast.parse((HarnessPath.folder / f"{name}.py").read_text())
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        imported = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (HarnessPath.folder / f"{node.module}.py").exists():
                imported.update({alias.asname or alias.name: (node.module, alias.name) for alias in node.names})
            elif isinstance(node, ast.Import):
                imported.update({alias.name: (alias.name, None) for alias in node.names
                                 if (HarnessPath.folder / f"{alias.name}.py").exists()})
        return functions, imported

    @staticmethod
    @functools.lru_cache(maxsize=None)
    def inventory() -> dict:
        """Case lists and handlers as the harness itself builds them on import."""
        script = "import json, w4_regressions, w5, w6, w7, journey, regtest_journey, purchase_journey; print(json.dumps({" \
                 "**{m.__name__: list(m.CASES) for m in (w5, w6, w7, journey, regtest_journey, purchase_journey)}, " \
                 "'workflow': list(w4_regressions.CASES), " \
                 "'workflow_handlers': {n: [f.__module__, f.__name__] for n, f in w4_regressions.CASES.items()}, " \
                 "'steps': {case: [s.__name__ for s in steps] for case, steps in journey.CASES.items()}, " \
                 "'handlers': {n: [f.__module__, f.__name__] for m in (w5, w6) for n, f in m.SCENARIOS.items()}}))"
        env = {**os.environ, "PROVISIOND_HARNESS_ROOT": "/example-root", "PROVISIOND_HARNESS_UNIT": "example.service",
               "PYTHONPATH": str(HarnessPath.folder)}
        done = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, env=env, check=True,
                              capture_output=True, text=True)
        return json.loads(done.stdout)

    def value(self, node, scope: dict, module: str):
        def of(child):
            return self.value(child, scope, module)

        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id == "CASES" and node.id not in scope:
                return self.inventory().get(module, UNKNOWN)
            return scope.get(node.id, UNKNOWN)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "args":
            return self.args.get(node.attr, UNKNOWN)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return [of(child) for child in node.elts]
        if isinstance(node, ast.IfExp):
            test = of(node.test)
            return UNKNOWN if test is UNKNOWN else of(node.body if test else node.orelse)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            operand = of(node.operand)
            return UNKNOWN if operand is UNKNOWN else not operand
        if isinstance(node, ast.BoolOp):
            parts, stop = [of(child) for child in node.values], isinstance(node.op, ast.Or)
            for part in parts:
                if part is UNKNOWN or bool(part) is stop:
                    return part
            return parts[-1]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = of(node.left), of(node.right)
            return left + right if isinstance(left, str) and isinstance(right, str) else UNKNOWN
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, right, operator = of(node.left), of(node.comparators[0]), type(node.ops[0])
            if left is UNKNOWN or right is UNKNOWN or isinstance(right, list) and UNKNOWN in right:
                return UNKNOWN
            return {ast.Eq: lambda: left == right, ast.NotEq: lambda: left != right, ast.Is: lambda: left is right,
                    ast.IsNot: lambda: left is not right, ast.In: lambda: left in right,
                    ast.NotIn: lambda: left not in right}.get(operator, lambda: UNKNOWN)()
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args:
            columns = [of(child) for child in node.args]
            if node.func.id == "enumerate" and columns[0] is not UNKNOWN:
                return [[UNKNOWN, item] for item in columns[0]]
            if node.func.id == "zip" and columns[0] is not UNKNOWN:
                return [[item, *[UNKNOWN] * (len(columns) - 1)] for item in columns[0]]
        return UNKNOWN

    def results(self, node, scope: dict, module: str) -> list:
        """Every value a `result=` expression can take; of a choice that cannot be decided, both sides."""
        if isinstance(node, ast.IfExp) and self.value(node.test, scope, module) is UNKNOWN:
            return self.results(node.body, scope, module) + self.results(node.orelse, scope, module)
        return [self.value(node, scope, module)]

    def target(self, node, scope: dict, module: str):
        """(module, function) a call expression names, or None for anything outside the harness."""
        functions, imported = self.module(module)
        if isinstance(node, ast.Name):
            return (module, node.id) if node.id in functions else imported.get(node.id)
        if isinstance(node, ast.IfExp):
            test = self.value(node.test, scope, module)
            return None if test is UNKNOWN else self.target(node.body if test else node.orelse, scope, module)
        if isinstance(node, ast.Lambda) and isinstance(node.body, ast.Call):
            return self.target(node.body.func, scope, module)
        if isinstance(node, ast.Subscript):
            case = self.value(node.slice, scope, module)
            if isinstance(node.value, ast.Name) and node.value.id == "SCENARIOS":
                return self.inventory()["handlers"].get(case)
            if isinstance(node.value, ast.Name) and node.value.id == "CASES" and module == "workflow":
                return self.inventory()["workflow_handlers"].get(case)
            handlers = zip(node.value.keys, node.value.values) if isinstance(node.value, ast.Dict) else ()
            return next((self.target(handler, scope, module) for key, handler in handlers
                         if self.value(key, scope, module) == case), None)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in imported:
            return imported[node.value.id][0], node.attr
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            owner, name = node.args[0], self.value(node.args[1], scope, module)
            if isinstance(owner, ast.Name) and owner.id in imported and isinstance(name, str):
                return imported[owner.id][0], name
        return None

    def call(self, module: str, name: str, values: list, keywords: dict | None = None) -> None:
        function = self.module(module)[0].get(name)
        if function is None:
            return
        names = [argument.arg for argument in function.args.args]
        defaults = [getattr(node, "value", UNKNOWN) for node in function.args.defaults]
        scope = dict(zip(names[len(names) - len(defaults):], defaults)) | dict(zip(names, values)) | (keywords or {})
        key = module, name, repr([(k, v) for k, v in scope.items() if v is not UNKNOWN])
        if key not in self.active:
            self.active.add(key)
            self.block(function.body, scope, module)
            self.active.discard(key)

    def expression(self, node, scope: dict, module: str) -> None:
        for call in [child for child in ast.walk(node) if isinstance(child, ast.Call)]:
            if isinstance(call.func, ast.Name) and call.func.id == "dict":
                fields = {word.arg: word.value for word in call.keywords}
                if {"test", "result"} <= fields.keys():
                    name = self.value(fields["test"], scope, module)
                    self.records += [(name, result) for result in self.results(fields["result"], scope, module)]
            target = self.target(call.func, scope, module)
            if target and target[1]:
                self.call(*target, [self.value(argument, scope, module) for argument in call.args],
                          {word.arg: self.value(word.value, scope, module) for word in call.keywords})

    def block(self, body: list, scope: dict, module: str) -> str | None:
        """Run the statements; "return" or "raise" when the block cannot reach its end."""
        for node in body:
            end = None
            if isinstance(node, ast.If):
                self.expression(node.test, scope, module)
                test = self.value(node.test, scope, module)
                if test is not UNKNOWN:
                    end = self.block(node.body if test else node.orelse, scope, module)
                else:
                    ends = []
                    for branch in (node.body, node.orelse):
                        before = len(self.records)
                        ends.append(self.block(branch, dict(scope), module))
                        if ends[-1] == "raise":
                            del self.records[before:]
                    end = ends[0] if all(ends) else None
            elif isinstance(node, ast.For):
                self.expression(node.iter, scope, module)
                items = self.value(node.iter, scope, module)
                for item in items if isinstance(items, list) else [UNKNOWN]:
                    names = node.target.elts if isinstance(node.target, ast.Tuple) else [node.target]
                    values = item if isinstance(node.target, ast.Tuple) and isinstance(item, list) else [item]
                    values = values if len(values) == len(names) else [UNKNOWN] * len(names)
                    scope.update({name.id: v for name, v in zip(names, values) if isinstance(name, ast.Name)})
                    if self.block(node.body, scope, module) == "return":
                        return "return"
            elif isinstance(node, (ast.With, ast.Try, ast.While)):
                for item in getattr(node, "items", []):
                    self.expression(item.context_expr, scope, module)
                end = self.block(node.body, scope, module)
                self.block(getattr(node, "finalbody", []), scope, module)
                end = None if isinstance(node, ast.While) else end
            elif not isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                self.expression(node, scope, module)
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    scope[node.targets[0].id] = self.value(node.value, scope, module)
                end = {ast.Return: "return", ast.Raise: "raise"}.get(type(node))
            if end:
                return end
        return None


def command_records(scenario: ec.Scenario) -> list[tuple[str, object]]:
    """(test, result) of every record the scenario's own command can make."""
    argv = scenario.argv
    if scenario.is_unittest:
        tree = ast.parse((ROOT / "tests/postgres" / argv[argv.index("-p") + 1]).read_text())
        chosen = argv[argv.index("-k") + 1] if "-k" in argv else ""
        return [(node.name, "pass") for case in tree.body if isinstance(case, ast.ClassDef)
                for node in case.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
                and chosen in node.name]
    if "journey" in argv:
        # A journey records its own case, and journey.run takes only the cases in its inventory.
        case = argv[argv.index("--case") + 1]
        source = (ROOT / "tests/postgres/journey.py").read_text()
        assert "scenario = dict(test=self.case, result=status)" in source
        return [(case, "pass")] if case in HarnessPath.inventory()["journey"] else []
    for phase in {"regtest", "purchase"} & set(argv):
        # main() runs this phase itself: every case of its inventory, each with a pass of its own.
        source = (ROOT / f"tests/postgres/{phase}_journey.py").read_text()
        assert "h.results.append(dict(test=w.case, result='pass'))" in source
        return [(f"{phase}_{name}", "pass") for name in HarnessPath.inventory()[f"{phase}_journey"]]
    return HarnessPath(scenario.command).records


def without_a_pass(witnesses, records: list[tuple[str, object]]) -> set[str]:
    """The witnesses that no record can make a pass. A record of a failure, or of an unknown result, makes none."""
    return set(witnesses) - {name for name, result in records if result == "pass"}


class RepoCase(unittest.TestCase):
    """A small repository holding the real documents and catalog, and stubs of the linked evidence."""

    template: Path

    @classmethod
    def setUpClass(cls) -> None:
        holder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(holder.cleanup)
        cls.template = Path(holder.name) / "template"
        for name in (ec.OPEN_ITEMS, ec.LAUNCH_GATE, ec.CONFORMANCE_MAP, ec.SPEC_LOCK, "tools/evidence_scenarios.json"):
            (cls.template / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, cls.template / name)
        # Synthetic runs start with zero whole demonstrations and their own whole claims.
        catalog = cls.template / ec.CATALOG
        data = json.loads(catalog.read_text())
        recorded = {item["id"] for item in data["whole_items"]}
        data["whole_items"] = []
        catalog.write_text(json.dumps(data))
        for link in re.findall(r"\]\(\.\./(evidence/[^)#]+)", (ROOT / ec.CONFORMANCE_MAP).read_text()):
            (cls.template / link).parent.mkdir(parents=True, exist_ok=True)
            tests = {"evidence/w4/final-workflow.json": ["W4-overload-new-and-lost-reply-old-key"],
                     "evidence/w6/final-w6.json": ["w6_episodes", "w6_channels"]}.get(link, [])
            (cls.template / link).write_text(json.dumps({"scenarios": [{"test": t, "result": "pass"} for t in tests]}))
        for name in (ec.OPEN_ITEMS, ec.CONFORMANCE_MAP):
            path = cls.template / name
            path.write_text("".join(
                line.replace("| demonstrated |", "| implemented |")
                if line.startswith("|") and any(cid in line.split("|")[1] for cid in recorded & ADDED_WHOLE) else line
                for line in path.read_text().splitlines(keepends=True)))
        # Nor does a run show part of an added item yet.
        path = cls.template / ec.OPEN_ITEMS
        path.write_text(ec.write_added_shown(path.read_text(), ()))
        universe = ec.load_universe(cls.template)
        required = ec.group({cid: "partial_named" if cid in recorded else state
                             for state, ids in universe.required.items() for cid in ids}, ec.REQUIRED_STATES)
        compiled = {"required_first": required, "added_since_sort": ec.group(universe.added_states, ec.ADDED_STATES)}
        compiled["counts"] = ec.coverage_counts(required, compiled["added_since_sort"])
        texts = {name: (cls.template / name).read_text() for name in (ec.OPEN_ITEMS, ec.LAUNCH_GATE)}
        for name, content in ec.regenerate_docs(texts, universe, compiled).items():
            (cls.template / name).write_text(content)
        git(cls.template, "init", "-q")
        commit(cls.template)

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.outside = Path(holder.name).resolve()
        self.root = self.outside / "repo"
        shutil.copytree(self.template, self.root, symlinks=True)
        self.head = git(self.root, "rev-parse", "HEAD").strip()
        self.catalog = self.root / "tools" / "evidence_scenarios.json"
        self.unchanged = functools.cache(self.loaded)

    # Fixtures

    def scenario(self, name: str) -> dict:
        return next(s for s in json.loads(self.catalog.read_text())["scenarios"] if s["id"] == name)

    def edit_scenario(self, name: str, **changes) -> None:
        data = json.loads(self.catalog.read_text())
        next(s for s in data["scenarios"] if s["id"] == name).update(changes)
        self.catalog.write_text(json.dumps(data))

    def artifact(self, name: str = ISOLATION, **changes) -> dict:
        scenario = self.scenario(name)
        data = {
            "scenario_id": name, "command": scenario["command"], "result": "pass", "exit_status": 0,
            "clean_tree": True, "implementation_commit": self.head, "specification_commit": SPEC,
            "scenarios": [{"test": witness, "result": "pass"} for witness in scenario["witnesses"]],
        }
        scenario = self.loaded(name)
        if scenario.non_passing_records:
            data["non_passing"] = scenario.non_passing_records
        if scenario.children or scenario.record_exits:
            data["scenarios"] = [{"test": test, "result": "pass"}
                                 for test in (*(scenario.children or scenario.witnesses), *scenario.record_exits)]
        data.update(changes)
        if "raw_record" not in changes:
            data["raw_record"] = self.raw_record(name, data)
        return {key: value for key, value in data.items() if value is not ...}

    def raw_record(self, name: str, data: dict, raw=None, **changes) -> dict:
        """The record of a raw run file, which is written here. `raw` replaces the file's text or object."""
        commits = {key: actual if data[key] is ... else data[key] for key, actual in (
            ("implementation_commit", self.head), ("specification_commit", SPEC))}
        text = raw if isinstance(raw, str) else json.dumps(self.raw_run(name, **commits) if raw is None else raw)
        path = self.write(f"{name}.raw.json", text)
        return {
            "kind": self.loaded(name).raw_kind, "path": path, "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "result": "pass", "exit_status": 0, "clean_tree": True, **commits,
            "records": sum(len(v) for v in (data["scenarios"], data.get("non_passing")) if isinstance(v, list)),
            **changes}

    def raw_run(self, name: str, *, record=None, reports=None, **changes) -> dict:
        scenario = self.scenario(name)
        commits = {"implementation_commit": self.head, "specification_commit": SPEC}
        commits.update({key: value for key, value in changes.items() if key in commits and value is not ...})
        if record is None:
            log = self.unittest_log(scenario["witnesses"]).split("\n")
            record = {"stderr": log} if "unittest" in scenario["command"] else self.harness_run(name, **commits)
        if reports is None:
            reports = {REPORT_FILES[name]: self.journey_report(name, **commits)} if name in REPORT_FILES else {}
        return {"schema_version": ec.SCHEMA_VERSION, "kind": ec.RAW_KIND, "scenario_id": name,
                "command": scenario["command"], "exit_status": 0, "clean_tree": True, "source_sha256": "a" * 64,
                "record": record, "reports": reports, **changes, **commits}

    def journey_report(self, name: str, **changes) -> dict:
        """The passing report that the repository holds for a journey, with only its commits replaced."""
        report = json.loads((ROOT / "evidence/m15b" / REPORT_FILES[name]).read_text())
        return {**report, "implementation_commit": self.head, "specification_commit": SPEC, **changes}

    @staticmethod
    def unittest_log(names: list[str], summary: str = "OK") -> str:
        lines = "".join(f"{name} (test_module.Case.{name}) ... ok\n" for name in names)
        return f"{lines}\n{'-' * 70}\nRan {len(names)} tests in 0.100s\n\n{summary}\n"

    def harness_run(self, name: str, *, evidence: str = "<run-dir>/manifest.json", children: dict | None = None,
                    **changes) -> dict:
        """A harness manifest with everything the catalog declares. `children` changes the manifests of those named."""
        scenario = self.scenario(name)
        exits = scenario["expected_nonzero_exits"]
        failures = [failure for failure in scenario["expected_failures"] if "event" in failure]
        errors = {failure["test"]: {"error": failure["error"]}
                  for failure in scenario["expected_failures"] if "test" in failure}

        def manifest(child: str | None, records: list, events: list, **fields) -> dict:
            def mine(rules: list) -> list:
                return [rule for rule in rules if rule.get("child") == child]

            return {
                "result": "pass", "source_dirty": False,
                "specification_commit": SPEC, "implementation_commit": self.head,
                "commands": [{"command": ["postgres", "-D", "<run-dir>/primary"], "exit_status": 0},
                             *({"command": POLL, "exit_status": status} for status in (2, 2, 0)), *(
                    record for r in mine(exits["commands"]) for record in (
                        *[{"command": command_of(r), "exit_status": r["exit_status"]}] * r.get("max_count", 1),
                        *[{"command": command_of(r), "exit_status": 0}] * r.get("until_success", False))), *(
                    {**TIMED_OUT, "command": command_of(r)} for r in mine(exits["timeouts"]))],
                # Rows and replies of the product, quoted by an event, are not verdicts of the harness.
                "events": [{"event": "observed", "outcome": "unresolved", "engine_exit": None, "result": None,
                            "state": {"operation": {"status": "pending", "result": {"machine_id": "x"}}}}, *(
                    {"event": r["event"], **nested(r["field"], r["exit_status"])} for r in mine(exits["events"])), *(
                    {"event": r["event"], **nested(r["field"], r["value"] != "false" and r["value"], r.get("siblings"))}
                    for r in mine(failures)), *events, {"event": "cleanup_complete", "result": "pass"}],
                "scenarios": records, **fields}

        names = scenario["child_scenarios"]
        events = [{"event": ec.CHILD_EVENT, "scenario": child, "exit_status": 0, "manifest": {
            **manifest(child, [{"test": child, "result": "pass"}], [{"event": ec.TRACE_EVENT, "scenario": child}]),
            **(children or {}).get(child, {})}} for child in names]
        if names:
            events.append({"event": ec.INVENTORY_EVENT, "required": names, "observed": names})
        records = [
            *({"test": test, "result": "pass", **errors.get(test, {})} for test in names or scenario["witnesses"]),
            *({"test": c["test"], "result": ec.NEGATIVE, "exit_status": c["exit_status"], "establishes": "x"}
              for c in scenario["expected_negative_controls"]),
            *({"test": test, "result": "pass", "exit_status": status} for test, status in exits["records"].items()),
            *({"test": c["test"], "result": ec.NOT_RUN, "reason": "x"} for c in scenario["allowed_non_target_not_run"])]
        return {**manifest(None, records, events),
                "command": ["nix", "develop", "--command", *scenario["command"].split(), "--evidence", evidence],
                **({"journey": self.harness_journey(scenario["witnesses"][0])}
                   if "--phase journey" in scenario["command"] else {}), **changes}

    @staticmethod
    def harness_journey(name: str, **changes) -> dict:
        journey = ec.HARNESS_JOURNEYS[name]
        return {"case": name, "mode": "passing", "expected_findings": [], "findings": [], "failures": [],
                "declared_steps": [*journey.steps],
                "observed_steps": [[step, edge] for step in journey.steps for edge in ("start", "end")],
                "checks": [{"check": check, "result": "pass", **ec.CLEANUP_FACTS.get(check, {})}
                           for check in journey.checks], "wall_seconds": 1.5, **changes}

    def loaded_report(self, name: str) -> ec.JourneyReport:
        return ec.JOURNEY_REPORTS[self.scenario(name)["command"].split()[-1]]

    def loaded(self, name: str) -> ec.Scenario:
        return ec.load_scenarios(self.catalog, ec.load_universe(self.root), self.root)[name]

    def records_of(self, name: str, raw: dict) -> None:
        """The check of a raw run alone, against the catalog as the test began with it."""
        ec.raw_run_records(raw, self.unchanged(name), "raw run", head=self.head, spec_commit=SPEC)

    def write(self, name: str, data) -> str:
        path = self.root / "evidence" / "runs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return f"evidence/runs/{name}"

    def manifest(self, *entries: dict, **fields) -> Path:
        path = self.outside / "manifest.json"
        path.write_text(json.dumps({"entries": list(entries), **fields}))
        return path

    def entry(self, name: str = ISOLATION, data=None, **fields) -> dict:
        path = self.write(f"{name}.json", self.artifact(name) if data is None else data)
        return {"scenario_id": name, "evidence_path": path, **fields}

    # Actions

    def compile(self, manifest: Path | None = None, **options) -> dict:
        return ec.compile_evidence(repo_root=self.root, manifest_path=manifest, **options)

    def refused(self, code: str, action, *args, **options) -> str:
        with self.assertRaises(ec.CompilerError) as caught:
            action(*args, **options)
        self.assertIn(code, [i["code"] for i in caught.exception.issues], caught.exception.issues)
        return str(caught.exception)

    def compile_raw(self, name: str, raw: dict) -> dict:
        """Compiles the run with `raw` as its raw run file."""
        data = self.artifact(name)
        data["raw_record"] = self.raw_record(name, data, raw)
        return self.compile(self.manifest(self.entry(name, data)))

    def refused_raw(self, code: str, name: str, raw=None, **changes) -> str:
        """The unchanged run compiles. With the raw run file or the record of it changed, it is refused."""
        self.compile(self.manifest(self.entry(name)))
        data = self.artifact(name)
        data["raw_record"] = self.raw_record(name, data, raw, **changes)
        return self.refused(code, self.compile, self.manifest(self.entry(name, data)))

    def refused_artifact(self, code: str, name: str = ISOLATION, **changes) -> str:
        """The unchanged run compiles; with only `changes` it is refused with `code`."""
        self.compile(self.manifest(self.entry(name)))
        return self.refused(code, self.compile, self.manifest(self.entry(name, self.artifact(name, **changes))))

    def cli(self, *args) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = ec.main(["--repo-root", str(self.root), *map(str, args)])
        self.assertNotIn("Traceback", err.getvalue())
        return status, out.getvalue(), err.getvalue()

    # CNF-298 has three map rows: ENG-08 in W3, provider and rail entries in W4, and the W6 write set.
    WHOLE_ARMS = {ISOLATION: ("CNF-298", "ENG-08: External call"),
                  OVERLOAD: ("CNF-298", "actual local provider/rail entries"),
                  EPISODES: ("STO-3/23; OPS-49/50; CNF-298", "ENG-04/06/08 core guards")}

    def check(self, *args) -> tuple[int, str, str]:
        """`check`, tolerating the drift that the real documents, copied here, are known to have."""
        return self.cli("check", "--allow-existing-map-drift", *args)

    def make_whole(self, *names: str, commit_it: bool = True) -> None:
        """Give each map row of CNF-298 an arm in one scenario, and mark the item whole."""
        arms = []
        for name in names or self.WHOLE_ARMS:
            scenario = self.scenario(name)
            witnesses = scenario["witnesses"][:1]
            requirement, arm = self.WHOLE_ARMS[name]
            claim = {"id": "CNF-298", "map_arm": arm, "witnesses": witnesses}
            others = [c for c in scenario["partial_claims"] if c["id"] != "CNF-298"]
            self.edit_scenario(name, partial_claims=[*others, claim], claim_scope="partial")
            arms.append({"requirement": requirement, "map_arm": arm, "scenario": name, "witnesses": witnesses})
        self.edit_catalog(whole_items=[{"id": "CNF-298", "arms": arms}])
        if commit_it:
            self.head = commit(self.root)

    def whole_manifest(self, **fields) -> Path:
        return self.manifest(*(self.entry(name) for name in self.WHOLE_ARMS), **fields)

    def edit_catalog(self, **changes) -> None:
        self.catalog.write_text(json.dumps({**json.loads(self.catalog.read_text()), **changes}))

    def make_added_whole(self) -> None:
        """The map now says CNF-378 is demonstrated and links evidence, and the catalog marks it whole."""
        path = self.root / ec.CONFORMANCE_MAP
        lines = path.read_text().split("\n")
        for number, line in enumerate(lines):
            if line.startswith("|") and "CNF-378" in line.split("|")[1] and line.endswith("| implemented |"):
                cells = line.removesuffix("| implemented |").rstrip("| ")
                lines[number] = f"{cells} [run](../evidence/w3-final-core.json) | demonstrated |"
        path.write_text("\n".join(lines))
        scenario = self.scenario("pay_first_and_spend_ceilings")
        claim = next(c for c in scenario["partial_claims"] if c["id"] == "CNF-378")
        self.edit_catalog(whole_items=[{"id": "CNF-378", "arms": [
            {"requirement": "CNF-378", "map_arm": claim["map_arm"], "scenario": scenario["id"],
             "witnesses": claim["witnesses"]}]}])
        self.head = commit(self.root)


class RealRepository(unittest.TestCase):
    def test_documented_counts(self) -> None:
        compiled = ec.compile_evidence(repo_root=ROOT)
        self.assertEqual(compiled["documented_counts"], {
            "required_first_total": 204, "simulator_provable_required_first": 204, "owner_gated_real_account": 5,
            "owner_gated_overlap_with_required_first": 0, "demonstrated": 148, "partial": 53, "partial_named": 38,
            "partial_cited": 15, "unrecorded": 3, "added_since_sort_total": 16, "added_since_sort_demonstrated": 2,
            "added_since_sort_partial": 9, "added_since_sort_unrecorded": 5,
        })
        self.assertEqual(compiled["counts"], {
            **compiled["documented_counts"], "demonstrated": 0, "partial": 201, "partial_named": 186,
            "added_since_sort_demonstrated": 0, "added_since_sort_partial": 11,
        })
        self.assertEqual(compiled["excluded_multi_account_items"], ["CNF-383", "CNF-384"])

    def test_known_map_drift_is_exactly_what_the_real_map_has(self) -> None:
        universe = ec.load_universe(ROOT)
        self.assertEqual(sorted((f.subject, f.rows) for f in universe.map_drift), sorted(ec.EXISTING_MAP_DRIFT.items()))
        self.assertEqual({f.issue["code"] for f in universe.map_drift}, {"unlinked_demonstrated"})
        # Three W5 rows link their evidence in the sentence under their table.
        for cid, arm in (("CNF-299", "w5_retained_checkouts"), ("CNF-365", "w5_connection_check"),
                         ("CNF-367", "w5_generation_record")):
            row = ec.map_row(cid, arm, universe, "test")
            self.assertEqual((row.status, row.linked, "../evidence/" in row.text), ("demonstrated", True, cid == "CNF-367"))

    def test_cnf_389_is_known_and_claimed_on_its_seven_arms(self) -> None:
        compiled = ec.compile_evidence(repo_root=ROOT)
        self.assertEqual(compiled["map_only_items"]["CNF-389"], "implemented")
        scenarios = ec.load_scenarios(ec.default_scenarios_path(ROOT), ec.load_universe(ROOT), ROOT)
        self.assertEqual(len(scenarios["connection_check_message"].partial["CNF-389"]), 7)

    def test_every_record_is_made_by_the_scenarios_own_command(self) -> None:
        scenarios = ec.load_scenarios(ec.default_scenarios_path(ROOT), ec.load_universe(ROOT), ROOT)
        self.assertEqual(len(scenarios), SCENARIO_COUNT)
        for scenario in scenarios.values():
            with self.subTest(scenario.id):
                records = command_records(scenario)
                self.assertNotIn(UNKNOWN, [name for name, _ in records])
                self.assertEqual(without_a_pass(scenario.witnesses, records), set())
                # What the command records as anything but a pass is what the catalog declares, no more and no less.
                other = {(name, result) for name, result in records if result in (ec.NOT_RUN, ec.NEGATIVE)}
                self.assertEqual(other, {(r["test"], r["result"]) for r in scenario.non_passing_records})
                self.assertEqual(scenario.record_exits.keys() - {name for name, _ in records}, set())

    def test_a_recorded_failure_is_no_witness(self) -> None:
        scenario = ec.load_scenarios(ec.default_scenarios_path(ROOT), ec.load_universe(ROOT), ROOT)[ISOLATION]
        records = command_records(scenario)
        self.assertEqual(without_a_pass(["ENG-08"], records), set())
        for result in ("fail", ec.NOT_RUN, ec.NEGATIVE, UNKNOWN):
            changed = [(name, result if name == "ENG-08" else r) for name, r in records]
            self.assertEqual(without_a_pass(["ENG-08"], changed), {"ENG-08"}, result)
        # The same, from the statement that makes the record.
        for source, missing in (("'fail'", {"DB-01"}), ("status", {"DB-01"}),
                                ("'fail' if bad else 'not run'", {"DB-01"}),
                                ("'pass'", set()), ("'pass' if good else 'fail'", set())):
            path = HarnessPath(scenario.command)
            path.records = []
            path.expression(ast.parse(f"h.results.append(dict(test='DB-01', result={source}))"), {}, "harness")
            self.assertEqual(without_a_pass(["DB-01"], path.records), missing, source)

    def test_declared_children_are_the_harness_inventory(self) -> None:
        scenarios = ec.load_scenarios(ec.default_scenarios_path(ROOT), ec.load_universe(ROOT), ROOT)
        self.assertEqual([s.id for s in scenarios.values() if s.children], [PROMOTION])
        self.assertEqual(list(scenarios[PROMOTION].children), HarnessPath.inventory()["w7"])
        self.assertEqual([(r.child, r.command, r.max_count) for r in scenarios[PROMOTION].timeouts],
                         [(LATE_POLL, "psql", 1)])
        source = (ROOT / "tests/postgres/w7.py").read_text()
        for event in (ec.CHILD_EVENT, ec.INVENTORY_EVENT, ec.TRACE_EVENT):
            self.assertIn(f"'{event}'", source)

    def test_real_evidence_ties_each_whole_item_witness_to_its_own_row(self) -> None:
        universe = ec.load_universe(ROOT)
        rows = {name: ec.map_row("CNF-298", arm, universe, "test") for name, (_, arm) in RepoCase.WHOLE_ARMS.items()}
        witnesses = {ISOLATION: "ENG-08", OVERLOAD: "W4-overload-new-and-lost-reply-old-key", EPISODES: "w6_episodes"}
        for name, row in rows.items():
            self.assertEqual({w for w, test in witnesses.items() if ec.row_names(row, test, ROOT)},
                             # The row of W6 links the core run too, so a witness of another row must stay refused there.
                             {ISOLATION, name} if name == EPISODES else {name})

    def test_a_witness_of_another_command_is_not_found(self) -> None:
        def names(command: str) -> set:
            return {name for name, _ in HarnessPath(f"python3 tests/postgres/harness.py {command} --jobs 1").records}

        external = names("--phase core --case external")
        self.assertIn("ENG-08", external)
        # Each of these is in the same or another harness module, on a path this command does not take.
        for other, command in (("ENG-01", "--phase core --case generation"), ("ENG-02", "--phase core --case stops"),
                               ("DB-01", "--phase commits"), ("DB-05-zero", "--phase checks"),
                               ("w7_grace", "--phase w7"), ("w5_process_death", "--phase w5")):
            self.assertNotIn(other, external)
            self.assertIn(other, names(command))
        self.assertNotIn("DB-01", names("--phase checks"))
        self.assertEqual(names("--phase w7 --case w7_paused"), {"w7_paused"})
        self.assertNotIn("message-ack", names("--phase corrections --case deposit_cut"))
        self.assertNotIn("W4-overload-new-and-lost-reply-old-key", names("--phase workflow --case w4_retention"))

    def test_claims_that_drifted_from_their_commands_are_gone(self) -> None:
        scenarios = ec.load_scenarios(ec.default_scenarios_path(ROOT), ec.load_universe(ROOT), ROOT)
        self.assertNotIn("CNF-56", scenarios["commit_lifecycle"].claims)
        self.assertIn("CNF-56", scenarios["connection_checks"].claims)
        self.assertEqual(scenarios["meter_quarantine_reporting"].claims, ())
        self.assertEqual([s.id for s in scenarios.values() if "CNF-386" in s.claims], [CANARY])
        self.assertEqual(set(scenarios.whole_items),
                         FIRST_BATCH | SECOND_BATCH | THIRD_BATCH | FORWARD_STRESS | PERIODIC_METERING | FOURTH_BATCH |
                         RATE_WINDOW | CREDENTIAL_BOUNDARY | COVER_AND_OFFERS | REGTEST_DEPOSITS |
                         PRICE_AND_CHECK_AGES | FIFTH_BATCH | SIXTH_BATCH)
        self.assertEqual({s.lifecycle_class for s in scenarios.values()}, set(ec.APPROVED_LIFECYCLE_CLASSES))


class ClaimBinding(RepoCase):
    def test_recorded_run_supports_its_partial_claims(self) -> None:
        compiled = self.compile(self.manifest(self.entry()))
        self.assertEqual(compiled["evidence_by_item"], {"CNF-298": [f"evidence/runs/{ISOLATION}.json"]})
        self.assertEqual(compiled["counts"], compiled["documented_counts"])

    def test_partial_scenario_cannot_be_promoted_to_whole(self) -> None:
        self.refused("scope_mismatch", self.compile, self.manifest(self.entry(claim_scope="whole")))

    def test_canary_run_cannot_claim_another_item(self) -> None:
        self.compile(self.manifest(self.entry(CANARY, claims=["CNF-386"])))
        self.refused("claim_not_in_catalog", self.compile, self.manifest(self.entry(CANARY, claims=["CNF-381"])))

    def test_canary_run_cannot_stand_in_for_another_scenario(self) -> None:
        canary = self.artifact(CANARY)
        self.refused("witness_mismatch", self.compile, self.manifest(self.entry(ISOLATION, canary)))
        # Relabelled with the other scenario's id and command, it still lacks the witnesses.
        relabelled = self.artifact(ISOLATION, scenarios=canary["scenarios"])
        self.assertIn("ENG-08", self.refused(
            "witness_mismatch", self.compile, self.manifest(self.entry(ISOLATION, relabelled))))

    def test_command_must_be_the_catalog_command(self) -> None:
        self.refused_artifact("witness_mismatch", command="python3 tests/postgres/harness.py --phase w1 --jobs 1")

    def test_scenario_must_be_named_and_known(self) -> None:
        entry = self.entry()
        self.refused("unknown_scenario", self.compile, self.manifest({**entry, "scenario_id": "unlisted"}))
        del entry["scenario_id"]
        self.refused("invalid_schema", self.compile, self.manifest(entry))

    def test_owner_gated_items_are_never_claimable(self) -> None:
        for cid in ec.OWNER_GATED_REAL_ACCOUNT_ITEMS:
            self.refused("owner_gated_item", self.compile, self.manifest(self.entry(claims=[cid])))
            claim = {"id": cid, "map_arm": "ENG-08", "witnesses": ["ENG-08"]}
            self.edit_scenario(ISOLATION, partial_claims=[claim])
            self.refused("owner_gated_item", self.compile)
            self.edit_scenario(ISOLATION, partial_claims=[])
            self.edit_scenario(ISOLATION, claim_scope="none")
            self.edit_catalog(whole_items=[{"id": cid, "arms": [
                {"requirement": cid, "map_arm": "ENG-08", "scenario": ISOLATION, "witnesses": ["ENG-08"]}]}])
            self.refused("owner_gated_item", self.compile)
            shutil.copy(self.template / ec.CATALOG, self.catalog)

    def test_one_arm_of_a_multi_row_item_stays_partial(self) -> None:
        rows = ec.load_universe(self.root).rows_for("CNF-298")
        self.assertEqual((len(rows), {row.status for row in rows}), (3, {"demonstrated"}))
        before = self.compile()["counts"]
        compiled = self.compile(self.manifest(self.entry()))
        self.assertIn("CNF-298", compiled["required_first"]["partial_named"])
        self.assertEqual((compiled["required_first"]["demonstrated"], compiled["whole_items_shown"]), ([], []))
        self.assertEqual(compiled["counts"], before)
        # The catalog cannot mark the item whole on one row or on two, or on one row named three times.
        for names in ((ISOLATION,), (ISOLATION, OVERLOAD)):
            self.make_whole(*names)
            self.assertIn(f"cover {len(names)} of its 3 map rows", self.refused("map_mismatch", self.compile))
        arm = {"requirement": "CNF-298", "map_arm": "ENG-08: External call", "scenario": ISOLATION,
               "witnesses": ["ENG-08"]}
        self.edit_catalog(whole_items=[{"id": "CNF-298", "arms": [arm] * 3}])
        self.assertIn("two arms name line", self.refused("duplicate_claim", self.compile))
        # Text that fits every row names none of them.
        self.edit_catalog(whole_items=[{"id": "CNF-298", "arms": [{**arm, "map_arm": "CNF-298"}]}])
        self.refused("map_mismatch", self.compile)

    def test_one_scenario_and_witness_cannot_cover_three_map_rows(self) -> None:
        """One passing arm, given to all three rows of CNF-298 in a committed catalog, once made the item whole."""
        original = self.catalog.read_text()
        arms = [{"requirement": requirement, "map_arm": arm, "scenario": ISOLATION, "witnesses": ["ENG-08"]}
                for requirement, arm in self.WHOLE_ARMS.values()]
        self.edit_catalog(whole_items=[{"id": "CNF-298", "arms": arms}])
        self.head = commit(self.root)
        manifest = self.manifest({"scenario_id": ISOLATION, "evidence_path": self.write("x.json", {})})
        self.assertIn("claims it on line 55", self.refused("invalid_claim", self.compile, manifest))
        for mode in ("check", "compile", "regenerate"):
            status, out, err = self.cli(mode, "--manifest", manifest)
            self.assertEqual((status, out, "error[invalid_claim]" in err), (1, "", True), err)
        # Nor may another scenario whose command makes the same witness, though it claims the second row.
        self.catalog.write_text(original)
        self.make_whole(commit_it=False)
        whole = json.loads(self.catalog.read_text())["whole_items"][0]["arms"]
        overload = self.scenario(OVERLOAD)
        self.edit_scenario(OVERLOAD, witnesses=["ENG-08", *overload["witnesses"]], partial_claims=[
            {**c, "witnesses": ["ENG-08"]} if c["id"] == "CNF-298" else c for c in overload["partial_claims"]])
        self.edit_catalog(whole_items=[
            {"id": "CNF-298", "arms": [whole[0], {**whole[1], "witnesses": ["ENG-08"]}, whole[2]]}])
        self.assertIn("'ENG-08' serves lines 55 and 220", self.refused("duplicate_claim", self.compile))
        # A witness that neither the row nor its evidence names does not match the row, even used once.
        self.edit_catalog(whole_items=[{"id": "CNF-298", "arms": [{**whole[1], "witnesses": ["ENG-08"]}]}])
        self.assertIn("names 'ENG-08'", self.refused("map_mismatch", self.compile))

    def test_a_whole_item_arm_must_match_its_row_and_its_scenarios_claim(self) -> None:
        self.make_whole(commit_it=False)
        self.compile()
        arms = json.loads(self.catalog.read_text())["whole_items"][0]["arms"]
        for code, change in (("map_mismatch", {"requirement": "CNF-299"}),
                             ("map_mismatch", {"requirement": "STO-3/23; OPS-49/50; CNF-298"}),
                             ("invalid_claim", {"scenario": OVERLOAD}), ("invalid_claim", {"scenario": CHECKS}),
                             ("invalid_claim", {"witnesses": ["DB-05"]}), ("invalid_schema", {"witnesses": []})):
            with self.subTest(change):
                self.edit_catalog(whole_items=[{"id": "CNF-298", "arms": [{**arms[0], **change}, *arms[1:]]}])
                self.refused(code, self.compile)

    def test_a_whole_item_needs_a_passing_run_of_every_arm(self) -> None:
        self.make_whole()
        entries = {name: self.entry(name) for name in self.WHOLE_ARMS}
        for left_out in entries:
            compiled = self.compile(self.manifest(*(e for name, e in entries.items() if name != left_out)))
            self.assertEqual((compiled["counts"]["demonstrated"], compiled["whole_items_shown"]), (0, []))
            # An entry that narrows its claims leaves its arm out too.
            narrowed = [{**e, "claims": []} if name == left_out else e for name, e in entries.items()]
            self.assertEqual(self.compile(self.manifest(*narrowed))["counts"]["demonstrated"], 0)
        compiled = self.compile(self.manifest(*entries.values()))
        self.assertEqual(compiled["required_first"]["demonstrated"], ["CNF-298"])
        self.write(f"{OVERLOAD}.json", self.artifact(OVERLOAD, scenarios=[
            {"test": self.scenario(OVERLOAD)["witnesses"][0], "result": "fail"}]))
        self.refused("failed_verdict", self.compile, self.manifest(*entries.values()))

    def test_a_whole_item_needs_demonstrated_and_linked_rows(self) -> None:
        self.make_whole()
        path = self.root / ec.CONFORMANCE_MAP
        text = path.read_text()
        row = next(line for line in text.split("\n") if line.startswith("| CNF-298 "))
        for changed in (row.removesuffix("demonstrated |") + "partial |",
                        re.sub(r"\]\(\.\./evidence/[^)]*\)", "]", row)):
            self.assertNotEqual(changed, row)
            path.write_text(text.replace(row, changed))
            self.assertIn("not demonstrated with linked evidence", self.refused("map_mismatch", self.compile))

    def test_catalog_claims_must_match_the_map(self) -> None:
        claim = self.scenario(ISOLATION)["partial_claims"][0]
        for code, change in (("map_mismatch", {"map_arm": "DB-05"}), ("map_mismatch", {"map_arm": "CNF-298"}),
                             ("excluded_item", {"id": "CNF-383"}),
                             ("unknown_claim", {"id": "CNF-9999"}), ("invalid_claim", {"witnesses": ["DB-05"]})):
            self.edit_scenario(ISOLATION, partial_claims=[{**claim, **change}])
            self.refused(code, self.compile)

    def test_default_evidence_must_itself_validate(self) -> None:
        self.edit_scenario(ISOLATION, default_evidence=self.write("default.json", self.artifact()))
        self.compile()
        self.write("default.json", self.artifact(result="fail"))
        self.refused("failed_verdict", self.compile)


class RunValidation(RepoCase):
    def test_json_root_must_be_an_object(self) -> None:
        for text in ("null", "[]", '"pass"', "1", "true", "NaN", "{"):
            code = "invalid_json" if text in ("NaN", "{") else "invalid_schema"
            manifest = self.manifest(self.entry(ISOLATION, text))
            self.refused(code, self.compile, manifest)
            for mode in ("compile", "check", "report"):
                status, _, err = self.cli(mode, "--manifest", manifest)
                self.assertEqual((status, f"error[{code}]" in err), (1, True), (mode, text))
            manifest.write_text(text)
            self.refused(code, self.compile, manifest)

    def test_leading_pass_does_not_hide_a_contradiction(self) -> None:
        for change in ({"coverage_result": "fail"}, {"verdict": "inconclusive"}, {"outcome": "error"},
                       {"passed": False}, {"status": "skipped"}, {"failures": 1}, {"result": ["pass", "fail"]},
                       {"verdict": {"status": "fail"}}, {"outcome": {"status": "pass"}}, {"verdict": ["pass"]},
                       {"verdict": True}, {"verdict": 1}, {"verdict": None}, {"status": {"state": "fail"}},
                       {"coverage-result": "fail"}, {"phase_result": "fail"}, {"note": "skipped"},
                       *({"nested": [[{"deep": bad}]]} for bad in CONTRADICTIONS)):
            with self.subTest(change):
                self.refused_artifact("failed_verdict", **change)

    def test_verdict_words(self) -> None:
        for text in ("failed", "Fail", "FAILURE", "fail or not run", "not run", "not_run", "not-run", "NotRun",
        "errored",
                     "2 errors", "test_error", "skipped", "partly skipped", "inconclusive", "crashed", "timed out",
                     "timeout", "aborted", "never ran", ec.NEGATIVE, "<redacted>", False):
            self.assertTrue(ec.says_failure(text), text)
        for text in ("success", "succeeded", "done", "pending", "cancelled", "", None, True, 1):
            self.assertFalse(ec.is_pass(text), text)
        for text in ("pass", "passed", "succeeded", "unresolved", "pending", "cancelled", "terror", "running",
        "", 0, None,
                     True):
            self.assertFalse(ec.says_failure(text), text)

    def test_nested_failure_is_refused(self) -> None:
        passed = {"phase": "core", "result": "pass"}
        for change in ({"phases": [passed, {"phase": "w6", "result": "not run"}]},
                       {"events": [{"event": "cleanup", "result": "fail"}]},
                       {"children": [{"manifest": {"tests": {"test_one": "skipped"}}}]},
                       {"events": [{"event": "x", "detail": [[{"verdict": {"status": "fail"}}]]}]},
                       {"checks": ["first", "fail"]}, {"checks": [["fail"]]}, {"checks": [True, False]},
                       {"tests": {"test_one": {"verdict": {"status": "fail"}}}}, {"tests": {"test_one": 0}},
                       {"checks": {"first": "pass", "second": False}}):
            with self.subTest(change):
                self.refused_artifact("failed_verdict", **change)

    def test_failing_witness_is_refused(self) -> None:
        self.refused_artifact("failed_verdict", scenarios=[{"test": "ENG-08", "result": "fail"}])
        self.refused_artifact("witness_mismatch", scenarios=[{"test": "ENG-01", "result": "pass"}])
        self.refused_artifact("witness_mismatch", CHECKS, scenarios=self.artifact(CHECKS)["scenarios"][1:])

    def test_exit_status_must_be_zero_everywhere(self) -> None:
        for change in ({"exit_status": 1}, {"exit_status": None}, {"exit_status": False}, {"exit_status": ...},
                       {"phases": [{"result": "pass", "exit_status": 2}]}, {"commands": [{"returncode": -9}]},
                       {"child_exit_code": 1}, {"exit_statuses": [0, 1]}, {"exit_status": {"code": 0}}):
            with self.subTest(change):
                self.refused_artifact("nonzero_exit", **change)

    def test_cleanliness_must_be_stated_and_clean(self) -> None:
        self.refused_artifact("missing_cleanliness", clean_tree=...)
        for change in ({"clean_tree": False}, {"clean_tree": "yes"}, {"source_dirty": True}, {"git_clean": False},
                       {"untracked": ["notes.txt"]}, {"build": {"dirty": True}}):
            with self.subTest(change):
                self.refused_artifact("dirty_tree", **change)


    def test_only_declared_records_may_be_other_than_a_pass(self) -> None:
        self.compile(self.manifest(self.entry(COMMITS)))
        declared = self.loaded(COMMITS).non_passing_records
        self.assertEqual([(r["test"], r["result"]) for r in declared], [
            ("retention-defect-control", ec.NEGATIVE), ("warning-defect-control", ec.NEGATIVE), ("DB-10", ec.NOT_RUN)])
        failed = [{**declared[0], "result": "fail"}, *declared[1:]]
        for records in (..., [], declared[:2], [*declared, {"test": "DB-11", "result": ec.NOT_RUN}], failed,
                        [{**declared[0], "exit_status": 1}, *declared[1:]]):
            self.refused_artifact("undeclared_record", COMMITS, non_passing=records)
        self.refused_artifact("undeclared_record", ISOLATION, non_passing=[declared[2]])
        # Declared or not, such a record is refused among the passing tests.
        self.refused_artifact("failed_verdict", COMMITS, scenarios=[
            *self.artifact(COMMITS)["scenarios"], {"test": "DB-10", "result": ec.NOT_RUN}])

    def test_a_witness_cannot_be_declared_as_not_run(self) -> None:
        for change in ({"allowed_non_target_not_run": [{"test": "DB-01", "reason": "x"}]},
                       {"expected_negative_controls": [{"test": "DB-01", "exit_status": 42}]}):
            self.edit_scenario(COMMITS, **change)
            self.refused("invalid_claim", self.compile)
            shutil.copy(self.template / ec.CATALOG, self.catalog)
        exits = {"commands": [], "events": [], "timeouts": [], "records": {}}
        for change in ({"allowed_non_target_not_run": [{"test": "DB-10", "reason": ""}]},
                       {"expected_negative_controls": [{"test": "x", "exit_status": 0}]},
                       *({"expected_nonzero_exits": {**exits, **change}} for change in (
                           *({"commands": [{"command": "psql", "arguments": "-c x", "exit_status": 2, **bad}]}
                             for bad in ({"exit_status": 0}, {"exit_status": "killed"}, {"command": ""},
                                         {"arguments": None}, {"arguments": "'x"}, {"max_count": 0},
                                         {"max_count": True}, {"max_count": "2"}, {"until_success": 1},
                                         {"child": "w7_lossy"}, {"note": "x"})),
                           {"commands": [{"command": "psql", "exit_status": 2}]}, {"commands": ["psql"]},
                           {"commands": [{"command": "psql", "arguments": "", "exit_status": 2, "max_count": n}
                                         for n in (1, 2)]},
                           {"events": [{"event": "x", "exit_status": 2}]}, {"timeouts": [{"child": "w7_lossy"}]},
                           {"timeouts": [{"child": "w7_lossy", "command": "psql", "arguments": ""}]},
                           {"timeouts": [{"command": "psql", "arguments": "", "exit_status": 2}]},
                           {"records": {"DB-01": 1}})),
                       {"expected_failures": [{"event": "x", "value": "failed"}]}, {"expected_failures": None},
                       # An error is declared for one witness, once, as a whole text, and excuses no other field.
                       *({"expected_failures": failures} for failures in (
                           [{"test": "DB-01"}], [{"test": "DB-01", "error": ""}], [{"test": "DB-01", "error": True}],
                           [{"test": "unknown", "error": "x"}], [{"test": ["DB-01"], "error": "x"}],
                           [{"test": "bounded-process-stop", "error": "x"}],
                           [{"test": "DB-01", "error": "x"}, {"test": "DB-01", "error": "y"}],
                           [{"test": "DB-01", "field": "result", "value": "fail"}],
                           [{"test": "DB-01", "error": "x", "child": "w7_lossy"}],
                           [{"test": "DB-01", "error": "x", "event": "x"}],
                           [{"test": "DB-01", "error": "x", "siblings": {"command": "read"}}],
                           # What an allowance binds beside its field are facts, at least one.
                           *([{"event": "x", "field": "result.ok", "value": "false", "siblings": siblings}]
                             for siblings in ({}, None, [], ["error"], "error", {"error": ""}, {"error": None},
                                              {"error": False}, {"error": ["x"]}, {"": "x"}, {"error": {}},
                                              {"error": {"kind": ""}}, {"command": "read", "error": None})),
                           # The field itself is no fact beside it.
                           *([{"event": "x", "field": field, "value": value, "siblings": siblings}]
                             for field, value, siblings in (
                                 ("snapshot.operation.status", "failed", {"status": "failed"}),
                                 ("snapshot.operation.status", "failed", {"kind": "create", "Status": "failed"}),
                                 ("result.ok", "false", {"ok": "false"}), ("result.ok", "false", {"ok": False}),
                                 ("result.ok", "false", {"error": "x", "ok": 0}),
                                 ("replies[].ok[]", "false", {"ok": "x"}))),
                           # Neither a refused reply nor a failed state may be declared without them.
                           *([{"event": "x", "field": field, "value": value}] for field, value in (
                               ("message.ok", "false"), ("ok", "false"), ("replies[].Ok", "false"), ("ok[]", "false"),
                               ("check_passed", "false"), ("success", "false"), ("status", "failed"),
                               ("returned_outcome", "failed"))),
                           [{"event": "x", "field": "result.ok", "value": "false", "siblings": {"error": "x"}}] * 2,
                           [{"event": "x", "field": "outcome", "value": "false"}] * 2,
                           [{"event": "x", "field": "outcome", "value": "false"},
                            {"event": "x", "field": "outcome", "value": "false", "siblings": {"error": "x"}}]))):
            self.edit_scenario(COMMITS, **change)
            self.refused("invalid_schema", self.compile)
            shutil.copy(self.template / ec.CATALOG, self.catalog)
        self.edit_scenario(CANARY, allowed_non_target_not_run=[{"test": "x", "reason": "x"}])
        self.refused("invalid_schema", self.compile)

    def test_underlying_run_record_is_required(self) -> None:
        self.refused_artifact("missing_raw_record", raw_record=...)
        self.refused_artifact("missing_raw_record", raw_record=None)
        data = self.artifact()
        for change in ({"kind": "unittest log"}, {"sha256": "0" * 63}, {"result": "fail"}, {"exit_status": None},
                       {"clean_tree": False}, {"implementation_commit": OTHER}, {"specification_commit": OTHER},
                       {"records": 3}, {"path": f"evidence/runs/{ISOLATION}.json"}):
            with self.subTest(change):
                self.refused_artifact("invalid_raw_record", raw_record=self.raw_record(ISOLATION, data, **change))
        self.refused_artifact("invalid_schema", raw_record={"kind": "harness manifest"})
        # The run record of one scenario cannot serve another.
        shared = {**data["raw_record"], "records": len(self.scenario(CHECKS)["witnesses"])}
        self.refused("raw_record_mismatch", self.compile, self.manifest(
            self.entry(CHECKS, self.artifact(CHECKS, raw_record=shared))))

    def test_a_fabricated_summary_without_its_run_file_is_refused(self) -> None:
        for name in (COMMITS, CANARY):
            data = self.artifact(name)
            record, manifest = data["raw_record"], self.manifest(self.entry(name, data))
            self.assertTrue(self.compile(manifest)["evidence_by_item"])
            run = self.root / record["path"]
            text = run.read_text()
            for code, change, content in (
                    ("missing_file", {"sha256": "0" * 64}, None), ("missing_file", {}, None),
                    ("digest_mismatch", {"sha256": "0" * 64}, text), ("digest_mismatch", {"sha256": "f" * 64}, text),
                    ("digest_mismatch", {}, text + " "),
                    ("missing_file", {"path": "evidence/runs/absent.raw.json"}, text),
                    ("private_path", {"path": str(run)}, text),
                    ("private_path", {"path": "evidence/../../x.json"}, text),
                    ("invalid_path", {"path": ec.SPEC_LOCK}, text), ("invalid_path", {"path": None}, text)):
                with self.subTest(name, change=change, content=content and len(content)):
                    run.unlink(missing_ok=True)
                    if content is not None:
                        run.write_text(content)
                    self.entry(name, {**data, "raw_record": {**record, **change}})
                    self.refused(code, self.compile, manifest)
                    self.assertEqual(self.cli("check", "--allow-existing-map-drift", "--manifest", manifest)[0], 1)
            # A link out of the repository is no file in it, whatever it holds.
            outside = self.outside / "run.json"
            outside.write_text(text)
            run.unlink()
            run.symlink_to(outside)
            self.entry(name, data)
            self.refused("private_path", self.compile, manifest)
            run.unlink()

    def test_the_raw_run_file_is_itself_validated(self) -> None:
        good, log = self.raw_run(ISOLATION), self.unittest_log(self.scenario(CANARY)["witnesses"])
        run, witness = good["record"], {"test": "ENG-08", "result": "pass"}
        for code, raw in (
                ("invalid_json", "{"), ("invalid_schema", "[]"), ("duplicate_json_key", '{"kind": 1, "kind": 1}'),
                ("invalid_schema", {}), ("invalid_schema", {**good, "note": "x"}),
                ("raw_record_mismatch", {**good, "scenario_id": CHECKS}),
                ("raw_record_mismatch", {**good, "command": "x"}),
                ("raw_record_mismatch", {**good, "implementation_commit": OTHER}),
                ("raw_record_mismatch", {**good, "clean_tree": False}),
                ("raw_record_mismatch", {**good, "exit_status": 1}),
                ("raw_record_mismatch", {**good, "exit_status": False}),
                ("invalid_raw_record", {**good, "source_sha256": None}),
                ("private_path", {**good, "record": {**run, "note": "/srv/foo"}}),
                ("failed_verdict", {**good, "record": {**run, "verdict": "fail"}}),
                ("commit_mismatch", {**good, "record": {**run, "implementation_commit": OTHER}}),
                ("spec_mismatch", {**good, "record": {**run, "specification_commit": OTHER}}),
                ("dirty_tree", {**good, "record": {**run, "source_dirty": True}}),
                ("witness_mismatch", {**good, "record": {**run, "command": ["true"]}}),
                ("raw_record_mismatch", {**good, "record": {**run, "scenarios": [{**witness, "test": "ENG-01"}]}}),
                ("raw_record_mismatch", {**good, "record": {**run, "scenarios": [witness, witness]}}),
                ("scenario_failed", {**good, "record": {**run, "scenarios": [{**witness, "result": "fail"}]}}),
                # A report that this command does not write.
                ("invalid_schema", {**good, "reports": {REPORT_FILES[CANARY]: self.journey_report(CANARY)}}),
                ("invalid_schema", {**good, "reports": {"other.json": {"result": "pass"}}})):
            with self.subTest(code, raw=str(raw)[-80:]):
                self.refused_raw(code, ISOLATION, raw)
        good = self.raw_run(CANARY)
        for code, record in (("scenario_failed", {"stderr": log.replace("\nOK", "\nFAILED (failures=1)").split("\n")}),
                             ("invalid_schema", {"stderr": log}), ("invalid_schema", {}),
                             ("witness_mismatch", {"stderr": self.unittest_log(["test_clean_path"]).split("\n")}),
                             ("raw_record_mismatch", {"stderr": self.unittest_log(
                                 [*self.scenario(CANARY)["witnesses"], "test_other"]).split("\n")})):
            self.refused_raw(code, CANARY, {**good, "record": record})

    def test_the_committed_journey_reports_pass(self) -> None:
        states = set()
        for name, file in REPORT_FILES.items():
            path = f"evidence/m15b/{file}"
            shutil.copy(ROOT / path, self.outside / file)
            report = json.loads((self.outside / file).read_text())
            journey = self.loaded(name).report
            # As committed, for the commits it names itself, and as this run's.
            self.assertEqual(ec.report_issues(
                report, journey, report["implementation_commit"], report["specification_commit"], file), [])
            self.assertEqual(ec.scan_private(report, file), [])
            self.assertEqual(ec.redact_private(report), report)
            states |= {entry["operation_status"] for entry in report["paths"].values()}
            self.assertTrue(self.compile(self.manifest(self.entry(name)))["evidence_by_item"])
            # What the report must hold is what the journey's own source lists.
            source = ast.parse((ROOT / "tests/postgres" / f"{self.scenario(name)['command'].split()[-1]}").read_text())
            lists = {node.targets[0].id: ast.literal_eval(node.value) for node in source.body
                     if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                     and node.targets[0].id in ("PATHS", "CASES")}
            self.assertEqual((lists["PATHS"], lists.get("CASES", ())), (tuple(journey.paths), journey.cases))
        # The product's operation fails on purpose in some passing paths.
        self.assertEqual(states, {"succeeded", "failed"})

    def test_a_journey_needs_its_own_whole_report(self) -> None:
        for name, file in REPORT_FILES.items():
            for reports in ({}, {file: None}, {file: {}}, {file: []}, {file: "pass"}):
                with self.subTest(name, reports=reports):
                    self.refused_raw("missing_report", name, self.raw_run(name, reports=reports))
            report = self.journey_report(name)
            path = next(iter(report["paths"]))
            others = {key: value for key, value in report["paths"].items() if key != path}
            entry = report["paths"][path]
            for code, change in (
                    ("commit_mismatch", {"implementation_commit": OTHER}),
                    ("spec_mismatch", {"specification_commit": OTHER}), ("dirty_tree", {"clean_tree": False}),
                    ("dirty_tree", {"clean_tree": None}), ("scenario_failed", {"result": "fail"}),
                    ("scenario_failed", {"result": None}), ("incomplete_report", {"item": "CNF-1"}),
                    ("incomplete_report", {"live": True}), ("incomplete_report", {"paths": {}}),
                    ("incomplete_report", {"paths": others}), ("incomplete_report", {"paths": [*report["paths"]]}),
                    ("incomplete_report", {"paths": {**report["paths"], "other": entry}}),
                    ("incomplete_report", {"cases": {"other": "pass"}}),
                    *(("incomplete_report", {"paths": {**others, path: {k: v for k, v in entry.items() if k != field}}})
                      for field in entry),
                    *(("incomplete_report", {"paths": {**others, path: value}}) for value in (
                        {}, "pass", {"operation_status": "failed"}, {"outcome": "pass"})),
                    *(("failed_verdict", {"paths": {**others, path: {**entry, **value}}}) for value in (
                        {"operation_status": "running"}, {"operation_status": None}, {"operation_status": "error"}))):
                with self.subTest(name, change=change):
                    self.refused(code, self.records_of, name, self.raw_run(name, reports={file: {**report, **change}}))
            self.records_of(name, self.raw_run(name))
        # The drill's own listings must end empty: its cleanup is part of each path.
        report = self.journey_report(CANARY)
        for left in ({"machines": [{"id": 1}], "keys": []}, {"machines": [], "keys": [1]}, {}, None):
            paths = {**report["paths"], "clean": {**report["paths"]["clean"], "listings": left}}
            self.refused("incomplete_report", self.records_of, CANARY,
                         self.raw_run(CANARY, reports={REPORT_FILES[CANARY]: {**report, "paths": paths}}))

    def test_every_field_of_a_path_holds_what_the_journey_writes(self) -> None:
        def places(value, at=()):
            """Every place in a path: each field, and each key and item inside it."""
            if at:
                yield at
            for key in value if isinstance(value, dict) else range(len(value)) if isinstance(value, list) else ():
                yield from places(value[key], (*at, key))

        def codes(name, report):
            return {i["code"] for i in ec.report_issues(report, self.loaded_report(name), self.head, SPEC, "x")}

        absent = object()
        for name in REPORT_FILES:
            whole = self.journey_report(name)
            self.assertEqual(codes(name, whole), set())
            for path, entry in whole["paths"].items():
                for *inside, last in places(entry):
                    for value in (absent, None, {}, [], "", "x", 7, True, [None], {"x": None}):
                        report = copy.deepcopy(whole)
                        holder = functools.reduce(lambda held, key: held[key], inside, report["paths"][path])
                        old = holder[last]
                        if value is absent:
                            del holder[last]
                        elif (type(value), value) == (type(old), old) or (
                                # Either answer is what the journey may write here.
                                type(value), last) == (bool, "coverage_complete"):
                            continue
                        else:
                            holder[last] = value
                        with self.subTest(name, path=path, at=(*inside, last), value=value):
                            self.assertIn("incomplete_report", codes(name, report))
        # A balance is whole or refused, and one that is whole passes.
        month = {"billing_period": "2027-01", "amount_minor": 0}
        balance = {"currency": "BTC", "balance_minor": 0, "accrual_minor": 0, "accrued_months": [month]}
        for ok, currencies in ((True, [balance]), (True, [{**balance, "accrued_months": []}]), (False, [None]),
                               (False, [balance, {}]), (False, [{**balance, "accrued_months": [{}]}]),
                               *((False, [{**balance, key: None}]) for key in balance)):
            report = copy.deepcopy(self.journey_report(CANARY))
            report["paths"]["clean"]["billing"]["currencies"] = currencies
            with self.subTest(currencies=currencies):
                self.assertEqual(codes(CANARY, report), set() if ok else {"incomplete_report"})
        # Through the whole validator: the billing read of one path, then of all five.
        for value in (None, {}, [], "x"):
            for paths in (["clean"], [*self.loaded_report(CANARY).paths]):
                report = copy.deepcopy(self.journey_report(CANARY))
                for path in paths:
                    report["paths"][path]["billing"] = value
                with self.subTest(billing=value, paths=paths):
                    self.refused_raw("incomplete_report", CANARY, self.raw_run(
                        CANARY, reports={REPORT_FILES[CANARY]: report}))

    def test_the_amounts_of_a_path_are_those_the_journey_asserts(self) -> None:
        """Whole numbers in every place, which only the journey's own arithmetic can refuse."""
        def check(name: str, ok: bool, change) -> None:
            report = self.journey_report(name)
            change(report["paths"])
            found = ec.report_issues(report, self.loaded_report(name), self.head, SPEC, "x")
            self.assertEqual({i["code"] for i in found}, set() if ok else {"incomplete_report"})

        fields = ("balance_minor", "accrual_minor")
        # An unpaid order costs nothing. Every other path reads as the uninterrupted run does.
        for path in self.loaded_report(RESTART).paths:
            for changed in (fields[:1], fields[1:], fields):
                for amount in (1, -1, ec.INVOICE_MSAT):
                    with self.subTest(RESTART, path=path, changed=changed, amount=amount):
                        check(RESTART, False, lambda paths: paths[path].update(dict.fromkeys(changed, amount)))
        # The journey compares the paid paths with each other, not with zero; the unpaid one it holds to zero.
        paid = [path for path in self.loaded_report(RESTART).paths if path != "after_order"]
        for ok, alike in ((True, paid), (False, [*paid, "after_order"])):
            with self.subTest(RESTART, alike=alike):
                check(RESTART, ok, lambda paths: [
                    paths[path].update(balance_minor=5, accrual_minor=5) for path in alike])

        def btc(balance: int = 0, accrual: int = 0, *months: int, currency: str = "BTC") -> dict:
            return {"currency": currency, "balance_minor": balance, "accrual_minor": accrual, "accrued_months": [
                {"billing_period": f"2027-0{n}", "amount_minor": amount} for n, amount in enumerate(months, 1)]}

        # Each path's costs less its payments are zero, so its BTC balance, accrual and months are too.
        for path in self.loaded_report(CANARY).paths:
            for ok, currencies in (
                    (True, []), (True, [btc()]), (True, [btc(0, 0, 0)]), (True, [btc(0, 0, 4, -4)]),
                    (True, [btc(), btc(7, 7, 7, currency="EUR")]),  # the drill asserts nothing of another currency
                    (False, [btc(7)]), (False, [btc(-7)]), (False, [btc(0, 7, 7)]), (False, [btc(7, 7, 7)]),
                    (False, [btc(ec.INVOICE_MSAT, ec.INVOICE_MSAT, ec.INVOICE_MSAT)]), (False, [btc(0, 0, 7)]),
                    (False, [btc(7, 7, 7), btc()]), (False, [btc(currency="EUR"), btc(7)])):
                with self.subTest(CANARY, path=path, currencies=currencies):
                    check(CANARY, ok, lambda paths: paths[path]["billing"].update(currencies=currencies))
            # The drill's own record is the other side of that sum.
            for side in ("costs_minor", "payments_minor"):
                for amounts in ([1], [ec.INVOICE_MSAT] * 2, [ec.INVOICE_MSAT - 1]):
                    with self.subTest(CANARY, path=path, side=side, amounts=amounts):
                        check(CANARY, False, lambda paths: paths[path]["drill_record"].update({side: amounts}))
        # The rule itself, where a cost is not paid: both amounts are then what is owed.
        for ok, currencies in ((True, [btc(3, 3, 1, 2)]), (False, []), (False, [btc()]), (False, [btc(3)]),
                               (False, [btc(0, 3, 3)]), (False, [btc(3, 3)])):
            entry = {"drill_record": {"costs_minor": [10], "payments_minor": [7]},
                     "billing": {"currencies": currencies}}
            with self.subTest(owed=3, currencies=currencies):
                self.assertEqual(ec.drill_misbilled({"x": entry}), [] if ok else ["x"])
        # Through the whole validator, one break of each rule.
        for name, path, change in (
                (RESTART, "after_order", {"balance_minor": 7}), (RESTART, "after_order", {"accrual_minor": 7}),
                (RESTART, "mid_sweep", {"balance_minor": 7}), (RESTART, "uninterrupted", {"accrual_minor": 7}),
                *((CANARY, path, {"billing": {**self.journey_report(CANARY)["paths"][path]["billing"],
                                              "currencies": [btc(7)]}}) for path in ("clean", "kill_after_order"))):
            report = self.journey_report(name)
            report["paths"][path].update(change)
            with self.subTest("whole validator", path=path, change=change):
                self.refused_raw("incomplete_report", name, self.raw_run(name, reports={REPORT_FILES[name]: report}))

    def test_every_case_and_path_needs_a_verdict_of_its_own(self) -> None:
        for name, file in REPORT_FILES.items():
            report = self.journey_report(name)
            for key in ("paths", "cases"):
                for entry in report.get(key, ()):
                    for value in ({}, [], None, "", True, {"note": "x"}, {"outcome": None}, {"outcome": {}}):
                        with self.subTest(name, entry=entry, value=value):
                            changed = {**report, key: {**report[key], entry: value}}
                            self.assertIn("incomplete_report", {i["code"] for i in ec.report_issues(
                                changed, self.loaded_report(name), self.head, SPEC, file)})
        # Through the whole validator: one restart case with an empty object for its verdict.
        report = self.journey_report(RESTART)
        cases = {**report["cases"], "late_attach": {}}
        self.refused_raw("incomplete_report", RESTART, self.raw_run(
            RESTART, reports={REPORT_FILES[RESTART]: {**report, "cases": cases}}))
        for empty in ({}, []):
            self.assertTrue(ec.verdict_issues({"cases": {"x": empty}}, "x"))
            self.assertTrue(ec.verdict_issues({"tests": ["a", empty]}, "x"))

    def test_the_declared_journeys_are_the_harness_inventory(self) -> None:
        """The steps and checks of each case are those of the harness's own source."""
        steps = HarnessPath.inventory()["steps"]
        self.assertEqual({case: [*journey.steps] for case, journey in ec.HARNESS_JOURNEYS.items()},
                         {case: [*names, "cleanup"] for case, names in steps.items()})
        made: dict[str, list[str]] = {}
        folder = ROOT / "tests/postgres"
        for file, owner in (("journey.py", "Journey"), ("multi_provider.py", "SelectionCases")):
            body = next(node for node in ast.parse((folder / file).read_text()).body
                        if isinstance(node, ast.ClassDef) and node.name == owner).body
            for method in body:
                made.setdefault(getattr(method, "name", ""), []).extend(
                    call.args[0].value for call in ast.walk(method)
                    if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "check"
                    and call.args and isinstance(call.args[0], ast.Constant))
        for case, journey in ec.HARNESS_JOURNEYS.items():
            own = [name for step in journey.steps for name in made[step]]
            self.assertTrue(own)
            self.assertLessEqual(set(own), set(journey.checks), case)
            self.assertEqual(journey.checks[-4:], ("cleanup", "step_inventory", "invocation_cleanup", "source_digest"))
        literal = {name for names in made.values() for name in names}
        self.assertLessEqual(literal, {name for j in ec.HARNESS_JOURNEYS.values() for name in j.checks})
        # The names that the selection cases give their checks, and those of the final checks, are written out too.
        source = (folder / "multi_provider.py").read_text() + (folder / "journey.py").read_text()
        prefixes = ("bound_", "lost-", "reject-then-", "fresh-", "disabled-")
        for name in set(ec.HARNESS_JOURNEYS["journey_multi_provider"].checks) - literal:
            prefix = next((p for p in prefixes if name.startswith(p)), name)
            self.assertIn(f"'{prefix}", source, name)
        for command in ("journey_other", "journey_smokes"):
            self.edit_scenario(MULTI_PROVIDER, command=f"python3 tests/postgres/harness.py --phase journey --case "
                                                       f"{command} --jobs 1")
            self.refused("invalid_command", self.loaded, MULTI_PROVIDER)

    def test_a_truncated_harness_journey_is_refused(self) -> None:
        for case, journey in ec.HARNESS_JOURNEYS.items():
            whole = self.harness_journey(case)

            def codes(**changes) -> set[str]:
                return {i["code"] for i in ec.harness_journey_issues({"journey": {**whole, **changes}}, case, "x")}

            def steps_of(names: list[str]) -> dict:
                return {"declared_steps": names,
                        "observed_steps": [[name, edge] for name in names for edge in ("start", "end")]}

            self.assertEqual(codes(), set())
            boot, *_ = journey.steps
            # The report agrees with itself, but holds only the first step and one check.
            self.assertEqual(codes(**steps_of([boot]), checks=whole["checks"][:1]), {"incomplete_report"})
            for index in range(len(journey.steps)):
                names = [name for number, name in enumerate(journey.steps) if number != index]
                self.assertEqual(codes(**steps_of(names)), {"incomplete_report"}, journey.steps[index])
            for index, name in enumerate(journey.checks):
                fewer = [check for number, check in enumerate(whole["checks"]) if number != index]
                self.assertEqual(codes(checks=fewer), {"incomplete_report"}, name)
                empty = [{} if number == index else check for number, check in enumerate(whole["checks"])]
                self.assertIn("failed_verdict", codes(checks=empty), name)
            for name, facts in ec.CLEANUP_FACTS.items():
                for key, value in facts.items():
                    for left in ({}, {key: False if value is True else ["x"]}):
                        checks = [{k: v for k, v in check.items() if k != key} | left if check["check"] == name
                                  else check for check in whole["checks"]]
                        self.assertEqual(codes(checks=checks), {"incomplete_report"}, (name, key, left))
        # Through the whole validator.
        raw = self.raw_run(MULTI_PROVIDER)
        raw["record"]["journey"] = {
            **raw["record"]["journey"], "declared_steps": ["boot_multi_provider"],
            "observed_steps": [["boot_multi_provider", "start"], ["boot_multi_provider", "end"]],
            "checks": [{"check": "build_source", "result": "pass"}]}
        self.refused_raw("incomplete_report", MULTI_PROVIDER, raw)

    def test_a_harness_journey_needs_its_own_report(self) -> None:
        self.records_of(MULTI_PROVIDER, self.raw_run(MULTI_PROVIDER))
        case = self.scenario(MULTI_PROVIDER)["witnesses"][0]
        for code, journey in (
                ("missing_report", None), ("missing_report", {}), ("missing_report", []),
                *((code, self.harness_journey(case, **change)) for code, change in (
                    ("incomplete_report", {"case": "journey_full"}), ("incomplete_report", {"mode": "failing"}),
                    ("incomplete_report", {"declared_steps": []}), ("incomplete_report", {"observed_steps": []}),
                    ("incomplete_report", {"findings": ["money"]}), ("failed_verdict", {"checks": []}),
                    ("failed_verdict", {"checks": [{"check": "money", "result": "pending"}]}),
                    ("failed_verdict", {"checks": [{"check": "money"}]})))):
            with self.subTest(journey=journey):
                raw = self.raw_run(MULTI_PROVIDER)
                raw["record"]["journey"] = journey
                self.refused(code, self.records_of, MULTI_PROVIDER, raw)

    def test_only_a_known_passing_word_is_a_pass_in_a_journey_report(self) -> None:
        """Under a top-level pass, any other word for a path or a case is refused, listed here or not."""
        for name, file in REPORT_FILES.items():
            report, journey = self.journey_report(name), self.loaded_report(name)
            path = next(iter(report["paths"]))
            for word in ("pending", "cancelled", "canceled", "aborted", "running", "unknown", "timeout", "skipped",
                         "failed", "fail or not run", "succeeded", "done", "", ec.NEGATIVE):
                changes = [{"paths": {**report["paths"], path: {**report["paths"][path], key: word}}}
                           for key in ("outcome", "verdict", "result", "status")]
                if "cases" in report:
                    changes.append({"cases": {**report["cases"], next(iter(report["cases"])): word}})
                for change in changes:
                    with self.subTest(name, word=word):
                        self.assertIn("failed_verdict", {i["code"] for i in ec.report_issues(
                            {**report, **change}, journey, self.head, SPEC, file)})
            for word in ("pending", "cancelled"):
                change = {"paths": {**report["paths"], path: {**report["paths"][path], "outcome": word}}}
                self.refused_raw("failed_verdict", name, self.raw_run(name, reports={file: {**report, **change}}))
        # The same words for a path inside a harness manifest.
        for word in ("pending", "cancelled"):
            for paths in ({"x": word}, {"x": {"outcome": word}}, [{"outcome": word}]):
                raw = self.raw_run(ISOLATION)
                raw["record"]["paths"] = paths
                self.refused_raw("failed_verdict", ISOLATION, raw)

    def test_each_test_needs_its_own_ok(self) -> None:
        names = self.scenario(CANARY)["witnesses"]
        good = self.unittest_log(names)
        first = f"{names[0]} (test_module.Case.{names[0]})"
        self.assertEqual([r["test"] for r in ec.unittest_records(good)], names)
        # A docstring, and what a test writes itself, stand between a name and its verdict.
        for text in (f"{first}\nWhat it shows. ... ok\n", f"{first} ... a warning\nok\n", f"{first} ... \nnote\nok\n"):
            self.assertEqual(len(ec.unittest_records(good.replace(f"{first} ... ok\n", text))), len(names), text)
        for verdict in ("FAIL", "ERROR", "skipped 'no server'", "skipped", "expected failure", "unexpected success",
                        "", "okay", "not ok", "ok\nFAIL", "FAIL\nok", "ok\nok", "a note\nskipped 'x'",
                        "ok\nsetUpClass (test_module.Other) ... skipped 'x'",
                        "ok\n  test_x (test_module.Case.test_x) (path='a') ... FAIL"):
            for name in (names[0], names[-1]):
                line = f"{name} (test_module.Case.{name}) ... "
                log = good.replace(line + "ok\n", line + verdict + "\n")
                self.assertNotEqual(log, good)
                with self.subTest(verdict, name=name):
                    self.refused("scenario_failed", ec.unittest_records, log)
        self.refused("scenario_failed", ec.unittest_records, "setUpModule (test_module) ... ERROR\n" + good)
        for summary in ("OK (skipped=1)", "OK (expected failures=1)", "FAILED (failures=1)", "NO TESTS RAN"):
            self.refused("scenario_failed", ec.unittest_records, self.unittest_log(names, summary))
        self.refused("scenario_failed", ec.unittest_records, good.replace("Ran 5", "Ran 6"))
        self.refused("scenario_failed", ec.unittest_records, good.replace(f"{first} ... ok\n", f"{first} ... ok\n" * 2)
                     .replace("Ran 5", "Ran 6"))
        # Every expected test must be there, whatever the count says.
        self.assertEqual(len(ec.unittest_records(good, names)), len(names))
        self.refused("witness_mismatch", ec.unittest_records, good, [*names, "test_other"])
        self.refused("witness_mismatch", ec.unittest_records, self.unittest_log(names[1:]), names)

    def test_the_whole_unittest_log_is_read(self) -> None:
        """A failure or a skip is refused wherever it stands: before the rule, below it or after the summary."""
        names = self.scenario(CANARY)["witnesses"]
        good, rule = self.unittest_log(names), "-" * 70 + "\n"
        self.assertEqual(good.count(rule), 1)
        other = "test_other (test_module.Case.test_other)"
        for line in (f"{other} ... FAIL", f"{other} ... ERROR", f"{other} ... skipped 'no server'",
                     f"{other} ... skipped", f"{other} ... expected failure", f"{other} ... unexpected success",
                     f"{other} ... ok", f"FAIL: {other}", f"ERROR: {other}", f"  {other} (path='a') ... FAIL",
                     "FAIL", "ERROR", "skipped 'no server'", "expected failure", "FAILED (failures=1)",
                     "OK (skipped=1)", "OK (expected failures=1)", "=" * 70, rule.strip()):
            for place, log in (("above", good.replace(rule, f"{line}\n{rule}")),
                               ("below", good.replace(rule, f"{rule}{line}\n")),
                               ("between two rules", good.replace(rule, f"{rule}{line}\n{rule}")),
                               ("after", f"{good}{line}\n")):
                with self.subTest(line, place=place):
                    self.assertNotEqual(log, good)
                    self.refused("scenario_failed", ec.unittest_records, log)
        # Through the whole validator, between the first rule and a summary that still says OK.
        for line in (f"{other} ... FAIL", f"FAIL: {other}", f"{other} ... skipped 'no server'"):
            log = good.replace(rule, f"{rule}{line}\n{rule}")
            self.refused_raw("scenario_failed", CANARY, self.raw_run(CANARY, record={"stderr": log.split("\n")}))
        first = f"{names[0]} (test_module.Case.{names[0]})"
        for verdict in ("FAIL", "skipped 'no server'"):
            log = good.replace(f"{first} ... ok", f"{first} ... {verdict}")
            self.refused_raw("scenario_failed", CANARY, self.raw_run(CANARY, record={"stderr": log.split("\n")}))



class Provenance(RepoCase):
    def test_specification_must_be_the_locked_commit(self) -> None:
        self.refused_artifact("spec_mismatch", specification_commit=OTHER)
        self.refused_artifact("missing_spec_commit", specification_commit=...)
        self.refused_artifact("commit_conflict", child={"spec_commit": OTHER})
        self.refused("spec_mismatch", self.compile, self.manifest(self.entry(), specification_commit=OTHER))

    def test_all_implementation_commits_must_agree(self) -> None:
        for change in ({"git_sha": OTHER}, {"commit": OTHER}, {"child": {"final_commit": OTHER}},
                       {"implementation_base": OTHER}):
            with self.subTest(change):
                self.refused_artifact("commit_conflict", **change)
        self.refused_artifact("invalid_commit", commit="abc")
        self.refused_artifact("missing_commit", implementation_commit=...)

    def test_run_must_have_tested_head_by_default(self) -> None:
        manifest = self.manifest(self.entry())
        self.assertEqual(self.compile(manifest)["expected_commit"], self.head)
        tested, self.head = self.head, commit(self.root)
        self.refused("commit_mismatch", self.compile, manifest)
        self.compile(manifest, expected_commit=tested)

    def test_expected_commit_must_exist(self) -> None:
        manifest = self.manifest(self.entry(ISOLATION, self.artifact(implementation_commit=OTHER)))
        self.assertIn("not a commit", self.refused("unknown_commit", self.compile, manifest, expected_commit=OTHER))
        self.refused("unknown_commit", self.compile, expected_commit=OTHER)
        blob = git(self.root, "rev-parse", f"HEAD:{ec.SPEC_LOCK}").strip()
        git(self.root, "tag", "-a", "-m", "fixture", "fixture")
        for name in (blob, git(self.root, "rev-parse", "fixture").strip()):
            self.refused("unknown_commit", self.compile, expected_commit=name)
        self.refused("invalid_commit", self.compile, expected_commit="HEAD")
        status, _, err = self.cli("check", "--allow-existing-map-drift", "--expected-commit", OTHER)
        self.assertEqual((status, "error[unknown_commit]" in err), (1, True))

    def test_specification_is_read_at_the_tested_commit(self) -> None:
        lock = self.root / ec.SPEC_LOCK
        current = lock.read_text()
        lock.write_text(current.replace(SPEC, OTHER))
        self.head = commit(self.root)
        manifest = self.manifest(self.entry())
        # The work tree names the current specification; the commit the run tested names another.
        lock.write_text(current)
        self.assertIn("locks another specification", self.refused("spec_mismatch", self.compile, manifest))
        lock.unlink()
        self.head = commit(self.root)
        lock.write_text(current)
        self.refused("missing_file", self.compile, self.manifest(self.entry()))

    def test_catalog_is_compared_with_the_tested_commit(self) -> None:
        manifest = self.manifest(self.entry())
        self.compile(manifest)
        self.edit_scenario(ISOLATION, title="another title")
        self.assertIn(ISOLATION, self.refused("catalog_drift", self.compile, manifest))
        shutil.copy(self.template / ec.CATALOG, self.catalog)
        self.edit_scenario(CHECKS, title="another title")
        self.compile(manifest)
        # Marking an item whole after the runs does not promote it.
        self.make_whole()
        manifest = self.whole_manifest()
        self.assertEqual(self.compile(manifest)["whole_items_shown"], ["CNF-298"])
        whole = json.loads(self.catalog.read_text())["whole_items"]
        self.edit_catalog(whole_items=[])
        self.head = commit(self.root)
        self.edit_catalog(whole_items=whole)
        self.assertIn("CNF-298", self.refused("catalog_drift", self.compile, self.whole_manifest()))

    def test_no_git_history_means_no_default_commit(self) -> None:
        manifest = self.manifest(self.entry())
        shutil.rmtree(self.root / ".git")
        self.refused("git_unavailable", self.compile, manifest)

    def test_declared_commit_cannot_conflict_with_the_expected_one(self) -> None:
        for fields in ({"expected_commit": OTHER}, {"target_commit": OTHER}):
            manifest = self.manifest(self.entry(), **fields)
            self.refused("commit_conflict", self.compile, manifest)
            self.refused("commit_conflict", self.compile, manifest, expected_commit=self.head)
        self.refused("commit_conflict", self.compile, self.manifest(self.entry(expected_commit=OTHER)))
        other = commit(self.root)
        status, _, err = self.cli("check", "--manifest", self.manifest(self.entry(), expected_commit=self.head),
                                  "--expected-commit", other)
        self.assertEqual((status, "error[commit_conflict]" in err), (1, True))

    def test_historical_runs_are_listed_and_support_nothing(self) -> None:
        old = self.artifact(implementation_commit=OTHER, specification_commit="2" * 40, clean_tree=...)
        manifest = self.manifest(self.entry(ISOLATION, old))
        self.refused("invalid_arguments", self.compile, manifest, allow_historical=True)
        compiled = self.compile(manifest, allow_historical=True, expected_commit=OTHER)
        self.assertTrue(compiled["compiled_evidence"][0]["historical"])
        self.assertEqual((compiled["evidence_by_item"], compiled["counts"]["demonstrated"]), ({}, 0))
        for change in ({"result": "fail"}, {"source_dirty": True}):
            self.write(f"{ISOLATION}.json", {**old, **change})
            with self.assertRaises(ec.CompilerError):
                self.compile(manifest, allow_historical=True, expected_commit=OTHER)


class StrictInput(RepoCase):
    def test_duplicate_object_keys_are_refused_in_every_input(self) -> None:
        text = json.dumps(self.artifact())
        self.refused("duplicate_json_key", self.compile,
                     self.manifest(self.entry(ISOLATION, '{"result": "fail", ' + text[1:])))
        manifest = self.manifest(self.entry())
        manifest.write_text('{"entries": [], ' + manifest.read_text()[1:])
        self.refused("duplicate_json_key", self.compile, manifest)
        self.catalog.write_text('{"scenarios": [], ' + self.catalog.read_text().lstrip()[1:])
        self.refused("duplicate_json_key", self.compile)

    def test_one_run_cannot_be_counted_twice(self) -> None:
        entry = self.entry()
        path = self.root / entry["evidence_path"]
        (path.parent / "link.json").symlink_to(path.name)
        shutil.copy(path, path.parent / "copy.json")
        for alias in ("evidence/runs/./" + path.name, "evidence//runs/" + path.name, "evidence/runs/link.json",
                      "evidence/runs/copy.json"):
            # A second scenario id leaves only the file itself to give the reuse away.
            other = {"scenario_id": CHECKS, "evidence_path": alias}
            self.assertNotEqual(alias, entry["evidence_path"])
            self.assertIn("repeats the evidence", self.refused("duplicate_entry", self.compile,
                                                               self.manifest(entry, other)))
        self.assertIn("repeats the scenario", self.refused(
            "duplicate_entry", self.compile, self.manifest(entry, {**entry, "evidence_path": self.write(
                "second.json", self.artifact(note="another run"))})))
        self.refused("duplicate_claim", self.compile, self.manifest(self.entry(claims=["CNF-298", "CNF-298"])))

    def test_evidence_path_stays_in_the_repository(self) -> None:
        entry = self.entry()
        (self.outside / "outside.json").write_text(json.dumps(self.artifact()))
        (self.root / "evidence/runs/escape.json").symlink_to(self.outside / "outside.json")
        for path in ("evidence/runs/escape.json", "evidence/../evidence/runs/x.json", "/opt/example-host/x.json",
                     "~/x.json", "C:\\x.json"):
            self.refused("private_path", self.compile, self.manifest({**entry, "evidence_path": path}))
        self.refused("invalid_path", self.compile, self.manifest({**entry, "evidence_path": ec.OPEN_ITEMS}))

    def test_private_data_is_refused_in_keys_and_values(self) -> None:
        for text in ("/opt/example-host/work", "/srv/foo", "/mnt/bar", "/etc/passwd", "/opt/x", "/run/x", "/data/x",
                     "/workspace/build/out", "/harness", "see /home", "root:/srv/foo", "a (/data/x)", "[/srv/foo]",
                     "/v1/../srv", "/v1/unlisted/x", "/v2/machines", "/search/srv/foo", "/orders/1", "\\/srv/foo",
                     "http://127.0.0.1:25500/srv/foo", "~/notes", "x:~/notes", "~example/notes",
                     "PATH=/data1/bin/x", "-I/opt/example-host/include", "file:///etc/x", "file://host/x",
                     "C:\\work\\x", "D:/work", "\\\\share\\x", "../other/x", "$HOME/x", "%2Fsrv%2Fx", "%252Fsrv%252Fx",
                     "100.64.0.7", "10.0.0.7", "10.0.0.0/8", "172.16.0.7", "192.168.0.7", "169.254.0.7", "203.0.113.42",
                     "198.51.100.7", "10.20.30.40", "100.64.0.1", "see 10.20.30.40.",
                     "010.0.0.7", "fe80::1", "fe80::1%eth0", "[fd00::1]:22", "fc00::7", "2001:db8::1",
                     "::ffff:10.0.0.7",
                     "node.example.test", "node.local", "db.internal", "nas.lan:22", "http://build-host/x",
                     "https://host.invalid/x", "ssh://node", "someone@build-host", "someone@node.example.test",
                     ">/etc/passwd", "stderr>/home/x", "2>/var/log/x", "x </etc/passwd", "a=/etc/passwd",
                     "a:/etc/passwd",
                     "a,/etc/passwd", "a;/etc/passwd", "(/etc/passwd", "[/etc/passwd", "{/etc/passwd", '"/etc/passwd',
                     "'/etc/passwd", "{}/etc/passwd", "<x>/etc/passwd", "<run-dir>/../x", "%3E%2Fetc%2Fpasswd",
                     "http://myhost:8080/control", "https://myhost", "postgres://db/x", "postgresql://db:5432/x",
                     "ssh://box/path", "tcp://box:22", "_http://box/x", "http://127.0.0.1@box/x",
                     "http://example.invalid.test/x",
                     "https://srv.example/x", "http://box.example.invalid/x", "postgres:///x",
                     "host=workstation.test", "host=box", "PGHOST=box", "hostname: box", "--host box", "host = 'box'",
                     "workstation.test", "ran on ci-7.build.test today", "box.test:5432", "relay/box.corp.test",
                     ".ssh/config", "-----BEGIN PRIVATE KEY-----", "https://u:p@srv.example"):
            with self.subTest(text):
                for data in ({"note": text}, {"nested": [{text: 1}]}, {"nested": [[f"see {text}"]]}):
                    found = ec.scan_private(data, "artifact")
                    self.assertEqual({i["code"] for i in found}, {"private_path"})
                    self.assertNotIn(text, found[0]["detail"])
        for text in ("/srv/foo", "100.64.0.7", "node.example.test"):
            self.refused_artifact("private_path", note=text)
            self.assertNotIn(text, self.refused_artifact("private_path", nested=[{text: 1}]))
        self.refused_artifact("private_path", db_password="hunter2")
        self.refused_artifact("private_path", server={"hostname": "box"})

    def test_a_host_name_is_refused_in_any_case_and_with_any_ending(self) -> None:
        # Every name is made up and ends in a reserved or private name, so none can be a real host's.
        hosts = ["BOX.CORP.TEST", "Box.Corp.Test", "HOST.INVALID", "Host.Example", "box.TEST",
                 # What starts like a table or a field of the harness is a host all the same.
                 "fixture.test", "provisiond.test", "provisiond.invalid", "fixture.example", "message.test",
                 "provisiond.operations.test", "state.operation.status.test", "my_box.test",
                 # Labels in other scripts, composed or not, with an ASCII form or another script's dots.
                 "b\u00fcro.example.test", "bu\u0308ro.example.test", "B\u00dcRO.EXAMPLE.TEST", "b\u00fcro.test",
                 "\u4f8b\u3048.test", "\u043f\u0440\u0438\u043c\u0435\u0440.example.test", "box.\u30c6\u30b9\u30c8",
                 "b\u00fcro\u3002example\u3002test", "\uff42\uff4f\uff58.example.test", "xn--bro-hoa.example.test",
                 "box.xn--zckzah", "b\u00fcro.\u30c6\u30b9\u30c8",
                 # No reserved ending gives these away: they are only not on the list of code names.
                 "fixture.nosuchtable", "provisiond.nosuchtable"]
        for ending in ("invalid", "test", "example", "internal", "local", "lan", "home.arpa"):
            hosts += [f"db.prod.{ending}", f"srv.host.{ending}", f"DB.PROD.{ending.upper()}", f"HOST.{ending.upper()}",
                      f"fixture.{ending}", f"b\u00fcro.{ending}"]
        for host in hosts:
            for text in (host, f"cannot reach {host} today", f"lost {host}:5432", f"({host})", f"see {host}.",
                         f"{host}/x", f"https://{host}/x", f"host={host}", f"someone@{host}"):
                with self.subTest(text):
                    self.assertTrue(ec.private_reason(text))
        for text in ("BOX.CORP.TEST", "stopped on SRV.PROD.LOCAL", "fixture.test", "b\u00fcro.example.test",
                     "b%C3%BCro.example.test"):
            self.refused_artifact("private_path", note=text)
            raw = self.raw_run(ISOLATION)
            raw["record"]["events"].append({"event": "x", "diagnostic": f"lost {text}"})
            self.refused_raw("private_path", ISOLATION, raw)
        for text in ("manifest.json", "flake.nix", "Cargo.lock", "AGENTS.md", "docs/README.md", "src/bin/engine.rs",
                     "tests/postgres/w7.py", "tools/check.sh", ".github/workflows/ci.yml", "evidence/runs/x.raw.json",
                     "provisiond.operations", "views.detail.status", "message.ok", "LOCALHOST:5432",
                     "someone@example.invalid", "b\u00fcro/x.json", "\u00a7 4.2 \u2013 caf\u00e9"):
            self.assertIsNone(ec.private_reason(text), text)
        # A file's ending makes a name a file only in small letters, after one stem, and for source below a directory.
        for name, suffix, below, file in (
                ("x.json", "json", False, True), ("x.old.json", "json", False, False), ("X.JSON", "JSON", False, False),
                ("w7.py", "py", True, True), ("w7.py", "py", False, False), ("w7.old.py", "py", True, False)):
            self.assertIs(ec.is_file_name(name, suffix, below), file, (name, below))

    def test_each_exempt_code_name_is_a_real_one(self) -> None:
        """The names excused from the host rule are whole, and each is in the evidence, the catalog or the harness."""
        places = [*(ROOT / "evidence").rglob("*.json"), ROOT / ec.CATALOG, ROOT / "tests/postgres/harness.py"]
        text = "\n".join(path.read_text() for path in places)
        for name in ec.CODE_NAMES:
            self.assertTrue(name in text, name)
            self.assertIsNone(ec.private_reason(name))
            for host in (f"{name}.test", f"box.{name}", name.upper(), f"{name.split('.')[0]}.test"):
                self.assertTrue(ec.private_reason(host), host)

    def test_redaction_removes_whatever_the_scan_refuses(self) -> None:
        data = {"command": ["psql", "-h", "127.0.0.1"], "log": ["stderr>/home/x", "pass"], "/srv/a": 1, "/srv/b": 2,
                "host": "box", "db_password": "hunter2", "nested": [{"url": "http://box/x", "n": None}]}
        redacted = ec.redact_private(data)
        self.assertEqual(ec.scan_private(redacted, "x"), [])
        self.assertEqual(redacted, {
            "command": ["psql", "-h", "127.0.0.1"], "log": ["<redacted>", "pass"], "<redacted> 3": 1, "<redacted> 4": 2,
            "host": "<redacted>", "db_password": "<redacted>", "nested": [{"url": "<redacted>", "n": None}]})

    def test_private_data_is_refused_in_the_manifest_and_the_catalog(self) -> None:
        self.refused("private_path", self.compile, self.manifest(self.entry(), **{"/opt/example-host/out": 1}))
        self.refused("private_path", self.compile, self.manifest(self.entry(), kind="/opt/example-host/out"))
        self.edit_scenario(ISOLATION, title="reads /opt/example-host/out")
        self.refused("private_path", self.compile)

    def test_routes_loopback_and_relative_names_are_public(self) -> None:
        self.compile(self.manifest(self.entry(ISOLATION, self.artifact(notes=[
            "GET /v1/machines/7 and /control, /search, /health, /metrics",
            "/v1/provider-accounts/sim-a/billing?limit=1",
            "/v1/machines/{id}/actions/delete", "/keys/list", "127.0.0.1:25500", "http://127.0.0.1:25500/v1/balance",
            "http://localhost/control", "[::1]:25500", "https://example.invalid/docs/x.md", "someone@example.invalid",
            "host=127.0.0.1 port=25500", "http://[::1]:25500/control", "<repo>/tools/x.py", "evidence/w5/final-w5.json",
            f"example/project@{OTHER}", "<run-dir>/node/log", "tests/postgres/w7.py", "recovery::close at 12:30:45",
            "CNF-84/85/281 and/or 3/4, about ~5 s"]))))

    def test_routes_named_by_committed_evidence_are_public(self) -> None:
        routes = set()
        pattern = re.compile(r'(?<=[" ])/v1/[a-z-]+(?:/[\w-]+)*(?=[" ?])')
        for name in ("evidence/w4/final-workflow.json", "evidence/w6/final-w6.json"):
            routes |= set(pattern.findall((ROOT / name).read_text()))
        self.assertGreater(len(routes), 10)
        self.assertEqual({route for route in routes if ec.private_reason(route)}, set())


class Accounting(RepoCase):
    def test_every_source_document_is_required(self) -> None:
        for name in (ec.OPEN_ITEMS, ec.LAUNCH_GATE, ec.CONFORMANCE_MAP, ec.SPEC_LOCK):
            text = (self.root / name).read_text()
            (self.root / name).unlink()
            self.assertIn(name, self.refused("missing_file", self.compile))
            (self.root / name).write_text("{}" if name == ec.SPEC_LOCK else "# Empty\n")
            self.refused("invalid_schema" if name == ec.SPEC_LOCK else "parse_error", self.compile)
            (self.root / name).write_text(text)
        self.compile()

    def test_count_drift_between_documents_is_reported(self) -> None:
        named = len(ec.load_universe(self.root).required["partial_named"])
        for name, old, new in (
                (ec.LAUNCH_GATE, "204 of the 204 required first", "203 of the 204 required first"),
                (ec.LAUNCH_GATE, "16 of the 16 added since", "15 of the 16 added since"),
                (ec.LAUNCH_GATE, "No item is demonstrated as a whole.", "1 item is demonstrated as a whole."),
                (ec.OPEN_ITEMS, f"a recorded run shows some of it | {named} |",
                 f"a recorded run shows some of it | {named - 1} |"),
                (ec.OPEN_ITEMS, "the map says that of\nnone.", "the map says that of\n2."),
                (ec.OPEN_ITEMS, "## The 204 required first", "## The 205 required first"),
                (ec.OPEN_ITEMS, "CNF-152, CNF-171, CNF-344.", "CNF-152, CNF-171.")):
            with self.subTest(new):
                text = (self.root / name).read_text()
                edit(self.root / name, old, new)
                status, _, err = self.check()
                self.assertEqual((status, "error[count_mismatch]" in err), (1, True), err)
                (self.root / name).write_text(text)

    def test_the_waiting_and_split_items_agree_with_the_lists_and_the_counts(self) -> None:
        universe = ec.load_universe(ROOT)
        self.assertEqual((len(universe.waiting), len(universe.split)), (9, 20))
        self.assertLessEqual(set(universe.split), universe.required_ids)
        open_items = self.root / ec.OPEN_ITEMS
        text = open_items.read_text()
        row = {cid: next(line for line in text.split("\n") if line.startswith(f"| [{cid}](")) + "\n"
               for cid in ("CNF-65", "CNF-16")}
        for old, new, code in (
                (row["CNF-65"], "", "count_mismatch"),
                (row["CNF-16"], "", "count_mismatch"),
                ("That leaves 204 to be", "That leaves 213 to be", "count_mismatch"),
                ("\n49 that may wait", "\n40 that may wait", "count_mismatch"),
                # A waiting item cannot also be required, and a split one must be.
                ("CNF-152, CNF-171, CNF-344.", "CNF-152, CNF-65, CNF-344.", "duplicate_cnf"),
                ("CNF-16, CNF-18,", "CNF-9999, CNF-18,", "status_drift"),
                (row["CNF-16"], row["CNF-16"].replace("CNF-16]", "CNF-65]"), "duplicate_cnf"),
                (row["CNF-16"], row["CNF-16"].replace("The rescue password", ""), "parse_error")):
            with self.subTest(new=new, code=code):
                edit(open_items, old, new)
                self.refused(code, self.compile)
                open_items.write_text(text)

    def test_status_drift_from_the_map_is_reported(self) -> None:
        open_items = self.root / ec.OPEN_ITEMS
        text = open_items.read_text()
        # CNF-29 is promoted to named and CNF-55 is demoted to cited-only in this fixture.
        edit(open_items, "CNF-55, CNF-56,", "CNF-29, CNF-56,")
        edit(open_items, "\nCNF-29, CNF-63,", "\nCNF-55, CNF-63,")
        self.assertIn("CNF-29:", self.refused("status_drift", self.compile))
        open_items.write_text(text)
        edit(open_items, "\nCNF-29, CNF-63,", "\nCNF-56, CNF-63,")
        self.refused("duplicate_cnf", self.compile)
        open_items.write_text(text)
        # The state in the map is the map's: a run cannot change it.
        for old, new, cid in (("own order | implemented |", "own order | partial |", "CNF-385"),
                              ("own order | implemented |", "own order | demonstrated |", "CNF-385"),
                              ("five paths | partial |", "five paths | demonstrated |", "CNF-386"),
                              ("paid and delivered | partial |", "paid and delivered | demonstrated |", "CNF-375")):
            edit(open_items, old, new)
            self.assertIn(f"{cid}: ", self.refused("status_drift", self.compile))
            open_items.write_text(text)
        # What a run shows of an added item is listed apart, for a built item only. CNF-376 is unbuilt in this fixture.
        edit(open_items, "creates nothing else | partial |", "creates nothing else | not implemented |")
        edit(self.root / ec.CONFORMANCE_MAP, "[real provider](../evidence/real-provider-purchase.md) | partial |\n\n",
             "[real provider](../evidence/real-provider-purchase.md) | not implemented |\n\n")
        catalog = json.loads(self.catalog.read_text())
        for scenario in catalog["scenarios"]:
            scenario["partial_claims"] = [c for c in scenario["partial_claims"] if c["id"] != "CNF-376"]
        self.catalog.write_text(json.dumps(catalog))
        text = open_items.read_text()
        for cid, code in (("CNF-385", None), ("CNF-376", "status_drift"), ("CNF-1", "parse_error"),
                          ("CNF-385, CNF-385", "parse_error")):
            open_items.write_text(f"{text}\n{ec.ADDED_SHOWN_HEADING}\n\n{cid}.\n")
            if code:
                self.refused(code, self.compile)
                continue
            compiled = self.compile()
            self.assertIn(cid, compiled["added_since_sort"]["partial"])
            self.assertTrue(any("CNF-385: a partial recorded run" in n for n in compiled["documentation_notes"]))
        open_items.write_text(text)
        edit(self.root / ec.CONFORMANCE_MAP, f"Specification pin: `douglaz/provisiond@{SPEC}`",
             f"Specification pin: `douglaz/provisiond@{OTHER}`")
        self.refused("status_drift", self.compile)

    def test_check_refuses_a_demonstrated_row_without_evidence(self) -> None:
        status, out, err = self.cli("check")
        self.assertEqual((status, out, err.count("error[unlinked_demonstrated]")), (1, "", 1), err)
        self.assertIn("'STO-56; selected CNF-295'", err)
        status, out, _ = self.check()
        self.assertEqual((status, out.count("tolerated: "), "check: pass" in out), (0, 1, True))
        # The option tolerates the known rows only.
        path = self.root / ec.CONFORMANCE_MAP
        text = path.read_text()
        row = next(line for line in text.split("\n") if line.startswith("| CNF-298 "))
        path.write_text(text.replace(row, re.sub(r"\]\(\.\./evidence/[^)]*\)", "]", row)))
        status, _, err = self.check()
        self.assertEqual((status, err.count("error[")), (1, 1), err)
        self.assertIn("'CNF-298' is demonstrated, but links no evidence file", err)
        # A second row with the first cell of a tolerated one is a new finding: a copy, or one that says something else.
        known = next(line for line in text.split("\n") if line.startswith("| STO-56; selected CNF-295 |"))
        cells = known.strip("| ").split(" | ")
        other = "| " + " | ".join([cells[0], *cells[1:3], "another arm, never recorded", *cells[4:]]) + " |"
        third = other.replace("another arm", "a third arm")
        for added, count in ((other, 1), (f"{other}\n{third}", 2)):
            path.write_text(text.replace(known, f"{known}\n{added}"))
            self.assertEqual(self.cli("check")[2].count("error[unlinked_demonstrated]"), 1 + count)
            status, out, err = self.check()
            self.assertEqual((status, out, err.count("error[unlinked_demonstrated]")), (1, "", count), err)
            self.assertIn("'STO-56; selected CNF-295' is demonstrated, but links no evidence file", err)
        # A copy also makes the catalog's claim on that row ambiguous.
        path.write_text(text.replace(known, f"{known}\n{known}"))
        self.assertEqual(self.check()[2].count("error[map_mismatch]"), 1)
        drift = ec.load_universe(self.root).map_drift
        self.assertEqual([i["code"] for i in ec.untolerated(drift)], ["unlinked_demonstrated"])
        # So is another row in the place of the tolerated one, and a second row behind a tolerated item.
        path.write_text(text.replace(known, other))
        self.assertEqual(self.check()[2].count("error["), 1)
        sample = next(line for line in text.splitlines() if line.startswith("| CNF-22 |"))
        ranged = sample.replace("| CNF-22 |", "| CNF-63–64/175 |", 1)
        path.write_text(f"{text.rstrip()}\n{ranged}\n{ranged}\n")
        self.assertEqual(self.check()[2].count("error[status_drift]"), 3)
        path.write_text(text)
        # So does a table whose closing sentence no longer links the evidence.
        path.write_text(text)
        edit(path, "Each demonstrated row above references [final W5](../evidence/w5/final-w5.json).", "Final W5.")
        self.assertEqual(self.check()[2].count("error[unlinked_demonstrated]"), 2)
        path.write_text(text)
        (self.root / "evidence/w5/final-w5.json").unlink()
        self.refused("missing_file", self.compile)

    def test_ranges_in_the_map_name_every_item(self) -> None:
        for cell, expected in (
                ("selected CNF-21\N{EN DASH}24/158", (21, 22, 23, 24, 158)), ("CNF-22..CNF-24", (22, 23, 24)),
                ("CNF-22\N{EN DASH}CNF-24", (22, 23, 24)), ("CNF-22-CNF-24", (22, 23, 24)), ("CNF-22-24", (22, 23, 24)),
                ("CNF-22 \N{EN DASH} CNF-24, CNF-9", (22, 23, 24, 9)), ("CNF-84/85/281", (84, 85, 281)),
                ("CNF-84/CNF-85", (84, 85)), ("CNF-1/3-5", (1, 3, 4, 5)), ("STO-3/23; CNF-298", (298,)),
                ("STO-3 only", ())):
            self.assertEqual(ec.map_item_ids(cell, "cell"), tuple(f"CNF-{n}" for n in expected), cell)
        self.assertEqual(ec.map_item_ids("CNF-31a/31b", "cell"), ("CNF-31a", "CNF-31b"))
        for cell in ("CNF-24..CNF-22", "CNF-22..CNF-22", "CNF-31a..CNF-33", "CNF-1..CNF-999"):
            self.refused("parse_error", ec.map_item_ids, cell, "cell")
        path = self.root / ec.CONFORMANCE_MAP
        original = path.read_text()
        sample = next(line for line in original.splitlines() if line.startswith("| CNF-22 |"))
        ranged = sample.replace("| CNF-22 |", "| CNF-63–64/175 |", 1)
        path.write_text(f"{original.rstrip()}\n{ranged}\n")
        universe = ec.load_universe(self.root)
        for cid in ("CNF-63", "CNF-64", "CNF-175"):
            self.assertEqual(universe.rows_for(cid)[-1].requirement, "CNF-63–64/175")
        self.assertEqual({finding.subject for finding in universe.map_drift},
                         ec.EXISTING_MAP_DRIFT.keys() | {"CNF-63", "CNF-64", "CNF-175"})

    def test_malformed_map_status_and_broken_evidence_link_are_refused(self) -> None:
        path = self.root / ec.CONFORMANCE_MAP
        text = path.read_text()
        row = next(line for line in text.split("\n") if line.startswith("| CNF-298 "))
        path.write_text(text.replace(row, re.sub(r"\| \w+ \|$", "| done |", row)))
        self.refused("parse_error", self.compile)
        path.write_text(text)
        (self.root / re.search(r"\]\(\.\./(evidence/[^)#]+)", row)[1]).unlink()
        self.refused("missing_file", self.compile)

    def baseline(self, change=None) -> Path:
        compiled = self.compile()
        if change:
            change(compiled)
        path = self.outside / "baseline.json"
        path.write_text(json.dumps(compiled))
        return path

    def test_regressions_from_a_baseline_are_refused(self) -> None:
        def move(section: str, source: str, target: str, prefix: str = ""):
            def change(compiled: dict) -> None:
                lists, counts = compiled[section], compiled["counts"]
                lists[target].append(lists[source].pop())
                counts[prefix + source] -= 1
                counts[prefix + target] += 1
                counts["partial"] = counts["partial_named"] + counts["partial_cited"]
            return change

        self.assertEqual(self.check("--baseline", self.baseline())[0], 0)
        added = "added_since_sort_"
        for change in (move("required_first", "partial_named", "demonstrated"),
                       move("required_first", "partial_cited", "partial_named"),
                       move("required_first", "unrecorded", "partial_cited"),
                       move("added_since_sort", "unrecorded", "partial", added),
                       move("added_since_sort", "partial", "demonstrated", added)):
            for lists in (True, False):
                path = self.baseline(change)
                if not lists:
                    path.write_text(json.dumps({"counts": json.loads(path.read_text())["counts"]}))
                status, _, err = self.check("--baseline", path)
                self.assertEqual((status, "error[count_regression]" in err), (1, True), err)

    def test_an_item_swap_with_equal_counts_is_a_regression(self) -> None:
        def swap(compiled: dict) -> None:
            lists = compiled["required_first"]
            lists["partial_named"][0], lists["unrecorded"][0] = lists["unrecorded"][0], lists["partial_named"][0]
        status, _, err = self.check("--baseline", self.baseline(swap))
        self.assertEqual((status, "error[item_regression]" in err), (1, True))

    def test_malformed_baseline_is_a_structured_error(self) -> None:
        good = json.loads(self.baseline().read_text())
        missing, wrong, negative, sums, lists = (copy.deepcopy(good) for _ in range(5))
        del missing["counts"]["added_since_sort_partial"]
        wrong["counts"]["demonstrated"] = "0"
        negative["counts"]["demonstrated"] = -1
        sums = {"counts": {**sums["counts"], "unrecorded": sums["counts"]["unrecorded"] + 1}}
        lists["required_first"]["unrecorded"] = None
        path = self.outside / "baseline.json"
        for data in ({}, {"counts": None}, {"counts": {}}, missing, wrong, negative, sums, lists):
            path.write_text(json.dumps(data))
            status, _, err = self.check("--baseline", path)
            self.assertEqual((status, "error[invalid_baseline]" in err), (1, True), err)
        path.write_text("null")
        self.assertIn("error[invalid_schema]", self.check("--baseline", path)[2])

    def test_global_options_survive_the_subcommand(self) -> None:
        manifest = self.manifest(self.entry(ISOLATION, "null"))
        self.assertEqual(self.cli("--manifest", manifest, "check")[0], 1)
        self.manifest(self.entry())
        self.assertEqual(self.cli("--manifest", manifest, "--allow-existing-map-drift", "check")[0], 0)
        self.assertEqual(self.cli("--manifest", manifest, "--expected-commit", OTHER, "check")[0], 1)
        regressed = self.baseline(lambda c: c["counts"].update(partial=158, partial_cited=127, unrecorded=55))
        data = json.loads(regressed.read_text())
        regressed.write_text(json.dumps({"counts": data["counts"]}))
        self.assertEqual(self.cli("--baseline", regressed, "check")[0], 1)
        self.assertEqual(vars(ec.parse_arguments(["--check", "compile"]))["check"], True)
        self.assertEqual(self.cli("--expected-commit", OTHER, "check", "--expected-commit", self.head)[0], 1)
        self.assertEqual(self.cli("--allow-historical", "plan")[0], 1)

    def test_command_line_entry_point(self) -> None:
        done = subprocess.run([sys.executable, "-B", str(ROOT / "tools/evidence_compiler.py"), "check",
                               "--allow-existing-map-drift", "--repo-root", str(self.root)],
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, "evidence-compiler check: pass" in done.stdout), (0, True), done.stderr)


# Each once passed inside a report that says pass.
CONTRADICTIONS = (
    {"outcome": "failed"}, {"outcome": ["failed"]}, {"outcome": "fail or not run"},
    {"outcome": ["pass", "fail or not run"]},
    {"status": "errored"}, {"state": "failed"}, {"verdict": ["skipped"]}, {"result": "not run"},
    {"results": ["inconclusive"]},
    {"passed": False}, {"ok": False}, {"ok": "no, it failed"}, {"passed": "not run"})
# The harness's poll of a server that it has just started.
POLL = ["psql", *shlex.split(ec.SERVER_POLL.arguments.replace("*", "25500"))]
TIMED_OUT = {"command": ["psql"], "exit_status": None, "result": "inconclusive",
             "reason": "supervised command timed out; subprocess.run killed and waited for its child"}


class FakeExecutor:
    """Stands in for the harness and unittest children; no PostgreSQL or Cargo process runs."""

    def __init__(self, case: RepoCase, *, status=0, summary: str = "OK", side_effect=None, report=None,
                 children: dict | None = None, **changes) -> None:
        self.children = children
        self.case, self.status, self.summary, self.changes, self.report = case, status, summary, changes, report
        self.side_effect, self.calls = side_effect, []

    def __call__(self, argv, cwd, env, stdout: Path, stderr: Path, timeout: int) -> int:
        self.calls.append((list(argv), dict(env)))
        stdout.write_text("")
        command = " ".join(argv)
        scenario = next(s for s in json.loads(self.case.catalog.read_text())["scenarios"]
                        if command.startswith(s["command"] + " "))
        stderr.write_text(self.case.unittest_log(scenario["witnesses"], self.summary))
        if "--evidence" in argv:
            run = self.case.harness_run(scenario["id"], evidence=argv[-1], children=self.children)
            run["raw_evidence"] = "/opt/example-host/out"
            Path(argv[-1]).write_text(json.dumps({**run, **self.changes}))
        if scenario["id"] in REPORT_FILES:
            report = self.case.journey_report(scenario["id"], **(self.report or {}))
            Path(env[self.case.loaded_report(scenario["id"]).variable]).write_text(json.dumps(report))
        if self.side_effect:
            self.side_effect()
        return self.status(scenario["id"]) if callable(self.status) else self.status


class RecordedRuns(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.environment = {
            "PROVISIOND_HARNESS_ROOT": str(self.outside / "private"), "PROVISIOND_HARNESS_UNIT": "example.service",
            "PROVISIOND_HARNESS_PORT_BASE": "25500", "PROVISIOND_BLOCKING_UNITS": "1", "PYTHONOPTIMIZE": "1",
            "PROVISIOND_LEAN_TOOLCHAIN": "/example-toolchain",
            "PROVISIOND_RESTART_REPORT": str(self.outside / "kept.json"),
            "PROVISIOND_DRILL_REPORT": str(self.outside / "kept.json"), "PROVISIOND_OTHER_REPORT": "kept.json"}

    def run_scenarios(self, executor, *names: str, **options) -> Path:
        scenarios = ec.load_scenarios(self.catalog, ec.load_universe(self.root), self.root)
        selected = ec.select_scenarios(scenarios, names=names or (ISOLATION, CANARY))
        return ec.run_scenarios(selected, repo_root=self.root, scenarios_path=self.catalog, spec_commit=SPEC,
                                **{"environment": self.environment, "executor": executor, **options})

    def refused_run(self, code: str, executor, *names: str, ignore: Path | None = None, **options) -> None:
        self.refused(code, self.run_scenarios, executor, *names, **options)
        self.assertEqual(set(self.root.glob("evidence/runs/*/manifest.json")) - {ignore}, set())

    def test_run_records_provenance_and_a_manifest_that_compiles(self) -> None:
        executor = FakeExecutor(self)
        manifest = self.run_scenarios(executor)
        data = json.loads(manifest.read_text())
        self.assertEqual((data["expected_commit"], data["specification_commit"], data["clean_tree"]),
                         (self.head, SPEC, True))
        artifact = json.loads((manifest.parent / f"{ISOLATION}.json").read_text())
        self.assertEqual((artifact["implementation_commit"], artifact["exit_status"], artifact["clean_tree"]),
                         (self.head, 0, True))
        for path in manifest.parent.iterdir():
            self.assertNotIn(str(self.outside), path.read_text())
            self.assertNotIn("/opt/example-host", path.read_text())
        self.assertEqual(self.compile(manifest)["evidence_by_item"].keys(), {"CNF-298", "CNF-386"})
        self.assertEqual(json.loads((manifest.parent / "compiled.json").read_text())["status"], "pass")
        (harness, env), (unit, _) = executor.calls
        self.assertEqual(harness[:-2], self.scenario(ISOLATION)["command"].split())
        self.assertEqual(unit, [*self.scenario(CANARY)["command"].split(), "-v"])
        # Settings that skip tests or strip the harness's assertions never reach it.
        self.assertFalse({"PROVISIOND_BLOCKING_UNITS", "PYTHONOPTIMIZE"} & env.keys())
        # The guard library's build script refuses to rebuild without its toolchain.
        for _, env in executor.calls:
            self.assertEqual(env.get("PROVISIOND_LEAN_TOOLCHAIN"), "/example-toolchain")

    def test_scenarios_run_at_a_time_have_their_own_ports_and_keep_their_order(self) -> None:
        both = threading.Barrier(2, timeout=30)
        executor = FakeExecutor(self, side_effect=both.wait)
        data = json.loads(self.run_scenarios(executor, jobs=2).read_text())
        self.assertEqual([entry["scenario_id"] for entry in data["entries"]], [ISOLATION, CANARY])
        self.assertEqual(sorted((env["PROVISIOND_HARNESS_PORT_BASE"], env["PROVISIOND_HARNESS_PORT_LIMIT"])
                                for _, env in executor.calls), [("25500", "25750"), ("25750", "26000")])
        for jobs in (0, 26):
            self.refused("invalid_arguments", self.run_scenarios, executor, jobs=jobs)

    def test_recording_masks_loopback_and_keeps_exact_command_rules(self) -> None:
        from copy import deepcopy
        exits = deepcopy(self.scenario(ISOLATION)["expected_nonzero_exits"])
        exits["commands"].append({"command": "psql", "arguments": "-h <loopback>", "exit_status": 3})
        self.edit_scenario(ISOLATION, expected_nonzero_exits=exits)
        self.head = commit(self.root)
        command = {"command": ["psql", "-h", ec.FIXTURE_LOOPBACK], "exit_status": 3}
        url = {"command": ["curl", f"http://{ec.FIXTURE_LOOPBACK}:25500/v1/balance"], "exit_status": 0}
        manifest = self.run_scenarios(FakeExecutor(self, commands=[command, url]), ISOLATION)
        archived = (manifest.parent / f"{ISOLATION}.raw.json").read_text()
        self.assertNotIn(ec.FIXTURE_LOOPBACK, archived, "the archived command must mask its literal address")
        self.assertIn(ec.ARCHIVED_LOOPBACK, archived, "the archive must retain the loopback argument marker")
        self.assertEqual(self.compile(manifest)["status"], "pass")
        different = {**command, "command": ["psql", "-h", "another-fixture"]}
        self.refused_run("nonzero_exit", FakeExecutor(self, commands=[different]), ISOLATION, ignore=manifest,
                         output_dir=Path("evidence/runs/other-address"))

    def test_failing_command_leaves_no_manifest(self) -> None:
        self.refused_run("nonzero_exit", FakeExecutor(self, status=1))
        self.assertEqual(list(self.root.glob("evidence/runs/*/*")), [])
        self.refused_run("scenario_failed", FakeExecutor(self, summary="OK (skipped=1)"), CANARY,
                         output_dir=Path("evidence/runs/second"))

    def test_contradictory_harness_manifest_is_refused(self) -> None:
        witness, cleanup = {"test": "ENG-08", "result": "pass"}, {"event": "cleanup_complete", "result": "pass"}
        for number, (code, change) in enumerate((
                ("scenario_failed", {"result": "fail"}), ("dirty_tree", {"source_dirty": True}),
                ("commit_mismatch", {"implementation_commit": OTHER}),
                ("spec_mismatch", {"specification_commit": OTHER}),
                ("scenario_failed", {"scenarios": [witness, {"test": "DB-10", "result": "not run"}]}),
                ("scenario_failed", {"scenarios": [witness, {**witness, "result": {"status": "fail"}}]}),
                ("scenario_failed", {"scenarios": [{**witness, "exit_status": 1}]}),
                ("scenario_failed", {"scenarios": [witness, "ENG-01"]}),
                ("scenario_failed", {"events": []}), ("witness_mismatch", {"scenarios": [{**witness, "test": "x"}]}),
                ("failed_verdict", {"scenarios": [{**witness, "arms": [{"test": "x", "result": "fail"}]}]}),
                ("failed_verdict", {"verdict": {"status": "pass"}}),
                ("failed_verdict", {"phases": [{"phase": "core", "result": "pass"},
                                               {"phase": "w6", "result": "fail"}]}),
                ("failed_verdict", {"phases": [{"phase": "core", "result": {"status": "pass"}}]}),
                ("nonzero_exit", {"phases": [{"phase": "core", "result": "pass", "exit_status": 2}]}),
                ("failed_verdict", {"events": [{"event": "x", "result": "fail"}, cleanup]}),
                ("failed_verdict", {"events": [{"event": "x", "result": {"status": "fail"}}, cleanup]}),
                ("failed_verdict", {"events": [{"event": "x", "seen": [{"verdict": "inconclusive"}]}, cleanup]}),
                ("nonzero_exit", {"events": [{"event": "x", "scenario": "w7", "exit_status": 2}, cleanup]}),
                ("nonzero_exit", {"events": [{"event": "x", "exit_status": 101}, cleanup]}),
                ("failed_verdict", {"events": [{"event": "x", "manifest": {"result": "pass", "scenarios": [
                    {"test": "w7_grace", "result": "skipped"}]}}, cleanup]}),
                ("nonzero_exit", {"commands": [{"exit_status": 101}]}),
                ("nonzero_exit", {"commands": [{"exit_status": None}]}),
                ("failed_verdict", {"commands": [{"exit_status": 0, "result": "inconclusive"}]}))):
            with self.subTest(change):
                self.refused_run(code, FakeExecutor(self, **change), ISOLATION,
                                 output_dir=Path(f"evidence/runs/{number}"))

    def test_a_failure_event_is_refused_beside_passing_records(self) -> None:
        failure = {"event": "failure", "type": "AssertionError", "message": "boom"}
        good = self.raw_run(ISOLATION)
        run = good["record"]
        cleanup = run["events"][-1]
        self.assertEqual((run["result"], cleanup), ("pass", {"event": "cleanup_complete", "result": "pass"}))
        self.assertEqual({record["result"] for record in run["scenarios"]}, {"pass"})
        witness = run["scenarios"][0]
        for change in (
                *({"events": [*run["events"][:-1], event, cleanup]} for event in (
                    failure, {**failure, "event": " Failure "}, {**failure, "result": "pass"},
                    {**failure, "test": "ENG-08", "result": "pass"}, {**failure, "phase": "core", "result": "pass"},
                    {"event": "observed", "seen": [failure]})),
                {"phases": [{"phase": "core", "result": "pass", **failure}]},
                {"scenarios": [{**witness, "events": [failure]}]}):
            with self.subTest(change):
                raw = {**good, "record": {**run, **change}}
                refusal = self.refused_raw("failed_verdict", ISOLATION, raw)
                self.assertRegex(refusal, r'\.event: " ?[Ff]ailure ?" is not a pass')
        self.refused_artifact("failed_verdict", events=[failure])
        self.refused_run("failed_verdict", FakeExecutor(self, events=[failure, cleanup]), ISOLATION)
        # Other events may speak of a failure that a passing test provoked.
        for event in ({"event": "listing_failed_read_unchanged", "failure": "provider"},
                      {"event": "observed", "operation_status": "succeeded"}):
            self.compile_raw(ISOLATION, {**good, "record": {**run, "events": [event, cleanup]}})

    def test_a_bare_false_or_null_is_refused_in_a_raw_list_of_tests(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]
        for change in ({"checks": [False]}, {"checks": [None]}, {"tests": [False]}, {"tests": [None]},
                       {"checks": ["test_one", False]}, {"checks": False}, {"checks": None}, {"checks": ["fail"]},
                       {"phases": [False]}, {"phases": [None]}, {"phases": ["fail"]},
                       {"build": {"cases": [False]}}, {"scenarios": [{**run["scenarios"][0], "checks": [False]}]}):
            with self.subTest(change):
                self.refused_raw("failed_verdict", ISOLATION, {**good, "record": {**run, **change}})
        for change in ({"checks": [False]}, {"checks": [None]}, {"tests": [False]}, {"checks": False},
                       {"checks": None}):
            with self.subTest(change):
                self.refused_artifact("failed_verdict", **change)
        self.refused_run("failed_verdict", FakeExecutor(self, checks=[False]), ISOLATION)
        for change in ({"tests": ["test_one", "test_failure_recovery"]}, {"checks": ["test_failure_recovery"]},
                       {"checks": [{"check": "cleanup", "result": "pass"}]}, {"checks": []}, {"cases": 13}):
            with self.subTest(change):
                self.compile_raw(ISOLATION, {**good, "record": {**run, **change}})

    def test_a_text_of_several_words_is_no_name_of_a_test(self) -> None:
        good = self.raw_run(ISOLATION)
        for change, said in (
                ({"checks": [["pass", "fail or not run"]]}, 'checks[0][1]: "fail or not run"'),
                ({"checks": ["fail or not run"]}, 'checks[0]: "fail or not run"'),
                ({"checks": "fail or not run"}, 'checks: "fail or not run"'),
                ({"checks": "cancelled or pending"}, 'checks: "cancelled or pending"'),
                ({"checks": [["pass", "2 tests incomplete"]]}, 'checks[0][1]: "2 tests incomplete"'),
                ({"checks": ["still waiting"]}, 'checks[0]: "still waiting"'),
                ({"checks": ["reads after a restart"]}, 'checks[0]: "reads after a restart"'),
                ({"checks": ["all slot endpoints pending"]}, 'checks[0]: "all slot endpoints pending"'),
                ({"checks": {"smoke": ["all slot endpoints"]}}, 'checks.smoke[0]: "all slot endpoints"'),
                ({"checks": ["pass\tpartial"]}, 'checks[0]: "pass\\tpartial"'),
                ({"checks": [["timed out"]]}, 'checks[0][0]: "timed out"'),
                ({"tests": ["test_one", [["not passed"]]]}, 'tests[1][0][0]: "not passed"'),
                ({"build": {"cases": ["2 tests failed"]}}, 'build.cases[0]: "2 tests failed"'),
                ({"checks": ["False"]}, 'checks[0]: "False"'), ({"checks": [["error"]]}, 'checks[0][0]: "error"')):
            with self.subTest(change):
                raw = {**good, "record": {**good["record"], **change}}
                self.assertIn(f".{said} is not a pass", self.refused("failed_verdict", self.records_of, ISOLATION, raw))
                self.assertEqual([i["detail"] for i in ec.verdict_issues(change, "x")], [f"x.{said} is not a pass"])
        names = ["test_failure_recovery", "W4-accepted-verification-error", *sorted(ec.TEST_TITLES)]
        for change in ({"checks": names}, {"checks": [names]}, {"checks": names[0]}):
            with self.subTest(change):
                self.records_of(ISOLATION, {**good, "record": {**good["record"], **change}})
                self.assertEqual(ec.verdict_issues(change, "x"), [])

    def test_the_text_false_is_a_failure_and_never_the_declared_boolean(self) -> None:
        name = "create_interruptions"
        run = self.harness_run(name)

        def raw(event: dict) -> dict:
            return self.raw_run(name, record={**run, "events": [event, *run["events"]]})

        self.records_of(name, raw({"event": "w5_lock_record_retry", "returned_outcome": False}))
        for value in ("false", "FALSE", " False "):
            for event in ({"event": "w5_lock_record_retry", "returned_outcome": value},
                          {"event": "observed", "status": value}, {"event": "observed", "state": value}):
                with self.subTest(event):
                    self.refused("failed_verdict", self.records_of, name, raw(event))

    def test_a_collection_is_checked_under_names_and_in_nested_lists(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]
        for change, said in (
                ({"checks": {"smoke": None}}, "checks.smoke: null"),
                ({"checks": {"smoke": False}}, "checks.smoke: false"),
                ({"checks": {"smoke": "failed"}}, 'checks.smoke: "failed"'),
                ({"checks": {"smoke": [False]}}, "checks.smoke[0]: false"),
                ({"checks": {"smoke": [["test_one", None]]}}, "checks.smoke[0][1]: null"),
                ({"checks": {"smoke": ["failed"]}}, 'checks.smoke[0]: "failed"'),
                ({"checks": {"smoke": ["fail or not run"]}}, 'checks.smoke[0]: "fail or not run"'),
                ({"checks": {"smoke": [["fail or not run"]]}}, 'checks.smoke[0][0]: "fail or not run"'),
                ({"checks": {"smoke": ["pass", ["running"]]}}, 'checks.smoke[1][0]: "running"'),
                ({"checks": {"smoke": ["test_failure_recovery"]}}, 'checks.smoke[0]: "test_failure_recovery"'),
                ({"phases": {"core": [[["pass", ""]]]}}, 'phases.core[0][0][1]: ""'),
                ({"checks": [[False]]}, "checks[0][0]: false"),
                ({"checks": [[None]]}, "checks[0][0]: null"),
                ({"checks": [["fail"]]}, 'checks[0][0]: "fail"'),
                ({"checks": ["test_one", [[["test_two", False]]]]}, "checks[1][0][0][1]: false"),
                ({"checks": [[{"check": "cleanup", "result": "unknown"}]]}, 'checks[0][0].result: "unknown"'),
                ({"checks": {"failures": None}}, "checks.failures: null"),
                ({"phases": {"error": False}}, "phases.error: false"),
                ({"checks": [[{"check": "smoke", "result": None}]]}, "checks[0][0].result: null"),
                ({"checks": [[{"check": "smoke", "status": "pending"}]]}, 'checks[0][0].status: "pending"'),
                ({"phases": {"core": False}}, "phases.core: false"),
                ({"phases": {"core": None}}, "phases.core: null"),
                ({"phases": {"core": "fail"}}, 'phases.core: "fail"'),
                ({"phases": {"core": [None]}}, "phases.core[0]: null"),
                ({"phases": [[False]]}, "phases[0][0]: false"),
                ({"phases": [["fail"]]}, 'phases[0][0]: "fail"'),
                ({"build": {"tests": [[None]]}}, "build.tests[0][0]: null")):
            with self.subTest(change):
                raw = {**good, "record": {**run, **change}}
                self.assertIn(f".{said} is not a pass", self.refused("failed_verdict", self.records_of, ISOLATION, raw))
                self.assertIn(f".{said} is not a pass", self.refused_artifact("failed_verdict", **change))
        # A list under a name that is also a field's says its verdict all the same.
        for change in ({"checks": {name: entry}} for name in ("result", "status", "checks", "smoke")
                       for entry in (["fail or not run"], [["fail or not run"]], ["pass", ["fail or not run"]])):
            with self.subTest(change):
                self.refused("failed_verdict", self.records_of, ISOLATION, {**good, "record": {**run, **change}})
                self.refused_artifact("failed_verdict", **change)
        self.refused_raw("failed_verdict", ISOLATION, {**good, "record": {
            **run, "checks": {"result": ["fail or not run"]}}})
        self.refused_raw("failed_verdict", ISOLATION, {**good, "record": {**run, "checks": [[False]]}})
        self.refused_run("failed_verdict", FakeExecutor(self, checks={"smoke": None}), ISOLATION)
        for change in ({"checks": {"smoke": "pass"}}, {"checks": {"smoke": ["pass", ["ok"]]}},
                       {"checks": [["test_failure_recovery"]]}, {"checks": []}, {"cases": 13},
                       {"checks": [{"check": "cleanup", "result": "pass", "order": None}]},
                       {"checks": {"cleanup": {"result": "pass", "order": None}}}, {"phases": {"core": "pass"}}):
            with self.subTest(change):
                self.compile_raw(ISOLATION, {**good, "record": {**run, **change}})
                self.compile(self.manifest(self.entry(ISOLATION, self.artifact(ISOLATION, **change))))

    def test_the_name_of_a_test_is_no_field_of_that_name(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]
        names = ("error", "failures", "failed_scenarios", "result", "provider_state", "exit_status", "clean_exit", "ok")
        for key in ("checks", "phases"):
            for name in names:
                record = {"check": "smoke", "result": "pass"}
                for entry in ("pass", record, {"exit_status": 0}, {"passed": True}, {"ok": True, "errors": 0}):
                    with self.subTest(key, name=name, entry=entry):
                        change = {key: {name: entry}}
                        self.records_of(ISOLATION, {**good, "record": {**run, **change}})
                        self.assertEqual(ec.verdict_issues(change, "x"), [])
                for entry in (None, False, "pending", "running", ["fail"], {}, {"check": "smoke"}, {"result": None},
                              {"result": "pending"}, {"exit_status": 1}, {"exit_status": None}, {"passed": 0},
                              {"passed": True, "exit_status": 1}, {"exit_status": 0, "errors": True},
                              {**record, "exit_status": 2}, {**record, "status": "pending"}):
                    with self.subTest(key, name=name, entry=entry):
                        change = {key: {name: entry}}
                        with self.assertRaises(ec.CompilerError):
                            self.records_of(ISOLATION, {**good, "record": {**run, **change}})
                        self.assertTrue(ec.verdict_issues(change, "x"))
        # Nor is it a collection, a list of commands, a manifest or an event.
        for key in ("checks", "phases", "cases"):
            for name in (*sorted(ec.COLLECTION_KEYS), "commands", "manifest", "manifests", "events", "event", "test",
                         "phase", "operation_status"):
                for entry in ("pass", {"result": "pass"}, {"exit_status": 0},
                              {"test": "smoke", "result": "pass", "operation_status": "succeeded"},
                              {"result": "pass", "checks": {"checks": {"result": "pass"}}}):
                    with self.subTest(key, name=name, entry=entry):
                        change = {key: {name: entry}}
                        self.records_of(ISOLATION, {**good, "record": {**run, **change}})
                        self.assertEqual(ec.verdict_issues(change, "x", product=ec.PRODUCT_STATE_KEYS), [])
                for entry in (None, False, "fail", "smoke", {}, {"test": "smoke"}, {"result": "fail"},
                              {"result": "pass", "errors": 1}, {"result": "pass", "exit_status": 1}, ["fail"],
                              {"result": "pass", "checks": {"checks": {"result": "fail"}}},
                              {"result": "pass", "events": [{"event": "failure"}]}):
                    with self.subTest(key, name=name, entry=entry):
                        change = {key: {name: entry}}
                        with self.assertRaises(ec.CompilerError):
                            self.records_of(ISOLATION, {**good, "record": {**run, **change}})
                        if "events" not in (entry or ()):  # Only a raw run holds the events of the harness.
                            self.assertTrue(ec.verdict_issues(change, "x", product=ec.PRODUCT_STATE_KEYS))
        # A list there holds verdicts, whatever a field of that name would hold.
        for name in ("result", "status", "outcome", "cleanup_status", "operation_status", "ok", "smoke"):
            for entry, good_one in ((["pass"], True), (["pass", ["ok"]], True), (["fail"], False), ([False], False),
                                    ([None], False), (["pass", "pending"], False)):
                with self.subTest("list", name=name, entry=entry):
                    change = {"checks": {name: entry}}
                    raw = {**good, "record": {**run, **change}}
                    self.assertEqual(not ec.verdict_issues(change, "x", product=ec.PRODUCT_STATE_KEYS), good_one)
                    if good_one:
                        self.records_of(ISOLATION, raw)
                        self.compile(self.manifest(self.entry(ISOLATION, self.artifact(ISOLATION, **change))))
                    else:
                        self.refused("failed_verdict", self.records_of, ISOLATION, raw)
                        self.refused_artifact("failed_verdict", **change)
        for name in ("checks", "phases", "commands", "scenarios"):
            with self.subTest("whole validator", name=name):
                change = {"checks": {name: {"result": "pass"}}}
                self.compile_raw(ISOLATION, {**good, "record": {**run, **change}})
                self.compile(self.manifest(self.entry(ISOLATION, self.artifact(ISOLATION, **change))))
                change = {"checks": {name: {"result": "fail"}}}
                self.refused_raw("failed_verdict", ISOLATION, {**good, "record": {**run, **change}})
                self.refused_artifact("failed_verdict", **change)
        # Such a name excuses no summary of failures.
        for change in ({"checks": {"failures": 1}}, {"checks": {"failures": ["smoke"]}}, {"checks": {"exit_status": 1}},
                       {"checks": {"exit_status": {"code": 1}}}, {"checks": {"failures": {"smoke": "boom"}}}):
            with self.subTest(change):
                with self.assertRaises(ec.CompilerError):
                    self.records_of(ISOLATION, {**good, "record": {**run, **change}})
                self.assertTrue(ec.verdict_issues(change, "x"))
        for entry in ("pass", {"exit_status": 0}, {"passed": True}):
            with self.subTest("whole validator", entry=entry):
                change = {"checks": {"error": entry}}
                self.compile_raw(ISOLATION, {**good, "record": {**run, **change}})
                self.compile(self.manifest(self.entry(ISOLATION, self.artifact(ISOLATION, **change))))
        for value in (1, None):
            with self.subTest("whole validator", exit_status=value):
                change = {"checks": {"error": {"exit_status": value}}}
                self.refused_raw("nonzero_exit", ISOLATION, {**good, "record": {**run, **change}})
                self.refused_artifact("nonzero_exit", **change)

    def test_a_record_in_a_collection_must_pass_in_every_verdict(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]
        for key in ("outcome", "verdict", "result", "status"):
            for value in (None, False, True, 0, "pending", "cancelled", "running", "", ["pass"], {"status": "pass"}):
                record = {"check": "smoke", "result": "pass", key: value}
                for checks in ([record], [[record]], {"smoke": record}, {"smoke": [record]}):
                    with self.subTest(key, value=value, checks=checks):
                        with self.assertRaises(ec.CompilerError):
                            self.records_of(ISOLATION, {**good, "record": {**run, "checks": checks}})
                        self.assertTrue(ec.verdict_issues({"checks": checks}, "x"))
        # A record of the product that stands in no collection of tests may hold any state.
        event = {"event": "observed", "order": {"status": "pending", "result": None}}
        self.compile_raw(ISOLATION, {**good, "record": {**run, "events": [event, *run["events"]]}})

    def test_no_field_of_a_record_in_a_collection_may_contradict_its_pass(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]

        def raw(change: dict) -> dict:
            return {**good, "record": {**run, **change}}

        def places(record: dict) -> tuple[dict, ...]:
            return ({"checks": [record]}, {"checks": [[record]]}, {"checks": {"smoke": record}},
                    {"checks": {"error": record}}, {"phases": [record]}, {"build": {"cases": {"smoke": [record]}}},
                    {"events": [{"event": "observed", "checks": [record]}, run["events"][-1]]})

        smoke = {"check": "smoke", "result": "pass"}
        for code, names, wrong, right in (
                ("failed_verdict", ("passed", "ok", "success", "tests_passed", "cleanup_ok", "Tests-Passed"),
                 (0, -1, False, None, "fail", "", [], {}, ["pass"]), (True, 13, "pass")),
                ("nonzero_exit", ("exit_status", "exit_code", "returncode", "engine_exit", "child_exit_status"),
                 (None, True, False, 1, -9, "0", [], {}), (0,)),
                ("failed_verdict", sorted(ec.ZERO_KEYS), (True, 1, -1, "boom", "pass", ["x"], {"x": 1}),
                 (0, False, None, [], {}))):
            for name in names:
                for value in wrong:
                    for change in places({**smoke, name: value}):
                        with self.subTest(change):
                            self.refused(code, self.records_of, ISOLATION, raw(change))
                            self.assertIn(code, [i["code"] for i in ec.verdict_issues(change, "x")])
                for value in right:
                    for change in places({**smoke, name: value}):
                        with self.subTest(change):
                            self.records_of(ISOLATION, raw(change))
                            self.assertEqual(ec.verdict_issues(change, "x"), [])
        for code, field in (("failed_verdict", {"passed": 0}), ("nonzero_exit", {"exit_status": None}),
                            ("failed_verdict", {"errors": True})):
            with self.subTest("whole validator", field=field):
                change = {"checks": [{**smoke, **field}]}
                self.refused_raw(code, ISOLATION, raw(change))
                self.refused_artifact(code, **change)

    def test_no_field_of_a_record_that_stands_alone_may_contradict_its_pass(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]

        def places(record: dict) -> tuple[dict, ...]:
            return ({"observed": record}, {"observed": [record]}, {"observed": {"nested": record}},
                    {"events": [{"event": "observed", "detail": record}, run["events"][-1]]},
                    {"events": [{"event": "observed", **record}, run["events"][-1]]})

        for name in ({"check": "smoke"}, {"test": "smoke"}, {"phase": "core"}):
            smoke = {**name, "result": "pass"}
            for code, field in (
                    *(("failed_verdict", {key: value}) for key in ("passed", "ok", "success", "cleanup_ok")
                      for value in (0, -1, False, None, "", [], {})),
                    *(("failed_verdict", {key: value}) for key in sorted(ec.ZERO_KEYS)
                      for value in (True, 1, "boom", ["x"])),
                    ("failed_verdict", {"passed": 0, "errors": True}), ("failed_verdict", {"status": "pending"}),
                    *(("nonzero_exit", {"exit_status": value}) for value in (None, False, 1, "0"))):
                for change in places({**smoke, **field}):
                    with self.subTest(change):
                        self.refused(code, self.records_of, ISOLATION, {**good, "record": {**run, **change}})
            for field in ({"passed": True}, {"passed": 13}, {"ok": "pass"}, {"errors": 0}, {"errors": []},
                          {"skipped": False}, {"error": None}, {"exit_status": 0}, {"reads": [{"error": "busy"}]}):
                for change in places({**smoke, **field}):
                    with self.subTest(change):
                        self.records_of(ISOLATION, {**good, "record": {**run, **change}})
            with self.subTest("whole validator", name=name):
                change = {"observed": {**smoke, "passed": 0, "errors": True}}
                self.refused_raw("failed_verdict", ISOLATION, {**good, "record": {**run, **change}})
        # An event that names no test may still quote the product's errors and counts, but no "passed" that is not true.
        event = {"event": "observed", "error": "busy", "skipped": 3, "passed": 2}
        self.records_of(ISOLATION, {**good, "record": {**run, "events": [event, *run["events"]]}})
        for key in ("passed", "ok", "success", "cleanup_ok"):
            for value in (0, False, None, "false", "", [], {}):
                with self.subTest("no record", key=key, value=value):
                    self.refused("failed_verdict", self.records_of, ISOLATION, {
                        **good, "record": {**run, "events": [{**event, key: value}, *run["events"]]}})

    def test_a_passing_record_may_quote_the_final_state_of_an_operation(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]

        def raw(change: dict) -> dict:
            return {**good, "record": {**run, **change}}

        def places(record: dict) -> tuple[dict, ...]:
            return ({"checks": [record]}, {"checks": [[record]]}, {"checks": {"smoke": record}}, {"phases": [record]},
                    {"events": [{"event": "observed", "checks": [record]}, run["events"][-1]]})

        for name in ({"test": "smoke"}, {"phase": "core"}, {"check": "smoke"}):
            passing = {**name, "result": "pass"}
            for state in ("succeeded", "failed"):
                for change in places({**passing, "operation_status": state}):
                    with self.subTest(change):
                        self.records_of(ISOLATION, raw(change))
                        self.assertEqual(ec.verdict_issues(change, "x", product=ec.PRODUCT_STATE_KEYS), [])
            # Neither a failure of the harness nor a record that is no pass hides behind such a state.
            for record in ({**passing, "cleanup_status": "failed"},
                           *({**passing, "operation_status": state} for state in (
                               "pass", "ok", "pending", "running", "cancelled", "error", "", None, False, True, 0,
                               " SUCCEEDED ", "SUCCEEDED", "Succeeded", "succeeded ", "Failed", "FAILED", "\tfailed",
                               ["failed"], ["pass"], {}, {"result": "pass"})),
                           {**passing, "operation_status": "failed", "cleanup_status": "failed"},
                           {**name, "result": "fail", "operation_status": "failed"},
                           {**name, "operation_status": "succeeded"}, {**name, "operation_status": "pass"}):
                for change in places(record):
                    with self.subTest(change):
                        self.refused("failed_verdict", self.records_of, ISOLATION, raw(change))
                        self.assertTrue(ec.verdict_issues(change, "x", product=ec.PRODUCT_STATE_KEYS))
        for record in ({"test": "smoke", "result": "pass", "operation_status": "succeeded"},
                       {"phase": "core", "result": "pass", "operation_status": "failed"}):
            with self.subTest("whole validator", record=record):
                self.compile_raw(ISOLATION, raw({"checks": [record]}))
        for field in ({"cleanup_status": "failed"}, {"operation_status": "pass"}, {"operation_status": "pending"},
                      {"operation_status": None}):
            with self.subTest("whole validator", field=field):
                self.refused_raw("failed_verdict", ISOLATION, raw(
                    {"checks": [{"test": "smoke", "result": "pass", **field}]}))
        # So does a record that stands alone, in no collection, by any of the three names.
        for name in ({"test": "smoke"}, {"phase": "core"}, {"check": "smoke"}):
            passing = {**name, "result": "pass"}

            def alone(record: dict) -> tuple[dict, ...]:
                return ({"observed": record}, {"observed": [record]}, {"observed": {"nested": record}},
                        {"events": [{"event": "observed", "detail": record}, run["events"][-1]]})

            for state in ("succeeded", "failed"):
                for change in alone({**passing, "operation_status": state}):
                    with self.subTest("alone", change=change):
                        self.records_of(ISOLATION, raw(change))
            for record in (*({**passing, "operation_status": state} for state in (
                    " SUCCEEDED ", "SUCCEEDED", "Failed", "pending", "pass", "", None, False, True, 0, ["failed"], {})),
                           {**name, "operation_status": "succeeded"},
                           {**name, "result": "fail", "operation_status": "failed"}):
                for change in alone(record):
                    with self.subTest("alone", change=change):
                        self.refused("failed_verdict", self.records_of, ISOLATION, raw(change))
        check = {"check": "smoke", "result": "pass"}
        for state in ("succeeded", "failed"):
            with self.subTest("whole validator, alone", state=state):
                self.compile_raw(ISOLATION, raw({"observed": {**check, "operation_status": state}}))
        for state in (" SUCCEEDED ", "pending", "pass", None):
            with self.subTest("whole validator, alone", state=state):
                self.refused_raw("failed_verdict", ISOLATION, raw({"observed": {**check, "operation_status": state}}))
        # A record of the run's own scenarios follows the same rule, beside its verdict and in no other field.
        witness, *others = run["scenarios"]
        self.assertEqual(witness["result"], "pass")
        for state in ("succeeded", "failed"):
            with self.subTest("scenarios", state=state):
                self.compile_raw(ISOLATION, raw({"scenarios": [{**witness, "operation_status": state}, *others]}))
        for field in (*({"operation_status": state} for state in (
                "pass", "ok", "pending", "queued", None, " SUCCEEDED ", "SUCCEEDED", "Failed", "failed ", "", False,
                True, 0, ["failed"], {}, {"result": "pass"})), {"Operation-Status": "pass"},
                {"operation_status": "failed", "cleanup_status": "failed"}):
            with self.subTest("scenarios", field=field):
                self.refused_raw("failed_verdict", ISOLATION, raw({"scenarios": [{**witness, **field}, *others]}))
        # So does the manifest itself, except that its own operation may not have failed.
        self.records_of(ISOLATION, raw({"operation_status": "succeeded"}))
        for state in ("pass", "pending", None, "SUCCEEDED"):
            with self.subTest("manifest", state=state):
                self.refused("failed_verdict", self.records_of, ISOLATION, raw({"operation_status": state}))
        # Outside the record of a test a failed operation still needs its declaration.
        for change in ({"operation_status": "failed"},
                       {"events": [{"event": "observed", "operation_status": "failed"}, run["events"][-1]]}):
            with self.subTest(change):
                self.refused("failed_verdict", self.records_of, ISOLATION, raw(change))

    def test_no_field_of_a_scenarios_record_contradicts_its_pass(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]
        witness, *others = run["scenarios"]
        self.assertEqual(witness["result"], "pass")

        def raw(field: dict) -> dict:
            return {**good, "record": {**run, "scenarios": [{**witness, **field}, *others]}}

        for field in ({"status": "pass"}, {"outcome": "ok"}, {"verdict": "passed"}, {"passed": True}, {"passed": 3},
                      {"success": True}, {"ok": True}, {"exit_status": 0}, {"clean_exit": 0}, {"errors": 0},
                      {"errors": []}, {"skipped": False}, {"operation_status": "failed"},
                      # The harness's own notes on what DB-01 and bounded-process-stop do not cover.
                      {"not_run": "engine retry, funding/settlement and production alarm arms"},
                      {"not_run": "product stop-record/ENG-07 implementation"}):
            with self.subTest(field):
                self.records_of(ISOLATION, raw(field))
        verdicts = ({key: value} for key in ("status", "outcome", "verdict") for value in (
            "pending", "cancelled", "queued", "fail", "", None, False, True, 0, [], {}, ["pass"], {"result": "pass"}))
        flags = ({key: value} for key in ("passed", "success", "ok", "cleanup_ok") for value in (
            0, -1, False, None, "", "fail", [], {}))
        counts = ({key: value} for key in sorted(ec.ZERO_KEYS) for value in (True, 1, "fail", ["test_a"]))
        notes = ({"not_run": "test_a"}, {"not_run": "fail or not run"}, {"not_run": "2 tests skipped"},
                 {"errors": "engine retry and alarm arms"}, {"skipped": "engine retry and alarm arms"})
        for field in (*verdicts, *flags, *counts, *notes, {"Status": "pending"}):
            with self.subTest(field):
                self.refused("failed_verdict", self.records_of, ISOLATION, raw(field))
        for field in ({"exit_status": None}, {"exit_status": False}, {"exit_status": "0"}, {"exit_status": 1},
                      {"clean_exit": None}, {"exit_code": 1}):
            with self.subTest(field):
                self.refused("nonzero_exit", self.records_of, ISOLATION, raw(field))
        for code, field in (("failed_verdict", {"status": "pending"}), ("failed_verdict", {"status": None}),
                            ("failed_verdict", {"outcome": "cancelled"}), ("failed_verdict", {"passed": 0}),
                            ("nonzero_exit", {"exit_status": None}), ("failed_verdict", {"errors": True})):
            with self.subTest("whole validator", field=field):
                self.refused_raw(code, ISOLATION, raw(field))

    def test_every_verdict_field_of_a_passing_record_is_a_pass(self) -> None:
        good, name = self.raw_run(ISOLATION), "w7_ordinary"
        run = good["record"]
        witness, *others = run["scenarios"]

        def raw(change: dict) -> dict:
            return {**good, "record": {**run, **change}}

        def child(fields: dict) -> dict:
            return self.raw_run(PROMOTION, record=self.harness_run(PROMOTION, children={
                name: {"scenarios": [{"test": name, "result": "pass", **fields}]}}))

        def places(fields: dict) -> Iterator[tuple[str, str, dict]]:
            unnamed = {"result": "pass", **fields}
            named = {"check": "smoke", **unnamed}
            for place, change in (
                    *(("unnamed", {"checks": checks}) for checks in (
                        [unnamed], [[unnamed]], {"smoke": unnamed}, {"smoke": [unnamed]})),
                    ("unnamed", {"events": [{"event": "observed", "checks": [unnamed]}, run["events"][-1]]}),
                    *(("named", {"checks": checks}) for checks in ([named], [[named]], {"smoke": named})),
                    ("alone", {"observed": named}), ("alone", {"observed": [named]}),
                    ("alone", {"events": [{"event": "observed", "detail": named}, run["events"][-1]]}),
                    ("scenarios", {"scenarios": [{**witness, **fields}, *others]})):
                yield place, ISOLATION, raw(change)
            yield "child", PROMOTION, child(fields)

        failed = {"operation_status": "failed"}
        for fields in ({}, failed, {**failed, "cleanup_status": "pass"}, {"cleanup_status": "ok", "state": "pending"}):
            for place, scenario, change in places(fields):
                with self.subTest(place, fields=fields):
                    self.records_of(scenario, change)
        for fields in (*({**failed, "cleanup_status": value} for value in (
                "pending", "cancelled", "running", "succeeded", "failed", "", None, False, True, 0, [], ["pass"], {})),
                       *({**failed, key: "pending"} for key in (
                           "sweep_result", "retry_outcome", "final_verdict", "conclusion", "statuses", "engine_state",
                           "Cleanup-Status"))):
            for place, scenario, change in places(fields):
                with self.subTest(place, fields=fields):
                    self.refused("failed_verdict", self.records_of, scenario, change)
        for place, scenario, change in places({**failed, "cleanup_status": "pending"}):
            with self.subTest("whole validator", place=place):
                self.refused_raw("failed_verdict", scenario, change)

    def test_a_declared_exit_status_is_the_only_one_a_scenarios_record_may_hold(self) -> None:
        name, test, status = "commit_lifecycle", "bounded-process-stop", 75
        self.assertEqual(self.loaded(name).record_exits, {test: status})
        good = self.raw_run(name)
        self.compile_raw(name, good)
        records = good["record"]["scenarios"]
        place = next(index for index, record in enumerate(records) if record["test"] == test)
        for field in ({"exit_status": 0}, {"exit_status": 1}, {"exit_status": None}, {"exit_status": 75.0},
                      {"exit_code": 75}, {"status": "pending"}, {"passed": 0}):
            changed = [*records]
            changed[place] = {**records[place], **field}
            with self.subTest(field):
                with self.assertRaises(ec.CompilerError):
                    self.records_of(name, {**good, "record": {**good["record"], "scenarios": changed}})

    def test_a_count_of_failures_in_a_collection_must_be_zero(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]

        def raw(change: dict) -> dict:
            return {**good, "record": {**run, **change}}

        smoke = {"check": "smoke", "result": "pass"}
        for name in sorted(ec.ZERO_KEYS):
            for key in ("checks", "phases"):
                for change in ({key: {name: 1}}, {key: {name: -1}}, {key: {name: True}},
                               {key: {"smoke": "pass", name: 2}}, {key: [{**smoke, name: 1}]},
                               {key: {"smoke": {**smoke, name: 1}}}):
                    with self.subTest(change):
                        self.refused("failed_verdict", self.records_of, ISOLATION, raw(change))
                        self.assertTrue(ec.verdict_issues(change, "x"))
                for change in ({key: {name: 0}}, {key: {"smoke": "pass", name: 0}}, {key: {name: "pass"}},
                               {key: [{**smoke, name: 0}]}):
                    with self.subTest(change):
                        self.records_of(ISOLATION, raw(change))
                        self.assertEqual(ec.verdict_issues(change, "x"), [])
        for change in ({"checks": {"errors": 1}}, {"checks": {"skipped": 1}}, {"checks": {"timed_out": 1}},
                       {"phases": {"failed": 1}}):
            with self.subTest("whole validator", change=change):
                self.refused_raw("failed_verdict", ISOLATION, raw(change))
                self.refused_artifact("failed_verdict", **change)
        for change in ({"checks": {"error": "pass"}}, {"checks": {"errors": 0}}):
            with self.subTest("whole validator", change=change):
                self.compile_raw(ISOLATION, raw(change))
                self.compile(self.manifest(self.entry(ISOLATION, self.artifact(ISOLATION, **change))))

    def test_a_record_in_a_collection_needs_a_verdict(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]

        def raw(change: dict) -> dict:
            return {**good, "record": {**run, **change}}

        silent = ({"check": "smoke"}, {}, {"check": "smoke", "note": "pass"}, {"check": "smoke", "passed": 0},
                  {"check": "smoke", "passed": False}, {"check": "smoke", "exit_status": 1},
                  {"check": "smoke", "exit_status": None}, {"check": "smoke", "exit_status": False},
                  {"check": "smoke", "exit_status": 0, "passed": 0}, {"check": "smoke", "engine_exit": 0},
                  {"check": "smoke", "cleanup_ok": True}, {"check": "smoke", "steps": [{"result": "pass"}]})
        stated = ({"result": "pass"}, {"outcome": "ok"}, {"verdict": "passed"}, {"status": "pass"}, {"passed": True},
                  {"ok": True}, {"success": True}, {"exit_status": 0})
        for key in sorted(ec.COLLECTION_KEYS - {"scenarios"}):
            for record in silent:
                for value in ([record], [[record]], [["test_one", [record]]], {"smoke": record}, {"smoke": [record]}):
                    with self.subTest(key, value=value):
                        self.refused("failed_verdict", self.records_of, ISOLATION, raw({key: value}))
                        self.assertTrue(ec.verdict_issues({key: value}, "x"))
            for said in stated:
                record = {"check": "smoke", **said}
                for value in ([record], [[record]], {"smoke": record}):
                    with self.subTest(key, value=value):
                        self.records_of(ISOLATION, raw({key: value}))
                        self.assertEqual(ec.verdict_issues({key: value}, "x"), [])
        for change in ({"checks": [{"check": "smoke"}]}, {"checks": [[{"check": "smoke"}]]},
                       {"tests": [[{"test": "smoke"}]]}, {"phases": [{"phase": "core"}]},
                       {"build": {"scenarios": [{"test": "smoke"}]}}):
            with self.subTest("whole validator", change=change):
                self.assertIn("is not a pass", self.refused_raw("failed_verdict", ISOLATION, raw(change)))
                self.assertIn("is not a pass", self.refused_artifact("failed_verdict", **change))
        change = {"checks": [[{"check": "smoke", "result": "pass"}]]}
        self.compile_raw(ISOLATION, raw(change))
        self.compile(self.manifest(self.entry(ISOLATION, self.artifact(ISOLATION, **change))))
        # Phase records of a committed run state nothing but the exit status 0 of their command.
        final = json.loads((ROOT / "evidence/w5/final.json").read_text())
        self.assertEqual({entry["exit_status"] for entry in final["phases"]}, {0})
        self.assertEqual(ec.verdict_issues(final, "x"), [])

    def test_the_replies_of_the_product_are_no_tests(self) -> None:
        good = self.raw_run(ISOLATION)
        run = good["record"]
        reply = {"status": 202, "adopted": False, "generated": True, "in_reply": False, "printed": False,
                 "stored": False, "body_id_matches": True}

        def raw(cases, **changes) -> dict:
            event = {"event": "w7_correlation_secrets_observed", "cases": cases, **changes}
            return {**good, "record": {**run, "events": [event, *run["events"]]}}

        def events(cases, **changes) -> dict:
            return {"events": [raw(cases, **changes)["record"]["events"][0], run["events"][-1]]}

        replies = {"bearer": reply, "admission_token_duplicated": {**reply, "status": 422}}
        self.compile_raw(ISOLATION, raw(replies))
        self.assertEqual(ec.verdict_issues(events(replies), "x"), [])
        self.compile(self.manifest(self.entry(ISOLATION, self.artifact(ISOLATION, **events(replies)))))
        self.refused_artifact("failed_verdict", **events({"bearer": {**reply, "printed": True}}))
        # The name of a reply is no field, whatever a field of that name would hold.
        for name in ("checks", "phases", "commands", "result", "exit_status", "failures"):
            with self.subTest(name):
                self.records_of(ISOLATION, raw({name: reply}))
                self.assertEqual(ec.verdict_issues(events({name: reply}), "x"), [])
                self.refused("failed_verdict", self.records_of, ISOLATION, raw({name: {**reply, "stored": True}}))
                self.assertTrue(ec.verdict_issues(events({name: {**reply, "stored": True}}), "x"))
        self.compile_raw(ISOLATION, raw({"checks": reply}))
        short = {key: value for key, value in reply.items() if key != "stored"}
        for cases in ([reply], {"bearer": short}, {"bearer": {**reply, "note": "x"}}, {"bearer": {"check": "smoke"}},
                      {"bearer": reply, "smoke": False}, {"bearer": {**reply, "status": "pending"}},
                      {"bearer": {**reply, "status": None}},
                      *({"bearer": {**reply, fact: not reply[fact]}} for fact in reply if fact != "status")):
            with self.subTest(cases):
                self.refused("failed_verdict", self.records_of, ISOLATION, raw(cases))
                self.assertTrue(ec.verdict_issues(events(cases), "x"))
        for cases, change in (({"bearer": reply}, {"event": "observed"}), ({}, {"checks": {"bearer": reply}}),
                              ({"bearer": reply}, {"result": "fail"})):
            with self.subTest(cases, change=change):
                self.refused("failed_verdict", self.records_of, ISOLATION, raw(cases, **change))
                self.assertTrue(ec.verdict_issues(events(cases, **change), "x"))

    def test_a_child_manifest_is_checked_wherever_it_stands(self) -> None:
        cleanup = {"event": "cleanup_complete", "result": "pass"}

        def child(**changes) -> dict:
            return {"event": ec.CHILD_EVENT, "scenario": "w7_ordinary", "exit_status": 0,
                    "manifest": {"result": "pass", "events": [cleanup], **changes}}

        def places(run: dict, result: dict) -> dict:
            """The manifest `run` with `result` in it, in each place that is no event of its own."""
            record, *records = run["scenarios"]
            return {
                "field": {**run, "observed": result},
                "field of events": {**run, "observed": {"events": [result]}},
                "event": {**run, "events": [{"event": "observed", "seen": result}, *run["events"]]},
                "list in events": {**run, "events": [[result], *run["events"]]},
                "child result": {**run, "events": [{"event": "observed", "seen": [child(events=[result, cleanup])]},
                                                   *run["events"]]},
                "phase": {**run, "phases": [{"phase": "core", "result": "pass", "events": [result]}]},
                "record": {**run, "scenarios": [{**record, "events": [result]}, *records]}}

        def runs(name: str, result: dict) -> dict:
            run = self.harness_run(name)
            found = places(run, result)
            at = next((i for i, e in enumerate(run["events"]) if e["event"] == ec.CHILD_EVENT), None)
            if at is not None:
                first = run["events"][at]
                own = first["manifest"]
                inner = {**places(own, result), "own event": {**own, "events": [result, *own["events"]]}}
                for place, event in ({"beside its manifest": {**first, "seen": result}}
                                     | {place: {**first, "manifest": m} for place, m in inner.items()}).items():
                    found[f"child: {place}"] = {**run, "events": [
                        *run["events"][:at], event, *run["events"][at + 1:]]}
            return {place: self.raw_run(name, record=record) for place, record in found.items()}

        bad = (({"events": [{"event": "failure", "type": "AssertionError", "message": "boom"}, cleanup]},
                r'\.manifest\.events\[0\]\.event: "failure" is not a pass'),
               ({"checks": [False]}, r"\.manifest\.checks\[0\]: false is not a pass"),
               ({"phases": None}, r"\.manifest\.phases: null is not a pass"))
        for name, count in ((ISOLATION, 7), (PROMOTION, 16)):
            # The place alone is no fault: a passing manifest may stand there.
            clean = runs(name, child())
            self.assertEqual(len(clean), count)
            for place, raw in clean.items():
                with self.subTest(place, scenario=name):
                    self.records_of(name, raw)
            for change, said in bad:
                found = runs(name, child(**change))
                for place, raw in found.items():
                    with self.subTest(place, scenario=name, change=change):
                        self.assertRegex(self.refused("failed_verdict", self.records_of, name, raw), said)
                self.refused_raw("failed_verdict", name, found["event"])
        # An event of the run itself: no child result may be there without a declared child, and its manifest counts.
        run = self.harness_run(ISOLATION)
        for change, said in bad:
            raw = self.raw_run(ISOLATION, record={**run, "events": [child(**change), *run["events"]]})
            for code in ("child_inventory", "failed_verdict"):
                self.assertRegex(self.refused(code, self.records_of, ISOLATION, raw), said)

    def test_provoked_product_exits_need_a_declaration(self) -> None:
        # The product's engine exits when its stop is forced. The harness child's own exit must be 0.
        name, cleanup = "create_interruptions", {"event": "cleanup_complete", "result": "pass"}
        event = "w5_accounting_activated"
        for number, (kind, key, status, refused) in enumerate((
                (event, "engine_exit", 71, False), (event, "engine_exit", None, False),
                (event, "engine_exit", 101, True),
                (event, "exit_status", 71, True), (event, "api_exit", 71, True), ("w5_other", "engine_exit", 71, True),
                (event, "child", {"engine_exit": 71}, True))):
            with self.subTest(event=kind, key=key, status=status):
                executor = FakeExecutor(self, events=[{"event": kind, "scenario": "w5", key: status}, cleanup])
                output = Path(f"evidence/runs/{number}")
                if refused:
                    self.refused("nonzero_exit", self.run_scenarios, executor, name, output_dir=output)
                else:
                    self.run_scenarios(executor, name, output_dir=output)

    def commands_accepted(self, name: str, commands: list, *codes: str, child: str | None = None) -> None:
        """A run of the scenario, or of one child of it, with these commands passes, or is refused with the codes."""
        run = self.harness_run(name, children={child: {"commands": commands}} if child else None,
                               **({} if child else {"commands": commands}))
        raw = self.raw_run(name, record=run)
        if codes:
            for code in codes:
                self.refused(code, self.records_of, name, raw)
        else:
            self.records_of(name, raw)

    def test_an_exit_is_allowed_only_to_the_command_that_provokes_it(self) -> None:
        # connection_checks declares four refused statements of the app role and one refused pg_receivewal.
        rules = self.scenario(CHECKS)["expected_nonzero_exits"]["commands"]
        self.assertEqual([(r["command"], r["exit_status"], r.get("max_count", 1)) for r in rules],
                         [("psql", 3, 4), ("pg_receivewal", 1, 1)])
        psql, receiver = map(command_of, rules)
        for command, status, refused in (
                (psql, 3, False), (receiver, 1, False), (["pg_ctl"], 3, True), (["cargo", "x"], 3, True),
                (receiver, 3, True), (psql, 101, True), (psql, 2, True), (None, 3, True), ([], 3, True),
                (["psql"], 3, True), ([*psql, "-q"], 3, True), (psql[:-1], 3, True),
                ([word.replace("app", "migrator") for word in psql], 3, True),
                ([psql[0], *psql[2:], psql[1]], 3, True)):
            record = {"exit_status": status, **({} if command is None else {"command": command})}
            with self.subTest(record):
                self.commands_accepted(CHECKS, [record], *["nonzero_exit"] * refused)

    def test_a_declared_exit_is_allowed_only_as_often_as_declared(self) -> None:
        for name, scenario in ec.load_scenarios(self.catalog, ec.load_universe(self.root), self.root).items():
            exits = scenario.source["expected_nonzero_exits"]
            for rule in exits["commands"]:
                child, count = rule.get("child"), rule.get("max_count", 1)
                failed = {"command": command_of(rule), "exit_status": rule["exit_status"]}
                once = [failed, {**failed, "exit_status": 0}] if rule.get("until_success") else [failed]
                held = [{**TIMED_OUT, "command": command_of(r)} for r in exits["timeouts"] if r.get("child") == child]
                with self.subTest(name, rule=rule):
                    self.commands_accepted(name, once * count + held, child=child)
                    self.commands_accepted(name, once * (count + 1) + held, "allowance_exceeded", child=child)
                    if child:
                        # Another child, or the parent, has none of it.
                        self.commands_accepted(name, once, "nonzero_exit")

    def test_a_wait_for_a_server_is_no_failure(self) -> None:
        start = {"command": ["postgres", "-D", "<run-dir>/primary"], "exit_status": 0}
        down, up = {"command": POLL, "exit_status": 2}, {"command": POLL, "exit_status": 0}
        elsewhere = {**up, "command": [word.replace("25500", "25501") for word in POLL]}
        app = [word.replace("administrator", "app") for word in POLL]
        self.commands_accepted(ISOLATION, [start, up, start, *[down] * 40, up, up])
        for commands in ([down, up], [start, up, down, up], [start, down], [start, *[down] * 3],
                         [start, down, elsewhere], [start, down, start, up], [start, {**down, "exit_status": 3}, up],
                         [start, {**down, "command": app}, {**up, "command": app}],
                         [start, down, up, down, up]):
            with self.subTest(commands):
                self.commands_accepted(ISOLATION, commands, "nonzero_exit")
        # Only a start of a server opens the wait, not another use of the same program.
        for command in ("postgres -D data", "/x/bin/postgres -D data -p 25500 -c fsync=off", "pg_ctl -D data start",
                        "pg_ctl start -D data -w -t 60 -l log"):
            with self.subTest(command):
                self.assertTrue(ec.starts_server({"command": command.split()}))
        for command in ("postgres --version", "postgres -V", "postgres --help", "postgres -?", "postgres",
                        "postgres -D", "postgres -D --version", "postgres -D data --version", "postgres -D data -V",
                        "postgres --single -D data postgres", "postgres -D data -C port", "postgres --check -D data",
                        "postgres --describe-config -D data", "pg_ctl", "pg_ctl --version", "pg_ctl start",
                        "pg_ctl -D data", "pg_ctl -D data status", "pg_ctl -D data stop -m fast -w -t 60",
                        "pg_ctl -D start stop", "pg_ctl -D data start --help", "pg_ctl -D data promote -w -t 15",
                        "pg_ctl -D data initdb", "pg_ctl -D data restart", "initdb -D data", "psql -D data"):
            with self.subTest(command):
                record = {"command": command.split(), "exit_status": 0}
                self.assertFalse(ec.starts_server(record))
                self.assertEqual(ec.excused_commands([record, down, up], (), None, Counter(), "x"), (set(), []))
        self.assertEqual(ec.excused_commands([start, down, up], (), None, Counter(), "x"), ({1}, []))
        for command in ("postgres --version", "pg_ctl -D data status"):
            self.commands_accepted(ISOLATION, [{"command": command.split(), "exit_status": 0}, down, up],
                                   "nonzero_exit")
        for record in (None, {}, {"command": []}, {"command": ["postgres", "-D", 1]}, {"command": ["postgres", 1]}):
            self.assertFalse(ec.starts_server(record))
        # The one wait after a crashed backend, which no server start precedes, is declared.
        self.commands_accepted(COMMITS, [start, down, up, up, down, down, up])
        self.commands_accepted(COMMITS, [up, down, down, up, up, down, up], "allowance_exceeded")
        self.commands_accepted(COMMITS, [up, down, down], "nonzero_exit")
        source = (ROOT / "tests/postgres/harness.py").read_text()
        self.assertIn("self.commands.append(n['command'])\n        log.close()\n        eventually(lambda: self.sql(",
                      source)

    def test_a_product_failure_is_allowed_only_where_it_is_declared(self) -> None:
        name, cleanup = "create_interruptions", {"event": "cleanup_complete", "result": "pass"}
        cut_off = {"kind": "conflict", "message": "operation execution was cut off by a stop", "retryable": True}

        def failed(**changes) -> dict:
            return {"operation": {"kind": "create", "status": "failed", "error": cut_off, **changes}}

        for number, (event, refused) in enumerate((
                ({"event": "w5_successor", "snapshot": failed()}, False),
                ({"event": "w5_successor", "status": "failed", "snapshot": failed()}, False),
                ({"event": "w5_other", "snapshot": failed()}, True),
                ({"event": "w5_successor", "state": failed()}, True),
                ({"event": "w5_successor", "snapshot": failed(status="errored")}, True),
                ({"event": "w5_successor", "snapshot": failed(status=["failed"])}, True),
                # It is that failure only with the error that the test provokes.
                *(({"event": "w5_successor", "snapshot": failed(**change)}, True) for change in (
                    {"error": None}, {"error": {}}, {"error": cut_off["message"]}, {"kind": "delete"},
                    {"error": {**cut_off, "kind": "internal"}}, {"error": {**cut_off, "message": "db error"}})),
                ({"event": "w5_successor", "status": "failed"}, True),
                ({"event": "w5_successor", "status": "failed", "snapshot": {
                    "operation": {"kind": "create", "status": "succeeded"}}}, True))):
            executor, output = FakeExecutor(self, events=[event, cleanup]), Path(f"evidence/runs/{number}")
            with self.subTest(event):
                if refused:
                    self.refused("failed_verdict", self.run_scenarios, executor, name, output_dir=output)
                else:
                    self.run_scenarios(executor, name, output_dir=output)

    def test_a_refused_reply_of_the_probe_needs_its_own_command_and_error(self) -> None:
        def reply(command, error, **more) -> dict:
            return {"event": "result", "command": command, "ok": False, "error": error, **more}

        scenarios = ec.load_scenarios(self.catalog, ec.load_universe(self.root), self.root)
        declared = {name: [(facts["command"], facts["error"]) for facts in scenario.allowed.get(
            (None, "client_observation", "message.ok", "false"), ())] for name, scenario in scenarios.items()}
        declared = {name: replies for name, replies in declared.items() if replies}
        self.assertEqual({name: len(replies) for name, replies in declared.items()}, {
            COMMITS: 2, CHECKS: 8, MESSAGE: 2, "startup_generation_fence": 11, "startup_lock_loss": 5, ISOLATION: 2,
            "single_row_claim_race": 4, "meter_edges": 1, "create_interruptions": 6})
        # Each fragment comes from the product, its dependencies or PostgreSQL.
        source = "".join(path.read_text() for folder in ("src/store", "src/engine", "src/ledger", "src/engine.rs") for path in (
            sorted((ROOT / folder).glob("*.rs")) or [ROOT / folder]))
        outside = {"deadline has elapsed", "no permits available", "db error", "ERROR", "FATAL", "SQLSTATE 28P01",
                   "permission denied for schema store_guard", 'password authentication failed for user "app"',
                   "canceling statement due to statement timeout", "canceling statement due to lock timeout"}
        for name, replies in declared.items():
            for command, error in replies:
                for part in error.split(": "):
                    with self.subTest(name, command=command, part=part):
                        self.assertTrue(part in outside or re.sub(r"got \d$", "got {}", part) in source)
        every = {pair for replies in declared.values() for pair in replies}
        for name, replies in declared.items():
            run = self.harness_run(name)

            def raw(message) -> dict:
                event = {"event": "client_observation", "probe": 0, "message": message}
                return self.raw_run(name, record={**run, "events": [event, *run["events"]]})

            for command, error in replies:
                self.records_of(name, raw(reply(command, error)))
                self.records_of(name, raw(reply(command, error, elapsed_ms=251, at_ns=9)))
                whole = reply(command, error)
                for change in ({"error": ...}, {"command": ...}, {"command": ..., "error": ...}, {"error": None},
                               {"error": ""}, {"error": True}, {"error": [error]}, {"error": {"text": error}},
                               {"error": error + " "}, {"error": error[:-1]}, {"error": "boom: " + error},
                               {"error": "db error: ERROR: relation does not exist"}, {"command": None},
                               {"command": "rollback"}, {"command": command + " 1"}, {"ok": "false"}, {"ok": None},
                               {"ok": 0}, {"passed": False}):
                    message = {key: value for key, value in {**whole, **change}.items() if value is not ...}
                    with self.subTest(name, command=command, change=change):
                        self.refused("failed_verdict", self.records_of, name, raw(message))
            self.refused_raw("failed_verdict", name, raw({"event": "result", "ok": False}))
            # Nor does one scenario have the replies of another, or a command the error of another command.
            commands, errors = ({pair[at] for pair in every} for at in (0, 1))
            for pair in {(command, error) for command in commands for error in errors} - set(replies):
                self.refused("failed_verdict", self.records_of, name, raw(reply(*pair)))

    def test_every_declared_failure_binds_facts_beside_it(self) -> None:
        unbound = []
        for name, scenario in ec.load_scenarios(self.catalog, ec.load_universe(self.root), self.root).items():
            run = self.harness_run(name)
            for rule in scenario.source["expected_failures"]:
                if "event" not in rule:
                    continue
                if "siblings" not in rule:
                    unbound.append((name, rule["event"], rule["field"]))
                    continue
                said = rule["value"] != "false" and rule["value"]

                def raw(facts: dict) -> dict:
                    event = {"event": rule["event"], **nested(rule["field"], said, facts)}
                    return self.raw_run(name, record={**run, "events": [event, *run["events"]]})

                self.records_of(name, raw(rule["siblings"]))
                for key, fact in rule["siblings"].items():
                    rest = {other: value for other, value in rule["siblings"].items() if other != key}
                    for facts in (rest, *({**rest, key: wrong} for wrong in (None, True, "unrelated", [fact], {}))):
                        with self.subTest(name, event=rule["event"], field=rule["field"], facts=facts):
                            with self.assertRaises(ec.CompilerError):
                                self.records_of(name, raw(facts))
        # The arm that this event names had no outcome to return: a fact of the event, and no reply with an error.
        self.assertEqual(unbound, [("create_interruptions", "w5_lock_record_retry", "returned_outcome")])

    @staticmethod
    def check_message_arms(decided: bool = True) -> dict:
        """The events and records of all seven arms of check_message, in the shapes corrections.py and its probe write.

        `decided`: whether the checkout of message_decided passed. It may also be refused at its bound.
        """
        events, records = [], []
        before = {"insert": "0/3056040", "target": "0/3056000", "sent": "0/3056000", "flush": "0/3055FE8",
                  "replay": "0/3055FE8"}

        def result(command: str, error: str | None = None, **value) -> dict:
            said = {"ok": True, "value": value} if error is None else {"ok": False, "error": error}
            return {"event": "result", "command": command, **said, "elapsed_ms": 251, "at_ns": 9}

        def check(kind: str, dispatched: bool = True) -> list[dict]:
            row = ["71", "replicator", "provisiond_sync", "127.0.0.1", "streaming", "sync"]
            own = {"kind": kind, "session": 70, "at_ns": 5}
            return [{"event": "check_target", "target": before["target"], "elapsed_ms": 1, **own},
                    *({"event": "check_observation", "target": before["target"], "observed": [*row, flush],
                       "elapsed_ms": 2, "statement_ms": 1, **own} for flush in (before["flush"], "0/30560B8")),
                    {"event": "check_message_started", **own},
                    {"event": "check_message_finished", "dispatched": dispatched, "elapsed_ms": 9, "dispatched_ms": 4,
                     "reply_ms": 8, "error": None, **own}]

        def timing(kind: str) -> list[dict]:
            keys = ("event", "kind", "elapsed_ms", "statement_ms", "dispatched_ms", "reply_ms", "error")
            return [{key: event[key] for key in keys if key in event} for event in check(kind)]

        def written(kind: str) -> dict:
            return {"wal": [["LogicalMessage", "0", 'non-transactional, prefix "provisiond"; payload (0 bytes): ']],
                    "statements": ["SELECT pg_catalog.pg_logical_emit_message(false, 'provisiond', ''::text, true)"],
                    "timing": timing(kind)}

        def arm(test: str, observed: list[dict], reply: dict, event: dict, **record) -> None:
            events.append({"event": "client_process_started", "pid": 70, "probe": 0, "test_defect": None})
            events.extend({"event": "client_observation", "probe": 0, "message": message}
                          for message in (*observed, reply))
            events.append({"event": test.replace("-", "_"), "result": reply, **event})
            records.append({"test": test, "result": "pass", **record})

        begun, read = result("tx_begin", session=70), result("read", value="deposit-cut")
        arm("partial-record", check("admission"), begun,
            {"before": before, "checkout_seconds": .08, "timing": timing("admission")},
            before=before, elapsed=.08, **written("admission"))
        arm("deposit-cut", check("post_read"), read, {"before": before, "timing": timing("post_read")},
            before=before, **written("post_read"))
        arm("message-ack", check("admission"), begun, {"lag": before["target"], "checkout_seconds": .08},
            target=before["target"], first=before["flush"], elapsed=.08)
        refused = {"event": "check_failed", "kind": "post_read", "session": 70, "deadline": True, "elapsed_ms": 3001,
                   "error": "read-only check deadline: deadline has elapsed", "at_ns": 6}
        arm("message-paused",
            [*check("post_read"), refused, {"event": "destination_discarded", "session": 70, "attempt": 1, "at_ns": 7}],
            result("read", CHECKOUT_DEADLINE), {}, error=CHECKOUT_DEADLINE)
        arm("message-cancelled", check("admission", dispatched=False), begun, {})
        arm("message-decided", check("admission"),
            begun if decided else result("tx_begin", "pool checkout refused before BEGIN: " + CHECKOUT_DEADLINE), {},
            admitted=decided, elapsed_ms=251)
        arm("message-stalled-trace",
            [{"event": "sink_stalled", "stalled": "check_message_started", "stall_ms": 350}, *check("admission")],
            begun, {"before": before, "timing": timing("admission")}, elapsed_ms=90, **written("admission"))
        return {"events": [*events, {"event": "cleanup_complete", "result": "pass", "errors": []}],
                "scenarios": records}

    def test_the_seven_arms_of_check_message_are_accepted_with_the_error_one_provokes(self) -> None:
        # The text is the store's, and the harness asserts it too, with the prefix that only a refused BEGIN adds.
        context = CHECKOUT_DEADLINE.removesuffix(": deadline has elapsed")
        self.assertIn(f'.context("{context}")', (ROOT / "src/store/mod.rs").read_text())
        harness = (ROOT / "tests/postgres/corrections.py").read_text()
        self.assertIn("dict(test='message-paused', result='pass', error=result['error'])", harness)
        self.assertEqual(self.loaded(MESSAGE).record_errors, {"message-paused": CHECKOUT_DEADLINE})
        for number, decided in enumerate((True, False)):
            arms = self.check_message_arms(decided)
            with self.subTest(decided=decided):
                self.assertEqual([record["test"] for record in arms["scenarios"]], self.scenario(MESSAGE)["witnesses"])
                run = {**self.harness_run(MESSAGE), **arms}
                self.records_of(MESSAGE, self.raw_run(MESSAGE, record=run))
                compiled = self.compile_raw(MESSAGE, self.raw_run(MESSAGE, record=run))
                self.assertIn("CNF-389", compiled["evidence_by_item"])
                self.run_scenarios(FakeExecutor(self, **arms), MESSAGE, output_dir=Path(f"evidence/runs/{number}"))

    def test_the_error_of_message_paused_excuses_nothing_else(self) -> None:
        arms = self.check_message_arms()

        def run_of(name: str, test: str, event: dict | None = None, /, **fields) -> dict:
            """The run of `name` with only the fields of one record changed, or one event added."""
            run = self.harness_run(name)
            if name == MESSAGE:
                run.update(arms)
            assert [record["test"] for record in run["scenarios"]].count(test) == 1
            records = [{**record, **fields} if record["test"] == test else record for record in run["scenarios"]]
            return self.raw_run(name, record={
                **run, "scenarios": records, "events": [*([event] if event else []), *run["events"]]})

        paused, provoked = "message-paused", {"error": CHECKOUT_DEADLINE}
        self.records_of(MESSAGE, run_of(MESSAGE, paused))
        for field in ({"error": "read-only check deadline: deadline has elapsed"}, {"error": CHECKOUT_DEADLINE + " "},
                      {"error": "pool checkout refused before BEGIN: " + CHECKOUT_DEADLINE}, {"error": "failed"},
                      {"error": ""}, {"error": True}, {"error": 1}, {"error": [CHECKOUT_DEADLINE]},
                      {"error": {"text": CHECKOUT_DEADLINE}}, {"errors": CHECKOUT_DEADLINE},
                      {"failure": CHECKOUT_DEADLINE}, {"Error": CHECKOUT_DEADLINE}, {"status": "fail"}, {"ok": False}):
            with self.subTest(paused, field=field):
                self.refused("failed_verdict", self.records_of, MESSAGE, run_of(MESSAGE, paused, **field))
        for verdict in ("fail", "failed", "error", CHECKOUT_DEADLINE, None):
            with self.subTest(paused, result=verdict):
                self.refused("scenario_failed", self.records_of, MESSAGE, run_of(MESSAGE, paused, result=verdict))
        self.refused("nonzero_exit", self.records_of, MESSAGE, run_of(MESSAGE, paused, exit_status=1))
        for test in self.scenario(MESSAGE)["witnesses"]:
            if test != paused:
                with self.subTest("another witness", test=test):
                    self.refused("failed_verdict", self.records_of, MESSAGE, run_of(MESSAGE, test, **provoked))
        # In another scenario the error excuses neither its own witnesses nor a record of the same name.
        for name, scenario in ec.load_scenarios(self.catalog, ec.load_universe(self.root), self.root).items():
            if name != MESSAGE:
                self.assertEqual(scenario.record_errors, {}, name)
        for name in (CHECKS, COMMITS, ISOLATION):
            witness = self.scenario(name)["witnesses"][0]
            for fields in (provoked, {"test": paused, **provoked}):
                with self.subTest("another scenario", name=name, fields=fields):
                    self.refused("failed_verdict", self.records_of, name, run_of(name, witness, **fields))
        # The refused reply is allowed in the events of the two arms that provoke it, and only in this scenario.
        prefixed = "pool checkout refused before BEGIN: " + CHECKOUT_DEADLINE
        for event, command, error in (("message_paused", "read", CHECKOUT_DEADLINE),
                                      ("message_decided", "tx_begin", prefixed)):
            reply = {"event": "result", "command": command, "ok": False, "error": error}
            self.records_of(MESSAGE, run_of(MESSAGE, paused, {"event": event, "result": reply}))
            for name, kind, change in (
                    *((MESSAGE, arm, {}) for arm in ("partial_record", "deposit_cut", "message_ack",
                                                     "message_cancelled", "message_stalled_trace")),
                    (CHECKS, event, {}), (ISOLATION, event, {}), (MESSAGE, event, {"ok": "error"}),
                    (MESSAGE, event, {"passed": False})):
                with self.subTest("event", name=name, kind=kind, change=change):
                    test = paused if name == MESSAGE else self.scenario(name)["witnesses"][0]
                    self.refused("failed_verdict", self.records_of, name, run_of(
                        name, test, {"event": kind, "result": {**reply, **change}}))
            # It is that reply only with the command and the whole error that the harness asserts or records.
            changes = (
                *({"command": other} for other in ("read", "tx_begin", "rollback", "read 1901", "", None, ...)
                  if other != command),
                *({"error": other} for other in (
                    CHECKOUT_DEADLINE, prefixed, "db error: ERROR: relation does not exist", "deadline has elapsed",
                    error + " ", error.upper(), "", None, True, [error], {"text": error}, ...) if other != error),
                {"command": ..., "error": ...}, {"command": ..., "Command": command},
                {"error": ..., "detail": {"error": error}},
                # Only the boolean false is the declared reply, whatever stands beside it.
                *({"ok": said, **beside} for said in ("false", "False", " false ", None, 0, 0.0, -1, "", "no", [], {},
                                                      [False], {"ok": True})
                  for beside in ({}, {"command": "wrong"}, {"error": "boom"}, {"command": "wrong", "error": "boom"})),
                {"ok": False, "command": "wrong", "error": "boom"}, {"OK": "false"}, {"read_ok": None})
            for change in changes:
                changed = {key: value for key, value in {**reply, **change}.items() if value is not ...}
                with self.subTest("reply", event=event, change=change):
                    self.refused("failed_verdict", self.records_of, MESSAGE, run_of(
                        MESSAGE, paused, {"event": event, "result": changed}))
            # The arm's own event is held to it too, and by the whole validator.
            for change in ({"command": "rollback"}, {"error": "db error: ERROR: relation does not exist"},
                           {"ok": "false"}, {"ok": None}, {"ok": 0}):
                with self.subTest("whole validator", event=event, change=change):
                    refused = self.check_message_arms(decided=False)
                    [own] = [e for e in refused["events"] if e["event"] == event]
                    self.assertEqual({key: own["result"][key] for key in reply}, reply)
                    own["result"] = {**own["result"], **change}
                    self.refused_raw("failed_verdict", MESSAGE, self.raw_run(
                        MESSAGE, record={**self.harness_run(MESSAGE), **refused}))
        # The whole validator and the artifact, which lists only names and results, refuse the same.
        self.refused_raw("failed_verdict", MESSAGE, run_of(MESSAGE, "partial-record", **provoked))
        self.refused_raw("scenario_failed", MESSAGE, run_of(MESSAGE, paused, result="fail"))
        self.refused_artifact("failed_verdict", MESSAGE, scenarios=[
            {"test": test, "result": "pass", **(provoked if test == paused else {})}
            for test in self.scenario(MESSAGE)["witnesses"]])

    def test_a_timed_out_command_needs_a_declaration(self) -> None:
        # w7_lossy_late_poll holds a poll until its time limit, so the whole phase always records one there.
        self.assertIn(ec.TIMEOUT_REASON, (ROOT / "tests/postgres/harness.py").read_text())
        self.run_scenarios(FakeExecutor(self), PROMOTION)
        held = next(e["manifest"]["commands"] for e in self.harness_run(PROMOTION)["events"]
                    if e.get("scenario") == LATE_POLL)
        late = held[-1]
        self.assertEqual({**late, "command": ["psql"]}, TIMED_OUT)
        wrong = [held[0], {**TIMED_OUT, "command": ["pg_ctl"]}]
        for number, (code, scenario, changes) in enumerate((
                ("failed_verdict", ISOLATION, {"commands": [TIMED_OUT]}),
                # Of the parent, or of a child that provokes none, though the declared one is there too.
                ("failed_verdict", PROMOTION, {"commands": [TIMED_OUT]}),
                ("failed_verdict", PROMOTION, {"children": {"w7_ordinary": {"commands": [TIMED_OUT]}}}),
                ("failed_verdict", PROMOTION, {"children": {"w7_ordinary": {"commands": wrong}}}),
                # Of another command in the declared child, beside the declared one or in its place.
                ("failed_verdict", PROMOTION, {"children": {LATE_POLL: {"commands": [*held, wrong[1]]}}}),
                ("missing_fault", PROMOTION, {"children": {LATE_POLL: {"commands": wrong}}}),
                ("missing_fault", PROMOTION, {"children": {LATE_POLL: {"commands": held[:1]}}}),
                # Of the same program with other arguments, and the declared one twice.
                ("failed_verdict", PROMOTION, {"children": {LATE_POLL: {"commands": [*held, TIMED_OUT]}}}),
                ("missing_fault", PROMOTION, {"children": {LATE_POLL: {"commands": [TIMED_OUT]}}}),
                ("allowance_exceeded", PROMOTION, {"children": {LATE_POLL: {"commands": [*held, late]}}}),
                *(("failed_verdict", PROMOTION, {"children": {LATE_POLL: {"commands": [{**late, **change}]}}})
                  for change in ({"reason": "lost"}, {"result": "fail"}, {"exit_status": 101}, {"failures": ["x"]})))):
            with self.subTest(code, scenario=scenario, changes=changes):
                self.refused(code, self.run_scenarios, FakeExecutor(self, **changes), scenario,
                             output_dir=Path(f"evidence/runs/{number}"))

    def test_the_whole_phase_needs_every_child(self) -> None:
        manifest = self.run_scenarios(FakeExecutor(self), PROMOTION)
        self.assertIn("CNF-295", self.compile(manifest)["evidence_by_item"])
        run = self.harness_run(PROMOTION)
        children = [e for e in run["events"] if e["event"] == ec.CHILD_EVENT]
        others = [e for e in run["events"] if e["event"] != ec.CHILD_EVENT]
        inventory = next(e for e in others if e["event"] == ec.INVENTORY_EVENT)
        rest = [e for e in others if e is not inventory]
        first = children[0]
        trace = {"event": ec.TRACE_EVENT, "scenario": "w7_ordinary"}
        for number, (code, events) in enumerate((
                ("child_inventory", rest), ("missing_fault", others), ("child_inventory", others),
                ("child_inventory", [*others, *children[1:]]), ("child_inventory", [*others, *children[:-1]]),
                ("child_inventory", [*others, *children, first]), ("child_inventory", [*others, *reversed(children)]),
                ("child_inventory", [*rest, *children]), ("child_inventory", [*others, inventory, *children]),
                ("child_inventory", [*rest, {**inventory, "observed": inventory["observed"][1:]}, *children]),
                *((code, [*others, {**first, **change}, *children[1:]]) for code, change in (
                    ("child_inventory", {"manifest": {}}), ("child_inventory", {"scenario": "w7_other"}),
                    ("nonzero_exit", {"exit_status": 1}), ("child_inventory", {"exit_status": None}))),
                *((code, [*others, {**first, "manifest": {**first["manifest"], **change}}, *children[1:]])
                  for code, change in (
                      ("scenario_failed", {"result": "fail"}), ("commit_mismatch", {"implementation_commit": OTHER}),
                      ("dirty_tree", {"source_dirty": True}), ("scenario_failed", {"events": [trace]}),
                      ("child_inventory",
                      {"events": [e for e in first["manifest"]["events"] if e["event"] != ec.TRACE_EVENT]}),
                      ("child_inventory", {"scenarios": []}), ("failed_verdict", {"verdict": "failed"}),
                      ("failed_verdict", {"scenarios": [{"test": "w7_ordinary", "result": "fail"}]}),
                      ("nonzero_exit", {"commands": [{"command": ["pg_ctl"], "exit_status": 3}]}))))):
            with self.subTest(code, number=number):
                self.refused_run(code, FakeExecutor(self, events=events), PROMOTION, ignore=manifest,
                                 output_dir=Path(f"evidence/runs/{number}"))
        # A scenario that declares no children may not record any.
        self.refused_run("child_inventory", FakeExecutor(self, events=[*rest, first]), ISOLATION, ignore=manifest,
                         output_dir=Path("evidence/runs/other"))

    def test_a_childs_own_record_is_held_to_the_rule_of_the_runs_scenarios(self) -> None:
        name = "w7_ordinary"
        passing = {"test": name, "result": "pass"}

        def raw(record: dict) -> dict:
            return self.raw_run(PROMOTION, record=self.harness_run(PROMOTION, children={name: {"scenarios": [record]}}))

        for field in ({}, {"exit_status": 0}, {"passed": True}, {"passed": 3}, {"errors": 0}, {"status": "pass"},
                      {"operation_status": "failed"}, {"not_run": "engine retry and production alarm arms"}):
            with self.subTest(field):
                self.records_of(PROMOTION, raw({**passing, **field}))
        self.compile_raw(PROMOTION, raw(passing))
        silent = {"test": name}
        bad = (("scenario_failed", silent), ("scenario_failed", {**silent, "passed": True}),
               ("scenario_failed", {**silent, "exit_status": 0}), ("scenario_failed", {**silent, "status": "pass"}),
               *(("failed_verdict", {**passing, **field}) for field in (
                   {"passed": 0}, {"passed": False}, {"errors": True}, {"errors": 1}, {"status": "pending"},
                   {"status": None}, {"outcome": "cancelled"}, {"cleanup_ok": None}, {"engine_state": "failed"},
                   {"operation_status": "pass"}, {"operation_status": "pending"}, {"operation_status": None},
                   {"not_run": "test_a"}, {"not_run": "2 tests skipped"}, {"not_run": True})),
               *(("nonzero_exit", {**passing, "exit_status": status}) for status in (None, False, 1, 75, "0")))
        for code, record in bad:
            with self.subTest(code, record=record):
                self.refused(code, self.records_of, PROMOTION, raw(record))
        for code, record in (("scenario_failed", silent), ("failed_verdict", {**passing, "passed": 0}),
                             ("failed_verdict", {**passing, "errors": True}),
                             ("nonzero_exit", {**passing, "exit_status": None}),
                             ("failed_verdict", {**passing, "status": "pending"})):
            with self.subTest("whole validator", record=record):
                self.assertIn(f"child '{name}': scenarios[0]", self.refused_raw(code, PROMOTION, raw(record)))
        # An exit status that the catalog declares for the record of a child is the only one it may hold.
        scenario = dataclasses.replace(self.unchanged(PROMOTION), record_exits={name: 75})
        for status, accepted in ((75, True), (0, False), (1, False), (None, False), (75.0, False)):
            with self.subTest("declared", status=status):
                run = raw({**passing, "exit_status": status})["record"]
                found = ec.child_issues(run, scenario, self.head, SPEC, "x", Counter())
                self.assertEqual(not found, accepted, found)

    def test_commit_lifecycle_runs_with_its_declared_controls(self) -> None:
        manifest = self.run_scenarios(FakeExecutor(self), COMMITS)
        compiled = self.compile(manifest)
        self.assertIn("CNF-296", compiled["evidence_by_item"])
        self.assertIn("CNF-296", compiled["required_first"]["partial_named"])
        artifact = json.loads((manifest.parent / f"{COMMITS}.json").read_text())
        self.assertNotIn("DB-10", [record["test"] for record in artifact["scenarios"]])
        self.assertEqual(artifact["non_passing"], self.loaded(COMMITS).non_passing_records)

        passed = [{"test": name, "result": "pass"} for name in self.scenario(COMMITS)["witnesses"]]
        control, warning, not_run = self.loaded(COMMITS).non_passing_records
        for number, (code, records) in enumerate((
                ("undeclared_record", passed), ("undeclared_record", [*passed, control, warning]),
                ("undeclared_record", [*passed, control, control, warning, not_run]),
                ("undeclared_record", [*passed, {**control, "exit_status": 1}, warning, not_run]),
                ("undeclared_record", [*passed, {**control, "result": "pass"}, warning, not_run]),
                ("undeclared_record", [*passed, control, warning, {**not_run, "result": "fail"}]),
                ("scenario_failed", [*passed, control, warning, not_run, {"test": "DB-08", "result": "not run"}]),
                ("scenario_failed", [*passed, control, warning, not_run, {**control, "test": "other-control"}]),
                ("scenario_failed", [{"test": "DB-01", "result": "not run"}, *passed[1:], control, warning, not_run]),
                ("witness_mismatch", [*passed[1:], control, warning, not_run]))):
            with self.subTest(number=number):
                self.refused_run(code, FakeExecutor(self, scenarios=records), COMMITS,
                                 output_dir=Path(f"evidence/runs/{number}"), ignore=manifest)

    def test_no_other_field_of_a_declared_control_may_contradict_it(self) -> None:
        control, warning, not_run = self.loaded(COMMITS).non_passing_records
        # The records as the harness writes them.
        source = (ROOT / "tests/postgres/scenarios.py").read_text()
        self.assertIn("dict(test='retention-defect-control',result='expected negative demonstration',exit_status=42,\n"
                      "                         assertion='original write checkout retained',establishes=", source)
        self.assertIn("dict(test='DB-10',result='not run',reason='full capacity/saturation/retry/recovery is W8')",
                      source)
        real = {
            "control": {**control, "assertion": "original write checkout retained",
                        "establishes": "exact same green retention assertion detects original-checkout loss after "
                                       "observed SyncRep"},
            "warning": {**warning, "assertion": "replication warning must not acknowledge",
                        "diagnostic": {"event": "driver_notice", "severity": "WARNING", "sqlstate": "01000",
                                       "message": "canceling the wait for synchronous replication and terminating "
                                                  "connection due to administrator command",
                                       "detail": "The transaction has already committed locally, but might not have "
                                                 "been replicated to the standby."},
                        "establishes": "actual driver warning plus COMMIT completion; intentional defect fails exact "
                                       "assertion"},
            "not_run": {**not_run, "reason": "full capacity/saturation/retry/recovery is W8"},
        }
        run = self.harness_run(COMMITS)
        passed = [record for record in run["scenarios"] if record["result"] == "pass"]

        def run_of(**changes) -> dict:
            records = [{**record, **changes.get(name, {})} for name, record in real.items()]
            return self.raw_run(COMMITS, record={**run, "scenarios": [*passed, *records]})

        self.records_of(COMMITS, run_of())
        self.compile_raw(COMMITS, run_of())
        for good in ({"cleanup_status": "pass"}, {"passed": 1}, {"errors": []}, {"operation_status": "failed"},
                     {"not_run": "product business workflows and alarms"}):
            for name in real:
                with self.subTest(name, good=good):
                    self.records_of(COMMITS, run_of(**{name: good}))
        for bad in ({"cleanup_status": "pending"}, {"cleanup_status": None}, {"cleanup_status": ec.NEGATIVE},
                    {"status": "pending"}, {"status": ec.NOT_RUN}, {"outcome": False}, {"passed": 0}, {"passed": None},
                    {"ok": "false"}, {"success": False}, {"errors": True}, {"error": "boom"}, {"failures": 1},
                    {"not_run": True}, {"operation_status": "pending"}, {"operation_status": None}):
            for name in real:
                with self.subTest(name, bad=bad):
                    self.refused("failed_verdict", self.records_of, COMMITS, run_of(**{name: bad}))
        self.refused("nonzero_exit", self.records_of, COMMITS, run_of(control={"cleanup_exit_status": 42}))
        self.refused("nonzero_exit", self.records_of, COMMITS, run_of(control={"exit_status": 42.0}))
        self.refused_raw("failed_verdict", COMMITS, run_of(control={"cleanup_status": "pending"}))

    def test_inherited_report_paths_never_reach_a_journey(self) -> None:
        kept = self.outside / "kept.json"
        kept.write_text("kept")
        executor = FakeExecutor(self)
        manifest = self.run_scenarios(executor, RESTART, CANARY)
        self.assertEqual(kept.read_text(), "kept")
        seen = []
        for (_, env), name in zip(executor.calls, (RESTART, CANARY)):
            self.assertEqual({key for key in env if key.startswith("PROVISIOND_")},
                             {*ec.REQUIRED_ENVIRONMENT, *ec.BUILD_ENVIRONMENT,
                              "PROVISIOND_RESTART_REPORT", "PROVISIOND_DRILL_REPORT"})
            for variable in ec.REPORT_VARIABLES:
                path = Path(env[variable])
                self.assertTrue(path.is_relative_to(self.outside / "private"), path)
                self.assertEqual(path.exists(), path.name == REPORT_FILES[name])
                seen.append(path)
        self.assertEqual(len(set(seen)), 4)
        self.head = commit(self.root)
        # The canary's own words for a path without a result are among the contradictions.
        words = "fail or not run"
        paths, cases = map(self.journey_report(RESTART).get, ("paths", "cases"))
        self.assertIn(f"dict(outcome='{words}')", (ROOT / "tests/postgres/test_canary_drill.py").read_text())
        self.assertIn({"outcome": words}, CONTRADICTIONS)
        for number, report in enumerate((
                {"result": "fail"}, {"cases": {**cases, "upgrade": "not run"}}, {"cases": {**cases, "upgrade": words}},
                {"clean_tree": False},
                *({"paths": {**paths, "mid_sweep": {**paths["mid_sweep"], **bad}}} for bad in CONTRADICTIONS),
                *({"deep": [[{"y": [bad]}]]} for bad in CONTRADICTIONS))):
            with self.subTest(report), self.assertRaises(ec.CompilerError):
                self.run_scenarios(FakeExecutor(self, report=report), RESTART,
                                   output_dir=Path(f"evidence/runs/{number}"))
            self.assertFalse((self.root / f"evidence/runs/{number}").exists())
        self.assertTrue(manifest.exists())

    def test_no_scenario_sees_the_output_of_an_earlier_one(self) -> None:
        """A journey records an unfiltered `git status --porcelain`, as its source says, so nothing may be there."""
        for name in REPORT_FILES:
            source = (ROOT / "tests/postgres" / self.scenario(name)["command"].split()[-1]).read_text()
            self.assertIn("clean_tree=git('status', '--porcelain') == ''", source)
        seen, stages = [], set()

        def look() -> None:
            seen.append(git(self.root, "status", "--porcelain", "--untracked-files=all"))
            stages.update(path for path in temporary.iterdir() if path.name.startswith("provisiond-evidence-stage-"))
            executor.report = {"clean_tree": seen[-1] == ""}

        temporary = self.outside / "tmp"
        temporary.mkdir()
        executor = FakeExecutor(self, side_effect=look)
        with unittest.mock.patch.object(tempfile, "tempdir", str(temporary)):
            manifest = self.run_scenarios(executor, CANARY, RESTART, ISOLATION)
            self.assertEqual(seen, ["", "", ""])
            self.assertEqual({p.name for p in manifest.parent.iterdir()}, {"manifest.json", "compiled.json", *(
                f"{name}{end}" for name in (CANARY, RESTART, ISOLATION) for end in (".json", ".raw.json"))})
            self.assertEqual(len(self.compile(manifest)["compiled_evidence"]), 3)
            # An earlier run's files would make a journey report a dirty tree, so it does not start. Others may.
            calls = len(executor.calls)
            self.refused_run("dirty_tree", executor, CANARY, ignore=manifest, output_dir=Path("evidence/runs/second"))
            self.assertEqual(len(executor.calls), calls)
            self.run_scenarios(executor, ISOLATION, output_dir=Path("evidence/runs/third"))
            self.head = commit(self.root)
            # The second of two scenarios fails, its report is dirty, or the end of the run is refused.
            failed = FakeExecutor(self, status=lambda name: int(name == RESTART))
            dirty = FakeExecutor(self, report={"clean_tree": False})
            for code, broken in (("nonzero_exit", failed), ("dirty_tree", dirty)):
                self.refused(code, self.run_scenarios, broken, CANARY, RESTART, output_dir=Path("evidence/runs/fourth"))
                self.assertEqual(git(self.root, "status", "--porcelain"), "")
            for name in ("validate_artifact", "compile_evidence"):
                broken = unittest.mock.patch.object(ec, name, side_effect=ec.fail("scenario_failed", "x"))
                selected = [self.loaded(CANARY)]
                with broken, self.assertRaises(ec.CompilerError):
                    ec.run_scenarios(selected, repo_root=self.root, scenarios_path=self.catalog, spec_commit=SPEC,
                                     environment=self.environment, executor=FakeExecutor(self),
                                     output_dir=Path("evidence/runs/fourth"))
                self.assertEqual(git(self.root, "status", "--porcelain"), "", name)
                self.assertFalse((self.root / "evidence/runs/fourth").exists())
            self.assertEqual([*temporary.iterdir()], [])
        self.assertEqual(len(stages), 2)
        with unittest.mock.patch.object(tempfile, "tempdir", str(self.root / "evidence")):
            self.refused("missing_environment", self.run_scenarios, FakeExecutor(self), CANARY,
                         output_dir=Path("evidence/runs/fifth"))

    def test_dirty_or_moving_tree_is_refused(self) -> None:
        self.refused_run("commit_mismatch", FakeExecutor(self, side_effect=lambda: commit(self.root)))
        self.head = git(self.root, "rev-parse", "HEAD").strip()
        stray = self.root / "stray.txt"
        self.refused_run("dirty_tree", FakeExecutor(self, side_effect=stray.touch),
                         output_dir=Path("evidence/runs/second"))
        executor = FakeExecutor(self)
        self.refused_run("dirty_tree", executor, output_dir=Path("evidence/runs/third"))
        stray.unlink()
        # A catalog kept elsewhere may not differ from the one in the tested commit.
        self.catalog.rename(self.outside / "catalog.json")
        self.catalog = self.outside / "catalog.json"
        self.edit_scenario(ISOLATION, title="another title")
        git(self.root, "checkout", "--", ".")
        self.refused_run("catalog_drift", executor, output_dir=Path("evidence/runs/fourth"))
        self.assertEqual(executor.calls, [])

    def test_output_and_environment_are_checked_before_running(self) -> None:
        executor = FakeExecutor(self)
        for output in ("docs/run", "evidence/runs", "evidence/other", str(self.outside / "run")):
            self.refused_run("invalid_path", executor, output_dir=Path(output))
        for name in ec.REQUIRED_ENVIRONMENT:
            self.refused_run("missing_environment", executor, environment={**self.environment, name: ""})
        inside = {**self.environment, "PROVISIOND_HARNESS_ROOT": str(self.root / "private")}
        self.refused_run("missing_environment", executor, environment=inside)
        self.assertEqual(executor.calls, [])

    def test_real_executor_reports_status_and_enforces_the_timeout(self) -> None:
        logs = self.outside / "out", self.outside / "err"
        env = {"PATH": os.environ.get("PATH", "")}
        command = [sys.executable, "-c", "import sys; print('x'); sys.exit(3)"]
        self.assertEqual(ec.execute(command, self.root, env, *logs, 60), 3)
        self.assertEqual(logs[0].read_text(), "x\n")
        self.refused("scenario_failed", ec.execute, [sys.executable, "-c", "import time; time.sleep(60)"],
                     self.root, env, *logs, 1)

    def test_selection(self) -> None:
        scenarios = ec.load_scenarios(self.catalog, ec.load_universe(self.root), self.root)
        self.assertEqual((ec.select_scenarios(scenarios, everything=True), len(scenarios)),
                         ([*scenarios.values()], SCENARIO_COUNT))
        self.assertEqual([s.id for s in ec.select_scenarios(scenarios, names=[COMMITS])], [COMMITS])
        self.assertIn(COMMITS, [s.id for s in ec.select_scenarios(scenarios, lifecycle="crash_and_failover")])
        chosen = ec.select_scenarios(scenarios, lifecycle="orphan_cleanup")
        self.assertEqual({s.lifecycle_class for s in chosen}, {"orphan_cleanup"})
        self.refused("invalid_arguments", ec.select_scenarios, scenarios)
        self.refused("invalid_arguments", ec.select_scenarios, scenarios, names=[CANARY], everything=True)
        self.refused("unknown_scenario", ec.select_scenarios, scenarios, names=["unlisted"])
        self.refused("invalid_lifecycle", ec.select_scenarios, scenarios, lifecycle="unlisted")

    def test_dry_run_lists_and_executes_nothing(self) -> None:
        for args in (("run", "--dry-run"), ("--dry-run", "run"), ("plan",), ("--plan",), ("run", "--all", "--dry-run")):
            status, out, _ = self.cli(*args)
            self.assertEqual((status, out.count("  - Command: ")), (0, SCENARIO_COUNT), args)
        status, out, _ = self.cli("run", "--dry-run", "--class", "termination", "--json")
        plan = json.loads(out)
        self.assertEqual((status, plan["executed"]), (0, False))
        self.assertEqual({s["lifecycle_class"] for s in plan["scenarios"]}, {"termination"})
        self.assertEqual(self.cli("run")[0], 1)
        self.assertFalse((self.root / "evidence/runs").exists())


class Regeneration(RepoCase):
    def docs(self) -> dict[str, str]:
        return {name: (self.root / name).read_text() for name in (ec.OPEN_ITEMS, ec.LAUNCH_GATE)}

    def test_partial_run_of_a_named_item_changes_nothing(self) -> None:
        before = self.docs()
        manifest = self.manifest(self.entry())
        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--check")[0], 0)
        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--write")[0], 0)
        self.assertEqual(self.docs(), before)

    def test_partial_runs_move_open_and_cited_items_to_partial(self) -> None:
        before = self.compile()
        self.assertIn("CNF-310", before["required_first"]["partial_cited"])
        self.assertIn("CNF-385", before["added_since_sort"]["unrecorded"])
        self.assertEqual({ec.load_universe(self.root).map_status(c) for c in ("CNF-310", "CNF-385")},
                         {"implemented"})
        gate = self.docs()[ec.LAUNCH_GATE]
        # One open item gets a claim too: the map names it as implemented, and a run shows an arm.
        path = self.root / ec.CONFORMANCE_MAP
        edit(path, "| CNF-310 (subset) |", "| CNF-344, CNF-310 (subset) |")
        scenario = self.scenario(BILLING)
        claim = next(c for c in scenario["partial_claims"] if c["id"] == "CNF-310")
        self.edit_scenario(BILLING, partial_claims=[*scenario["partial_claims"], {**claim, "id": "CNF-344"}])
        self.head = commit(self.root)
        manifest = self.manifest(self.entry(BILLING))
        status, _, err = self.cli("regenerate", "--manifest", manifest, "--check")
        self.assertEqual((status, "error[stale_docs]" in err), (1, True), err)
        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--write")[::2], (0, ""))

        after, counts = self.docs(), before["counts"]
        # The map still says implemented, so its column does too. The run is recorded in a list of its own.
        self.assertRegex(after[ec.OPEN_ITEMS], r"(?m)^\| \[CNF-385\]\(.* \| implemented \|$")
        self.assertTrue(after[ec.OPEN_ITEMS].endswith(f"`implemented`.\n\n{ec.ADDED_SHOWN_HEADING}\n\nCNF-385.\n"))
        universe = ec.load_universe(self.root)
        self.assertEqual({cid: universe.map_status(cid) for cid in universe.added}, universe.added)
        self.assertEqual((universe.added_shown, universe.added_states["CNF-385"]), (("CNF-385",), "partial"))
        named = counts["partial_named"] + 2
        self.assertIn(f"a recorded run shows some of it | {named} |", after[ec.OPEN_ITEMS])
        self.assertIn(f"or for a requirement it cites | {counts['unrecorded'] - 1} |", after[ec.OPEN_ITEMS])
        # Partial runs close nothing, so the gate keeps its open counts.
        self.assertEqual(after[ec.LAUNCH_GATE], gate)
        for options in ({"manifest": manifest}, {}):
            compiled = self.compile(**options)
            self.assertTrue({"CNF-344", "CNF-310"} <= set(compiled["required_first"]["partial_named"]))
            self.assertFalse({"CNF-344", "CNF-310"} & {
                *compiled["required_first"]["partial_cited"], *compiled["required_first"]["unrecorded"]})
            self.assertIn("CNF-385", compiled["added_since_sort"]["partial"])
            self.assertEqual(compiled["counts"], compiled["documented_counts"])
        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--check")[0], 0)
        self.assertEqual(self.check()[0], 0)

    def test_the_regenerated_documents_are_compared_with_the_runs(self) -> None:
        manifest = self.manifest(self.entry(BILLING))
        real = ec.regenerate_docs
        self.addCleanup(setattr, ec, "regenerate_docs", real)
        for code, old, new in (("count_mismatch", f"{ec.ADDED_SHOWN_HEADING}\n\nCNF-385.\n", ""),
                               ("status_drift", "own order | implemented |", "own order | partial |"),
                               ("count_mismatch", "CNF-310,", "")):
            def spoiled(*args):
                texts = real(*args)
                before_lists, heading, lists = texts[ec.OPEN_ITEMS].partition(ec.LIST_HEADINGS["partial_named"])
                self.assertEqual(lists.count(old), 1)
                return {**texts, ec.OPEN_ITEMS: before_lists + heading + lists.replace(old, new)}
            ec.regenerate_docs = spoiled
            before = self.docs()
            status, _, err = self.cli("regenerate", "--manifest", manifest, "--write")
            self.assertEqual((status, f"error[{code}]" in err, self.docs()), (1, True, before), err)
        # Unchanged documents agree with each other, but not with a run that shows a whole item.
        self.make_whole()
        manifest = self.whole_manifest()
        ec.regenerate_docs = lambda current, *_: current
        self.assertIn("required_first", self.refused(
            "count_mismatch", ec.plan_regeneration, repo_root=self.root, scenarios_path=self.catalog,
            manifest_path=self.root / manifest, expected_commit=None))

    def test_a_partial_run_of_an_added_item_leaves_the_maps_state(self) -> None:
        before = self.docs()
        name, other = BILLING, "orphan_key_cleanup_and_binding"  # claims CNF-385, and CNF-387
        entries = [self.entry(name, claims=["CNF-385"]), self.entry(other, claims=["CNF-387"])]
        self.assertEqual(self.cli("regenerate", "--write", "--manifest", self.manifest(*entries))[::2], (0, ""))
        self.assertEqual(self.docs()[ec.OPEN_ITEMS],
                         before[ec.OPEN_ITEMS] + f"\n{ec.ADDED_SHOWN_HEADING}\n\nCNF-385, CNF-387.\n")
        self.assertEqual(self.docs()[ec.LAUNCH_GATE], before[ec.LAUNCH_GATE])
        # When the map says demonstrated, a partial run writes that state, and still counts as partial.
        self.make_added_whole()
        manifest = self.manifest(self.entry("pay_first_and_spend_ceilings", claims=["CNF-378"]))
        self.edit_catalog(whole_items=[])
        self.head = commit(self.root)
        manifest = self.manifest(self.entry("pay_first_and_spend_ceilings", claims=["CNF-378"]))
        self.assertEqual(self.cli("regenerate", "--write", "--manifest", manifest)[::2], (0, ""))
        universe = ec.load_universe(self.root)
        self.assertEqual((universe.added["CNF-378"], universe.added_states["CNF-378"]), ("demonstrated", "partial"))
        self.assertEqual(universe.added_shown, ("CNF-378", "CNF-385", "CNF-387"))
        self.assertIn("and 16 of the 16 added since", self.docs()[ec.LAUNCH_GATE])
        self.assertEqual(self.compile(manifest)["counts"], self.compile()["counts"])

    def test_one_arm_cannot_close_an_item(self) -> None:
        before = self.docs()
        self.make_whole()
        manifest = self.manifest(self.entry())
        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--write")[0], 0)
        self.assertEqual(self.docs(), before)
        self.assertIn("204 of the 204 required first", self.docs()[ec.LAUNCH_GATE])

    def test_write_and_check_round_trip(self) -> None:
        self.make_whole()
        before, tested = self.docs(), self.head
        manifest = self.whole_manifest()
        status, diff, _ = self.cli("regenerate", "--manifest", manifest)
        self.assertEqual((status, self.docs()), (0, before))
        self.assertIn("+| Demonstrated as a whole | 1 |", diff)
        status, _, err = self.cli("regenerate", "--manifest", manifest, "--check")
        self.assertEqual((status, "error[stale_docs]" in err, self.docs()), (1, True, before))

        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--write")[0], 0)
        after = self.docs()
        self.assertIn("### Demonstrated as a whole\n\nCNF-298.\n\n### Partial, named by the map\n",
                      after[ec.OPEN_ITEMS])
        self.assertIn("| **Not demonstrated as a whole** | **203** |", after[ec.OPEN_ITEMS])
        self.assertIn("the map says that of\n1.", after[ec.OPEN_ITEMS])
        self.assertIn("| Open items today | 203 of the 204 required first, and 16 of the 16", after[ec.LAUNCH_GATE])
        self.assertIn("Not met. 1 item is demonstrated as a whole.", after[ec.LAUNCH_GATE])
        for cid in ec.OWNER_GATED_REAL_ACCOUNT_ITEMS:
            self.assertNotRegex("".join(after.values()), rf"\b{cid}\b")
        compiled = self.compile(manifest)
        self.assertEqual(compiled["owner_gated_real_account_items"], list(ec.OWNER_GATED_REAL_ACCOUNT_ITEMS))
        self.assertEqual(compiled["counts"], compiled["documented_counts"])

        # Once committed, the run's own commit is passed. Without the run the documents overstate.
        commit(self.root)
        options = ("--manifest", manifest, "--expected-commit", tested)
        self.assertEqual(self.cli("regenerate", *options, "--check")[0], 0)
        self.assertEqual(self.check(*options)[0], 0)
        self.assertIn("error[count_regression]", self.check()[2])

        # A run of one arm takes the whole-item claim back, byte for byte.
        manifest = self.manifest(self.entry(ISOLATION, self.artifact(
            implementation_commit=tested)))
        self.assertEqual(self.cli("regenerate", *options, "--write")[0], 0)
        self.assertEqual(self.docs(), before)

    def test_whole_run_of_an_added_item_updates_its_state_and_the_gate(self) -> None:
        self.make_added_whole()
        self.assertIn("CNF-378: implemented", self.check()[2])
        manifest = self.manifest(self.entry("pay_first_and_spend_ceilings"))
        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--write")[::2], (0, ""))
        after = self.docs()
        self.assertRegex(after[ec.OPEN_ITEMS], r"(?m)^\| \[CNF-378\]\(.* \| demonstrated \|$")
        self.assertIn("204 of the 204 required first, and 15 of the 16 added since", after[ec.LAUNCH_GATE])
        self.assertEqual(self.compile(manifest)["added_since_sort"]["demonstrated"], ["CNF-378"])

    def test_regenerate_refuses_without_a_valid_run(self) -> None:
        self.make_whole()
        before = self.docs()
        for code, entries, arguments in (
                ("invalid_arguments", [], ()),
                ("no_evidence", [], ("--manifest", self.outside / "manifest.json")),
                ("invalid_arguments", [self.entry()], ("--manifest", self.outside / "manifest.json", "--check"))):
            self.manifest(*entries)
            status, _, err = self.cli("regenerate", "--write", *arguments)
            self.assertEqual((status, f"error[{code}]" in err, self.docs()), (1, True, before))
        failed = self.manifest(self.entry(ISOLATION, self.artifact(result="fail")))
        self.assertEqual((self.cli("regenerate", "--write", "--manifest", failed)[0], self.docs()), (1, before))
        manifest = self.manifest(self.entry())
        edit(self.root / ec.LAUNCH_GATE, "204 of the 204 required", "200 of the 204 required")
        drifted = self.docs()
        status, _, err = self.cli("regenerate", "--write", "--manifest", manifest)
        self.assertEqual((status, "error[count_mismatch]" in err, self.docs()), (1, True, drifted))

    def test_failed_write_restores_both_documents(self) -> None:
        self.make_whole()
        before = self.docs()
        manifest = self.whole_manifest()
        real, calls = os.replace, []

        def replace(source, target) -> None:
            calls.append(target)
            if len(calls) == 2:
                raise PermissionError
            real(source, target)

        ec.os.replace = replace
        try:
            status, _, err = self.cli("regenerate", "--write", "--manifest", manifest)
        finally:
            ec.os.replace = real
        self.assertEqual((status, "error[write_failed]" in err, self.docs()), (1, True, before))
        self.assertEqual(list((self.root / "docs").glob(".*")), [])


if __name__ == "__main__":
    unittest.main()
