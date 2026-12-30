"""CNF-387 and CNF-303 (PRV-9, OPS-32, PRV-36, OPS-11; ADR-0056): store-backed temporary-key cleanup
against the loopback provider simulator and real PostgreSQL."""
from contextlib import contextmanager
import json
import unittest
from uuid import uuid4

from harness import eventually
from test_lnvps_journey import age_deleted_machine, iteration_only, journey_database, retire
from w4_regressions import funded
from w6 import deletion, mutation_request_count, operation_state, operator
from workflow import Workflow

ACCOUNT = 'sim-a'


@contextmanager
def cleanup_workflow(key_identity='registration'):
    """One provider account with temporary keys; the other account is not assignable."""
    with journey_database() as h:
        w = Workflow(h, default_build=True, operator=True)
        try:
            for account in ('sim-a', 'sim-b'):
                h.sql(f"""UPDATE provisiond.provider_accounts
                    SET descriptor=descriptor||'{{"temporary_keys":true,"key_identity":"{key_identity}"}}'
                    WHERE account='{account}'""")
            h.sql(f"UPDATE provisiond.provider_accounts SET assignable=(account='{ACCOUNT}')")
            w.restart_api()
            w.start_engine()
            w.converged(ACCOUNT)
            hold_sweep(w, True)
            yield w
        finally:
            try:
                w.close()
            finally:
                assert h.cleanup()


def hold_sweep(w, held):
    """Fixture setup only: hold every account pass incomplete (an enumeration throttle), so no key is
    reported or deleted before the case's own passes."""
    w.provider_control(evidence=dict(operation=None, **({'enumeration': 'rate_limited'} if held else {})))


def settle(w, suffix, mode='normal', *, tenant=None):
    """A create settled through the engine. Returns its operation, machine id and external id."""
    w.provider_control(mode=mode)
    t = funded(w, suffix) if tenant is None else tenant
    assert t['account'] == ACCOUNT
    op = w.request('POST', '/v1/machines', w.create_body(t), t, suffix, status=202)['id']
    w.wait_status(op, 'succeeded')
    w.provider_control(mode='normal')
    state = operation_state(w, op)
    return op, state['machine']['id'], state['machine']['external_id']


def registrations(w, op=None):
    """The simulator's registrations by identifier (or fingerprint, where it gives none)."""
    keys = w.external()['keys']
    return {k: v for k, v in keys.items() if op is None or v['operation'] == op}


def recorded_keys(w, op):
    return json.loads(w.h.sql(f"SELECT COALESCE(request_summary->'temporary_key_ids','[]')::text "
                              f"FROM provisiond.operations WHERE id='{op}'"))


def reports(w):
    rows = w.h.sql("SELECT resource_kind||' '||resource_id FROM provisiond.cleanup_reports "
                   f"WHERE provider_account='{ACCOUNT}'")
    return set(rows.splitlines()) if rows else set()


def alarms(w, name):
    lines = []
    for p in w.children:
        if getattr(p, 'name', None) == 'engine':
            lines += [json.loads(line) for line in p.error.read_text().splitlines() if line.startswith('{')]
    return [e for e in lines if e.get('event') == 'alarm' and e.get('name') == name]


def passes(w, count=1, *, complete=True):
    """Wait for `count` new pass completion events for this account."""
    def mine():
        return [e for e in w.events('engine', 'account_pass_complete')
                if e['provider_account'] == ACCOUNT and (complete is None or e['complete'] is complete)]
    seen = len(mine())
    eventually(lambda: len(mine()) >= seen + count, seconds=60)


def past_window(w, op):
    """PRV-36: a start begins its first pass at once, so the window must already be behind it."""
    eventually(lambda: w.h.sql(f"""SELECT clock_timestamp()>COALESCE(mutation_wait_ended_at,updated_at)
        +interval '2 seconds' FROM provisiond.operations WHERE id='{op}'""") == 't')


def deletes(w, key_id):
    """Every delete request the simulator journalled for one registration."""
    return [e for e in w.external()['events']
            if e['stage'] in ('key_deleted', 'key_delete_absent') and e.get('key_id') == key_id]


def machine_row(w, machine):
    return json.loads(w.h.sql(f"""SELECT jsonb_build_object('state',state,'state_observed_at',state_observed_at,
        'meter_stopped_at',meter_stopped_at)::text FROM provisiond.machines WHERE id='{machine}'"""))


@iteration_only
class CleanupJourneyTests(unittest.TestCase):
    def test_cnf387_complete_pass_deletes_owned_keys_and_reports_the_rest(self):
        with cleanup_workflow() as w:
            h = w.h
            # The first create's machine reads running; the second's is kept provisioning.
            first, _, _ = settle(w, 'cnf387-first')
            second, second_machine, second_external = settle(w, 'cnf387-second')
            (first_key,), (second_key,) = registrations(w, first), registrations(w, second)
            # CNF-386/PRV-9: the committed row records the identifier the provider gave that registration.
            self.assertEqual(recorded_keys(w, first), [first_key])
            self.assertEqual(recorded_keys(w, second), [second_key])
            actual = next(e['value'] for e in w.external()['events']
                          if e['stage'] == 'resource_created' and e['resource'] == second_external)
            w.provider_control(fixture_resource=dict(actual, state='provisioning'))
            third, third_machine, third_external = settle(w, 'cnf387-third')
            (third_key,) = registrations(w, third)
            w.stop_engine()
            # Planted: a never-held operation id, a copied tag of the first create, an unrecorded machine.
            fingerprint = registrations(w)[first_key]['fingerprint']
            w.provider_control(fixture_key=dict(operation=str(uuid4()), account=ACCOUNT,
                                                fingerprint='SHA256:planted'))
            never_held = next(k for k, v in registrations(w).items() if v['fingerprint'] == 'SHA256:planted')
            w.provider_control(fixture_key=dict(operation=first, account=ACCOUNT, fingerprint='SHA256:copied'))
            copied = next(k for k, v in registrations(w).items() if v['fingerprint'] == 'SHA256:copied')
            w.provider_control(fixture_resource=dict(actual, external_id='CNF387-UNRECORDED', correlator=None,
                                                     state='running'))
            # The third machine is past PRV-36's window, unlisted, and its direct re-read answers absent.
            w.provider_control(remove_resource=third_external)
            before = machine_row(w, third_machine)
            past_window(w, third)

            # OPS-32: the pass yields to rate_limited after listing every key, before the third machine.
            hold_sweep(w, False)
            w.provider_control(direct_read_fault='rate_limited')
            w.start_engine()
            eventually(lambda: any(e['stage'] == 'direct_read_refused' for e in w.external()['events']))
            passes(w, complete=False)
            w.stop_engine()
            keys = registrations(w)
            self.assertTrue({first_key, second_key, third_key, never_held, copied} <= set(keys),
                            'an interrupted pass deletes nothing')
            self.assertEqual(deletes(w, first_key) + deletes(w, third_key), [])
            self.assertEqual(machine_row(w, third_machine), before, 'an interrupted pass records no absence')
            self.assertEqual(reports(w), set(), 'an interrupted pass reports nothing')
            self.assertEqual(machine_row(w, second_machine)['state'], 'provisioning')
            self.assertTrue(any(e['stage'] == 'keys_listed' and {first_key, never_held, copied} <= set(e['keys'])
                                for e in w.external()['events']), 'the yielding pass listed every key')

            # The same fixture through one complete pass. Every later pass is throttled at its key
            # listing, so it can record no absence and write no report.
            w.provider_control(direct_read_fault=None,
                               key_lists_remaining=dict(account=ACCOUNT, count=1))
            checkpoint = len(w.events('engine', 'account_pass_complete'))
            w.start_engine()
            eventually(lambda: any(e['provider_account'] == ACCOUNT and e['complete']
                                   for e in w.events('engine', 'account_pass_complete')[checkpoint:]))
            eventually(lambda: len(alarms(w, 'unowned_provider_key')) >= 2
                       and alarms(w, 'unrecorded_provider_resource'))
            w.stop_engine()
            w.provider_control(key_lists_remaining=None)
            keys = registrations(w)
            self.assertNotIn(first_key, keys, "the first create's owned settled key is deleted")
            self.assertEqual([e['stage'] for e in deletes(w, first_key)][:1], ['key_deleted'])
            self.assertIn(second_key, keys, "a provisioning machine's key is kept")
            self.assertTrue({never_held, copied} <= set(keys), 'keys with no stored owner are kept')
            self.assertIsNotNone(machine_row(w, third_machine)['meter_stopped_at'],
                                 'the complete pass records the absence the interrupted pass did not')
            self.assertEqual(reports(w), {f'key {never_held}', f'key {copied}', 'machine CNF387-UNRECORDED'})
            self.assertIn('CNF387-UNRECORDED', w.external()['resources'])
            self.assertNotIn('CNF387-UNRECORDED', h.sql("SELECT string_agg(external_id,',') FROM provisiond.machines"))
            unowned = alarms(w, 'unowned_provider_key')
            self.assertEqual(len(unowned), 2, 'one alarm per unbound key')
            named = {a['details']['registration']: a['details'] for a in unowned}
            self.assertEqual(named[never_held]['provider_account'], ACCOUNT)
            self.assertEqual(named[copied]['tag'], first)
            (machine_alarm,) = alarms(w, 'unrecorded_provider_resource')
            self.assertEqual((machine_alarm['details']['provider_account'], machine_alarm['details']['external_id']),
                             (ACCOUNT, 'CNF387-UNRECORDED'))

            # Re-registering the first create's public key under its tag gives a new registration.
            w.provider_control(fixture_key=dict(operation=first, account=ACCOUNT, fingerprint=fingerprint))
            again = next(k for k, v in registrations(w, first).items() if v['fingerprint'] == fingerprint)
            self.assertNotEqual(again, first_key)
            w.start_engine()
            passes(w)
            w.stop_engine()
            self.assertIn(again, registrations(w))
            self.assertIn(f'key {again}', reports(w), 'the recorded identifier names the removed registration')

            # Once a later observation clears provisioning, the bound key goes.
            w.provider_control(fixture_resource=dict(actual, state='running'))
            w.start_engine()
            eventually(lambda: second_key not in registrations(w), seconds=60)
            w.stop_engine()
            h.event('cnf387_complete_pass', first=first, second=second, third=third, reports=sorted(reports(w)))

    def test_cnf387_lost_delete_reply_and_stale_listing(self):
        with cleanup_workflow() as w:
            op, _, _ = settle(w, 'cnf387-lost')
            (key,) = registrations(w, op)
            entry = dict(registrations(w)[key])
            w.stop_engine()
            requests_before = mutation_request_count(w, '/keys/delete')
            w.provider_control(key_fault='drop_delete_reply')
            hold_sweep(w, False)
            w.start_engine()
            eventually(lambda: any(e['stage'] == 'key_delete_reply_dropped' for e in w.external()['events']))
            passes(w)
            w.stop_engine()
            self.assertEqual(mutation_request_count(w, '/keys/delete') - requests_before, 1,
                             'CNF-32: count every key delete received through the complete pass')
            self.assertEqual([e['stage'] for e in deletes(w, key)], ['key_deleted'],
                             'a later complete pass sends no further delete')
            self.assertNotIn(key, registrations(w))
            self.assertNotIn(f'key {key}', reports(w))

            # OPS-11: a stale listing of the absent registration, answered already gone.
            def outcomes():
                return [e['outcome'] for e in w.events('engine', 'temporary_key_delete') if e['key_id'] == key]
            lost_reply = outcomes()
            self.assertEqual(lost_reply, ['network'], 'the dropped reply is the one delete sent')
            w.provider_control(key_fault=None, stale_keys=[entry])
            w.start_engine()
            eventually(lambda: any(e['stage'] == 'key_delete_absent' for e in deletes(w, key)))
            passes(w)
            w.stop_engine()
            stale = outcomes()[len(lost_reply):]
            self.assertTrue(stale and set(stale) == {'gone'}, stale)
            self.assertNotIn(f'key {key}', reports(w), 'an already-gone delete is a success')
            w.provider_control(stale_keys=[])

    def test_cnf303_unbound_registrations_are_kept_and_reported(self):
        with cleanup_workflow() as w:
            h = w.h
            refused, _, _ = settle(w, 'cnf303-unowned-ack', mode='unowned_key_reply')
            (refused_key,) = registrations(w, refused)
            self.assertEqual(recorded_keys(w, refused), [], 'a negative acknowledgement binds nothing')
            # D-176: an acknowledged key becomes unbound only after its gone machine ages out.
            tenant = funded(w, 'cnf303-retained')
            retained, machine, _ = settle(w, 'cnf303-retained', tenant=tenant)
            (retained_key,) = registrations(w, retained)
            gone = deletion(w, tenant, machine, 'cnf303-retained-delete')
            w.wait_status(gone, 'succeeded')
            age_deleted_machine(w, machine)
            retire(w, retained)
            # A lost registration reply: the provider registered and tagged the key; no order.
            w.provider_control(mode='drop_key_reply')
            t = funded(w, 'cnf303-lost-reply')
            lost = w.request('POST', '/v1/machines', w.create_body(t), t, 'cnf303-lost-reply', status=202)['id']
            w.wait_status(lost, 'needs_reconciliation')
            w.provider_control(mode='normal')
            registered = registrations(w, lost)
            self.assertEqual(recorded_keys(w, lost), [])
            w.engine.kill()
            self.assertEqual(w.engine.wait(timeout=5), -9)
            w.start_engine()
            hold_sweep(w, False)
            passes(w)
            self.assertEqual(w.status(lost), 'needs_reconciliation')
            requests = [e['path'] for e in w.external()['events']
                        if e['stage'] == 'request_received' and e.get('command') == lost]
            self.assertEqual(requests.count('/keys'), 1, 'restart sends no duplicate registration')
            self.assertNotIn('/order', requests, 'restart sends no order after the lost key reply')
            self.assertEqual(registrations(w, lost), registered, 'restart keeps the unbound registration')
            (lost_key,) = registered
            operator(w, f'/v1/operations/{lost}/actions/resolve',
                     dict(resolution='abandoned', operator_ref='cnf303-lost-reply'), 'cnf303-lost-resolve')
            w.wait_status(lost, 'failed')
            passes(w)
            eventually(lambda: {f'key {refused_key}', f'key {retained_key}', f'key {lost_key}'} <= reports(w))
            w.stop_engine()
            self.assertTrue({refused_key, retained_key, lost_key} <= set(registrations(w)))
            for key in (refused_key, retained_key, lost_key):
                self.assertEqual(deletes(w, key), [], key)
            h.event('cnf303_unbound_keys', unacknowledged=refused_key, retained=retained_key, lost_reply=lost_key)

    def test_cnf303_local_order_failure_after_key_binding(self):
        # OPS-11/PRV-5: a registered key supplies no evidence of order acceptance. The order was held back
        # here, and its `internal` failure after step 9 began stays open (ADR-0065).
        with cleanup_workflow() as w:
            tenant = funded(w, 'local-order')
            rejected = w.h.proxy.reject_credential_admission('/order')
            op = w.request('POST', '/v1/machines', w.create_body(tenant), tenant,
                           'local-order', status=202)['id']
            eventually(lambda: w.status(op) not in ('queued', 'running'))
            self.assertTrue(rejected.is_set())
            (key,) = registrations(w, op)
            self.assertEqual(recorded_keys(w, op), [key])
            self.assertFalse(any(e.get('path') == '/order' and e.get('command') == op
                                 for e in w.external()['events']))
            self.assertEqual(w.status(op), 'needs_reconciliation')

    def test_accepted_order_survives_unsent_verification(self):
        # OPS-11/PRV-5: refusal to send a verification read preserves known order acceptance.
        with cleanup_workflow() as w:
            tenant = funded(w, 'accepted-order')
            reply = w.h.root / 'provider' / 'hold-after-create'
            reply.touch()
            try:
                op = w.request('POST', '/v1/machines', w.create_body(tenant), tenant,
                               'accepted-order', status=202)['id']
                def order_events():
                    return [e for e in w.external()['events'] if e.get('command') == op]

                eventually(lambda: any(e['stage'] == 'resource_created' for e in order_events()))
                w.h.sql(f"UPDATE provisiond.provider_account_status SET status='credentials_rejected' "
                        f"WHERE provider_account='{ACCOUNT}'")
            finally:
                reply.unlink()
            eventually(lambda: w.status(op) not in ('queued', 'running'))
            state = operation_state(w, op)
            self.assertFalse(any(e.get('path') == '/search' for e in order_events()))
            self.assertTrue(state['operation']['error']['details']['accepted'])
            self.assertEqual(state['operation']['status'], 'needs_reconciliation')
            self.assertEqual([c['state'] for c in state['commitments']], ['open'])

    def test_cnf303_kill_before_key_binding(self):
        # PRV-9/OPS-15: the provider registered the key, but the store has no binding at the kill.
        with cleanup_workflow() as w:
            tenant = funded(w, 'cnf303-kill-before-binding')
            gate = w.h.proxy.arm("'{temporary_key_ids}'", 'send')
            try:
                op = w.request('POST', '/v1/machines', w.create_body(tenant), tenant,
                               'cnf303-kill-before-binding', status=202)['id']
                connection = gate.wait()
                (key,) = registrations(w, op)
                self.assertEqual(recorded_keys(w, op), [])
                self.assertEqual(w.status(op), 'running')
                w.engine.kill()
                self.assertEqual(w.engine.wait(timeout=5), -9)
                w.h.proxy.close_connection(connection, 'key_binding_not_sent')
            finally:
                gate.release()
            hold_sweep(w, False)
            w.start_engine()
            passes(w)
            status = eventually(lambda: found if (found := w.status(op)) in
                                ('needs_reconciliation', 'succeeded', 'failed') else None)
            self.assertEqual(status, 'needs_reconciliation', 'the interrupted create is never replayed')
            requests = [e['path'] for e in w.external()['events']
                        if e['stage'] == 'request_received' and e.get('command') == op]
            self.assertEqual(requests.count('/keys'), 1)
            self.assertNotIn('/order', requests)
            self.assertEqual(list(registrations(w, op)), [key])
            self.assertEqual(deletes(w, key), [])

    def test_cnf303_fingerprint_provider_never_binds(self):
        with cleanup_workflow(key_identity='fingerprint') as w:
            op, _, _ = settle(w, 'cnf303-fingerprint', mode='fingerprint_keys')
            (fingerprint,) = registrations(w, op)
            self.assertEqual(recorded_keys(w, op), [])
            # PRV-9: even a legacy row that records this fingerprint cannot authorize deletion.
            w.h.sql(f"""UPDATE provisiond.operations SET request_summary=jsonb_set(
                request_summary,'{{temporary_key_ids}}',jsonb_build_array('{fingerprint}'::text))
                WHERE id='{op}'""")
            hold_sweep(w, False)
            passes(w)
            self.assertIn(fingerprint, registrations(w))
            self.assertIn(f'key {fingerprint}', reports(w))
            self.assertEqual(deletes(w, fingerprint), [])

    def test_ops32_key_listing_failures_preserve_machine_reconciliation(self):
        # OPS-32/LDG-74: a key endpoint failure does not prolong billing for a gone machine.
        with cleanup_workflow() as w:
            _, present, external = settle(w, 'key-list-present')
            actual = w.external()['resources'][external]
            w.provider_control(fixture_resource=dict(actual, external_id='KEY-LIST-UNRECORDED'))
            w.h.sql(f"""INSERT INTO provisiond.cleanup_reports(provider_account,resource_kind,resource_id)
                VALUES ('{ACCOUNT}','key','prior-key')""")

            faults = (('provider', 'stopped'), ('incomplete', 'running'),
                      ('malformed', 'stopped'), ('malformed_entry', 'running'))
            # OPS-15: a failed key listing ends no startup wait, so every create settles first.
            settled = {fault: settle(w, f'key-list-{fault}') for fault, _ in faults}
            for fault, state in faults:
                with self.subTest(fault=fault):
                    op, machine, external = settled[fault]
                    (key,) = registrations(w, op)
                    past_window(w, op)
                    w.stop_engine()
                    w.provider_control(remove_resource=external, key_list_fault=fault,
                                       fixture_resource=dict(actual, state=state))
                    before = machine_row(w, machine)
                    hold_sweep(w, False)
                    checkpoint = len(w.external()['events'])
                    w.start_engine()
                    passes(w, complete=None)
                    requests = w.external()['events'][checkpoint:]
                    self.assertTrue(any(e['stage'] == 'keys_listed' for e in requests))
                    observed = machine_row(w, machine)
                    self.assertEqual(observed['state'], 'deleted', 'key listing failure cannot suppress absence')
                    self.assertNotEqual(observed['state_observed_at'], before['state_observed_at'])
                    self.assertIsNotNone(observed['meter_stopped_at'])
                    self.assertEqual(machine_row(w, present)['state'], state)
                    self.assertEqual(reports(w), {'key prior-key', 'machine KEY-LIST-UNRECORDED'})
                    self.assertIn(key, registrations(w))
                    self.assertEqual(deletes(w, key), [])

    def test_ops32_key_listing_throttle_stops_before_direct_reads(self):
        with cleanup_workflow() as w:
            op, machine, external = settle(w, 'key-list-incomplete')
            other, other_machine, other_external = settle(w, 'direct-read-interrupted')
            (key,) = registrations(w, op)
            w.provider_control(remove_resource=external)
            before = machine_row(w, machine)
            w.stop_engine()
            w.provider_control(key_list_fault='rate_limited')
            hold_sweep(w, False)
            checkpoint = len(w.external()['events'])
            w.start_engine()
            passes(w, complete=False)
            requests = w.external()['events'][checkpoint:]
            self.assertTrue(any(e['stage'] == 'key_list_refused' for e in requests))
            self.assertFalse(any(e['stage'] == 'read_only' and e.get('path') == '/get'
                                 for e in requests))
            self.assertEqual(machine_row(w, machine), before)
            self.assertEqual(reports(w), set())
            self.assertIn(key, registrations(w))
            self.assertEqual(deletes(w, key), [])
            # A later direct-read throttle also discards an absence already confirmed on this pass.
            w.stop_engine()
            w.provider_control(remove_resource=other_external)
            other_before = machine_row(w, other_machine)
            past_window(w, other)
            w.provider_control(key_list_fault=None, direct_read_fault=1)
            hold_sweep(w, False)
            checkpoint = len(w.external()['events'])
            w.start_engine()
            passes(w, complete=None)
            direct = [e['stage'] for e in w.external()['events'][checkpoint:]
                      if e.get('path') == '/get' and e['stage'] in ('read_only', 'direct_read_refused')]
            self.assertEqual(direct[:3], ['read_only', 'read_only', 'direct_read_refused'])
            self.assertEqual(machine_row(w, machine), before)
            self.assertEqual(machine_row(w, other_machine), other_before)
            w.provider_control(direct_read_fault=None)
            passes(w)
            self.assertIsNotNone(machine_row(w, machine)['meter_stopped_at'])
            self.assertIsNotNone(machine_row(w, other_machine)['meter_stopped_at'])
            self.assertNotIn(key, registrations(w))


if __name__ == '__main__':
    unittest.main()
