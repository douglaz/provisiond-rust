#!/usr/bin/env python3
"""OVR-9/10a/10b/17, CNF-72/73/251, D-131: the module edges of `src/`, checked without a compiler.

The check reads every Rust file as tokens and compares what each module names with the closed tables
below. A file, module, macro, export, component or crate that a table does not list is an error, so
code the check does not know cannot pass. `boundary_compile.py` shows what the compiler refuses by
itself. After the source passes, each planted violation in `PLANTS` must fail with its own rule.
"""
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IDENT = re.compile(r'[A-Za-z_]\w*')
TOKEN = re.compile(r'''
    (?P<skip>\s+|//[^\n]*)
  | (?P<str>(?:br|cr|r)(?P<h>\#*)".*?"(?P=h)|(?:b|c)?"(?:\\.|[^"\\])*")
  | (?P<char>b?'(?:\\(?:x..|u\{[^}]*\}|.)|[^'\\])')
  | (?P<life>'[A-Za-z_]\w*)
  | (?P<id>(?:r\#)?[A-Za-z_]\w*)
  | (?P<num>\d\w*(?:\.\d\w*)?)
  | (?P<op>::|->|=>|\.\.=|\.\.|[^\sA-Za-z0-9_"'])''', re.X | re.S)

# The layer of each file: the longest matching prefix decides. A new top-level file needs a line here.
LAYERS = {
    'address.rs': 'core', 'alarm.rs': 'core', 'environment.rs': 'core', 'local.rs': 'core',
    'pricing.rs': 'core', 'retry.rs': 'core', 'terms.rs': 'terms', 'wire.rs': 'core', 'lib.rs': 'root', 'http.rs': 'http', 'http/': 'http',
    'venues.rs': 'venues', 'venues/': 'venues',
    'store/': 'store', 'entry.rs': 'entry', 'ledger.rs': 'ledger', 'ledger/': 'ledger',
    'engine.rs': 'engine', 'engine/': 'engine', 'engine/provider.rs': 'provider',
    'engine/provider/': 'provider', 'api/': 'api', 'bin/api.rs': 'program', 'bin/engine.rs': 'program',
    'bin/migrate.rs': 'program', 'bin/recovery.rs': 'program'}
# OVR-9: which layers each layer may name. `api` and the programs also need an `EXPORTS` entry.
EDGES = {
    'root': set(), 'core': {'core'}, 'terms': {'core', 'terms'}, 'http': {'core', 'http'},
    # LDG-58/61: public prices, read without a credential. The engine names the venues and never `http`.
    'venues': {'core', 'http', 'ledger', 'venues'},
    'store': {'core', 'terms', 'store'},
    'entry': {'core', 'terms', 'store', 'entry'}, 'ledger': {'core', 'store', 'ledger'},
    'provider': {'core', 'terms', 'http', 'store', 'provider'},
    'engine': {'core', 'terms', 'store', 'entry', 'ledger', 'engine', 'provider', 'venues'},
    'api': {'core', 'terms', 'http', 'store', 'entry', 'ledger', 'engine', 'api'},
    'program': {'core', 'terms', 'http', 'store', 'entry', 'ledger', 'engine', 'api'}}
# Everything `engine.rs` makes public, and who may name it. OVR-9: `api` gets the trait, its one
# implementation and the plain values its signatures carry.
TRAIT = {'CreateRequest', 'DeleteRequest', 'Enqueue', 'EpisodeAction', 'Queue', 'Resolution'}
EXPORTS = {name: {'api', 'program'} for name in TRAIT} | {name: {'program'} for name in (
    'Claim', 'Dispatcher', 'Engine', 'EngineSettings', 'ListingRefresh', 'ListingSchedule', 'Outcome',
    'RateFeed', 'check_provider', 'local_engine_settings', 'recovery', 'test_claim', 'test_lnvps_journey',
    'test_simulator_stop_cost', 'test_step')}
# The identifiers the trait's file may use in its public items. None is a credential, driver or client.
SIGNATURE = TRAIT | {
    'BoxFuture', 'Option', 'Result', 'Send', 'String', 'Sync', 'Transaction', 'Value', 'bool', 'str', 'i64',
    'DateTime', 'Utc', 'chrono', 'crate', 'fn', 'for', 'impl', 'mut', 'pub', 'self', 'struct', 'trait'}
# What owns or borrows a provider credential: no public item of the engine may name one of these.
CREDENTIAL = {'Client', 'Credential', 'Driver', 'SigningKey', 'credential', 'hetzner', 'lnvps', 'provider', 'robot'}
# External crates with a power OVR-9/10a keeps in one place. `std::env` reads are placed below.
CRATES = {
    'tokio_postgres': {'store'}, 'deadpool': {'store'}, 'socket2': {'store'},
    'k256': {'provider', 'api'}, 'ring': {'provider'}, 'russh': {'provider'}, 'md5': {'provider'}, 'bech32': {'provider', 'api'}, 'lightning_invoice': {'provider'}, 'hmac': {'api'}, 'subtle': {'api'},
    'tokio_rustls': {'http'}, 'h2': {'http'}, 'bytes': {'http'}, 'http_types': {'http'}, 'prost': {'api'}, 'webpki_roots': {'http'}, 'rustls': {'http', 'core'},
    'provisiond_guard_ffi': {'core', 'ledger', 'program'}}
OPEN_CRATES = {'anyhow', 'base64', 'chrono', 'futures_util', 'serde', 'serde_json', 'sha2', 'tokio', 'uuid'}
MACROS = set('''json format ensure bail anyhow matches vec println eprintln write writeln include_str select join
    try_join pin cfg accepts to_sql_checked thread_local task_local assert assert_eq assert_ne debug_assert panic
    unreachable include_bytes'''.split())
# Names of the material OVR-10b keeps out of the engine and the ledger, in code or in SQL.
CUSTOMER = re.compile(r'credential_digest|recovery_digest|settlement_(?:key|token)|PROVISIOND_RAIL|rail-(?:lnd|bitcoind)|'
                      r'PROVISIOND_OPERATOR|pending_settlements|rail_cursors|^Rail$')
# CNF-144: `core` names no provider, not even in a comment or a test, and branches on no account's kind.
PROVIDER = re.compile(r'lnvps|hetzner|hcloud|\brobot\b|digital ?ocean|cherry ?servers|servarica|latitude', re.I)
# CNF-144, PRV-13c: every number and every named constant that the code of `core` holds. None is a provider's
# minimum term, notice, billing unit, traffic threshold or price: a new one is refused until it is stated here.
CORE_NUMBERS = {
    'address.rs': {0, 443},                 # the default HTTPS port
    'alarm.rs': {0}, 'environment.rs': {0}, 'retry.rs': set(),
    'local.rs': {0, 1, 3, 999, 1000},       # milliseconds, and three fleet reads for one cadence
    'pricing.rs': {0, 1, 2, 6, 10, 11, 12,  # decimal places, and the months of a year
                   100, 1000, 10_000, 1_000_000},   # cents, millisatoshis, basis points, satoshis for a cent
    'wire.rs': {0, 1, 2, 15, 19, 200, 400, 401, 402, 403, 404, 409, 410, 422, 429, 500, 501, 502, 503,
                8, 16, 50, 64, 128, 253, 256, 16_384, 1_048_576, 2**53-1}}  # statuses, field lengths, page sizes
CORE_CONSTANTS = {'MARK', 'OPEN', 'BTC_SCALE', 'SAFE_INTEGER', 'ALL', 'PARSES', 'REDACTED', 'CREDENTIAL_STEM', 'CREDENTIAL_HEX',
                  'CREDENTIAL_PIECE'}
CONTROL = re.compile(r'(?:^|;)\s*(?:BEGIN|START\s+TRANSACTION|COMMIT|ROLLBACK(?!\s+TO\b)|END|PREPARE\s+TRANSACTION)\b\s*'
                     r'(?:;|$|READ|WORK|TRANSACTION|ISOLATION|/\*)')
# OVR-17: where each component that runs without a caller is defined. The last two rows of the
# requirement's table that this build does not have are absent: abuse retention and address retention.
COMPONENTS = {
    'meter_tick': 'ledger', 'accept_rate': 'ledger', 'prune_rates': 'ledger', 'due_runways': 'ledger',
    'rederive_runway': 'ledger', 'record_exclusions': 'ledger', 'leaves_wire_range': 'ledger', 'coverage': 'ledger',
    'route_exhausted': 'engine', 'route_outage_bound': 'engine', 'route_traffic_bound': 'engine', 'step_grace': 'engine', 'route_suspended_tenants': 'engine',
    'reconcile_operations': 'engine', 'reconcile_installation': 'engine', 'release_dedicated_deadlines': 'engine',
    'sweep_account': 'engine', 'refresh_listings': 'engine', 'startup_summary': 'engine', 'dispatch_next': 'engine',
    'housekeeping': 'api', 'retry_sightings': 'api', 'watch': 'api'}
# Every call the engine program's loops make on the engine, and every task the API spawns.
LOOPS = {
    'dispatch_next', 'observe_lock', 'reconcile_operations', 'reconcile_installation', 'release_dedicated_deadlines', 'rederive_runways', 'route_cancellations', 'keep_graces',
    'reconciliation_alarms', 'sweep_account', 'startup_summary', 'refresh_listings', 'meter_machines', 'read_rates',
    'record_stop', 'test_record', 'wait_records', 'is_fatal', 'clone'}
TASKS = {'housekeeping', 'funding::retry_sightings', 'funding::watch'}


class File:
    def __init__(self, name, text):
        self.name, self.text, self.tokens = name, text, []
        at = 0
        while at < len(text):
            if text.startswith('/*', at):
                depth, at = 1, at+2
                while depth:
                    mark = re.compile(r'/\*|\*/').search(text, at)
                    if not mark:
                        raise SystemExit(f'boundary: {name}: unclosed comment')
                    depth += 1 if mark[0] == '/*' else -1
                    at = mark.end()
                continue
            found = TOKEN.match(text, at)
            if not found:
                raise SystemExit(f'boundary: {name}: unreadable text at {text[at:at+20]!r}')
            at = found.end()
            if found.lastgroup != 'skip' and not found['skip']:
                kind = next(k for k in ('str', 'char', 'life', 'id', 'num', 'op') if found[k])
                value = found[0].removeprefix('r#') if kind == 'id' else found[0]
                self.tokens.append((kind, value, text.count('\n', 0, found.start())+1))
        path = name.removesuffix('.rs').removesuffix('/mod')
        self.module = [] if path == 'lib' else path.split('/')
        self.layer = LAYERS[max((p for p in LAYERS if name == p or p.endswith('/') and name.startswith(p)), key=len,
                                default='')] if any(name == p or p.endswith('/') and name.startswith(p)
                                                    for p in LAYERS) else None


# After one of these a `::` starts a path; after any other name it continues one.
KEYWORDS = set('as async await break const continue dyn else enum extern false for if impl in let loop match move mut pub '
               'ref return static struct true type unsafe use where while yield'.split())


class Unreadable(Exception):
    """A path or use-tree that `tree` does not know how to read. It is refused, never passed over."""


def tree(tokens, i, prefix):
    """The paths of the use-tree or path at `i`: (segments, alias), and where it ends. A path that starts with
    `::` has an empty first segment: its next one is a crate, whatever this file calls by that name."""
    path, out = list(prefix), []
    if tokens[i][1] == '::':
        if path:
            raise Unreadable
        path, i = [''], i+1
    while i < len(tokens):
        kind, value, _ = tokens[i]
        if value == '{':
            i += 1
            while tokens[i][1] != '}':
                inner, i = tree(tokens, i, path)
                out += inner
                if tokens[i][1] == ',':
                    i += 1
                elif tokens[i][1] != '}':
                    raise Unreadable
            return out, i+1
        if value == '*' or kind == 'id':
            path.append(value)
        else:
            raise Unreadable
        i += 1
        if i < len(tokens) and tokens[i][1] == 'as':
            return out+[(path, tokens[i+1][1])], i+2
        if i < len(tokens) and tokens[i][1] == '::' and tokens[i+1][1] != '<':
            i += 1
            continue
        return out+[(path, None)], i
    raise Unreadable


def check(files):
    found = []
    top = {f.module[0]: f.layer for f in files if len(f.module) == 1 and f.module[0] != 'lib' and f.layer}
    top |= {'store': 'store', 'api': 'api'}
    upper = defaultdict(set)     # methods that a layer adds to a type of `store`
    defined = defaultdict(set)   # the layers that define each function

    def layer(path):
        if path[:2] == ['engine', 'provider']:
            return 'provider'
        return top.get(path[0]) if path else 'root'

    for f in files:
        def bad(rule, line, text):
            found.append((rule, f'src/{f.name}:{line}: {text}'))
        if f.layer is None:
            bad('file', 1, 'no layer is stated for this file')
            continue
        if f.layer == 'core':
            for hit in PROVIDER.finditer(f.text):
                bad('neutral', f.text.count('\n', 0, hit.start())+1, f'`core` names the provider `{hit[0]}`')
        t, inside, depth = f.tokens, [], 0
        words = [v for _, v, _ in t]
        i = 0
        while i < len(t):
            kind, value, line = t[i]
            after = words[i+1] if i+1 < len(t) else ''
            before = words[i-1] if i else ''
            if value == '{':
                depth += 1
            elif value == '}':
                depth -= 1
                while inside and inside[-1][1] > depth:
                    inside.pop()
            here = f.module + [m for m, _ in inside]
            if f.layer == 'core' and 'tests' not in here:
                if value == '"kind"' and before == '[' and f.name != 'wire.rs':
                    bad('neutral', line, '`core` reads the kind of an account')
                number = re.match(r'[\d_]+', value) if kind == 'num' else None
                if number and int(number[0].replace('_', '')) not in CORE_NUMBERS.get(f.name, ()):
                    bad('neutral', line, f'the number {value} is not listed for `core`')
                if value in ('const', 'static') and after != 'fn' and after not in CORE_CONSTANTS:
                    bad('neutral', line, f'the constant `{after}` is not listed for `core`')
            if kind == 'str':
                body = value.strip('bcr#')[1:-1]
                if f.layer != 'store' and CONTROL.search(body):
                    bad('transaction', line, 'a transaction statement outside `store`')
                if f.layer in ('engine', 'provider', 'ledger') and CUSTOMER.search(body):
                    bad('customer', line, f'names {CUSTOMER.search(body)[0]}')
            # A leading `::`. After `>` it can also end `<T as Trait>::name`, so there only a crate's name counts.
            leading = value == '::' and (before not in ('>', '') and (not IDENT.fullmatch(before) or before in KEYWORDS)
                                         or before == '>' and after in set(CRATES) | OPEN_CRATES | {'provisiond'})
            if kind != 'id' and not leading:
                if value == '#' and after in ('[', '!') and 'path' in words[i+1:i+4] and (
                        f.name != 'bin/api.rs' or words[i:i+7] != ['#', '[', 'path', '=', '"../api/mod.rs"', ']', 'mod']):
                    bad('path', line, 'a `#[path]` module')
                i += 1
                continue
            if after == '!' and words[i+2:i+3] != ['='] and value not in MACROS | {'if', 'return', 'in', 'match', 'while'}:
                bad('macro', line, f'the macro `{value}!` is not listed')
            if value == 'extern' or value == 'macro' and after not in ('=', ',', ')', '.'):
                bad('macro', line, f'`{value}` item')
            if value == 'mod' and IDENT.fullmatch(after) and words[i+2] == '{':
                inside.append((after, depth+1))
            if value == 'fn' and IDENT.fullmatch(after):
                defined[after].add(f.layer)
            if value == 'impl' and before != '>':
                end = next(n for n in range(i, len(t)) if words[n] == '{')
                head = words[i+1:end]
                if head and head[-1] in ('Transaction', 'Store', 'Component', 'Session') and 'for' not in head:
                    level, n = 1, end+1
                    while level:
                        level += {'{': 1, '}': -1}.get(words[n], 0)
                        if level == 1 and words[n] == 'fn':
                            upper[words[n+1]].add(f.layer)
                        n += 1
            if value == 'pub':
                scope = ' '.join(words[i+1:words.index(')', i)+1]) if after == '(' else ''
                if f.layer == 'provider' and (not scope or scope == '( crate )'):
                    bad('visibility', line, 'wider than `pub(in crate::engine)` in the provider module')
                if f.layer == 'engine' and scope == '( crate )':
                    bad('visibility', line, 'an engine item is exported by `EXPORTS` or stays in the engine')
                if f.layer == 'engine' and not scope:
                    end, level = i+1, 0
                    while words[end] not in ('{', ';', '=') and (words[end] != ',' or level):
                        level += {'(': 1, '<': 1, ')': -1, '>': -1}.get(words[end], 0)
                        if words[end] in CREDENTIAL and not (after == 'use' and words[end] == 'provider'):
                            bad('signature', line, f'a public engine item names `{words[end]}`')
                        end += 1
                if f.name == 'engine.rs' and not scope and not inside:
                    if after == 'use':
                        try:
                            exported = tree(t, i+2, [])[0]
                        except (Unreadable, IndexError):
                            exported = [(['?'], None)]
                        for path, alias in exported:
                            if alias or path[-1] not in EXPORTS:
                                bad('export', line, f'exports `{"::".join(path)}`')
                    elif depth == 0:
                        n = i+1
                        while words[n] in ('async', 'fn', 'struct', 'enum', 'trait', 'mod', 'type', 'const', 'static', 'unsafe'):
                            n += 1
                        if words[n] not in EXPORTS or after in ('type', 'const', 'static'):
                            bad('export', line, f'exports `{words[n]}`')
                if scope:
                    i = words.index(')', i)+1
                    continue
            if f.layer in ('engine', 'provider', 'ledger') and CUSTOMER.search(value):
                bad('customer', line, f'names {value}')
            if f.layer == 'ledger' and value in ('begin', 'commit') and before == '.':
                bad('transaction', line, f'the ledger calls `{value}` on a store')
            if before in ('::', '.') and not leading:
                i += 1
                continue
            is_use = value == 'use' and after != '<'     # `use<'a>` names what an `impl Trait` captures
            if not (is_use or leading or after == '::' and value not in KEYWORDS):
                i += 1
                continue
            try:
                paths, end = tree(t, i+is_use, [])
                if is_use and words[end] != ';':
                    raise Unreadable
            except (Unreadable, IndexError):
                bad('unreadable', line, 'a path or use-tree that this check cannot read')
                i += 1
                continue
            for path, alias in paths:
                base, rest = list(here), list(path)
                name = '::'.join(path)
                outside = rest[0] == ''
                if outside:
                    rest.pop(0)
                    if rest[0] not in set(CRATES) | OPEN_CRATES | {'std', 'core', 'alloc'} and not (
                            rest[0] == 'provisiond' and f.layer in ('api', 'program')):
                        bad('path-root', line, f'`{name}` starts at an unknown crate')
                        continue
                if rest[0] == 'provisiond' and f.layer in ('api', 'program'):
                    base, rest = [], rest[1:]
                elif rest[0] == 'crate':
                    base, rest = [], rest[1:]
                elif rest[0] in ('self', 'super'):
                    while rest and rest[0] in ('self', 'super'):
                        if rest.pop(0) == 'super':
                            base.pop()
                elif rest[0] in CRATES or rest[0] in OPEN_CRATES | {'std', 'core', 'alloc'}:
                    if f.layer not in CRATES.get(rest[0], {f.layer}) and '/tests' not in f.name and 'tests' not in here:
                        bad('crate', line, f'`{rest[0]}` belongs to {sorted(CRATES[rest[0]])}')
                    if alias and len(rest) == 1:
                        bad('alias', line, f'`{name}` under another name')
                    continue
                else:
                    if is_use and rest[0] not in top and rest[0][0].islower() and f.layer not in ('program', 'api') \
                            and not (ROOT/'src'/'/'.join(here)/f'{rest[0]}.rs').exists() and f'mod {rest[0]}' not in ' '.join(words):
                        bad('path-root', line, f'`{name}` starts at an unknown name')
                    if rest[0] in top and rest[0] not in f.module and f.layer in ('program', 'api'):
                        base = []
                    else:
                        continue
                full = base+rest
                if full and full[-1] == 'self':
                    full.pop()
                if not full or full == ['*']:
                    if f.layer != 'root':
                        bad('alias', line, f'`{name}` names the crate root')
                    continue
                target = layer(full)
                if target is None:
                    # An item of the crate root, or of this file through `super`.
                    bad('path-root', line, f'`{name}` is no listed module')
                    continue
                if target not in EDGES[f.layer]:
                    bad('edge', line, f'`{f.layer}` names `{name}`, which is `{target}`')
                if alias not in (None, '_') and len(full) <= 1+(full[0] == 'engine'):
                    bad('alias', line, f'the module `{name}` under another name')
                if full[-1] == '*' and target != f.layer and not (f.layer == 'provider' and target == 'provider'):
                    bad('alias', line, f'`{name}` imports a whole module of another layer')
                if target == 'engine' and f.layer in ('api', 'program') and (
                        len(full) < 2 or f.layer not in EXPORTS.get(full[1], ())) and not (is_use and full == ['engine']):
                    bad('edge', line, f'`{f.layer}` names `{name}`, which the engine keeps from it')
            if is_use:
                i = end
                continue
            i += 1
        if f.name == 'engine/enqueue.rs':
            depth = 0
            for n, (kind, value, line) in enumerate(t):
                depth += {'{': 1, '}': -1}.get(value, 0)
                # Public items only: the trait, and the structs its signatures carry.
                if value in ('trait', 'struct') and words[n-1] == 'pub':
                    end, level = n, 0
                    while True:
                        level += {'{': 1, '}': -1}.get(words[end], 0)
                        if words[end] == ';' and level == 0 or words[end] == '}' and level == 0:
                            break
                        end += 1
                    for m in range(n, end):
                        named = t[m][0] == 'id' and words[m+1] != ':' and words[m-1] != 'fn'
                        if named and words[m] not in SIGNATURE:
                            bad('signature', t[m][2], f'the engine trait names `{words[m]}`')
        if f.name == 'bin/engine.rs':
            for n in range(len(t)-3):
                if words[n:n+2] == ['engine', '.'] and words[n+3] == '(' and words[n+2] not in LOOPS:
                    bad('component', t[n][2], f'the engine program runs `{words[n+2]}`, which no component lists')
        if f.name == 'api/mod.rs':
            for n in range(len(t)-3):
                if words[n:n+4] == ['tokio', '::', 'spawn', '(']:
                    call = ''.join(words[n+4:n+20])
                    task = re.match(r'(?:asyncmove\{)?([\w:]+)\(', call)
                    if (not task or task[1] not in TASKS) and 'tests' not in f.module and t[n][2] < next(
                            (line for kind, v, line in t if v == 'reply_tests'), 10**9):
                        bad('component', t[n][2], f'the API spawns `{call[:40]}`, which no component lists')
    for name, owner in COMPONENTS.items():
        if defined[name]-{'program'} != {owner}:
            found.append(('component', f'`{name}` belongs to `{owner}` and is defined in {sorted(defined[name])}'))
    # A method that a higher layer adds to a `store` type is callable from a lower one without a path.
    rank = {'store': 0, 'entry': 0, 'ledger': 1, 'provider': 2, 'engine': 2, 'api': 3, 'program': 3}
    for f in files:
        for n in range(1, len(f.tokens)-1):
            name = f.tokens[n][1]
            if f.layer in ('store', 'entry', 'ledger') and f.tokens[n-1][1] == '.' and f.tokens[n+1][1] == '(' and name in upper \
                    and min(rank[owner] for owner in upper[name]) > rank[f.layer] and defined[name].isdisjoint({f.layer, 'store', 'core'}):
                found.append(('edge', f'src/{f.name}:{f.tokens[n][2]}: `{f.layer}` calls `{name}`, a method of {sorted(upper[name])}'))
    return found


# One violation of each kind: (rule, file, planted text). Each must be refused under its rule.
PLANTS = [
    ('edge', 'ledger/meter.rs', 'use crate::engine::Dispatcher;'),
    ('edge', 'ledger/meter.rs', 'fn p() { let _ = super::super::engine::Dispatcher::load; }'),
    ('edge', 'store/mod.rs', 'use crate::{wire, ledger::{self, balance}};'),
    ('edge', 'store/mod.rs', 'async fn p(tx: &mut Transaction) { let _ = tx.meter_tick("m", "t").await; }'),
    ('edge', 'api/mod.rs', 'use crate::engine::{Enqueue as E, Dispatcher};'),
    ('edge', 'api/mod.rs', 'fn p() { let _ = json!({"a": engine::Dispatcher::load}); }'),
    ('edge', 'wire.rs', 'use crate::http;'),
    ('edge', 'engine/provider.rs', 'use crate::ledger::balance;'),
    ('export', 'engine.rs', 'pub use provider::Driver;'),
    ('export', 'engine.rs', 'pub use dispatch::Dispatcher as Queue;'),
    ('export', 'engine.rs', 'pub mod provider2;'),
    ('export', 'engine.rs', 'pub type Queue = provider::Driver;'),
    ('visibility', 'engine/provider.rs', 'pub fn p() -> Client { todo() }'),
    ('visibility', 'engine/provider/lnvps.rs', 'pub(crate) use credential::signing_key;'),
    ('visibility', 'engine/dispatch.rs', 'pub(crate) fn p() -> Driver { todo() }'),
    ('signature', 'engine/dispatch.rs', 'impl Dispatcher { pub fn p(&self) -> &BTreeMap<String, Driver> { todo() } }'),
    ('signature', 'engine/dispatch.rs', 'pub struct P { pub key: k256::schnorr::SigningKey }'),
    ('alias', 'ledger/meter.rs', 'use crate as c;'),
    ('alias', 'ledger/meter.rs', 'use super::super::*;'),
    ('alias', 'api/mod.rs', 'use provisiond::engine as e;'),
    ('alias', 'ledger/meter.rs', 'use crate::store as s;'),
    ('macro', 'ledger.rs', 'macro_rules! p { () => { crate::engine::provider } }'),
    ('macro', 'ledger.rs', 'include!("p.rs");'),
    ('macro', 'ledger.rs', 'extern crate tokio_postgres as pg;'),
    ('path', 'ledger.rs', '#[path = "engine/provider.rs"] mod p;'),
    ('crate', 'ledger.rs', 'use tokio_postgres::Client;'),
    ('crate', 'engine/queue.rs', 'fn p() { let _ = deadpool::managed::Pool::builder; }'),
    ('crate', 'ledger/meter.rs', 'use ::tokio_postgres::Client;'),
    ('crate', 'ledger/meter.rs', 'fn p(c: ::tokio_postgres::Client) {}'),
    ('crate', 'ledger/meter.rs', 'use {::tokio_postgres::Client};'),
    ('crate', 'ledger/meter.rs', "fn p<'a>(a: u8, c: &'a ::tokio_postgres::Client) -> bool { a > ::tokio_postgres::NoTls as u8 }"),
    ('edge', 'api/mod.rs', 'use ::provisiond::engine::Dispatcher;'),
    ('edge', 'api/mod.rs', 'fn p() { let _ = ::provisiond::engine::Dispatcher::load; }'),
    ('path-root', 'ledger/meter.rs', 'use ::unlisted::Name;'),
    ('unreadable', 'ledger/meter.rs', 'use {crate::wire ::};'),
    ('transaction', 'engine/queue.rs', 'const P: &str = "BEGIN READ WRITE";'),
    ('transaction', 'ledger/meter.rs', 'async fn p(s: &crate::store::Store) { let _ = s.begin().await; }'),
    ('customer', 'engine/queue.rs', 'const P: &str = "SELECT credential_digest FROM provisiond.tenants";'),
    ('signature', 'engine/enqueue.rs', 'pub struct P { pub key: SigningKey }'),
    ('component', 'bin/engine.rs', 'async fn p(engine: Arc<Engine>) { engine.sweep_everything().await }'),
    ('component', 'api/meter.rs', 'fn meter_tick() {}'),
    ('file', 'sweeper.rs', 'fn p() {}'),
    ('edge', 'pricing.rs', 'use crate::terms::MONTH_BOUND;'),
    ('neutral', 'pricing.rs', '// Hetzner bills by the hour.'),
    ('neutral', 'pricing.rs', 'fn p(d: &Value) -> bool { d["kind"] == "dedicated" }'),
    ('neutral', 'pricing.rs', 'fn p(o: &Value) -> bool { o["period_seconds"] == 3600 }'),
    ('neutral', 'wire.rs', 'const NOTICE_DAYS: i64 = 1;'),
]


def main():
    source = {str(p.relative_to(ROOT/'src')): p.read_text() for p in sorted((ROOT/'src').rglob('*.rs'))}
    files = {name: File(name, text) for name, text in source.items()}
    found = check(files.values())
    for rule, text in found:
        print(f'boundary: {rule}: {text}', file=sys.stderr)
    if found:
        return 1
    missed = 0
    for rule, name, text in PLANTS:
        # In front of the file, so that a test module at its end does not hold the plant.
        planted = files | {name: File(name, text+'\n'+source.get(name, ''))}
        rules = {r for r, _ in check(planted.values())}
        if rule not in rules:
            missed += 1
            print(f'boundary: planted {rule} in {name} was not refused ({sorted(rules)}): {text}', file=sys.stderr)
    print(f'boundary: {len(files)} files keep the module edges; {len(PLANTS)-missed} of {len(PLANTS)} planted violations refused')
    return bool(missed)


if __name__ == '__main__':
    sys.exit(main())
