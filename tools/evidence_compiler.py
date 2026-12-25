#!/usr/bin/env python3
"""Pre-pilot conformance evidence: scenario runner, fail-closed compiler and doc regeneration.

The checklist universe comes from docs/open-items.md, docs/launch-gate.md, docs/conformance-map.md
and spec-lock.json, and drift between them is reported. tools/evidence_scenarios.json lists the
simulator scenarios. It alone decides which CNF items a run may claim and which passing tests the
recorded run must contain; a manifest can narrow a claim but never widen one. One scenario only ever
shows arms of an item. An item counts as demonstrated as a whole only through the catalog's
`whole_items`, when passing runs cover every conformance-map row that names it.

  plan        list the scenarios without running anything
  run         run scenarios on a clean tree and record a manifest under evidence/
  compile     validate a manifest and print the coverage as JSON
  report      the same, as Markdown
  check       validate everything and compare with the documented counts or a baseline
  regenerate  rewrite the counts, item lists and states in docs/ from a validated manifest

`check` fails on a map row that says demonstrated without linking an evidence file, and on an item
whose map status is ahead of docs/open-items.md. --allow-existing-map-drift tolerates only the
findings listed in EXISTING_MAP_DRIFT, and still prints them.

The five real-account items need a live provider account. No simulator scenario may claim them.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
import functools
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Any
import unicodedata
from urllib.parse import unquote


SCHEMA_VERSION = 3

APPROVED_LIFECYCLE_CLASSES = (
    "payment_and_funding",
    "provisioning",
    "crash_and_failover",
    "billing_quarantine_and_solvency",
    "termination",
    "orphan_cleanup",
    "ledger_audit",
)

# ADR-0049 / OVR-20 reason (c): assertions requiring a real provider account or
# live provider API that a simulator cannot satisfy.
OWNER_GATED_REAL_ACCOUNT_ITEMS = ("CNF-147", "CNF-180", "CNF-181", "CNF-182", "CNF-321")
OWNER_GATED_SET = frozenset(OWNER_GATED_REAL_ACCOUNT_ITEMS)

OPEN_ITEMS = "docs/open-items.md"
LAUNCH_GATE = "docs/launch-gate.md"
CONFORMANCE_MAP = "docs/conformance-map.md"
SPEC_LOCK = "spec-lock.json"
CATALOG = "tools/evidence_scenarios.json"
RUNS_PREFIX = "evidence/runs/"

CNF_RE = re.compile(r"\bCNF-\d+[a-z]?\b")
CNF_EXACT_RE = re.compile(r"CNF-\d+[a-z]?")
HEX40_RE = re.compile(r"[0-9a-f]{40}")
HEX64_RE = re.compile(r"[0-9a-f]{64}")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_]*")

Issue = dict[str, str]


class CompilerError(ValueError):
    """Fail-closed validation or parsing error carrying structured diagnostics."""

    def __init__(self, issues: list[Issue]) -> None:
        self.issues = list(issues)
        super().__init__("; ".join(f"[{i['code']}] {i['detail']}" for i in self.issues))


def issue(code: str, detail: str) -> Issue:
    return {"code": code, "detail": detail}


def fail(code: str, detail: str) -> CompilerError:
    return CompilerError([issue(code, detail)])


def cnf_sort_key(cid: str) -> tuple[int, str]:
    match = re.fullmatch(r"CNF-(\d+)([a-z]?)", cid)
    return (int(match[1]), match[2]) if match else (10**9, cid)


def cnf_sorted(ids: Iterable[str]) -> list[str]:
    return sorted(ids, key=cnf_sort_key)


def default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_scenarios_path(repo_root: Path) -> Path:
    return repo_root / CATALOG


# --- Strict input -----------------------------------------------------------------------------


def read_text(path: Path, label: str) -> str:
    if not path.is_file():
        raise fail("missing_file", f"{label} does not exist")
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise fail("unreadable_file", f"{label}: {type(exc).__name__}") from None


def parse_json_object(text: str, label: str) -> dict[str, Any]:
    """Parse one JSON object, refusing duplicate keys, NaN/Infinity and any other root."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise fail("duplicate_json_key", f"{label}: duplicate object key {key!r}")
            result[key] = value
        return result

    def constant(name: str) -> Any:
        raise fail("invalid_json", f"{label}: {name} is not JSON")

    try:
        data = json.loads(text, object_pairs_hook=unique, parse_constant=constant)
    except CompilerError:
        raise
    except (ValueError, RecursionError) as exc:
        raise fail("invalid_json", f"{label}: {exc}") from None
    if not isinstance(data, dict):
        raise fail("invalid_schema", f"{label}: the root must be a JSON object, got {json_type(data)}")
    return data


def json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    names = {dict: "object", list: "array", str: "string", int: "number", float: "number"}
    return names.get(type(value), type(value).__name__)


def load_json_object(path: Path, label: str) -> dict[str, Any]:
    return parse_json_object(read_text(path, label), label)


def check_keys(obj: Any, required: set[str], optional: set[str], label: str) -> None:
    if not isinstance(obj, dict):
        raise fail("invalid_schema", f"{label}: expected an object, got {json_type(obj)}")
    missing, unknown = sorted(required - set(obj)), sorted(set(obj) - required - optional)
    if missing or unknown:
        raise fail("invalid_schema", f"{label}: missing fields {missing}, unknown fields {unknown}")


def string_list(value: Any, label: str, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise fail("invalid_schema", f"{label}: expected a list of non-empty strings")
    if not value and not allow_empty:
        raise fail("invalid_schema", f"{label}: the list is empty")
    repeated = sorted({v for v in value if value.count(v) > 1})
    if repeated:
        raise fail("duplicate_claim", f"{label}: repeated entries {repeated}")
    return value


def repo_path(raw: Any, field_name: str, repo_root: Path, *, prefix: str) -> tuple[str, Path]:
    """The canonical repo-relative name and resolved path of an existing file under `prefix`."""
    if not isinstance(raw, str) or not raw.strip():
        raise fail("invalid_path", f"{field_name}: expected a non-empty repo-relative path")
    posix = PurePosixPath(raw)
    if "\\" in raw or re.match(r"[A-Za-z]:|~|file:", raw) or posix.is_absolute() or ".." in posix.parts:
        raise fail("private_path", f"{field_name}: {raw!r} is absolute, private or leaves the repository")
    root = repo_root.resolve()
    resolved = (root / posix).resolve()
    if not resolved.is_relative_to(root):
        raise fail("private_path", f"{field_name}: {raw!r} escapes the repository root")
    canonical = resolved.relative_to(root).as_posix()
    if not posix.as_posix().startswith(prefix) or not canonical.startswith(prefix):
        raise fail("invalid_path", f"{field_name}: expected a path under {prefix!r}, got {raw!r}")
    if not resolved.is_file():
        raise fail("missing_file", f"{field_name}: evidence file {raw!r} does not exist")
    return canonical, resolved


# --- Private data -----------------------------------------------------------------------------

# The HTTP routes that the simulators and the API serve and that evidence/ names. Every other
# absolute path is refused, whatever its first directory is.
ROUTE_RE = re.compile(
    r"/(?:control|inspect|search|enumerate|get|order|offers|constraints|delete|cancel|settlements"
    r"|keys(?:/(?:list|delete))?|health|healthz|metrics)/?"
    r"|/v1/(?:machines|deposits|enrol|operations|providers|provider-accounts|tenants|episodes|abuse-cases"
    r"|address-resolution|balance|recovery)(?:/[\w{}:-]+)*/?"
)
# What stands for a directory in published text: the harness's own placeholders, and a route's {name}.
PLACEHOLDER_RE = re.compile(r"<(?:run-dir|repo|redacted|loopback)>|(?<=/)\{\w+\}")
# A slash that starts a path: anywhere but inside a word or a relative path, or before an SQL comment's star.
ABSOLUTE_PATH_RE = re.compile(r"(?<![\w./*~])/(?!\*\s)[^\s\"'<>|,;()\[\]?#]+")
URL_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://([^\s/?#\"'<>]*)([^\s\"'<>]*)")
USER_HOST_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@([^\W_][\w.-]*)")
PUBLIC_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "example.com", "example.invalid"})
# host=x, PGHOST=x, hostname: x and --host x name a host whatever it looks like.
NAMED_HOST_RE = re.compile(
    r"(?:host(?:name|addr)?\s*=\s*|(?<![A-Za-z0-9])host(?:name|addr)?(?::\s*|(?<=--host)\s+))"
    r"[\"']?(\[?[\w.:-]*\w\]?)", re.I)
HOST_KEY_RE = re.compile(r"(?:^|_)host(?:_?name|_?addr)?$", re.I)
# A dotted name is a host, in any case of letters, unless it is one of the names below. A name with an
# underscore is an identifier. A label holds letters and digits of any script, and the last one may be in its
# ASCII form, xn--.
DOTTED_NAME_RE = re.compile(
    r"(?<![\w.@*-])(?:[^\W_]|-)+(?:\.(?:[^\W_]|-)+)*\.(xn--[a-z0-9-]+|[^\W\d_]{2,})(?![\w*-]|\.\w)", re.I)
# Endings that no top-level domain has. With one stem before it, such a name is a file: manifest.json.
FILE_SUFFIXES = frozenset({
    "bash", "conf", "crt", "csv", "err", "html", "json", "jsonl", "log", "lock", "nix", "out", "patch", "pem", "pid",
    "sock", "sql", "stderr", "stdout", "toml", "txt", "yaml", "yml",
})
# Endings that a host may have too. They name a file only below a directory, as in tests/postgres/w7.py.
SOURCE_SUFFIXES = frozenset({"gz", "lean", "md", "py", "rs", "service", "sh", "tar"})
# The files of the repository's root that a harness manifest names alone.
ROOT_FILES = frozenset({"AGENTS.md", "README.md", "Cargo.toml", "Cargo.lock"})
# What else is written with a dot, each name whole: the tables that committed evidence names, the call in the
# harness's timeout reason, and the fields of an event that the catalog names. Any other name is a host.
CODE_NAMES = frozenset({
    "fixture.destinations", "provisiond.commitments", "provisiond.enrolments", "provisiond.machines",
    "provisiond.operations", "provisiond.tenants",
    "subprocess.run",
    "message.ok", "reply.status", "result.ok", "views.detail.status", "views.list.status",
    "after.operation.status", "before.operation.status", "original.operation.status", "prior.operation.status",
    "snapshot.operation.status", "state.operation.status",
})
IPV4_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?!\d|\.\d)")
FIXTURE_LOOPBACK = str(ipaddress.IPv4Address(0x7F000001))
ARCHIVED_LOOPBACK = "<loopback>"
IPV6_RE = re.compile(r"(?<![\w:.])[0-9a-f:]*:[0-9a-f]*:[0-9a-f:.]*(?!\w)", re.I)
PRIVATE_PATTERNS = (
    ("a filesystem path in a flag", re.compile(r"(?<![\w-])-{1,2}[A-Za-z]+/[^\s/]+/")),
    ("a doubled-slash path", re.compile(r"(?:^|[\s\"'=(,])//[^\s/]")),
    ("a home directory path", re.compile(r"(?<![\w~])~[\w.-]*(?:/|$)|\$\{?HOME\b")),
    ("a file URL", re.compile(r"\bfile:", re.I)),
    ("a drive path", re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")),
    ("a network share path", re.compile(r"\\\\[\w.-]+\\")),
    ("a path that leaves its directory", re.compile(r"(?:^|[\s\"'=:(,/\\])\.\.(?:[/\\]|$)")),
    ("a private host name", re.compile(
        r"(?<![\w.-])(?!example\.invalid(?![\w-]|\.\w))[\w-]+(?:\.[\w-]+)*"
        r"\.(?:ts\.net|local|lan|internal|home\.arpa|test|example|invalid)(?![\w-]|\.\w)", re.I)),
    ("a credential file", re.compile(
        r"(?:^|[\s/\"'=])(?:\.ssh|\.aws|\.gnupg|\.kube|\.netrc|\.pgpass|\.env)(?![\w-])"
        r"|\bid_(?:rsa|dsa|ecdsa|ed25519)\b|\b(?:credentials|auth)\.json\b")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("a credential", re.compile(
        r"\bgh[pousr]_\w{20,}|\bgithub_pat_\w{20,}|\bAKIA[0-9A-Z]{16}\b|\btskey-[\w-]+|\bnsec1\w{20,}"
        r"|\bsk-[\w-]{20,}|\bBearer\s+[\w.~+/-]{16,}|://[^\s/:@]+:[^\s/@]+@", re.I)),
)
REDACTED = "<redacted>"
SECRET_KEY_RE = re.compile(r"(?:^|_)(?:password|passwd|secret|api_key|private_key|access_token|auth_token)$", re.I)


def is_local_address(text: str) -> bool:
    """Whether an address names only the machine it is read on. Anything unparsable does not."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def is_public_host(host: str) -> bool:
    return host.lower().removeprefix("[").removesuffix("]") in PUBLIC_HOSTS


def is_file_name(name: str, suffix: str, below: bool) -> bool:
    """Whether a dotted name is a file's. `below`: it follows a slash, so it is part of a relative path."""
    one_stem = name.count(".") == 1 or below and name.endswith((".raw.json", ".auto.conf"))
    return name in ROOT_FILES or name == name.lower() and one_stem and (
        suffix in FILE_SUFFIXES or below and suffix in SOURCE_SUFFIXES)


def url_host(authority: str) -> str:
    """The host of a URL's authority. Anything with a user in it stays whole, and so is never public."""
    return re.sub(r":\d*$", "", authority)


def plain_letters(text: str) -> str:
    """Text as a resolver reads a name: compatible forms and the dots of other scripts folded, no combining marks."""
    if text.isascii():
        return text
    folded = unicodedata.normalize("NFKC", text).replace("\N{IDEOGRAPHIC FULL STOP}", ".")
    return "".join(char for char in folded if not unicodedata.category(char).startswith("M"))


def network_reason(text: str) -> str | None:
    for match in URL_RE.finditer(text):
        if match[1].lower() != "file" and not is_public_host(url_host(match[2])):
            return "a URL of a real host"
    for match in NAMED_HOST_RE.finditer(text):
        if not is_public_host(match[1]) and not is_public_host(url_host(match[1])):
            return "a host name"
    for match in DOTTED_NAME_RE.finditer(text):
        below = text[:match.start()].endswith("/")
        if not is_file_name(match[0], match[1], below) and match[0] not in CODE_NAMES and not (
                is_public_host(match[0])):
            return "a host name"
    for match in USER_HOST_RE.finditer(text):
        # A 40-digit commit after the sign is a source pin, not a host.
        if not HEX40_RE.fullmatch(match[1]) and not is_public_host(match[1]):
            return "a user and host name"
    if any(all(int(part) < 256 for part in match[0].split(".")) and not is_local_address(match[0])
           for match in IPV4_RE.finditer(text)):
        return "a host address"
    for match in IPV6_RE.finditer(text):
        try:
            address = ipaddress.ip_address(match[0].rstrip("."))
        except ValueError:
            continue
        if not (address.is_loopback or address.is_unspecified):
            return "a host address"
    return None


@functools.lru_cache(maxsize=65536)
def private_reason(text: str) -> str | None:
    """Why `text` must not be published, or None. Percent-encoded text is read decoded too."""
    candidates = [text]
    while len(candidates) < 8 and (decoded := unquote(candidates[-1])) != candidates[-1]:
        candidates.append(decoded)
    if unquote(candidates[-1]) != candidates[-1]:
        return "text encoded too many times"
    for candidate in map(plain_letters, candidates):
        for reason, pattern in PRIVATE_PATTERNS:
            if pattern.search(candidate):
                return reason
        reason = network_reason(candidate)
        if reason:
            return reason
        # What is left of a URL is its path: a route on a loopback host, anything on an example host.
        routes = URL_RE.sub(lambda m: "" if url_host(m[2]).lower().startswith("example.") else " " + m[3], candidate)
        for match in ABSOLUTE_PATH_RE.finditer(PLACEHOLDER_RE.sub("x", routes)):
            if not ROUTE_RE.fullmatch(match[0].rstrip(".:!")):
                return "an absolute filesystem path"
    return None


def scan_private(obj: Any, location: str) -> list[Issue]:
    """Every private string in the keys and values of a JSON value. Details never echo the text."""
    if isinstance(obj, str):
        reason = private_reason(obj)
        return [issue("private_path", f"{location}: contains {reason}")] if reason else []
    found: list[Issue] = []
    if isinstance(obj, dict):
        for number, (key, value) in enumerate(obj.items()):
            reason = private_reason(key)
            if reason:
                found.append(issue("private_path", f"{location}: key number {number + 1} contains {reason}"))
            child = f"{location}.<key {number + 1}>" if reason else f"{location}.{key}"
            if SECRET_KEY_RE.search(key) and isinstance(value, str) and value not in ("", REDACTED):
                found.append(issue("private_path", f"{child}: contains an unredacted secret"))
            if HOST_KEY_RE.search(key) and isinstance(value, str) and value not in ("", REDACTED) and not (
                    is_public_host(value)):
                found.append(issue("private_path", f"{child}: contains a host name"))
            found += scan_private(value, child)
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            found += scan_private(value, f"{location}[{index}]")
    return found


def redact_private(obj: Any) -> Any:
    """A copy of a JSON value with every string that scan_private refuses replaced as a whole."""
    if isinstance(obj, str):
        return REDACTED if private_reason(obj) else obj
    if isinstance(obj, list):
        return [redact_private(value) for value in obj]
    if not isinstance(obj, dict):
        return obj
    result: dict[str, Any] = {}
    for key, value in obj.items():
        # Two private keys must not become one.
        name = f"{REDACTED} {len(result) + 1}" if private_reason(key) else key
        whole = isinstance(value, str) and scan_private({key: value}, "")
        result[name] = REDACTED if whole else redact_private(value)
    return result


def replace_archive_text(value: Any, old: str, new: str) -> Any:
    """Rewrite one literal in the archival representation and restore it for validation."""
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [replace_archive_text(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: replace_archive_text(item, old, new) for key, item in value.items()}
    return value


# --- Verdicts and provenance ------------------------------------------------------------------

# The only words that are a pass. Whatever else a verdict says, known or not, is refused.
PASS_WORDS = frozenset({"pass", "passed", "ok"})
PRODUCT_FINAL_STATES = frozenset({"succeeded", "failed"})
# The field in which the record of a test quotes such a state.
PRODUCT_STATE_KEYS = frozenset({"operation_status"})
# The only fields of a test's record that end like a verdict and are none.
RECORD_STATE_KEYS = PRODUCT_STATE_KEYS | {"state"}
NEGATIVE = "expected negative demonstration"
NOT_RUN = "not run"
# Words only a test harness uses. The product's own records say failed, cancelled or pending.
HARNESS_BAD_WORDS = frozenset({
    "fail", "error", "errored", "skip", "skipped", "inconclusive", NOT_RUN, "not_run", "crashed", "timed out", NEGATIVE,
    "false",
})
BAD_WORDS = HARNESS_BAD_WORDS | {
    "failed", "failure", "aborted", "cancelled", "canceled", "timeout", "unknown", "incomplete", "pending",
}
# The only names of tests that are texts of several words: those that committed evidence lists, each as a whole.
TEST_TITLES = frozenset({
    "clippy all targets/features", "Rust all targets/features", "spec-lock shape", "invalid and missing slot values",
    "all slot endpoints", "busy listener refusal at every offset of the allocated slot",
})
# The event in which the harness records the exception that ended a run.
FAILURE_EVENT = frozenset({"failure"})
VERDICT_KEY_RE = re.compile(r"(?:^|_)(?:results?|outcomes?|verdicts?|conclusions?|status(?:es)?|states?)$")
# Text that says a failure or that nothing ran, inside a longer text too: "fail or not run", "test_error".
FAILURE_RE = re.compile(
    r"(?<![a-z])(?:fail(?:s|ed|ing|ures?)?|err(?:or(?:s|ed)?)?|skip(?:s|ped)?|inconclusive|crash(?:es|ed)?"
    r"|abort(?:s|ed)?|(?:not|never)[\W_]*(?:run|ran|executed|passed|ok)|tim(?:ed|e)[\W_]?out)(?![a-z])"
    r"|<redacted>", re.I)
EXIT_KEY_RE = re.compile(r"(?:^|_)(?:exit(?:_?(?:status|code|value))?(?:e?s)?|return_?codes?)$")
TRUE_KEY_RE = re.compile(r"(?:^|_)(?:passed|success|ok)$")
ZERO_KEYS = frozenset({
    "failures", "failure", "failed", "fail", "errors", "error", "skipped", "inconclusive", "not_run", "timed_out",
    "failed_scenarios",
})
COLLECTION_KEYS = frozenset({"tests", "cases", "paths", "checks", "scenarios", "phases", "witnesses", "controls"})
# The fields that name the test of a record that stands in no such collection.
RECORD_NAME_KEYS = frozenset({"test", "phase", "check"})
# The fields in which the record of one test says how it went.
RECORD_VERDICT_KEYS = frozenset({"outcome", "verdict", "result", "status"})
# The fields that say it instead of such a word: true, or the exit status 0 of the command that was the test.
RECORD_FLAG_KEYS = frozenset({"passed", "success", "ok"})
RECORD_EXIT_KEY = "exit_status"
CLEAN_KEYS = {"clean_tree": True, "git_clean": True, "tree_clean": True,
              "dirty": False, "source_dirty": False, "git_dirty": False, "untracked": False}
COMMIT_KEYS = frozenset({
    "implementation_commit", "commit", "git_sha", "git_commit", "commit_sha", "head", "head_commit",
    "source_commit", "final_commit", "runtime_commit", "tested_commit",
})
BASE_COMMIT_KEYS = frozenset({"implementation_base"})
SPEC_KEYS = frozenset({"specification_commit", "spec_commit"})


def walk(obj: Any, location: str) -> Iterator[tuple[str, str, Any]]:
    """Every (location, key, value) of every object at any depth."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield f"{location}.{key}", key, value
            yield from walk(value, f"{location}.{key}")
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            yield from walk(value, f"{location}[{index}]")


def key_name(key: str) -> str:
    return re.sub(r"[\s-]+", "_", key.strip().lower())


def is_pass(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in PASS_WORDS


def is_word(value: Any, words: frozenset[str]) -> bool:
    return isinstance(value, str) and value.strip().lower() in words


def is_final_state(value: Any) -> bool:
    """Whether the product wrote it as a final state: exactly one of its words, in no other case or padding."""
    return isinstance(value, str) and value in PRODUCT_FINAL_STATES


def has_rule(name: str) -> bool:
    """Whether a field of this name has a rule of its own. A test under such a name in a collection is no such field."""
    return name in ZERO_KEYS or any(key.search(name) for key in (EXIT_KEY_RE, VERDICT_KEY_RE, TRUE_KEY_RE))


def is_true(value: Any) -> bool:
    """Whether a field such as `passed` says so. It may also be a count; zero passed tests is no pass."""
    return value is True or is_pass(value) or type(value) is int and value > 0


def is_zero(value: Any) -> bool:
    return type(value) is int and value == 0


def has_verdict(record: Mapping[str, Any]) -> bool:
    """Whether the record of one test says how it went: in a word, checked for itself, or else as a true or exit 0."""
    flags = [is_true(value) for key, value in record.items() if key_name(key) in RECORD_FLAG_KEYS]
    exits = [is_zero(value) for key, value in record.items() if key_name(key) == RECORD_EXIT_KEY]
    return any(key_name(key) in RECORD_VERDICT_KEYS for key in record) or bool(flags or exits) and all(flags + exits)


def says_failure(value: Any) -> bool:
    """Whether the value of a verdict field is, or in a longer text names, anything but a pass."""
    return value is False or isinstance(value, str) and (
        value.strip().lower() in HARNESS_BAD_WORDS or bool(FAILURE_RE.search(value)))


def is_note(value: Any) -> bool:
    """Whether it is a text of several words that names no failure."""
    return isinstance(value, str) and len(value.split()) > 1 and not says_failure(value)


def is_failed_entry(value: Any) -> bool:
    """Whether an entry of a collection is no name of a test: false, null, a failing word or a text of several words.

    The name of a test may contain a failing word, as in "test_failure_recovery", but it is one word itself. A text
    of several words is refused whatever it says, as no list of words finds every failure, unless it is in TEST_TITLES.
    """
    return value is False or value is None or is_word(value, BAD_WORDS) or (
        isinstance(value, str) and len(value.split()) > 1 and not is_pass(value) and value not in TEST_TITLES)


def shown(value: Any) -> str:
    return json.dumps(value)[:80]


def rule_issues(where: str, name: str, value: Any) -> list[Issue]:
    """What is wrong with a field whose name has a rule: an exit status, a verdict, a true or no failures."""
    if EXIT_KEY_RE.search(name):
        return [] if is_zero(value) else [issue("nonzero_exit", f"{where}: exit status {shown(value)} is not 0")]
    if VERDICT_KEY_RE.search(name):
        good = is_pass(value)
    elif TRUE_KEY_RE.search(name):
        good = is_true(value)
    else:
        good = value in (0, False, None) or value == [] or value == {}
    return [] if good else [issue("failed_verdict", f"{where}: {shown(value)} is not a pass")]


def record_issues(where: str, record: Mapping[str, Any]) -> list[Issue]:
    """Why the record of one test is no pass: it does not say so, or a field of its own contradicts it.

    Every field with a rule must keep it, so a cleanup_status is a pass like the result. Only the fields in
    RECORD_STATE_KEYS may hold a state of the product, so they are no verdict of the test here.
    """
    found = [] if has_verdict(record) else [issue("failed_verdict", f"{where}: {shown(record)} is not a pass")]
    for key, value in record.items():
        name = key_name(key)
        if has_rule(name) and name not in RECORD_STATE_KEYS:
            found += rule_issues(f"{where}.{key}", name, value)
    return found


def collection_entries(where: str, value: Any, named: bool = False) -> Iterator[tuple[str, Any, bool]]:
    """Every (location, entry, named) of a collection of tests, through lists at any depth.

    `named`: the entry stands under the name of its test, {test: verdict}, or in a list there, so a string is its
    verdict. In any other list a string may be the name of a test. An object in a list or under a name is one
    record, and is not opened.
    """
    if not isinstance(value, (dict, list)):
        yield where, value, named
        return
    keyed = isinstance(value, dict)
    for key, entry in value.items() if keyed else enumerate(value):
        at = f"{where}.{key}" if keyed else f"{where}[{key}]"
        if isinstance(entry, list):
            yield from collection_entries(at, entry, named or keyed)
        else:
            yield at, entry, named or keyed


def verdict_issues(obj: Any, label: str, *, product: frozenset[str] = frozenset()) -> list[Issue]:
    """Everything at any depth that is not a pass. A leading pass excuses nothing after it.

    A verdict is a passing string: an object, a list, a boolean or a number in its place is refused,
    and so is a failing word anywhere, under any key or bare in a list. The fields in `product` hold the
    final state of an operation of the product, which a passing test may have made fail on purpose.
    A key of a collection, {test: verdict}, is the name of a test, whatever a field of that name would hold;
    only a count of no failures, {"errors": 0}, may stand there too. A record in a collection must say it passed.
    The product's replies in REPLIES_EVENT are no tests.
    """
    found: list[Issue] = []

    def bad(where: str, value: Any) -> None:
        found.append(issue("failed_verdict", f"{where}: {shown(value)} is not a pass"))

    def visit(where: str, name: str, value: Any, verdicts: bool, named: bool = False) -> None:
        """`verdicts`: the value sits in a collection of tests, or a list in one, so a scalar is a verdict.

        `named`: it stands under the name of its test, so a string in a list there is a verdict too.
        """
        if name in product:
            if not is_final_state(value):
                bad(where, value)
        elif has_rule(name):
            found.extend(rule_issues(where, name, value))
        elif is_word(value, BAD_WORDS) or name in COLLECTION_KEYS and is_failed_entry(value) or (
                verdicts and not is_pass(value) and (not value or not isinstance(value, (dict, list)))):
            bad(where, value)
        elif isinstance(value, dict):
            if verdicts and not has_verdict(value):
                bad(where, value)
            for key, child in value.items():
                at, entry = f"{where}.{key}", key_name(key)
                if are_replies(value, key):
                    continue
                if name not in COLLECTION_KEYS:
                    visit(at, entry, child, False)
                elif is_pass(child) or isinstance(child, dict) or not (has_rule(entry) or entry in product) or (
                        isinstance(child, list) and entry not in ZERO_KEYS and not EXIT_KEY_RE.search(entry)):
                    visit(at, "", child, True, True)
                elif entry not in ZERO_KEYS or not is_zero(child):
                    bad(at, child)
        elif isinstance(value, list):
            listed = verdicts or name in COLLECTION_KEYS
            for index, child in enumerate(value):
                # A list under no name may hold the names of tests, but no failure and no bare true, null or number.
                if listed and is_failed_entry(child):
                    bad(f"{where}[{index}]", child)
                else:
                    visit(f"{where}[{index}]", "", child, listed and (named or not isinstance(child, str)), named)

    visit(label, "", obj, False)
    return found


# The harness records a command stopped at its time limit with no exit status and this reason.
TIMEOUT = "timeout"
TIMEOUT_REASON = "supervised command timed out; "


def is_timeout(record: Mapping[str, Any]) -> bool:
    return (record.keys() == {"command", "exit_status", "result", "reason"} and record["exit_status"] is None
            and record["result"] == "inconclusive" and str(record["reason"]).startswith(TIMEOUT_REASON))


def program(record: Mapping[str, Any]) -> str | None:
    command = record.get("command")
    return PurePosixPath(command[0]).name if isinstance(command, list) and command and isinstance(
        command[0], str) else None


# (child or None, event, one of its fields, value). A field is the path to it inside the event, with [] for each
# list. The value is an exit status or a failing word the product itself recorded.
Allowance = tuple[str | None, str, str, int | str]


@dataclass(frozen=True)
class CommandRule:
    """A command that a scenario makes fail: its child, program, arguments and fault, and how often at most.

    In `arguments` a * stands for any text inside one argument. With `until_success` one occurrence is a
    whole wait: the same command repeated until it succeeds.
    """

    child: str | None
    command: str
    arguments: str
    fault: int | str
    max_count: int = 1
    until_success: bool = False

    def matches(self, child: str | None, record: Mapping[str, Any]) -> bool:
        return (self.child == child and fault_of(record) == self.fault and program(record) == self.command
                and arguments_match(self.arguments, record["command"][1:]))


def arguments_match(patterns: str, arguments: Sequence[Any]) -> bool:
    expected = shlex.split(patterns)
    return len(expected) == len(arguments) and all(
        isinstance(argument, str) and re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), argument, re.S)
        for pattern, argument in zip(expected, arguments))


def fault_of(record: Any) -> int | str | None:
    """The non-zero exit status or TIMEOUT that a command record holds, else None."""
    if not isinstance(record, dict):
        return None
    status = record.get("exit_status")
    return TIMEOUT if is_timeout(record) else status if type(status) is int and status != 0 else None


# The harness starts a server and polls it with this command, which exits with 2 until the server answers.
SERVER_POLL = CommandRule(None, "psql", "-XAt -v ON_ERROR_STOP=1 -h 127.0.0.1 -p * -U administrator -d postgres", 2)


# (options with a value, options without, the subcommand) of the two commands that start a server. Any other word,
# such as --version, --single, status or stop, makes the command something else.
SERVER_STARTS = {
    "postgres": ({"-D", "-c", "-h", "-k", "-p"}, set(), []),
    "pg_ctl": ({"-D", "-l", "-t"}, {"-w", "-W", "-s"}, ["start"]),
}


def starts_server(record: Any) -> bool:
    """Whether a command record is a server's start on a data directory."""
    if not isinstance(record, dict) or program(record) not in SERVER_STARTS:
        return False
    valued, flags, subcommand = SERVER_STARTS[program(record)]
    options, words = [], []
    arguments = iter(record["command"][1:])
    for argument in arguments:
        if not isinstance(argument, str):
            return False
        if argument in valued:
            value = next(arguments, None)
            if not isinstance(value, str) or not value or value.startswith("-"):
                return False
            options.append(argument)
        elif argument not in flags:
            words.append(argument)
    return "-D" in options and words == subcommand


def wait_end(commands: Sequence[Any], start: int) -> int | None:
    """The index of the success that ends a run of one repeated failing command, or None if none does."""
    first, end = commands[start], start
    while end < len(commands) and fault_of(commands[end]) == fault_of(first) and (
            commands[end].get("command") == first.get("command")):
        end += 1
    last = commands[end] if end < len(commands) else None
    succeeded = isinstance(last, dict) and last.get("command") == first.get("command") and (
        type(last.get("exit_status")) is int and last["exit_status"] == 0)
    return end if succeeded else None


def excused_commands(
    commands: Sequence[Any], rules: Sequence[CommandRule], child: str | None, used: Counter[CommandRule], label: str,
) -> tuple[set[int], list[Issue]]:
    """(the failed commands that may be there, by index; the declared ones that came too often).

    The polls right after a server's start, up to the first that succeeds, need no rule. Every other
    failure takes one of the occurrences that its rule allows in the whole run.
    """
    excused: set[int] = set()
    issues: list[Issue] = []
    index = 0
    while index < len(commands):
        record, start = commands[index], index
        index += 1
        if fault_of(record) is None:
            continue
        end = wait_end(commands, start)
        if start > 0 and starts_server(commands[start - 1]) and end is not None and SERVER_POLL.matches(None, record):
            excused |= set(range(start, end))
            index = end
            continue
        matching = [rule for rule in rules if rule.matches(child, record) and (end or not rule.until_success)]
        rule = next((rule for rule in matching if used[rule] < rule.max_count), None)
        if rule is None:
            if matching:
                issues.append(issue("allowance_exceeded", f"{label}[{start}]: {matching[0].command} fault "
                                    f"{shown(matching[0].fault)} came more often than the catalog declares"))
            continue
        used[rule] += 1
        if rule.until_success:
            index = end or index
        excused |= set(range(start, index))
    return excused, issues


CHILD_EVENT = "w7_child_result"
INVENTORY_EVENT = "w7_inventory_complete"
TRACE_EVENT = "w7_causal_trace"
# The one event whose `cases` are no tests: the product's replies by name, each with its HTTP status and what the
# harness asserts of the correlation id in it.
REPLIES_EVENT = "w7_correlation_secrets_observed"
REPLY_FACTS = {"adopted": False, "generated": True, "in_reply": False, "printed": False, "stored": False,
               "body_id_matches": True}


def are_replies(event: Mapping[str, Any], key: str) -> bool:
    """Whether a field of an event holds the replies of REPLIES_EVENT, whole and each as the harness asserts."""
    replies = event[key]
    return event.get("event") == REPLIES_EVENT and key == "cases" and isinstance(replies, dict) and all(
        isinstance(reply, dict) and reply.keys() == {"status", *REPLY_FACTS} and type(reply["status"]) is int
        and all(reply[fact] is said for fact, said in REPLY_FACTS.items()) for reply in replies.values())


def is_facts(value: Any) -> bool:
    """Whether it is what an allowance may bind: an object with at least one text, integer or such object."""
    return isinstance(value, dict) and bool(value) and all(
        key.strip() and (type(fact) is int or isinstance(fact, str) and bool(fact.strip()) or is_facts(fact))
        for key, fact in value.items())


def holds(value: Any, facts: Any) -> bool:
    """Whether a value is that fact, or an object with each of the facts, exactly: true is no 1, a text is whole."""
    if not isinstance(facts, dict):
        return type(value) is type(facts) and value == facts
    return isinstance(value, dict) and all(key in value and holds(value[key], fact) for key, fact in facts.items())


def harness_issues(
    raw: dict[str, Any], scenario: Scenario, label: str, *, used: Counter[CommandRule], child: str | None = None,
) -> list[Issue]:
    """Every contradiction in a raw harness manifest at any depth, its top-level scenarios excepted.

    The harness's own verdicts, in the root, in phase, test and child records and in event results,
    must be passes with exit status 0. Events also quote the product's rows and replies, which hold
    other states and may hold an object as their result. A non-zero exit, a timeout, a failing word or an `ok`,
    `passed` or `success` that is not true is refused there too, unless the scenario declares it for this child,
    event and field, or as one of a limited number of failures of one command. `used` counts those over the
    whole run. The harness's own failure event is refused at any depth, and nothing can declare it. The same
    holds for an entry of a collection of tests, quoted or not, that is no pass: only a name, a count or a true
    may stand in for one, but no count of failures, and no field of a record may contradict its pass, be it in a
    collection or alone under the name of its test, phase or check. A key of a collection is the name of a test,
    never a field. The operation_status of a passing record is the final state of an operation of the product,
    which the test may have made fail on purpose; no other word may stand there. That of a manifest itself must
    be "succeeded".
    """
    found: list[Issue] = []
    records: set[int] = set()  # the id() of every record of a collection of tests, all of them objects inside `raw`
    # child_issues checks the manifests of these, each with the allowances of its child. A child result
    # anywhere else, or in a scenario that declares no children, is checked here like any other record.
    children = manifest_events(raw, CHILD_EVENT) if child is None and scenario.children else []

    def bad(where: str, value: Any) -> None:
        found.append(issue("failed_verdict", f"{where}: {shown(value)} is not a pass"))

    def permitted(event: str | None, field: str, value: Any, holder: dict[str, Any]) -> bool:
        """`holder`: the object that the field is in, which must also hold the siblings of one declaration, all of them.

        The catalog writes the boolean false as "false", so that text itself is never permitted, in any case.
        """
        if value is False:
            value = "false"
        elif type(value) not in (int, str) or is_word(value, frozenset({"false"})):
            return False
        return any(holds(holder, siblings) for siblings in scenario.allowed.get((child, event, field, value), ()))

    def verdict(where: str, event: str | None, field: str, value: Any, own: bool, holder: dict[str, Any]) -> None:
        """One scalar under a verdict key. `own`: the harness's own word, so nothing but a pass will do."""
        if own and not is_pass(value) or not own and says_failure(value) and not permitted(
                event, field, value, holder):
            bad(where, value)

    def visit(where: str, value: Any, mode: str, event: str | None, field: str) -> None:
        if isinstance(value, list):
            for index, item in enumerate(value):
                visit(f"{where}[{index}]", item, mode, event, field + "[]")
        if not isinstance(value, dict):
            return
        if is_word(value.get("event"), FAILURE_EVENT):
            bad(f"{where}.event", value["event"])
        if mode == "quoted" and value.keys() & RECORD_NAME_KEYS:
            mode = "judged"
        elif mode == "quoted" and "event" in value:
            mode = "event"
            if event is None:
                event, field = str(value["event"]), ""
        is_record = id(value) in records or bool(value.keys() & RECORD_NAME_KEYS)
        alone = is_record and id(value) not in records  # record_issues has checked the fields of the others
        for key, item in value.items():
            name, here, path = key_name(key), f"{where}.{key}", f"{field}.{key}" if field else key
            if are_replies(value, key):
                continue
            if name in PRODUCT_STATE_KEYS and (is_record or mode == "judged"):
                if not is_final_state(item) or not (has_verdict(value) if is_record else item == "succeeded"):
                    bad(here, item)
                continue
            if name in COLLECTION_KEYS:
                # The names of tests, their verdicts, records or a count, but never a bare false, null or failure.
                for at, entry, named in collection_entries(here, item):
                    if isinstance(entry, dict):
                        records.add(id(entry))
                        found.extend(record_issues(at, entry))
                    elif is_failed_entry(entry) or named and isinstance(entry, str) and not is_pass(entry):
                        bad(at, entry)
                if isinstance(item, dict):
                    for test, entry in item.items():
                        # A test may have the name of any field. Only a count under such a name is still held to it.
                        at, rule = f"{here}.{test}", key_name(test)
                        if not (is_pass(entry) or isinstance(entry, dict) or is_zero(entry)):
                            if rule in ZERO_KEYS:
                                bad(at, entry)
                            elif EXIT_KEY_RE.search(rule) and entry is not True:
                                found.append(issue("nonzero_exit", f"{at}: unexpected exit status {shown(entry)}"))
                        visit(at, entry, "quoted", event, f"{path}.{test}")
                    continue
            if key == "manifest" and any(value is result for result in children):
                continue
            if TRUE_KEY_RE.search(name) or alone and name in ZERO_KEYS:
                if not permitted(event, path, item, value):
                    found.extend(rule_issues(here, name, item))
            elif EXIT_KEY_RE.search(name):
                # In an event that names a scenario, exit_status is that child's own; engine_exit is the product's.
                judged = mode == "judged" or mode == "event" and "scenario" in value and name == "exit_status"
                # An event may quote a process still running, or say whether something outlived an exit.
                quoted = (item is None or type(item) is bool) and mode in ("event", "quoted")
                if not quoted and not (type(item) is int and (
                        item == 0 or not judged and mode != "command" and permitted(event, path, item, value))):
                    found.append(issue("nonzero_exit", f"{here}: unexpected exit status {shown(item)}"))
            elif VERDICT_KEY_RE.search(name):
                own = mode in ("judged", "command") and name != "state" or mode == "event" and name == "result"
                if isinstance(item, (dict, list)):
                    if mode in ("judged", "command"):
                        bad(here, item)
                    for index, entry in enumerate(item if isinstance(item, list) else []):
                        if not isinstance(entry, (dict, list)):
                            verdict(f"{here}[{index}]", event, path + "[]", entry, own, value)
                    visit(here, item, "quoted", event, path)
                elif item is not None or mode == "judged":
                    verdict(here, event, path, item, own, value)
            elif name in ("failures", "failed_scenarios") and item:
                bad(here, item)
            elif name == "commands":
                excused, exceeded = excused_commands(
                    item if isinstance(item, list) else [], scenario.command_rules, child, used, here)
                found.extend(exceeded)
                for index, record in enumerate(item if isinstance(item, list) else [item]):
                    if index in excused:
                        record = {} if is_timeout(record) else {k: v for k, v in record.items() if k != "exit_status"}
                    visit(f"{here}[{index}]", record, "command", event, path + "[]")
            elif name in ("scenarios", "phases", "manifest", "manifests"):
                visit(here, item, "judged", event, path)
            else:
                visit(here, item, "quoted", event, path)

    visit(label, {key: value for key, value in raw.items() if key != "scenarios"}, "judged", None, "")
    return found


def cleanliness(obj: dict[str, Any], label: str) -> tuple[bool, list[Issue]]:
    """Whether the top level states a clean tree, and every field that states a dirty one."""
    found = []
    for where, key, value in walk(obj, label):
        if key in CLEAN_KEYS:
            clean = value is CLEAN_KEYS[key] or key == "untracked" and value in (0, [])
            if not clean:
                found.append(issue("dirty_tree", f"{where}: the run did not record a clean tree"))
    return any(key in CLEAN_KEYS for key in obj), found


def recorded_commits(obj: Any, keys: frozenset[str], label: str, kind: str) -> str | None:
    """The one commit all of `keys` record at any depth; None when no field records one."""
    values: dict[str, str] = {}
    for where, key, value in walk(obj, label):
        if key not in keys:
            continue
        if not isinstance(value, str) or not HEX40_RE.fullmatch(value):
            raise fail("invalid_commit", f"{where}: expected a 40-character lowercase commit")
        values.setdefault(value, where)
    if len(values) > 1:
        detail = ", ".join(f"{where}={value[:12]}" for value, where in values.items())
        raise fail("commit_conflict", f"{label}: conflicting {kind} commits: {detail}")
    return next(iter(values), None)


def require_commit(value: Any, label: str) -> str:
    if not isinstance(value, str) or not HEX40_RE.fullmatch(value):
        raise fail("invalid_commit", f"{label}: expected a 40-character lowercase commit")
    return value


def git(repo_root: Path, *args: str) -> str:
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    try:
        done = subprocess.run(["git", "--no-replace-objects", "-C", str(repo_root), *args], env=environment,
                              capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise fail("git_unavailable", f"git {args[0]} failed; cannot establish the tested commit") from None
    return done.stdout


def existing_commit(repo_root: Path, value: Any, label: str) -> str:
    """`value`, if it is the full name of a commit in this repository."""
    commit = require_commit(value, label)
    git_head(repo_root)
    try:
        resolved = git(repo_root, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").strip()
    except CompilerError:
        resolved = ""
    if resolved != commit:
        raise fail("unknown_commit", f"{label}: {commit[:12]} is not a commit in this repository")
    return commit


def json_at(repo_root: Path, commit: str, name: str) -> dict[str, Any]:
    label = f"{name} at {commit[:12]}"
    try:
        text = git(repo_root, "show", f"{commit}:{name}")
    except CompilerError:
        raise fail("missing_file", f"{label} does not exist") from None
    return parse_json_object(text, label)


def git_head(repo_root: Path) -> str:
    top = git(repo_root, "rev-parse", "--show-toplevel").strip()
    if Path(top).resolve() != repo_root.resolve():
        raise fail("git_unavailable", "the repository root is not the root of a git work tree")
    return require_commit(git(repo_root, "rev-parse", "HEAD").strip(), "HEAD")


def tree_changes(repo_root: Path, *, recorded: bool) -> list[str]:
    """Changes to the work tree. `recorded`: untracked files under evidence/runs/, a run's output, are none."""
    entries = git(repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
    return [e for e in entries if e and not (recorded and e.startswith("?? " + RUNS_PREFIX))]


# --- Checklist universe -----------------------------------------------------------------------

STATUS_RE = re.compile(r"(not implemented|not demonstrated|implemented|partial|demonstrated)(?::\s.*)?", re.S)
# CNF-84/85 names both items, and CNF-21–24/158 names 21, 22, 23, 24 and 158.
RANGE = r"(?:\.{2,3}|[-\N{EN DASH}\N{EM DASH}\N{HORIZONTAL ELLIPSIS}])"
MAP_IDS_RE = re.compile(rf"CNF-\d+[a-z]?(?:(?:/|{RANGE})(?:CNF-)?\d+[a-z]?(?!\w)|\s+{RANGE}\s+CNF-\d+[a-z]?(?!\w))*")
MAP_ID_RE = re.compile(rf"(/|{RANGE})?\s*(?:CNF-)?(\d+)([a-z]?)")
MAX_RANGE = 100
# A sentence under a table that gives one evidence file to each demonstrated row of its section.
SECTION_LINK_RE = re.compile(r"Each demonstrated row above references \[[^\]]+\]\(\.\./(evidence/[^)#]+)\)\.")
MAP_PIN_RE = re.compile(r"(?m)^Specification pin: `[\w./-]+@([0-9a-f]+)`")
REQUIRED_HEADING_RE = re.compile(r"(?m)^## The (\d+) required first[ \t]*$")
ADDED_HEADING = "## Added to the checklist since the sort"
# OVR-20: items of which the pilot needs a part, and items that moved from required first to waiting.
SPLIT_HEADING = "## Required in part for the pilot"
WAITING_HEADING = "## Waiting as a whole since 2026-12-25"
SPLIT_RE = re.compile(r"(?m)^These (\d+) stay in the (\d+)\.")
WAITING_RE = re.compile(r"(?m)^These (\d+) are among the (\d+) that may wait\.")
SORTED_RE = re.compile(
    r"the checklist's\s+(\d+)\s+items\s+were\s+sorted.*?That\s+leaves\s+(\d+)\s+to\s+be\s+demonstrated\s+first,"
    r"\s+(\d+)\s+that\s+may\s+wait\s+and\s+(\d+)\s+that\s+do\s+not\s+apply\.", re.S)
BOTH_RE = re.compile(r"(?m)^All (\d+) items in these two tables are demonstrated in full before ")
# The table under ADDED_HEADING states what the map says. What a run shows beyond it is listed here instead.
ADDED_SHOWN_HEADING = "### Added items partly shown by a recorded run"
LIST_HEADINGS = {
    "demonstrated": "### Demonstrated as a whole",
    "partial_named": "### Partial, named by the map",
    "partial_cited": "### Partial, through a cited requirement only",
    "unrecorded": "### Open",
}
TABLE_ROWS = {
    "demonstrated": "Demonstrated as a whole",
    "partial_named": "Partial: the map names the item and a recorded run shows some of it",
    "partial_cited": "Partial: only a requirement the item cites has a recorded run",
    "unrecorded": "Open: no recorded run for the item or for a requirement it cites",
    "not_demonstrated": "**Not demonstrated as a whole**",
}
PROSE_RE = re.compile(r"(and the map says that of\s+)(none|\d+)\.")
GATE_ROW_RE = re.compile(
    r"(?m)^(\| Open items today \| )(\d+)( of the )(\d+)( required first, and )(\d+)( of the )(\d+)( added since\b)"
)
GATE_CONDITION_RE = re.compile(
    r"(Not met\. )(No item is|1 item is|\d+ items are)( demonstrated as a whole\. The counts are in the \[open items\])"
)
# What was already wrong when `check` began to refuse it: two rows, by their first cell, and three items
# that only the range in one row names. The digest is that of the whole text of the map rows behind the
# finding, so another row, a second copy or an edited row is a new finding. Each is tolerated once. A
# repaired entry must be deleted here.
EXISTING_MAP_DRIFT = {
    "STO-56; selected CNF-295": "6a8722cbf89af8ceedfca63e677cc79da89653132b74edde8c1c86837704c9ea",
    "CNF-55 (stop lever arms)": "e0c00d6317d94013db70b71d83b5e656066c40b8075249f3e2262ede0d9c63c5",
}
RANK = {"unrecorded": 0, "partial_cited": 1, "partial": 2, "partial_named": 2, "demonstrated": 3}


@dataclass(frozen=True)
class MapRow:
    line: int
    ids: tuple[str, ...]
    text: str
    requirement: str
    status: str
    evidence: tuple[str, ...]

    @property
    def linked(self) -> bool:
        return bool(self.evidence)


@dataclass(frozen=True)
class MapFinding:
    """The map breaks its own evidence rule or is ahead of open-items. `rows` identifies the rows behind it."""

    subject: str
    rows: str
    issue: Issue


def rows_digest(rows: Iterable[MapRow]) -> str:
    return hashlib.sha256("\n".join(row.text for row in rows).encode()).hexdigest()


def untolerated(findings: Sequence[MapFinding]) -> list[Issue]:
    """The findings that are not in EXISTING_MAP_DRIFT, row for row and once each."""
    seen: set[str] = set()
    refused = []
    for finding in findings:
        if EXISTING_MAP_DRIFT.get(finding.subject) != finding.rows or finding.subject in seen:
            refused.append(finding.issue)
        seen.add(finding.subject)
    return refused


@dataclass(frozen=True)
class ChecklistUniverse:
    spec_commit: str
    required: dict[str, tuple[str, ...]]
    added: dict[str, str]
    excluded: tuple[str, ...]
    map_rows: tuple[MapRow, ...]
    map_evidence_paths: tuple[str, ...]
    notes: tuple[str, ...]
    # The documents contradict each other: nothing can be counted.
    drift: tuple[Issue, ...]
    # `check` fails on these. EXISTING_MAP_DRIFT may tolerate some.
    map_drift: tuple[MapFinding, ...]
    # Added items a recorded run shows in part, though the map does not say so yet.
    added_shown: tuple[str, ...]
    # Required items of which the pilot needs only a named part, and items that wait as a whole.
    split: tuple[str, ...]
    waiting: tuple[str, ...]

    @property
    def added_states(self) -> dict[str, str]:
        """What the documents record for each added item: a run listed apart, or else the map's state."""
        return {cid: "partial" if cid in self.added_shown else added_state(text) for cid, text in self.added.items()}

    @property
    def required_ids(self) -> frozenset[str]:
        return frozenset(cid for ids in self.required.values() for cid in ids)

    @property
    def map_only_ids(self) -> tuple[str, ...]:
        named = {cid for row in self.map_rows for cid in row.ids}
        return tuple(cnf_sorted(named - self.required_ids - set(self.added) - set(self.excluded) - set(self.waiting)))

    @property
    def claimable_ids(self) -> frozenset[str]:
        return (self.required_ids | set(self.added) | set(self.waiting) | set(self.map_only_ids)) - OWNER_GATED_SET

    def rows_for(self, cid: str) -> list[MapRow]:
        return [row for row in self.map_rows if cid in row.ids]

    def map_status(self, cid: str) -> str | None:
        """One status for an item: the shared one, else partial if any row has a recorded run."""
        statuses = {row.status for row in self.rows_for(cid)}
        if len(statuses) <= 1:
            return next(iter(statuses), None)
        for status in ("partial", "implemented", "not demonstrated"):
            if status in statuses or status == "partial" and "demonstrated" in statuses:
                return status
        return "not implemented"


def section(text: str, heading: str, label: str = OPEN_ITEMS) -> str:
    """The body under the one line `heading`, up to the next heading of any level."""
    matches = list(re.finditer(rf"(?m)^{re.escape(heading)}[ \t]*$", text))
    if len(matches) != 1:
        raise fail("parse_error", f"{label}: expected one heading {heading!r}, found {len(matches)}")
    rest = text[matches[0].end():]
    following = re.search(r"(?m)^#{1,6}\s", rest)
    return rest[:following.start()] if following else rest


def table_cells(line: str) -> list[str]:
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip()[1:-1])]


def table_rows(text: str, label: str) -> Iterator[tuple[int, list[str], list[str]]]:
    """(line number, header, cells) of each Markdown table row, refusing a ragged table."""
    lines = text.split("\n")
    header: list[str] | None = None
    separator = re.compile(r"\|[-: |]+\|\s*")
    for number, line in enumerate(lines, 1):
        if not line.startswith("|"):
            header = None
            continue
        if separator.fullmatch(line):
            continue
        cells = table_cells(line)
        if number < len(lines) and separator.fullmatch(lines[number]):
            header = cells
            continue
        if header is None or not line.rstrip().endswith("|") or len(cells) != len(header):
            raise fail("parse_error", f"{label}:{number}: malformed table row")
        yield number, header, cells


def parse_item_list(body: str, heading: str) -> tuple[str, ...]:
    text = body.strip()
    if text == "None.":
        return ()
    if not re.fullmatch(r"CNF-\d+[a-z]?(?:,\s+CNF-\d+[a-z]?)*\.", text):
        raise fail("parse_error", f"{OPEN_ITEMS}: {heading!r} is not a plain list of CNF items")
    return tuple(CNF_RE.findall(text))


def parse_reason_table(text: str, heading: str) -> tuple[str, ...]:
    """The items of a table whose every row gives an item and two reasons."""
    ids = []
    for number, _, cells in table_rows(section(text, heading), f"{OPEN_ITEMS} ({heading})"):
        found = CNF_RE.findall(cells[0].partition("](")[0])
        if len(cells) != 3 or len(found) != 1 or not all(cells):
            raise fail("parse_error", f"{OPEN_ITEMS}: malformed row {number} under {heading!r}")
        ids += found
    return tuple(ids)


def waiting_drift(
    text: str, required: frozenset[str], split: Sequence[str], waiting: Sequence[str],
) -> list[Issue]:
    """The sentences about the split and the waiting items against the tables and the required lists."""
    sentences = [pattern.findall(text) for pattern in (SORTED_RE, SPLIT_RE, WAITING_RE, BOTH_RE)]
    if any(len(found) != 1 for found in sentences):
        raise fail("parse_error", f"{OPEN_ITEMS}: missing or repeated sentence that counts the waiting items")
    (sorted_total, first, wait, outside), split_said, waiting_said = (
        tuple(map(int, found[0])) for found in sentences[:3])
    total = len(required)
    found = [
        issue("count_mismatch", f"{OPEN_ITEMS}: {what} says {said}, the lists have {has}")
        for what, said, has in (
            ("the sort", (first, wait), (total, sorted_total - total - outside)),
            ("the split table", split_said, (len(split), total)),
            ("the waiting table", waiting_said, (len(waiting), wait)),
            ("the last sentence", int(sentences[3][0]), len(split) + len(waiting)))
        if said != has]
    if missing := cnf_sorted(set(split) - required):
        found.append(issue("status_drift", f"{OPEN_ITEMS}: split for the pilot but not required first: {missing}"))
    return found


def parse_open_items(
    text: str,
) -> tuple[dict[str, tuple[str, ...]], dict[str, str], *tuple[tuple[str, ...], ...]]:
    """(required items by state, added items by the map state they state, items excluded, added items shown,
    required items split for the pilot, items waiting as a whole)"""
    lists = {
        state: parse_item_list(section(text, heading), heading)
        for state, heading in LIST_HEADINGS.items()
        if state != "demonstrated" or re.search(rf"(?m)^{re.escape(heading)}[ \t]*$", text)
    }
    lists.setdefault("demonstrated", ())
    everything = [cid for ids in lists.values() for cid in ids]
    if not everything:
        raise fail("parse_error", f"{OPEN_ITEMS}: the item lists are empty")

    added: dict[str, str] = {}
    body = section(text, ADDED_HEADING)
    for number, _, cells in table_rows(body, f"{OPEN_ITEMS} (added items)"):
        ids = CNF_RE.findall(cells[0].partition("](")[0])
        if len(cells) != 3 or len(ids) != 1 or not STATUS_RE.fullmatch(cells[2]):
            raise fail("parse_error", f"{OPEN_ITEMS}: malformed added-item row {number}")
        everything.append(ids[0])
        added[ids[0]] = cells[2]
    if not added:
        raise fail("parse_error", f"{OPEN_ITEMS}: no added items found")

    prose = "\n".join(line for line in body.splitlines() if not line.startswith("|"))
    excluded = tuple(cnf_sorted({
        cid for paragraph in re.split(r"\n\s*\n", prose)
        if re.search(r"do(?:es)?\s+not\s+apply", paragraph) for cid in CNF_RE.findall(paragraph)
    }))
    split, waiting = parse_reason_table(text, SPLIT_HEADING), parse_reason_table(text, WAITING_HEADING)
    everything += [*excluded, *waiting]
    everything += [cid for cid in split if cid in waiting or split.count(cid) > 1]
    repeated = cnf_sorted({cid for cid in everything if everything.count(cid) > 1})
    if repeated:
        raise fail("duplicate_cnf", f"{OPEN_ITEMS}: items listed more than once: {repeated}")
    added_shown: tuple[str, ...] = ()
    if re.search(rf"(?m)^{re.escape(ADDED_SHOWN_HEADING)}[ \t]*$", text):
        added_shown = parse_item_list(section(text, ADDED_SHOWN_HEADING), ADDED_SHOWN_HEADING)
        if not added_shown or len(set(added_shown)) != len(added_shown) or not set(added_shown) <= added.keys():
            raise fail("parse_error", f"{OPEN_ITEMS}: {ADDED_SHOWN_HEADING!r} is not a list of distinct added items")
    return lists, added, excluded, added_shown, split, waiting


def open_items_drift(text: str, lists: Mapping[str, tuple[str, ...]]) -> list[Issue]:
    """The table, heading and prose counts against the item lists they summarise."""
    heading = REQUIRED_HEADING_RE.findall(text)
    if len(heading) != 1:
        raise fail("parse_error", f"{OPEN_ITEMS}: expected one 'required first' heading")
    counts = {state: len(ids) for state, ids in lists.items()}
    total = sum(counts.values())
    counts["not_demonstrated"] = total - counts["demonstrated"]
    table: dict[str, str] = {}
    for _, _, cells in table_rows(section(text, f"## The {heading[0]} required first"), OPEN_ITEMS):
        if len(cells) != 2 or cells[0] in table:
            raise fail("parse_error", f"{OPEN_ITEMS}: malformed or repeated count row {cells[0]!r}")
        table[cells[0]] = cells[1].strip("*")
    if set(table) != set(TABLE_ROWS.values()) or not all(v.isdecimal() for v in table.values()):
        raise fail("parse_error", f"{OPEN_ITEMS}: the count table does not have the expected rows")
    prose = PROSE_RE.findall(text)
    if len(prose) != 1:
        raise fail("parse_error", f"{OPEN_ITEMS}: missing the sentence that says how many items are demonstrated")

    found = []
    if int(heading[0]) != total:
        found.append(issue("count_mismatch", f"{OPEN_ITEMS}: heading says {heading[0]} items, the lists have {total}"))
    for state, label in TABLE_ROWS.items():
        if int(table[label]) != counts[state]:
            found.append(issue(
                "count_mismatch", f"{OPEN_ITEMS}: table {state}={table[label]}, the lists have {counts[state]}"))
    if (0 if prose[0][1] == "none" else int(prose[0][1])) != counts["demonstrated"]:
        found.append(issue(
            "count_mismatch",
            f"{OPEN_ITEMS}: the text says {prose[0][1]} demonstrated, the lists have {counts['demonstrated']}"))
    return found


def launch_gate_drift(text: str, lists: Mapping[str, tuple[str, ...]], added: Mapping[str, str]) -> list[Issue]:
    """`added`: the counted state of each added item."""
    rows, conditions = GATE_ROW_RE.findall(text), GATE_CONDITION_RE.findall(text)
    if len(rows) != 1 or len(conditions) != 1:
        raise fail("parse_error", f"{LAUNCH_GATE}: missing or repeated open-item counts")
    total = sum(len(ids) for ids in lists.values())
    demonstrated = len(lists["demonstrated"])
    added_open = sum(state != "demonstrated" for state in added.values())
    recorded = tuple(int(rows[0][i]) for i in (1, 3, 5, 7))
    expected = (total - demonstrated, total, added_open, len(added))
    found = []
    if recorded != expected:
        found.append(issue(
            "count_mismatch",
            f"{LAUNCH_GATE}: open items {recorded[0]} of {recorded[1]} and {recorded[2]} of {recorded[3]}, "
            f"but {OPEN_ITEMS} has {expected[0]} of {expected[1]} and {expected[2]} of {expected[3]}"))
    # The condition row covers every item, so an added one counts too.
    if conditions[0][1] != gate_condition(demonstrated + len(added) - added_open):
        found.append(issue("count_mismatch", f"{LAUNCH_GATE}: {conditions[0][1]!r} disagrees with {OPEN_ITEMS}"))
    return found


def gate_condition(count: int) -> str:
    return "No item is" if count == 0 else "1 item is" if count == 1 else f"{count} items are"


def map_item_ids(cell: str, label: str) -> tuple[str, ...]:
    """Every item a requirement cell names, with each range written out."""
    ids: list[str] = []
    for run in MAP_IDS_RE.finditer(cell):
        previous: tuple[int, str] | None = None
        for separator, digits, letter in MAP_ID_RE.findall(run[0]):
            number = int(digits)
            if separator not in ("", "/"):
                assert previous is not None
                if letter or previous[1] or not 0 < number - previous[0] <= MAX_RANGE:
                    raise fail("parse_error", f"{label}: malformed item range {run[0]!r}")
                ids += [f"CNF-{n}" for n in range(previous[0] + 1, number)]
            ids.append(f"CNF-{number}{letter}")
            previous = number, letter
    return tuple(dict.fromkeys(ids))


def parse_conformance_map(
    text: str, repo_root: Path,
) -> tuple[str, tuple[MapRow, ...], tuple[str, ...], list[str], list[MapFinding]]:
    pins = MAP_PIN_RE.findall(text)
    if len(pins) != 1 or not HEX40_RE.fullmatch(pins[0]):
        raise fail("parse_error", f"{CONFORMANCE_MAP}: missing or malformed specification pin")
    rows: list[MapRow] = []
    notes: list[str] = []
    issues: list[Issue] = []
    unlinked: list[MapFinding] = []
    paths: set[str] = set()

    def link(target: str, number: int) -> None:
        try:
            paths.add(repo_path(target, f"{CONFORMANCE_MAP}:{number}", repo_root, prefix="evidence/")[0])
        except CompilerError as exc:
            issues.extend(exc.issues)

    # The line of the sentence that links evidence for its section's demonstrated rows, by section.
    section_of: dict[int, int] = {}
    section_links: dict[int, tuple[int, str]] = {}
    heading = 0
    for number, line in enumerate(text.split("\n"), 1):
        if re.match(r"#{1,6}\s", line):
            heading = number
        section_of[number] = heading
        sentence = SECTION_LINK_RE.fullmatch(line.strip())
        if sentence:
            section_links[heading] = number, sentence[1]
            link(sentence[1], number)

    for number, header, cells in table_rows(text, CONFORMANCE_MAP):
        try:
            ids = map_item_ids(cells[0], f"{CONFORMANCE_MAP}:{number}")
        except CompilerError as exc:
            issues += exc.issues
            continue
        if not ids:
            continue
        status = STATUS_RE.fullmatch(cells[-1])
        if header[-1] != "Status" or not status:
            issues.append(issue("parse_error", f"{CONFORMANCE_MAP}:{number}: malformed status {cells[-1][:40]!r}"))
            continue
        # A row links its evidence relative to docs/, so ../evidence/ is the only form.
        links = re.findall(r"\]\(\.\./(evidence/[^)#]+)", " ".join(cells))
        for target in links:
            link(target, number)
        shared = section_links.get(section_of[number]) if status[1] == "demonstrated" else None
        if shared and shared[0] > number:
            links.append(shared[1])
        linked = bool(links)
        row = MapRow(number, ids, " | ".join(cells), cells[0], status[1], tuple(links))
        if not linked and status[1] == "demonstrated":
            unlinked.append(MapFinding(cells[0], rows_digest([row]), issue(
                "unlinked_demonstrated",
                f"{CONFORMANCE_MAP}:{number}: {cells[0]!r} is demonstrated, but links no evidence file")))
        elif not linked and status[1] == "partial":
            notes.append(f"{CONFORMANCE_MAP}:{number}: partial, but the row links no evidence file")
        rows.append(row)
    if not rows:
        issues.append(issue("parse_error", f"{CONFORMANCE_MAP}: no CNF rows found"))
    if issues:
        raise CompilerError(issues)
    return pins[0], tuple(rows), tuple(sorted(paths)), notes, unlinked


def locked_spec_commit(lock: dict[str, Any], label: str) -> str:
    specification = lock.get("specification")
    if not isinstance(specification, dict):
        raise fail("invalid_schema", f"{label}: missing the specification object")
    return require_commit(specification.get("commit"), f"{label}: specification.commit")


def load_universe(repo_root: Path, overrides: Mapping[str, str] | None = None) -> ChecklistUniverse:
    """Parse the documents, or `overrides` in their place. A malformed one raises; drift is returned."""
    texts = {
        name: overrides[name] if overrides and name in overrides else read_text(repo_root / name, name)
        for name in (OPEN_ITEMS, LAUNCH_GATE, CONFORMANCE_MAP)
    }
    spec_commit = locked_spec_commit(load_json_object(repo_root / SPEC_LOCK, SPEC_LOCK), SPEC_LOCK)
    lists, added, excluded, added_shown, split, waiting = parse_open_items(texts[OPEN_ITEMS])
    pin, rows, paths, notes, map_drift = parse_conformance_map(texts[CONFORMANCE_MAP], repo_root)
    universe = ChecklistUniverse(
        spec_commit, lists, added, excluded, rows, paths, (), (), (), added_shown, split, waiting)
    drift = open_items_drift(texts[OPEN_ITEMS], lists)
    drift += waiting_drift(texts[OPEN_ITEMS], universe.required_ids, split, waiting)
    drift += launch_gate_drift(texts[LAUNCH_GATE], lists, universe.added_states)
    if pin != spec_commit:
        drift.append(issue("status_drift", f"{CONFORMANCE_MAP}: its specification pin is not the {SPEC_LOCK} commit"))

    recorded = ("demonstrated", "partial")

    def ahead(cid: str, detail: str) -> None:
        map_drift.append(MapFinding(cid, rows_digest(universe.rows_for(cid)), issue("status_drift", detail)))

    def compare(cid: str, state: str, shown_state: str) -> None:
        """One documented state (demonstrated, partial or unrecorded) against the map's status."""
        status = universe.map_status(cid)
        detail = f"{cid}: {shown_state} in {OPEN_ITEMS}, but the map says {status}"
        if state == "demonstrated":
            if cid in OWNER_GATED_SET or status != "demonstrated":
                drift.append(issue("status_drift", detail))
        elif state == "partial":
            # A run may show part of an item before the map says so, but not of an unbuilt one.
            if status in (None, "not implemented"):
                drift.append(issue("status_drift", detail))
            elif status not in recorded:
                notes.append(detail)
        elif status in recorded:
            ahead(cid, detail)

    for state, ids in lists.items():
        for cid in ids:
            compare(cid, {"partial_named": "partial", "partial_cited": "unrecorded"}.get(state, state), state)
    for cid, text in added.items():
        # The column is headed as the map's state, so it may be behind the map, but never say more or else.
        status, stated = universe.map_status(cid), status_word(text)
        detail = f"{cid}: {text} in {OPEN_ITEMS}, but the map says {status}"
        if stated == status:
            pass
        elif status in recorded and stated != "demonstrated":
            ahead(cid, detail)
        else:
            drift.append(issue("status_drift", detail))
        if cid in added_shown:
            compare(cid, "partial", "a partial recorded run")
    for cid in universe.map_only_ids:
        notes.append(f"{cid}: named by {CONFORMANCE_MAP} ({universe.map_status(cid)}), not listed in {OPEN_ITEMS}")
    return ChecklistUniverse(spec_commit, lists, added, excluded, rows, paths, tuple(notes), tuple(drift),
                             tuple(map_drift), added_shown, split, waiting)


def require_no_drift(universe: ChecklistUniverse) -> None:
    if universe.drift:
        raise CompilerError(list(universe.drift))


# --- Scenario catalog -------------------------------------------------------------------------

SCENARIO_FIELDS = {
    "id", "lifecycle_class", "title", "command", "requires_live_provider", "expected_verdict", "claim_scope",
    "default_evidence", "witnesses", "partial_claims", "expected_negative_controls", "allowed_non_target_not_run",
    "expected_nonzero_exits", "expected_failures", "child_scenarios",
}


@dataclass(frozen=True)
class JourneyReport:
    """The report a unittest journey writes about itself: where to, on which item, and what it must hold.

    Every path is an object of the shape given here, as `has_shape` reads it. Every case is a bare verdict.
    `misbilled` names the paths, all of them whole, whose amounts break what the journey asserts of its billing.
    """

    variable: str
    name: str
    item: str
    paths: dict[str, dict[str, Any]]
    misbilled: Callable[[dict[str, Any]], list[str]]
    cases: tuple[str, ...] = ()


def has_shape(value: Any, shape: Any) -> bool:
    """Whether a value is whole: a type stands for any value of it but an empty string, a dict for exactly its
    keys, a list for exactly its items, a tuple for any number of items of its one shape, and the rest for itself.
    """
    if isinstance(shape, type):
        return type(value) is shape and value != ""
    if isinstance(shape, tuple):
        return isinstance(value, list) and all(has_shape(item, shape[0]) for item in value)
    if type(value) is not type(shape):
        return False
    if isinstance(shape, dict):
        return value.keys() == shape.keys() and all(has_shape(value[key], item) for key, item in shape.items())
    if isinstance(shape, list):
        return len(value) == len(shape) and all(map(has_shape, value, shape))
    return value == shape


INVOICE_MSAT = 10_000_000  # what the simulated provider asks for one month


def restart_path(*, paid: bool = True) -> dict[str, Any]:
    return {"outcome": str, "operation_status": "succeeded" if paid else "failed", "invoice_requests": int(paid),
            "costs_msat": [INVOICE_MSAT] * paid,
            # An unpaid order costs nothing.
            "balance_minor": int if paid else 0, "accrual_minor": int if paid else 0}


def restart_misbilled(paths: dict[str, Any]) -> list[str]:
    """The paid paths whose billing read is not that of the uninterrupted run."""
    def read(path: str) -> tuple[int, int]:
        return paths[path]["balance_minor"], paths[path]["accrual_minor"]

    return [path for path in paths if path != "after_order" and read(path) != read("uninterrupted")]


def drill_path(*, paid: bool = False, ordered: bool = True, invoice_requests: int = 1) -> dict[str, Any]:
    """What one path of the canary drill records: paid, or ordered and resolved absent, or never ordered."""
    amount = str(INVOICE_MSAT) if paid else None
    return {
        "outcome": str, "operation_status": "succeeded" if paid else "failed",
        "resolution": "absent" if ordered and not paid else None,
        "registration": "1" if ordered else None, "sweep_deleted_keys": [1] * ordered,
        "listings": {"machines": [], "keys": []},
        "billing": {
            "currencies": ({"currency": str, "balance_minor": int, "accrual_minor": int,
                            "accrued_months": ({"billing_period": str, "amount_minor": int},)},),
            "coverage_complete": bool,
            "order": {"decoded_invoice_msat": amount, "payment_msat": amount} if ordered else None},
        "drill_record": {"costs_minor": [INVOICE_MSAT] * paid, "payments_minor": [INVOICE_MSAT] * paid},
        "invoice_requests": invoice_requests, "provider_orders": int(ordered), "rail_submissions": int(paid),
        "debits": ["first_unit_debit"] * paid, "deficiencies": []}


def drill_misbilled(paths: dict[str, Any]) -> list[str]:
    """The paths whose BTC balance and accrual are not both the drill's own costs less its payments.

    No BTC entry reads as zero, as in the drill. The months of an entry add up to its accrual.
    """
    def misbilled(path: dict[str, Any]) -> bool:
        unpaid = sum(path["drill_record"]["costs_minor"]) - sum(path["drill_record"]["payments_minor"])
        reads = [(btc["balance_minor"], btc["accrual_minor"], sum(m["amount_minor"] for m in btc["accrued_months"]))
                 for btc in path["billing"]["currencies"] if btc["currency"] == "BTC"]
        return any(read != (unpaid,) * 3 for read in reads or [(0, 0, 0)])

    return [name for name, path in paths.items() if misbilled(path)]


# By the test file that writes it. Each run gets its own, in its own private directory.
JOURNEY_REPORTS = {
    "test_restart_journey.py": JourneyReport(
        "PROVISIOND_RESTART_REPORT", "restart-journey-report.json", "CNF-388 (subset)",
        {"uninterrupted": restart_path(), "after_order": restart_path(paid=False), "after_invoice": restart_path(),
         "after_payment": restart_path(), "mid_delete": restart_path(), "mid_sweep": restart_path()},
        restart_misbilled,
        ("late_attach_pay_first", "startup_wait", "direct_read", "widened_window", "widened_resolution", "no_account",
         "independent_passes", "late_attach", "upgrade", "startup_summary")),
    "test_canary_drill.py": JourneyReport(
        "PROVISIOND_DRILL_REPORT", "canary-drill-report.json", "CNF-386",
        {"clean": drill_path(paid=True), "kill_after_order": drill_path(invoice_requests=0),
         "kill_after_invoice_marker": drill_path(),
         "orders_disabled_while_queued": drill_path(ordered=False, invoice_requests=0),
         "duplicate_payer": drill_path(paid=True)},
        drill_misbilled),
}


@dataclass(frozen=True)
class HarnessJourney:
    """Every step a harness journey takes and every check it makes, in order, from its first to its cleanup."""

    steps: tuple[str, ...]
    checks: tuple[str, ...]


_BUILD_CHECKS = ("build_source", "build_artifacts")
_FINAL_CHECKS = ("cleanup", "step_inventory", "invocation_cleanup", "source_digest")
_MONEY_CHECKS = ("ledger_append_only", "money_transition")
# By case, as tests/postgres/journey.py and multi_provider.py make them. The report's own list proves nothing.
HARNESS_JOURNEYS = {
    "journey_smoke": HarnessJourney(
        ("boot", "enrol", "fund", "order_claim_settlement", "delete", "cleanup"),
        (*_BUILD_CHECKS, "order_settled", "one_order", "deleted", "one_order",
         "provider_drain", "one_order", *_FINAL_CHECKS)),
    "journey_full": HarnessJourney(
        ("boot", "enrol", "fund", "lost_order_reply", "engine_restart_reconciliation", "api_restart", "delete",
         "cleanup"),
        (*_BUILD_CHECKS, *_MONEY_CHECKS, *_MONEY_CHECKS, *_MONEY_CHECKS, "one_order", *_MONEY_CHECKS,
         "engine_restart", "order_settled", "one_order", *_MONEY_CHECKS, "api_restart", "one_order", *_MONEY_CHECKS,
         "deleted", "one_order", *_MONEY_CHECKS, "provider_drain", "one_order", *_FINAL_CHECKS)),
    "journey_multi_provider": HarnessJourney(
        ("boot_multi_provider", "enrol", "fund", "selection_admission", "selection_binding", "cleanup"),
        (*_BUILD_CHECKS, "merged_catalogue", "collision", "named-simulator", "named-lnvps", "other-kind-ineligible",
         "other-kind-ineligible", "named-bypasses-ranking", "null-account", "empty-account", "lookup-boundaries",
         "unassigned-cheaper", "account_unreachable", "credentials_rejected", "terminated", "disabled-allow_orders",
         "disabled-capabilities", "past-listing-age", "at-listing-age", "absent-listing", "absent-offer",
         "unsellable-offer", "unassigned-a", "none-eligible", "none-eligible", "both-priced", "one-priceable",
         "rate_ranking", "closed-channel", "effective-runway-floor", "catalogue-effective-runway",
         "lost-healthy", "bound_needs_reconciliation", "bound_succeeded",
         "lost-account_unreachable", "bound_needs_reconciliation", "bound_succeeded",
         "reject-then-sim-b", "bound_failed", "fresh-sim-b", "reject-then-sim-a", "bound_failed", "fresh-sim-a",
         "queued-termination", "bound_failed", "provider_drain", *_FINAL_CHECKS)),
}
# What the two cleanup checks must have found.
CLEANUP_FACTS = {
    "cleanup": {"remaining": [], "live_children": [], "reserved_ports": [], "listeners": [],
                "authentication_material_removed": True},
    "invocation_cleanup": {"remaining": []},
}


@dataclass(frozen=True)
class Scenario:
    id: str
    lifecycle_class: str
    title: str
    command: str
    witnesses: tuple[str, ...]
    partial: dict[str, tuple[str, ...]]
    default_evidence: str | None
    # Records other than a pass that the command always makes: {control: exit status}, and tests not run.
    negative_controls: dict[str, int]
    not_run: tuple[str, ...]
    # What a run may hold beside passes: states and exits, each bound to its child, event and field, and a state also
    # to one of the sets of facts that the catalog declares for the rest of the same object; commands that fail, each
    # bound to its child, arguments and number; the exit status of a named passing test; and the error that the
    # record of a named witness quotes, because the test made the product fail with it on purpose.
    allowed: dict[Allowance, list[dict[str, Any]]]
    command_rules: tuple[CommandRule, ...]
    record_exits: dict[str, int]
    record_errors: dict[str, str]
    # The scenarios that the command runs as children, in order, each with a manifest of its own.
    children: tuple[str, ...]
    # The line of the one map row that each claim rests on.
    claim_lines: dict[str, int]
    source: dict[str, Any]

    @property
    def timeouts(self) -> tuple[CommandRule, ...]:
        """The timeouts a test forces. A run must hold every one."""
        return tuple(rule for rule in self.command_rules if rule.fault == TIMEOUT)

    @property
    def claims(self) -> tuple[str, ...]:
        return tuple(cnf_sorted(self.partial))

    @property
    def claim_scope(self) -> str:
        return "partial" if self.partial else "none"

    @property
    def argv(self) -> list[str]:
        return shlex.split(self.command)

    @property
    def is_unittest(self) -> bool:
        return self.argv[1] == "-m"

    @property
    def report(self) -> JourneyReport | None:
        return JOURNEY_REPORTS.get(self.argv[self.argv.index("-p") + 1]) if self.is_unittest else None

    @property
    def journey_case(self) -> str | None:
        """The case of a harness journey, whose manifest holds its own report."""
        argv = self.argv
        return argv[argv.index("--case") + 1] if {"journey", "--case"} <= set(argv) else None

    @property
    def raw_kind(self) -> str:
        return "unittest log" if self.is_unittest else "harness manifest"

    @property
    def non_passing_records(self) -> list[dict[str, Any]]:
        """What a recorded run must state, exactly, beside its passing tests."""
        return [
            *({"test": name, "result": NEGATIVE, "exit_status": status}
              for name, status in self.negative_controls.items()),
            *({"test": name, "result": NOT_RUN} for name in self.not_run)]


@dataclass(frozen=True)
class WholeItem:
    id: str
    scenarios: tuple[str, ...]
    source: dict[str, Any]


class Catalog(dict[str, Scenario]):
    """The scenarios by id, and the items whose every map row the scenarios can show together."""

    whole_items: dict[str, WholeItem]


HARNESS_COMMAND_RE = re.compile(
    r"python3 tests/postgres/harness\.py --phase [a-z0-9-]+(?: --case [a-z0-9_]+)? --jobs [1-9]\d?")
UNITTEST_COMMAND_RE = re.compile(
    r"python3 -m unittest discover -s tests/postgres -p test_[a-z0-9_]+\.py(?: -k test_[a-z0-9_]+)?")


def load_scenario(raw: Any, label: str, universe: ChecklistUniverse) -> Scenario:
    check_keys(raw, SCENARIO_FIELDS, set(), label)
    name = raw["id"]
    if not isinstance(name, str) or not SLUG_RE.fullmatch(name):
        raise fail("invalid_schema", f"{label}: invalid scenario id")
    label = f"scenario {name!r}"
    if raw["lifecycle_class"] not in APPROVED_LIFECYCLE_CLASSES:
        raise fail("invalid_lifecycle", f"{label}: unknown lifecycle class {raw['lifecycle_class']!r}")
    if not isinstance(raw["title"], str) or not raw["title"].strip():
        raise fail("invalid_schema", f"{label}: missing title")
    if raw["requires_live_provider"] is not False or raw["expected_verdict"] != "pass":
        raise fail("invalid_schema", f"{label}: a simulator scenario needs no live provider and expects a pass")
    command = raw["command"]
    if not isinstance(command, str) or not (
            HARNESS_COMMAND_RE.fullmatch(command) or UNITTEST_COMMAND_RE.fullmatch(command)):
        raise fail("invalid_command", f"{label}: not a tests/postgres harness or unittest command")

    witnesses = string_list(raw["witnesses"], f"{label} witnesses", allow_empty=False)
    partial: dict[str, tuple[str, ...]] = {}
    claim_lines: dict[str, int] = {}
    if not isinstance(raw["partial_claims"], list):
        raise fail("invalid_schema", f"{label}: partial_claims must be a list")
    for claim in raw["partial_claims"]:
        check_keys(claim, {"id", "map_arm", "witnesses"}, set(), f"{label} partial_claims")
        cid = claimable_item(claim["id"], universe, label)
        if cid in partial:
            raise fail("duplicate_claim", f"{label}: {cid} is claimed twice")
        required = string_list(claim["witnesses"], f"{label} {cid} witnesses", allow_empty=False)
        if not set(required) <= set(witnesses):
            raise fail("invalid_claim", f"{label}: {cid} names a witness the scenario does not list")
        row = map_row(cid, claim["map_arm"], universe, label)
        if row.status == "not implemented":
            raise fail("map_mismatch", f"{label}: the {CONFORMANCE_MAP} row for {cid} is not implemented")
        claim_lines[cid] = row.line
        partial[cid] = tuple(required)
    if raw["claim_scope"] != ("partial" if partial else "none"):
        raise fail("scope_mismatch", f"{label}: claim_scope {raw['claim_scope']!r} does not match its claims")
    if raw["default_evidence"] is not None and not isinstance(raw["default_evidence"], str):
        raise fail("invalid_path", f"{label}: default_evidence must be null or a path")

    controls: dict[str, int] = {}
    not_run: list[str] = []
    for field_name, keys in (("expected_negative_controls", {"test", "exit_status"}),
                             ("allowed_non_target_not_run", {"test", "reason"})):
        if not isinstance(raw[field_name], list):
            raise fail("invalid_schema", f"{label}: {field_name} must be a list")
        for record in raw[field_name]:
            check_keys(record, keys, set(), f"{label} {field_name}")
            test = record["test"]
            if not isinstance(test, str) or not test or test in controls or test in not_run:
                raise fail("invalid_schema", f"{label}: {field_name} needs distinct test names")
            if test in witnesses:
                raise fail("invalid_claim", f"{label}: the witness {test!r} cannot be declared as anything but a pass")
            if "reason" in keys:
                if not isinstance(record["reason"], str) or not record["reason"].strip():
                    raise fail("invalid_schema", f"{label}: {test} needs the reason it is not run")
                not_run.append(test)
            else:
                controls[test] = nonzero_exit(record["exit_status"], f"{label} {test}")
    argv = shlex.split(command)
    if "journey" in argv and ("--case" not in argv or argv[argv.index("--case") + 1] not in HARNESS_JOURNEYS):
        raise fail("invalid_command", f"{label}: names no harness journey whose steps and checks are known")
    children = tuple(string_list(raw["child_scenarios"], f"{label} child_scenarios"))
    exits = raw["expected_nonzero_exits"]
    check_keys(exits, {"commands", "events", "timeouts", "records"}, set(), f"{label} expected_nonzero_exits")
    if not isinstance(exits["records"], dict):
        raise fail("invalid_schema", f"{label}: the records of expected_nonzero_exits must be an object")
    allowed: dict[Allowance, list[dict[str, Any]]] = {}
    rules: list[CommandRule] = []

    def child_of(field_name: str, record: dict[str, Any]) -> str | None:
        if "child" in record and record["child"] not in children:
            raise fail("invalid_schema", f"{label}: {field_name} names the unknown child {record['child']!r}")
        return record.get("child")

    def declare(field_name: str, records: Any, keys: set[str]) -> None:
        """Commands that fail. One without a max_count may do so once."""
        if not isinstance(records, list):
            raise fail("invalid_schema", f"{label}: {field_name} must be a list")
        for record in records:
            check_keys(record, {"command", "arguments", *keys}, {"child", "max_count", "until_success"},
                       f"{label} {field_name}")
            command, arguments = record["command"], record["arguments"]
            count, until = record.get("max_count", 1), record.get("until_success", False)
            if not isinstance(command, str) or not command.strip() or not isinstance(arguments, str):
                raise fail("invalid_schema", f"{label}: {field_name} needs a command and its arguments")
            if type(count) is not int or count < 1 or type(until) is not bool:
                raise fail("invalid_schema", f"{label}: {field_name}: invalid max_count or until_success")
            try:
                shlex.split(arguments)
            except ValueError:
                raise fail("invalid_schema", f"{label}: {field_name}: malformed arguments") from None
            fault = nonzero_exit(record["exit_status"], f"{label} {field_name}") if keys else TIMEOUT
            arguments = arguments.replace(ARCHIVED_LOOPBACK, FIXTURE_LOOPBACK)
            rule = CommandRule(child_of(field_name, record), command, arguments, fault, count, until)
            if any((rule.child, rule.command, rule.arguments, rule.fault) == (
                    known.child, known.command, known.arguments, known.fault) for known in rules):
                raise fail("invalid_schema", f"{label}: {field_name} repeats {record}")
            rules.append(rule)

    def allow(field_name: str, records: Any, keys: tuple[str, ...], key_of: Callable[[dict[str, Any]], tuple],
              optional: frozenset[str] = frozenset()) -> None:
        if not isinstance(records, list):
            raise fail("invalid_schema", f"{label}: {field_name} must be a list")
        for record in records:
            check_keys(record, set(keys), {"child", *optional}, f"{label} {field_name}")
            names = [record[key] for key in keys if key != "exit_status"]
            if not all(isinstance(name, str) and name.strip() for name in names):
                raise fail("invalid_schema", f"{label}: {field_name} needs a name for each of {names}")
            if "exit_status" in record:
                nonzero_exit(record["exit_status"], f"{label} {field_name}")
            # A refused reply or a failed state is one that the test provokes only with its error or other facts beside
            # it. Only a false that is no such verdict, as in {"returned_outcome": false}, may stand without them.
            last = key_name(record["field"].replace("[]", "").rpartition(".")[2])
            bound = "value" in record and (record["value"] != "false" or bool(TRUE_KEY_RE.search(last)))
            if (bound or "siblings" in record) and not is_facts(record.get("siblings")):
                raise fail("invalid_schema", f"{label}: {field_name} needs the facts beside {names}")
            siblings = record.get("siblings", {})
            if any(key_name(key) == last for key in siblings):
                raise fail("invalid_schema", f"{label}: {field_name} names the field itself beside {names}")
            known = allowed.setdefault((child_of(field_name, record), *key_of(record)), [])
            if siblings in known or known and not (siblings and all(known)):
                raise fail("invalid_schema", f"{label}: {field_name} repeats {record}")
            known.append(siblings)

    declare("commands", exits["commands"], {"exit_status"})
    declare("timeouts", exits["timeouts"], set())
    allow("events", exits["events"], ("event", "field", "exit_status"),
          lambda r: (r["event"], r["field"], r["exit_status"]))
    failures = raw["expected_failures"]
    if not isinstance(failures, list):
        raise fail("invalid_schema", f"{label}: expected_failures must be a list")
    # One that names a test is the whole error in the record of that witness. The others are fields of events.
    quoted = [record for record in failures if isinstance(record, dict) and "test" in record]
    allow("expected_failures", [record for record in failures if record not in quoted], ("event", "field", "value"),
          lambda r: (r["event"], r["field"], r["value"]), frozenset({"siblings"}))
    record_errors: dict[str, str] = {}
    for record in quoted:
        check_keys(record, {"test", "error"}, set(), f"{label} expected_failures")
        test, error = record["test"], record["error"]
        if test not in witnesses or test in record_errors or not isinstance(error, str) or not error.strip():
            raise fail("invalid_schema", f"{label}: expected_failures needs one error for a witness, not {record}")
        record_errors[test] = error
    record_exits = {test: nonzero_exit(value, f"{label} {test}") for test, value in exits["records"].items()}
    if record_exits.keys() & {*witnesses, *controls, *not_run}:
        raise fail("invalid_schema", f"{label}: expected_nonzero_exits names a witness or control")
    scenario = Scenario(name, raw["lifecycle_class"], raw["title"], command, tuple(witnesses), partial,
                        raw["default_evidence"], controls, tuple(not_run), allowed, tuple(rules),
                        record_exits, record_errors, children, claim_lines, raw)
    if scenario.is_unittest and (
            controls or not_run or allowed or rules or record_exits or record_errors or children):
        raise fail("invalid_schema", f"{label}: a unittest run has no records other than passing tests")
    return scenario


def nonzero_exit(value: Any, label: str) -> int:
    if type(value) is not int or value == 0 or not -64 <= value <= 255:
        raise fail("invalid_schema", f"{label}: expected a non-zero exit status")
    return value


def claimable_item(cid: Any, universe: ChecklistUniverse, label: str) -> str:
    if not isinstance(cid, str) or not CNF_EXACT_RE.fullmatch(cid):
        raise fail("invalid_claim", f"{label}: malformed claim id {cid!r}")
    if cid in OWNER_GATED_SET:
        raise fail("owner_gated_item", f"{label}: {cid} needs a real provider account")
    if cid in universe.excluded:
        raise fail("excluded_item", f"{label}: {cid} does not apply to a single-account pilot")
    if cid not in universe.claimable_ids:
        raise fail("unknown_claim", f"{label}: {cid} is in neither {OPEN_ITEMS} nor {CONFORMANCE_MAP}")
    return cid


def map_row(cid: str, arm: Any, universe: ChecklistUniverse, label: str) -> MapRow:
    """The one map row for `cid` that holds the text `arm`. Text that fits several rows names none."""
    if not isinstance(arm, str) or not arm.strip():
        raise fail("invalid_claim", f"{label}: {cid} names no conformance-map arm")
    rows = [row for row in universe.rows_for(cid) if arm in row.text]
    if len(rows) != 1:
        raise fail("map_mismatch", f"{label}: {len(rows)} {CONFORMANCE_MAP} rows for {cid} have arm {arm!r}, not 1")
    return rows[0]


def row_names(row: MapRow, witness: str, repo_root: Path) -> bool:
    """Whether the row, or a passing record in evidence it links, names the test. This ties a witness to a row."""
    if re.search(rf"(?<![\w-]){re.escape(witness)}(?![\w-])", row.text):
        return True
    return any(witness in recorded_passes(repo_root / name) for name in row.evidence if name.endswith(".json"))


def recorded_passes(path: Path) -> set[str]:
    records = load_json_object(path, path.name).get("scenarios")
    return {record["test"] for record in records if isinstance(record, dict) and isinstance(record.get("test"), str)
            and is_pass(record.get("result"))} if isinstance(records, list) else set()


def load_whole_item(
    raw: Any, scenarios: Mapping[str, Scenario], universe: ChecklistUniverse, repo_root: Path,
) -> WholeItem:
    """An item the catalog marks whole: one arm for every map row, each demonstrated and linked.

    An arm names its row by requirement and text. Its scenario must claim the item on that same row, with
    the arm's witnesses, and the row or its evidence must name them. No witness serves two rows.
    """
    check_keys(raw, {"id", "arms"}, set(), "whole_items")
    cid = claimable_item(raw["id"], universe, "whole_items")
    label = f"whole item {cid}"
    if not isinstance(raw["arms"], list) or not raw["arms"]:
        raise fail("invalid_schema", f"{label}: arms must be a non-empty list")
    covered: set[int] = set()
    used: dict[str, int] = {}
    for arm in raw["arms"]:
        check_keys(arm, {"requirement", "map_arm", "scenario", "witnesses"}, set(), label)
        scenario = scenarios.get(arm["scenario"]) if isinstance(arm["scenario"], str) else None
        if scenario is None or cid not in scenario.partial:
            raise fail("invalid_claim", f"{label}: scenario {arm['scenario']!r} does not claim it")
        row = map_row(cid, arm["map_arm"], universe, label)
        if arm["requirement"] != row.requirement:
            raise fail("map_mismatch", f"{label}: line {row.line} of {CONFORMANCE_MAP} is the row of "
                                       f"{row.requirement!r}, not of {arm['requirement']!r}")
        if scenario.claim_lines[cid] != row.line:
            raise fail("invalid_claim", f"{label}: scenario {scenario.id!r} claims it on line "
                                        f"{scenario.claim_lines[cid]} of {CONFORMANCE_MAP}, not on line {row.line}")
        if row.line in covered:
            raise fail("duplicate_claim", f"{label}: two arms name line {row.line} of {CONFORMANCE_MAP}")
        covered.add(row.line)
        for witness in string_list(arm["witnesses"], f"{label} witnesses", allow_empty=False):
            if witness not in scenario.partial[cid]:
                raise fail("invalid_claim",
                           f"{label}: {witness!r} is not a witness of the claim in scenario {scenario.id!r}")
            if witness in used:
                raise fail("duplicate_claim", f"{label}: {witness!r} serves lines {used[witness]} and {row.line}")
            used[witness] = row.line
            if not row_names(row, witness, repo_root):
                raise fail("map_mismatch", f"{label}: neither line {row.line} of {CONFORMANCE_MAP} nor its evidence "
                                           f"names {witness!r}")
    rows = universe.rows_for(cid)
    missing = [row.line for row in rows if row.line not in covered]
    if missing:
        raise fail("map_mismatch", f"{label}: its arms cover {len(covered)} of its {len(rows)} map rows; "
                                   f"lines {missing} of {CONFORMANCE_MAP} have no arm")
    weak = [row.line for row in rows if row.status != "demonstrated" or not row.linked]
    if weak:
        raise fail("map_mismatch",
                   f"{label}: lines {weak} of {CONFORMANCE_MAP} are not demonstrated with linked evidence")
    return WholeItem(cid, tuple(arm["scenario"] for arm in raw["arms"]), raw)


def load_scenarios(path: Path, universe: ChecklistUniverse, repo_root: Path) -> Catalog:
    label = "scenario catalog"
    data = load_json_object(path, label)
    private = scan_private(data, label)
    if private:
        raise CompilerError(private)
    check_keys(data, {"schema_version", "description", "lifecycle_classes", "owner_gated_real_account_items",
                      "whole_items", "scenarios"}, set(), label)
    if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise fail("invalid_schema", f"{label}: schema_version must be {SCHEMA_VERSION}")
    if data["lifecycle_classes"] != list(APPROVED_LIFECYCLE_CLASSES):
        raise fail("invalid_lifecycle", f"{label}: lifecycle_classes are not the approved classes in order")
    gated = data["owner_gated_real_account_items"]
    if not isinstance(gated, list) or not all(isinstance(item, dict) for item in gated) or [
            item.get("id") for item in gated] != list(OWNER_GATED_REAL_ACCOUNT_ITEMS):
        raise fail("owner_gated_item", f"{label}: the owner-gated items are not {OWNER_GATED_REAL_ACCOUNT_ITEMS}")
    if not isinstance(data["scenarios"], list) or not data["scenarios"]:
        raise fail("invalid_schema", f"{label}: scenarios must be a non-empty list")

    scenarios = Catalog()
    scenarios.whole_items = {}
    issues: list[Issue] = []
    for index, raw in enumerate(data["scenarios"]):
        try:
            scenario = load_scenario(raw, f"scenarios[{index}]", universe)
            if scenario.id in scenarios:
                raise fail("duplicate_scenario", f"duplicate scenario id {scenario.id!r}")
            scenarios[scenario.id] = scenario
            if scenario.default_evidence is not None:
                validate_artifact(scenario, scenario.default_evidence, repo_root=repo_root,
                                  spec_commit=universe.spec_commit, expected_commit=None)
        except CompilerError as exc:
            issues += exc.issues
    if not isinstance(data["whole_items"], list):
        raise fail("invalid_schema", f"{label}: whole_items must be a list")
    for raw in data["whole_items"] if not issues else ():
        try:
            item = load_whole_item(raw, scenarios, universe, repo_root)
            if item.id in scenarios.whole_items:
                raise fail("duplicate_claim", f"whole item {item.id} is listed twice")
            scenarios.whole_items[item.id] = item
        except CompilerError as exc:
            issues += exc.issues
    missing = [lc for lc in APPROVED_LIFECYCLE_CLASSES if lc not in {s.lifecycle_class for s in scenarios.values()}]
    if missing and not issues:
        issues.append(issue("invalid_lifecycle", f"{label}: no scenario for {missing}"))
    if issues:
        raise CompilerError(issues)
    return scenarios


# --- Evidence ---------------------------------------------------------------------------------

EXPECTED_KEYS = ("expected_commit", "target_commit")
MANIFEST_KIND = "evidence-run-manifest"
ARTIFACT_KIND = "evidence-scenario-run"
RAW_KIND = "evidence-raw-run"


@dataclass(frozen=True)
class Artifact:
    path: str
    sha256: str
    implementation_commit: str
    specification_commit: str | None
    raw_sha256: str


RAW_RECORD_FIELDS = {
    "kind", "path", "sha256", "result", "exit_status", "clean_tree", "implementation_commit", "specification_commit",
    "records",
}
# The raw run file beside an artifact: what the command itself wrote, whole but for redacted private strings.
# source_sha256 is the digest of the unredacted original, which stays in the private root.
RAW_RUN_FIELDS = {
    "schema_version", "kind", "scenario_id", "command", "exit_status", "clean_tree", "implementation_commit",
    "specification_commit", "source_sha256", "record", "reports",
}


def raw_record_issues(
    data: dict[str, Any], scenario: Scenario, label: str, *, artifact_path: str, repo_root: Path,
) -> list[Issue]:
    """An artifact is a summary: it must identify the run record it was made from and agree with it.

    The record is a file in the repository. It is read, its digest computed, and its own content checked.
    """
    record, label = data.get("raw_record"), f"{label}.raw_record"
    if record is None:
        return [issue("missing_raw_record", f"{label}: the artifact names no underlying run record")]
    try:
        check_keys(record, RAW_RECORD_FIELDS, set(), label)
    except CompilerError as exc:
        return exc.issues
    found = []
    if record["kind"] != scenario.raw_kind:
        found.append(issue("invalid_raw_record", f"{label}: kind is not {scenario.raw_kind!r}"))
    if not isinstance(record["sha256"], str) or not HEX64_RE.fullmatch(record["sha256"]):
        found.append(issue("invalid_raw_record", f"{label}: sha256 is not a SHA-256 digest"))
    if record["result"] != "pass" or type(record["exit_status"]) is not int or record["clean_tree"] is not True:
        found.append(issue("invalid_raw_record", f"{label}: does not record a passing run of a clean tree"))
    for key in ("implementation_commit", "specification_commit"):
        if record[key] != data.get(key):
            found.append(issue("invalid_raw_record", f"{label}: {key} is not the artifact's"))
    total = sum(len(value) for value in (data.get("scenarios"), data.get("non_passing")) if isinstance(value, list))
    if type(record["records"]) is not int or record["records"] != total:
        found.append(issue("invalid_raw_record", f"{label}: records is not the {total} the artifact lists"))
    try:
        canonical, resolved = repo_path(record["path"], f"{label}.path", repo_root, prefix="evidence/")
        if canonical == artifact_path:
            raise fail("invalid_raw_record", f"{label}: the artifact names itself as its run record")
        text = read_text(resolved, canonical)
        if hashlib.sha256(text.encode()).hexdigest() != record["sha256"]:
            raise fail("digest_mismatch", f"{label}: sha256 is not that of {canonical}")
        passed, other = raw_run_records(parse_json_object(text, canonical), scenario, canonical,
                                        head=data.get("implementation_commit"),
                                        spec_commit=data.get("specification_commit"))
        if data.get("scenarios") != passed or data.get("non_passing", []) != other:
            raise fail("raw_record_mismatch", f"{label}: the artifact does not list the records of {canonical}")
    except CompilerError as exc:
        found += exc.issues
    return found


def raw_run_records(
    raw: dict[str, Any], scenario: Scenario, label: str, *, head: Any, spec_commit: Any, private: bool = False,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """(passing tests, declared other records) of one raw run, checked at every depth.

    `private`: the run as written, before its private strings are redacted.
    """
    check_keys(raw, RAW_RUN_FIELDS, set(), label)
    if not private:
        raw = replace_archive_text(raw, ARCHIVED_LOOPBACK, FIXTURE_LOOPBACK)
    issues = [] if private else scan_private(raw, label)
    for key, expected in (("schema_version", SCHEMA_VERSION), ("kind", RAW_KIND), ("scenario_id", scenario.id),
                          ("command", scenario.command), ("exit_status", 0), ("clean_tree", True),
                          ("implementation_commit", head), ("specification_commit", spec_commit)):
        if type(raw[key]) is not type(expected) or raw[key] != expected:
            issues.append(issue("raw_record_mismatch", f"{label}: {key} is not that of the recorded run"))
    if not isinstance(raw["source_sha256"], str) or not HEX64_RE.fullmatch(raw["source_sha256"]):
        issues.append(issue("invalid_raw_record", f"{label}: source_sha256 is not a SHA-256 digest"))
    record, reports = raw["record"], raw["reports"]
    journey = scenario.report
    if not isinstance(record, dict) or not isinstance(reports, dict) or not reports.keys() <= {
            journey.name if journey else None}:
        raise fail("invalid_schema", f"{label}: record and reports must be objects, and reports hold only the "
                                     "scenario's own")
    if journey:
        issues += report_issues(reports.get(journey.name), journey, head, spec_commit, f"{label}: {journey.name}")
    passed: list[dict[str, str]] = []
    other: list[dict[str, Any]] = []
    try:
        if scenario.is_unittest:
            check_keys(record, {"stderr"}, set(), f"{label}: record")
            if not isinstance(record["stderr"], list) or not all(isinstance(line, str) for line in record["stderr"]):
                raise fail("invalid_schema", f"{label}: stderr must be a list of lines")
            passed = unittest_records("\n".join(record["stderr"]), scenario.witnesses)
        else:
            passed, other = harness_records(record, scenario, head, spec_commit, f"{label}: harness manifest")
    except CompilerError as exc:
        issues += exc.issues
    if issues:
        raise CompilerError(issues)
    return passed, other


def report_issues(report: Any, journey: JourneyReport, head: Any, spec_commit: Any, label: str) -> list[Issue]:
    """The report a journey wrote about itself must be there, whole, of this run, and pass throughout."""
    if not isinstance(report, dict) or not report:
        return [issue("missing_report", f"{label}: the journey's report is missing or empty")]
    found = verdict_issues(report, label, product=PRODUCT_STATE_KEYS) + cleanliness(report, label)[1]
    if not is_pass(report.get("result")):
        found.append(issue("scenario_failed", f"{label}: its result is not a pass"))
    if report.get("implementation_commit") != head:
        found.append(issue("commit_mismatch", f"{label}: implementation_commit is not that of the run"))
    if report.get("specification_commit") != spec_commit:
        found.append(issue("spec_mismatch", f"{label}: specification_commit is not the {SPEC_LOCK} commit"))
    if report.get("clean_tree") is not True:
        found.append(issue("dirty_tree", f"{label}: the journey did not record a clean tree"))
    if report.get("item") != journey.item or report.get("live") is not False:
        found.append(issue("incomplete_report", f"{label}: not a simulator report on {journey.item}"))
    for key, names in (("paths", journey.paths), ("cases", journey.cases)):
        entries = report.get(key, {})
        if not isinstance(entries, dict) or entries.keys() != set(names):
            found.append(issue("incomplete_report", f"{label}: its {key} are not the {len(names)} of the journey"))
    for name, entry in report["paths"].items() if isinstance(report.get("paths"), dict) else ():
        shape = journey.paths.get(name, {})
        if not isinstance(entry, dict) or not is_pass(entry.get("outcome")) or entry.keys() != shape.keys():
            found.append(issue("incomplete_report", f"{label}: path {name!r} has no passing outcome or not its fields"))
        elif wrong := [key for key in shape if not has_shape(entry[key], shape[key])]:
            found.append(issue("incomplete_report", f"{label}: path {name!r} does not hold what it must in {wrong}"))
    # Amounts are compared across paths, so only once every path is there and whole.
    if has_shape(report.get("paths"), journey.paths) and (wrong := journey.misbilled(report["paths"])):
        found.append(issue("incomplete_report", f"{label}: the billing of {wrong} is not what the journey asserts"))
    for name, verdict in report["cases"].items() if isinstance(report.get("cases"), dict) else ():
        if not is_pass(verdict):
            found.append(issue("incomplete_report", f"{label}: case {name!r} has no passing verdict"))
    return found


def harness_journey_issues(raw: Mapping[str, Any], case: str, label: str) -> list[Issue]:
    """The report inside the manifest of a harness journey: every step and check of its case, each a pass."""
    report, journey = raw.get("journey"), HARNESS_JOURNEYS[case]
    if not isinstance(report, dict) or not report:
        return [issue("missing_report", f"{label}: the journey's report is missing or empty")]
    found = []
    if report.get("case") != case or report.get("mode") != "passing" or any(
            report.get(key) != [] for key in ("failures", "findings", "expected_findings")):
        found.append(issue("incomplete_report", f"{label}: not a whole passing journey of {case!r}"))
    if report.get("declared_steps") != list(journey.steps) or report.get("observed_steps") != [
            [name, edge] for name in journey.steps for edge in ("start", "end")]:
        found.append(issue("incomplete_report", f"{label}: its steps are not the {len(journey.steps)} of {case!r}"))
    checks = report.get("checks")
    checks = checks if isinstance(checks, list) else []
    if not checks or not all(isinstance(check, dict) and is_pass(check.get("result")) for check in checks):
        found.append(issue("failed_verdict", f"{label}: not every check of the journey is a pass"))
    named = [check for check in checks if isinstance(check, dict)]
    if [check.get("check") for check in named] != list(journey.checks):
        found.append(issue("incomplete_report", f"{label}: its checks are not the {len(journey.checks)} of {case!r}"))
    for check in named:
        facts = CLEANUP_FACTS.get(check["check"], {}) if isinstance(check.get("check"), str) else {}
        if any(key not in check or check[key] != value for key, value in facts.items()):
            found.append(issue("incomplete_report", f"{label}: the check {check['check']!r} found something left"))
    return found


def validate_artifact(
    scenario: Scenario, raw_path: Any, *, repo_root: Path, spec_commit: str, expected_commit: str | None,
    historical: bool = False,
) -> Artifact:
    """Check one recorded run. Strict checks bind it to the scenario, HEAD, the spec pin and a clean tree."""
    canonical, resolved = repo_path(raw_path, f"{scenario.id} evidence_path", repo_root, prefix="evidence/")
    label = canonical
    text = read_text(resolved, label)
    data = parse_json_object(text, label)
    issues = scan_private(data, label)
    # Only the records the catalog declares for this scenario may be anything but a pass.
    if data.get("non_passing", []) != scenario.non_passing_records:
        issues.append(issue("undeclared_record", f"{label}: non_passing is not what the catalog declares"))
        issues += verdict_issues(data, label)
    else:
        issues += verdict_issues({key: value for key, value in data.items() if key != "non_passing"}, label)
    issues += raw_record_issues(data, scenario, label, artifact_path=canonical, repo_root=repo_root)
    stated, dirty = cleanliness(data, label)
    issues += dirty

    commits: dict[str, str | None] = {}
    for kind, keys in (("implementation", COMMIT_KEYS), ("base", BASE_COMMIT_KEYS), ("specification", SPEC_KEYS)):
        try:
            commits[kind] = recorded_commits(data, keys, label, kind)
        except CompilerError as exc:
            issues += exc.issues
            commits[kind] = None
    # A nested record cannot stand in for the artifact's own statement.
    implementation = commits["implementation"] if "implementation_commit" in data else None
    specification = commits["specification"] if "specification_commit" in data else None
    if commits["base"] and implementation and commits["base"] != implementation:
        issues.append(issue("commit_conflict", f"{label}: implementation_base is not the tested commit"))
    if implementation is None:
        issues.append(issue("missing_commit", f"{label}: no valid implementation commit"))
    elif expected_commit is not None and implementation != expected_commit:
        issues.append(issue(
            "commit_mismatch", f"{label}: tested {implementation[:12]}, expected {expected_commit[:12]}"))
    if not is_pass(data.get("result")):
        issues.append(issue("failed_verdict", f"{label}: no passing top-level result"))

    if not historical:
        if implementation is not None:
            try:
                existing_commit(repo_root, implementation, f"{label}: implementation_commit")
                lock = locked_spec_commit(json_at(repo_root, implementation, SPEC_LOCK), SPEC_LOCK)
                if lock != spec_commit:
                    issues.append(issue("spec_mismatch", f"{label}: the tested commit locks another specification"))
            except CompilerError as exc:
                issues += exc.issues
        if specification is None:
            issues.append(issue("missing_spec_commit", f"{label}: no valid specification_commit"))
        elif specification != spec_commit:
            issues.append(issue("spec_mismatch", f"{label}: specification_commit is not the {SPEC_LOCK} commit"))
        if not stated:
            issues.append(issue("missing_cleanliness", f"{label}: the run does not state that its tree was clean"))
        if type(data.get("exit_status")) is not int:
            issues.append(issue("nonzero_exit", f"{label}: the run records no exit_status"))
        for key, expected in (("scenario_id", scenario.id), ("command", scenario.command)):
            if data.get(key) != expected:
                issues.append(issue("witness_mismatch", f"{label}: {key} is not that of scenario {scenario.id!r}"))
        records = data.get("scenarios")
        passed = set()
        if not isinstance(records, list) or not records:
            issues.append(issue("witness_mismatch", f"{label}: no recorded scenarios"))
        else:
            for index, record in enumerate(records):
                if not isinstance(record, dict) or not isinstance(record.get("test"), str) or not is_pass(
                        record.get("result")):
                    issues.append(issue("failed_verdict", f"{label}.scenarios[{index}]: not a named passing test"))
                else:
                    passed.add(record["test"])
        absent = [name for name in scenario.witnesses if name not in passed]
        if absent:
            issues.append(issue(
                "witness_mismatch", f"{label}: scenario {scenario.id!r} needs passing records of {absent}"))
    if issues:
        raise CompilerError(issues)
    assert implementation is not None
    return Artifact(canonical, hashlib.sha256(text.encode()).hexdigest(), implementation, specification,
                    data["raw_record"]["sha256"])


def entry_claims(entry: dict[str, Any], scenario: Scenario, label: str) -> list[str]:
    """The items the entry claims an arm of: the catalog's claims, or the subset it lists."""
    if "claim_scope" in entry and entry["claim_scope"] != scenario.claim_scope:
        raise fail("scope_mismatch",
                   f"{label}: claim_scope {entry['claim_scope']!r}, but the catalog says {scenario.claim_scope!r}")
    claims = string_list(entry["claims"], f"{label} claims") if "claims" in entry else list(scenario.claims)
    for cid in claims:
        if cid in OWNER_GATED_SET:
            raise fail("owner_gated_item", f"{label}: {cid} needs a real provider account")
        if cid not in scenario.claims:
            raise fail("claim_not_in_catalog", f"{label}: scenario {scenario.id!r} does not claim {cid!r}")
    return claims


def require_catalog_at(
    commit: str, *, repo_root: Path, scenarios: Mapping[str, Scenario], whole: Mapping[str, WholeItem] = {},
) -> None:
    """The tested commit's own catalog must describe these scenarios and whole items as this one does."""
    data = json_at(repo_root, commit, CATALOG)
    known = {kind: {entry["id"]: entry for entry in data.get(kind, []) if isinstance(entry, dict) and "id" in entry}
             if isinstance(data.get(kind, []), list) else {} for kind in ("scenarios", "whole_items")}
    changed = [name for name, scenario in scenarios.items() if known["scenarios"].get(name) != scenario.source]
    changed += [cid for cid, item in whole.items() if known["whole_items"].get(cid) != item.source]
    if changed:
        raise fail("catalog_drift", f"{CATALOG} at the tested commit {commit[:12]} differs for {changed}")


def resolve_expected_commit(repo_root: Path, explicit: str | None, manifest: dict[str, Any]) -> str:
    """HEAD, or the caller's explicit commit. What the manifest declares must agree, never decide."""
    expected = explicit if explicit is not None else git_head(repo_root)
    source = "--expected-commit" if explicit is not None else "HEAD"
    for holder, label in [(manifest, "manifest"), *(
            (e, f"entries[{i}]") for i, e in enumerate(manifest["entries"]) if isinstance(e, dict))]:
        for key in (*EXPECTED_KEYS, "implementation_commit"):
            if key in holder and require_commit(holder[key], f"{label}: {key}") != expected:
                raise fail(
                    "commit_conflict", f"{label}: {key}={holder[key][:12]} conflicts with {source}={expected[:12]}")
    return expected


def load_manifest(path: Path) -> dict[str, Any]:
    label = "evidence manifest"
    data = load_json_object(path, label)
    issues = scan_private(data, label) + verdict_issues(data, label) + cleanliness(data, label)[1]
    if issues:
        raise CompilerError(issues)
    optional = {"schema_version", "kind", *EXPECTED_KEYS, "implementation_commit", "specification_commit",
                "clean_tree", "result", "started_at", "finished_at"}
    check_keys(data, {"entries"}, optional, label)
    version = data.get("schema_version", SCHEMA_VERSION)
    if type(version) is not int or version != SCHEMA_VERSION:
        raise fail("invalid_schema", f"{label}: schema_version must be {SCHEMA_VERSION}")
    if data.get("kind", MANIFEST_KIND) != MANIFEST_KIND:
        raise fail("invalid_schema", f"{label}: kind must be {MANIFEST_KIND!r}")
    if not isinstance(data["entries"], list):
        raise fail("invalid_schema", f"{label}: entries must be a list")
    return data


def validate_entries(
    manifest: dict[str, Any], *, repo_root: Path, universe: ChecklistUniverse, scenarios: dict[str, Scenario],
    expected_commit: str, historical: bool,
) -> list[dict[str, Any]]:
    if not historical and manifest.get("specification_commit", universe.spec_commit) != universe.spec_commit:
        raise fail("spec_mismatch", f"evidence manifest: specification_commit is not the {SPEC_LOCK} commit")
    issues: list[Issue] = []
    validated: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], int] = {}

    def once(kind: str, value: str, index: int) -> None:
        if (kind, value) in seen:
            raise fail("duplicate_entry", f"entries[{index}]: repeats the {kind} of entries[{seen[kind, value]}]")
        seen[kind, value] = index

    for index, entry in enumerate(manifest["entries"]):
        label = f"entries[{index}]"
        try:
            check_keys(entry, {"scenario_id", "evidence_path"},
                       {"claim_scope", "claims", "sha256", "implementation_commit", *EXPECTED_KEYS}, label)
            name = entry["scenario_id"]
            if not isinstance(name, str) or name not in scenarios:
                raise fail("unknown_scenario", f"{label}: scenario_id {name!r} is not in the catalog")
            scenario = scenarios[name]
            claims = entry_claims(entry, scenario, label)
            # The same file or run may not count twice, whatever name or copy it is reached by.
            canonical, resolved = repo_path(
                entry["evidence_path"], f"{label} evidence_path", repo_root, prefix="evidence/")
            digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
            for kind, value in (("scenario", name), ("evidence file", canonical), ("evidence content", digest)):
                once(kind, value, index)
            if "sha256" in entry and entry["sha256"] != digest:
                raise fail("digest_mismatch", f"{label}: sha256 is not that of {canonical}")
            artifact = validate_artifact(scenario, canonical, repo_root=repo_root, spec_commit=universe.spec_commit,
                                         expected_commit=expected_commit, historical=historical)
            once("evidence run record", artifact.raw_sha256, index)
        except CompilerError as exc:
            issues += exc.issues
            continue
        validated.append({
            "scenario_id": name,
            "evidence_path": artifact.path,
            "sha256": artifact.sha256,
            "implementation_commit": artifact.implementation_commit,
            "specification_commit": artifact.specification_commit,
            "claim_scope": scenario.claim_scope,
            "historical": historical,
            "claims": [] if historical else claims,
        })
    if issues:
        raise CompilerError(issues)
    return validated


# --- Accounting -------------------------------------------------------------------------------

COUNT_FIELDS = (
    "required_first_total", "simulator_provable_required_first", "owner_gated_real_account",
    "owner_gated_overlap_with_required_first", "demonstrated", "partial", "partial_named", "partial_cited",
    "unrecorded", "added_since_sort_total", "added_since_sort_demonstrated", "added_since_sort_partial",
    "added_since_sort_unrecorded",
)
REQUIRED_STATES = ("demonstrated", "partial_named", "partial_cited", "unrecorded")
ADDED_STATES = ("demonstrated", "partial", "unrecorded")


def group(states: Mapping[str, str], names: Sequence[str]) -> dict[str, list[str]]:
    return {name: cnf_sorted(cid for cid, state in states.items() if state == name) for name in names}


def coverage_counts(required: Mapping[str, Sequence[str]], added: Mapping[str, Sequence[str]]) -> dict[str, int]:
    r = {state: len(required[state]) for state in REQUIRED_STATES}
    a = {state: len(added[state]) for state in ADDED_STATES}
    total = sum(r.values())
    overlap = sum(cid in OWNER_GATED_SET for ids in required.values() for cid in ids)
    return {
        "required_first_total": total,
        "simulator_provable_required_first": total - overlap,
        "owner_gated_real_account": len(OWNER_GATED_REAL_ACCOUNT_ITEMS),
        "owner_gated_overlap_with_required_first": overlap,
        "demonstrated": r["demonstrated"],
        "partial": r["partial_named"] + r["partial_cited"],
        "partial_named": r["partial_named"],
        "partial_cited": r["partial_cited"],
        "unrecorded": r["unrecorded"],
        "added_since_sort_total": sum(a.values()),
        "added_since_sort_demonstrated": a["demonstrated"],
        "added_since_sort_partial": a["partial"],
        "added_since_sort_unrecorded": a["unrecorded"],
    }


def status_word(status: str) -> str:
    return STATUS_RE.fullmatch(status)[1]  # type: ignore[index]


def added_state(status: str) -> str:
    word = status_word(status)
    return word if word in ("demonstrated", "partial") else "unrecorded"


def compile_evidence(
    *, repo_root: Path, scenarios_path: Path | None = None, manifest_path: Path | None = None,
    expected_commit: str | None = None, allow_historical: bool = False,
) -> dict[str, Any]:
    """Validate the documents, the catalog and a manifest, and count what they support.

    An item counts as demonstrated only when the catalog marks it whole and this manifest has a passing
    run for each of its arms. A run of some arms makes it partial, whatever the documents say.
    """
    if allow_historical and expected_commit is None:
        raise fail("invalid_arguments", "--allow-historical needs an explicit --expected-commit")
    universe = load_universe(repo_root)
    require_no_drift(universe)
    scenarios = load_scenarios(scenarios_path or default_scenarios_path(repo_root), universe, repo_root)

    target = expected_commit
    if target is not None:
        # An old run may name a commit this repository no longer holds; it supports no claim.
        target = (require_commit(target, "--expected-commit") if allow_historical
                  else existing_commit(repo_root, target, "--expected-commit"))
    records: list[dict[str, Any]] = []
    if manifest_path is not None:
        manifest = load_manifest(manifest_path)
        target = resolve_expected_commit(repo_root, expected_commit, manifest)
        records = validate_entries(manifest, repo_root=repo_root, universe=universe, scenarios=scenarios,
                                   expected_commit=target, historical=allow_historical)
    shown_by = {(rec["scenario_id"], cid) for rec in records for cid in rec["claims"]}
    partial = {cid for _, cid in shown_by}
    whole = {item.id for item in scenarios.whole_items.values()
             if all((name, item.id) in shown_by for name in item.scenarios)}
    if records and not allow_historical:
        assert target is not None
        require_catalog_at(target, repo_root=repo_root,
                           scenarios={rec["scenario_id"]: scenarios[rec["scenario_id"]] for rec in records},
                           whole={cid: scenarios.whole_items[cid] for cid in whole})

    def current(cid: str, documented: str, partial_name: str) -> str:
        if cid in whole:
            return "demonstrated"
        if cid in partial or documented == "demonstrated":
            return partial_name
        return documented

    documented_required = {cid: state for state, ids in universe.required.items() for cid in ids}
    documented_added = universe.added_states
    required = group({c: current(c, s, "partial_named") for c, s in documented_required.items()}, REQUIRED_STATES)
    added = group({c: current(c, s, "partial") for c, s in documented_added.items()}, ADDED_STATES)

    evidence_by_item: dict[str, list[str]] = {}
    for rec in records:
        for cid in rec["claims"]:
            evidence_by_item.setdefault(cid, []).append(rec["evidence_path"])
    lifecycle = {}
    for lc in APPROVED_LIFECYCLE_CLASSES:
        members = [s for s in scenarios.values() if s.lifecycle_class == lc]
        lifecycle[lc] = {
            "scenario_count": len(members),
            "scenario_ids": [s.id for s in members],
            "mapped_cnf_count": len({cid for s in members for cid in s.claims}),
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "pass",
        "historical": allow_historical,
        "expected_commit": target,
        "specification_commit": universe.spec_commit,
        "conformance_map_evidence_files_verified": len(universe.map_evidence_paths),
        "counts": coverage_counts(required, added),
        "documented_counts": coverage_counts(
            group(documented_required, REQUIRED_STATES), group(documented_added, ADDED_STATES)),
        "owner_gated_real_account_items": list(OWNER_GATED_REAL_ACCOUNT_ITEMS),
        "excluded_multi_account_items": list(universe.excluded),
        "map_only_items": {cid: universe.map_status(cid) for cid in universe.map_only_ids},
        "required_first": required,
        "added_since_sort": added,
        "whole_items_shown": cnf_sorted(whole),
        "map_drift": [{"subject": finding.subject, "rows_sha256": finding.rows, **finding.issue}
                      for finding in universe.map_drift],
        "new_map_drift": untolerated(universe.map_drift),
        "lifecycle_summary": lifecycle,
        "compiled_evidence": records,
        "evidence_by_item": {cid: evidence_by_item[cid] for cid in cnf_sorted(evidence_by_item)},
        "documentation_notes": list(universe.notes),
    }


def load_baseline(path: Path) -> dict[str, Any]:
    """A prior `compile` output, with its schema and arithmetic checked."""
    label = "baseline"

    def bad(detail: str) -> CompilerError:
        return fail("invalid_baseline", f"{label}: {detail}")

    data = load_json_object(path, label)
    counts = data.get("counts")
    if not isinstance(counts, dict):
        raise bad("missing the counts object")
    for name in COUNT_FIELDS:
        if type(counts.get(name)) is not int or counts[name] < 0:
            raise bad(f"counts.{name} must be a non-negative integer")
    c = counts
    if (c["partial"] != c["partial_named"] + c["partial_cited"]
            or c["required_first_total"] != c["demonstrated"] + c["partial"] + c["unrecorded"]
            or c["required_first_total"] != (
                c["simulator_provable_required_first"] + c["owner_gated_overlap_with_required_first"])
            or c["added_since_sort_total"] != sum(c[f"added_since_sort_{state}"] for state in ADDED_STATES)):
        raise bad("the counts do not add up")
    result: dict[str, Any] = {"counts": {name: counts[name] for name in COUNT_FIELDS}}
    for name, states, prefix in (("required_first", REQUIRED_STATES, ""),
                                 ("added_since_sort", ADDED_STATES, "added_since_sort_")):
        if name not in data:
            continue
        lists = data[name]
        if not isinstance(lists, dict) or set(lists) != set(states):
            raise bad(f"{name} must hold the lists {list(states)}")
        ids: list[str] = []
        for state in states:
            value = lists[state]
            if not isinstance(value, list) or not all(
                    isinstance(cid, str) and CNF_EXACT_RE.fullmatch(cid) for cid in value):
                raise bad(f"{name}.{state} must be a list of CNF items")
            if len(value) != counts[prefix + state]:
                raise bad(f"{name}.{state} does not match its count")
            ids += value
        if len(set(ids)) != len(ids):
            raise bad(f"{name} lists an item twice")
        result[name] = lists
    return result


def check_regression(compiled: dict[str, Any], baseline: dict[str, Any]) -> list[Issue]:
    """Every total that changed and every level of evidence, by count or item, that went down."""
    now, before = compiled["counts"], baseline["counts"]
    found = []
    for name in ("required_first_total", "added_since_sort_total", "owner_gated_real_account",
                 "owner_gated_overlap_with_required_first"):
        if now[name] != before[name]:
            found.append(issue("count_regression", f"{name}={now[name]}, the baseline has {before[name]}"))
    # Cumulative, so that a partial item becoming demonstrated is no regression.
    for names in (("demonstrated",), ("demonstrated", "partial_named"), ("demonstrated", "partial"),
                  ("added_since_sort_demonstrated",),
                  ("added_since_sort_demonstrated", "added_since_sort_partial")):
        new, old = sum(now[n] for n in names), sum(before[n] for n in names)
        if new < old:
            found.append(issue("count_regression", f"{'+'.join(names)} fell from {old} to {new}"))
    for name in ("required_first", "added_since_sort"):
        if name not in baseline:
            continue
        old_states = {cid: state for state, ids in baseline[name].items() for cid in ids}
        new_states = {cid: state for state, ids in compiled[name].items() for cid in ids}
        for cid in cnf_sorted(old_states):
            state = new_states.get(cid)
            if state is None or RANK[state] < RANK[old_states[cid]]:
                found.append(issue("item_regression", f"{cid} went from {old_states[cid]} to {state or 'unlisted'}"))
    return found


# --- Reports ----------------------------------------------------------------------------------


def format_report(compiled: dict[str, Any]) -> str:
    c = compiled["counts"]
    lines = [
        "# Pre-pilot Evidence Coverage Report",
        "",
        "| Metric | Count |",
        "|---|---:|",
        f"| Required first ({OPEN_ITEMS}) | {c['required_first_total']} |",
        f"| Simulator-provable required first | {c['simulator_provable_required_first']} |",
        f"| Demonstrated as a whole | {c['demonstrated']} |",
        f"| Partial (total) | {c['partial']} |",
        f"| Partial (named in map / verified) | {c['partial_named']} |",
        f"| Partial (cited requirement only) | {c['partial_cited']} |",
        f"| Unrecorded (open) | {c['unrecorded']} |",
        f"| Owner-gated real-account items (isolated) | {c['owner_gated_real_account']} |",
        f"| Added since sort (pilot-applicable) | {c['added_since_sort_total']} |",
        f"| Added since sort demonstrated | {c['added_since_sort_demonstrated']} |",
        f"| Added since sort partial | {c['added_since_sort_partial']} |",
        f"| Added since sort unrecorded | {c['added_since_sort_unrecorded']} |",
        "",
        "## Owner-gated real-account items (excluded from simulator claims)",
        "",
        ", ".join(compiled["owner_gated_real_account_items"]),
        "",
        "## Lifecycle Scenario Coverage",
        "",
        "| Lifecycle class | Scenarios | Mapped CNF items |",
        "|---|---:|---:|",
    ]
    for lc, info in compiled["lifecycle_summary"].items():
        lines.append(f"| `{lc}` | {info['scenario_count']} | {info['mapped_cnf_count']} |")
    if compiled["compiled_evidence"]:
        historical = compiled["historical"]
        lines += ["", "## Historical runs (they support no claim)" if historical else "## Validated runs", "",
                  "| Scenario | Evidence file | Commit | Scope | Claims |", "|---|---|---|---|---:|"]
        lines += [
            f"| `{rec['scenario_id']}` | `{rec['evidence_path']}` | `{rec['implementation_commit'][:12]}` "
            f"| `{rec['claim_scope']}` | {len(rec['claims'])} |" for rec in compiled["compiled_evidence"]]
    if compiled["map_drift"] or compiled["documentation_notes"]:
        lines += ["", "## Documentation notes", "", *(f"- {finding['detail']}" for finding in compiled["map_drift"]),
                  *(f"- {note}" for note in compiled["documentation_notes"])]
    return "\n".join(lines) + "\n"


def format_plan(scenarios: Sequence[Scenario], *, as_json: bool = False) -> str:
    if as_json:
        return json.dumps({
            "schema_version": SCHEMA_VERSION,
            "mode": "dry_run_plan",
            "executed": False,
            "scenario_count": len(scenarios),
            "owner_gated_real_account_items": list(OWNER_GATED_REAL_ACCOUNT_ITEMS),
            "scenarios": [{
                "id": s.id, "lifecycle_class": s.lifecycle_class, "title": s.title, "command": s.command,
                "claim_scope": s.claim_scope, "claims": list(s.claims), "witnesses": list(s.witnesses),
                "expected_non_passing": s.non_passing_records,
            } for s in scenarios],
        }, indent=2, sort_keys=True) + "\n"
    lines = [
        "# Pre-pilot Simulator Scenario Plan (Dry Run)",
        "",
        f"Scenarios: {len(scenarios)}. Nothing was executed.",
        f"Isolated owner-gated real-account items ({len(OWNER_GATED_REAL_ACCOUNT_ITEMS)}): "
        f"{', '.join(OWNER_GATED_REAL_ACCOUNT_ITEMS)}",
        "",
    ]
    for lc in APPROVED_LIFECYCLE_CLASSES:
        members = [s for s in scenarios if s.lifecycle_class == lc]
        if not members:
            continue
        lines += [f"## {lc}", ""]
        for s in members:
            lines.append(f"- `{s.id}` ({s.claim_scope}, {len(s.claims)} CNF items): {s.title}")
            lines.append(f"  - Command: `{s.command}`")
            lines.append(f"  - Claims: {', '.join(s.claims) or 'none'}")
            if s.non_passing_records:
                lines.append("  - Also records: " + ", ".join(
                    f"{record['test']} ({record['result']})" for record in s.non_passing_records))
        lines.append("")
    return "\n".join(lines)


# --- Recorded runs ----------------------------------------------------------------------------

REQUIRED_ENVIRONMENT = ("PROVISIOND_HARNESS_ROOT", "PROVISIOND_HARNESS_UNIT", "PROVISIOND_HARNESS_PORT_BASE")
# The Lean toolchain is a build input. It skips no test, and a scenario's rebuild stops without it.
BUILD_ENVIRONMENT = ("PROVISIOND_LEAN_TOOLCHAIN",)
# These disable assertions or change which code runs. Every PROVISIOND_ variable not named above goes
# too: some skip or shorten tests, and some name a report file that a test would overwrite.
DROPPED_ENVIRONMENT = ("PYTHONOPTIMIZE", "PYTHONPATH", "PYTHONSTARTUP")
REPORT_VARIABLES = {report.variable: report.name for report in JOURNEY_REPORTS.values()}
DEFAULT_TIMEOUT_SECONDS = 3600
INTERRUPT_GRACE_SECONDS = 120
# tests/postgres/runner.py: the end of the harness ports, and room for two of its blocks.
PORT_LIMIT, SMALLEST_BANK = 26000, 20

# executor(argv, cwd, env, stdout_path, stderr_path, timeout_seconds) -> exit status
Executor = Callable[[Sequence[str], Path, Mapping[str, str], Path, Path, int], int]


def execute(argv: Sequence[str], cwd: Path, env: Mapping[str, str], stdout: Path, stderr: Path, timeout: int) -> int:
    """Run one command without a shell. On a timeout, let the harness clean up before killing its group."""
    with stdout.open("wb") as out, stderr.open("wb") as err:
        child = subprocess.Popen(argv, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                 start_new_session=True)
        try:
            return child.wait(timeout)
        except BaseException as exc:
            child.send_signal(signal.SIGINT)
            try:
                child.wait(INTERRUPT_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise fail("scenario_failed", f"the command exceeded {timeout} seconds") from None
            raise


UNITTEST_START_RE = re.compile(r"(?m)^(test_\w+) (\([\w.]+\))")
UNITTEST_SUMMARY_RE = re.compile(r"(?m)^-{70}\nRan (\d+) tests? in [\d.]+s\n\n(.*)$")
UNITTEST_RULE_RE = re.compile(r"(?m)^(?:-{70}|={70})$")
# A verdict stands after " ... ", or alone on a line when the test itself wrote to the log in between.
UNITTEST_VERDICT_RE = re.compile(
    r"(?m)(?:^| \.\.\. )(ok|FAIL|ERROR|skipped(?: .*)?|expected failure|unexpected success)$")
# What no part of a passing log says, before its rule, after it or after its summary.
UNITTEST_BAD_RE = re.compile(
    r"\b(?:FAIL|ERROR):|\.\.\. *(?:FAIL|ERROR|skipped|expected failure|unexpected success)\b"
    r"|\bFAILED \(|\bOK \(|(?m:^(?:FAIL|ERROR|skipped(?: .*)?|expected failure|unexpected success)\s*$)")


def unittest_records(stderr: str, expected: Iterable[str] = ()) -> list[dict[str, str]]:
    """The passing tests of one verbose unittest run, each by its own verdict.

    The whole log is read, on both sides of its one rule. A test counts only when the log gives it exactly
    one verdict, `ok`. Any other verdict anywhere refuses the run, whatever the summary says, and so does any
    other summary than a plain OK for as many distinct tests, or the lack of an `expected` one.
    """
    summaries = UNITTEST_SUMMARY_RE.findall(stderr)
    if len(summaries) != 1 or summaries[0][1] != "OK" or len(UNITTEST_RULE_RE.findall(stderr)) != 1:
        raise fail("scenario_failed", f"expected one plain OK summary, got {[s[1][:60] for s in summaries]}")
    said = UNITTEST_BAD_RE.search(stderr)
    if said:
        raise fail("scenario_failed", f"the log says {said[0][:40]!r}")
    log, rest = UNITTEST_RULE_RE.split(stderr)
    if UNITTEST_START_RE.search(rest) or UNITTEST_VERDICT_RE.search(rest):
        raise fail("scenario_failed", "the log names a test or a verdict after its rule")
    starts = [*UNITTEST_START_RE.finditer(log)]
    distinct = {match[0] for match in starts}
    if not starts or not int(summaries[0][0]) == len(starts) == len(distinct):
        raise fail("scenario_failed", f"the summary counts {summaries[0][0]} tests, the log names {len(starts)}, "
                                      f"{len(distinct)} of them distinct")
    ends = [match.start() for match in starts[1:]] + [len(log)]
    # A class or module that fails or is skipped has a verdict and no test.
    stray = UNITTEST_VERDICT_RE.findall(log[:starts[0].start()])
    bad = [f"no test: {verdict[:40]}" for verdict in stray]
    for match, end in zip(starts, ends):
        verdicts = UNITTEST_VERDICT_RE.findall(log[match.end():end])
        if verdicts != ["ok"]:
            bad.append(f"{match[1]}: {[verdict[:40] for verdict in verdicts] or 'no verdict'}")
    if bad:
        raise fail("scenario_failed", f"the log does not give every test the one verdict ok: {bad}")
    absent = sorted(set(expected) - {match[1] for match in starts})
    if absent:
        raise fail("witness_mismatch", f"the log has no passing {absent}")
    return [{"test": match[1], "result": "pass"} for match in starts]


def raw_run(
    scenario: Scenario, directory: Path, *, status: int, head: str, spec_commit: str,
) -> dict[str, Any]:
    """What the command wrote in its private directory, as one JSON object."""
    if scenario.is_unittest:
        source = (directory / "stderr").read_bytes()
        record: dict[str, Any] = {"stderr": source.decode("utf-8", "replace").splitlines()}
    else:
        text = read_text(directory / "manifest.json", "harness manifest")
        source, record = text.encode(), parse_json_object(text, "harness manifest")
    return {
        "schema_version": SCHEMA_VERSION, "kind": RAW_KIND, "scenario_id": scenario.id, "command": scenario.command,
        "exit_status": status, "clean_tree": True, "implementation_commit": head, "specification_commit": spec_commit,
        "source_sha256": hashlib.sha256(source).hexdigest(), "record": record,
        "reports": {name: load_json_object(directory / name, name) for name in REPORT_VARIABLES.values()
                    if (directory / name).exists()},
    }


def manifest_issues(raw: Mapping[str, Any], head: Any, spec_commit: Any, label: str) -> list[Issue]:
    """What one harness manifest, a child's too, must state: a pass, this commit and pin, and a cleanup."""
    issues = []
    if raw.get("result") != "pass":
        issues.append(issue("scenario_failed", f"{label}: its result is not a pass"))
    if raw.get("implementation_commit") != head:
        issues.append(issue("commit_mismatch", f"{label}: implementation_commit is not that of the run"))
    if raw.get("specification_commit") != spec_commit:
        issues.append(issue("spec_mismatch", f"{label}: specification_commit is not the {SPEC_LOCK} commit"))
    if raw.get("source_dirty") is not False:
        issues.append(issue("dirty_tree", f"{label}: the harness did not record a clean source tree"))
    cleanups = [event.get("result") for event in manifest_events(raw, "cleanup_complete")]
    if not cleanups or any(result != "pass" for result in cleanups):
        issues.append(issue("scenario_failed", f"{label}: no completed cleanup"))
    return issues


def manifest_events(raw: Mapping[str, Any], kind: str) -> list[dict[str, Any]]:
    events = raw.get("events")
    return [e for e in events if isinstance(e, dict) and e.get("event") == kind] if isinstance(events, list) else []


def unexcused_fields(record: Mapping[str, Any], expected: int, error: str | None = None) -> dict[str, Any]:
    """The fields of a scenario's record that no exception covers.

    Only its declared exit status may be non-zero, its not_run may say in words what the test does not cover, and
    its error may be exactly the declared `error`.
    """
    return {key: value for key, value in record.items() if not (
        key == "exit_status" and type(value) is int and value == expected or key == "not_run" and is_note(value)
        or key == "error" and error is not None and value == error)}


def passing_record_issues(
    record: Mapping[str, Any], expected: int, where: str, error: str | None = None,
) -> list[Issue]:
    """Why one of a manifest's own scenarios, a child's too, is no pass with its `expected` exit status.

    `error`: what the catalog declares that this record quotes, if anything.
    """
    issues = []
    if record.get("result") != "pass" or record.get("exit_status", 0) != expected:
        issues.append(issue("scenario_failed", f"{where} is not a pass with its expected exit status"))
    # No other field may contradict that pass, as in any collection.
    return issues + record_issues(where, unexcused_fields(record, expected, error))


def child_issues(
    raw: Mapping[str, Any], scenario: Scenario, head: Any, spec_commit: Any, label: str, used: Counter[CommandRule],
) -> list[Issue]:
    """The children a manifest records must be the declared ones, in order, each with a complete passing manifest."""
    results = manifest_events(raw, CHILD_EVENT)
    names = [event.get("scenario") for event in results]
    issues = []
    if names != list(scenario.children):
        issues.append(issue("child_inventory", f"{label}: the recorded children are not the {len(scenario.children)} "
                                               "that the catalog declares"))
    if scenario.children:
        expected = list(scenario.children)
        inventory = manifest_events(raw, INVENTORY_EVENT)
        records = raw.get("scenarios")
        listed = [record.get("test") for record in records if isinstance(record, dict) and record.get(
            "test") in scenario.children] if isinstance(records, list) else []
        if len(inventory) != 1 or inventory[0].get("required") != expected or inventory[0].get(
                "observed") != expected or listed != expected:
            issues.append(issue("child_inventory", f"{label}: no complete inventory of the declared children"))
    for event, name in zip(results, names):
        where = f"{label}: child {name!r}"
        manifest = event.get("manifest")
        if type(event.get("exit_status")) is not int or not isinstance(manifest, dict) or not manifest:
            issues.append(issue("child_inventory", f"{where} has no exit status or no manifest"))
            continue
        child = name if isinstance(name, str) else None
        issues += manifest_issues(manifest, head, spec_commit, where)
        issues += harness_issues(manifest, scenario, where, child=child, used=used)
        # A child runs one case, so its manifest holds that one passing record.
        own = manifest.get("scenarios")
        expected_exit = scenario.record_exits.get(child, 0)
        for index, record in enumerate(own if isinstance(own, list) else []):
            if isinstance(record, dict):
                at = f"{where}: scenarios[{index}]"
                issues += passing_record_issues(record, expected_exit, at)
                issues += harness_issues({"nested": unexcused_fields(record, expected_exit)}, scenario, at,
                                         child=child, used=used)
        if not isinstance(own, list) or [r.get("test") if isinstance(r, dict) else None for r in own] != [name]:
            issues.append(issue("child_inventory", f"{where} does not record its own scenario, alone"))
        if not any(trace.get("scenario") == name for trace in manifest_events(manifest, TRACE_EVENT)):
            issues.append(issue("child_inventory", f"{where} records no causal trace"))
    return issues


def harness_records(
    raw: dict[str, Any], scenario: Scenario, head: Any, spec_commit: Any, label: str,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """(passing tests, declared other records) of one harness manifest, checked at every depth.

    The only records and failures it may hold beside passes are the ones the catalog declares, each
    in its own place, and the timeouts the catalog declares must be there.
    """
    used: Counter[CommandRule] = Counter()
    issues = harness_issues(raw, scenario, label, used=used)
    issues += manifest_issues(raw, head, spec_commit, label)
    issues += child_issues(raw, scenario, head, spec_commit, label, used)
    if scenario.journey_case:
        issues += harness_journey_issues(raw, scenario.journey_case, f"{label}: journey")
    command, argv = raw.get("command"), ["nix", "develop", "--command", *scenario.argv, "--evidence"]
    if not isinstance(command, list) or command[:-1] != argv:
        issues.append(issue("witness_mismatch", f"{label}: its command is not that of scenario {scenario.id!r}"))
    records = raw.get("scenarios")
    declared = {record["test"]: record for record in scenario.non_passing_records}
    passed, other = [], []
    for index, record in enumerate(records if isinstance(records, list) else []):
        where = f"{label}: scenarios[{index}]"
        name = record.get("test") if isinstance(record, dict) else None
        if not isinstance(name, str):
            issues.append(issue("scenario_failed", f"{where} names no test"))
            continue
        # Without its verdict, checked below, the rest is no record of a test, so its operation_status is checked here.
        states = {key: value for key, value in record.items() if key_name(key) in PRODUCT_STATE_KEYS}
        issues += [issue("failed_verdict", f"{where} ({name}).{key}: {shown(value)} is not a pass")
                   for key, value in states.items() if not is_final_state(value)]
        nested = {key: value for key, value in record.items()
                  if key not in ("test", "result", "exit_status") and key not in states}
        issues += harness_issues({"nested": nested}, scenario, f"{where} ({name})", used=used)
        if name in declared:
            if {key: record[key] for key in ("test", "result", "exit_status") if key in record} != declared[name]:
                issues.append(issue("undeclared_record", f"{where} ({name}) is not the record the catalog declares"))
            # The declared result stands in for a pass. No other field may contradict that, as in any record.
            rest = unexcused_fields(record, declared[name].get("exit_status", 0))
            issues += record_issues(f"{where} ({name})", {**rest, "result": "pass"})
            other.append(name)
            continue
        issues += passing_record_issues(
            record, scenario.record_exits.get(name, 0), f"{where} ({name})", scenario.record_errors.get(name))
        passed.append({"test": name, "result": "pass"})
    if not passed:
        issues.append(issue("scenario_failed", f"{label}: no recorded scenarios"))
    if sorted(other) != sorted(declared):
        issues.append(issue("undeclared_record", f"{label}: expected each of {sorted(declared)} once, got {other}"))
    for rule in scenario.timeouts:
        if used[rule] < rule.max_count:
            issues.append(issue("missing_fault", f"{label}: {used[rule]} of the {rule.max_count} declared "
                                f"{rule.command} timeouts of {rule.child or 'the scenario'} are there"))
    if issues:
        raise CompilerError(issues)
    return passed, scenario.non_passing_records


def select_scenarios(
    scenarios: dict[str, Scenario], *, names: Sequence[str] = (), lifecycle: str | None = None,
    everything: bool = False,
) -> list[Scenario]:
    if (bool(names) + (lifecycle is not None) + everything) != 1:
        raise fail("invalid_arguments", "select scenarios with exactly one of --scenario, --class or --all")
    if names:
        unknown = [name for name in names if name not in scenarios]
        if unknown or len(set(names)) != len(names):
            raise fail("unknown_scenario", f"unknown or repeated scenario ids in {list(names)}")
        return [scenarios[name] for name in names]
    return [s for s in scenarios.values() if everything or s.lifecycle_class == require_lifecycle(lifecycle)]


def require_lifecycle(name: str | None) -> str:
    if name not in APPROVED_LIFECYCLE_CLASSES:
        raise fail("invalid_lifecycle", f"unknown lifecycle class {name!r}")
    return name


def dump_json(path: Path, value: Any, indent: int | None = 2) -> str:
    text = json.dumps(value, indent=indent, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def port_banks(base: str, jobs: int) -> list[dict[str, str]]:
    """Split the harness ports from `base` up between the workers. One worker keeps the harness's own bank."""
    if jobs == 1:
        return [{}]
    first = int(base)
    size = (PORT_LIMIT - first) // max(jobs, 1) // 10 * 10
    if jobs < 1 or size < SMALLEST_BANK:
        raise fail("invalid_arguments", f"--jobs {jobs} needs {SMALLEST_BANK} ports for each worker from {base}")
    return [{"PROVISIOND_HARNESS_PORT_BASE": str(first + index * size),
             "PROVISIOND_HARNESS_PORT_LIMIT": str(first + (index + 1) * size)} for index in range(jobs)]


def run_scenarios(
    selected: Sequence[Scenario], *, repo_root: Path, scenarios_path: Path, spec_commit: str,
    output_dir: Path | None = None, environment: Mapping[str, str] | None = None, executor: Executor = execute,
    timeout: int = DEFAULT_TIMEOUT_SECONDS, progress: Callable[[str], None] = lambda line: None, jobs: int = 1,
) -> Path:
    """Run the scenarios on a clean HEAD and return the manifest, which exists only if every one passed.

    At most `jobs` run at a time, each with ports of its own.

    Nothing is written to the repository before the last command ends: a journey reports any untracked
    file, an earlier scenario's output too, as a dirty tree.
    """
    if not selected:
        raise fail("invalid_arguments", "no runnable scenario is selected")
    env = dict(os.environ if environment is None else environment)
    missing = [name for name in REQUIRED_ENVIRONMENT if not env.get(name)]
    if missing:
        raise fail("missing_environment", f"set {', '.join(missing)}; docs/testing.md describes them")
    for name in [*env]:
        if name in DROPPED_ENVIRONMENT or name.startswith("PROVISIOND_") and name not in (
                *REQUIRED_ENVIRONMENT, *BUILD_ENVIRONMENT):
            del env[name]
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    banks = port_banks(env["PROVISIOND_HARNESS_PORT_BASE"], jobs)
    root = repo_root.resolve()
    private = Path(env["PROVISIOND_HARNESS_ROOT"])
    if not private.is_absolute() or private.resolve().is_relative_to(root):
        raise fail("missing_environment", "PROVISIOND_HARNESS_ROOT must be absolute and outside the repository")

    head = git_head(root)
    # The output of an earlier run is no change, except to a journey that is about to report on the tree.
    recorded = not any(scenario.report for scenario in selected)

    def require_clean(when: str, *, recorded: bool = recorded) -> None:
        if git_head(root) != head:
            raise fail("commit_mismatch", f"HEAD moved {when}")
        changes = tree_changes(root, recorded=recorded)
        if changes:
            raise fail("dirty_tree", f"the work tree has {len(changes)} changes {when}" + (
                "" if recorded else f"; a selected journey counts untracked files under {RUNS_PREFIX} too"))

    require_clean("before the run")
    require_catalog_at(head, repo_root=root, scenarios={s.id: s for s in selected})
    started = datetime.now(timezone.utc)
    stamp = started.strftime("%Y%m%dT%H%M%SZ")
    output = output_dir if output_dir is not None else Path(f"{RUNS_PREFIX}{stamp}-{head[:12]}")
    output = (output if output.is_absolute() else root / output).resolve()
    if not output.is_relative_to(root / RUNS_PREFIX) or output == root / RUNS_PREFIX:
        raise fail("invalid_path", f"the output directory must be under {RUNS_PREFIX}")
    if output.exists():
        raise fail("invalid_path", "the output directory already exists; a run never overwrites one")
    private.mkdir(parents=True, exist_ok=True)
    raw_root = Path(tempfile.mkdtemp(prefix=f"evidence-run-{stamp}-", dir=private))

    def refusal(scenario: Scenario, exc: CompilerError) -> CompilerError:
        issues = [issue(i["code"], f"scenario {scenario.id!r}: {i['detail']}") for i in exc.issues]
        issues.append(issue("run_refused", "no manifest was written; raw output is under PROVISIOND_HARNESS_ROOT"))
        return CompilerError(issues)

    def stage_scenario(scenario: Scenario, stage: Path, ports: Mapping[str, str]) -> dict[str, Any]:
        """Run one scenario, check what it wrote, stage its two files and return its manifest entry."""
        directory = raw_root / scenario.id
        directory.mkdir()
        raw_manifest = directory / "manifest.json"
        logs = directory / "stdout", directory / "stderr"
        reports = {variable: str(directory / name) for variable, name in REPORT_VARIABLES.items()}
        argv = scenario.argv + (["-v"] if scenario.is_unittest else ["--evidence", str(raw_manifest)])
        begun, clock = utc_now(), time.monotonic()
        try:
            status = executor(argv, root, {**env, **reports, **ports}, *logs, timeout)
        except OSError as exc:
            raise fail("scenario_failed", f"cannot start the command: {type(exc).__name__}") from None
        if type(status) is not int or status != 0:
            raise fail("nonzero_exit", f"the command exited with status {status}")
        require_clean("after the command")
        raw = raw_run(scenario, directory, status=status, head=head, spec_commit=spec_commit)
        # The original is checked first, so that redacting it cannot hide a contradiction.
        records, other = raw_run_records(raw, scenario, "raw run", head=head, spec_commit=spec_commit, private=True)
        name = f"{scenario.id}.raw.json"
        archived = replace_archive_text(redact_private(raw), FIXTURE_LOOPBACK, ARCHIVED_LOOPBACK)
        # A raw record holds tens of thousands of trace lines: indentation was a third of its size.
        digest = hashlib.sha256(dump_json(stage / name, archived, indent=None).encode()).hexdigest()
        text = dump_json(stage / f"{scenario.id}.json", {
            "schema_version": SCHEMA_VERSION,
            "kind": ARTIFACT_KIND,
            "scenario_id": scenario.id,
            "lifecycle_class": scenario.lifecycle_class,
            "command": scenario.command,
            "result": "pass",
            "exit_status": status,
            "clean_tree": True,
            "implementation_commit": head,
            "specification_commit": spec_commit,
            "started_at": begun,
            "elapsed_seconds": round(time.monotonic() - clock, 3),
            "raw_record": {
                "kind": scenario.raw_kind, "path": (output / name).relative_to(root).as_posix(), "sha256": digest,
                "result": "pass", "exit_status": status,
                "clean_tree": True, "implementation_commit": head, "specification_commit": spec_commit,
                "records": len(records) + len(other),
            },
            "scenarios": records,
            **({"non_passing": other} if other else {}),
        })
        return {
            "scenario_id": scenario.id,
            "evidence_path": (output / f"{scenario.id}.json").relative_to(root).as_posix(),
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "claim_scope": scenario.claim_scope,
            "claims": list(scenario.claims),
        }

    def publish(stage: Path, entries: list[dict[str, Any]]) -> Path:
        """Copy the staged files into the repository and compile them there. manifest.json comes last."""
        for file in sorted(stage.iterdir()):
            shutil.copyfile(file, output / file.name)
        for scenario, entry in zip(selected, entries):
            try:
                validate_artifact(scenario, entry["evidence_path"], repo_root=root, spec_commit=spec_commit,
                                  expected_commit=head)
            except CompilerError as exc:
                raise refusal(scenario, exc) from None
        draft = stage / "manifest.json"
        dump_json(draft, {
            "schema_version": SCHEMA_VERSION,
            "kind": MANIFEST_KIND,
            "result": "pass",
            "expected_commit": head,
            "specification_commit": spec_commit,
            "clean_tree": True,
            "started_at": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "finished_at": utc_now(),
            "entries": entries,
        })
        compiled = compile_evidence(repo_root=root, scenarios_path=scenarios_path, manifest_path=draft)
        require_clean("at the end of the run", recorded=True)
        dump_json(output / "compiled.json", compiled)
        return Path(shutil.copyfile(draft, output / draft.name))

    stage = Path(tempfile.mkdtemp(prefix="provisiond-evidence-stage-")).resolve()
    try:
        if stage.is_relative_to(root):
            raise fail("missing_environment", "the temporary directory must be outside the repository")
        free: queue.SimpleQueue[Mapping[str, str]] = queue.SimpleQueue()
        for bank in banks:
            free.put(bank)

        def run_one(scenario: Scenario) -> dict[str, Any]:
            ports = free.get()
            try:
                progress(f"running {scenario.id}: {scenario.command}")
                return stage_scenario(scenario, stage, ports)
            except CompilerError as exc:
                raise refusal(scenario, exc) from None
            finally:
                free.put(ports)

        if jobs == 1:
            entries = [run_one(scenario) for scenario in selected]
        else:
            with ThreadPoolExecutor(jobs) as pool:
                try:
                    entries = list(pool.map(run_one, selected))
                except BaseException:
                    pool.shutdown(wait=False, cancel_futures=True)  # one refusal refuses the whole run
                    raise
        output.mkdir(parents=True)
        try:
            return publish(stage, entries)
        except BaseException:
            shutil.rmtree(output)
            raise
    finally:
        shutil.rmtree(stage)


# --- Documentation ----------------------------------------------------------------------------


def format_item_list(ids: Sequence[str]) -> str:
    return textwrap.fill(", ".join(ids) + ".", 100, break_on_hyphens=False) if ids else "None."


def replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise fail("parse_error", f"{OPEN_ITEMS}: expected exactly one {old[:60]!r}")
    return text.replace(old, new)


def write_added_shown(open_items: str, ids: Sequence[str]) -> str:
    """Put the list ADDED_SHOWN_HEADING at the end of its section; without items, take it away."""
    if re.search(rf"(?m)^{re.escape(ADDED_SHOWN_HEADING)}[ \t]*$", open_items):
        body = section(open_items, ADDED_SHOWN_HEADING)
        trailing = body[len(body.rstrip()):]
        open_items = replace_once(open_items, "\n\n" + ADDED_SHOWN_HEADING + body, trailing)
    if not ids:
        return open_items
    body = section(open_items, ADDED_HEADING)
    trailing = body[len(body.rstrip()):]
    return replace_once(open_items, ADDED_HEADING + body, (
        f"{ADDED_HEADING}{body.rstrip()}\n\n{ADDED_SHOWN_HEADING}\n\n{format_item_list(ids)}{trailing}"))


def regenerate_docs(texts: Mapping[str, str], universe: ChecklistUniverse, compiled: dict[str, Any]) -> dict[str, str]:
    """docs/open-items.md and docs/launch-gate.md with the compiled counts and item lists."""
    open_items, gate = texts[OPEN_ITEMS], texts[LAUNCH_GATE]
    counts, lists = compiled["counts"], compiled["required_first"]
    for state, heading in LIST_HEADINGS.items():
        old, new = universe.required[state], lists[state]
        if set(old) == set(new):
            continue
        if state == "demonstrated" and not re.search(rf"(?m)^{re.escape(heading)}[ \t]*$", open_items):
            following = LIST_HEADINGS["partial_named"]
            open_items = replace_once(
                open_items, f"\n{following}\n", f"\n{heading}\n\n{format_item_list(new)}\n\n{following}\n")
            continue
        body = section(open_items, heading)
        # Without its items the optional list goes too, so that a round trip restores the text.
        if state == "demonstrated" and not new:
            open_items = replace_once(open_items, heading + body, "")
        else:
            trailing = body[len(body.rstrip()):]
            open_items = replace_once(open_items, heading + body, f"{heading}\n\n{format_item_list(new)}{trailing}")

    values = {state: counts[state] for state in LIST_HEADINGS}
    values["not_demonstrated"] = counts["required_first_total"] - counts["demonstrated"]
    for state, label in TABLE_ROWS.items():
        bold = "**" if label.startswith("**") else ""
        pattern = re.compile(rf"(?m)^(\| {re.escape(label)} \| ){re.escape(bold)}\d+{re.escape(bold)}( \|)$")
        open_items, replaced = pattern.subn(rf"\g<1>{bold}{values[state]}{bold}\g<2>", open_items)
        if replaced != 1:
            raise fail("parse_error", f"{OPEN_ITEMS}: expected one count row for {state}")
    open_items = PROSE_RE.sub(rf"\g<1>{counts['demonstrated'] or 'none'}.", open_items)
    # The column takes only the map's own state. What a run shows beyond it goes in a list of its own.
    shown_apart = []
    for state, ids in compiled["added_since_sort"].items():
        for cid in ids:
            documented, status = universe.added[cid], universe.map_status(cid)
            if universe.added_states[cid] != state and status_word(documented) != status:
                pattern = re.compile(rf"(?m)^(\| \[{re.escape(cid)}\]\(.*\| ){re.escape(documented)}( \|)$")
                open_items, replaced = pattern.subn(rf"\g<1>{status}\g<2>", open_items)
                if replaced != 1:
                    raise fail("parse_error", f"{OPEN_ITEMS}: expected one added row for {cid}")
                documented = str(status)
            if state == "partial" and added_state(documented) != "partial":
                shown_apart.append(cid)
    open_items = write_added_shown(open_items, cnf_sorted(shown_apart))

    added_open = counts["added_since_sort_total"] - counts["added_since_sort_demonstrated"]
    gate = GATE_ROW_RE.sub(
        rf"\g<1>{values['not_demonstrated']}\g<3>{counts['required_first_total']}\g<5>{added_open}"
        rf"\g<7>{counts['added_since_sort_total']}\g<9>", gate)
    gate = GATE_CONDITION_RE.sub(
        rf"\g<1>{gate_condition(counts['demonstrated'] + counts['added_since_sort_demonstrated'])}\g<3>", gate)
    return {OPEN_ITEMS: open_items, LAUNCH_GATE: gate}


def plan_regeneration(
    *, repo_root: Path, scenarios_path: Path, manifest_path: Path | None, expected_commit: str | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """(current, regenerated) texts. The result must parse without drift and give the same counts."""
    if manifest_path is None:
        raise fail("invalid_arguments", "regenerate needs the --manifest of a recorded run")
    compiled = compile_evidence(repo_root=repo_root, scenarios_path=scenarios_path, manifest_path=manifest_path,
                                expected_commit=expected_commit)
    if not compiled["compiled_evidence"]:
        raise fail("no_evidence", "the manifest records no run; the documents are regenerated from runs only")
    current = {name: read_text(repo_root / name, name) for name in (OPEN_ITEMS, LAUNCH_GATE)}
    before = load_universe(repo_root)
    regenerated = regenerate_docs(current, before, compiled)
    after = load_universe(repo_root, regenerated)
    require_no_drift(after)
    known = list(before.map_drift)
    new_drift = []
    for finding in after.map_drift:
        if finding in known:
            known.remove(finding)
        else:
            new_drift.append(finding.issue)
    if new_drift:
        raise CompilerError(new_drift)
    # Drift is judged between the documents; this compares them with what the runs support.
    documented = {
        "required_first": after.required,
        "added_since_sort": group(after.added_states, ADDED_STATES),
    }
    for name, lists in documented.items():
        for state, ids in lists.items():
            if set(ids) != set(compiled[name][state]):
                raise fail("count_mismatch", f"the regenerated {name} {state} items are not the compiled ones")
    return current, regenerated


def write_docs(repo_root: Path, current: Mapping[str, str], regenerated: Mapping[str, str]) -> None:
    """Replace both documents, or leave both as they were."""
    staged: dict[str, Path] = {}
    replaced: list[str] = []
    try:
        for name, text in regenerated.items():
            target = repo_root / name
            handle, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
            staged[name] = Path(temporary)
            with os.fdopen(handle, "wb") as stream:
                stream.write(text.encode("utf-8"))
            staged[name].chmod(target.stat().st_mode & 0o777)
        for name in regenerated:
            if read_text(repo_root / name, name) != current[name]:
                raise fail("concurrent_change", f"{name} changed while it was being regenerated")
        for name, temporary in staged.items():
            os.replace(temporary, repo_root / name)
            replaced.append(name)
    except BaseException as exc:
        for name in replaced:
            (repo_root / name).write_bytes(current[name].encode("utf-8"))
        if isinstance(exc, OSError):
            raise fail("write_failed", f"cannot write the documents: {type(exc).__name__}") from None
        raise
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


# --- Command line -----------------------------------------------------------------------------

DEFAULTS: dict[str, Any] = {
    "repo_root": None, "scenarios": None, "manifest": None, "expected_commit": None, "baseline": None, "output": None,
    "lifecycle": None, "timeout": None, "scenario": None, "jobs": None,
    "check": False, "dry_run": False, "as_json": False, "allow_historical": False, "all": False, "write": False,
    "allow_existing_map_drift": False,
}
# The options each mode reads. Any other option given with it is an error, not ignored.
COMPILE_OPTIONS = {
    "manifest", "expected_commit", "baseline", "output", "check", "allow_historical", "allow_existing_map_drift"}
MODE_OPTIONS = {
    "plan": {"output", "lifecycle", "as_json", "dry_run"},
    "run": {"output", "lifecycle", "scenario", "all", "dry_run", "timeout", "as_json", "jobs"},
    "compile": COMPILE_OPTIONS,
    "report": COMPILE_OPTIONS,
    "check": COMPILE_OPTIONS,
    "regenerate": {"manifest", "expected_commit", "check", "write", "output"},
}


def add_options(parser: argparse.ArgumentParser, names: Iterable[str], prefix: str) -> None:
    """Add options that set nothing when absent. `prefix` keeps a subcommand's values apart."""
    path = {"type": Path, "metavar": "PATH"}
    specs: dict[str, tuple[tuple[str, ...], dict[str, Any]]] = {
        "repo_root": (("--repo-root",), {**path, "help": "repository root"}),
        "scenarios": (("--scenarios",), {**path, "help": "scenario catalog"}),
        "manifest": (("--manifest",), {**path, "help": "manifest of recorded runs"}),
        "expected_commit": (("--expected-commit", "--target-commit"), {
            "metavar": "SHA", "help": "the commit every run must have tested (default: HEAD)"}),
        "baseline": (("--baseline",), {**path, "help": "earlier compile output that must not regress"}),
        "output": (("--output",), {**path, "help": "output file; for run, a new directory under evidence/runs/"}),
        "lifecycle": (("--class", "--lifecycle"), {"metavar": "CLASS", "help": "scenarios of one lifecycle class"}),
        "scenario": (("--scenario",), {"action": "append", "metavar": "ID", "help": "one scenario; repeatable"}),
        "timeout": (("--timeout",), {"type": int, "metavar": "SECONDS", "help": "limit for each scenario"}),
        "jobs": (("--jobs",), {"type": int, "metavar": "N", "help": "scenarios to run at a time (default: 1)"}),
        "check": (("--check",), {"action": "store_true", "help": "fail on a regression or, for regenerate, on a diff"}),
        "dry_run": (("--dry-run", "--plan"), {"action": "store_true", "help": "list the scenarios, run nothing"}),
        "as_json": (("--json",), {"action": "store_true", "help": "print the plan as JSON"}),
        "allow_historical": (("--allow-historical",), {
            "action": "store_true", "help": "list runs of an older commit or pin; they support no claim"}),
        "allow_existing_map_drift": (("--allow-existing-map-drift",), {
            "action": "store_true", "help": "check: tolerate the known map findings, and no other"}),
        "all": (("--all",), {"action": "store_true", "help": "every scenario in the catalog"}),
        "write": (("--write",), {"action": "store_true", "help": "write the documents instead of showing a diff"}),
    }
    for name in sorted(names):
        flags, options = specs[name]
        parser.add_argument(*flags, dest=prefix + name, default=argparse.SUPPRESS, **options)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    add_options(parser, DEFAULTS.keys() - {"scenario", "all", "write", "timeout", "jobs"}, "global_")
    sub = parser.add_subparsers(dest="mode")
    for mode, names in MODE_OPTIONS.items():
        child = sub.add_parser(mode, allow_abbrev=False)
        add_options(child, names | {"repo_root", "scenarios"}, "sub_")
    return parser


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    raw = vars(build_parser().parse_args(argv))
    mode = raw["mode"] or ("plan" if raw.get("global_dry_run") else "check" if raw.get("global_check") else "compile")
    merged = dict(DEFAULTS)
    for name in DEFAULTS:
        given = [raw[p + name] for p in ("global_", "sub_") if p + name in raw]
        if len(given) == 2 and given[0] != given[1]:
            raise fail("invalid_arguments", f"{name}: conflicting values before and after the subcommand")
        if given and name not in MODE_OPTIONS[mode] | {"repo_root", "scenarios"}:
            raise fail("invalid_arguments", f"{name} does not apply to {mode}")
        if given:
            merged[name] = given[-1]
    return argparse.Namespace(mode=mode, **merged)


def emit(content: str, output: Path | None) -> None:
    if output is None:
        sys.stdout.write(content)
    else:
        output.write_text(content, encoding="utf-8")


def scenario_command(args: argparse.Namespace, repo_root: Path, catalog_path: Path) -> int:
    universe = load_universe(repo_root)
    require_no_drift(universe)
    scenarios = load_scenarios(catalog_path, universe, repo_root)
    if args.mode == "plan" or args.dry_run:
        if args.lifecycle is not None:
            require_lifecycle(args.lifecycle)
        if args.scenario:
            planned = select_scenarios(scenarios, names=args.scenario, lifecycle=args.lifecycle, everything=args.all)
        else:
            planned = [s for s in scenarios.values() if args.lifecycle in (None, s.lifecycle_class)]
        emit(format_plan(planned, as_json=args.as_json), args.output)
        return 0
    selected = select_scenarios(
        scenarios, names=args.scenario or (), lifecycle=args.lifecycle, everything=args.all)
    if args.timeout is not None and args.timeout <= 0:
        raise fail("invalid_arguments", "--timeout must be positive")
    manifest = run_scenarios(
        selected, repo_root=repo_root, scenarios_path=catalog_path, spec_commit=universe.spec_commit,
        output_dir=args.output, timeout=args.timeout or DEFAULT_TIMEOUT_SECONDS,
        jobs=1 if args.jobs is None else args.jobs,
        progress=lambda line: print(line, file=sys.stderr, flush=True))
    print(f"evidence run: pass ({len(selected)} scenarios), manifest {manifest.relative_to(repo_root)}")
    return 0


def regenerate_command(args: argparse.Namespace, repo_root: Path, catalog_path: Path) -> int:
    if args.check and args.write:
        raise fail("invalid_arguments", "--check and --write exclude each other")
    current, regenerated = plan_regeneration(repo_root=repo_root, scenarios_path=catalog_path,
                                             manifest_path=args.manifest, expected_commit=args.expected_commit)
    changed = [name for name in regenerated if regenerated[name] != current[name]]
    if args.write:
        if changed:
            write_docs(repo_root, current, regenerated)
        emit(f"regenerate: wrote {', '.join(changed) or 'nothing, the documents are current'}\n", args.output)
        return 0
    diff = "".join(
        line for name in changed for line in difflib.unified_diff(
            current[name].splitlines(keepends=True), regenerated[name].splitlines(keepends=True),
            f"a/{name}", f"b/{name}"))
    emit(diff or "regenerate: the documents are current\n", args.output)
    if args.check and changed:
        raise fail("stale_docs", f"{', '.join(changed)} differ from the recorded runs")
    return 0


def compile_command(args: argparse.Namespace, repo_root: Path, catalog_path: Path) -> int:
    compiled = compile_evidence(
        repo_root=repo_root, scenarios_path=catalog_path, manifest_path=args.manifest,
        expected_commit=args.expected_commit, allow_historical=args.allow_historical)
    if args.baseline is not None or args.check or args.mode == "check":
        issues = check_regression(compiled, {"counts": compiled["documented_counts"]})
        issues += compiled["new_map_drift"] if args.allow_existing_map_drift else [
            issue(finding["code"], finding["detail"]) for finding in compiled["map_drift"]]
        if args.baseline is not None:
            issues += check_regression(compiled, load_baseline(args.baseline))
        if issues:
            raise CompilerError(issues)
    if args.mode == "compile":
        emit(json.dumps(compiled, indent=2, sort_keys=True) + "\n", args.output)
    elif args.mode == "report":
        emit(format_report(compiled), args.output)
    else:
        c = compiled["counts"]
        notes = "".join(f"tolerated: {finding['detail']}\n" for finding in compiled["map_drift"])
        notes += "".join(f"note: {note}\n" for note in compiled["documentation_notes"])
        emit(
            f"{notes}evidence-compiler check: pass (required_first={c['required_first_total']}, "
            f"demonstrated={c['demonstrated']}, partial={c['partial']} "
            f"[named={c['partial_named']}, cited={c['partial_cited']}], unrecorded={c['unrecorded']}, "
            f"owner_gated_real_account={c['owner_gated_real_account']}, "
            f"added_since_sort={c['added_since_sort_total']}, "
            f"compiled_manifests={len(compiled['compiled_evidence'])})\n", args.output)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = parse_arguments(argv)
        repo_root = (args.repo_root or default_repo_root()).resolve()
        catalog_path = args.scenarios or default_scenarios_path(repo_root)
        if args.mode in ("plan", "run"):
            return scenario_command(args, repo_root, catalog_path)
        if args.mode == "regenerate":
            return regenerate_command(args, repo_root, catalog_path)
        return compile_command(args, repo_root, catalog_path)
    except CompilerError as exc:
        for item in exc.issues:
            sys.stderr.write(f"error[{item['code']}]: {item['detail']}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
