"""LDG-58/59/60/61/64/65, STO-37/49, OPS-41, PRV-13e: the rate window, outages, and dates that follow
the rate. The offer costs 0.72 an hour without a margin, so at a price of `p` satoshis a minor unit a
second costs `p`/50 satoshis."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import ceil
from pathlib import Path
import re
from threading import Thread
import time
from uuid import uuid4

from harness import eventually
from w4_regressions import funded
from w4_pools import transmitted, within
from w5 import events, external, publish_control
from w6_extension import at, cancellations, priced, seconds
from workflow import PARAMETERS, RATES, trace_events

FILL = re.search(r'UPDATE provisiond\.operator_deficiencies.*?;', Path('migrations/0025-outage-ends.sql').read_text(), re.S)[0]
SOURCES = ['simulator-a', 'simulator-b', 'simulator-c']
HONEST = [('11:40', '11:40'), ('11:50', '11:50'), ('12:00', '12:00')]
DAY = 86400


def honest(bound, price=10):
    return [(*times, bound, price) for times in HONEST]


# CNF-99's timed cases. Each has a currency of its own. A stage is the clock, the observations accepted
# since the last one as (observed, accepted, bound in minutes, verdict), and the machines whose meters
# post then. `rates` is the price in force from each instant, written from the checklist: the outage
# rows and the charge that every posting must leave follow from it. `marks` are the first marks.
TIMED = dict(
    # A bound or window that is loaded changes no stamp; the row of 12:50 is the first with the new bound.
    settings=dict(marks=dict(A='12:00', B='12:00', C='12:35'), rates=[('12:00', 10), ('12:20', None), ('12:50', 10)], stages=[
        ('12:25', honest(20), 'A'), ('12:35', [], 'AB'), ('12:45', [], 'C'), ('13:00', [('12:50', '12:50', 60, 10)], 'ABC')]),
    settings_alone=dict(marks=dict(B='12:00'), rates=[('12:00', 10), ('12:20', None), ('12:50', 10)], stages=[
        ('12:35', honest(20), 'B'), ('13:00', [('12:50', '12:50', 60, 10)], 'B')]),
    larger_window=dict(marks=dict(A='12:00', B='12:30'), rates=[('12:00', 10), ('12:20', None), ('13:05', 20)], stages=[
        ('12:25', honest(20), 'A'), ('13:00', [('12:50', '12:50', 20, None)], 'AB'), ('13:10', [('13:05', '13:05', 20, 20)], 'AB')]),
    thin_again=dict(marks=dict(A='12:00'), rates=[('12:00', 10), ('12:20', None), ('13:08', 20)], stages=[
        ('13:00', [*honest(20), ('12:50', '12:50', 20, None)], 'A'), ('13:06', [('13:05', '13:05', 20, None)], 'A'),
        ('13:12', [('13:08', '13:08', 20, 20)], 'A')]),
    stamped_bounds=dict(marks=dict(A='12:00'), rates=[('12:00', 10), ('13:00', None), ('13:20', 10), ('13:40', None)], stages=[
        ('12:30', [*honest(20)[:2], ('12:00', '12:00', 60, 10)], 'A'), ('13:10', [], 'A'), ('13:50', [('13:20', '13:20', 20, 10)], 'A')]),
    # The pass at 12:10 found the window thin. The newest row expires at 13:10 and moves no start.
    thin_start=dict(marks=dict(A='12:00', B='12:05', C='12:05'), rates=[('12:00', 10), ('12:10', None)], stages=[
        ('12:15', [*honest(60), ('12:10', '12:10', 60, None)], 'A'), ('13:20', [], 'AB')]),
    late_older_row=dict(marks=dict(A='12:00'), rates=[('12:00', 10), ('12:05', 20), ('13:00', None)], stages=[
        ('13:10', [*honest(60), ('11:55', '12:05', 5, 20)], 'A')]),
    accepted_late=dict(marks=dict(A='11:40', B='11:40'), rates=[('11:40', 10), ('11:50', None), ('11:55', 10)], stages=[
        ('11:52', [('10:50', '10:50', 60, 10)], 'A'), ('12:00', [('11:45', '11:55', 60, 10)], 'AB')]),
    accepted_late_alone=dict(marks=dict(B='11:40'), rates=[('11:40', 10), ('11:50', None), ('11:55', 10)], stages=[
        ('12:00', [('10:50', '10:50', 60, 10), ('11:45', '11:55', 60, 10)], 'B')]),
    thin_accepted_late=dict(marks=dict(A='11:40'), rates=[('11:40', 10), ('11:55', None)], stages=[
        ('12:00', [('10:50', '10:50', 120, 10), ('11:45', '11:55', 60, None)], 'A')]),
    tied_acceptance=dict(marks=dict(A='11:40'), rates=[('11:40', 10), ('11:55', 20)], stages=[
        ('12:00', [('10:50', '10:50', 120, 10), ('11:45', '11:55', 60, 10), ('11:50', '11:55', 60, 20)], 'A')]),
    crossing=dict(marks=dict(A='12:00', B='12:00', C='12:00'), rates=[('12:00', 10), ('12:30', None)], stages=[
        ('12:40', [(t, t, 30, 10) for t in ('10:00', '11:00', '12:00')], 'A'), ('13:01', [], 'A'), ('14:01', [], 'A'),
        ('15:10', [('15:00', '15:00', 30, None)], 'AB')]),
    crossing_alone=dict(marks=dict(B='12:00'), rates=[('12:00', 10), ('12:30', None)], stages=[
        ('15:10', [*((t, t, 30, 10) for t in ('10:00', '11:00', '12:00')), ('15:00', '15:00', 30, None)], 'B')]),
    accepted_inside=dict(marks=dict(A='12:10'), rates=[('12:10', 10), ('12:20', 20)], stages=[
        ('12:30', [('11:30', '11:30', 120, 10), ('12:00', '12:20', 120, 20)], 'A')]),
    # CNF-184: no row of the currency is left. Each outage starts where the machine was last charged
    # through, and neither a posting nor a thin observation moves it. The quarantined D posts nothing.
    no_history=dict(marks=dict(A='10:00', B='10:30', C='11:00', D='09:00'), rates=[('00:00', None)], stages=[
        ('12:00', [], 'ABC'), ('13:00', [], 'ABC'), ('13:10', [('13:05', '13:05', 60, None)], 'ABC')]),
    # The first of the five prices left the window before 12:15, and nothing changed until that pass.
    aged_out=dict(marks=dict(A='12:00'), rates=[('12:00', 104), ('12:15', 106)], stages=[
        ('12:30', [('11:50', '11:50', 240, 104), ('12:15', '12:15', 240, 106)], 'A')]),
)


# CNF-99: a window of honest observations, the price one more pass accepts, and the rate it must give.
# The poisoned prints leave the rate between the honest prices, and half of a window sets it.
PRINTS = dict(PTA=([106, 100, 104, 102], 1, 102), PTB=([106, 100, 104, 102], 1000, 104),
              PTC=([100, 104], Fraction(203, 2), Fraction(203, 2)), PTD=([104, 1, 100], 1, 1))


def minutes(clock):
    hour, minute = clock.split(':')
    return timedelta(hours=int(hour), minutes=int(minute))


def now():
    return datetime.now(timezone.utc)


def parameters(rates=None, **changes):
    return dict(PARAMETERS, **changes, rates=dict(RATES, **(rates or {})))


def configure(w, rates=None, **changes):
    """OVR-19: the engine reads these at its next start. The accounts bill in a stated currency (PRV-13b)."""
    stated = parameters(rates, **changes)
    w.parameters.write_text(json.dumps(stated))
    w.h.sql(f"""UPDATE provisiond.provider_accounts SET descriptor=descriptor
        ||jsonb_build_object('currency','{next(iter(stated['rates']['currencies']))}')""")


def quote(w, sources=SOURCES, dated={}, **prices):
    """What each of these simulated sources answers from now on. A currency not named gets silence. Each
    quote is of the moment it is read, unless `dated` gives its source's time."""
    (w.control / 'rates').mkdir(exist_ok=True)
    for source in sources:
        stated = {'observed_at': dated[source] and dated[source].isoformat()} if source in dated else {}
        answer = {c: dict(zip(('rate_num', 'rate_den'), Fraction(p).as_integer_ratio()), **stated) for c, p in prices.items()}
        publish_control(w.control / 'rates' / f'{source}.json', json.dumps(answer))


@contextmanager
def fifth(w):
    """The offer of this module's title."""
    usual = "UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"margin_bps\":%d,\"max_rate_outage_seconds\":%d}'"
    w.h.sql(usual % (0, 10 * DAY))
    with priced(w, price='0.72'):
        yield
    w.h.sql(usual % (1000, 600))


def machines(w, tenant, count):
    """`count` running machines of one tenant, each with twenty thousand satoshis reserved."""
    ops = [w.request('POST', '/v1/machines', dict(w.create_body(tenant), runway_seconds=7200, max_commitment_sats=1_000_000),
                     tenant, f'rates-{uuid4()}', status=202)['id'] for _ in range(count)]
    for op in ops:
        w.wait_status(op, 'succeeded', 60)
    w.h.sql(f"UPDATE provisiond.commitments SET reserved_sats=20000,version=version+1 WHERE tenant_id='{tenant['tenant_id']}' AND state='open'")
    return [w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{op}'") for op in ops]


def charged(w, machine, through, mark=None):
    """LDG-64: the last charge was for the time through this instant, and the mark stands there or at `mark`."""
    w.h.sql(f"""SET session_replication_role=replica;
        UPDATE provisiond.ledger_entries SET increment_end='{through.isoformat()}' WHERE machine_id='{machine}' AND kind='usage_debit';
        UPDATE provisiond.meter_totals SET high_water_mark='{(mark or through).isoformat()}' WHERE subject_id='{machine}'""")


def outages(w, machine):
    return [(at(d['absorbed_from']), d['absorbed_until'] and at(d['absorbed_until']), d['absorbed_seconds'])
            for d in json.loads(w.h.sql(f"""SELECT COALESCE(jsonb_agg(to_jsonb(d) ORDER BY absorbed_from),'[]')
                FROM provisiond.operator_deficiencies d WHERE subject_id='{machine}' AND cause='rate_outage'"""))]


def ends(w, machine):
    """STO-37: when the outage of each row ended, oldest row first."""
    return [end and at(end) for end in json.loads(w.h.sql(f"""SELECT COALESCE(jsonb_agg(outage_ended_at ORDER BY absorbed_from),'[]')
        FROM provisiond.operator_deficiencies WHERE subject_id='{machine}' AND cause='rate_outage'"""))]


class Timed:
    """One of the histories above. `zero` is the instant its clock shows 00:00."""

    def __init__(self, w, name, currency, ids):
        self.w, self.name, self.currency, self.order = w, name, currency, 0
        self.stages, self.rates = TIMED[name]['stages'], [(minutes(t), p) for t, p in TIMED[name]['rates']]
        self.first = {m: minutes(t) for m, t in TIMED[name]['marks'].items()}
        self.ids, self.marks, self.zero = dict(zip(self.first, ids)), dict(self.first), now()
        self.unknown = self.rates[0][1] is None
        if self.unknown:
            w.h.sql(f"UPDATE provisiond.machines SET meter_quarantined=true WHERE id='{self.ids['D']}'")
        # What the meter charged before it was held, and the credit that leaves, are not the history's.
        self.before = {m: (self.debited(m), Fraction(w.h.sql(f"SELECT credit_num||'/'||credit_den FROM provisiond.meter_totals WHERE subject_id='{m}' ORDER BY billing_period DESC LIMIT 1"))) for m in ids}

    def debited(self, machine):
        return -int(self.w.h.sql(f"SELECT COALESCE(sum(amount_sats),0) FROM provisiond.ledger_entries WHERE machine_id='{machine}' AND kind='usage_debit'"))

    def move(self, clock, rows=()):
        """The clock now shows `clock`: every stored instant of this history moves with it."""
        zero = now() - minutes(clock)
        moved = f"interval '{(zero - self.zero).total_seconds():.6f} seconds'"
        self.zero = zero
        self.w.h.sql(f"""UPDATE provisiond.rate_observations SET observed_at=observed_at+{moved},accepted_at=accepted_at+{moved} WHERE currency='{self.currency}';
            UPDATE provisiond.operator_deficiencies SET absorbed_from=absorbed_from+{moved},absorbed_until=absorbed_until+{moved},outage_ended_at=outage_ended_at+{moved}
                WHERE cause='rate_outage' AND currency='{self.currency}'""")
        for name in self.first if self.unknown else ():
            charged(self.w, self.ids[name], zero + self.first[name])
        for observed, accepted, bound, verdict in rows:
            self.order += 1
            self.w.h.sql(f"""INSERT INTO provisiond.rate_observations(currency,acceptance_order,observed_at,accepted_at,staleness_bound_seconds,
                rate_num,rate_den,source,haircut_bps,minor_scale,rounding_version,window_rate_num,window_rate_den) VALUES('{self.currency}',{self.order},
                '{(zero + minutes(observed)).isoformat()}','{(zero + minutes(accepted)).isoformat()}',{bound * 60},{verdict or 10},1,'stamped',0,2,'ceil-v1',
                {verdict or 'NULL'},{1 if verdict else 'NULL'})""")

    def set_marks(self, posting):
        """Only the machines in `posting` have an increment due; the others' marks wait in the future."""
        for name, machine in self.ids.items():
            mark = self.zero + self.marks[name] if name in posting or self.unknown and name == 'D' else now() + timedelta(days=1)
            self.w.h.sql(f"""DELETE FROM provisiond.meter_totals t WHERE subject_id='{machine}' AND billing_period<
                    (SELECT max(billing_period) FROM provisiond.meter_totals WHERE subject_id='{machine}');
                UPDATE provisiond.meter_totals SET billing_period='{mark:%Y-%m}',high_water_mark='{mark.isoformat()}' WHERE subject_id='{machine}'""")

    def posted(self, posting, since):
        return all(since < at(self.stored(self.ids[name])) < since + timedelta(hours=1) for name in posting)

    def stored(self, machine):
        return self.w.h.sql(f"SELECT to_json(max(high_water_mark))#>>'{{}}' FROM provisiond.meter_totals WHERE subject_id='{machine}'")

    def check(self, posting):
        for name in posting:
            machine = self.ids[name]
            self.marks[name] = at(self.stored(machine)) - self.zero
            spans = [(max(start, self.first[name]), end, price) for (start, price), end in
                     zip(self.rates, [t for t, _ in self.rates[1:]] + [None]) if end is None or end > self.first[name]]
            spans = [span for span in spans if span[0] < self.marks[name]]
            # STO-37, LDG-64: one row for each outage, open until a rate returns.
            wanted = []
            for start, end, price in spans:
                if price is None:
                    closed = end if end and end <= self.marks[name] else None
                    wanted.append((self.zero + start, closed and self.zero + closed, ceil(seconds(start, closed)) if closed else 0))
            assert outages(self.w, machine) == wanted, (self.name, name, outages(self.w, machine), wanted)
            assert ends(self.w, machine) == [end for _, end, _ in wanted], (self.name, name, ends(self.w, machine), wanted)
            # LDG-38: each second is charged at the rate in force then, and none of an outage is.
            cost = sum(seconds(start, min(end or self.marks[name], self.marks[name])) * price / 50 for start, end, price in spans if price)
            paid, credit = self.before[machine]
            debited, cost = self.debited(machine) - paid, cost - credit
            crossed = (self.zero + self.first[name]).month != (self.zero + self.marks[name]).month
            assert ceil(cost) <= debited <= ceil(cost) + len(self.stages) * crossed, (self.name, name, debited, float(cost))


def instants(w, history):
    """Where the stamps' answer can change, from the first instant a meter still needs."""
    edge = (history.zero + min(history.marks.values())).isoformat()
    return json.loads(w.h.sql(f"""SELECT jsonb_agg(t ORDER BY t) FROM (SELECT '{edge}'::timestamptz AS t UNION
        SELECT t FROM provisiond.rate_observations,unnest(ARRAY[accepted_at,observed_at+staleness_bound_seconds*interval '1 second']) t
        WHERE currency='{history.currency}' AND t BETWEEN '{edge}' AND clock_timestamp()) b"""))


def replayed(w, wanted):
    return {currency: json.loads(w.h.sql(f"""SELECT jsonb_agg(jsonb_build_array(t,r.value,r.available,provisiond.rate_outage_start('{currency}',t)) ORDER BY t)
        FROM unnest('{{{','.join(times)}}}'::timestamptz[]) t,LATERAL provisiond.rate_at('{currency}',t) r""")) for currency, times in wanted.items()}


# A day of passes, one a minute. A page of machines asks both of it once a machine, two hours after its end and
# in one statement of half a second. The bound is on the pages read, since the time also depends on the computer.
DAY_OF_PASSES = """INSERT INTO provisiond.rate_observations(currency,acceptance_order,observed_at,accepted_at,staleness_bound_seconds,rate_num,rate_den,source,
        haircut_bps,minor_scale,rounding_version,window_rate_num,window_rate_den) SELECT 'DAY',i,t,t,300,10,1,'stamped',0,2,'ceil-v1',10,1
        FROM generate_series(1,1440) i,LATERAL (SELECT clock_timestamp()-interval '2 hours'-(1440-i)*interval '1 minute' AS t) p"""
ANSWERS = """SELECT t-provisiond.rate_outage_start('DAY',t),provisiond.recovery_rate_present('DAY',t-interval '3 hours',t)::int
    FROM (SELECT max(accepted_at)+interval '2 hours' AS t FROM provisiond.rate_observations WHERE currency='DAY') asked"""


def ended(w, tenant, ids, currency, maximum, post):
    """CNF-184, LDG-64, STO-37: an outage that a real pass ended never gives the start of the next one, for a
    machine that ran on, E, or for one that an exit had stopped, F. It yields where the pass runs."""
    h, (e, f) = w.h, ids
    h.sql(f"UPDATE provisiond.machines SET native_terms=jsonb_set(native_terms,'{{offer,currency}}','\"{currency}\"') WHERE id IN ('{e}','{f}')")
    ten = now() - timedelta(hours=1)
    stopped = ten + timedelta(minutes=59)

    def reported(state, until):
        """F is in this state at the provider first, and then in the store, so that no account pass puts it back."""
        resource = w.external()['resources'][h.sql(f"SELECT external_id FROM provisiond.machines WHERE id='{f}'")]
        w.provider_control(fixture_resource=dict(resource, state=state))
        h.sql(f"UPDATE provisiond.machines SET state='{state}',effective_cancellation_date={until},state_observed_at=clock_timestamp() WHERE id='{f}'")

    h.sql(f"""INSERT INTO provisiond.rate_observations(currency,acceptance_order,observed_at,accepted_at,staleness_bound_seconds,rate_num,rate_den,source,
            haircut_bps,minor_scale,rounding_version,window_rate_num,window_rate_den)
            SELECT '{currency}',1,t,t,300,10,1,'stamped',0,2,'ceil-v1',10,1 FROM (SELECT '{ten.isoformat()}'::timestamptz-interval '300 seconds' AS t) o""")
    reported('cancellation_scheduled', f"'{stopped.isoformat()}'")
    for machine in ids:
        charged(w, machine, ten)
    post(e, f)
    left = (ten, stopped, 59 * 60)
    assert (outages(w, e), outages(w, f), ends(w, e) + ends(w, f)) == ([(ten, None, 0)], [left], [None, None])
    # Nothing is charged after the return, so only the record of it says that the outage ended.
    h.sql(f"UPDATE provisiond.machines SET meter_quarantined=true WHERE id='{e}'")
    yield
    returned = at(json.loads(h.sql(f"""SELECT to_json(min(accepted_at)) FROM provisiond.rate_observations
        WHERE currency='{currency}' AND acceptance_order>1 AND window_rate_num IS NOT NULL""")))
    closed = (ten, returned, ceil(seconds(ten, returned)))
    assert (outages(w, e), outages(w, f), ends(w, e) + ends(w, f)) == ([closed], [left], [returned] * 2), ('an exit closed its row once', outages(w, e), outages(w, f), ends(w, e), ends(w, f), returned)
    # The upgrade reads the same end from the stored history.
    every = f"SELECT jsonb_agg(jsonb_build_array(id,outage_ended_at) ORDER BY id) FROM provisiond.operator_deficiencies WHERE currency='{currency}'"
    recorded = h.sql(every)
    h.sql('UPDATE provisiond.operator_deficiencies SET outage_ended_at=NULL;' + FILL)
    assert h.sql(every) == recorded, 'STO-37: the migration and the accepting write disagree'
    # An hour goes by. F was reported running ten minutes after the return, and the history is lost.
    reported('running', 'NULL')
    h.sql(f"""UPDATE provisiond.operator_deficiencies SET absorbed_from=absorbed_from-interval '1 hour',absorbed_until=absorbed_until-interval '1 hour',
            outage_ended_at=outage_ended_at-interval '1 hour' WHERE subject_id IN ('{e}','{f}');
        UPDATE provisiond.machines SET meter_quarantined=false WHERE id='{e}';
        DELETE FROM provisiond.rate_observations WHERE currency='{currency}'""")
    first, starts = ten - timedelta(hours=1), {e: returned - timedelta(hours=1), f: returned - timedelta(minutes=50)}
    # E's mark is where the last posting before the return left it.
    charged(w, e, first, first + timedelta(minutes=30))
    charged(w, f, first, starts[f])

    def deadlines(starts):
        for machine, start in starts.items():
            shown = at(w.request('GET', f'/v1/machines/{machine}', tenant=tenant)['rate_outage_deadline'])
            assert shown == (start + timedelta(seconds=maximum)).replace(microsecond=0), (machine, shown, starts)

    deadlines(starts)
    post(e, f)
    for machine, start in starts.items():
        assert (outages(w, machine)[1:], ends(w, machine)[1:]) == ([(start, None, 0)], [None]), outages(w, machine)
    deadlines(starts)
    # An upgrade can record the end on an open row. That row then closes, and another holds the next start.
    h.sql(f"UPDATE provisiond.operator_deficiencies SET outage_ended_at=absorbed_from+interval '1 second' WHERE subject_id='{f}' AND absorbed_until IS NULL")
    mark = at(json.loads(h.sql(f"SELECT to_json(max(high_water_mark)) FROM provisiond.meter_totals WHERE subject_id='{f}'")))
    deadlines({e: starts[e], f: mark})
    post(e, f)
    assert outages(w, f)[1:] == [(starts[f], mark, ceil(seconds(starts[f], mark))), (mark, None, 0)], outages(w, f)
    deadlines({e: starts[e], f: mark})
    # A store restored to a time before the return: the row counts as the present outage's.
    h.sql(f"UPDATE provisiond.operator_deficiencies SET outage_ended_at=NULL WHERE subject_id='{e}'")
    deadlines({e: first})


def replay(w):
    """CNF-99, CNF-184: the timed cases, by the engine's own meter over stamped rows, then a real pass."""
    from test_cleanup_journey import alarms
    h, hold = w.h, w.control / 'hold-meter'

    def held():
        seen = len(events(w.engine, 'test_held'))
        hold.touch()
        eventually(lambda: len(events(w.engine, 'test_held')) > seen)

    def post(*machines):
        """The meter runs until it has posted for these. A machine that has stopped is not due again."""
        since = now().isoformat()
        hold.unlink()
        eventually(lambda: h.sql(f"SELECT count(*) FROM provisiond.meter_schedule WHERE machine_id::text=ANY('{{{','.join(machines)}}}') AND mark<='{since}'") == '0', 60)
        held()

    with fifth(w):
        w.start_engine()
        tenant = funded(w, 'timed', 1_000_000)
        ids = machines(w, tenant, sum(len(case['marks']) for case in TIMED.values()) + 2)
        held()
        histories, taken = [], iter(ids)
        for number, (name, case) in enumerate(TIMED.items()):
            mine = [next(taken) for _ in case['marks']]
            currency = 'TT' + chr(ord('A') + number)
            h.sql(f"UPDATE provisiond.machines SET native_terms=jsonb_set(native_terms,'{{offer,currency}}','\"{currency}\"') WHERE id IN ({','.join(repr(m) for m in mine)})")
            histories.append(Timed(w, name, currency, mine))
        named = {history.name: history for history in histories}

        def deadlines(history, maximum):
            """WIR-11: the deadline of each machine, whether or not the meter opened a row for it."""
            for name, machine in history.ids.items():
                shown = w.request('GET', f'/v1/machines/{machine}', tenant=tenant)['rate_outage_deadline']
                start = history.first[name] if history.unknown else next((t for t, price in reversed(history.rates) if price is None), None)
                wanted = start and (history.zero + start + timedelta(seconds=maximum)).replace(microsecond=0)
                assert (shown and at(shown)) == wanted, (history.name, shown, wanted)

        for stage in range(max(len(history.stages) for history in histories)):
            active = [(history, *history.stages[stage]) for history in histories if stage < len(history.stages)]
            for history in histories:
                history.set_marks('')
            for history, clock, rows, posting in active:
                history.move(clock, rows)
                history.set_marks(posting)
                if history.unknown:
                    deadlines(history, 10 * DAY)
            since = now()
            hold.unlink()
            eventually(lambda: all(history.posted(posting, since) for history, _, _, posting in active), 60)
            held()
            for history, _, _, posting in active:
                history.check(posting)
                if history.unknown:
                    deadlines(history, 10 * DAY)
        lost = named['no_history']
        assert outages(w, lost.ids['D']) == [], 'LDG-64: a quarantine opens no row'
        # LDG-64: the operator is told while no start is known.
        (alarm,) = eventually(lambda: list({a['episode_id']: a for a in alarms(w, 'rate_outage') if a['details']['currency'] == lost.currency}.values()))
        assert alarm['details']['started_at'] is None and alarm['details']['machines'] == 4 and alarm['details']['deadline'], alarm

        # LDG-64/72: a quarantined machine whose meter never opened a row has the same deadline. A
        # restart leaves it, a changed maximum moves it, and neither touches a row.
        crossing, rows = named['crossing'], h.sql('SELECT jsonb_agg(to_jsonb(d) ORDER BY id) FROM provisiond.operator_deficiencies d')
        quarantine = f"UPDATE provisiond.machines SET meter_quarantined=%s WHERE id='{crossing.ids['C']}'"
        h.sql(quarantine % 'true')
        for maximum in (10 * DAY, 11 * DAY):
            w.stop_engine()
            w.stop_api()
            h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{\"max_rate_outage_seconds\":{maximum}}}'")
            w.launch_api()
            w.start_engine()
            deadlines(crossing, maximum)
            deadlines(named['tied_acceptance'], maximum)
            deadlines(lost, maximum)
        assert outages(w, crossing.ids['C']) == []
        assert h.sql('SELECT jsonb_agg(to_jsonb(d) ORDER BY id) FROM provisiond.operator_deficiencies d') == rows
        h.sql(quarantine % 'false')
        h.sql(f"UPDATE provisiond.machines SET meter_quarantined=false WHERE id='{lost.ids['D']}'")

        for history in histories:
            history.set_marks('')
        finished = ended(w, tenant, list(taken), 'TTZ', 11 * DAY, post)
        next(finished)

        # STO-49, LDG-64: three real passes. The first two find each window thin and the third gives a
        # rate. Its write closes every open row, and pruning loses no answer that a meter still needs.
        w.stop_engine()
        for history in histories:
            last = minutes(history.stages[-1][0]) + timedelta(minutes=10)
            history.move(f'{last.seconds // 3600}:{last.seconds // 60 % 60}')
            history.set_marks(history.ids)
        wanted = {history.currency: instants(w, history) for history in histories}
        before = replayed(w, wanted)
        h.sql(DAY_OF_PASSES)
        assert h.sql(ANSWERS) == '01:55:00|3900'
        plan = json.loads(h.sql('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) ' + ANSWERS))[0]['Plan']
        pages = plan['Shared Hit Blocks'] + plan['Shared Read Blocks']
        h.event('w6_day_of_passes', pages=pages)
        assert pages < 2_000, ('a long history must not slow its readers', pages)
        currencies = {code: dict(window_seconds=300, quorum=3, minor_scale=2, haircut_bps=0) for code in [*wanted, 'TTZ', *PRINTS]}
        for code, (honest_prices, _, _) in PRINTS.items():
            for order, price in enumerate(honest_prices, 1):
                h.sql(f"""INSERT INTO provisiond.rate_observations(currency,acceptance_order,observed_at,accepted_at,staleness_bound_seconds,rate_num,rate_den,source,
                    haircut_bps,minor_scale,rounding_version) SELECT '{code}',{order},t,t,3600,{price},1,'stamped',0,2,'ceil-v1' FROM (SELECT clock_timestamp()-interval '{60 - order} seconds' AS t) i""")
        configure(w, dict(sources=SOURCES, cadence_seconds=1, currencies=currencies))
        quote(w, **{currency: 10 for currency in [*wanted, 'TTZ']}, **{code: price for code, (_, price, _) in PRINTS.items()})
        opened = int(h.sql("SELECT count(*) FROM provisiond.operator_deficiencies WHERE cause='rate_outage' AND absorbed_until IS NULL"))
        w.start_engine()
        passes = {currency: [] for currency in [*wanted, 'TTZ']}
        eventually(lambda: [passes.update({c: [e for e in events(w.engine, 'rate_pass') if e['currency'] == c]}) for c in passes]
                   and all(len(p) >= 4 for p in passes.values()), 120)
        assert all([e['window_rate'] for e in p[:4]] == [None, None, [10, 1], [10, 1]] for p in passes.values()), passes
        for code, (_, _, rate) in PRINTS.items():
            (first, *_) = [e for e in events(w.engine, 'rate_pass') if e['currency'] == code]
            assert first['window_rate'] == list(Fraction(rate).as_integer_ratio()), (code, first)
        assert opened and sum(e['closed_outages'] for p in passes.values() for e in p) == opened == sum(p[2]['closed_outages'] for p in passes.values())
        pruned = {e['currency'] for e in events(w.engine, 'rate_history_pruned')}
        assert pruned and replayed(w, wanted) == before, 'STO-49: pruning changed an answer'
        for history in histories:
            times = [at(t) for t in json.loads(h.sql(f"""SELECT jsonb_agg(accepted_at ORDER BY acceptance_order) FROM provisiond.rate_observations
                WHERE currency='{history.currency}' AND acceptance_order>{history.order}"""))]
            history.rates += [(times[0] - history.zero, None)] * (history.rates[-1][1] is not None) + [(times[2] - history.zero, 10)]
        since = now()
        hold.unlink()
        eventually(lambda: all(history.posted(history.ids, since) for history in histories), 60)
        w.stop_engine()
        for history in histories:
            history.check(history.ids)
        configure(w)
        hold.touch()
        w.start_engine()
        eventually(lambda: events(w.engine, 'test_held'))
        next(finished, None)
        w.stop_engine()
        hold.unlink()
        h.event('w6_rate_replay', histories={history.name: history.currency for history in histories}, machines=len(ids),
                closed_by_the_accepting_write=opened, pruned=sorted(pruned))



STEP_5 = 'OPS-41 step 5'
RATED, LOST, PAST_BOUND = [(1000, 10)], [(400, 10), (300, None)], [(1000, 10), (700, None)]


class Arm:
    """One machine priced in a currency of its own, and the cancellation that ends it or does not."""
    fence = None

    def __init__(self, w, name, currency, machine, tenant):
        self.w, self.name, self.currency, self.machine, self.tenant = w, name, currency, machine, tenant
        # The rate first: a meter tick between the two would open an outage.
        self.history(RATED)
        w.h.sql(f"UPDATE provisiond.machines SET native_terms=jsonb_set(native_terms,'{{offer,currency}}','\"{currency}\"') WHERE id='{machine}'")

    def history(self, rows):
        """Replace the currency's observations: (seconds ago, verdict), or with (observed, accepted, bound, verdict)."""
        values = []
        for order, row in enumerate(rows, 1):
            observed, accepted, bound, price = row if len(row) == 4 else (row[0], row[0], 7 * DAY, row[1])
            values.append(f"""('{self.currency}',{order},clock_timestamp()-interval '{observed} seconds',clock_timestamp()-interval '{accepted} seconds',
                {bound},{price or 10},1,'stamped',0,2,'ceil-v1',{price or 'NULL'},{1 if price else 'NULL'})""")
        self.w.h.sql(f"DELETE FROM provisiond.rate_observations WHERE currency='{self.currency}'" if not rows else f"""BEGIN; DELETE FROM provisiond.rate_observations WHERE currency='{self.currency}';
            INSERT INTO provisiond.rate_observations(currency,acceptance_order,observed_at,accepted_at,staleness_bound_seconds,rate_num,rate_den,source,
                haircut_bps,minor_scale,rounding_version,window_rate_num,window_rate_den) VALUES {','.join(values)}; COMMIT""")

    def reserve(self, sats):
        self.w.h.sql(f"UPDATE provisiond.commitments SET reserved_sats={sats},version=version+1 WHERE machine_id='{self.machine}' AND state='open'")

    def lapse(self, sats=0):
        """The stored date has passed. Without a reservation the re-derived date is past as well."""
        self.reserve(sats)
        self.w.h.sql(f"UPDATE provisiond.machines SET runway_until=clock_timestamp()-interval '1 second' WHERE id='{self.machine}'")

    def queued(self):
        self.op = eventually(lambda: cancellations(self.w, self.machine))[-1]
        return self.op

    def fenced(self):
        """A machine that came back from a restore with this attempt's fence on it."""
        self.fence = self.state()['episodes'][0]['id']
        self.w.h.sql(f"UPDATE provisiond.machines SET destroy_committed='{self.fence}' WHERE id='{self.machine}'")

    def state(self):
        from w6 import operation_state
        return operation_state(self.w, self.op)

    def decisions(self):
        return [e['decision'] for e in self.w.events('engine', 'delete_decision') if e['operation'] == self.op]

    def waits(self, decision):
        """OPS-41 steps 3 and 4: queued again after a short delay, with no new fence, provider call or settlement."""
        seen = len(self.decisions())
        eventually(lambda: self.decisions()[seen:].count(decision) >= 2)
        assert set(self.decisions()[seen:]) == {decision}, (self.name, self.decisions())
        state = self.state()
        assert state['operation']['status'] in ('queued', 'running') and state['operation']['write_started_at'] is None, (self.name, state)
        assert state['machine']['destroy_committed'] == self.fence and not external(self.w, self.op), (self.name, state)
        assert [e['state'] for e in state['episodes']] == ['attempting'], (self.name, state)
        delay = at(state['operation']['available_at']) - at(state['operation']['updated_at'])
        assert state['operation']['status'] == 'running' or delay <= timedelta(seconds=1.1), (self.name, delay)

    def kept(self):
        """OPS-41/48: settled without a provider call, with a new date, no fence and a closed episode."""
        self.w.wait_status(self.op, 'succeeded')
        state = self.state()
        assert state['operation']['result'] == dict(no_mutation_required=True) and not external(self.w, self.op), (self.name, state)
        assert [(e['state'], e['close_reason']) for e in state['episodes']] == [('closed', 'funded')], (self.name, state)
        assert state['machine']['destroy_committed'] is None and state['machine']['state'] == 'running', (self.name, state)
        assert at(state['machine']['runway_until']) > at(state['machine']['runway_derived_at']) >= at(state['operation']['created_at']), (self.name, state)

    def cancelled(self, reason='exhausted'):
        self.w.wait_status(self.op, 'succeeded')
        state = self.state()
        assert state['machine']['state'] == 'deleted' and [e['close_reason'] for e in state['episodes']] == ['resource_gone'], (self.name, state)
        assert sum(e['stage'] == 'delete_accepted' for e in external(self.w, self.op)) == 1, self.name
        assert state['operation']['system_reason'] == reason, (self.name, state['operation'])


@contextmanager
def paused(w, name, event):
    """Hold a loop of the running engine at `name` for the length of the block. An attempt claimed before
    the dispatcher stopped decides in a task of its own, so the block begins only after it."""
    # The resolution sweep and the cancellations are two loops, and one file holds both.
    loops = ('operations', 'cancellations') if name == 'hold-resolution-sweep' else (None,)
    stops = lambda: min(len([e for e in events(w.engine, event) if e.get('hold', name) == name
                             and loop in (None, e.get('subject'))]) for loop in loops)
    seen = stops()
    (w.control / name).touch()
    try:
        eventually(lambda: stops() > seen)
        if name == 'hold-dispatch':
            eventually(lambda: w.h.sql("SELECT count(*) FROM provisiond.operations WHERE status='running'") == '0')
        yield
    finally:
        (w.control / name).unlink()


def rest(w):
    """Stop the engine between two claims. A claim cut off in the middle needs a decision (OPS-15)."""
    with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
        w.stop_engine()


def arms(w, *owned):
    """An arm for each name in each (tenant, names) pair."""
    result = {}
    for tenant, names in owned:
        for name, machine in zip(names, machines(w, tenant, len(names))):
            number = len(result)
            result[name] = Arm(w, name, 'A' + chr(65 + number // 26) + chr(65 + number % 26), machine, tenant)
    return result


def tolerate(w, maximum):
    w.h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{{\"max_rate_outage_seconds\":{maximum}}}'")


def feed(w, *currencies, window=3600):
    """No account pass runs beside these: it waits for a tenant's lock with the database turn a race needs."""
    configure(w, account_sweep_seconds=3600, rates=dict(sources=SOURCES, cadence_seconds=1, currencies={
        c: dict(window_seconds=window, quorum=3, minor_scale=2, haircut_bps=0) for c in currencies}))


def race(w, arm, history, recorded, direction='send'):
    """OPS-41 step 5: a pass accepts a returning rate after the worker's fence transaction read none and
    before its conditional write, or, with `execute_reply`, after that write and before its commit. The held
    transaction has a second, so the pass has read its sources before and only has to write. The sweeps
    and the meter stand still: they share the pass's database turn and would ask for the tenant's lock."""
    acceptance, meter = w.control / 'hold-rate-acceptance', w.control / 'hold-meter'
    ran = lambda: [e for e in events(w.engine, 'rate_pass') if e['currency'] == arm.currency]
    mark = "UPDATE provisiond.meter_totals SET high_water_mark=clock_timestamp()%s WHERE subject_id='" + arm.machine + "'"
    with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
        if not recorded:
            w.h.sql(mark % "+interval '1 hour'")
        meter.unlink()
        arm.history(history)
        arm.queued()
        eventually(lambda: bool(outages(w, arm.machine)) == recorded)
        stops = lambda: len([e for e in events(w.engine, 'test_held') if e['hold'] == meter.name])
        stopped = stops()
        meter.touch()
        eventually(lambda: stops() > stopped)
        if not recorded:
            w.h.sql(mark % '')
        gate = w.h.proxy.arm(STEP_5, direction)
        with paused(w, 'hold-resolution-sweep', 'test_held'):
            # A pass that heard nothing goes by. The next one hears the price and waits with it.
            with paused(w, acceptance.name, 'test_held'):
                quote(w, **{arm.currency: 10})
                done = len(ran())
            eventually(lambda: len(ran()) > done)
            with paused(w, acceptance.name, 'test_held'):
                done = len(ran())
                seen = w.engine.log.stat().st_size
                (w.control / 'hold-dispatch').unlink()
                try:
                    session = gate.wait()['pid']
                    acceptance.unlink()
                    if direction == 'send':
                        # Only the new part of the trace: reading all of it takes too much of that second.
                        fresh = lambda: w.engine.log.read_bytes()[seen:].split(b'\n')[:-1]
                        eventually(lambda: any(b'"rate_pass"' in line and arm.currency.encode() in line for line in fresh()))
                    else:
                        eventually(lambda: w.h.sql(f"SELECT {session}=ANY(pg_blocking_pids(pid)) FROM pg_stat_activity WHERE query LIKE '%ORDER BY id FOR UPDATE%' AND wait_event_type='Lock'") == 't')
                        assert len(ran()) == done
                finally:
                    gate.release()
                    acceptance.touch()
                    (w.control / 'hold-dispatch').touch()
                if direction == 'send':
                    accepted = ran()[done]
                    assert accepted['window_rate'] == [10, 1] and accepted['closed_outages'] == recorded, accepted
                    # The held transaction itself went on: no other began on its session before this COMMIT.
                    sent = lambda: [e['query'] for e in w.h.events if e['event'] == 'send_requested' and e['session'] == session]
                    after = lambda: (lambda q: q[max(i for i, text in enumerate(q) if STEP_5 in text) + 1:])(sent())
                    eventually(lambda: any('store COMMIT' in text for text in after()))
                    assert next(text for text in after() if text.startswith(('BEGIN', 'ROLLBACK')) or 'store COMMIT' in text).count('store COMMIT'), after()[:9]


def worker(w):
    """CNF-218, LDG-64/65: each step of OPS-41's order for a queued funding cancellation, and the bound."""
    h, hold = w.h, w.control / 'hold-meter'
    with fifth(w):
        tolerate(w, 600)
        w.start_engine()
        tenant, other = funded(w, 'orders', 1_000_000), funded(w, 'orders-suspended', 1_000_000)
        lapsed = 'extended cut fresh fresh_funded gone lowered forgotten suspended'.split()
        bound = 'returned returned_spent bound_recorded bound_live bound_quarantined bound_scheduled forgotten_mark forgotten_row forgotten_closed'.split()
        late = 'between lost raced raced_unrecorded raced_late'.split()
        a = arms(w, (tenant, [n for n in lapsed if n != 'suspended'] + bound + late + ['forgotten_early', 'forgotten_ended']), (other, ['suspended']))
        with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
            a['bound_recorded'].history(PAST_BOUND)
            eventually(lambda: outages(w, a['bound_recorded'].machine))
            hold.touch()
            eventually(lambda: events(w.engine, 'test_held'))
            a['cut'].history([(1000, 5000)])
            for name in lapsed:
                a[name].lapse(100 if name == 'cut' else 0)
            h.sql(f"UPDATE provisiond.machines SET meter_quarantined=true WHERE id='{a['bound_quarantined'].machine}'")
            # LDG-64: a machine with a scheduled end is not gone.
            h.sql(f"UPDATE provisiond.machines SET state='cancellation_scheduled',effective_cancellation_date=clock_timestamp()+interval '1 day' WHERE id='{a['bound_scheduled'].machine}'")
            for name in bound:
                a[name].history(PAST_BOUND if not name.startswith('forgotten') else [])
            # LDG-64: with no row of the currency left, the outage counts from the last charge: from the
            # record of it where there is one, whose machine's mark moves on, or else from the mark.
            for name, seconds in dict(forgotten_mark=700, forgotten_row=700, forgotten_closed=700, forgotten_ended=700, forgotten_early=300).items():
                a[name].history([])
                charged(w, a[name].machine, now() - timedelta(seconds=seconds))
            # A row that an exit closed counts as well, unless it records that its outage ended (ADR-0064).
            for name, until, end in (('forgotten_row', None, None), ('forgotten_closed', 100, None), ('forgotten_ended', 400, 400)):
                recorded, after = a[name].machine, lambda s: 'NULL' if s is None else f"t.high_water_mark+interval '{s} seconds'"
                h.sql(f"""INSERT INTO provisiond.operator_deficiencies(provider_account,subject_kind,subject_id,operation_id,cause,native_minor,currency,idempotency_key,absorbed_from,absorbed_until,absorbed_seconds,outage_ended_at)
                        SELECT m.provider_account,'machine',m.id,(SELECT id FROM provisiond.operations WHERE machine_id=m.id LIMIT 1),'rate_outage',0,'{a[name].currency}','{name}',t.high_water_mark,{after(until)},{until or 0},{after(end)}
                        FROM provisiond.machines m JOIN provisiond.meter_totals t ON t.subject_id=m.id WHERE m.id='{recorded}';
                    UPDATE provisiond.meter_totals SET high_water_mark={'high_water_mark' if end else 'clock_timestamp()'} WHERE subject_id='{recorded}'""")
            for name in lapsed + bound:
                a[name].queued()

            # What changes between the cancellation's enqueue and its claim.
            extend = lambda key: w.request('POST', f"/v1/machines/{a['extended'].machine}/actions/extend-runway", dict(additional_seconds=3600), tenant, key)
            extend('extend-queued')
            a['cut'].history([(1000, 5000), (0, 10)])
            a['returned'].history([*PAST_BOUND, (0, 10)])
            a['returned_spent'].history([*PAST_BOUND, (0, 10)])
            a['returned_spent'].reserve(0)
            for name in ('fresh', 'fresh_funded', 'gone', 'lowered', 'suspended'):
                a[name].history(LOST)
            a['forgotten'].history([])
            charged(w, a['forgotten'].machine, now() - timedelta(seconds=300))
            h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{other['tenant_id']}'")
            gone = a['gone'].state()['machine']
            w.provider_control(remove_resource=gone['external_id'])
        for name in ('extended', 'cut', 'returned'):
            a[name].kept()
        extend('extend-again')
        a['suspended'].cancelled()
        for name in bound[1:]:
            a[name].cancelled('rate_outage_bound')
        # STO-37: neither the canceller nor the worker opens a row. A machine that leaves without a rate
        # gets one from its own last increment, and a quarantined meter posts none.
        assert not outages(w, a['returned'].machine) and not outages(w, a['bound_quarantined'].machine)
        # LDG-65: before the bound the attempt waits, whatever claims come.
        for name in ('fresh', 'fresh_funded', 'lowered', 'forgotten'):
            a[name].waits('no_rate')
        for name in ('forgotten_early', 'forgotten_ended'):
            assert not cancellations(w, a[name].machine), 'LDG-64: enqueued before its own deadline: ' + name
        w.wait_status(a['gone'].op, 'succeeded')
        state = a['gone'].state()
        assert state['operation']['result'] == dict(no_mutation_required=True) and not external(w, a['gone'].op)
        assert (state['episodes'][0]['close_reason'], state['machine']['runway_derived_at']) == ('resource_gone', gone['runway_derived_at'])
        a['fresh_funded'].reserve(20_000)
        for name in ('fresh', 'fresh_funded'):
            a[name].history([*LOST, (0, 10)])
        a['fresh'].cancelled()
        a['fresh_funded'].kept()
        a['lowered'].waits('no_rate')
        rest(w)
        w.stop_api()
        tolerate(w, 200)
        w.launch_api()
        feed(w, *(a[name].currency for name in late[2:]))
        w.start_engine()
        a['lowered'].cancelled()
        a['forgotten'].cancelled()
        for name in ('forgotten_early', 'forgotten_ended'):
            a[name].queued()
            a[name].cancelled('rate_outage_bound')

        # OPS-39: neither sweep routes a machine recorded gone, with a rate or past the bound.
        ended = [a[name] for name in ('fresh', 'returned_spent', 'bound_live', 'bound_recorded')]
        h.sql(f"UPDATE provisiond.machines SET runway_until=clock_timestamp()-interval '1 hour' WHERE state='deleted'")
        seen = len(events(w.engine, 'resolution_sweep_complete'))
        eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= seen + 2)
        assert all(cancellations(w, arm.machine) == [arm.op] for arm in ended)

        # The decision is the fence transaction's, not the claim's.
        claimed = w.control / 'hold-step-101'
        claimed.touch()
        a['lost'].lapse()
        a['between'].history([(500, 10), (400, None)])
        ready = {a[name].queued(): a[name] for name in ('lost', 'between')}
        held = lambda: [e['operation'] for e in events(w.engine, 'dispatch_step_held') if e['step'] == 101 and e['operation'] in ready]
        # LDG-35: the two are one tenant's, so the second is claimed only after the first is decided.
        first = ready[eventually(held)[0]]
        seen = len(events(w.engine, 'resolution_sweep_complete'))
        eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= seen + 3)
        statuses = {op: arm.state()['operation']['status'] for op, arm in ready.items()}
        assert statuses == {op: 'running' if arm is first else 'queued' for op, arm in ready.items()}, ('one decision of a tenant at a time', statuses)
        a['lost'].history([(500, 10), (100, None)])
        a['between'].history([(500, 10), (400, None), (0, 10)])
        contended = h.proxy.arm(STEP_5, 'send')
        claimed.unlink()
        a['between'].kept()
        a['lost'].waits('no_rate')
        assert not contended.activated.is_set(), 'a fence transaction that reads a rate leaves the outage record alone'
        contended.release()
        a['lost'].history(RATED)
        a['lost'].cancelled()

        race(w, a['raced'], [(1000, 10), (300, None)], True)
        race(w, a['raced_unrecorded'], [(1000, 10), (300, None)], False)
        for name in ('raced', 'raced_unrecorded'):
            a[name].kept()
        race(w, a['raced_late'], [(1000, 10), (300, None)], True, 'execute_reply')
        a['raced_late'].cancelled('rate_outage_bound')
        eventually(lambda: any(e['currency'] == a['raced_late'].currency and e['window_rate'] for e in events(w.engine, 'rate_pass')))
        for name in ('raced', 'raced_late'):
            (row,) = outages(w, a[name].machine)
            assert row[1], 'the row is closed, once'
        w.stop_engine()
        hold.unlink()
        configure(w)
        h.event('w6_outage_orders', decisions={name: arm.decisions() for name, arm in a.items()})



# CNF-218's restore traces. The interval is 600 seconds, step (3) was 1800 seconds ago and the grace's
# original end 1200 seconds ago, so each history says how much of the interval had a rate.
BEFORE = [(9500, 10), (9000, 10)]
GRACE = dict(
    no_outage=('cancelled', []),
    # 100 of 600 seconds since the return. The rows from before it may be gone.
    returned=('deferred', [(1900, None), (100, 10)]),
    history_lost=('deferred', [(100, 10)]),
    returned_done=('cancelled', [(1900, None), (650, 10)]),
    # A stamped bound ends the rate at step (3). The pass read 900 seconds ago and was accepted 100 ago.
    accepted_late=('deferred', [(2400, 2400, 600, 10), (900, 100, 21600, 10)]),
    thin_return=('no_rate', [(1900, None), (300, None)]),
    absent=('no_rate', [(1900, None)]),
    part_spent=('deferred', [(1500, None), (50, 10)]),
    part_done=('cancelled', [(1500, None), (350, 10)]),
    flapped=('deferred', [(1500, None), (1000, 10), (950, None), (20, 10)]),
    flapped_done=('cancelled', [(1500, None), (1000, 10), (850, None), (200, 10)]),
    returned_funded=('deferred', [(1900, None), (100, 10)]),
    returned_cut=('deferred', [(1900, None), (100, 5000)]),
    # OPS-41 step 2: an operator's retry of its own fence needs no funding test, so no paused grace.
    fenced=('deferred', [(1900, None), (100, 10)]),
    retried=('cancelled', [(1900, None), (100, 10)]),
    # The outage passed the maximum of 7200 seconds, and this grace was never spent.
    bound=('cancelled', [(8000, None)]),
    suspended_rated=('deferred', [(1900, None), (100, 10)]),
    suspended_unrated=('no_rate', [(1900, None)]),
)


def grace(w):
    """CNF-218, STO-56: the restore grace of a funding cancellation counts only the time with a rate."""
    h = w.h
    with fifth(w):
        tolerate(w, 7200)
        w.start_engine()
        tenant, other = funded(w, 'grace', 1_000_000), funded(w, 'grace-suspended', 1_000_000)
        suspended = [name for name in GRACE if name.startswith('suspended')]
        a = arms(w, (tenant, [n for n in GRACE if n not in suspended] + ['raced', 'raced_recorded', 'between']), (other, suspended))
        with paused(w, 'hold-meter', 'test_held'):
            with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
                a['returned_cut'].history([(1000, 5000)])
                for name in GRACE:
                    a[name].lapse(100 if name == 'returned_cut' else 0)
                    a[name].queued()
                # A resumed tenant's episode still names the suspension.
                h.sql(f"UPDATE provisiond.episodes SET reasons=reasons||'[\"tenant_suspended\"]' WHERE machine_id='{a['part_spent'].machine}'")
                for name, (_, history) in GRACE.items():
                    a[name].history(history if name == 'history_lost' else BEFORE + history)
                h.sql("""INSERT INTO provisiond.recovery_incidents(id,legacy,restore_instant,history_evidence_ref,history_evidence,rederivation_seconds,
                    derivation_gap,steps_completed,grace_ends_at) VALUES(gen_random_uuid(),false,clock_timestamp()-interval '1 hour','fixture:unknown-loss-endpoints',
                    '{"loss_endpoints":"unknown"}',600,10000,3,clock_timestamp()-interval '1200 seconds')""")
                incident = h.sql('SELECT to_jsonb(r) FROM provisiond.recovery_incidents r')
                h.sql(f"UPDATE provisiond.operations SET requested_by='operator',system_reason=NULL WHERE id='{a['retried'].op}'")
                for name in ('fenced', 'retried'):
                    a[name].fenced()
                    error = w.request('POST', f'/v1/machines/{a[name].machine}/actions/extend-runway', dict(additional_seconds=3600), tenant, f'grace-{name}', status=409)
                    assert error['error']['details']['reason'] == 'cancellation_committed', error
            for name, (decision, _) in GRACE.items():
                a[name].cancelled(None if name == 'retried' else 'exhausted') if decision == 'cancelled' else a[name].waits(decision)

            # Before the interval completes: an extension, a price cut, and a suspension that joins.
            w.request('POST', f"/v1/machines/{a['returned_funded'].machine}/actions/extend-runway", dict(additional_seconds=3600), tenant, 'grace-extend')
            a['returned_cut'].history(BEFORE + [(1900, None), (100, 5000), (0, 10)])
            h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{other['tenant_id']}'")
            a['returned_funded'].kept()
            a['returned_cut'].kept()
            for name in suspended:
                a[name].cancelled()

        # STO-49: prune and restart. The rows from step (3)'s left edge on stay, and so does each measure.
        waiting = [a[name] for name in ('returned', 'accepted_late', 'part_spent', 'flapped')]
        (w.control / 'hold-meter').touch()
        measure = "SELECT provisiond.recovery_rate_present('%s',grace_ends_at-interval '600 seconds','%s') FROM provisiond.recovery_incidents"
        until = now().isoformat()
        spent = [h.sql(measure % (arm.currency, until)) for arm in waiting]
        rest(w)
        feed(w, *(arm.currency for arm in waiting), window=3000)
        quote(w, **{arm.currency: 10 for arm in waiting})
        w.start_engine()
        eventually(lambda: len({e['currency'] for e in events(w.engine, 'rate_history_pruned')}) == len(waiting))
        assert spent == [h.sql(measure % (arm.currency, until)) for arm in waiting]
        for arm in waiting:
            arm.waits('deferred')

        # A rate that returns before the conditional write reaches step 3, whose grace is unspent.
        rest(w)
        quote(w)
        feed(w, a['raced'].currency, a['raced_recorded'].currency)
        w.start_engine()
        for name in ('raced', 'raced_recorded'):
            a[name].reserve(0)
            race(w, a[name], [(9000, 10), (8000, None), (1000, None), (900, None)], name == 'raced_recorded')
            a[name].waits('deferred')

        # The rate goes again. The new outage's bound cancels, with most of the interval still unspent.
        # The incident's other cancellations without a rate passed that bound long ago.
        # Two of the machines have a record of it, and the marks of the others lie ahead.
        tolerate(w, 20)
        lost = now()
        for arm in waiting:
            h.sql(f"""INSERT INTO provisiond.rate_observations SELECT (jsonb_populate_record(o,jsonb_build_object('acceptance_order',o.acceptance_order+1,
                'observed_at',clock_timestamp(),'accepted_at',clock_timestamp(),'window_rate_num',NULL,'window_rate_den',NULL))).*
                FROM provisiond.rate_observations o WHERE currency='{arm.currency}' ORDER BY acceptance_order DESC LIMIT 1""")
        # Only now: while there is a rate, a mark ahead funds its machine.
        ahead = ','.join(repr(arm.machine) for arm in waiting[2:])
        h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark=clock_timestamp()+interval '1 day' WHERE subject_id IN ({ahead})")
        (w.control / 'hold-meter').unlink()
        eventually(lambda: all(any(until is None for _, until, _ in outages(w, arm.machine)) for arm in waiting[:2]))
        assert not any(until is None for arm in waiting[2:] for _, until, _ in outages(w, arm.machine))
        eventually(lambda: now() > lost + timedelta(seconds=20), 30)
        for arm in waiting:
            arm.cancelled()
            written = at(arm.state()['operation']['write_started_at'])
            assert timedelta(seconds=20) <= written - lost < timedelta(seconds=70), (arm.name, written - lost)
            assert 'no_rate' in arm.decisions(), arm.decisions()
        for name in ('thin_return', 'absent'):
            a[name].cancelled()

        # A return after the claim and before the fence transaction, which reads it and its grace.
        tolerate(w, 7200)
        with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
            a['between'].lapse()
            a['between'].queued()
            a['between'].history(BEFORE + [(1900, None)])
            # The other waiting attempts have shown their part. Each takes the tenant's lock every second, and they would
            # fill the workers at the step where this one is held.
            alone = f"UPDATE provisiond.operations SET available_at=clock_timestamp()+interval '1 day' WHERE status='queued' AND id<>'{a['between'].op}'"
            h.sql(alone)
        a['between'].waits('no_rate')
        with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
            h.sql(alone)
            claimed = w.control / 'hold-step-101'
            claimed.touch()
        eventually(lambda: any((e['operation'], e['step']) == (a['between'].op, 101) for e in events(w.engine, 'dispatch_step_held')))
        a['between'].history(BEFORE + [(1900, None), (0, 10)])
        claimed.unlink()
        a['between'].waits('deferred')
        assert h.sql('SELECT to_jsonb(r) FROM provisiond.recovery_incidents r') == incident, 'STO-56: the incident is never rewritten'
        w.stop_engine()
        configure(w)
        h.event('w6_grace_orders', decisions={name: arm.decisions() for name, arm in a.items() if hasattr(arm, 'op')})



def passes_since(w, count, seen=0):
    """`count` whole passes of USD that this engine ran after the first `seen`."""
    return eventually(lambda: (lambda p: p[seen:] if len(p) >= seen + count else None)(
        [e for e in events(w.engine, 'rate_pass') if e['currency'] == 'USD']), 60)


def source_set_is_fixed(w, tenant, body, seen):
    """CNF-142, LDG-61: no request and no row adds a source or removes one. Two more sources that answer
    1 would make simulator-a the median, and one fewer would leave no observation from simulator-b."""
    from w6 import operator
    more = ['simulator-d', 'simulator-e']
    quote(w, more, USD=1)
    field = dict(sources=more)
    for path, sent in [('/v1/machines', dict(body, rates=field)), ('/v1/deposits', dict(amount_sats=60, rates=field))]:
        assert 'rates' in str(w.request('POST', path, sent, tenant, 'rate-source-set', status=400)['error']), path
    status = dict(status='healthy', observed_at=w.h.sql('SELECT provisiond.wire_time(clock_timestamp())'), operator_ref='sources', rates=field)
    assert 'rates' in str(operator(w, '/v1/provider-accounts/sim-a/actions/record-status', status, 'rate-source-set', 400)['error'])
    w.request('POST', '/v1/rates', field, tenant, 'rate-source-set', status=501)
    operator(w, '/v1/rates', field, 'rate-source-set', 501)
    columns = 'staleness_bound_seconds,window_rate_num,window_rate_den,rate_num,rate_den,haircut_bps,minor_scale,rounding_version'
    # Just after a pass, so that the next one numbers its own row three seconds later.
    passes_since(w, 1, len(events(w.engine, 'rate_pass')))
    for source in more:
        w.h.sql(f"""INSERT INTO provisiond.rate_observations(currency,source,acceptance_order,accepted_at,observed_at,{columns})
                SELECT currency,'{source}',acceptance_order+1,now(),now(),{columns}
                FROM provisiond.rate_observations WHERE currency='USD' ORDER BY acceptance_order DESC LIMIT 1;
            INSERT INTO provisiond.rate_source_exclusions VALUES('USD','{SOURCES[1]}','{source}',9,now()) ON CONFLICT DO NOTHING""")
    after = passes_since(w, 2, len(events(w.engine, 'rate_pass')) + 1)
    assert all(e['observation'] == dict(source='simulator-b', price=[101, 1]) and not e['excluded'] for e in after), after
    w.h.event('rate_source_set_observed', attempts=['create', 'deposit', 'operator', 'route', 'observation row', 'exclusion row'], passes=len(after))


def passes(w):
    """CNF-99, LDG-58/59/60/61/64, STO-49: the pass itself, from no source to a silent feed and back."""
    from test_cleanup_journey import alarms
    h, day = w.h, 10 * DAY
    exact, every = dict(window_seconds=9, quorum=3, minor_scale=2, haircut_bps=0), "FROM provisiond.rate_observations o WHERE currency='USD'"
    last = lambda: json.loads(h.sql(f'SELECT to_jsonb(o) {every} ORDER BY acceptance_order DESC LIMIT 1'))

    def start(currency=exact, sources=SOURCES, **settings):
        w.stop_engine()
        configure(w, dict(sources=sources, cadence_seconds=3, currencies=dict(USD=currency), **dict(dict(staleness_seconds=60), **settings)))
        return w.start_engine()

    with fifth(w):
        w.start_engine()
        tenant = funded(w, 'passes', 1_000_000)
        first, second = machines(w, tenant, 2)
        body = dict(w.create_body(tenant), runway_seconds=600, max_commitment_sats=1_000_000)

        def refused(key):
            error = w.request('POST', '/v1/machines', body, tenant, key, status=503)['error']
            assert (error['kind'], error['details']['gate']) == ('halted', 'rate_unavailable'), error

        # LDG-61: with no source there is no pass, whatever the database holds, and no rate.
        assert events(w.engine, 'rate_sources_absent') and not events(w.engine, 'rate_pass')
        h.sql("DELETE FROM provisiond.rate_observations WHERE currency='USD'")
        refused('no-source')
        rows = lambda: [outages(w, machine) for machine in (first, second)]
        shown = lambda: [at(w.request('GET', f'/v1/machines/{m}', tenant=tenant)['rate_outage_deadline']) for m in (first, second)]
        bounded = lambda starts: [(start + timedelta(seconds=day)).replace(microsecond=0) for start in starts]
        # LDG-64: the meter opens each row where it charged last, and the deadline counts from there.
        eventually(lambda: all(rows()))
        lost = rows()
        assert all(len(r) == 1 and r[0][1] is None for r in lost) and shown() == bounded(r[0][0] for r in lost), lost

        # LDG-58: the middle price of three is accepted, and the third pass is the first with a rate.
        # The window holds exactly three passes, so the oldest is out of it before the next arrives.
        for source, price in zip(SOURCES, (100, 101, 103)):
            quote(w, [source], USD=price)
        # A meter that waits needs every observation since its mark, so none is pruned meanwhile.
        (w.control / 'hold-meter').touch()
        start()
        passes_since(w, 1)
        assert shown() == bounded(r[0][0] for r in lost), 'LDG-64: a thin observation is no start'
        seen = passes_since(w, 8)
        assert [e['window_rate'] for e in seen[:3]] == [None, None, [101, 1]] and all(e['window_rate'] == [101, 1] for e in seen[2:]), seen
        assert all(e['observation'] == dict(source='simulator-b', price=[101, 1]) and not e['excluded'] for e in seen), seen
        source_set_is_fixed(w, tenant, body, seen)
        w.stop_engine()
        row = last()
        assert {k: row[k] for k in ('source', 'rate_num', 'rate_den', 'window_rate_num', 'window_rate_den', 'staleness_bound_seconds', 'minor_scale', 'haircut_bps')} == dict(
            source='simulator-b', rate_num=101, rate_den=1, window_rate_num=101, window_rate_den=1, staleness_bound_seconds=row['staleness_bound_seconds'], minor_scale=2, haircut_bps=0), row
        # LDG-59: each quote was read a moment before the pass ended, so a part of a second is gone.
        assert 55 <= row['staleness_bound_seconds'] <= 59, row
        steady = json.loads(h.sql(f"""WITH yielding AS (SELECT min(accepted_at) AS lo,max(accepted_at) AS hi {every} AND window_rate_num IS NOT NULL),
                instants AS (SELECT t FROM yielding,generate_series(lo,hi,interval '10 milliseconds') t)
            SELECT jsonb_build_array(bool_and(r.available AND r.value->>'rate_num'='101'),min((SELECT count(*) {every} AND accepted_at<=t AND observed_at>t-interval '9 seconds')))
            FROM instants,LATERAL provisiond.rate_at('USD',t) r"""))
        assert steady == [True, 2], ('LDG-59: thinness is tested at the pass and not between passes', steady)
        (w.control / 'hold-meter').unlink()
        # A stop between an alarm's line and its mark repeats the line with the same episode.
        started = lambda: list({a['episode_id']: a for a in alarms(w, 'rate_outage')}.values())

        # A pass below the quorum moves nothing: a purchase is still priced and no outage opens.
        wide = dict(exact, window_seconds=3600)
        quote(w, SOURCES[1:2], USD=101)
        quote(w, SOURCES[2:])
        start(wide)
        (thin, *_), row = passes_since(w, 1), last()
        assert not thin['accepted'] and thin['excluded'] == [['simulator-c', 'silent']], thin
        w.request('POST', '/v1/machines', body, tenant, 'below-quorum', status=202)
        # The time before the first rate was an outage. It is over, and this pass opens no other.
        eventually(lambda: all(rows()))
        early, known = rows(), len(started())
        assert all(len(r) == 1 and r[0][1] for r in early) and [r[0][0] for r in early] == [r[0][0] for r in lost], early
        assert last() == row
        quote(w, SOURCES[2:], USD=103)
        eventually(lambda: any(e['accepted'] for e in events(w.engine, 'rate_pass')))

        # LDG-60: a source that deviates in three passes in a row is reported once.
        seen = len(events(w.engine, 'rate_pass'))
        quote(w, SOURCES[2:], USD=200)
        excluded = [e for e in passes_since(w, 5, seen) if e['excluded']]
        assert excluded and all(e['excluded'] == [['simulator-c', 'deviating']] and not e['accepted'] for e in excluded), excluded
        (alarm,) = eventually(lambda: [a for a in alarms(w, 'rate_source_excluded') if a['details']['source'] == 'simulator-c'])
        assert alarm['details']['reason'] == 'deviating' and alarm['details']['passes'] >= 3, alarm

        # LDG-59, CNF-139: five sources answer, two outside the band with the oldest quotes. The row lives
        # as long as the oldest of the three that count, and not for the whole bound.
        five = [*SOURCES, 'simulator-d', 'simulator-e']
        start(wide, five)
        with paused(w, 'hold-rate-acceptance', 'test_held'):
            seen, read = len(events(w.engine, 'rate_pass')), now()
            ages = dict(zip(five, (0, 30, 10, 45, 45)))
            dated = {source: read - timedelta(seconds=age) for source, age in ages.items()}
            quote(w, SOURCES, dated, USD=101)
            quote(w, five[3:], dated, USD=200)
        aged = eventually(lambda: next((e for e in events(w.engine, 'rate_pass')[seen:] if e['accepted'] and len(e['excluded']) == 2), None))
        quote(w, five)
        silent = now()
        assert aged['excluded'] == [[source, 'deviating'] for source in five[3:]], aged
        # LDG-59, STO-37: the newest observation reaches its bound and no pass accepts one. The outage
        # starts at that instant for every meter, for the views and for a purchase.
        eventually(lambda: events(w.engine, 'rate_pass')[-1]['excluded'] == [[source, 'silent'] for source in five])
        newest, left = at(last()['observed_at']), last()['staleness_bound_seconds']
        assert left == int((dated['simulator-b'] + timedelta(seconds=60) - newest).total_seconds()) <= 30, (left, newest, dated)
        expires = newest + timedelta(seconds=left)
        priced_until = lambda moment: h.sql(f"SELECT available FROM provisiond.rate_at('USD','{(expires + moment).isoformat()}')")
        assert [priced_until(timedelta(milliseconds=ms)) for ms in (-1, 0)] == ['t', 'f']
        w.request('POST', '/v1/machines', body, tenant, 'before-the-bound', status=202)
        eventually(lambda: all(len(r) == 2 for r in rows()), 90)
        assert rows() == [[*r, (expires, None, 0)] for r in early] and at(last()['observed_at']) == newest
        # CNF-139: no source has answered for longer than the bound, and nothing stands in for the rate.
        eventually(lambda: now() > silent + timedelta(seconds=60), 70)
        refused('silent-feed')
        assert shown() == bounded([expires] * 2)
        # LDG-59: a quote with no time, one from after the pass and one as old as the bound do not count.
        start(wide)
        for wrong in (None, now() + timedelta(hours=1), now() - timedelta(seconds=60)):
            quote(w, SOURCES[1:2], {'simulator-b': wrong}, USD=101)
            quote(w, [SOURCES[0], SOURCES[2]], USD=101)
            seen = len(events(w.engine, 'rate_pass')) + 1
            assert all(e['excluded'] == [['simulator-b', 'stale']] and not e['accepted'] for e in passes_since(w, 1, seen)), wrong
        quote(w)
        (alarm,) = eventually(lambda: started()[known:])
        assert at(alarm['details']['started_at']) == expires.replace(microsecond=0) and alarm['details']['currency'] == 'USD', alarm

        # A larger bound, a larger window and a larger quorum that are loaded bring no rate back. Three
        # sources that answer are below a quorum of five.
        quote(w, USD=101)
        start(dict(wide, window_seconds=86400, quorum=5), five, staleness_seconds=DAY)
        assert not any(e['accepted'] for e in passes_since(w, 2))
        refused('larger-settings')
        assert rows() == [[*r, (expires, None, 0)] for r in early] and at(last()['observed_at']) == newest
        assert len(started()) == known + 1, ('one alarm for one outage', started()[known:])

        # LDG-64: the pass that gives a rate closes both rows. STO-49: its time is not before the last.
        ahead = now() + timedelta(seconds=8)
        h.sql(f"UPDATE provisiond.rate_observations SET accepted_at='{ahead.isoformat()}' WHERE currency='USD' AND acceptance_order={last()['acceptance_order']}")
        order = last()['acceptance_order']
        quote(w, five[3:], USD=101)
        (closing, *_) = eventually(lambda: [e for e in events(w.engine, 'rate_pass') if e['accepted']])
        row = json.loads(h.sql(f'SELECT to_jsonb(o) {every} AND acceptance_order={order + 1}'))
        assert (at(row['accepted_at']), closing['window_rate']) == (ahead, [101, 1]) and at(row['observed_at']) < ahead, (row, closing)
        closed = (expires, ahead, ceil(seconds(expires, ahead)))
        eventually(lambda: rows() == [[*r, closed] for r in early])
        eventually(lambda: shown_none(w, tenant, (first, second)))
        w.request('POST', '/v1/machines', body, tenant, 'returned', status=202)
        w.stop_engine()
        configure(w)
        h.event('w6_rate_passes', steady=steady, outage=[str(expires), str(ahead)])


def shown_none(w, tenant, ids):
    return all(w.request('GET', f'/v1/machines/{m}', tenant=tenant)['rate_outage_deadline'] is None for m in ids)


def runway(w):
    """CNF-275, CNF-319, PRV-13e, LDG-16/33: every writer of the date uses the mark, and the date is
    derived again on the deployment's own interval."""
    from w6 import operator, proof
    h, interval = w.h, 8
    writers, sides = ('rederived', 'extended', 'aborted', 'kept'), ('ahead', 'behind', 'unseeded')
    price = 50  # one satoshi a second
    with fifth(w):
        w.start_engine()
        tenant = funded(w, 'runway', 1_000_000)
        # The mark of a machine whose first unit of an hour was debited lies an hour ahead.
        unit = lambda length: [dict(w.offer, billing_unit=dict(seconds=length, native_floor=None))]
        def sell(length):
            w.provider_control(offers={a: unit(length) for a in ('sim-a', 'sim-b')})
            h.sql(f"UPDATE provisiond.offer_listings SET offers='{json.dumps(unit(length))}'")
        sell(3600)
        ahead = arms(w, (tenant, [f'{writer}_ahead' for writer in writers]))
        assert h.sql(f"""SELECT bool_and(m.first_unit_debit_id IS NOT NULL AND t.high_water_mark>m.created_at+interval '59 minutes')
            FROM provisiond.machines m JOIN provisiond.meter_totals t ON t.subject_id=m.id WHERE m.id IN ({','.join(repr(a.machine) for a in ahead.values())})""") == 't'
        sell(1)
        others = arms(w, (tenant, [*(f'{writer}_{side}' for writer in writers for side in sides[1:]), 'raised', 'unrated', 'quarantined', 'gone']))
        for number, arm in enumerate(others.values()):
            arm.__init__(w, arm.name, 'B' + chr(65 + number) + 'A', arm.machine, tenant)
        a = {**ahead, **others}
        written = [a[f'{writer}_{side}'] for writer in writers for side in sides]
        dated = lambda arm: json.loads(h.sql(f"""SELECT jsonb_build_object('until',m.runway_until,'at',m.runway_derived_at,'protected',m.protected_sats,
            'mark',(SELECT max(high_water_mark) FROM provisiond.meter_totals WHERE subject_kind='machine' AND subject_id=m.id),'num',m.customer_rate_num,'den',m.customer_rate_den)
            FROM provisiond.machines m WHERE id='{arm.machine}'"""))
        w.stop_engine()
        (w.control / 'hold-meter').touch()
        for arm in written:
            arm.history([(1000, price)])
            if arm.name.endswith('behind'):
                h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark=clock_timestamp()-interval '50 seconds' WHERE subject_id='{arm.machine}'")
        a['unrated'].history(LOST)
        h.sql(f"UPDATE provisiond.machines SET meter_quarantined=true WHERE id='{a['quarantined'].machine}'")
        a['gone'].op = w.request('POST', f"/v1/machines/{a['gone'].machine}/actions/delete", dict(acknowledge_destruction=True), tenant, 'runway-gone', status=202)['id']
        configure(w, rederivation_seconds=interval)
        w.start_engine()
        # A machine that no meter seeded counts from now. A mark that is not a machine's says nothing.
        h.sql(f"UPDATE provisiond.meter_totals SET subject_kind='attachment',high_water_mark=clock_timestamp()+interval '1 day' WHERE subject_id IN ({','.join(repr(arm.machine) for arm in written if arm.name.endswith('unseeded'))})")
        w.wait_status(a['gone'].op, 'succeeded')
        still = {name: dated(a[name]) for name in ('unrated', 'quarantined', 'gone')}
        eventually(lambda: all(dated(arm)['num'] == dated(arm)['den'] for arm in written))
        protected = {arm.name: dated(arm)['protected'] for arm in written}

        # CNF-275: no live machine's date is ever older than the interval.
        live = ','.join(repr(arm.machine) for arm in [*written, a['raised']])
        samples, end = [], now() + timedelta(seconds=3 * interval)
        while now() < end:
            samples.append(float(h.sql(f'SELECT max(extract(epoch FROM clock_timestamp()-runway_derived_at)) FROM provisiond.machines WHERE id IN ({live})')))
        assert interval / 2 < max(samples) <= interval, max(samples)
        assert still == {name: dated(a[name]) for name in still}, 'no rate, a quarantine and an ended meter each keep the date'

        # CNF-319: ten satoshis over the wind-down buy ten seconds after the later of now and the mark.
        def ten(name):
            value = dated(a[name])
            mark = at(value['mark']) if value['mark'] else at(value['at'])
            start = max(at(value['at']), mark)
            assert (value['num'], value['protected']) == (value['den'], protected[name]), (name, value)
            assert at(value['until']) == start + timedelta(seconds=10), (name, value)
            assert (mark > at(value['at']), value['mark'] is None) == (name.endswith('ahead'), name.endswith('unseeded')), (name, value)
            return value['at']

        for side in sides:
            arm = a[f'rederived_{side}']
            arm.reserve(protected[arm.name] + 10)
            # A pass already in flight can still have read the previous reservation.
            reserve_recorded = at(h.sql('SELECT clock_timestamp()'))
            eventually(lambda: at(dated(arm)['at']) >= reserve_recorded)
            ten(arm.name)
        with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
            for writer in ('aborted', 'kept'):
                for side in sides:
                    a[f'{writer}_{side}'].lapse()
                    a[f'{writer}_{side}'].queued()
            for side in sides:
                proof(w, a[f'kept_{side}'].op, delete='reject')
            # A paid mark ahead funds the machine. It comes back after an unfunded attempt has stalled.
            paid = dated(a['kept_ahead'])['mark']
            marked = "UPDATE provisiond.meter_totals SET high_water_mark=%s WHERE subject_id='" + a['kept_ahead'].machine + "'"
            h.sql(marked % 'clock_timestamp()')
            # From here on nothing derives a date but the writer under test.
            with paused(w, 'hold-resolution-sweep', 'test_held'):
                for side in sides:
                    a[f'aborted_{side}'].reserve(protected[f'aborted_{side}'] + 10)
                (w.control / 'hold-dispatch').unlink()
                for side in sides:
                    aborted, stalled, extended = (a[f'{writer}_{side}'] for writer in ('aborted', 'kept', 'extended'))
                    aborted.kept()
                    ten(aborted.name)
                    w.wait_status(stalled.op, 'failed')
                    state = stalled.state()
                    (episode,) = state['episodes']
                    assert (episode['state'], state['machine']['destroy_committed']) == ('stalled', episode['id']), state
                    if side == 'ahead':
                        h.sql(marked % f"'{paid}'")
                    stalled.reserve(protected[stalled.name] + 10)
                    balance = w.request('GET', '/v1/balance', tenant=tenant)['balance_sats']
                    operator(w, f"/v1/episodes/{episode['id']}/actions/keep", dict(operator_ref='runway-keep'), 'runway-keep-' + side)
                    state = stalled.state()
                    assert (state['episodes'][0]['close_reason'], state['machine']['destroy_committed']) == ('kept', None), state
                    assert [c['reserved_sats'] for c in state['commitments'] if c['state'] == 'open'] == [protected[stalled.name] + 10]
                    assert w.request('GET', '/v1/balance', tenant=tenant)['balance_sats'] == balance
                    ten(stalled.name)
                    extended.reserve(protected[extended.name] + 4)
                    w.request('POST', f'/v1/machines/{extended.machine}/actions/extend-runway', dict(additional_seconds=6), tenant, 'runway-extend-' + side)
                    ten(extended.name)
                (w.control / 'hold-dispatch').touch()
        seen = len(events(w.engine, 'resolution_sweep_complete'))
        eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= seen + 3)
        assert not cancellations(w, a['rederived_ahead'].machine) and not cancellations(w, a['extended_ahead'].machine), 'LDG-16: not before the mark'

        # PRV-13e: the rate rises under a running machine. Its date moves and it is cancelled while the
        # reservation still covers its wind-down, so the operator pays for none of it.
        h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"margin_seconds\":10}'")
        raised = a['raised']
        h.sql(f"UPDATE provisiond.meter_totals SET high_water_mark=clock_timestamp() WHERE subject_id='{raised.machine}'")
        (w.control / 'hold-meter').unlink()
        raised.reserve(2000)
        eventually(lambda: at(dated(raised)['until']) < now() + timedelta(seconds=10_000))
        before = dated(raised)
        raised.history([(1000, 10), (0, 2500)])
        rose = now()
        moved = eventually(lambda: (lambda d: d if d['protected'] != before['protected'] else None)(dated(raised)))
        assert at(moved['at']) - rose <= timedelta(seconds=interval) and at(moved['until']) < rose + timedelta(seconds=60) < at(before['until']), (before, moved)
        eventually(lambda: cancellations(w, raised.machine), 90)
        raised.queued()
        # CNF-169, LDG-16/33, PRV-13b: at the instant of the cancellation itself, what is left pays for the
        # wind-down at the new price of 50 satoshis a second. The sweep that finds the passed date comes a
        # moment after it. That moment is paid from the time margin, the last ten seconds of the allowance.
        state = raised.state()
        asked = at(state['operation']['created_at'])
        remained = 2000 + sum(e['amount_sats'] for e in state['ledger'] if e['kind'] == 'usage_debit' and at(e['created_at']) <= asked)
        current = dated(raised)
        # At one satoshi a second the others protect as many satoshis as their wind-down has seconds.
        wind_down = (protected['rederived_ahead'] + 9) * 50
        assert (current['protected'], current['num'], current['den']) == (wind_down, 50, 1), (wind_down, current)
        assert wind_down - 50 * 10 <= remained < 2000, ('the operator is out of pocket', wind_down, remained)
        raised.cancelled()
        state = raised.state()
        assert not state['deficiencies'], state['deficiencies']
        left = 2000 + sum(e['amount_sats'] for e in state['ledger'] if e['kind'] == 'usage_debit')
        assert left > 0, left
        w.stop_engine()
        h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"margin_seconds\":1}'")
        configure(w)
        h.event('w6_runway_writers', oldest_date_seconds=max(samples), interval=interval, raised=[before, moved], left_sats=left,
                at_cancellation=dict(reserved_sats=remained, wind_down_sats=wind_down))



def late(w):
    """CNF-308: a machine found after its create released the reservation, in a currency without a rate."""
    from w6 import lost, operation_state, proof
    from w6_settlement import kill_at
    h, rate = w.h, "UPDATE provisiond.rates SET available=%s WHERE currency='USD'"
    record = lambda d: (d['cause'], d['rate_num'], d['rate_den'], d['absorbed_seconds'])
    unpaid = [(cause, None, None, 0) for cause in ('late_attach_cleanup', 'unrecoverable_first_unit', 'unrecoverable_setup_fee')]
    # Its hour of a first unit never covers a second: the whole of it is unpaid.
    tolerate(w, 600)
    for name in ('extended', 'unfunded', 'bound', 'after_bound', 'suspended', 'restore'):
        tenant, _, op, hold = lost(w, 'norate-' + name, resource=True, search='incomplete')
        h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '61 seconds' WHERE id='{op}'")
        w.start_engine()
        hold.unlink()
        released = eventually(lambda: h.sql(f"SELECT 1 FROM provisiond.commitments WHERE operation_id='{op}' AND state='closed'"))
        w.stop_engine()
        assert released
        h.sql(rate % 'false')
        started = at(h.sql("SELECT to_json(provisiond.rate_outage_start('USD',clock_timestamp()))#>>'{}'"))
        if name == 'after_bound':
            tolerate(w, 1)
            eventually(lambda: now() > started + timedelta(seconds=1))
        if name == 'suspended':
            h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant['tenant_id']}'")
        balance = lambda: w.request('GET', '/v1/balance', tenant=tenant)['available_sats']
        available = balance()
        proof(w, op, search='normal')
        if name == 'extended':
            # The attachment, its three records and its cancellation are one transaction.
            whole = lambda: h.sql("SELECT (SELECT count(*) FROM provisiond.machines),(SELECT count(*) FROM provisiond.operator_deficiencies),(SELECT count(*) FROM provisiond.episodes),(SELECT count(*) FROM provisiond.operations)")
            for statement in ('INSERT INTO provisiond.operator_deficiencies', "INSERT INTO provisiond.episodes(machine_id,key,reasons,state)", 'UPDATE provisiond.episodes SET current_operation_id'):
                kill_at(w, statement, whole)
        w.start_engine()
        with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
            w.wait_status(op, 'succeeded')
            state = operation_state(w, op)
            machine, opened = state['machine'], state['deficiencies']
            first = [d for d in opened if d['cause'] != 'rate_outage']
            assert sorted(map(record, first)) == unpaid and all(d['native_minor'] > 0 for d in first), opened
            assert machine['first_unit_debit_id'] is None and not state['ledger'] and balance() == available >= 43, state
            assert not [c for c in state['commitments'] if c['state'] == 'open'], state['commitments']
            arm = Arm.__new__(Arm)
            arm.w, arm.name, arm.machine, arm.tenant, arm.op = w, name, machine['id'], tenant, cancellations(w, machine['id'])[0]
            # LDG-38, STO-37: the first tick opens a row from the attachment on, and charges nothing.
            ((begun, _, _),) = eventually(lambda: outages(w, machine['id']))
            assert begun == at(machine['meter_seed_at']) == at(machine['created_at']) > started, (begun, machine)
        extend = lambda status: w.request('POST', f"/v1/machines/{machine['id']}/actions/extend-runway", dict(additional_seconds=3600), tenant, f'norate-extend-{status}', status=status)
        if name in ('after_bound', 'suspended'):
            arm.cancelled('tenant_suspended' if name == 'suspended' else 'late_attach_cleanup')
        elif name == 'restore':
            # STO-56: an open restore's wall-clock end comes before every other step.
            arm.waits('no_rate')
            rest(w)
            h.sql("""INSERT INTO provisiond.recovery_incidents(id,legacy,restore_instant,history_evidence_ref,history_evidence,rederivation_seconds,
                derivation_gap,steps_completed,grace_ends_at) VALUES(gen_random_uuid(),false,clock_timestamp()-interval '1 hour','fixture:unknown-loss-endpoints',
                '{"loss_endpoints":"unknown"}',3600,10000,3,date_trunc('second',clock_timestamp())+interval '8 seconds')""")
            tolerate(w, 1)
            w.start_engine()
            eventually(lambda: 'deferred' in arm.decisions())
            parked = arm.state()
            end = h.sql("SELECT to_json(grace_ends_at)#>>'{}' FROM provisiond.recovery_incidents")
            assert at(parked['operation']['available_at']) == at(end) and parked['machine']['destroy_committed'] is None and not external(w, arm.op), parked
            arm.cancelled('late_attach_cleanup')
            assert at(arm.state()['operation']['write_started_at']) >= at(end)
        else:
            arm.waits('no_rate')
            refusals = extend(503)['error']['details']['refusals']
            assert [r['details']['gate'] for r in refusals] == ['rate_unavailable'], refusals
            if name == 'bound':
                tolerate(w, 1)
                arm.cancelled('late_attach_cleanup')
            else:
                with paused(w, 'hold-dispatch', 'test_dispatch_paused'):
                    h.sql(rate % 'true')
                    if name == 'extended':
                        extend(200)
                        assert [c['reserved_sats'] > 0 for c in arm.state()['commitments'] if c['state'] == 'open'] == [True]
                if name == 'extended':
                    arm.kept()
                else:
                    # Nothing is usable, so the new date is now: attachment gives no free first unit.
                    arm.cancelled('late_attach_cleanup')
                    assert at(arm.state()['machine']['runway_until']) == at(arm.state()['machine']['runway_derived_at'])
        after = [d for d in arm.state()['deficiencies'] if d['cause'] != 'rate_outage']
        assert [d for d in after if d['id'] in {f['id'] for f in first}] == first, 'LDG-66: a record keeps the rate, or the lack of one, that it was made with'
        assert not [e for e in arm.state()['ledger'] if e['kind'] == 'first_unit_debit']
        w.stop_engine()
        h.sql(rate % 'true')
        tolerate(w, 600)
        h.event('w6_late_no_rate', name=name, operation=op, cleanup=arm.op, decisions=arm.decisions(), snapshot=arm.state())


def moves(w):
    """CNF-274, LDG-7/31/38/72, STO-45/49: time already billed keeps its price when the rate moves. The instants
    are minutes from `base`. Each increment ends where the test says, so every amount is exact."""
    from w6_meter import charged as posted, credits, meter
    from w6 import operation_state
    h, hold = w.h, w.control / 'hold-meter'
    base = now().replace(second=0, microsecond=0) - timedelta(hours=2)
    if (base + timedelta(hours=2)).month != base.month:
        base -= timedelta(hours=3)
    minute = lambda m: base + timedelta(minutes=m)

    def accepted(arm, *rows):
        """Rows of (observed, accepted, price), after those the currency has."""
        for observed, moment, price in rows:
            h.sql(f"""INSERT INTO provisiond.rate_observations(currency,acceptance_order,observed_at,accepted_at,staleness_bound_seconds,rate_num,rate_den,source,
                haircut_bps,minor_scale,rounding_version,window_rate_num,window_rate_den) SELECT '{arm.currency}',COALESCE(max(acceptance_order),0)+1,
                '{minute(observed).isoformat()}','{minute(moment).isoformat()}',{DAY},{price},1,'stamped',0,2,'ceil-v1',{price},1
                FROM provisiond.rate_observations WHERE currency='{arm.currency}'""")

    def increment(arm, start, end, *debits, credit='0/1', reserved=20_000):
        """The meter runs once from `start` to `end` and leaves exactly these debits. A restart repeats none."""
        before = meter(w, arm.op, start, end, credit, reserved)
        w.start_engine()
        state = eventually(lambda: (lambda s: s if max(at(m['high_water_mark']) for m in s['meter']) == end else None)(operation_state(w, arm.op)))
        w.stop_engine()
        posted(before, state, *debits)
        assert all(e['amount_sats'] < 0 for e in state['ledger'] if e['kind'] == 'usage_debit'), 'LDG-7'
        w.start_engine()
        w.stop_engine()
        after = operation_state(w, arm.op)
        assert {k: after[k] for k in ('ledger', 'deficiencies')} == {k: state[k] for k in ('ledger', 'deficiencies')}, 'CNF-274: replay'
        return state

    with fifth(w):
        w.start_engine()
        tenant = funded(w, 'moves', 1_000_000)
        a = arms(w, (tenant, ['stamped', 'killed']))
        for arm in a.values():
            arm.op = h.sql(f"SELECT id FROM provisiond.operations WHERE machine_id='{arm.machine}' AND kind='create'")
            arm.history([])
        w.stop_engine()
        arm = a['stamped']
        # At 10, 20, 30 and 5 a minor unit, a minute costs 12, 24, 36 and 6 satoshis.
        accepted(arm, (-1, 0, 10))
        increment(arm, minute(0), minute(4), (48, minute(4)))
        # The rate goes up between two increments: only the second one has the new price.
        accepted(arm, (4, 4, 20))
        increment(arm, minute(4), minute(8), (96, minute(8)))
        # Observed before a posting and accepted after it: the old rate holds until the acceptance.
        accepted(arm, (10, 14, 30))
        increment(arm, minute(8), minute(12), (96, minute(12)))
        state = increment(arm, minute(12), minute(16), (48, minute(14)), (72, minute(16)))
        observed = [at(e['rate_observed_at']) for e in state['ledger'] if e['kind'] == 'usage_debit'][-2:]
        assert observed == [minute(4), minute(10)], ('the ledger keeps the time of the observation', observed)
        # The rate goes down: smaller debits, and never one that gives something back.
        accepted(arm, (18, 18, 5))
        increment(arm, minute(16), minute(20), (72, minute(18)), (12, minute(20)))
        # The clamp: 241 seconds cost 24.1 satoshis and 20 are reserved. The credit is that of the whole 25.
        end = minute(24) + timedelta(seconds=1)
        state = increment(arm, minute(20), end, (20, end), reserved=20)
        (loss,) = state['deficiencies']
        assert (loss['cause'], loss['clamped_sats']) == ('clamp_overflow', 5) and set(credits(state).values()) == {Fraction(9, 10)}, state
        increment(arm, end, end + timedelta(seconds=9), credit='9/10')

        # A move that this process accepted itself, a kill before the tick, and another price at the restart.
        arm = a['killed']
        ran = lambda: [e for e in events(w.engine, 'rate_pass') if e['currency'] == arm.currency]
        shows = lambda price: any(e['window_rate'] == [price, 1] for e in ran())
        feed(w, arm.currency, window=3)
        hold.touch()
        quote(w, **{arm.currency: 100})
        w.start_engine()
        eventually(lambda: shows(100))
        quote(w, **{arm.currency: 200})
        eventually(lambda: shows(200))
        seen = len(ran())
        eventually(lambda: len(ran()) >= seen + 3)
        w.engine.kill()
        w.engine.wait(timeout=5)
        killed = at(h.sql("SELECT to_json(clock_timestamp())#>>'{}'"))
        kept = [(at(moment), Fraction(num, den)) for moment, num, den in json.loads(h.sql(f"""SELECT jsonb_agg(jsonb_build_array(accepted_at,window_rate_num,window_rate_den)
            ORDER BY acceptance_order) FROM provisiond.rate_observations WHERE currency='{arm.currency}' AND window_rate_num IS NOT NULL"""))]
        begun, moved = kept[0][0], next(moment for moment, price in kept if price == 200)
        assert kept[0][1] == 100 and kept[-1][1] == 200 and begun < moved < killed, kept
        quote(w, **{arm.currency: 300})
        w.start_engine()
        eventually(lambda: shows(300))
        w.stop_engine()
        before = meter(w, arm.op, begun, killed, reserved=20_000)
        hold.unlink()
        w.start_engine()
        state = eventually(lambda: (lambda s: s if max(at(m['high_water_mark']) for m in s['meter']) == killed else None)(operation_state(w, arm.op)))
        ends = [moment for moment, _ in kept[1:]] + [killed]
        costs = [(end, seconds(start, end) * price / 50) for (start, price), end in zip(kept, ends)]
        entries = [e for e in state['ledger'] if e['kind'] == 'usage_debit'][len([e for e in before['ledger'] if e['kind'] == 'usage_debit']):]
        for until in (moved, killed):
            spent = -sum(e['amount_sats'] for e in entries if at(e['increment_end']) <= until)
            assert spent == ceil(sum(cost for end, cost in costs if end <= until)), (until, entries, costs)
        w.stop_engine()
        configure(w)
        h.event('w6_rate_moves', kept=[[str(moment), str(price)] for moment, price in kept], killed=str(killed), charged=[-e['amount_sats'] for e in entries])


# CNF-298 (OVR-17): a statement that only this component of the engine sends.
LEDGER = dict(meter='FROM provisiond.meter_schedule', rates='INSERT INTO provisiond.rate_observations',
              solvency='UPDATE provisiond.funding_health SET solvency_halt=')
SENT = dict(LEDGER, runways='ORDER BY m.runway_derived_at', exhaustion='FROM provisiond.exhausted_machines', outage_bound='FROM provisiond.outage_bound_machines',
            listing='INSERT INTO provisiond.offer_listings')
TRACED = dict(accounts='account_pass_complete', resolution='resolution_sweep_complete')


def fleet(w):
    """CNF-298: every periodic component beside a full worker set, over more machines than one batch of 32."""
    size, workers = 36, 3
    tenant = funded(w, 'pools-fleet', 2_000_000)
    if w.engine is None:
        w.start_engine()
    ids = machines(w, tenant, size)
    w.stop_engine()
    price = w.h.sql("SELECT (value->>'rate_num')||'/'||(value->>'rate_den') FROM provisiond.current_rates WHERE currency='USD'")
    configure(w, dict(sources=SOURCES, cadence_seconds=1, currencies={'USD': dict(window_seconds=86400, quorum=3, minor_scale=2, haircut_bps=0)}),
              channel_balance_treatment='face_value', listing_refresh_seconds=2, rederivation_seconds=2)
    w.h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{\"call_seconds\":60}'")
    w.restart_api(json.loads(w.parameters.read_text()))
    quote(w, USD=price)
    w.rail_holdings(10_000_000)
    # OPS-15: one interrupted refresh for each machine, which the startup pass ends in more than one batch.
    w.h.sql(f"""INSERT INTO provisiond.operations(tenant_id,idempotency_key,kind,status,machine_id,provider_account,request_summary,correlation_id)
        SELECT tenant_id,'fleet-'||id,'refresh','running',id,provider_account,'{{"kind":"refresh"}}','fleet' FROM provisiond.machines WHERE id IN ({','.join(f"'{i}'" for i in ids)})""")
    hold = w.h.root / 'provider/hold-after-create'
    hold.touch()
    marker = len(w.h.events)
    try:
        creates = [w.request('POST', '/v1/machines', w.create_body(tenant), tenant, f'pools-fleet-{n}', status=202)['id'] for n in range(workers)]
        w.start_engine(dict(PROVISIOND_WORKERS=str(workers)))
        eventually(lambda: {e.get('command') for e in w.external()['events'] if e['stage'] == 'resource_created'} >= set(creates))
        held, traced = len(w.h.events), len(trace_events(w.engine.log))
        w.h.sql(f"""UPDATE provisiond.meter_totals SET high_water_mark=high_water_mark-interval '2 hours'
            WHERE subject_id IN ({','.join(f"'{i}'" for i in ids)})""")
        sessions = lambda name: {e['session'] for e in w.events(name, 'session_admitted')}
        sent = lambda since, names: {name: {e['session'] for e in transmitted(w, since, SENT[name])} for name in names}
        charged = lambda: sum(e['machines'] for e in trace_events(w.engine.log) if e.get('event') == 'meter_pass_complete')

        def missing():
            passed = {e.get('event') for e in trace_events(w.engine.log)[traced:]}
            return [*(name for name, users in sent(held, SENT).items() if not users), *(set(TRACED.values()) - passed), *['charges'] * (charged() < size)]
        # One pass of the runways takes a transaction for each machine, all in turn, before the cancellations.
        within(lambda: not missing(), 90)
        assert not missing(), (missing(), charged())
        assert all(w.status(op) == 'running' for op in creates), 'every worker is still busy'
        seen, api = sent(marker, SENT), sessions('api')
        assert all(users <= sessions('engine') for users in seen.values()) and not any(seen[name] & api for name in LEDGER), (
            'the API runs no component of the ledger', seen, api)
        whole = trace_events(w.engine.log)
        assert not [e for e in whole if e.get('event') == 'pool_checkout_waiting'], 'a component waited for a connection'
        assert w.h.sql("SELECT count(*) FROM provisiond.operations WHERE correlation_id='fleet' AND status='failed'") == str(size)
        assert w.engine.poll() is None and 'already owns transaction' not in w.engine.error.read_text()
        w.h.event('pool_fleet_observed', machines=size, workers=workers, components=sorted([*SENT, *TRACED]), api_sessions=len(api))
    finally:
        hold.unlink()
    for op in creates:
        w.wait_status(op, 'succeeded')


@contextmanager
def venue_stand_in(w):
    """Three venues on one loopback port, each with its own form of reply. `trades` holds the price that each
    gives, and `last` the time of a trade that no newer one follows."""
    trades, last = dict(kraken='45010.00000', bitvavo='45000', binance='44990.25000000'), {}

    class Venue(BaseHTTPRequestHandler):
        def do_GET(self):
            name = next(n for n, path in dict(kraken='/0/public/Trades?pair=XBTEUR', bitvavo='/v2/BTC-EUR/trades?',
                                              binance='/api/v3/trades?symbol=BTCEUR').items() if self.path.startswith(path))
            at, price = last.get(name, time.time_ns() // 10**6), trades[name]
            body = dict(kraken='{"error":[],"result":{"XXBTZEUR":[["%s","0.0002",%d.%03d,"b","l","",7]],"last":"1"}}' % (price, at // 1000, at % 1000),
                        bitvavo=json.dumps([dict(id='7', timestamp=at, amount='0.001', price=price, side='buy')]),
                        binance=json.dumps([dict(id=7, price=price, qty='0.001', time=at, isBuyerMaker=False)]))[name].encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    port = w.h.ports[8]
    w.h.release_port(port)
    server = ThreadingHTTPServer(('127.0.0.1', port), Venue)
    Thread(target=server.serve_forever, daemon=True).start()
    (w.control / 'rates').mkdir(exist_ok=True)
    publish_control(w.control / 'rates/venues', f'http://127.0.0.1:{port}')
    try:
        yield trades, last
    finally:
        server.shutdown()
        server.server_close()


def venues(w):
    """LDG-58/59/60/61/64: three venues price a machine sold in euros. One stops trading, then one answers
    nonsense. Sales stop both times and return, and the machine is metered right through."""
    from w6 import operation_state
    from w6_extension import mark, usage
    with venue_stand_in(w) as (trades, last), fifth(w):
        w.stop_engine()
        w.stop_api()
        configure(w, dict(sources=list(trades), staleness_seconds=5, deviation_band_bps=200, cadence_seconds=1,
                          currencies=dict(EUR=dict(window_seconds=3600, quorum=3, minor_scale=2, haircut_bps=100))))
        w.offer = dict(w.offer, currency='EUR')
        w.provider_control(offers={a: [w.offer] for a in ('sim-a', 'sim-b')})
        w.h.sql(f"UPDATE provisiond.offer_listings SET offers='{json.dumps([w.offer])}'")
        w.launch_api()
        (w.control / 'hold-meter').touch()
        w.start_engine()
        shown = lambda: events(w.engine, 'rate_pass')[-1]
        eventually(lambda: any(e['window_rate'] for e in events(w.engine, 'rate_pass')))
        tenant = funded(w, 'venues', 1_000_000)
        (machine,) = machines(w, tenant, 1)
        op = w.h.sql(f"SELECT id FROM provisiond.operations WHERE machine_id='{machine}'")
        start = mark(operation_state(w, op))
        (w.control / 'hold-meter').unlink()
        good = eventually(lambda: (lambda e: e if e['accepted'] else None)(shown()))
        assert (good['median'], good['observation']) == ('45000.00', dict(source='bitvavo', price=[10**6, 45000])), good
        assert [(q['source'], q['price'], q['left_out']) for q in good['quotes']] == [
            ('kraken', '45010.00', None), ('bitvavo', '45000.00', None), ('binance', '44990.25', None)], good
        body = dict(w.create_body(tenant), runway_seconds=600, max_commitment_sats=1_000_000)

        def left_out(source, why, excluded):
            """Sales stop at the bound of what was accepted last, and not before."""
            seen = eventually(lambda: (lambda e: e if e['excluded'] else None)(shown()))
            assert not seen['accepted'] and seen['excluded'] == [[source, excluded]], seen
            assert {q['source']: q['left_out'] for q in seen['quotes'] if q['left_out']} == {source: why}, seen
            eventually(lambda: outages(w, machine) and outages(w, machine)[-1][1] is None)
            error = w.request('POST', '/v1/machines', body, tenant, f'venues-{why}', status=503)['error']
            assert (error['kind'], error['details']['gate']) == ('halted', 'rate_unavailable'), error

        def returned(count):
            eventually(lambda: shown()['accepted'])
            eventually(lambda: [end is not None for _, end, _ in outages(w, machine)] == [True] * count)
            w.wait_status(w.request('POST', '/v1/machines', body, tenant, f'venues-returned-{count}', status=202)['id'], 'succeeded')

        last['kraken'] = time.time_ns() // 10**6
        left_out('kraken', 'stale', 'stale')
        assert shown()['quotes'][0]['age_ms'] >= 5000, 'the operator sees how old the last trade is'
        last.clear()
        returned(1)
        trades['bitvavo'] = '0'
        left_out('bitvavo', 'no_usable_price', 'silent')
        trades['bitvavo'] = '45000'
        returned(2)
        charged_after = mark(operation_state(w, op))
        eventually(lambda: mark(operation_state(w, op)) > charged_after)
        w.stop_engine()
        # LDG-38/64: every second is either charged at the one rate there was, or absorbed, and none is both.
        state = operation_state(w, op)
        absorbed = sum(seconds(since, until) for since, until, _ in outages(w, machine))
        billed = seconds(start, mark(state)) - absorbed
        rate = Fraction(72, 3600) * Fraction(10**6, 45000) * Fraction(101, 100)
        assert absorbed > 0 and -sum(e['amount_sats'] for e in usage(state)) == ceil(billed * rate), (billed, absorbed, usage(state))
        assert {(e['rate_num'], e['rate_den'], e['haircut_bps']) for e in usage(state)} == {(10**6, 45000, 100)}
        w.h.event('w6_venue_rates', absorbed=str(absorbed), billed=str(billed))
        configure(w)


RATE_CASES = dict(w6_venue_rates=venues, w6_fleet=fleet, w6_rate_moves=moves, w6_late_no_rate=late, w6_rate_replay=replay, w6_rate_passes=passes, w6_outage_worker=worker, w6_outage_grace=grace, w6_runway_rate=runway)
