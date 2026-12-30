"""LDG-9/31/32/38/39/62/64, OPS-42/48, STO-7: the history a store recorded, replayed through the
specification's model of the books (`Provisiond.Solvency`, compiled as `lean/Oracle.lean`).

`read` takes the rows out of a database, `translate` makes each one an event of the model or counts it as
not covered, and the compiled oracle decides every amount. docs/testing.md has the table."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tempfile

LEAN = Path(__file__).resolve().parents[2]/'lean'
BINARY = LEAN/'.lake/build/bin/oracle'
# The rows that say which time of a machine the operator bore, uncharged: without a rate, or in a runway grace (D-181).
SPANS = ('rate_outage', 'runway_grace')

# `at` is the instant of the row's commit. A tenant's transactions hold its lock until they commit, so
# these instants give the order in which its books changed. A row's own times are those of the
# transaction's start, which can be before the wait for that lock.
READ = """WITH commits AS (SELECT current_setting('track_commit_timestamp')::boolean AS kept)
SELECT jsonb_build_object(%s)::text FROM commits"""
ROWS = """'{name}',(SELECT COALESCE(jsonb_agg(to_jsonb(r)||jsonb_build_object('xid',r.xmin::text,
    'at',CASE WHEN kept THEN pg_xact_commit_timestamp(r.xmin) END) ORDER BY {order}),'[]') FROM provisiond.{table} r{where})"""
TABLES = (('ledger_entries', 'tenant_id,seq'), ('payments', 'id'), ('commitments', 'opened_at,id'),
          ('operations', 'id', " WHERE kind='create' AND commitment_id IS NOT NULL"), ('operator_deficiencies', 'opened_at,id'),
          ('meter_totals', 'subject_id,billing_period'), ('machines', 'id'), ('episodes', 'id'),
          ('recovery_incidents', 'id'),
          # Only what states a reserve: retention cases store receipts by the million.
          ('idempotency_records', 'created_at', """ WHERE resource_kind IN ('operation','machine')
              AND response_body->>'committed_sats' IS NOT NULL
              AND EXISTS(SELECT FROM provisiond.commitments c WHERE c.tenant_id=r.scope_id)"""))


# D-183: of the graces, an extension that was accepted while the time before the grace was still charged.
OPTIONAL = (('fixture_writes', 'sequence'), ('runway_graces', 'id', ' WHERE revive_at<settled_at AND revive_sats IS NOT NULL'))


def read(h):
    """Every stored row the replay uses, from one snapshot."""
    names = [t[0] for t in TABLES]
    # The controls also run releases that have no runway grace.
    for optional in OPTIONAL:
        if h.sql(f"SELECT to_regclass('provisiond.{optional[0]}') IS NOT NULL") == 't':
            names.append(optional[0])
    tables = [*TABLES, *OPTIONAL]
    rows = ','.join(ROWS.format(name=t[0], table=t[0], order=t[1], where=t[2] if len(t) > 2 else '')
                    for t in tables if t[0] in names)
    # Instants as microseconds: JSON text of a timestamp depends on the session's time zone.
    return json.loads(h.sql("SET timezone='UTC';" + READ % rows, timeout=30).splitlines()[-1])


def micros(text):
    if text is None:
        return None
    moment = datetime.fromisoformat(text)
    whole = moment.replace(microsecond=0)
    return int((whole-datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds())*1_000_000+moment.microsecond


def increment_end(key):
    return micros(key.split(':', 4)[4])


def translate(raw):
    """The model's events, in commit order, and the count of the rows that it has no event for."""
    covered, missing = Counter(), Counter()
    result = dict(events=[], reserves=[], machines=[])
    hands = raw.get('fixture_writes', [])
    if any(w['kind'] == 'inherited' for w in hands):
        missing["rows a test copied in from an older release"] = sum(map(len, raw.values()))
        return result, covered, missing
    by_hand = {}
    for w in hands:
        w['at'] = micros(w['at'])
        by_hand.setdefault(w['kind'], []).append(w)
    inserted = {kind: {w['new'].get('id') for w in writes if w['old'] is None} for kind, writes in by_hand.items()}
    events = []

    def event(at, rank, kind, row, /, **data):
        events.append(((at, rank, len(events)), dict(event=kind, row=row, **data)))

    machines = {m['id']: m for m in raw['machines']}
    orders = {o['id']: o for o in raw['operations']}
    when = lambda row, start: micros(row['at'] or row[start])
    receipts = {(r['scope_id'], r['created_at']): r for r in raw['idempotency_records']}
    place = lambda c: c['machine_id'] or 'none for '+(c['operation_id'] or c['id'])
    debits = [l for l in raw['ledger_entries'] if l['id'] not in inserted.get('ledger_entries', ())]

    # A test may have rewritten a row since. An entry was there before the next one of its tenant.
    entered, following = {}, {}
    for l in reversed(raw['ledger_entries']):
        entered[l['id']] = following[l['tenant_id']] = min(when(l, 'created_at'), following.get(l['tenant_id'], float('inf')))
    restated = {w['new']['id'] for w in by_hand.get('operations', [])
                if (w['old'] or {}).get('admitted_sats') != w['new']['admitted_sats']}
    first = {}
    for c in raw['commitments']:
        first.setdefault(c['operation_id'], c['id'])

    # LDG-9/62: what each commitment opened with, its extensions and its close.
    for c in raw['commitments']:
        row, order = 'commitments/'+c['id'], orders.get(c['operation_id'])
        writes = [w for w in by_hand.get('commitments', []) if w['new']['id'] == c['id']]
        own = [l for l in debits if l['commitment_id'] == c['id']]
        receipt = receipts.get((c['tenant_id'], c['opened_at']))
        # Retention removes the order, not the commitment that it opened.
        create = c['operation_id'] is not None and (order['commitment_id'] if order else first[c['operation_id']]) == c['id']
        body = (receipt or {}).get('response_body') or {}
        if writes and writes[0]['old'] is None:
            opened, at = writes[0]['new']['reserved_sats'], writes[0]['at']
        else:
            opened = order['admitted_sats'] if create and order and order['id'] not in restated else body.get('committed_sats')
            used = min([entered[l['id']] for l in own]+[micros(c['closed_at'] or '9999-01-01T00:00:00+00:00')])
            at = when(receipt, 'created_at') if receipt else used+1
            at = at if at <= used else micros(c['opened_at'])
        if opened is None:
            # A wind-down's floor, or an order retired with its amount. The least it can have been.
            missing['the amount a commitment opened with, where no row keeps it'] += 1
            opened = c['reserved_sats']-sum(l['amount_sats'] for l in own)
        owner = order or machines.get(c['machine_id'])
        event(at, 0, 'open', row, commitment=c['id'], tenant=c['tenant_id'], machine=place(c),
              order=c['operation_id'] if create else c['id'], sats=opened,
              account=(owner or {}).get('provider_account') or 'unknown',
              purpose='create' if create else 'wind_down' if c['operation_id'] else 'extension',
              order_tenant=(owner or {}).get('tenant_id'),
              order_machine=order['machine_id'] if order else None)
        for w in writes:
            if (w['old'] or {}).get('state') != w['new']['state']:
                missing['a commitment that a test opened or closed'] += 1
            elif w['new']['state'] == 'open' and w['new']['reserved_sats'] != w['old']['reserved_sats']:
                missing['a reserve that a test set'] += 1
                event(w['at'], 0, 'reserve_by_hand', row, commitment=c['id'], tenant=c['tenant_id'], reserved=w['new']['reserved_sats'])
        # What it reserved pays for no time before it. So for the model the old reserve ends where that time is
        # settled, and the new one opens there.
        early = [g for g in raw.get('runway_graces', []) if g['machine_id'] == c['machine_id'] and c['opened_at'] < g['revive_at']
                 and (c['closed_at'] is None or g['settled_at'] < c['closed_at'])]
        for g in early:
            old = [entered[l['id']] for l in own if l['kind'] == 'usage_debit' and increment_end(l['idempotency_key']) <= micros(g['charge_until'])]
            old += [when(d, 'opened_at') for d in raw['operator_deficiencies'] if d['cause'] == 'clamp_overflow' and d['machine_id'] == c['machine_id']
                    and d['idempotency_key'].startswith('usage:') and increment_end(d['idempotency_key']) <= micros(g['charge_until'])]
            event(max([micros(g['settled_at']), *old]), 3, 'reserve_by_hand', 'runway_graces/'+g['id'], commitment=c['id'],
                  tenant=c['tenant_id'], reserved=g['revive_sats'])
        for r in raw['idempotency_records']:
            if any(g['revive_at'] <= r['created_at'] < g['settled_at'] for g in early) and r['resource_id'] == c['machine_id']:
                continue
            # LDG-62: the receipt of an extension states the reserve it left.
            if (r['resource_kind'], r['resource_id']) == ('machine', c['machine_id']) and r['created_at'] != c['opened_at'] \
                    and c['opened_at'] < r['created_at'] and (c['closed_at'] is None or r['created_at'] < c['closed_at']) \
                    and 'committed_sats' in (r['response_body'] or {}):
                covered['extensions'] += 1
                event(when(r, 'created_at'), 0, 'extend', 'idempotency_records/'+r['key'], commitment=c['id'],
                      tenant=c['tenant_id'], reserved=r['response_body']['committed_sats'])
        if c['state'] == 'closed':
            # `closed_at` is a clock read under the tenant's lock. A posting of the same transaction comes first.
            last = [when(x, 'opened_at') for x in raw['operator_deficiencies'] if x['xid'] == c['xid']
                    and x['cause'] == 'clamp_overflow' and x['machine_id'] == c['machine_id']]
            last += [entered[l['id']] for l in own if l['xid'] == c['xid']]
            event(max(last, default=micros(c['closed_at'])), 3, 'close', row,
                  commitment=c['id'], tenant=c['tenant_id'])
        result['reserves'].append(dict(row=row, commitment=c['id'], reserved=c['reserved_sats'], open=c['state'] == 'open'))
        covered['commitments'] += 1

    # LDG-31/39: one posting for each key: what the customer paid and what the operator bore of it.
    paid = {p['ledger_entry_id']: p for p in raw['payments']}
    clamps = {d['idempotency_key']: d for d in raw['operator_deficiencies'] if d['cause'] == 'clamp_overflow'
              and d['id'] not in inserted.get('operator_deficiencies', ())}
    increments, outages = {}, {}

    def usage(machine, row, key, at):
        increments.setdefault(machine, []).append(dict(row=row, end=increment_end(key), at=at))

    for l in raw['ledger_entries']:
        row, at = 'ledger_entries/'+l['id'], entered[l['id']]
        common = dict(tenant=l['tenant_id'], balance=l['balance_after'])
        if l['id'] in inserted.get('ledger_entries', ()) or l['kind'] == 'correction':
            missing['an entry that a test wrote'] += 1
            event(at, 1, 'entry_by_hand', row, sats=l['amount_sats'], **common)
        elif l['kind'] == 'topup':
            covered['ledger_entries'] += 1
            payment = paid.get(l['id'], {})
            event(at, 1, 'deposit', row, sats=l['amount_sats'], paid=payment.get('amount_sats'),
                  paid_to=payment.get('credited_tenant_id'), **common)
        else:
            covered['ledger_entries'] += 1
            clamp = clamps.pop(l['idempotency_key'], None)
            covered['operator_deficiencies'] += clamp is not None
            event(at, 1, 'debit', row, machine=l['machine_id'], order=l['operation_id'], commitment=l['commitment_id'],
                  kind=l['kind'].removesuffix('_debit'), customer=-l['amount_sats'], paired=True,
                  account=machines[l['machine_id']]['provider_account'], absorbed=int(clamp['clamped_sats']) if clamp else 0, **common)
            if l['kind'] == 'usage_debit':
                usage(l['machine_id'], row, l['idempotency_key'], at)
    for d in raw['operator_deficiencies']:
        row, at, cause = 'operator_deficiencies/'+d['id'], when(d, 'opened_at'), d['cause']
        order = orders.get(d['operation_id'])
        machine = d['machine_id'] or 'none for '+d['operation_id']
        common = dict(tenant=(order or machines.get(d['machine_id']) or {}).get('tenant_id'), machine=machine, account=d['provider_account'],
                      customer=0, order=d['operation_id'])
        fee = {'unrecoverable_setup_fee': 'setup_fee', 'unrecoverable_first_unit': 'first_unit'}.get(cause)
        if d['id'] in inserted.get('operator_deficiencies', ()):
            missing['a deficiency that a test wrote'] += 1
            if cause in SPANS and d['subject_kind'] == 'machine':
                outages.setdefault(d['subject_id'], []).append(d)
        elif cause in SPANS:
            covered['operator_deficiencies'] += 1
            outages.setdefault(machine, []).append(d)
        elif d['idempotency_key'] in clamps:
            covered['operator_deficiencies'] += 1
            kind = d['idempotency_key'].split(':')[0].removesuffix('_debit')
            event(at, 1, 'debit', row, kind=kind, absorbed=int(d['clamped_sats']), paired=None if kind == 'usage' else True, **common)
            if kind == 'usage':
                usage(machine, row, d['idempotency_key'], at)
        elif fee and order and d['idempotency_key'] in (f'{cause}:{order["id"]}', f'{fee}_debit:{order["id"]}'):
            covered['operator_deficiencies'] += 1
            # LDG-39: the row has the native cost alone. The order keeps the satoshis that it was computed as.
            event(at, 4, 'debit', row, kind=fee, absorbed=order['request_summary'][fee]['sats'], paired=False, **common)
        elif cause != 'clamp_overflow':
            missing[{'late_attach_cleanup': "a late attach's wind-down cost", 'account_loss': 'exposure on a lost account'}.get(cause, 'a pay-first loss, or one whose order is retired')] += 1
    result['events'] = [e for _, e in sorted(events, key=lambda e: e[0])]

    missing['a recovery incident'] = len(raw['recovery_incidents'])

    # LDG-38/64: marks, stops and the time without a rate.
    totals = {}
    for t in raw['meter_totals']:
        totals.setdefault(t['subject_id'], []).append(t)
    for m in machines.values():
        marks, stop = totals.get(m['id'], []), micros(m['meter_stopped_at'])
        sets = [w for w in by_hand.get('meter_totals', []) if w['new']['subject_id'] == m['id']]
        moved = [w for w in by_hand.get('machines', []) if w['new']['id'] == m['id'] and (w['old'] or {}).get('meter_stopped_at') != w['new']['meter_stopped_at']]
        fenced = [w for w in by_hand.get('machines', []) if w['new']['id'] == m['id'] and (w['old'] or {}).get('destroy_committed') != w['new']['destroy_committed']] \
            or [w for w in by_hand.get('episodes', []) if w['new']['machine_id'] == m['id']]
        last = max(marks, key=lambda t: micros(t['high_water_mark']), default=None)
        posts = increments.get(m['id'], [])
        seed = micros(m['meter_seed_at'])
        if sets:
            missing['a mark that a test set, and the time before it'] += 1
            seed = max(micros(w['new']['high_water_mark']) for w in sets if w['xid'] == sets[-1]['xid'])
            posts = [p for p in posts if p['at'] > sets[-1]['at']]
        reason = ('a machine without a meter' if last is None or seed is None else
                  'a meter that is quarantined' if m['meter_quarantined']
                  or any(w['new']['id'] == m['id'] and w['new']['meter_quarantined'] for w in by_hand.get('machines', [])) else
                  'a stop that a test set' if moved else
                  "time charged before a cancellation's date was heard" if stop and stop == micros(m['effective_cancellation_date'])
                  and any(p['end'] > stop for p in posts) else None)
        if fenced:
            missing['a fence or an episode that a test set'] += 1
        fence = {} if fenced else dict(
            fence=m['destroy_committed'] and 'episodes/'+m['destroy_committed'],
            episodes=[dict(row='episodes/'+e['id'], state=e['state'], reason=e['close_reason'])
                      for e in raw['episodes'] if e['machine_id'] == m['id']])
        covered['episodes'] += len(fence.get('episodes', ()))
        if reason:
            missing[reason] += 1
        meter = {} if reason else dict(
            seed=seed, mark=micros(last['high_water_mark']), mark_row=f"meter_totals/{m['id']}/{last['billing_period']}",
            increments=sorted((dict(row=p['row'], end=p['end']) for p in posts), key=lambda p: p['end']),
            outages=[dict(row='operator_deficiencies/'+o['id'], until=micros(o['absorbed_until']), seconds=o['absorbed_seconds'],
                          **{'from': micros(o['absorbed_from'])}) for o in outages.get(m['id'], ())])
        covered['meter_totals'] += 0 if reason else len(marks)
        covered['machines'] += not reason
        result['machines'].append(dict(row='machines/'+m['id'], machine=m['id'], tenant=m['tenant_id'],
                                       account=m['provider_account'], stop=stop, metered=not reason, **meter, **fence))
    return result, covered, +missing


def build():
    """`lake build oracle`, under the lock that the service's own Lean build takes."""
    (LEAN/'.lake').mkdir(exist_ok=True)
    with (LEAN/'.lake/guard-build.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        subprocess.run(['lake', 'build', 'oracle'], cwd=LEAN, check=True, stdout=sys.stderr)


def judge(command, *histories):
    """The oracle's verdict: accepted, or the first row that the model cannot write and why."""
    with tempfile.TemporaryDirectory() as folder:
        paths = [Path(folder)/str(n) for n in range(len(histories))]
        for path, history in zip(paths, histories):
            path.write_text(json.dumps(history))
        result = subprocess.run([str(BINARY), command, *map(str, paths)], capture_output=True, text=True, timeout=30)
    assert result.returncode in (0, 1) and result.stdout, (result.returncode, result.stderr)
    return json.loads(result.stdout)


def refusals(raw):
    """In a copy of a good history change one stored value. Each is refused, at the row that states it."""
    paid = {l['machine_id'] for l in raw['ledger_entries']}
    gone = next(m for m in raw['machines'] if m['id'] in paid and m['meter_stopped_at'] and not m['meter_quarantined'])
    sold = lambda table, key: next(i for i, r in enumerate(raw[table]) if r[key] == gone['id'])
    earlier = lambda text: (datetime.fromisoformat(text)-timedelta(seconds=1)).isoformat()
    later = lambda text: (datetime.fromisoformat(text)+timedelta(seconds=1)).isoformat()
    other = next(m['tenant_id'] for m in raw['machines'] if m['tenant_id'] != gone['tenant_id'])
    changes = dict(
        amount=('ledger_entries', sold('ledger_entries', 'machine_id'), 'amount_sats', lambda sats: sats-1),
        owner=('commitments', sold('commitments', 'machine_id'), 'tenant_id', lambda _: other),
        mark=('meter_totals', sold('meter_totals', 'subject_id'), 'high_water_mark', earlier),
        stop=('machines', raw['machines'].index(gone), 'meter_stopped_at', later),
        reserve=('commitments', sold('commitments', 'machine_id'), 'reserved_sats', lambda sats: sats+1))
    verdicts = {}
    for name, (table, index, column, change) in changes.items():
        copy = json.loads(json.dumps(raw))
        row = copy[table][index]
        row[column] = change(row[column])
        verdicts[name] = verdict = judge('replay', translate(copy)[0])
        stated = f"{table}/{row['subject_id']+'/'+row['billing_period'] if table == 'meter_totals' else row['id']}"
        assert not verdict['accepted'] and verdict['row'] == stated, (name, stated, verdict)
    return verdicts


def replay(h):
    """Refuse a store whose recorded history the model cannot reach. What it does not cover is counted."""
    raw = read(h)
    (h.root/'books-history.json').write_text(json.dumps(raw))
    history, covered, missing = translate(raw)
    verdict = judge('replay', history)
    h.event('books_replayed', verdict=verdict, covered=dict(covered), not_covered=dict(missing))
    assert verdict['accepted'], ('the model cannot reach the recorded history', verdict)
    return history
