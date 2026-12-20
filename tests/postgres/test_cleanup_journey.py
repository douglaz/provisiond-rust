"""CNF-387 and CNF-303 (PRV-9, OPS-32, PRV-36, OPS-11; ADR-0056): store-backed temporary-key cleanup
against the loopback provider simulator and real PostgreSQL."""
from contextlib import contextmanager
import json
import unittest
from uuid import uuid4

from harness import eventually
from test_lnvps_journey import iteration_only, journey_database, retire
from w4_regressions import funded
from w6 import operation_state, operator
from workflow import Workflow

ACCOUNT = 'sim-a'


@contextmanager
def cleanup_workflow():
    """One provider account with temporary keys; the other account is not assignable."""
    with journey_database() as h:
        w = Workflow(h, default_build=True, operator=True)
        try:
            for account in ('sim-a', 'sim-b'):
                h.sql(f"""UPDATE provisiond.provider_accounts
                    SET descriptor=jsonb_set(descriptor,'{{temporary_keys}}','true') WHERE account='{account}'""")
            h.sql(f"UPDATE provisiond.provider_accounts SET assignable=(account='{ACCOUNT}')")
            w.restart_api()
            hold_sweep(w, True)
            w.start_engine()
            yield w
        finally:
            w.close()
            assert h.cleanup()


def hold_sweep(w, held):
    """Fixture setup only: hold every account pass incomplete (an enumeration throttle), so no key is
    reported or deleted before the case's own passes."""
    w.provider_control(evidence=dict(operation=None, **({'enumeration': 'rate_limited'} if held else {})))


def settle(w, suffix, mode='normal'):
    """A create settled through the engine. Returns its operation, machine id and external id."""
    w.provider_control(mode=mode)
    t = funded(w, suffix)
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


def passes(w, count=2, *, complete=True):
    """Wait for `count` account passes of ACCOUNT that started after this call."""
    def mine():
        return [e for e in w.events('engine', 'account_pass_complete')
                if e['provider_account'] == ACCOUNT and e['complete'] is complete]
    seen = len(mine())
    eventually(lambda: len(mine()) >= seen + count, seconds=60)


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
            planted = w.provider_control(fixture_key=dict(operation=str(uuid4()), account=ACCOUNT,
                                                          fingerprint='SHA256:planted'))
            self.assertEqual(planted, {'ok': True})
            never_held = next(k for k, v in registrations(w).items() if v['fingerprint'] == 'SHA256:planted')
            w.provider_control(fixture_key=dict(operation=first, account=ACCOUNT, fingerprint='SHA256:copied'))
            copied = next(k for k, v in registrations(w).items() if v['fingerprint'] == 'SHA256:copied')
            w.provider_control(fixture_resource=dict(actual, external_id='CNF387-UNRECORDED', correlator=None,
                                                     state='running'))
            # The third machine is past PRV-36's window, unlisted, and its direct re-read answers absent.
            w.provider_control(remove_resource=third_external)
            before = machine_row(w, third_machine)

            # OPS-32: the pass yields to rate_limited after listing every key, before the third machine.
            hold_sweep(w, False)
            w.provider_control(direct_read_fault='rate_limited')
            w.start_engine()
            eventually(lambda: any(e['stage'] == 'direct_read_refused' for e in w.external()['events']))
            passes(w, complete=True)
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

            # The same fixture through one complete pass.
            w.provider_control(direct_read_fault=None)
            w.start_engine()
            passes(w)
            eventually(lambda: len(alarms(w, 'unowned_provider_key')) >= 2
                       and alarms(w, 'unrecorded_provider_resource'))
            w.stop_engine()
            keys = registrations(w)
            self.assertNotIn(first_key, keys, "the first create's owned settled key is deleted")
            self.assertEqual([e['stage'] for e in deletes(w, first_key)][:1], ['key_deleted'])
            self.assertIn(second_key, keys, "a provisioning machine's key is kept")
            self.assertTrue({never_held, copied} <= set(keys), 'keys with no stored owner are kept')
            self.assertIsNotNone(machine_row(w, third_machine)['meter_stopped_at'],
                                 'the complete pass records the absence the interrupted pass did not')
            self.assertEqual(reports(w), {f'key {never_held}', f'key {copied}', 'machine CNF387-UNRECORDED'})
            self.assertNotIn('CNF387-UNRECORDED', h.sql("SELECT string_agg(external_id,',') FROM provisiond.machines"))
            named = {a['details']['registration']: a['details'] for a in alarms(w, 'unowned_provider_key')}
            self.assertEqual(named[never_held]['provider_account'], ACCOUNT)
            self.assertEqual(named[copied]['tag'], first)
            (machine_alarm,) = alarms(w, 'unrecorded_provider_resource')
            self.assertEqual((machine_alarm['details']['provider_account'], machine_alarm['details']['external_id']),
                             (ACCOUNT, 'CNF387-UNRECORDED'))
            self.assertNotIn(f'key {second_key}', reports(w), 'a bound live key is kept without a report')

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
            w.provider_control(key_fault='drop_delete_reply')
            hold_sweep(w, False)
            w.start_engine()
            eventually(lambda: any(e['stage'] == 'key_delete_reply_dropped' for e in w.external()['events']))
            passes(w)
            w.stop_engine()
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
            # Robot names a key only by its fingerprint: nothing binds it, even with the row
            # retained and the machine running.
            robot, _, _ = settle(w, 'cnf303-robot', mode='fingerprint_keys')
            (robot_key,) = registrations(w, robot)
            self.assertEqual(recorded_keys(w, robot), [])
            # A row retention removes binds nothing, whatever its machine reads.
            retained, _, _ = settle(w, 'cnf303-retained')
            (retained_key,) = registrations(w, retained)
            retire(w, retained)
            # A lost registration reply: the provider registered and tagged the key; no order.
            w.provider_control(mode='drop_key_reply')
            t = funded(w, 'cnf303-lost-reply')
            lost = w.request('POST', '/v1/machines', w.create_body(t), t, 'cnf303-lost-reply', status=202)['id']
            w.wait_status(lost, 'needs_reconciliation')
            w.provider_control(mode='normal')
            (lost_key,) = registrations(w, lost)
            self.assertEqual(recorded_keys(w, lost), [])
            self.assertFalse(any(e['stage'] == 'accepted' and e.get('command') == lost
                                 for e in w.external()['events']))
            hold_sweep(w, False)
            passes(w)
            self.assertIn(lost_key, registrations(w), 'a needs_reconciliation create keeps its key')
            operator(w, f'/v1/operations/{lost}/actions/resolve',
                     dict(resolution='abandoned', operator_ref='cnf303-lost-reply'), 'cnf303-lost-resolve')
            w.wait_status(lost, 'failed')
            passes(w)
            eventually(lambda: {f'key {robot_key}', f'key {retained_key}', f'key {lost_key}'} <= reports(w))
            w.stop_engine()
            self.assertTrue({robot_key, retained_key, lost_key} <= set(registrations(w)))
            for key in (robot_key, retained_key, lost_key):
                self.assertEqual(deletes(w, key), [], key)
            h.event('cnf303_unbound_keys', robot=robot_key, retained=retained_key, lost_reply=lost_key)


if __name__ == '__main__':
    unittest.main()
