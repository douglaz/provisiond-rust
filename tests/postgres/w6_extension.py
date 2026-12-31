"""LDG-13/14/16/33/62/65, OPS-39/41/42/48, WIR-24: machines that run out, and extend-runway.

The offer costs 1.23 an hour with a one-second prepaid unit, so a machine can run out in seconds."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from fractions import Fraction
from itertools import product
import json
from math import ceil
import re

from harness import eventually
from w4_regressions import funded
from w5 import events, external, publish_control, reaped
from workflow import PARAMETERS, http

NATIVE = Fraction(123, 3600)  # minor units a second
RATE = NATIVE * 10 * Fraction(11, 10)  # satoshis a second, at 10 a minor unit and 10% margin
FENCED = ('conflict', dict(reason='cancellation_committed'))


@contextmanager
def priced(w, unit=1, price='1.23'):
    """Sell the offer above, or one at another hourly `price`. The rate has held for a day, so a test may move a mark back."""
    def sell(offer):
        w.stop_engine()
        w.stop_api()
        w.offer = offer
        w.provider_control(offers={a: [offer] for a in ('sim-a', 'sim-b')}, mode='normal')
        w.h.sql(f"UPDATE provisiond.offer_listings SET offers='{json.dumps([offer])}'")
        w.launch_api()
    usual = w.offer
    sell(dict(usual, recurring_price=price, setup_fee='0', billing_unit=dict(seconds=unit, native_floor=None)))
    w.h.sql("UPDATE provisiond.fixture_rate_history SET accepted_at=accepted_at-interval '1 day'")
    try:
        yield
    finally:
        sell(usual)


def buy(w, key, runway=7200, sats=5000):
    tenant = funded(w, key, sats)
    body = dict(w.create_body(tenant), runway_seconds=runway, max_commitment_sats=1_000_000)
    op = w.request('POST', '/v1/machines', body, tenant, 'buy-' + key, status=202)['id']
    w.wait_status(op, 'succeeded')
    return tenant, op, w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")


def at(text):
    return datetime.fromisoformat(text)


def seconds(start, end):
    elapsed = end - start
    return elapsed.days * 86400 + elapsed.seconds + Fraction(elapsed.microseconds, 1_000_000)


def usage(state):
    return [e for e in state['ledger'] if e['kind'] == 'usage_debit']


def mark(state):
    return max(at(m['high_water_mark']) for m in state['meter'])


def check_books(start, state, unbilled=0):
    """LDG-31/38/75: however many ticks charged the time since the mark `start`, together they posted
    what one increment would. Returns the satoshis debited."""
    entries, clamps = usage(state), [d for d in state['deficiencies'] if d['cause'] == 'clamp_overflow']
    ends = [at(e['increment_end']) for e in entries]
    assert ends == sorted(set(ends)) and len({e['idempotency_key'] for e in entries}) == len(entries), entries
    debited = -sum(e['amount_sats'] for e in entries)
    computed = ceil((seconds(start, mark(state)) - unbilled) * RATE)
    assert debited + sum(d['clamped_sats'] for d in clamps) == computed, (debited, clamps, computed)
    # The provider cost is recorded once, up to the last posted increment.
    last = max(ends + [at(re.split(r'\d{4}-\d\d:', d['idempotency_key'], maxsplit=1)[1]) for d in clamps])
    native = sum(r['native_minor'] for r in entries + clamps)
    assert native == ceil((seconds(start, last) - unbilled) * NATIVE), (native, start, last)
    return debited


def cancellations(w, machine):
    return w.h.sql(f"SELECT id FROM provisiond.operations WHERE machine_id='{machine}' AND kind='delete' ORDER BY created_at").splitlines()


def exhaustion(w):
    """LDG-13/14/16/33/65, OPS-39/41, STO-54, CNF-100."""
    from w6 import operation_state
    h = w.h
    with priced(w):
        w.start_engine()
        spent = [buy(w, 'spent-' + name, 40) for name in ('running', 'stopped')]
        # LDG-37: a powered-off machine still bills, and still runs out.
        h.sql(f"UPDATE provisiond.machines SET state='stopped' WHERE id='{spent[1][2]}'")

        # A machine delivered while its currency has no rate gets no runway date.
        tenant = funded(w, 'undated', 5000)
        reply = h.root / 'provider/hold-after-create'
        reply.touch()
        undated = w.request('POST', '/v1/machines', dict(w.create_body(tenant), runway_seconds=7200,
                            max_commitment_sats=1_000_000), tenant, 'buy-undated', status=202)['id']
        eventually(lambda: any(e['stage'] == 'resource_created' for e in external(w, undated)))
        h.sql("UPDATE provisiond.rates SET available=false WHERE currency='USD'")
        reply.unlink()
        w.wait_status(undated, 'succeeded')
        machines = ','.join(f"'{m}'" for _, _, m in spent)
        # Earlier cases of the phase leave their own machines and episodes in the same database.
        own = f"WHERE machine_id IN ({machines},(SELECT machine_id FROM provisiond.operations WHERE id='{undated}'))"
        routed = f'SELECT count(*) FROM provisiond.exhausted_machines {own}'

        # LDG-16/65: with no rate the date passes and the sweep routes nothing.
        eventually(lambda: h.sql(f"SELECT bool_and(runway_until<=clock_timestamp()) FROM provisiond.machines WHERE id IN ({machines})") == 't', 60)
        seen = len(events(w.engine, 'resolution_sweep_complete'))
        eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= seen + 2)
        w.stop_engine()
        assert h.sql(routed) == '0' and h.sql(f'SELECT count(*) FROM provisiond.episodes {own}') == '0'

        # STO-54: a restore's grace freezes the sweep until it ends.
        h.sql("UPDATE provisiond.rates SET available=true WHERE currency='USD'")
        for grace, expected in (('NULL', '0'), ("clock_timestamp()+interval '1 hour'", '0'),
                                ("transaction_timestamp()-interval '1 second'", '3')):
            rows = h.sql(f"""BEGIN; INSERT INTO provisiond.recovery_incidents(id,legacy,grace_ends_at,steps_completed)
                VALUES(gen_random_uuid(),true,{grace},{0 if grace == 'NULL' else 3});
                {routed}; ROLLBACK;""").splitlines()
            assert expected in rows, ('STO-54', grace, rows)
        h.sql("""CREATE TABLE provisiond.fixture_decisions(operation_id uuid,date timestamptz,mark timestamptz,decided timestamptz);
            CREATE FUNCTION provisiond.fixture_decide() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS $$ BEGIN
                INSERT INTO provisiond.fixture_decisions SELECT o.id,NEW.runway_until,
                    (SELECT max(high_water_mark) FROM provisiond.meter_totals WHERE subject_id=NEW.id),transaction_timestamp()
                    FROM provisiond.operations o WHERE o.machine_id=NEW.id AND o.kind='delete' AND o.status='running';
                RETURN NULL; END $$;
            CREATE TRIGGER fixture_decide AFTER UPDATE OF runway_until ON provisiond.machines
                FOR EACH ROW EXECUTE FUNCTION provisiond.fixture_decide()""")
        w.start_engine()
        for tenant, op, machine in spent:
            # OPS-41: the outage was not charged, so the first cancellation finds the machine funded
            # and writes its new date. So does a later one while a whole satoshi is left at the last
            # mark. The last ends the machine.
            eventually(lambda: h.sql(f"SELECT state FROM provisiond.machines WHERE id='{machine}'") == 'deleted', 60)
            *aborted, delete = cancellations(w, machine)
            w.wait_status(delete, 'succeeded')
            state = operation_state(w, delete)
            queued = [at(o['operation']['created_at']) for o in (*(operation_state(w, a) for a in aborted), state)]
            decisions = [[at(t) for t in row] for row in json.loads(h.sql(f"""SELECT jsonb_agg(jsonb_build_array(date,mark,decided) ORDER BY decided)
                FROM provisiond.fixture_decisions WHERE operation_id IN (SELECT id FROM provisiond.operations WHERE machine_id='{machine}')"""))]
            assert len(decisions) == len(queued) and decisions[-1][0] <= decisions[-1][2], decisions
            for (date, counted, decided), later in zip(decisions, queued[1:]):
                # LDG-33: whole seconds, from the later of the decision and the mark.
                assert decided < date <= later and seconds(max(decided, counted), date) >= int(1 / RATE), \
                    ('OPS-41: an abort writes a date in the future, and the next cancellation waits for it', decisions, queued)
            assert aborted
            for early in aborted:
                result = operation_state(w, early)['operation']['result']
                assert result == dict(no_mutation_required=True) and not external(w, early), result
            assert (state['operation']['requested_by'], state['operation']['system_reason']) == ('system', 'exhausted')
            closed = [(e['reasons'], e['close_reason']) for e in sorted(state['episodes'], key=lambda e: e['opened_at'])]
            assert closed == [(['exhausted'], 'funded')] * len(aborted) + [(['exhausted'], 'resource_gone')], closed
            # LDG-14: the machine and its disk are gone, by one provider delete.
            assert state['machine']['state'] == 'deleted' and state['machine']['external_id'] not in w.external()['resources']
            assert sum(e['stage'] == 'delete_accepted' for e in external(w, delete)) == 1
            assert cancellations(w, machine) == [*aborted, delete], 'LDG-14: nothing follows the end'
            # The books: the prepaid unit, then use up to the stop. The outage is the operator's.
            (outage,) = [d for d in state['deficiencies'] if d['cause'] == 'rate_outage']
            absorbed = seconds(at(outage['absorbed_from']), at(outage['absorbed_until']))
            seed = at(h.sql(f"SELECT to_json(meter_seed_at)#>>'{{}}' FROM provisiond.machines WHERE id='{machine}'"))
            debited = check_books(seed, state, absorbed)
            assert mark(state) == at(state['machine']['meter_stopped_at'])
            assert all((c['state'], c['reserved_sats']) == ('closed', 0) for c in state['commitments'])
            unit = -sum(e['amount_sats'] for e in state['ledger'] if e['kind'] == 'first_unit_debit')
            assert unit == ceil(RATE)
            assert w.request('GET', '/v1/balance', tenant=tenant)['available_sats'] == 5000 - unit - debited
            h.event('exhausted_books', machine=machine, debited=debited, first_unit=unit, absorbed=float(absorbed), snapshot=state)
        # LDG-33: the undated machine has a date once a rate exists, and is funded.
        machine = operation_state(w, undated)['machine']
        assert at(machine['runway_until']) > at(machine['created_at']) and not cancellations(w, machine['id'])


def money(w):
    """Everything a refused purchase must leave alone (CNF-307). The engine is stopped."""
    tables = 'machines commitments ledger_entries operations idempotency_records ceiling_counters operator_deficiencies'.split()
    rows = (f"(SELECT jsonb_agg(to_jsonb(r) ORDER BY to_jsonb(r)::text) FROM provisiond.{table} r)" for table in tables)
    return json.loads(w.h.sql(f"SELECT jsonb_build_array({','.join(rows)})")), len(w.external()['events'])


def tail(w, tenant, path, key, body, expected, skipped):
    """API-7, WIR-9a: one refusing tail. `expected` holds (status, kind, details, retryable) in order.
    A pacing of None is read from the entry, where it must be a positive number."""
    code, value, headers = http(w.h.ports[4], 'POST', path, body, tenant['spending_token'], key)
    assert code == expected[0][0], (key, code, value)
    error = value['error']
    details = dict(error['details'])
    entries, unchecked = details.pop('refusals'), details.pop('not_checked')
    expected = [(status, kind, {k: entry['details'].get(k) if v is None else v for k, v in wanted.items()}, retry)
                for (status, kind, wanted, retry), entry in zip(expected, entries, strict=True)]
    assert [(e['kind'], e['details'], e['retryable']) for e in entries] == [e[1:] for e in expected], (key, value)
    assert all(e['details'].get('retry_after_ms', 1) > 0 and set(e) == {'kind', 'message', 'retryable', 'details'} for e in entries), (key, value)
    status, kind, headline, _ = expected[0]
    assert (code, error['kind'], details) == (status, kind, headline), (key, value)
    assert error['retryable'] == all(e[3] for e in expected) and unchecked == skipped, (key, value)
    assert ('Retry-After' in headers) == ('retry_after_ms' in headline), (key, headers)


SOLVENCY = (503, 'halted', dict(gate='solvency', retry_after_ms=1000), True)
STALE = (503, 'halted', dict(gate='solvency_check_stale', retry_after_ms=1000), True)
UNRATED = (503, 'halted', dict(gate='rate_unavailable', retry_after_ms=1000), True)


def priced_refusals(cap, required, available):
    """The cap, then the balance: the two checks that need a price."""
    return ([(400, 'invalid_request', dict(field='/max_commitment_sats', max_commitment_sats=cap, required_sats=required), False)]
            if cap is not None and cap < required else []) + (
           [(402, 'insufficient_balance', dict(available_sats=available, required_sats=required), False)] if available < required else [])


def refusals(w):
    """LDG-62, API-7, WIR-9a/24, CNF-260, CNF-307: the refusal matrix, receipts and admission."""
    h = w.h
    with priced(w):
        w.start_engine()
        tenant, op, machine = buy(w, 'extended')
        other = funded(w, 'not-the-owner', 5000)
        w.stop_engine()
        path, create = f'/v1/machines/{machine}/actions/extend-runway', '/v1/machines'
        available = w.request('GET', '/v1/balance', tenant=tenant)['available_sats']
        before, huge = money(w), 10_000_000

        def gates(solvency, unrated, stale):
            h.sql(f"""UPDATE provisiond.funding_health SET solvency_halt={solvency},
                    solvency_checked_at=clock_timestamp()-{int(stale)}*interval '2 days';
                UPDATE provisiond.rates SET available={not unrated} WHERE currency='USD'""")

        # API-7: with both gates closed, each earlier refusal is still the only one reported.
        gates(True, True, True)
        limit = f"UPDATE provisiond.ceiling_counters SET used=used%s1000000 WHERE principal='{tenant['tenant_id']}' AND ceiling='spend'"
        status_is = f"UPDATE provisiond.tenants SET status='%s' WHERE id='{tenant['tenant_id']}'"
        good, bad = dict(additional_seconds=60), {'surprise': 1}
        for code, kind, token, body, target, change, restore in (
                (401, 'authentication', None, bad, path, None, None),
                (404, 'not_found', other, bad, path, None, None),
                (404, 'not_found', tenant, bad, path.replace(machine, op), None, None),
                (400, 'invalid_request', tenant, bad, path, None, None),
                (400, 'invalid_request', tenant, dict(additional_seconds=0), path, None, None),
                (400, 'invalid_request', tenant, dict(good, max_commitment_sats=-1), path, None, None),
                (403, 'suspended', tenant, good, path, status_is % 'suspended', status_is % 'active'),
                (429, 'ceiling_exceeded', tenant, good, path, limit % '+', limit % '-'),
                (503, 'halted', tenant, dict(amount_sats=50), '/v1/deposits', None, None)):
            if change:
                h.sql(change)
            got, value, _ = http(h.ports[4], 'POST', target, body, token and token['spending_token'], 'early-refusal')
            assert (got, value['error']['kind'], 'refusals' in value['error']['details']) == (code, kind, False), value
            if restore:
                h.sql(restore)
        assert w.request('POST', path, good, tenant, 'short', status=400)['error']['kind'] == 'invalid_request'
        assert money(w) == before

        # Every combination of an extension's tail faults.
        episode = h.sql(f"INSERT INTO provisiond.episodes(machine_id,key,reasons,state) VALUES('{machine}','delete','[\"exhausted\"]','stalled') RETURNING id").splitlines()[0]
        fence = f"UPDATE provisiond.machines SET destroy_committed=%s WHERE id='{machine}'"
        for solvency, unrated, stale, fenced in product((False, True), repeat=4):
            gates(solvency, unrated, stale)
            h.sql(fence % (f"'{episode}'" if fenced else 'NULL'))
            for cap, asked in product((None, 1), (1000, huge)):
                expected = [entry for applies, entry in ((fenced, (409, *FENCED, False)), (solvency, SOLVENCY), (stale, STALE), (unrated, UNRATED)) if applies]
                expected += [] if unrated else priced_refusals(cap, ceil(asked * RATE), available)
                skipped = [dict(check=check, because='rate_unavailable')
                           for check in (['commitment_cap'] if cap else []) + ['balance']] if unrated else []
                if expected:
                    body = dict(additional_seconds=asked, **(dict(max_commitment_sats=cap) if cap else {}))
                    tail(w, tenant, path, f'tail-{fenced:d}{solvency:d}{unrated:d}{stale:d}-{cap}-{asked}', body, expected, skipped)
        h.sql(fence % 'NULL')
        h.sql(f"UPDATE provisiond.episodes SET state='closed',closed_at=clock_timestamp(),close_reason='funded' WHERE id='{episode}'")
        gates(False, False, False)
        # D-209: a cap of 0 is a question, so it is refused also where the time costs nothing.
        price = "UPDATE provisiond.machines SET native_terms=jsonb_set(native_terms,'{offer,recurring_price}','%s') WHERE id='" + machine + "'"
        listed = h.sql(f"SELECT native_terms->'offer'->'recurring_price' FROM provisiond.machines WHERE id='{machine}'")
        h.sql(price % '"0"')
        tail(w, tenant, path, 'price-of-zero', dict(additional_seconds=1000, max_commitment_sats=0),
             [(400, 'invalid_request', dict(field='/max_commitment_sats', max_commitment_sats=0, required_sats=0), False)], [])
        h.sql(price % listed)
        assert money(w) == before, 'CNF-307: a refusal writes nothing'

        # The same for a create, whose account, offer and channel faults come first.
        account, funds = other['account'], w.request('GET', '/v1/balance', tenant=other)['available_sats']
        body = {k: v for k, v in w.create_body(other).items() if k != 'max_commitment_sats'}
        required = {}
        for asked in (1000, huge):
            code, value, _ = http(h.ports[4], 'POST', create, dict(body, runway_seconds=asked, max_commitment_sats=1), other['spending_token'], f'price-{asked}')
            required[asked] = value['error']['details']['required_sats']
            assert code == 400 and 0 <= required[asked] - ceil((asked + 7) * RATE) <= 3, value
        for health, sellable, closed in product(('healthy', 'account_unreachable', 'credentials_rejected', 'terminated'), (True, False), (False, True)):
            h.sql(f"""UPDATE provisiond.provider_account_status SET status='{health}' WHERE provider_account='{account}';
                UPDATE provisiond.offer_listings SET offers='{json.dumps([dict(w.offer, sellable=sellable)])}' WHERE provider_account='{account}';
                DELETE FROM provisiond.channel_closures;""" + (
                f"INSERT INTO provisiond.channel_closures VALUES('{account}','orders',clock_timestamp()+interval '1 hour')" if closed else ''))
            for solvency, unrated, stale in ((0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 1)):
                gates(bool(solvency), unrated, stale)
                for cap, asked in product((None, 1), (1000, huge)):
                    reasons = [because for applies, because in ((health != 'healthy', 'provider_account_not_healthy'),
                               (not sellable, 'offer_not_sellable'), (unrated, 'rate_unavailable')) if applies]
                    expected = [entry for applies, entry in (
                        (health != 'healthy', (409, 'conflict', dict(reason='state'), health != 'terminated')),
                        (not sellable, (400, 'invalid_request', dict(reason='offer_not_sellable'), False)),
                        (closed, (429, 'rate_limited', dict(retry_after_ms=None), True)),
                        (solvency, SOLVENCY), (stale, STALE), (unrated, UNRATED)) if applies]
                    expected += [] if reasons else priced_refusals(cap, required[asked], funds)
                    skipped = [dict(check=check, because=because) for check in (['commitment_cap'] if cap else []) + ['balance'] for because in reasons]
                    if expected:
                        tail(w, other, create, f'create-{health}-{sellable:d}{closed:d}{solvency:d}{unrated:d}{stale:d}-{cap}-{asked}',
                             dict(body, runway_seconds=asked, **(dict(max_commitment_sats=cap) if cap else {})), expected, skipped)
        h.sql(f"""UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account='{account}';
            UPDATE provisiond.offer_listings SET offers='{json.dumps([w.offer])}'; DELETE FROM provisiond.channel_closures""")
        gates(False, False, False)
        assert money(w) == before, 'CNF-307: a refusal writes nothing'

        # A fault that lands after the snapshot meets the conditional write behind it.
        for target, principal, purchase, statement, fault, restore, reason in (
                (path, tenant, dict(additional_seconds=1000), 'UPDATE provisiond.machines SET updated_at=',
                 fence % f"'{episode}'", fence % 'NULL', 'cancellation_committed'),
                (create, other, dict(body, runway_seconds=1000), 'SELECT status FROM provisiond.provider_account_status WHERE provider_account=$1 FOR UPDATE',
                 f"UPDATE provisiond.provider_account_status SET status='account_unreachable' WHERE provider_account='{account}'",
                 f"UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account='{account}'", 'state')):
            code, value, _ = raced(w, statement, fault, target, purchase, principal, 'raced-guard')
            assert (code, value['error']['details']['reason']) == (409, reason), value
            h.sql(restore)
        assert money(w) == before, 'the guards write nothing either'

        # The faults have cleared, and the same key and request are now admitted, once.
        w.request('POST', create, dict(body, runway_seconds=1000), other, 'create-account_unreachable-11111-None-1000', status=202)
        body, key, cost = dict(additional_seconds=1000), 'tail-0111-None-1000', ceil(1000 * RATE)
        with ThreadPoolExecutor(3) as pool:
            replies = list(pool.map(lambda _: w.request('POST', path, body, tenant, key), range(3)))
        assert replies == [w.request('GET', f'/v1/machines/{machine}', tenant=tenant)] * 3
        held = f"SELECT reserved_sats FROM provisiond.commitments WHERE machine_id='{machine}' AND state='open'"
        reserved = next(c['reserved_sats'] for c in before[0][1] if c['machine_id'] == machine)
        assert int(h.sql(held)) == reserved + cost, 'LDG-62: three requests with one key reserve once'
        assert w.request('GET', '/v1/balance', tenant=tenant)['available_sats'] == available - cost
        assert money(w)[0][2] == before[0][2], 'an extension debits nothing'
        # LDG-33/62: the stored date is derived from the grown commitment in the same transaction.
        assert h.sql(f"""SELECT m.runway_until=greatest(r.expires_at-{PARAMETERS['receipt_seconds']}*interval '1 second',t.high_water_mark)
                +floor((c.reserved_sats-m.protected_sats)::numeric*m.customer_rate_den/m.customer_rate_num)::bigint*interval '1 second'
            FROM provisiond.machines m JOIN provisiond.commitments c ON c.machine_id=m.id AND c.state='open'
            JOIN provisiond.meter_totals t ON t.subject_id=m.id JOIN provisiond.idempotency_records r ON r.key='{key}'
            WHERE m.id='{machine}'""") == 't', 'LDG-33'
        error = w.request('POST', path, dict(additional_seconds=1001), tenant, key, status=409)['error']
        assert error['details']['reason'] == 'idempotency_mismatch' and int(h.sql(held)) == reserved + cost

        # CNF-260: the extension saw no commitment, and another opened before its own did.
        h.sql(f"UPDATE provisiond.commitments SET state='closed',reserved_sats=0,closed_at=clock_timestamp() WHERE machine_id='{machine}'")
        opened = f"INSERT INTO provisiond.commitments(tenant_id,machine_id,reserved_sats,state) VALUES('{tenant['tenant_id']}','{machine}',7,'open')"
        code, value, _ = raced(w, 'INSERT INTO provisiond.commitments(tenant_id,machine_id,reserved_sats', opened, path, body, tenant, 'second-commitment')
        assert code >= 500, value
        # The wind-down of a late attachment and a create's settlement write these two statements.
        for name, statement in (
                ('OPS-36 wind-down', f"INSERT INTO provisiond.commitments(tenant_id,machine_id,operation_id,reserved_sats,state) VALUES('{tenant['tenant_id']}','{machine}','{op}',3,'open')"),
                ('create', f"UPDATE provisiond.commitments SET machine_id='{machine}' WHERE machine_id IS NULL AND state='open' AND tenant_id='{other['tenant_id']}'")):
            refused = h.run(['psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1', '-p', str(h.nodes['primary']['port']),
                             '-U', 'administrator', '-d', 'postgres'], sql=statement, ok=False)
            assert refused.returncode and 'commitment_machine_open' in refused.stderr, (name, refused.stderr)
        assert h.sql(held) == '7'


def raced(w, statement, change, path, body, tenant, key):
    """Hold a request at `statement`, make `change` in another session, then let the request go on."""
    gate = w.h.proxy.arm(statement, 'send')
    with ThreadPoolExecutor(1) as pool:
        try:
            reply = pool.submit(http, w.h.ports[4], 'POST', path, body, tenant['spending_token'], key)
            gate.wait()
            w.h.sql(change)
        finally:
            gate.release()
        return reply.result()


UNFUNDED, FUNDED = 20, 5  # satoshis a minor unit


def reprice(w, machine, rate):
    """Change the rate and store the date it gives. The engine re-derives a date
    within its stated hour (PRV-13e), so the test writes it now; the worker derives its own."""
    w.h.sql(f"""UPDATE provisiond.rates SET value=jsonb_set(value,'{{rate_num}}','{rate}') WHERE currency='USD';
        UPDATE provisiond.machines SET runway_until=clock_timestamp()+interval '{900 if rate == FUNDED else 0} seconds' WHERE id='{machine}'""")


def held(w, machine, step):
    (op,) = eventually(lambda: cancellations(w, machine))
    eventually(lambda: any(e['operation'] == op and e['step'] == step for e in events(w.engine, 'dispatch_step_held')))
    return op


def interrupted(w, machine, step=101):
    """CNF-312 route 1: the sweep enqueued the cancellation and a worker claimed it. The engine dies,
    the restart asks for a decision and the operator resolves that nothing was applied."""
    from w6 import operation_state, operator
    hold, sweep = w.control / f'hold-step-{step}', w.control / 'hold-resolution-sweep'
    hold.touch()
    w.start_engine()
    op = held(w, machine, step)
    w.stop_engine()
    hold.unlink()
    sweep.touch()
    w.start_engine()
    state = operation_state(w, op)
    assert (state['operation']['status'], state['episodes'][0]['state']) == ('needs_reconciliation', 'uncertain'), state
    operator(w, f'/v1/operations/{op}/actions/resolve', dict(resolution='not_applied', operator_ref='interrupted'), 'resolve-' + op)
    w.stop_engine()
    sweep.unlink()
    return op


def cut_off(w, machine):
    """CNF-312 survived stop: the engine records the stop of a cancellation still before its fence."""
    from w6 import operation_state
    hold = w.control / 'hold-step-101'
    hold.touch()
    engine = w.start_engine()
    op = held(w, machine, 101)
    publish_control(w.control / 'stop-operation', op)
    reaped(w, engine)
    w.engine = None
    hold.unlink()
    error = operation_state(w, op)['operation']['error']
    assert (error['kind'], error['details']['reason']) == ('conflict', 'cut_off'), error
    return op


def stalled(w, op, fenced=False):
    """Every prefix ends here, before any provider call."""
    from w6 import operation_state
    state = operation_state(w, op)
    (episode,) = state['episodes']
    assert (state['operation']['status'], episode['state']) == ('failed', 'stalled'), state
    assert state['machine']['destroy_committed'] == (episode['id'] if fenced else None)
    assert state['operation']['write_started_at'] is None and not external(w, op)
    return episode['id']


def interruptions(w):
    """OPS-15/21/41/42/48, LDG-62, CNF-312: a cancellation interrupted before its fence, then an
    extension and an operator's retry in both orders."""
    from w6 import operation_state, operator, proof
    h = w.h

    def extend(tenant, machine, status=200):
        return w.request('POST', f'/v1/machines/{machine}/actions/extend-runway', dict(additional_seconds=3600),
                         tenant, 'extend-' + machine, status=status)

    def retry(episode):
        return operator(w, f'/v1/episodes/{episode}/actions/retry', dict(reason='retry after the interruption'),
                        'retry-' + episode)['current_operation_id']

    def destroyed(op):
        w.wait_status(op, 'succeeded')
        w.stop_engine()
        state = operation_state(w, op)
        assert sum(e['stage'] == 'delete_accepted' for e in external(w, op)) == 1
        assert (state['machine']['state'], state['episodes'][0]['close_reason']) == ('deleted', 'resource_gone'), state

    with priced(w):
        rows = [(prefix, row) for prefix in ('interrupted', 'cut_off') for row in ('extended', 'fenced', 'suspended')]
        rows += [('fenced', 'undispatched'), ('fenced', 'rejected')]
        w.start_engine()
        bought = [buy(w, '-'.join(names), 800) for names in rows]
        w.stop_engine()
        # Ten more minutes of wind-down: at the higher rate no reservation covers it, at the lower
        # one each still does.
        h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"margin_seconds\":600}'")
        for (prefix, row), (tenant, _, machine) in zip(rows, bought):
            reprice(w, machine, UNFUNDED)
            if prefix != 'fenced':
                op = (interrupted if prefix == 'interrupted' else cut_off)(w, machine)
                episode = stalled(w, op)
            elif row == 'undispatched':
                op = interrupted(w, machine, 102)
                episode = stalled(w, op, fenced=True)
            else:
                hold = w.control / 'hold-step-102'
                hold.touch()
                w.start_engine()
                op = held(w, machine, 102)
                proof(w, op, delete='reject')
                hold.unlink()
                w.wait_status(op, 'failed')
                w.stop_engine()
                episode = operation_state(w, op)['machine']['destroy_committed']
                assert episode and external(w, op)
            before = operation_state(w, op)
            available = w.request('GET', '/v1/balance', tenant=tenant)['available_sats']
            if row == 'extended':
                # Order A: the extension commits first, and the retry finds the machine funded.
                extend(tenant, machine)
                fresh = retry(episode)
                w.start_engine()
                w.wait_status(fresh, 'succeeded')
                w.stop_engine()
                state = operation_state(w, fresh)
                assert (state['episodes'][0]['state'], state['episodes'][0]['close_reason']) == ('closed', 'funded'), state
                assert state['machine']['destroy_committed'] is None and state['machine']['state'] != 'deleted'
                assert not external(w, fresh)
                cost = ceil(3600 * RATE * Fraction(UNFUNDED, 10))
                paid = -sum(e['amount_sats'] for e in usage(state)[len(usage(before)):])
                assert state['commitments'][0]['reserved_sats'] == before['commitments'][0]['reserved_sats'] + cost - paid
            elif row == 'fenced':
                # Order B: the fence commits first, and the extension moves no money.
                hold = w.control / 'hold-step-102'
                hold.touch()
                fresh = retry(episode)
                w.start_engine()
                assert held_retry(w, fresh)['machine']['destroy_committed'] == episode
                error = extend(tenant, machine, 409)['error']
                assert error['details']['refusals'][0]['details'] == FENCED[1], error
                assert w.request('GET', '/v1/balance', tenant=tenant)['available_sats'] == available
                assert operation_state(w, fresh)['commitments'][0]['reserved_sats'] <= before['commitments'][0]['reserved_sats']
                hold.unlink()
                destroyed(fresh)
            else:
                # A better rate would fund the machine now. Suspension, or the fence it already has,
                # decides first (OPS-41 steps 1 and 2).
                if row == 'suspended':
                    h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant['tenant_id']}'")
                reprice(w, machine, FUNDED)
                fresh = retry(episode)
                w.start_engine()
                destroyed(fresh)
                assert operation_state(w, op)['operation']['write_started_at'] == before['operation']['write_started_at']
            h.event('w6_causal_trace', scenario=w.case, operation=fresh, boundary=f'{prefix}, {row}', before=before, snapshot=operation_state(w, fresh))
        h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{"margin_seconds":1}';
            UPDATE provisiond.rates SET value=jsonb_set(value,'{rate_num}','10') WHERE currency='USD'""")


def held_retry(w, op):
    from w6 import operation_state
    eventually(lambda: any(e['operation'] == op and e['step'] == 102 for e in events(w.engine, 'dispatch_step_held')))
    return operation_state(w, op)


EXTENSION = dict(w6_exhaustion=exhaustion, w6_extension_refusals=refusals, w6_interrupted_cancellation=interruptions)
