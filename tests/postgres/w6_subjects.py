"""STO-60, LDG-37, LDG-13, PRV-13e, OPS-27/32/33: what one account's provider sends, or one machine's or
operation's record, stops nothing for the others. The operator hears of it once, until it works again."""
from contextlib import contextmanager
import json

from harness import eventually
from w5 import events, orders, snapshot
from w6_extension import at, buy, priced
from workflow import PARAMETERS

SKIPPED = 'subject_skipped'
OPEN = f"SELECT count(*) FROM provisiond.alarm_episodes WHERE name='{SKIPPED}'"


def alarmed(w):
    """The subject of each alarm line that any engine of this case wrote."""
    lines = [json.loads(line) for p in w.children if getattr(p, 'name', None) == 'engine'
             for line in p.error.read_text().splitlines() if line.startswith('{')]
    return [f"{e['details']['pass']}/{e['details']['subject']}" for e in lines if e.get('name') == SKIPPED]


def running(w, check, seconds=20):
    """`check` holds while the engine still runs."""
    def step():
        assert w.engine.poll() is None, 'the engine ended: '+w.engine.error.read_text()[-600:]
        return check()
    return eventually(step, seconds)


def mark(w, machine):
    return at(w.h.sql(f"SELECT max(high_water_mark) FROM provisiond.meter_totals WHERE subject_id='{machine}'"))


def metered(w, machine):
    before = mark(w, machine)
    running(w, lambda: mark(w, machine) > before)


def settings(w, rederivation=2):
    w.parameters.write_text(json.dumps(dict(PARAMETERS, listing_refresh_seconds=2, rederivation_seconds=rederivation)))


def reads(w, event, account='sim-b'):
    return len([e for e in events(w.engine, event) if e['provider_account'] == account])


def bad_offer(w):
    """STO-60: a listing with a character that the store cannot hold is a failed read of one account."""
    from w6 import deletion
    settings(w)
    with priced(w):
        w.start_engine()
        tenant, _, machine = buy(w, 'beside-a-bad-offer')
        other = 'sim-b' if tenant['account'] == 'sim-a' else 'sim-a'
        stored = lambda: w.h.sql(f"SELECT offers->0->>'name' FROM provisiond.offer_listings WHERE provider_account='{other}'")
        name = stored()
        offers = lambda text: w.provider_control(offers={tenant['account']: [w.offer], other: [dict(w.offer, name=text)]})
        offers('a name\0with a character that jsonb refuses')
        failures = lambda: reads(w, 'offer_listing_read_failed', other)
        running(w, lambda: failures() >= 2)
        running(w, lambda: alarmed(w))
        metered(w, machine)
        # A restart reads the same listing first, and changes nothing.
        w.stop_engine()
        w.start_engine()
        running(w, lambda: failures() >= 2)
        metered(w, machine)
        w.wait_status(deletion(w, tenant, machine, 'beside-a-bad-offer'), 'succeeded')
        assert w.engine.poll() is None and stored() == name
        assert alarmed(w) == [f'offers/{other}'], alarmed(w)
        # The provider mends its listing: it is published, and the condition ends.
        offers('mended')
        running(w, lambda: stored() == 'mended' and w.h.sql(OPEN) == '0')
        w.stop_engine()


@contextmanager
def refused(w, table, when, column, value, code='22003'):
    """PostgreSQL refuses every write of one subject's row, as it refuses a value it cannot hold."""
    w.h.sql(f"""CREATE FUNCTION public.refuse_subject() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
            IF NEW.{column}::text='{value}' THEN RAISE EXCEPTION 'fixture data error' USING ERRCODE='{code}'; END IF;
            RETURN NEW; END $$;
        CREATE TRIGGER refuse_subject BEFORE {when} ON provisiond.{table} FOR EACH ROW EXECUTE FUNCTION public.refuse_subject()""")
    try:
        yield
    finally:
        w.h.sql('DROP FUNCTION public.refuse_subject() CASCADE')


def bad_subject(w):
    """Each loop goes on past one subject whose record cannot be written, and works on it again afterwards."""
    settings(w)
    with priced(w):
        w.start_engine()
        tenant, _, bad = buy(w, 'bad-subject', sats=20_000)
        _, _, good = buy(w, 'good-subject')
        expected = []

        @contextmanager
        def skipped(name, subject, *fault, arrange=lambda: None):
            """One line however often it fails, and one more only after it has worked in between."""
            with refused(w, *fault):
                arrange()
                expected.append(f'{name}/{subject}')
                running(w, lambda: alarmed(w) == expected)
                metered(w, good)
                yield
                assert alarmed(w) == expected, alarmed(w)
            running(w, lambda: w.h.sql(OPEN) == '0')

        # OPS-32: the first condition is stored while an alarm pass is between its two reads.
        gate = w.h.proxy.arm('WITH current AS (SELECT DISTINCT ON (name,subject)', 'send')
        gate.wait()
        w.h.sql(f"""INSERT INTO provisiond.alarm_episodes(name,subject,details)
            VALUES('{SKIPPED}','metering/{bad}','{json.dumps({'pass': 'metering', 'subject': bad})}')""")
        gate.release()
        for _ in range(2):
            with skipped('metering', bad, 'meter_totals', 'INSERT OR UPDATE', 'subject_id', bad):
                behind = mark(w, bad)
                # A restart neither repeats the line nor forgets the condition.
                w.stop_engine()
                w.start_engine()
                metered(w, good)
                assert mark(w, bad) == behind
            running(w, lambda: mark(w, bad) > behind)
        derived = lambda machine: at(w.h.sql(f"SELECT runway_derived_at FROM provisiond.machines WHERE id='{machine}'"))
        with skipped('runway', bad, 'machines', 'UPDATE OF runway_until', 'id', bad):
            old, other = derived(bad), derived(good)
            running(w, lambda: derived(good) > other)
            assert derived(bad) == old
        observed = lambda machine: at(w.h.sql(f"SELECT state_observed_at FROM provisiond.machines WHERE id='{machine}'"))
        with skipped('observation', bad, 'machines', 'UPDATE OF state', 'id', bad):
            old, other = observed(bad), observed(good)
            running(w, lambda: observed(good) > other)
            assert observed(bad) == old
        # OPS-27: two creates whose replies were lost. One of them cannot be settled.
        hold = w.control/'hold-resolution-sweep'
        hold.touch()
        w.provider_control(mode='drop_reply')
        body = dict(w.create_body(tenant), max_commitment_sats=1_000_000)
        stuck, other = (w.request('POST', '/v1/machines', body, tenant, key, status=202)['id'] for key in ('lost-stuck', 'lost-other'))
        for op in (stuck, other):
            w.wait_status(op, 'needs_reconciliation')
        w.provider_control(mode='normal')
        with skipped('resolution', stuck, 'operations', 'UPDATE', 'id', stuck, arrange=hold.unlink):
            assert w.status(stuck) == 'needs_reconciliation'
            running(w, lambda: w.status(other) == 'succeeded')
        running(w, lambda: w.status(stuck) == 'succeeded')
        # OPS-11: the machine is made, and the store refuses the row that would attach it. The create waits
        # with its reservation, nothing is bought again, and it is settled as soon as it can be.
        with refused(w, 'machines', 'INSERT', 'tenant_id', tenant['tenant_id']):
            unattached = w.request('POST', '/v1/machines', body, tenant, 'unattached', status=202)['id']
            expected.append('resolution/'+unattached)
            running(w, lambda: alarmed(w) == expected)
            details = w.request('GET', '/v1/operations/'+unattached, tenant=tenant)['error']['details']
            assert details['attempted'] == 'create_machine' and details['provider_identifiers']['get'], details
            state = snapshot(w, unattached)
            assert (state['operation']['status'], state['commitment']['state']) == ('needs_reconciliation', 'open'), state
            metered(w, good)
        running(w, lambda: w.status(unattached) == 'succeeded')
        assert len(orders(w, unattached)) == 1
        # LDG-13: the cancellation that was skipped is made once it can be.
        cancelled = lambda machine: w.h.sql(f"SELECT count(*) FROM provisiond.operations WHERE machine_id='{machine}' AND kind='delete'") == '1'
        settings(w, rederivation=3600)
        w.stop_engine()
        w.start_engine()
        exhaust = f"UPDATE provisiond.machines SET runway_until=clock_timestamp()-interval '1 second' WHERE id='{bad}'"
        with skipped('exhausted', bad, 'operations', 'INSERT', 'machine_id', bad, arrange=lambda: w.h.sql(exhaust)):
            assert not cancelled(bad)
        running(w, lambda: cancelled(bad))
        # LDG-13, PRV-13e: a provider that does not answer a resolution read delays no cancellation.
        machine = w.h.sql(f"SELECT machine_id FROM provisiond.operations WHERE id='{other}'")
        hold = w.control/'hold-provider-read'
        hold.touch()
        eventually(lambda: any(e['hold'] == hold.name for e in events(w.engine, 'test_held')))
        w.h.sql(f"UPDATE provisiond.machines SET runway_until=clock_timestamp()-interval '1 second' WHERE id='{machine}'")
        running(w, lambda: cancelled(machine))
        hold.unlink()
        # What is not one subject's data still ends the engine: here, a lock that is not available.
        with refused(w, 'meter_totals', 'INSERT OR UPDATE', 'subject_id', good, code='55P03'):
            eventually(lambda: w.engine.poll() is not None)
        assert alarmed(w) == expected, alarmed(w)


SUBJECTS = dict(w6_bad_offer=bad_offer, w6_bad_subject=bad_subject)
