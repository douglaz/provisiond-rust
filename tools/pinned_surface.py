"""Extract the closed lists of the pinned specification that the routing table and the answers are
compared with (CNF-149, CNF-151, CNF-248), and the examples of the wire contract (CNF-176).

usage: pinned_surface.py SPECIFICATION [--write]

SPECIFICATION is a checkout at the commit in spec-lock.json. Without --write the extract must equal
tools/pinned_surface.json. The gate has no such checkout: the tests compare the extract's source
hashes with spec-lock.json, so a moved pin fails them until this is run again.
"""

import contextlib
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "tools/pinned_surface.json"
SOURCES = ("01-domain-model.md", "04-api-contract.md", "13-wire-contract.md")
REQUIREMENTS = tuple(sorted({*SOURCES, "00-overview.md", "02-provider-contract.md", "03-operation-lifecycle.md",
                             "05-persistence.md", "07-security-requirements.md",
                             "12-billing-and-ledger.md"}))


def words(text):
    return re.findall(r"`([a-z_]+)`", text)


def between(text, start, end):
    """The one part of `text` from `start` up to `end`."""
    assert text.count(start) == 1, (start, text.count(start))
    rest = text.split(start)[1]
    assert end in rest, end
    return rest.split(end)[0]


def requirement(text, name):
    """The body of one requirement, up to the next one."""
    return re.split(r"\n\*\*[A-Z]{3}-\d+[a-z]?\*\*", text.split(f"\n**{name}**")[1])[0]


def mandated(text):
    """The routes that requirement bodies name, outside the surface table and without a withdrawn one."""
    text = re.sub(r"^\| (?:GET|POST) \|.*$", "", text, flags=re.M)
    text = re.sub(r"\n\*`[A-Z]{3}-\d+` — [^\n]* is withdrawn .*?\*\n", "", text, flags=re.S)
    named = re.findall(r"(?:(GET|POST) )?(/v1/[a-z_/{}-]+)", text)
    return {(method, re.sub(r"\{\w*\}", "{}", path.rstrip("/"))) for method, path in named}


def extract(spec):
    texts = {name: (spec / name).read_text() for name in REQUIREMENTS}
    domain, api, wire = (texts[name] for name in SOURCES)
    surface = []
    for method, path, synchronous, purpose in re.findall(
            r"^\| (GET|POST) \| `(/v1/[^`]+)` \| (✓?) ?\| (.*) \|$", api, re.M):
        surface.append([method, path, bool(synchronous), purpose.startswith("Operator")])
    items = re.findall(r"^\d+\. (?:every )?`(GET|POST)(?: (/v1/[^`]+))?`", requirement(api, "API-48"), re.M)
    assert items[0] == ("GET", "") and len(items) == 21, items
    reasons = re.search(r"^\| `conflict` \| (.*) \|$", wire, re.M).group(1)
    enums = requirement(wire, "WIR-10a")
    enum = lambda name: words(re.search(rf"`{name}`\s+∈\s+\{{(.*?)\}}", re.sub(r"\(\*.*?\*\)", "", enums, flags=re.S), re.S).group(1))
    union = between(requirement(wire, "WIR-35"), "**The union is closed *per operation kind*", "`suspend_tenant` and")
    created, acting = re.findall(r"For (.*?): (.*?)\.", union, re.S)
    pairs = re.findall(r"^\| `(\w+)` \| `(\w+)`", requirement(domain, "DOM-13"), re.M)
    install = requirement(wire, "WIR-20")
    variants = {json.loads(body)["strategy"]: json.loads(body)["source"]["type"]
                for body in re.findall(r"```json\n(.*?)```", install, re.S)}
    variants.update(re.findall(r"^- `(\w+)`(?: \([^)]*\))?: `source\.type`(?: is)? `(\w+)`", install, re.M))
    # WIR-37: a fenced example is a whole body. One in a sentence is, where it is JSON at all: some state a shape.
    examples = [body.strip() for body in re.findall(r"^```json\n(.*?)^```", wire, re.S | re.M)]
    for body in re.findall(r"`(\{[^`]+\})`", re.sub(r"^```.*?^```", "", wire, flags=re.S | re.M)):
        with contextlib.suppress(ValueError):
            json.loads(body)
            examples.append(body)
    return {
        "sources": {name: hashlib.sha256((spec / name).read_bytes()).hexdigest() for name in REQUIREMENTS},
        "surface": surface,
        "mandated": [list(route) for route in sorted(set().union(*map(mandated, texts.values())))],
        "synchronous": [list(item) for item in items[1:]],
        "conflict_reasons": re.findall(r'"([a-z_]+)"`', reasons),
        "enums": {name: enum(name) for name in ("kind", "status", "requested_by", "system_reason")},
        "emitted": {name: sorted(set(re.findall(rf"`{name}: ([a-z_]+)`", "\n".join(texts.values()))))
                    for name in ("requested_by", "system_reason")},
        "resolutions": [[words(kinds), words(forms)] for kinds, forms in (created, acting)],
        "install_pairs": sorted([list(pair) for pair in pairs]),
        "install_variants": sorted([list(pair) for pair in variants.items()]),
        "examples": list(dict.fromkeys(examples)),
    }


def main():
    value = extract(Path(sys.argv[1]))
    locked = {f["path"]: f["sha256"] for f in json.loads((ROOT / "spec-lock.json").read_text())["files"]}
    assert all(locked[name] == digest for name, digest in value["sources"].items()), "not the pinned specification"
    text = json.dumps(value, indent=1, ensure_ascii=False) + "\n"
    if sys.argv[2:] == ["--write"]:
        OUTPUT.write_text(text)
    elif text != OUTPUT.read_text():
        sys.exit("tools/pinned_surface.json differs from the pinned specification; run with --write")


main()
