"""LDG-14/62, OPS-8/39/48, STO-14/52, API-64: the system's own cancellation of a machine that ran out,
as its tenant sees it, and the episode that outlives its attempts."""
from datetime import datetime

from harness import eventually
from w4_regressions import funded
from w5 import events, external
from w6_extension import FENCED, cancellations, priced


PRICE = '40.00'  # an hour: a tenant's first deposit pays for seconds


def spend(w, name, runway=8):
    """A machine bought with a tenant's whole balance. The engine is running; its cancellation is held
    before the provider call."""
    asker = funded(w, 'price-' + name)
    body = dict(w.create_body(asker), runway_seconds=runway, max_commitment_sats=1)
    error = w.request('POST', '/v1/machines', body, asker, 'price-' + name, status=400)['error']
    tenant = funded(w, name, error['details']['required_sats'])
    body = dict(w.create_body(tenant), runway_seconds=runway, max_commitment_sats=1000)
    op = w.request('POST', '/v1/machines', body, tenant, 'spend-' + name, status=202)['id']
    w.wait_status(op, 'succeeded')
    machine = w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'")
    assert w.request('GET', '/v1/balance', tenant=tenant)['available_sats'] == 0
    return tenant, machine


def last_cancellation(w, machine, step):
    """The one that finds the machine unfunded; an earlier one may find a whole satoshi left."""
    def held_now():
        ops = cancellations(w, machine)
        return ops and any(e['operation'] == ops[-1] and e['step'] == step for e in events(w.engine, 'dispatch_step_held')) and ops[-1]
    return eventually(held_now, 40)


def refused_by(w, constraint, statement):
    try:
        w.h.sql(statement)
    except AssertionError as error:
        assert f'unique constraint "{constraint}"' in str(error), error
        return
    raise AssertionError(f'{constraint} admitted a second row')


def second_episode(w, machine):
    # STO-52: the refusal is the store's own.
    refused_by(w, 'episode_open', f"""INSERT INTO provisiond.episodes(machine_id,key,reasons,state)
        VALUES('{machine}','delete','["exhausted"]','attempting')""")


def exhausted(w):
    """CNF-159 and CNF-212."""
    from w6 import deletion, operation_state, proof
    h = w.h
    with priced(w, price=PRICE):
        hold, barrier = w.control / 'hold-step-102', h.root / 'provider' / 'hold-reconciliation'
        hold.touch()
        w.start_engine()
        tenant, machine = spend(w, 'history')
        op = last_cancellation(w, machine, 102)
        view = lambda: w.request('GET', f'/v1/machines/{machine}', tenant=tenant)
        history = lambda: {o['id']: o for o in w.request('GET', '/v1/operations', tenant=tenant)['operations']}
        # CNF-159: the event is in the tenant's history while the machine is still there.
        seen, before = history()[op], view()
        assert (seen['kind'], seen['status'], seen['requested_by'], seen['system_reason']) == (
            'delete_machine', 'running', 'system', 'exhausted') and seen['machine_id'] == machine, seen
        assert before['state'] == 'running', before
        # OPS-8: it holds the machine. Another cancellation is accepted and does not start.
        other = deletion(w, tenant, machine, 'while-held')

        # CNF-212: the machine is still out of runway, and further sweeps open and enqueue nothing.
        out = f"""SELECT runway_until<=clock_timestamp() AND meter_stopped_at IS NULL AND effective_cancellation_date IS NULL
            FROM provisiond.machines WHERE id='{machine}'"""
        opened = f"SELECT count(*) FROM provisiond.episodes WHERE machine_id='{machine}' AND state<>'closed'"
        attempts = [*cancellations(w, machine)]
        assert h.sql(out) == 't' and h.sql(opened) == '1'
        sweeps = len(events(w.engine, 'resolution_sweep_complete'))
        eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= sweeps + 2)
        assert h.sql(out) == 't' and h.sql(opened) == '1' and cancellations(w, machine) == attempts
        assert w.status(other) == 'queued' and w.status(op) == 'running'
        second_episode(w, machine)

        # CNF-159: like any cancel, it can lose its reply. No read settles it meanwhile, and it no longer
        # holds the machine: the tenant's cancellation starts and finishes first.
        barrier.touch()
        proof(w, op, delete='drop_reply')
        hold.unlink()
        w.wait_status(op, 'needs_reconciliation')
        w.wait_status(other, 'succeeded')
        lost = history()[op]
        assert (lost['status'], lost['requested_by'], lost['system_reason']) == ('needs_reconciliation', 'system', 'exhausted'), lost
        barrier.unlink()
        eventually(lambda: h.sql(f"SELECT state FROM provisiond.machines WHERE id='{machine}'") == 'deleted', 40)
        w.stop_engine()
        state = operation_state(w, op)
        listed = history()[op]
        assert datetime.fromisoformat(listed['created_at']) <= datetime.fromisoformat(state['machine']['meter_stopped_at']), (listed, state['machine'])
        requests = {a: [e['stage'] for e in external(w, a) if e['stage'].startswith('delete_')] for a in cancellations(w, machine)}
        assert requests[op] == ['delete_accepted', 'delete_reply_dropped'], requests
        h.event('w6_causal_trace', scenario=w.case, operation=op, boundary='exhausted, two sweeps, lost reply', snapshot=state, history=[seen, lost, listed])


def waited(w):
    """CNF-220, PRV-13b, OPS-8: the machine is held for the longest hold that the deployment states, and what was
    reserved when its cancellation was enqueued pays for the wait and for the cancellation."""
    from w6 import operation_state
    h, hold = w.h, 8
    usual = "UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"hold_seconds\":%d}'"
    h.sql(usual % hold)
    with priced(w, price=PRICE):
        w.start_engine()
        tenant, machine = spend(w, 'waited', 7 + hold)
        # No kind that this build runs holds a machine for so long. This row stands for one of another build.
        holder = h.sql(f"""INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,provider_account,
            request_summary,correlation_id) VALUES('{tenant['tenant_id']}','holds-the-machine','refresh','running','{machine}',
            '{tenant['account']}','{{}}','holds-the-machine') RETURNING id""").splitlines()[0]
        op = eventually(lambda: cancellations(w, machine), 40)[0]
        reserve = f"SELECT reserved_sats FROM provisiond.commitments WHERE machine_id='{machine}' AND state='open'"
        spent = f"SELECT COALESCE(-sum(amount_sats),0) FROM provisiond.ledger_entries WHERE machine_id='{machine}'"
        reserved, before = int(h.sql(reserve)), int(h.sql(spent))
        eventually(lambda: h.sql(f"SELECT clock_timestamp()>=created_at+interval '{hold} seconds' FROM provisiond.operations WHERE id='{op}'") == 't')
        assert h.sql(f"SELECT status||claim_number FROM provisiond.operations WHERE id='{op}'") == 'queued0', 'OPS-8: the machine was held'
        h.sql(f"UPDATE provisiond.operations SET status='failed' WHERE id='{holder}'")
        eventually(lambda: h.sql(f"SELECT state FROM provisiond.machines WHERE id='{machine}'") == 'deleted', 40)
        w.stop_engine()
        paid = int(h.sql(spent)) - before
        lost = h.sql(f"SELECT count(*) FROM provisiond.operator_deficiencies WHERE machine_id='{machine}'")
        h.event('w6_causal_trace', scenario=w.case, operation=op, boundary='another operation holds the machine', reserved=reserved,
                paid=paid, hold_seconds=hold, snapshot=operation_state(w, op))
        assert 0 < paid <= reserved and lost == '0', ('the reserve did not cover the wait', paid, reserved, lost)
    h.sql(usual % 1)


def retained(w):
    """CNF-291."""
    from w6 import operation_state, operator, proof
    h = w.h
    with priced(w, price=PRICE):
        hold = w.control / 'hold-step-102'
        hold.touch()
        w.start_engine()
        tenant, machine = spend(w, 'retained')
        op = last_cancellation(w, machine, 102)
        proof(w, op, delete='reject')
        hold.unlink()
        w.wait_status(op, 'failed')
        episode = h.sql(f"SELECT episode_id FROM provisiond.operations WHERE id='{op}'")
        second_episode(w, machine)

        # STO-14: the attempt passes its horizon and retention deletes the row.
        h.sql(f"UPDATE provisiond.operations SET updated_at=clock_timestamp()-interval '365 days' WHERE id='{op}'")
        eventually(lambda: h.sql(f"SELECT count(*) FROM provisiond.operations WHERE id='{op}'") == '0')
        gone = f"SELECT count(*) FROM provisiond.retired_operations WHERE id='{op}'"
        assert h.sql(gone) == '1'
        fenced = f"""SELECT e.state,m.destroy_committed=e.id,(SELECT count(*) FROM provisiond.episodes x WHERE x.machine_id=m.id AND x.state<>'closed')
            FROM provisiond.episodes e JOIN provisiond.machines m ON m.id=e.machine_id WHERE e.id='{episode}'"""
        assert h.sql(fenced) == 'stalled|t|1'
        second_episode(w, machine)
        error = w.request('POST', f'/v1/machines/{machine}/actions/extend-runway', dict(additional_seconds=60),
                          tenant, 'extend-retained', status=409)['error']
        assert (error['kind'], error['details']['reason']) == (FENCED[0], FENCED[1]['reason']), error
        sweeps = len(events(w.engine, 'resolution_sweep_complete'))
        eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= sweeps + 2)
        assert not cancellations(w, machine)[1:] and op not in cancellations(w, machine)

        # API-64: the retry is a second attempt of the same episode.
        view = operator(w, f'/v1/episodes/{episode}/actions/retry', dict(reason='retry after retention'), 'retry-retained')
        fresh = view['current_operation_id']
        assert view['id'] == episode and fresh != op
        w.wait_status(fresh, 'succeeded')
        w.stop_engine()
        state = operation_state(w, fresh)
        assert (state['operation']['episode_id'], state['operation']['requested_by']) == (episode, 'operator')
        ended = {e['id']: (e['state'], e['close_reason']) for e in state['episodes']}
        assert ended[episode] == ('closed', 'resource_gone') and state['machine']['state'] == 'deleted', state
        assert sum(e['stage'] == 'delete_accepted' for e in external(w, fresh)) == 1 and h.sql(gone) == '1'
        h.event('w6_causal_trace', scenario=w.case, operation=fresh, boundary='retention between two attempts', snapshot=state, removed=op)


ENDINGS = dict(w6_exhausted_history=exhausted, w6_retained_episode=retained, w6_waiting_cancellation=waited)
