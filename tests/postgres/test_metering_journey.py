"""LDG-8/31/37/38/64/72, CNF-198, CNF-236 and CNF-299: the periodic meter against real PostgreSQL.

The offer costs 1.23 an hour, so a one-second tick is worth 0.376 satoshis and some ticks post
nothing. Every expected amount below is an exact fraction, computed here from the stored instants."""
from contextlib import contextmanager
from datetime import datetime
from fractions import Fraction
import json
from math import ceil
import re
import subprocess
import unittest

from harness import eventually
from test_cleanup_journey import alarms
from test_lnvps_journey import iteration_only, journey_database
from w4_regressions import funded
from w6 import deletion, operation_state
from workflow import Workflow

NATIVE = Fraction(123, 3600)  # minor units a second
RATE = NATIVE * 10 * Fraction(11, 10)  # satoshis a second, at 10 a minor unit and 10% margin


@contextmanager
def metering_workflow(cadence=1):
    with journey_database() as h:
        w = Workflow(h, default_build=True)
        try:
            w.stop_api()
            w.offer = dict(w.offer, recurring_price='1.23', setup_fee='0')
            w.provider_control(offers={a: [w.offer] for a in ('sim-a', 'sim-b')}, mode='normal')
            h.sql(f"UPDATE provisiond.offer_listings SET offers='{json.dumps([w.offer])}'")
            set_cadence(w, cadence)
            # The rate held long before any mark this test moves back.
            h.sql("UPDATE provisiond.fixture_rate_history SET accepted_at=clock_timestamp()-interval '1 day'")
            w.launch_api()
            w.start_engine()
            yield w
        finally:
            w.close()
            assert h.cleanup()


def set_cadence(w, seconds):
    w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{\"meter_seconds\":{seconds}}}'")


def buy(w, key, sats=5000, runway=7200):
    tenant = funded(w, key, sats)
    body = dict(w.create_body(tenant), runway_seconds=runway, max_commitment_sats=1_000_000)
    op = w.request('POST', '/v1/machines', body, tenant, 'buy-' + key, status=202)['id']
    w.wait_status(op, 'succeeded')
    return tenant, op, operation_state(w, op)['machine']['id']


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


def at(text):
    return datetime.fromisoformat(text)


def seconds(start, end):
    elapsed = end - start
    return elapsed.days * 86400 + elapsed.seconds + Fraction(elapsed.microseconds, 1_000_000)


def usage(state):
    return [e for e in state['ledger'] if e['kind'] == 'usage_debit']


def mark(state):
    return max(at(m['high_water_mark']) for m in state['meter'])


@iteration_only
class MeteringJourneyTests(unittest.TestCase):
    def check_books(self, before, after, unbilled=0):
        """What the ticks posted since `before` is what one increment over the same span posts."""
        start, entries = mark(before), usage(after)
        clamps = [d for d in after['deficiencies'] if d['cause'] == 'clamp_overflow']
        ends = [at(e['increment_end']) for e in entries]
        self.assertEqual(ends, sorted(set(ends)))
        self.assertEqual(len({e['idempotency_key'] for e in entries}), len(entries))
        debited = -sum(e['amount_sats'] for e in entries)
        self.assertEqual(debited + sum(d['clamped_sats'] for d in clamps),
                         ceil((seconds(start, mark(after)) - unbilled) * RATE))
        # LDG-31: the commitment falls by exactly what the customer paid, until it is released.
        if after['commitments'][0]['state'] == 'open':
            self.assertEqual(after['commitments'][0]['reserved_sats'],
                             before['commitments'][0]['reserved_sats'] - debited)
        # LDG-75: the provider cost is recorded once, up to the last posted increment.
        last = max(ends + [at(re.split(r'\d{4}-\d\d:', d['idempotency_key'], maxsplit=1)[1]) for d in clamps])
        native = sum(r['native_minor'] for r in entries + clamps)
        self.assertEqual(native, ceil((seconds(start, last) - unbilled) * NATIVE))
        return entries

    def test_ticks_restart_and_exit_charge_each_second_once(self):
        with metering_workflow() as w:
            tenant, op, machine = buy(w, 'ticks')
            self.assertEqual(usage(operation_state(w, op)), [], 'LDG-38: the prepaid unit is not charged again')
            w.stop_engine()
            before = rewind(w, op)
            w.start_engine()
            eventually(lambda: len(usage(operation_state(w, op))) >= 2)
            w.stop_engine()
            entries = self.check_books(before, operation_state(w, op))
            self.assertEqual(alarms(w, 'meter_late'), [])

            # CNF-299: after a stop longer than two cadences the first pass is late, once.
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.meter_lateness") == '1')
            w.start_engine()
            eventually(lambda: len(usage(operation_state(w, op))) >= len(entries) + 3)
            (alarm,) = alarms(w, 'meter_late')
            account = operation_state(w, op)['machine']['provider_account']
            self.assertEqual({k: alarm['details'][k] for k in ('provider_account', 'cadence_seconds', 'machines')},
                             dict(provider_account=account, cadence_seconds=1, machines=1))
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


if __name__ == '__main__':
    unittest.main()
