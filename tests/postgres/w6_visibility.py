"""PRV-36, STO-53, OPS-12/27/33: a provider whose reads lag its writes. Every account declares a window of
one second."""
import json
from uuid import uuid4

from harness import eventually
from w5 import admit, events, external, orders

LAG, SLOW_DELETE = 5, 12


def stamp(w, column, op):
    return float(w.h.sql(f"SELECT extract(epoch FROM {column}) FROM provisiond.operations WHERE id='{op}'"))


def asked(w, op, path):
    """The resolution reads of one operation that the provider received."""
    return [e['timestamp'] for e in external(w, op) if (e['path'], e['stage'], e['resolution']) == (path, 'request_received', True)]


def sweeps(w):
    return len(events(w.engine, 'resolution_sweep_complete'))


def descriptor(w, account):
    return w.h.sql(f"SELECT descriptor FROM provisiond.provider_accounts WHERE account='{account}'")


def sample(w, account):
    seconds = w.h.sql(f"SELECT max(extract(epoch FROM observed_at-dispatched_at)) FROM provisiond.provider_observations WHERE provider_account='{account}'")
    return float(seconds or 0)


def slow_listing(w):
    """CNF-292: a create that the listing shows late widens the window of the next one, in the same process."""
    from w6 import proof
    tenant, _, first = admit(w, 'listed-late')
    account = tenant['account']
    declared = descriptor(w, account)
    assert json.loads(declared)['visibility_seconds'] == 1 and sample(w, account) == 0
    proof(w, first, search='empty')
    w.provider_control(mode='drop_reply')
    engine = w.start_engine()
    w.wait_status(first, 'needs_reconciliation')
    ordered = stamp(w, 'about_to_order_at', first)
    eventually(lambda: [t for t in asked(w, first, '/search') if t > ordered + LAG])
    assert w.status(first) == 'needs_reconciliation' and sample(w, account) == 0
    w.provider_control(mode='normal')
    listed = float(w.h.sql('SELECT extract(epoch FROM clock_timestamp())'))
    proof(w, first, search='normal')
    w.wait_status(first, 'succeeded')
    dispatched, observed = map(float, w.h.sql(f"""SELECT extract(epoch FROM dispatched_at),extract(epoch FROM observed_at)
        FROM provisiond.provider_observations WHERE operation_id='{first}' AND provider_account='{account}'""").split('|'))
    assert dispatched == ordered and observed > listed, (ordered, dispatched, listed, observed)
    window = sample(w, account)
    assert abs(window - (observed - dispatched)) < .001 and window > LAG
    (breach,) = events(engine, 'provider_visibility_declaration_breached')
    assert (breach['operation'], breach['provider_account']) == (first, account)

    # The provider holds its reply to the second create until the engine's own deadline ends the call.
    reply = w.h.root / 'provider/hold-after-create'
    reply.touch()
    tenant, _, second = admit(w, 'listed-after')
    if tenant['account'] != account:  # Accounts are assigned in turn.
        w.wait_status(second, 'needs_reconciliation')
        tenant, _, second = admit(w, 'listed-after-that')
    assert tenant['account'] == account
    w.wait_status(second, 'needs_reconciliation')
    ended, swept = stamp(w, 'mutation_wait_ended_at', second), sweeps(w)
    (sent,) = [e['timestamp'] for e in orders(w, second)]
    assert ended - sent > .9, ('the call ends at its deadline', sent, ended)
    reply.unlink()
    w.wait_status(second, 'succeeded')
    searched = asked(w, second, '/search')
    assert searched[0] - ended >= window, ('PRV-36: no read before the observed window', window, searched[0] - ended)
    assert sweeps(w) >= swept + 3 and len(orders(w, second)) == 1
    assert w.engine is engine and engine.poll() is None and descriptor(w, account) == declared
    w.h.event('w6_window_widened', first=first, second=second, window=window, waited=searched[0] - ended, sweeps=sweeps(w) - swept)


def slow_delete(w):
    """CNF-237: a delete whose reply is lost, at a provider that still shows the machine."""
    from w6 import create, deletion, mutation_request_count, operation_state, proof
    for arm, effect in (('gone', 'drop_reply'), ('kept', 'unknown')):
        tenant, _, machine = create(w, 'lagging-' + arm)
        account, declared = tenant['account'], descriptor(w, tenant['account'])
        resource = operation_state(w, w.h.sql(f"SELECT id FROM provisiond.operations WHERE machine_id='{machine}'"))['machine']['external_id']
        op = deletion(w, tenant, machine, 'lagging-delete-' + arm)
        proof(w, op, delete=effect)
        before = mutation_request_count(w, '/delete')
        w.provider_control(mode='delete_gone_stale')
        # The create is old: only the delete's own window is open. STO-53: another delete took longer than the
        # declared second.
        w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=updated_at-interval '1 minute' WHERE machine_id='{machine}' AND kind='create'")
        w.h.sql(f"INSERT INTO provisiond.provider_observations VALUES('{account}','{uuid4()}',clock_timestamp()-interval '{SLOW_DELETE} seconds',clock_timestamp())")
        window = sample(w, account)
        assert window >= SLOW_DELETE > json.loads(declared)['visibility_seconds']
        w.start_engine()
        w.wait_status(op, 'needs_reconciliation')
        ended, swept = stamp(w, 'mutation_wait_ended_at', op), sweeps(w)
        direct = lambda: [e for e in w.external()['events'] if e['stage'] == 'read_response_returned' and e['path'] == '/get'
                          and e['resolution'] and e['command'] is None and e['timestamp'] > ended]
        if arm == 'gone':
            # The account pass reads the machine as it was. Inside the window that says nothing.
            eventually(direct)
            state = operation_state(w, op)
            assert state['operation']['status'] == 'needs_reconciliation' and state['machine']['meter_stopped_at'] is None, state
            # Then a pass reads it gone, which is evidence at any time, and the next read shows it again.
            w.provider_control(mode='normal')
            eventually(lambda: operation_state(w, op)['machine']['meter_stopped_at'])
            w.provider_control(mode='delete_gone_stale')
        inside = operation_state(w, op)
        read = lambda: asked(w, op, '/get')
        assert inside['operation']['status'] == 'needs_reconciliation' and not read(), ('PRV-36: resolved inside the window', inside, read())
        eventually(lambda: w.status(op) != 'needs_reconciliation')
        assert all(t - ended >= window for t in read()) and sweeps(w) >= swept + 3, (window, ended, read())
        final = operation_state(w, op)
        settled = ('succeeded', 'applied') if arm == 'gone' else ('failed', 'not_applied')
        assert (final['operation']['status'], final['operation']['resolution']) == settled, ('PRV-36', arm, final['operation'])
        later = sweeps(w)
        eventually(lambda: sweeps(w) >= later + 3)
        settled = operation_state(w, op)
        if arm == 'gone':
            assert final['machine'] == inside['machine'] and settled == final, ('PRV-36: a contrary read reverted the absence', final, settled)
            assert final['machine']['state'] == 'deleted' and all(c['state'] == 'closed' for c in final['commitments'])
        else:
            assert read() and settled['machine']['meter_stopped_at'] is None and settled['commitments'][0]['state'] == 'open'
        assert mutation_request_count(w, '/delete') == before + 1, 'OPS-12: a widened window repeats no delete'
        assert descriptor(w, account) == declared
        w.stop_engine()
        w.provider_control(mode='normal')
        w.h.event('w6_lagging_delete', arm=arm, operation=op, external_id=resource, window=window, reads=[t - ended for t in read()], snapshot=settled)


def one_match(w):
    """CNF-324, OPS-27/38, PRV-38: an accepted create settles on one resource of all channels that a direct read confirms."""
    from w6 import eligible, operation_state, proof
    single = json.loads(descriptor(w, 'sim-a'))['channels']
    w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{"channels":["orders","alternate"]}'""")
    hold = w.h.root / 'provider/hold-reconciliation'
    searches = lambda op: len(asked(w, op, '/search'))
    money = lambda op: [(c['state'], c['reserved_sats']) for c in operation_state(w, op)['commitments']]
    elsewhere = lambda op: dict(account=account, channel='alternate', correlator=op, external_id='LISTED-' + op, state='running', present=True)

    def ordered(name, **evidence):
        """The worker's own proof, while no pass resolves anything beside it."""
        nonlocal account
        w.stop_engine()
        hold.touch()
        tenant, _, op = admit(w, 'one-match-' + name)
        account = tenant['account']
        proof(w, op, settling=True, **{k: v(op) if callable(v) else v for k, v in evidence.items()})
        w.start_engine()
        eventually(lambda: w.status(op) not in ('queued', 'running'))
        w.stop_engine()
        journal = external(w, op)
        assert [e['stage'] for e in journal if e['path'] == '/order'] == ['request_received', 'accepted', 'resource_created', 'response_returned']
        return op, [e['channel'] for e in journal if (e['path'], e['stage']) == ('/search', 'request_received')]

    # The negative window is one minute.
    aged = lambda op: w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '10 minutes' WHERE id='{op}'")

    def resolve(op, status, **evidence):
        proof(w, op, **evidence)
        eligible(w, op) if status == 'succeeded' else aged(op)
        w.start_engine()
        hold.unlink(missing_ok=True)
        w.wait_status(op, status)
        w.stop_engine()
        return operation_state(w, op)

    account = None
    op, channels = ordered('normal')
    state = operation_state(w, op)
    assert (state['operation']['status'], state['operation']['resolution'], channels) == ('succeeded', None, ['orders', 'alternate']), state
    for name, matches, evidence in (
            ('zero', 0, dict(search='empty')), ('many', 2, dict(search='many')),
            ('one-on-each', 2, dict(channels=lambda op: dict(orders=[dict(elsewhere(op), channel='orders', external_id='OTHER-' + op)], alternate=[elsewhere(op)]))),
            ('failed', None, dict(failed_channel='alternate')), ('not-authoritative', None, dict(incomplete_channel='alternate')),
            ('read-failed', None, dict(direct='failed')), ('read-gone', None, dict(direct='absent'))):
        op, channels = ordered(name, **evidence)
        state = operation_state(w, op)
        details = state['operation']['error']['details'] if state['operation']['error'] else None
        assert state['operation']['status'] == 'needs_reconciliation' and state['machine'] is None and not state['ledger'], ('OPS-27', name, state['operation'])
        assert channels == ['orders', 'alternate'] and details['accepted'] is True and details.get('matches') == matches, (name, channels, details)
        if matches == 2:
            # OPS-38: nor does a later search attach one of the duplicates.
            proof(w, op, **{k: v(op) if callable(v) else v for k, v in evidence.items()})
            eligible(w, op)
            w.start_engine()
            hold.unlink()
            eventually(lambda: [e for e in events(w.engine, 'resolution_search') if e['operation'] == op and e['evidence']['matches'] == 2])
            swept = sweeps(w)
            eventually(lambda: sweeps(w) >= swept + 2)
            assert w.status(op) == 'needs_reconciliation' and operation_state(w, op)['machine'] is None
            w.stop_engine()
        state = resolve(op, 'succeeded', search='normal')
        created = next(e['resource'] for e in external(w, op) if e['stage'] == 'resource_created')
        assert (state['machine']['external_id'], len(orders(w, op))) == (created, 1), state['machine']

    # OPS-33: a matched order in progress outlives the negative window.
    for name, search in (('progress', 'in_progress'), ('nothing', 'incomplete')):
        op, _ = ordered(name, search='empty')
        reserved = money(op)
        assert reserved[0][0] == 'open' and reserved[0][1] > 0
        proof(w, op, search=search)
        aged(op)
        w.start_engine()
        hold.unlink()
        if name == 'nothing':
            eventually(lambda: money(op) == [('closed', 0)])
        before, swept = searches(op), sweeps(w)
        eventually(lambda: sweeps(w) >= swept + 4)
        state = operation_state(w, op)
        assert (state['operation']['status'], state['operation']['resolution']) == ('needs_reconciliation', None), ('OPS-33', name, state['operation'])
        assert searches(op) >= before + 4, 'the passes go on searching both channels'
        assert money(op) == (reserved if name == 'progress' else [('closed', 0)]), ('OPS-33', name, money(op))
        w.stop_engine()
        if name == 'progress':
            assert resolve(op, 'succeeded', search='normal')['operation']['resolution'] == 'observed', 'the order was delivered'
    # A complete search that finds nothing ends it.
    state = resolve(op, 'failed', search='empty')
    assert state['operation']['resolution'] == 'absent' and not state['ledger'] and state['machine'] is None
    w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{json.dumps(dict(channels=single))}'")
    w.h.event('w6_one_match', operation=op, resolution=state['operation']['resolution'])


VISIBILITY = dict(w6_slow_listing=slow_listing, w6_slow_delete=slow_delete, w6_one_match=one_match)
