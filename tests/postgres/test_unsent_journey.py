"""OPS-11, PRV-5, ADR-0065 (CNF-31b, CNF-322, CNF-323): a mutating request that never left settles `failed`,
and the same failure after one sent byte stays open. Real PostgreSQL, with the loopback providers."""
import unittest

from harness import eventually
from test_cleanup_journey import (alarms, cleanup_workflow, hold_sweep, mutation_request_count, passes,
                                  recorded_keys, registrations)
from test_lnvps_journey import iteration_only, lnvps_database, submit_order
from w4_regressions import funded
from w5 import snapshot
from w6 import deletion, operation_state, operator
from w7 import seed_cleanup

KINDS = ('network', 'timeout')
UNSENT = dict(accepted=False, never_sent=True)
# DOM-17: each kind that a driver can report. `authentication` also stops the account, so it comes last
# (as the mutation's own answer: `w6_e2_*`). The second group can hide an effect (OPS-11).
AUTHENTICATION = ('authentication', dict(status=401))
CERTAIN = [('invalid_request', {}), ('not_found', dict(status=404)), ('conflict', dict(reason='state', status=409)),
           ('unsupported', {}), ('rate_limited', dict(status=429)), ('integrity', {}), ('provider', dict(status=400))]
UNCERTAIN = [('network', {}), ('timeout', {}), ('internal', {}), ('provider', {}), ('provider', dict(status=503))]


def running(w):
    tenant = funded(w, 'unsent')
    created = w.request('POST', '/v1/machines', w.create_body(tenant), tenant, 'unsent-create', status=202)['id']
    w.wait_status(created, 'succeeded')
    return tenant, operation_state(w, created)['machine']['id']


def close_after(w, path, kind):
    w.provider_control(close_after=dict(path=path, kind=kind))


def open_gate(w):
    (w.h.root / 'provider/closed').unlink()
    eventually(w.external)


def cut(w, path):
    w.provider_control(cut_request=path)


def cuts(w, path):
    return [e['received'] for e in w.external()['events'] if e['stage'] == 'request_cut' and e['path'] == path]


@iteration_only
class UnsentJourneyTests(unittest.TestCase):
    def settled(self, w, tenant, op, kind, attempted=None, **facts):
        """The settled failure on both views: certain and retryable, or open with its attempt named."""
        w.case = self.id().rsplit('.', 1)[-1]
        eventually(lambda: w.status(op) not in ('queued', 'running'))
        details = dict(dict(accepted=None, attempted=attempted) if attempted else UNSENT, **facts)
        view = w.operation_reads(tenant, op, kind, retryable=not attempted)
        self.assertEqual((view['status'], view['error']['details']),
                         ('needs_reconciliation' if attempted else 'failed', details))

    def released(self, w, op):
        """LDG-32: the whole reserve is released, and neither the setup fee nor a first unit is debited."""
        state = snapshot(w, op)
        self.assertEqual((state['commitment']['state'], state['ledger'], state['machines'], state['exclusions']),
                         ('closed', [], [], []))

    def test_never_left_deletion(self):
        with cleanup_workflow() as w:
            tenant, machine = running(w)
            for kind in KINDS:
                close_after(w, '/control', kind)
                op = deletion(w, tenant, machine, 'refused-' + kind)
                self.settled(w, tenant, op, kind)
                open_gate(w)
                self.assertEqual(mutation_request_count(w, '/delete'), 0)
                state = operation_state(w, op)
                self.assertEqual((state['machine']['state'], state['episodes']), ('running', []))
                self.assertEqual({c['state'] for c in state['commitments']}, {'open'})
            hold = w.h.root / 'provider/hold-reconciliation'
            hold.touch()
            cut(w, '/delete')
            op = deletion(w, tenant, machine, 'cut-deletion')
            self.settled(w, tenant, op, 'network', 'delete_machine')
            self.assertEqual((cuts(w, '/delete'), mutation_request_count(w, '/delete')), ([1], 0))
            hold.unlink()
            # The reads show the machine, so this attempt ends. A new request is a new operation.
            w.wait_status(op, 'failed', 30)
            self.assertEqual(mutation_request_count(w, '/delete'), 0)
            w.wait_status(deletion(w, tenant, machine, 'asked-again'), 'succeeded')
            self.assertEqual(mutation_request_count(w, '/delete'), 1)

    def answered(self, w, path, submit, cases, accepted, held, advice=False, shown=None):
        """Each error that the provider answers on `path`, for an operation of its own, sends no second request."""
        deletion = submit == self.delete
        for kind, details in cases:
            with self.subTest(path=path, deletion=deletion, accepted=accepted, kind=kind, **details):
                w.provider_control(refuse=dict(path=path, error=dict(
                    kind=kind, message='fixture', retryable=False, details=dict(details, accepted=None if accepted else accepted))))
                tenant, op = submit(w, f'{path[1:]}-{accepted}-{kind}-{details.get("status")}')
                w.case = self.id().rsplit('.', 1)[-1]
                eventually(lambda: w.status(op) not in ('queued', 'running'))
                view = w.operation_reads(tenant, op, shown or kind, retryable=advice)
                error = view['error']
                self.assertEqual((view['status'], error['details']['accepted'], 'never_sent' in error['details']),
                                 ('needs_reconciliation' if held else 'failed', accepted, False))
                # PRV-11: the warning is about the order whose wait ended.
                self.assertEqual('may still be pending' in error['message'],
                                 bool(accepted) and not deletion and kind == 'timeout')
                mine = lambda stage: [e['path'] for e in w.external()['events'] if e['stage'] == stage and e['command'] == op]
                if accepted and deletion:
                    # CNF-323: a create's worker met the refused read. After a deletion only a later pass reads.
                    seen = len(mine('request_refused'))
                    eventually(lambda: len(mine('request_refused')) > seen, 30)
                    self.assertEqual(w.status(op), 'needs_reconciliation')
                w.provider_control(refuse=None)
                if held and deletion:
                    w.wait_status(op, 'failed', 30)
                elif not held and not deletion:
                    self.released(w, op)
                sent = [path for path in mine('request_received') if path in ('/order', '/delete')]
                self.assertEqual(len(sent), path != '/offers')

    def create(self, w, key):
        tenant = funded(w, key)
        return tenant, w.request('POST', '/v1/machines', w.create_body(tenant), tenant, key, status=202)['id']

    def delete(self, w, key):
        return self.tenant, deletion(w, self.tenant, self.machine, key)

    def test_every_error_kind_of_a_create(self):
        with cleanup_workflow() as w:
            # OPS-11: before step 9 every failed create is certain, and a passing cause may be asked again.
            self.answered(w, '/offers', self.create, CERTAIN, False, False)
            self.answered(w, '/offers', self.create, UNCERTAIN, False, False, advice=True)
            self.answered(w, '/order', self.create, CERTAIN, False, False)
            self.answered(w, '/order', self.create, UNCERTAIN, False, True)
            self.answered(w, '/order', self.create, UNCERTAIN, None, True)
            self.answered(w, '/search', self.create, CERTAIN + UNCERTAIN, True, True)
            self.answered(w, '/get', self.create, CERTAIN + UNCERTAIN, True, True)
            # The reads that settle these creates would meet the next refusal, and end the account before it is asked for.
            accepted = "SELECT count(*) FROM provisiond.operations WHERE status='needs_reconciliation' AND error->'details'->>'accepted'='true'"
            eventually(lambda: w.h.sql(accepted) == '0', 30)
            self.answered(w, '/get', self.create, [AUTHENTICATION], True, True)

    def test_every_error_kind_of_a_deletion(self):
        with cleanup_workflow() as w:
            self.tenant, self.machine = running(w)
            # An error of the engine's own before the write-started marker is certain too.
            table = 'ALTER TABLE provisiond.operations '
            w.h.sql(table + 'ADD CONSTRAINT no_marker CHECK (write_started_at IS NULL) NOT VALID')
            w.case = self.id().rsplit('.', 1)[-1]
            _, op = self.delete(w, 'no-marker')
            w.wait_status(op, 'failed')
            self.assertEqual(w.operation_reads(self.tenant, op, 'internal', retryable=True)['status'], 'failed')
            w.h.sql(table + 'DROP CONSTRAINT no_marker')
            self.answered(w, '/delete', self.delete, CERTAIN, False, False)
            self.answered(w, '/delete', self.delete, UNCERTAIN, False, True)
            self.answered(w, '/delete', self.delete, UNCERTAIN, None, True)
            w.provider_control(mode='acceptance_not_applied')
            self.answered(w, '/get', self.delete, CERTAIN + UNCERTAIN, True, True, shown='provider')
            kind, details = AUTHENTICATION
            w.provider_control(refuse=dict(path='/get', error=dict(
                kind=kind, message='fixture', retryable=False, details=dict(details, accepted=False))))
            _, op = self.delete(w, 'rejected-read')
            eventually(lambda: w.h.sql("SELECT status FROM provisiond.provider_account_status WHERE provider_account='sim-a'")
                       == 'credentials_rejected', 30)
            self.assertEqual((w.status(op), mutation_request_count(w, '/order')), ('needs_reconciliation', 1))

    def test_never_left_system_cancellation(self):
        with cleanup_workflow() as w:
            tenant, machine = running(w)
            # OPS-41: only a suspended tenant's cancellation goes on although its balance is enough.
            w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant['tenant_id']}'")
            w.stop_engine()

            def raised(op, state):
                (alarm,) = eventually(lambda: [a for a in alarms(w, 'cancellation_unfinished')
                                               if a['details']['operation'] == op])
                self.assertEqual((alarm['details']['episode'], alarm['details']['state']), (episode, state))
                self.assertEqual([e['state'] for e in operation_state(w, op)['episodes']],
                                 [state])

            def retry(key):
                return operator(w, f'/v1/episodes/{episode}/actions/retry', dict(reason='fixture retry'),
                                key)['current_operation_id']

            refused, episode = seed_cleanup(w, tenant, machine, 'refused-cancellation')
            close_after(w, '/control', 'network')
            w.start_engine()
            w.wait_status(refused, 'failed')
            error = operation_state(w, refused)['operation']['error']
            self.assertEqual((error['kind'], error['retryable'], error['details']), ('network', True, UNSENT))
            raised(refused, 'stalled')
            open_gate(w)
            # OPS-12: the episode waits for the operator, over a restart too.
            w.stop_engine()
            w.start_engine()
            passes(w, complete=None)
            self.assertEqual(mutation_request_count(w, '/delete'), 0)
            hold = w.h.root / 'provider/hold-reconciliation'
            hold.touch()
            cut(w, '/delete')
            unknown = retry('after-refusal')
            w.wait_status(unknown, 'needs_reconciliation')
            raised(unknown, 'uncertain')
            self.assertEqual(cuts(w, '/delete'), [1])
            hold.unlink()
            w.wait_status(unknown, 'failed', 30)
            w.wait_status(retry('after-cut'), 'succeeded')
            self.assertEqual(mutation_request_count(w, '/delete'), 1)

    def test_never_left_create(self):
        with cleanup_workflow() as w:
            # `sim-a` registers a key for each order and `sim-b` has none. Both hold a resource offer.
            w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor
                ||jsonb_build_object('offer_is_resource',true,'temporary_keys',account='sim-a')""")
            w.stop_engine()
            w.restart_api()
            tenants = {}
            for account in ('sim-a', 'sim-b'):
                w.h.sql(f"UPDATE provisiond.provider_accounts SET assignable=(account='{account}')")
                tenants[account] = funded(w, 'unsent-' + account)
                self.assertEqual(tenants[account]['account'], account)
            hold_sweep(w, False)
            w.start_engine()
            for account in tenants:
                w.converged(account)
            hold_sweep(w, True)

            def submit(account, key):
                tenant = tenants[account]
                return w.request('POST', '/v1/machines', w.create_body(tenant), tenant, key, status=202)['id']

            failed, keys = [], []
            for account, after in (('sim-a', '/keys'), ('sim-a', '/offers'), ('sim-b', '/offers')):
                for kind in KINDS:
                    with self.subTest(account=account, after=after, kind=kind):
                        close_after(w, after, kind)
                        op = submit(account, f'refused-{account}-{after[1:]}-{kind}')
                        self.settled(w, tenants[account], op, kind)
                        self.released(w, op)
                        open_gate(w)
                        failed.append(op)
                        registered = list(registrations(w, op))
                        self.assertEqual(len(registered), after == '/keys')
                        self.assertEqual(recorded_keys(w, op), registered)
                        keys += registered
            self.assertEqual(mutation_request_count(w, '/order'), 0)
            open_orders = []
            for account in tenants:
                cut(w, '/order')
                op = submit(account, 'cut-' + account)
                self.settled(w, tenants[account], op, 'network', 'create_machine')
                state = snapshot(w, op)
                self.assertEqual((state['commitment']['state'], len(state['exclusions'])), ('open', 1))
                open_orders.append(op)
            self.assertEqual(cuts(w, '/order'), [1, 1])
            kept = list(registrations(w, open_orders[0]))
            # Nothing is asked for again by itself, over a restart too. PRV-9: a complete pass removes the
            # keys of the settled creates and keeps the key of the open one.
            w.stop_engine()
            hold_sweep(w, False)
            w.start_engine()
            eventually(lambda: set(registrations(w)) == set(kept), 60)
            self.assertEqual((len(keys), len(kept), mutation_request_count(w, '/order')), (2, 1, 0))
            self.assertEqual([w.status(op) for op in failed], ['failed'] * 6)
            self.assertEqual(w.h.sql("SELECT count(*) FROM provisiond.operations"), '8')

    def test_never_left_pay_first_create(self):
        order = ('POST', '/api/v1/vm')
        for kind in (*KINDS, 'cut'):
            with self.subTest(kind=kind), lnvps_database() as (journey, upstream):
                w = journey.workflow
                if kind == 'cut':
                    upstream.drop_reply = (*order, 'before')
                else:
                    upstream.after_key_upload = lambda: upstream.server.close_gate(kind)
                op = submit_order(journey, 'unsent-' + kind)
                if kind == 'cut':
                    self.settled(w, journey.tenant, op, 'network', 'create_machine', status=None)
                    self.assertEqual(snapshot(w, op)['commitment']['state'], 'open')
                    self.assertEqual(upstream.received[order], 1)
                else:
                    self.settled(w, journey.tenant, op, kind, status=None)
                    self.released(w, op)
                    self.assertEqual(list(upstream.keys), [1])
                    upstream.server.open_gate()
                    # PRV-9: the uploaded key goes with the next complete pass, and no order follows.
                    eventually(lambda: upstream.deleted_keys == [1], 60)
                    self.assertEqual(upstream.received[order], 0)
                self.assertIsNone(journey.payable_invoice(op))
                self.assertFalse(any(path.endswith('/renew') for _, path in upstream.received))
