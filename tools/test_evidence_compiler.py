#!/usr/bin/env python3
"""Tests of the evidence compiler: each refusal has one negative control beside a passing run."""

from __future__ import annotations

import ast
from collections import Counter
import contextlib
import copy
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
BILLING = "billing_payables_and_alarms"  # claims CNF-309, CNF-310 and CNF-385, all `implemented` in the map
RESTART = "startup_wait_and_restart_journeys"
CHECKS = "connection_checks"  # claims CNF-56 and CNF-365
EPISODES = "termination_episodes"
PROMOTION = "recovery_promotion_and_close"  # all of W7: one child for each case
LATE_POLL = "w7_lossy_late_poll"  # the child that holds a poll until its time limit
MULTI_PROVIDER = "multi_provider_selection"  # a journey of the harness, whose manifest holds its report
REPORT_FILES = {CANARY: "canary-drill-report.json", RESTART: "restart-journey-report.json"}


def git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=Example", "-c", "user.email=example@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True).stdout


def commit(root: Path) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "fixture")
    return git(root, "rev-parse", "HEAD").strip()


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert text.count(old) == 1, (path.name, text.count(old), old)
    path.write_text(text.replace(old, new))


def nested(field: str, value) -> dict:
    """The smallest object with `value` at a field path of the catalog, where [] stands for one list item."""
    for part in reversed(field.replace("[]", ".[]").split(".")):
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
        """The case lists and the W5 and W6 case handlers, as the harness itself builds them on import."""
        script = "import json, w5, w6, w7, journey; print(json.dumps({" \
                 "**{m.__name__: list(m.CASES) for m in (w5, w6, w7, journey)}, " \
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
        for link in re.findall(r"\]\(\.\./(evidence/[^)#]+)", (ROOT / ec.CONFORMANCE_MAP).read_text()):
            (cls.template / link).parent.mkdir(parents=True, exist_ok=True)
            tests = {"evidence/w4/final-workflow.json": ["W4-overload-new-and-lost-reply-old-key"],
                     "evidence/w6/final-w6.json": ["w6_episodes"]}.get(link, [])
            (cls.template / link).write_text(json.dumps({"scenarios": [{"test": t, "result": "pass"} for t in tests]}))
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
        exits, failures = scenario["expected_nonzero_exits"], scenario["expected_failures"]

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
                    {"event": r["event"], **nested(r["field"], r["value"] != "false" and r["value"])}
                    for r in mine(failures)), *events, {"event": "cleanup_complete", "result": "pass"}],
                "scenarios": records, **fields}

        names = scenario["child_scenarios"]
        events = [{"event": ec.CHILD_EVENT, "scenario": child, "exit_status": 0, "manifest": {
            **manifest(child, [{"test": child, "result": "pass"}], [{"event": ec.TRACE_EVENT, "scenario": child}]),
            **(children or {}).get(child, {})}} for child in names]
        if names:
            events.append({"event": ec.INVENTORY_EVENT, "required": names, "observed": names})
        records = [
            *({"test": test, "result": "pass"} for test in names or scenario["witnesses"]),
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
        """The map now says CNF-377 is demonstrated and links evidence, and the catalog marks it whole."""
        path = self.root / ec.CONFORMANCE_MAP
        lines = path.read_text().split("\n")
        for number, line in enumerate(lines):
            if line.startswith("|") and "CNF-377" in line.split("|")[1] and line.endswith("| implemented |"):
                cells = line.removesuffix("| implemented |").rstrip("| ")
                lines[number] = f"{cells} [run](../evidence/w3-final-core.json) | demonstrated |"
        path.write_text("\n".join(lines))
        scenario = self.scenario("pay_first_and_spend_ceilings")
        claim = next(c for c in scenario["partial_claims"] if c["id"] == "CNF-377")
        self.edit_catalog(whole_items=[{"id": "CNF-377", "arms": [
            {"requirement": "CNF-377", "map_arm": claim["map_arm"], "scenario": scenario["id"],
             "witnesses": claim["witnesses"]}]}])
        self.head = commit(self.root)


class RealRepository(unittest.TestCase):
    def test_documented_counts(self) -> None:
        compiled = ec.compile_evidence(repo_root=ROOT)
        self.assertEqual(compiled["counts"], compiled["documented_counts"])
        self.assertEqual(compiled["counts"], {
            "required_first_total": 213, "simulator_provable_required_first": 213, "owner_gated_real_account": 5,
            "owner_gated_overlap_with_required_first": 0, "demonstrated": 0, "partial": 157, "partial_named": 31,
            "partial_cited": 126, "unrecorded": 56, "added_since_sort_total": 12, "added_since_sort_demonstrated": 0,
            "added_since_sort_partial": 2, "added_since_sort_unrecorded": 10,
        })
        self.assertEqual(compiled["excluded_multi_account_items"], ["CNF-383", "CNF-384"])

    def test_known_map_drift_is_exactly_what_the_real_map_has(self) -> None:
        universe = ec.load_universe(ROOT)
        self.assertEqual(sorted((f.subject, f.rows) for f in universe.map_drift), sorted(ec.EXISTING_MAP_DRIFT.items()))
        self.assertEqual({f.issue["code"] for f in universe.map_drift}, {"unlinked_demonstrated", "status_drift"})
        # Three W5 rows link their evidence in the sentence under their table.
        for cid, arm in (("CNF-299", "w5_retained_checkouts"), ("CNF-365", "w5_connection_check"),
                         ("CNF-367", "w5_generation_record")):
            row = ec.map_row(cid, arm, universe, "test")
            self.assertEqual((row.status, row.linked, "../evidence/" in row.text), ("demonstrated", True, False))

    def test_cnf_389_is_known_and_claimed_on_its_seven_arms(self) -> None:
        compiled = ec.compile_evidence(repo_root=ROOT)
        self.assertEqual(compiled["map_only_items"]["CNF-389"], "implemented")
        scenarios = ec.load_scenarios(ec.default_scenarios_path(ROOT), ec.load_universe(ROOT), ROOT)
        self.assertEqual(len(scenarios["connection_check_message"].partial["CNF-389"]), 7)

    def test_every_record_is_made_by_the_scenarios_own_command(self) -> None:
        scenarios = ec.load_scenarios(ec.default_scenarios_path(ROOT), ec.load_universe(ROOT), ROOT)
        self.assertEqual(len(scenarios), 32)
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
            self.assertEqual({w for w, test in witnesses.items() if ec.row_names(row, test, ROOT)}, {name})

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
        self.assertEqual(scenarios.whole_items, {})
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
            shutil.copy(ROOT / "tools/evidence_scenarios.json", self.catalog)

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
        self.assertIn("claims it on line 56", self.refused("invalid_claim", self.compile, manifest))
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
        self.assertIn("'ENG-08' serves lines 56 and 221", self.refused("duplicate_claim", self.compile))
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
                        re.sub(r"\[W3 core\]\([^)]*\)", "W3 core", row)):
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
            shutil.copy(ROOT / "tools/evidence_scenarios.json", self.catalog)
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
                       {"expected_failures": [{"event": "x", "value": "failed"}]}, {"expected_failures": None}):
            self.edit_scenario(COMMITS, **change)
            self.refused("invalid_schema", self.compile)
            shutil.copy(ROOT / "tools/evidence_scenarios.json", self.catalog)
        self.edit_scenario(CANARY, allowed_non_target_not_run=[{"test": "x", "reason": "x"}])
        self.refused("invalid_schema", self.compile)

    def test_underlying_run_record_is_required(self) -> None:
        self.refused_artifact("missing_raw_record", raw_record=...)
        self.refused_artifact("missing_raw_record", raw_record=None)
        data = self.artifact()
        for change in ({"kind": "unittest log"}, {"sha256": "0" * 63}, {"result": "fail"}, {"exit_status": None},
                       {"clean_tree": False}, {"implementation_commit": OTHER}, {"specification_commit": OTHER},
                       {"records": 2}, {"path": f"evidence/runs/{ISOLATION}.json"}):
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
        shutil.copy(ROOT / "tools/evidence_scenarios.json", self.catalog)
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
        for name, old, new in (
                (ec.LAUNCH_GATE, "213 of the 213 required first", "212 of the 213 required first"),
                (ec.LAUNCH_GATE, "12 of the 12 added since", "11 of the 12 added since"),
                (ec.LAUNCH_GATE, "No item is demonstrated as a whole.", "1 item is demonstrated as a whole."),
                (ec.OPEN_ITEMS, "a recorded run shows some of it | 31 |", "a recorded run shows some of it | 30 |"),
                (ec.OPEN_ITEMS, "the map says that of\nnone.", "the map says that of\n2."),
                (ec.OPEN_ITEMS, "## The 213 required first", "## The 214 required first"),
                (ec.OPEN_ITEMS, "CNF-1, CNF-2, CNF-3,", "CNF-1, CNF-2,")):
            with self.subTest(new):
                text = (self.root / name).read_text()
                edit(self.root / name, old, new)
                status, _, err = self.check()
                self.assertEqual((status, "error[count_mismatch]" in err), (1, True), err)
                (self.root / name).write_text(text)

    def test_status_drift_from_the_map_is_reported(self) -> None:
        open_items = self.root / ec.OPEN_ITEMS
        text = open_items.read_text()
        # CNF-8, which the map does not name, listed as named; and CNF-55, which it does, listed as open.
        edit(open_items, "CNF-21, CNF-55, CNF-56, CNF-57, CNF-84,", "CNF-21, CNF-8, CNF-56, CNF-57, CNF-84,")
        edit(open_items, "\nCNF-8, CNF-9,", "\nCNF-55, CNF-9,")
        self.assertIn("CNF-8:", self.refused("status_drift", self.compile))
        open_items.write_text(text)
        edit(open_items, "\nCNF-8, CNF-9,", "\nCNF-56, CNF-9,")
        self.refused("duplicate_cnf", self.compile)
        open_items.write_text(text)
        # The state in the map is the map's: a run cannot change it, and an unbuilt item has none.
        for old, new, cid in (("own order | implemented |", "own order | partial |", "CNF-385"),
                              ("own order | implemented |", "own order | demonstrated |", "CNF-385"),
                              ("five paths | partial |", "five paths | demonstrated |", "CNF-386"),
                              ("paid and delivered | not implemented |", "paid and delivered | partial |", "CNF-375")):
            edit(open_items, old, new)
            self.assertIn(f"{cid}: ", self.refused("status_drift", self.compile))
            open_items.write_text(text)
        # What a run shows of an added item is listed apart, for a built item only.
        for cid, code in (("CNF-385", None), ("CNF-375", "status_drift"), ("CNF-1", "parse_error"),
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
        self.assertEqual((status, out, err.count("error[unlinked_demonstrated]")), (1, "", 2), err)
        self.assertIn("'CNF-55 (stop lever arms)'", err)
        status, out, _ = self.check()
        self.assertEqual((status, out.count("tolerated: "), "check: pass" in out), (0, 5, True))
        # The option tolerates the known rows only.
        path = self.root / ec.CONFORMANCE_MAP
        text = path.read_text()
        row = next(line for line in text.split("\n") if line.startswith("| CNF-298 "))
        path.write_text(text.replace(row, re.sub(r"\[W3 core\]\([^)]*\)", "W3 core", row)))
        status, _, err = self.check()
        self.assertEqual((status, err.count("error[")), (1, 1), err)
        self.assertIn("'CNF-298' is demonstrated, but links no evidence file", err)
        # A second row with the first cell of a tolerated one is a new finding: a copy, or one that says something else.
        known = next(line for line in text.split("\n") if line.startswith("| CNF-55 (stop lever arms) |"))
        cells = known.strip("| ").split(" | ")
        other = "| " + " | ".join([cells[0], *cells[1:3], "another arm, never recorded", *cells[4:]]) + " |"
        third = other.replace("another arm", "a third arm")
        for added, count in ((other, 1), (f"{other}\n{third}", 2)):
            path.write_text(text.replace(known, f"{known}\n{added}"))
            self.assertEqual(self.cli("check")[2].count("error[unlinked_demonstrated]"), 2 + count)
            status, out, err = self.check()
            self.assertEqual((status, out, err.count("error[unlinked_demonstrated]")), (1, "", count), err)
            self.assertIn("'CNF-55 (stop lever arms)' is demonstrated, but links no evidence file", err)
        # A copy also makes the catalog's claim on that row ambiguous.
        path.write_text(text.replace(known, f"{known}\n{known}"))
        self.assertEqual(self.check()[2].count("error[map_mismatch]"), 1)
        drift = ec.load_universe(self.root).map_drift
        self.assertEqual([i["code"] for i in ec.untolerated(drift)], ["unlinked_demonstrated"])
        # So is another row in the place of the tolerated one, and a second row behind a tolerated item.
        path.write_text(text.replace(known, other))
        self.assertEqual(self.check()[2].count("error["), 1)
        ranged = next(line for line in text.split("\n") if "selected CNF-21\N{EN DASH}24/158" in line)
        path.write_text(text.replace(ranged, f"{ranged}\n{ranged}"))
        self.assertEqual(self.check()[2].count("error[status_drift]"), 3)
        path.write_text(text)
        # So does a table whose closing sentence no longer links the evidence.
        path.write_text(text)
        edit(path, "Each demonstrated row above references [final W5](../evidence/w5/final-w5.json).", "Final W5.")
        self.assertEqual(self.check()[2].count("error[unlinked_demonstrated]"), 3)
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
        universe = ec.load_universe(self.root)
        for cid in ("CNF-21", "CNF-22", "CNF-23", "CNF-24"):
            self.assertIn("selected CNF-21", universe.rows_for(cid)[-1].text)
        # Only that range names the three, so without it they are no longer ahead of open-items.
        edit(self.root / ec.CONFORMANCE_MAP, "selected CNF-21\N{EN DASH}24/158", "selected CNF-21/158")
        self.assertEqual({finding.subject for finding in ec.load_universe(self.root).map_drift},
                         ec.EXISTING_MAP_DRIFT.keys() - {"CNF-22", "CNF-23", "CNF-24"})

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
        failed = {"operation": {"status": "failed"}}
        for number, (event, refused) in enumerate((
                ({"event": "w5_successor", "snapshot": failed}, False),
                ({"event": "w5_other", "snapshot": failed}, True),
                ({"event": "w5_successor", "state": failed}, True),
                ({"event": "w5_successor", "snapshot": {"operation": {"status": "errored"}}}, True),
                ({"event": "w5_successor", "snapshot": {"operation": {"status": ["failed"]}}}, True))):
            executor, output = FakeExecutor(self, events=[event, cleanup]), Path(f"evidence/runs/{number}")
            with self.subTest(event):
                if refused:
                    self.refused("failed_verdict", self.run_scenarios, executor, name, output_dir=output)
                else:
                    self.run_scenarios(executor, name, output_dir=output)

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

    def test_inherited_report_paths_never_reach_a_journey(self) -> None:
        kept = self.outside / "kept.json"
        kept.write_text("kept")
        executor = FakeExecutor(self)
        manifest = self.run_scenarios(executor, RESTART, CANARY)
        self.assertEqual(kept.read_text(), "kept")
        seen = []
        for (_, env), name in zip(executor.calls, (RESTART, CANARY)):
            self.assertEqual({key for key in env if key.startswith("PROVISIOND_")},
                             {*ec.REQUIRED_ENVIRONMENT, "PROVISIOND_RESTART_REPORT", "PROVISIOND_DRILL_REPORT"})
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
        self.assertEqual((ec.select_scenarios(scenarios, everything=True), len(scenarios)), ([*scenarios.values()], 32))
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
            self.assertEqual((status, out.count("  - Command: ")), (0, 32), args)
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
        self.assertTrue({"CNF-309", "CNF-310"} <= set(before["required_first"]["partial_cited"]))
        self.assertIn("CNF-385", before["added_since_sort"]["unrecorded"])
        self.assertEqual({ec.load_universe(self.root).map_status(c) for c in ("CNF-309", "CNF-310", "CNF-385")},
                         {"implemented"})
        gate = self.docs()[ec.LAUNCH_GATE]
        # One open item gets a claim too: the map names it as implemented, and a run shows an arm.
        path = self.root / ec.CONFORMANCE_MAP
        edit(path, "| CNF-309, CNF-310, CNF-311 (subset) |", "| CNF-1, CNF-309, CNF-310, CNF-311 (subset) |")
        scenario = self.scenario(BILLING)
        claim = next(c for c in scenario["partial_claims"] if c["id"] == "CNF-309")
        self.edit_scenario(BILLING, partial_claims=[*scenario["partial_claims"], {**claim, "id": "CNF-1"}])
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
        named = counts["partial_named"] + 3
        self.assertIn(f"a recorded run shows some of it | {named} |", after[ec.OPEN_ITEMS])
        self.assertIn(f"or for a requirement it cites | {counts['unrecorded'] - 1} |", after[ec.OPEN_ITEMS])
        # Partial runs close nothing, so the gate keeps its open counts.
        self.assertEqual(after[ec.LAUNCH_GATE], gate)
        for options in ({"manifest": manifest}, {}):
            compiled = self.compile(**options)
            self.assertTrue({"CNF-1", "CNF-309", "CNF-310"} <= set(compiled["required_first"]["partial_named"]))
            self.assertFalse({"CNF-1", "CNF-309", "CNF-310"} & {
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
                               ("count_mismatch", " CNF-309,", "")):
            def spoiled(*args):
                texts = real(*args)
                self.assertEqual(texts[ec.OPEN_ITEMS].count(old), 1)
                return {**texts, ec.OPEN_ITEMS: texts[ec.OPEN_ITEMS].replace(old, new)}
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
        manifest = self.manifest(self.entry("pay_first_and_spend_ceilings", claims=["CNF-377"]))
        self.edit_catalog(whole_items=[])
        self.head = commit(self.root)
        manifest = self.manifest(self.entry("pay_first_and_spend_ceilings", claims=["CNF-377"]))
        self.assertEqual(self.cli("regenerate", "--write", "--manifest", manifest)[::2], (0, ""))
        universe = ec.load_universe(self.root)
        self.assertEqual((universe.added["CNF-377"], universe.added_states["CNF-377"]), ("demonstrated", "partial"))
        self.assertEqual(universe.added_shown, ("CNF-377", "CNF-385", "CNF-387"))
        self.assertIn("and 12 of the 12 added since", self.docs()[ec.LAUNCH_GATE])
        self.assertEqual(self.compile(manifest)["counts"], self.compile()["counts"])

    def test_one_arm_cannot_close_an_item(self) -> None:
        before = self.docs()
        self.make_whole()
        manifest = self.manifest(self.entry())
        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--write")[0], 0)
        self.assertEqual(self.docs(), before)
        self.assertIn("213 of the 213 required first", self.docs()[ec.LAUNCH_GATE])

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
        self.assertIn("| **Not demonstrated as a whole** | **212** |", after[ec.OPEN_ITEMS])
        self.assertIn("the map says that of\n1.", after[ec.OPEN_ITEMS])
        self.assertIn("| Open items today | 212 of the 213 required first, and 12 of the 12", after[ec.LAUNCH_GATE])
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
        self.assertIn("CNF-377: implemented", self.check()[2])
        manifest = self.manifest(self.entry("pay_first_and_spend_ceilings"))
        self.assertEqual(self.cli("regenerate", "--manifest", manifest, "--write")[::2], (0, ""))
        after = self.docs()
        self.assertRegex(after[ec.OPEN_ITEMS], r"(?m)^\| \[CNF-377\]\(.* \| demonstrated \|$")
        self.assertIn("213 of the 213 required first, and 11 of the 12 added since", after[ec.LAUNCH_GATE])
        self.assertEqual(self.compile(manifest)["added_since_sort"]["demonstrated"], ["CNF-377"])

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
        edit(self.root / ec.LAUNCH_GATE, "213 of the 213 required", "200 of the 213 required")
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
