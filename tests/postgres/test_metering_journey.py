"""LDG-8/31/37/38/64/72, CNF-198, CNF-236 and CNF-299: the periodic meter against real PostgreSQL.

The offer costs 1.23 an hour, so a one-second tick is worth 0.376 satoshis and some ticks post
nothing. Every expected amount below is an exact fraction, computed here from the stored instants."""
from contextlib import contextmanager
import json
from math import ceil
import subprocess
import unittest

from harness import eventually
from test_cleanup_journey import alarms
from test_lnvps_journey import iteration_only, journey_database
from w6 import deletion, operation_state
from w6_extension import NATIVE, at, buy, check_books, mark, priced, seconds, usage
from workflow import PARAMETERS, Workflow


@contextmanager
def metering_workflow():
    with journey_database() as h:
        w = Workflow(h, default_build=True)
        try:
            with priced(w, unit=3600):
                w.start_engine()
                yield w
        finally:
            try:
                w.close()
            finally:
                assert h.cleanup()


def set_cadence(w, seconds):
    w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{\"meter_seconds\":{seconds}}}'")


def start_and_sweep(w):
    """An account pass writes what it saw under the tenant's lock, about a second after it asked. Both
    accounts end the pass of the engine's start here and have no other, so that the waiters `tenant_lock`
    counts are the postings of the test."""
    w.parameters.write_text(json.dumps(dict(PARAMETERS, account_sweep_seconds=3600)))
    ended = len(w.events('engine', 'account_pass_complete'))
    w.start_engine()
    eventually(lambda: len(w.events('engine', 'account_pass_complete')) == ended + 2)


def rewind(w, op, seconds=0):
    """Past the prepaid unit: the mark is `seconds` ago. Returns the state it leaves."""
    machine = operation_state(w, op)['machine']['id']
    w.h.sql(f"""UPDATE provisiond.meter_totals SET billing_period=to_char(now() AT TIME ZONE 'UTC','YYYY-MM'),
        high_water_mark=clock_timestamp()-interval '{seconds} seconds' WHERE subject_id='{machine}'""")
    return operation_state(w, op)


@contextmanager
def tenant_lock(w, tenant):
    """Hold LDG-35's lock. Its waiters are served in the order they arrive."""
    holder = subprocess.Popen(['psql', '-qXAt', '-h', '127.0.0.1', '-p', str(w.h.ports[0]), '-U', 'administrator',
                               '-d', 'postgres'], stdin=subprocess.PIPE, text=True, env=w.h.env)
    w.h.extra.append(holder)
    locks = "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=1347572814 AND "
    lock = f"BEGIN; SELECT pg_advisory_xact_lock(1347572814,hashtext('{tenant['tenant_id']}'));"
    print(lock, file=holder.stdin, flush=True)
    eventually(lambda: w.h.sql(locks + 'granted') == '1')
    try:
        yield lambda: int(w.h.sql(locks + 'NOT granted'))
    finally:
        holder.communicate('COMMIT;\n', timeout=5)


@iteration_only
class MeteringJourneyTests(unittest.TestCase):
    def check_books(self, before, after, unbilled=0):
        """LDG-31: what the ticks since `before` debited is what the commitment lost."""
        debited = check_books(mark(before), after, unbilled)
        if after['commitments'][0]['state'] == 'open':
            self.assertEqual(after['commitments'][0]['reserved_sats'], before['commitments'][0]['reserved_sats'] - debited)

    def test_ticks_restart_and_exit_charge_each_second_once(self):
        with metering_workflow() as w:
            tenant, op, machine = buy(w, 'ticks')
            self.assertEqual(usage(operation_state(w, op)), [], 'LDG-38: the prepaid unit is not charged again')
            w.stop_engine()
            before = rewind(w, op)
            start_and_sweep(w)
            eventually(lambda: len(usage(operation_state(w, op))) >= 2)
            w.stop_engine()
            self.check_books(before, operation_state(w, op))
            charged = len(usage(operation_state(w, op)))
            self.assertEqual(alarms(w, 'meter_late'), [])

            # CNF-299: after a stop longer than two cadences the first pass is late, once.
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.meter_lateness") == '1')
            start_and_sweep(w)
            eventually(lambda: len(usage(operation_state(w, op))) >= charged + 3)
            (alarm,) = alarms(w, 'meter_late')
            account = operation_state(w, op)['machine']['provider_account']
            self.assertEqual({k: alarm['details'][k] for k in ('provider_account', 'cadence_seconds', 'machines')},
                             dict(provider_account=account, cadence_seconds=1, machines=1))
            self.check_books(before, operation_state(w, op))

            # CNF-294 (OPS-49): while the lock is held a tick is repeated as a whole. At the bound the engine leaves.
            repeats = len(w.events('engine', 'whole_transaction_retry'))
            with tenant_lock(w, tenant):
                held = operation_state(w, op)
                self.assertEqual(w.engine.wait(timeout=10), 1)
                self.assertGreaterEqual(len(w.events('engine', 'whole_transaction_retry')), repeats + 2)
                self.assertIn('Engine stopped', w.engine.error.read_text())
                self.assertEqual([operation_state(w, op)[k] for k in ('meter', 'ledger')], [held[k] for k in ('meter', 'ledger')])
            start_and_sweep(w)
            eventually(lambda: len(usage(operation_state(w, op))) > len(usage(held)))
            self.check_books(before, operation_state(w, op))

            # LDG-38: a tick queued behind the exit on the tenant's lock finds the meter stopped.
            hold = w.h.root / 'provider/hold-delete'
            hold.touch()
            delete = deletion(w, tenant, machine, 'ticks-delete')
            eventually(lambda: any(e['stage'] == 'request_held' and e.get('path') == '/delete'
                                   for e in w.external()['events']))
            set_cadence(w, 3600)
            with tenant_lock(w, tenant) as waiting:
                hold.unlink()
                eventually(lambda: waiting() == 1)
                set_cadence(w, 1)
                eventually(lambda: waiting() == 2)
            w.wait_status(delete, 'succeeded')
            final = operation_state(w, delete)
            self.check_books(before, final)
            self.assertEqual(mark(final), at(final['machine']['meter_stopped_at']))

    def test_two_postings_of_one_subject_open_one_outage(self):
        """CNF-99, STO-37: a tick and the exit's posting both start with no rate and no row of the machine."""
        with metering_workflow() as w:
            tenant, op, machine = buy(w, 'two-postings')
            w.stop_engine()
            set_cadence(w, 3600)
            before = rewind(w, op, 30)
            hold = w.h.root / 'provider/hold-delete'
            hold.touch()
            start_and_sweep(w)
            # The outage comes before the delete's call, which is as far as a tick beside it may charge
            # (D-132), so that each of the two postings reaches into it.
            w.h.sql("UPDATE provisiond.rates SET available=false WHERE currency='USD'")
            started = at(w.h.sql("SELECT to_json(provisiond.rate_outage_start('USD',clock_timestamp()))#>>'{}'"))
            delete = deletion(w, tenant, machine, 'two-postings-delete')
            eventually(lambda: any(e['stage'] == 'request_held' and e.get('path') == '/delete'
                                   for e in w.external()['events']))
            with tenant_lock(w, tenant) as waiting:
                set_cadence(w, 1)
                eventually(lambda: waiting() == 1)
                hold.unlink()
                eventually(lambda: waiting() == 2)
                self.assertEqual(operation_state(w, op)['deficiencies'], [])
            w.wait_status(delete, 'succeeded')
            final = operation_state(w, delete)
            (row,) = final['deficiencies']
            self.assertEqual([at(row[k]) for k in ('absorbed_from', 'absorbed_until')], [started, at(final['machine']['meter_stopped_at'])])
            self.assertEqual(mark(final), at(row['absorbed_until']))
            # Nothing was charged after the outage began, so the books are those of a meter that ended there.
            self.check_books(before, dict(final, meter=[dict(final['meter'][0], high_water_mark=row['absorbed_from'])]))

    def test_one_subject_never_stops_another(self):
        with metering_workflow() as w:
            spent, broken, healthy = [buy(w, key) for key in ('spent', 'broken', 'healthy')]
            w.stop_engine()
            # A minute of use costs 23 satoshis, so ten left reserved cannot cover it.
            w.h.sql(f"UPDATE provisiond.commitments SET reserved_sats=10,version=version+1 WHERE machine_id='{spent[2]}'")
            before = {key: rewind(w, op, ago) for key, (_, op, _), ago in (
                ('spent', spent, 60), ('broken', broken, 10), ('healthy', healthy, 0))}
            w.h.sql(f"UPDATE provisiond.meter_totals SET credit_num=credit_den WHERE subject_id='{broken[2]}'")
            evidence = operation_state(w, broken[1])
            available = w.request('GET', '/v1/balance', tenant=spent[0])['available_sats']
            w.start_engine()
            eventually(lambda: len(usage(operation_state(w, healthy[1]))) >= 2)

            # LDG-31: usage past the commitment is the operator's, and never the tenant's free balance.
            state = operation_state(w, spent[1])
            self.check_books(before['spent'], state)
            self.assertEqual(state['commitments'][0]['reserved_sats'], 0)
            self.assertGreater(sum(d['clamped_sats'] for d in state['deficiencies']), 0)
            self.assertEqual(w.request('GET', '/v1/balance', tenant=spent[0])['available_sats'], available)

            # LDG-72, CNF-236: an out-of-range credit stops that machine's money, and nothing else.
            state = operation_state(w, broken[1])
            self.assertTrue(state['machine']['meter_quarantined'])
            self.assertEqual([state[k] for k in ('meter', 'ledger', 'commitments')],
                             [evidence[k] for k in ('meter', 'ledger', 'commitments')])
            lines = [json.loads(line) for line in w.engine.error.read_text().splitlines() if line.startswith('{')]
            self.assertEqual([e['message'] for e in lines if 'quarantine' in e.get('message', '')],
                             [f'LDG-72 meter quarantine for machine {broken[2]}: rounding credit out of range'])
            delete = deletion(w, broken[0], broken[2], 'broken-delete')
            w.wait_status(delete, 'succeeded')
            self.assertEqual([operation_state(w, delete)[k] for k in ('meter', 'ledger')],
                             [evidence[k] for k in ('meter', 'ledger')])

            # LDG-64, STO-37: with no rate the marks move, nothing is charged and one row stays open.
            def outages(op):
                return [d for d in operation_state(w, op)['deficiencies'] if d['cause'] == 'rate_outage']
            w.h.sql("UPDATE provisiond.rates SET available=false WHERE currency='USD'")
            eventually(lambda: outages(healthy[1]) and outages(spent[1]))
            w.h.sql(f"UPDATE provisiond.machines SET meter_quarantined=true WHERE id='{spent[2]}'")
            billed = operation_state(w, healthy[1])
            for _ in range(2):
                seen = mark(operation_state(w, healthy[1]))
                eventually(lambda: mark(operation_state(w, healthy[1])) > seen)
                w.stop_engine()
                w.start_engine()
            waiting, frozen = operation_state(w, healthy[1]), operation_state(w, spent[1])
            self.assertEqual((usage(waiting), waiting['commitments']), (usage(billed), billed['commitments']))
            (row,) = outages(healthy[1])
            self.assertEqual((row['absorbed_until'], row['absorbed_seconds'], row['native_minor']), (None, 0, 0))
            w.h.sql("UPDATE provisiond.rates SET available=true WHERE currency='USD'")
            eventually(lambda: len(usage(operation_state(w, healthy[1]))) > len(usage(billed)))
            w.stop_engine()
            for op in (healthy[1], spent[1]):
                (row,) = outages(op)
                absorbed = seconds(at(row['absorbed_from']), at(row['absorbed_until']))
                self.assertEqual((row['absorbed_seconds'], row['native_minor']), (ceil(absorbed), ceil(absorbed * NATIVE)))
                self.assertIsNone(row['rate_num'])
                if op == healthy[1]:
                    self.check_books(before['healthy'], operation_state(w, op), unbilled=absorbed)
            state = operation_state(w, spent[1])
            self.assertEqual([state[k] for k in ('meter', 'ledger')], [frozen[k] for k in ('meter', 'ledger')])

    def test_a_quarantined_machine_leaves_without_a_charge(self):
        """CNF-236: two broken meters, each deleted with a rate, in an outage, and in an outage whose
        row a tick had already opened."""
        breaks = dict(credit='credit_num=2,credit_den=1',
                      behind="high_water_mark=(SELECT max(increment_end)-interval '1 second' FROM provisiond.ledger_entries WHERE machine_id=subject_id)")
        with metering_workflow() as w:
            audit = 'SELECT provisiond.audit_machine_meters()'
            cases = {(broken, when): buy(w, f'{broken}-{when}') for when in ('rated', 'unrated', 'opened') for broken in breaks}
            neighbour = buy(w, 'neighbour')
            w.stop_engine()
            for _, op, _ in (*cases.values(), neighbour):
                rewind(w, op, 10)
            w.start_engine()
            eventually(lambda: all(usage(operation_state(w, op)) for _, op, _ in cases.values()))
            seen = mark(operation_state(w, neighbour[1]))
            eventually(lambda: mark(operation_state(w, neighbour[1])) > seen)
            w.stop_engine()
            self.assertEqual(w.h.sql(audit), '0', 'a mark ahead of every entry is sound')

            def quarantine(when):
                for broken, change in breaks.items():
                    machine = cases[broken, when][2]
                    w.h.sql(f"UPDATE provisiond.meter_totals SET {change} WHERE subject_id='{machine}'")
                self.assertEqual(w.h.sql(audit), '2')

            def leave(when):
                for broken in breaks:
                    tenant, op, machine = cases[broken, when]
                    before = operation_state(w, op)
                    self.assertTrue(before['machine']['meter_quarantined'])
                    delete = deletion(w, tenant, machine, f'delete-{broken}-{when}')
                    w.wait_status(delete, 'succeeded')
                    after = operation_state(w, delete)
                    self.assertEqual((after['meter'], after['ledger']), (before['meter'], before['ledger']), (broken, when))
                    self.assertEqual((after['machine']['state'], after['commitments'][0]['state']), ('deleted', 'closed'))
                    self.assertEqual(after['commitments'][0]['version'], before['commitments'][0]['version'] + 1)
                    rows = after['deficiencies']
                    self.assertEqual([d['cause'] for d in rows], ['rate_outage'] if when == 'opened' else [])
                    self.assertEqual([d['absorbed_until'] for d in rows], [after['machine']['meter_stopped_at']] * len(rows))

            quarantine('rated')
            quarantine('unrated')
            w.start_engine()
            leave('rated')
            w.h.sql("UPDATE provisiond.rates SET available=false WHERE currency='USD'")
            leave('unrated')
            eventually(lambda: all(operation_state(w, cases[broken, 'opened'][1])['deficiencies'] for broken in breaks))
            w.stop_engine()
            quarantine('opened')
            w.start_engine()
            seen = mark(operation_state(w, neighbour[1]))
            leave('opened')
            eventually(lambda: mark(operation_state(w, neighbour[1])) > seen)


if __name__ == '__main__':
    unittest.main()
