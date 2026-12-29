"""OPS-11/15/16/21/43/49, LDG-32/39, STO-58 (CNF-358, CNF-360, CNF-361): a create that ends around step 8.

Two accounts sell. On `resource` an offer is one machine, which its create holds, and on `standard` it is a product
of a catalogue and the channel has no correlator. Both take a key for each order, so an upload before its time shows."""
from itertools import count
import json

from harness import eventually
from w5 import events, external, publish_control, reaped, snapshot
from w6_requests import Sale
from workflow import ORDER_LICENCE_WRITE, SSH_KEY

CHANNELS = {'sim-a': dict(offer_is_resource=True, correlator='operation_id'), 'sim-b': dict(offer_is_resource=False, correlator='none')}
RESTARTED = 'interrupted by ordinary restart'
NULL_GUARD = "kind='create' AND about_to_order_at IS NULL AND NOT $2"
RELEASE = "UPDATE provisiond.commitments SET state='closed',reserved_sats=0"


class Shop:
    def __init__(self, w):
        self.w, self.lots = w, count()
        lots = [dict(w.offer, id=f'lot-{n}') for n in range(60)]
        w.stop_engine()
        for account, channel in CHANNELS.items():
            change = json.dumps(dict(channel, temporary_keys=True))
            w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{change}' WHERE account='{account}'")
        w.h.sql(f"UPDATE provisiond.offer_listings SET offers='{json.dumps(lots)}',read_at=clock_timestamp()")
        w.provider_control(offers=dict.fromkeys(CHANNELS, lots))
        w.restart_api()
        self.sales = []
        for account in CHANNELS:
            w.h.sql(f"UPDATE provisiond.provider_accounts SET assignable=(account='{account}')")
            self.sales.append(Sale(w, 'shop-' + account))
            assert self.sales[-1].account == account
        self.controls = []

    def buy(self, sale):
        return sale.create(f'lot-{next(self.lots)}', ssh_public_keys=[SSH_KEY + ' person@example.org'])['id']

    def bought(self, sale):
        """A create as its admission left it: no engine runs that could end it before it is read."""
        op = self.buy(sale)
        held = snapshot(self.w, op)
        stored = self.w.h.sql(f"SELECT request->>'ssh_public_keys' FROM provisiond.operations WHERE id='{op}'")
        assert json.loads(stored) == [SSH_KEY], 'CNF-80 (STO-21): a key is stored without its comment'
        assert held['commitment']['state'] == 'open' and len(held['exclusions']) == CHANNELS[sale.account]['offer_is_resource']
        return op

    def hold(self, name, provider=False):
        path = (self.w.h.root / 'provider' if provider else self.w.control) / name
        path.touch()
        self.controls.append(path)
        return path

    def resume(self):
        while self.controls:
            self.controls.pop().unlink(missing_ok=True)

    def at_step(self, op, step):
        eventually(lambda: [e for e in events(self.w.engine, 'dispatch_step_held') if (e['operation'], e['step']) == (op, step)])

    def attempt(self, gate, reply=None):
        """The session whose step-8 write waits at `gate`; with `reply`, its COMMIT waits there and the write is let go."""
        connection = gate.wait()
        if reply is None:
            return connection, None
        commit = self.w.h.proxy.arm('store COMMIT', reply, session=connection['pid'])
        gate.release()
        commit.wait()
        return connection, commit

    def cut(self, connection, gate):
        self.w.h.proxy.close_connection(connection, 'step-8-session')
        gate.release()

    def kill(self):
        self.w.engine.kill()
        self.w.engine.wait(timeout=5)
        self.w.stop_engine()

    def asked(self, op):
        return {e['path'] for e in external(self.w, op) if e['stage'] == 'request_received'}

    def given_back(self, sale, op, kind, licensed, retryable=True, details=None):
        """`failed`, with the reserve, its claim on the offer and its money back. The provider was asked for its offers alone."""
        self.w.wait_status(op, 'failed')
        view = self.w.operation_reads(sale.tenant, op, kind, retryable, details)
        state = snapshot(self.w, op)
        assert (state['operation']['about_to_order_at'] is not None) == licensed, state
        assert (state['commitment']['state'], state['commitment']['reserved_sats']) == ('closed', 0), state
        assert not (state['ledger'] or state['machines'] or state['exclusions']), state
        assert self.asked(op) <= {'/offers'}, (op, self.asked(op))
        return view

    def open(self, sale, op, kind, **details):
        """`needs_reconciliation`, with everything still reserved."""
        self.w.wait_status(op, 'needs_reconciliation')
        error = self.w.operation_reads(sale.tenant, op, kind)['error']
        assert {k: error['details'].get(k) for k in details} == details and 'never_sent' not in error['details'], error
        state = snapshot(self.w, op)
        assert state['commitment']['state'] == 'open' and len(state['exclusions']) == CHANNELS[sale.account]['offer_is_resource'], state
        return state


def kills(w):
    """CNF-358: the engine dies before step 8 has committed, and after."""
    shop = Shop(w)
    shop.hold('hold-reconciliation', provider=True)
    marked = lambda op: w.h.sql(f"SELECT about_to_order_at FROM provisiond.operations WHERE id='{op}'")
    for sale in shop.sales:
        for point in ('list', 'validated', 'write', 'committed', 'ordered'):
            for recorded in (False, True) if point in ('list', 'validated', 'write') else (False,):
                op, gate = shop.bought(sale), None
                path = shop.hold(dict(list='hold-offers', ordered='hold-after-create').get(point, 'hold-step-8'), point in ('list', 'ordered'))
                if point in ('write', 'committed'):
                    path.unlink()
                if point == 'committed':
                    shop.hold('hold-step-9')
                if point == 'write':
                    gate = w.h.proxy.arm(ORDER_LICENCE_WRITE, 'send')
                w.start_engine()
                if point == 'validated':
                    shop.at_step(op, 8)
                elif point == 'committed':
                    shop.at_step(op, 9)
                elif point == 'write':
                    connection, commit = shop.attempt(gate, 'send')
                else:
                    stage = 'request_held' if point == 'list' else 'resource_created'
                    eventually(lambda: [e for e in external(w, op) if e['stage'] == stage])
                shop.kill()
                if gate:
                    shop.cut(connection, commit)
                licence = marked(op)
                assert bool(licence) == (point in ('committed', 'ordered')) and w.status(op) == 'running', (point, licence)
                error = dict(kind='internal', message='recorded before the kill', retryable=False, details=dict(accepted=False))
                if recorded:
                    w.h.sql(f"UPDATE provisiond.operations SET error='{json.dumps(error)}' WHERE id='{op}'")
                for control in shop.controls[1:]:
                    control.unlink(missing_ok=True)
                del shop.controls[1:]
                w.start_engine()
                if licence:
                    shop.open(sale, op, 'internal')
                    assert marked(op) == licence
                    assert ('/order' in shop.asked(op)) == (point == 'ordered'), shop.asked(op)
                else:
                    view = shop.given_back(sale, op, 'internal', False, not recorded)
                    assert view['error']['message'] == (error['message'] if recorded else RESTARTED), view
                w.stop_engine()
                w.h.event('killed_create_observed', account=sale.account, point=point, recorded=recorded, state=w.status(op))
    shop.resume()


def guards(w):
    """CNF-360: what step 8 refuses, and the restart's one transaction."""
    shop = Shop(w)
    h = w.h
    # A row that the worker no longer owns: nothing is written and nothing follows.
    open_state = """status='needs_reconciliation',request=NULL,error='{"kind":"internal","message":"fixture","retryable":false,"details":{}}'"""
    for change in (open_state, 'claim_number=claim_number+1'):
        op = shop.buy(shop.sales[0])
        hold = shop.hold('hold-step-8')
        w.start_engine()
        shop.at_step(op, 8)
        h.sql(f"UPDATE provisiond.operations SET {change} WHERE id='{op}'")
        before = snapshot(w, op)
        hold.unlink()
        eventually(lambda: [e for e in events(w.engine, 'dispatch_license_refused') if e['operation'] == op])
        w.stop_engine()
        after = snapshot(w, op)
        assert after == before and after['operation']['about_to_order_at'] is None and shop.asked(op) == {'/offers'}, (change, after)
        h.sql(f"UPDATE provisiond.operations SET {open_state} WHERE id='{op}'")
    # The account changes after step 1 has read it, on each channel.
    for status, reason in (('credentials_rejected', 'state'), ('account_unreachable', 'state'), ('terminated', 'account_terminated')):
        for sale in shop.sales:
            op = shop.buy(sale)
            hold = shop.hold('hold-step-8')
            w.start_engine()
            shop.at_step(op, 8)
            sale.health(status)
            hold.unlink()
            shop.given_back(sale, op, 'conflict', False, status != 'terminated', dict(reason=reason))
            w.stop_engine()
            sale.health('healthy')
    # A start dies between the two halves of a settlement. The next one writes both.
    sale = shop.sales[0]
    for fault in ('killed', 'marked'):
        op = shop.buy(sale)
        shop.hold('hold-step-8')
        w.start_engine()
        shop.at_step(op, 8)
        shop.kill()
        shop.resume()
        before = snapshot(w, op)
        gate = h.proxy.arm(RELEASE if fault == 'killed' else NULL_GUARD, 'send')
        w.engine = w.start('engine', dict(PROVISIOND_TEST_CONTROL=str(w.control)))
        connection = gate.wait()
        if fault == 'killed':
            shop.kill()
            shop.cut(connection, gate)
            assert snapshot(w, op) == before and before['operation']['status'] == 'running', 'neither write survives alone'
            w.start_engine()
            shop.given_back(sale, op, 'internal', False)
        else:
            # The write finds a marker that was not there when its row was chosen, so it takes no row.
            h.sql(f"UPDATE provisiond.operations SET about_to_order_at=clock_timestamp() WHERE id='{op}'")
            gate.release()
            shop.open(sale, op, 'internal')
        w.stop_engine()
    h.event('step8_guards_observed', orders=[e for e in w.external()['events'] if e['stage'] == 'accepted'])


def failures(w):
    """CNF-361: a failure or a stop that the worker records before step 9 gives the purchase back."""
    shop = Shop(w)
    h, stop = w.h, w.control / 'stop-operation'
    licences = lambda since: [e for e in h.events[since:] if e['event'] == 'send_requested' and ORDER_LICENCE_WRITE in e['query']]
    lists = [('network', {}), ('timeout', {}), ('internal', {}), ('provider', dict(status=503)), ('provider', {})]
    refuse = lambda path, kind, details: w.provider_control(refuse=dict(path=path, error=dict(
        kind=kind, message='fixture', retryable=False, details=dict(details, accepted=False if path == '/offers' else None))))
    w.start_engine()
    for sale in shop.sales:
        for kind, details in lists:
            refuse('/offers', kind, details)
            shop.given_back(sale, shop.buy(sale), kind, False)
        # Once step 9 has begun, the same failure decides nothing.
        for path in ('/keys', '/order'):
            refuse(path, 'timeout', {})
            shop.open(sale, shop.buy(sale), 'timeout', attempted='create_machine')
        w.provider_control(refuse=None)
        # Nor does a marker that reads as absent while the request is out.
        op = shop.buy(sale)
        hold = shop.hold('hold-keys', provider=True)
        eventually(lambda: [e for e in external(w, op) if e['stage'] == 'request_held'])
        h.sql(f"UPDATE provisiond.operations SET about_to_order_at=NULL WHERE id='{op}'")
        assert shop.open(sale, op, 'timeout')['operation']['about_to_order_at'] is None
        hold.unlink()
    w.stop_engine()
    cut_off = dict(reason='cut_off')
    for sale in shop.sales:
        shop.hold('fail-step-9')
        op = shop.buy(sale)
        w.start_engine()
        shop.given_back(sale, op, 'network', True)
        w.stop_engine()
        shop.resume()
        for step in range(1, 10):
            op = shop.buy(sale)
            shop.hold(f'hold-step-{step}')
            engine = w.start_engine()
            shop.at_step(op, step)
            publish_control(stop, op)
            reaped(w, engine)
            shop.resume()
            # The one record landed before the exit.
            assert [e['landed'] for e in events(engine, 'stop_record_finished')] == [True], step
            shop.given_back(sale, op, 'conflict', step == 9, details=cut_off)
        for first in ('in flight', 'refused', 'reply lost'):
            op = shop.buy(sale)
            gate = h.proxy.arm(ORDER_LICENCE_WRITE, 'send')
            engine = w.start_engine()
            connection, reply = shop.attempt(gate, 'commit_reply' if first != 'refused' else None)
            if first != 'in flight':
                # The repeat is at work when the stop arrives, and then it is refused too.
                repeat = h.proxy.arm(ORDER_LICENCE_WRITE, 'send')
                shop.cut(connection, reply or gate)
                connection, reply = repeat.wait(), repeat
            since = len(h.events)
            publish_control(stop, op)
            eventually(lambda: events(engine, 'stop_record_started'))
            if first == 'in flight':
                reply.release()
            else:
                shop.cut(connection, reply)
            reaped(w, engine)
            assert not licences(since), ('OPS-21: step 8 began again after the stop', first)
            shop.given_back(sale, op, 'conflict', first != 'refused', details=cut_off)
        # The account ends between the commit whose reply is lost and the repeat.
        op = shop.buy(sale)
        gate = h.proxy.arm(ORDER_LICENCE_WRITE, 'send')
        w.start_engine()
        connection, reply = shop.attempt(gate, 'commit_reply')
        licence = snapshot(w, op)['operation']['about_to_order_at']
        sale.health('terminated')
        shop.cut(connection, reply)
        shop.given_back(sale, op, 'conflict', True, False, dict(reason='account_terminated'))
        assert snapshot(w, op)['operation']['about_to_order_at'] == licence
        w.stop_engine()
        sale.health('healthy')
    h.event('failures_before_order_observed', creates=[sale.number for sale in shop.sales])


def unmatched(w):
    """CNF-371, OPS-27/33/38, PRV-33: on a channel without a correlator one listed order that has the create's key is
    for a person to judge. The engine does not attach it, before or after the reserve has gone back."""
    from test_cleanup_journey import alarms
    shop = Shop(w)
    sale = shop.sales[1]
    w.provider_control(mode='drop_reply')
    op = shop.buy(sale)
    w.start_engine()
    shop.open(sale, op, 'network')
    w.provider_control(mode='normal')
    provider = w.external()
    ordered = [r for r in provider['resources'].values() if r['correlator'] == op]
    assert len(ordered) == 1 and [k['operation'] for k in provider['keys'].values()] == [op], provider
    listed = lambda: len([e for e in events(w.engine, 'account_pass_complete') if e['provider_account'] == sale.account and e['complete']])
    for released in (False, True):
        if released:
            w.h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '61 seconds' WHERE id='{op}'")
            eventually(lambda: snapshot(w, op)['commitment']['state'] == 'closed')
        w.stop_engine()
        w.start_engine()
        # Two whole listings of the account by this process, and the sweep between them.
        eventually(lambda: listed() >= 2)
        state = snapshot(w, op)
        assert (state['operation']['status'], state['operation']['resolution'], state['machines'], state['ledger']) == ('needs_reconciliation', None, [], []), state
        assert (state['commitment']['state'], state['commitment']['reserved_sats']) == (('closed', 0) if released else ('open', 43)), state
        assert '/get' not in shop.asked(op) and w.h.sql('SELECT count(*) FROM provisiond.machines') == '0'
        # Both the order and the resource are named to the operator.
        summary = eventually(lambda: events(w.engine, 'startup_summary'))[-1]
        assert op in json.dumps(summary['needs_reconciliation']), summary
        assert any(a['details']['external_id'] == ordered[0]['external_id'] for a in alarms(w, 'unrecorded_provider_resource'))
    w.stop_engine()
    assert [e['stage'] for e in external(w, op)].count('accepted') == 1
    w.h.event('unmatched_order_observed', operation=op, resource=ordered[0]['external_id'])


BEFORE_ORDER = dict(w6_kill_before_order=kills, w6_step8_guards=guards, w6_failure_before_order=failures, w6_standard_channel=unmatched)
