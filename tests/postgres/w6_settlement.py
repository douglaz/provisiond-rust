"""LDG-12/31/32/39/66/67, OPS-15/27/31/33, PRV-13b, STO-37/45: the setup fee and the prepaid unit, from
the reservation to every settlement. The ordinary offer reserves 20 for the fee, 11 for the unit and 12
for use."""
from datetime import timedelta
from itertools import cycle
import json

from harness import eventually
from w4_regressions import funded
from w5 import admit, events, external
from w6_extension import at

FEE, UNIT, USE, CREDIT = 20, 11, 12, 115
RESERVED = FEE + UNIT + USE
DECREMENT = 'UPDATE provisiond.commitments SET reserved_sats=reserved_sats-$2'
MACHINE = 'INSERT INTO provisiond.machines'
DEBIT = 'INSERT INTO provisiond.ledger_entries'
LOSS = 'INSERT INTO provisiond.operator_deficiencies'


def kill_at(w, statement, read, nth=1):
    """The engine dies when it sends the nth `statement` of one transaction. Nothing `read` returns has
    changed, so the writes before that statement left nothing."""
    before = read()
    gate = w.h.proxy.arm(statement, 'send')
    try:
        w.start_engine()
        session = gate.wait()['pid']
        for _ in range(nth - 1):
            earlier, gate = gate, w.h.proxy.arm(statement, 'send', session=session)
            earlier.release()
            assert gate.wait()['pid'] == session
        w.engine.kill()
        w.engine.wait(timeout=5)
    finally:
        gate.release()
    w.engine = None
    assert read() == before, ('a stop between two writes leaves neither', statement, read(), before)
    w.h.event('w6_killed_between_writes', statement=statement, nth=nth, state=before)


def sell(w, offer):
    w.provider_control(offers={account: [offer] for account in ('sim-a', 'sim-b')}, mode='normal')
    w.h.sql(f"UPDATE provisiond.offer_listings SET offers='{json.dumps([offer])}',read_at=clock_timestamp()")


def set_rate(w, numerator):
    w.h.sql(f"UPDATE provisiond.rates SET value=jsonb_set(value,'{{rate_num}}','{numerator}') WHERE currency='USD'")


def available(w, tenant):
    sats = w.request('GET', '/v1/balance', tenant=tenant)['available_sats']
    assert sats >= 0, 'LDG-10'
    return sats


def ambiguous(w, op, mode='drop_reply', **evidence):
    """The provider accepts the order. Its reply is lost, or the worker's own proof of the resource fails after it."""
    from w6 import proof
    proof(w, op, **evidence)
    hold = w.h.root / 'provider/hold-reconciliation'
    hold.touch()
    w.provider_control(mode=mode)
    w.start_engine()
    w.wait_status(op, 'needs_reconciliation')
    w.stop_engine()
    w.provider_control(mode='normal')
    hold.unlink()
    if mode != 'drop_reply':
        assert [e['mode'] for e in external(w, op) if e['stage'] == 'verification_fault_returned'] == [mode]
        assert json.loads(w.h.sql(f"SELECT error->'details'->'accepted' FROM provisiond.operations WHERE id='{op}'")) is True


def charges(w, op):
    """LDG-67: what the create's record parks for the fee and for the unit."""
    from w6 import operation_state
    summary = operation_state(w, op)['operation']['request_summary']
    return tuple((summary.get(field) or {}).get('sats', 0) for field in ('setup_fee', 'first_unit'))


def parked(w, op):
    """LDG-67: the native cost of each, while the create still parks both for its resolution to settle."""
    amounts = w.h.sql(f"SELECT setup_fee->>'native_minor',first_unit->>'native_minor' FROM provisiond.pending_order_obligations WHERE operation_id='{op}'")
    return tuple(int(amount or 0) for amount in amounts.split('|')) if amounts else None


def order_requests(w, op):
    return sum(e['stage'] == 'request_received' and e.get('path') == '/order' for e in external(w, op))


def debits(state):
    return {e['kind']: -e['amount_sats'] for e in state['ledger'] if e['kind'] != 'usage_debit'}


def reservation(w):
    """CNF-315, and CNF-316's zero unit."""
    from w6 import eligible, operation_state
    hour = w.offer
    unit = lambda seconds, floor: dict(billing_unit=dict(seconds=seconds, native_floor=floor))
    others = set()
    for name, change, sats, use in (('hour', {}, UNIT, USE), ('floor', unit(3600, '0.05'), 55, USE), ('none', unit(0, None), 0, USE),
                                    ('free', dict(unit(3600, None), recurring_price='0.00'), 0, 0)):
        sell(w, dict(hour, **change))
        required = FEE + sats + use
        if sats:
            # The balance covers every term but the unit. A tenant needs 100 satoshis to become active,
            # so this request asks for more use.
            asker = funded(w, 'unit-asker-' + name)
            body = dict(w.create_body(asker), runway_seconds=36000, max_commitment_sats=1)
            needed = w.request('POST', '/v1/machines', body, asker, 'unit-asker-' + name, status=400)['error']['details']['required_sats']
            others.add(needed - sats)
            assert len(others) == 1, ('only the unit differs', name, others)
            poor = funded(w, 'unit-unpaid-' + name, needed - sats)
            journal = len(w.external()['events'])
            error = w.request('POST', '/v1/machines', dict(w.create_body(poor), runway_seconds=36000, max_commitment_sats=needed),
                              poor, 'unit-unpaid-' + name, status=402)['error']
            assert [r['details'] for r in error['details']['refusals']] == [dict(available_sats=needed - sats, required_sats=needed)], error
            assert w.h.sql(f"SELECT count(*) FROM provisiond.operations WHERE tenant_id='{poor['tenant_id']}'") == '0'
            assert len(w.external()['events']) == journal, 'the refusal comes before any provider call'
        tenant, _, op = admit(w, 'unit-' + name)
        assert charges(w, op) == (FEE, sats) and available(w, tenant) == CREDIT - required
        ambiguous(w, op, search='normal')
        state = operation_state(w, op)
        assert [(c['state'], c['reserved_sats']) for c in state['commitments']] == [('open', required)], state['commitments']
        assert not state['ledger'] and (state['operation']['request_summary'].get('first_unit') is None) == (sats == 0)
        eligible(w, op)
        w.start_engine()
        w.wait_status(op, 'succeeded')
        w.stop_engine()
        state = operation_state(w, op)
        assert debits(state) == dict(setup_fee_debit=FEE, **({'first_unit_debit': sats} if sats else {})), state['ledger']
        assert bool(state['machine']['first_unit_debit_id']) == bool(sats) and not state['deficiencies']
        w.h.event('w6_reservation', arm=name, operation=op, required=required, unit=sats, snapshot=state)
    sell(w, hour)

    # LDG-12: the reservation is committed and the engine dies before the order. OPS-15 then releases it.
    tenant, _, op = admit(w, 'before-order')
    hold = w.control / 'hold-step-8'
    hold.touch()
    w.start_engine()
    eventually(lambda: any(e['operation'] == op and e['step'] == 8 for e in events(w.engine, 'dispatch_step_held')))
    assert available(w, tenant) == CREDIT - RESERVED
    w.engine.kill()
    w.engine.wait(timeout=5)
    w.engine = None
    hold.unlink()
    assert not order_requests(w, op)
    w.start_engine()
    w.wait_status(op, 'failed')
    w.stop_engine()
    assert not order_requests(w, op) and available(w, tenant) == CREDIT


def accepted(w):
    """CNF-162, CNF-211 and CNF-316: an accepted order whose settlement is killed after each write."""
    from w6 import deletion, eligible, operation_state, proof
    hold = w.control / 'hold-step-9'

    def reprice_before_acceptance(op):
        eventually(lambda: any(e['operation'] == op and e['step'] == 9 for e in events(w.engine, 'dispatch_step_held')))
        set_rate(w, 20)
        hold.unlink()

    # Settled by the worker itself, at the authorized amounts.
    tenant, _, op = admit(w, 'direct-create')
    hold.touch()
    w.start_engine()
    reprice_before_acceptance(op)
    w.wait_status(op, 'succeeded')
    w.stop_engine()
    state = operation_state(w, op)
    assert debits(state) == dict(setup_fee_debit=FEE, first_unit_debit=UNIT) and available(w, tenant) == CREDIT - RESERVED, state
    set_rate(w, 10)

    # OPS-27, CNF-251: the worker's one transaction carries the machine row, the fee's debit and the
    # commitment's decrement. It dies between the first two, then between the last two.
    read = lambda: (operation_state(w, op), available(w, tenant))
    money = lambda: ({k: v for k, v in operation_state(w, op).items() if k != 'operation'}, available(w, tenant))
    for arm, statement, written in (('unposted', DEBIT, [MACHINE]), ('settled', DECREMENT, [MACHINE, DEBIT])):
        tenant, _, op = admit(w, arm + '-create')
        machines = lambda: w.h.sql('SELECT count(*) FROM provisiond.machines')
        hold.touch()
        gate = w.h.proxy.arm(statement, 'send')
        before = money(), machines()
        assert before[0][1] == CREDIT - RESERVED
        start = len(w.h.events)
        w.start_engine()
        reprice_before_acceptance(op)
        try:
            session = gate.wait()['pid']
            sent = [e.get('query', '') for e in w.h.events[start:] if e['event'] == 'bytes_transmitted' and e.get('session') == session]
            begin = max(i for i, q in enumerate(sent) if q.startswith('BEGIN'))
            assert [s for s in (MACHINE, DEBIT, DECREMENT) if any(s in q for q in sent[begin:])] == written, (statement, sent[begin:])
            w.engine.kill()
            w.engine.wait(timeout=5)
        finally:
            gate.release()
        w.engine = None
        assert (money(), machines()) == before, 'CNF-162, CNF-251: the machine, the debit and the decrement commit together'
        w.h.event('w6_worker_settlement_killed', before_statement=statement, sent=written, state=before)
        set_rate(w, 10)
        if statement is DEBIT:
            # The accepted order is found after the restart and lands once.
            proof(w, op, search='normal')
            eligible(w, op)
            w.start_engine()
            w.wait_status(op, 'succeeded')
            w.stop_engine()
            assert debits(operation_state(w, op)) == dict(setup_fee_debit=FEE, first_unit_debit=UNIT) and order_requests(w, op) == 1
    proof(w, op, search='normal')
    for statement, nth in ((DECREMENT, 1), (DECREMENT, 2), ('SET first_unit_debit_id=$2', 1), ('INSERT INTO provisiond.meter_totals', 1)):
        eligible(w, op)
        kill_at(w, statement, money, nth)
    set_rate(w, 20)
    eligible(w, op)
    w.start_engine()
    w.wait_status(op, 'succeeded')
    w.stop_engine()
    state, left = read()
    assert debits(state) == dict(setup_fee_debit=FEE, first_unit_debit=UNIT), state['ledger']
    assert all((e['rate_num'], e['rate_den']) == (10, 1) for e in state['ledger']), 'the authorized amount is not converted again'
    assert left == before[0][1] and [c['reserved_sats'] for c in state['commitments']] == [USE] and not state['deficiencies']
    (unit,) = [e['id'] for e in state['ledger'] if e['kind'] == 'first_unit_debit']
    assert state['machine']['first_unit_debit_id'] == unit and order_requests(w, op) == 1
    assert at(state['meter'][0]['high_water_mark']) == at(state['machine']['created_at']) + timedelta(hours=1)
    # A machine that lives a few seconds has paid the whole unit and nothing else.
    w.start_engine()
    delete = deletion(w, tenant, state['machine']['id'], 'settled-delete')
    w.wait_status(delete, 'succeeded')
    w.stop_engine()
    assert operation_state(w, op)['ledger'] == state['ledger'] and available(w, tenant) == CREDIT - FEE - UNIT
    set_rate(w, 10)


def losses(w, tenant, op, subject, unit=1):
    """LDG-66/67, STO-37: two records of the operator's own, at the rate in force when they opened."""
    from w6 import operation_state
    state = operation_state(w, op)
    rows = {d['cause']: d for d in state['deficiencies']}
    assert set(rows) == {'unrecoverable_setup_fee', 'unrecoverable_first_unit'} and len(state['deficiencies']) == 2, rows
    assert len({d['idempotency_key'] for d in rows.values()}) == 2 and not state['ledger'] and not parked(w, op)
    for cause, native in (('unrecoverable_setup_fee', 2), ('unrecoverable_first_unit', unit)):
        d = rows[cause]
        assert (d['native_minor'], d['currency'], d['rate_num'], d['rate_den'], d['absorbed_seconds'], d['clamped_sats']) == (
            native, 'USD', 20, 1, 0, None), d
        assert (d['provider_account'], d['subject_kind'], d['subject_id']) == (tenant['account'], *subject(state)), d
    return state


def unsettled(w, prefix='unsettled', modes=('drop_reply',)):
    """CNF-162, CNF-211 and CNF-317: every row of LDG-39's table that debits nothing."""
    from w6 import eligible, operation_state, operator, proof
    operation = lambda state: ('operation', state['operation']['id'])
    modes = cycle(modes)

    def ordered(name, native=1, unit=UNIT, **evidence):
        required = FEE + unit + USE
        tenant, _, op = admit(w, f'{prefix}-{name}')
        assert charges(w, op) == (FEE, unit) and available(w, tenant) == CREDIT - required
        ambiguous(w, op, next(modes), **evidence)
        state = operation_state(w, op)
        assert parked(w, op) == (2, native) and charges(w, op) == (FEE, unit) and available(w, tenant) == CREDIT - required
        assert [c['reserved_sats'] for c in state['commitments']] == [required] and not state['ledger'] and not state['deficiencies']
        return tenant, op, lambda: (operation_state(w, op), available(w, tenant))

    def aged(op):
        w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '61 seconds' WHERE id='{op}'")

    # Refused before acceptance, and resolved absent without a charge: both are released in full.
    tenant, _, op = admit(w, prefix + '-refused-create')
    w.provider_control(mode='provider_400')
    w.start_engine()
    w.wait_status(op, 'failed')
    w.stop_engine()
    w.provider_control(mode='normal')
    state = operation_state(w, op)
    assert not state['ledger'] and not state['deficiencies'] and available(w, tenant) == CREDIT
    tenant, op, _ = ordered('absent', search='empty')
    w.provider_control(remove_resource=next(e['resource'] for e in external(w, op) if e['stage'] == 'resource_created'))
    aged(op)
    w.start_engine()
    w.wait_status(op, 'failed')
    w.stop_engine()
    state = operation_state(w, op)
    assert state['operation']['resolution'] == 'absent' and not state['ledger'] and not state['deficiencies'] and not parked(w, op)
    assert available(w, tenant) == CREDIT

    # Resolved absent although the provider charged both. One transaction records both losses.
    tenant, op, read = ordered('charged', search='normal', direct='absent')
    resource = next(e['value'] for e in external(w, op) if e['stage'] == 'resource_created')
    w.provider_control(remove_resource=resource['external_id'])
    proof(w, op, search='normal', direct='absent', resources=[dict(resource, setup_fee_charged=True, first_unit_charged=True)])
    set_rate(w, 20)
    eligible(w, op)
    kill_at(w, LOSS, lambda: [read()[0][k] for k in ('commitments', 'ledger', 'deficiencies', 'machine')], 2)
    eligible(w, op)
    w.start_engine()
    w.wait_status(op, 'failed')
    w.stop_engine()
    losses(w, tenant, op, operation)
    assert available(w, tenant) == CREDIT

    # Abandoned by the operator. The unit costs the offer's floor.
    set_rate(w, 10)
    usual = w.offer
    sell(w, dict(usual, billing_unit=dict(seconds=3600, native_floor='0.05')))
    tenant, op, _ = ordered('abandoned', 5, 55, search='incomplete')
    sell(w, usual)
    set_rate(w, 20)
    operator(w, f'/v1/operations/{op}/actions/resolve', dict(resolution='abandoned', operator_ref='unsettled'), prefix + '-abandoned')
    assert losses(w, tenant, op, operation, 5)['operation']['resolution'] == 'abandoned' and available(w, tenant) == CREDIT

    # Resolved observed after the reservation was released. The losses are the operator's, and the
    # wind-down reservation opened beside them pays for neither.
    set_rate(w, 10)
    tenant, op, read = ordered('released', search='incomplete')
    aged(op)
    w.start_engine()
    eventually(lambda: operation_state(w, op)['commitments'][0]['state'] == 'closed')
    w.stop_engine()
    assert w.status(op) == 'needs_reconciliation' and parked(w, op) == (2, 1) and available(w, tenant) == CREDIT
    set_rate(w, 20)
    proof(w, op, search='normal')
    hold = w.control / 'hold-step-101'
    hold.touch()
    kill_at(w, LOSS, lambda: [read()[0][k] for k in ('commitments', 'ledger', 'deficiencies', 'machine')], 2)
    w.start_engine()
    w.wait_status(op, 'succeeded')
    state = losses(w, tenant, op, lambda state: ('machine', state['machine']['id']))
    (wind_down,) = [c for c in state['commitments'] if c['state'] == 'open']
    assert (wind_down['version'], state['machine']['first_unit_debit_id']) == (0, None) and wind_down['reserved_sats'] > 0
    assert available(w, tenant) == CREDIT - wind_down['reserved_sats'], 'only the wind-down is reserved'
    hold.unlink()
    (cleanup,) = w.h.sql(f"SELECT id FROM provisiond.operations WHERE kind='delete' AND tenant_id='{tenant['tenant_id']}'").splitlines()
    w.wait_status(cleanup, 'succeeded')
    w.stop_engine()
    set_rate(w, 10)


def unconfirmed(w):
    """CNF-325: the order's reply arrives, and the direct read or the search that must confirm it fails."""
    from w6 import create, eligible, operation_state, operator, proof
    seed = operation_state(w, create(w, 'unconfirmed-seed')[1])['machine']['external_id']
    w.provider_control(verification_resource=seed)
    hour, none = w.offer, dict(w.offer, billing_unit=dict(seconds=0, native_floor=None))

    def finish(op, status):
        eligible(w, op)
        w.start_engine()
        w.wait_status(op, status)
        w.stop_engine()
        assert not parked(w, op) and order_requests(w, op) == 1
        return operation_state(w, op)

    # The reservation is open: both debits, their decrements, the machine, the end of the operation and of
    # what it parks are one transaction. An offer without a prepaid unit has one debit.
    for name, offer, unit in (('search_network', hour, UNIT), ('get_error', hour, UNIT), ('none', none, 0)):
        sell(w, offer)
        tenant, _, op = admit(w, 'unconfirmed-' + name)
        ambiguous(w, op, 'get_error' if name == 'none' else name, search='normal')
        before = operation_state(w, op)
        assert parked(w, op) == (2, int(unit > 0)) and charges(w, op) == (FEE, unit), (name, parked(w, op))
        held = [(c['state'], c['reserved_sats']) for c in before['commitments']]
        assert held == [('open', FEE + unit + USE)], ('LDG-39: an accepted order keeps its reservation', held)
        assert not before['ledger'] and before['machine'] is None and available(w, tenant) == CREDIT - FEE - unit - USE, 'LDG-39: no debit yet'
        if name == 'get_error':
            whole = lambda: (*(operation_state(w, op)[k] for k in ('commitments', 'ledger', 'deficiencies', 'machine')), w.status(op), parked(w, op))
            for statement, nth in ((DEBIT, 1), (DECREMENT, 1), (DECREMENT, 2)):
                eligible(w, op)
                kill_at(w, statement, whole, nth)
        state = finish(op, 'succeeded')
        assert state['operation']['resolution'] == 'observed' and not state['deficiencies'], ('LDG-39: the reservation pays', state['deficiencies'])
        assert debits(state) == dict(setup_fee_debit=FEE, **({'first_unit_debit': unit} if unit else {})), state['ledger']
        assert [c['reserved_sats'] for c in state['commitments']] == [USE] and available(w, tenant) == CREDIT - FEE - unit - USE

    # Gone, with the provider's evidence of one charge alone, and without a unit to charge.
    for name, offer, charged in (('fee', hour, dict(setup_fee_charged=True)), ('unit', hour, dict(first_unit_charged=True)),
                                 ('only-fee', none, dict(setup_fee_charged=True, first_unit_charged=True)), ('given-up', none, None)):
        sell(w, offer)
        tenant, _, op = admit(w, 'unconfirmed-' + name)
        ambiguous(w, op, 'search_network', search='incomplete')
        if charged:
            resource = next(e['value'] for e in external(w, op) if e['stage'] == 'resource_created')
            w.provider_control(remove_resource=resource['external_id'])
            proof(w, op, search='normal', direct='absent', resources=[dict(resource, **charged)])
            state = finish(op, 'failed')
        else:
            operator(w, f'/v1/operations/{op}/actions/resolve', dict(resolution='abandoned', operator_ref='unsettled'), 'unconfirmed-given-up')
            state = operation_state(w, op)
        cause = 'unrecoverable_first_unit' if name == 'unit' else 'unrecoverable_setup_fee'
        assert [d['cause'] for d in state['deficiencies']] == [cause], (name, state['deficiencies'])
        assert not state['ledger'] and not parked(w, op) and available(w, tenant) == CREDIT
    sell(w, hour)
    unsettled(w, 'unconfirmed', ('get_error', 'search_network'))


SETTLEMENT = dict(w6_reservation=reservation, w6_accepted=accepted, w6_unsettled=unsettled, w6_unconfirmed=unconfirmed)
