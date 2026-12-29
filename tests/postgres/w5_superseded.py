"""CNF-367, OPS-50: a superseded engine commits nothing more, whichever write comes first.

Each path runs alone in the probe. A run that nothing disturbs shows its transactions. Each kind of them is then
refused in a run of its own: the generation moves on while the first statement of that transaction is on its way."""
from datetime import datetime, timedelta, timezone
import json
import re

from harness import eventually
from w5 import admit, began

FIRST = 'FOR SHARE /* OPS-50 first statement */'
WRITE = re.compile(r'(INSERT INTO|UPDATE|DELETE FROM) provisiond\.(\w+)')
# The read that licenses the deletion of a key writes nothing.
LICENCE = re.compile(r'(temporary_key_ids)')
TABLES = """SELECT string_agg(t||md5(query_to_xml('SELECT * FROM provisiond.'||t||' x ORDER BY x::text',true,true,'')::text),' ' ORDER BY t)
    FROM (SELECT table_name AS t FROM information_schema.tables WHERE table_schema='provisiond' AND table_type='BASE TABLE') s"""


def transactions(events):
    """What each transaction of an engine writes, in the order in which their first statements were sent."""
    found, latest = [], {}
    for e in events:
        if e['event'] == 'send_requested':
            if FIRST in e['query']:
                latest[e['session']] = set()
                found.append(latest[e['session']])
            elif e['session'] in latest:
                latest[e['session']].update(' '.join(m) for m in WRITE.findall(e['query']))
                latest[e['session']].update('licence ' + name for name in LICENCE.findall(e['query']))
    return [frozenset(t) for t in found]


def superseded(w):
    from core import core_probe
    from w6 import create, deletion
    from w6_rates import SOURCES, quote
    from workflow import PARAMETERS, RATES
    h = w.h
    h.run(['cargo', 'build', '--example', 'core-probe', '--features', 'store-test-hooks', '--locked'], timeout=120)
    number = iter(range(1000))
    h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{"temporary_keys":true}'""")
    w.restart_api()
    w.stop_engine()
    fresh = lambda: f'superseded-{next(number)}'
    tenant, _, machine = create(w, fresh())
    account = tenant['account']

    def lost():
        """A create whose order went through and whose reply did not arrive, and a tenant without an account."""
        w.provider_control(mode='drop_reply')
        op = admit(w, fresh())[2]
        w.start_engine()
        w.wait_status(op, 'needs_reconciliation')
        w.stop_engine()
        w.provider_control(mode='normal')
        order = [e['stage'] for e in w.external()['events']
                 if e.get('command') == op and e.get('path') == '/order']
        assert {'resource_created', 'reply_dropped'} <= set(order), order
        # PRV-36: the accumulated visibility window can be longer than the descriptor.
        h.sql(f"""UPDATE provisiond.operations o SET mutation_wait_ended_at=clock_timestamp()-
            (GREATEST((a.descriptor->>'negative_seconds')::numeric,
                      (a.descriptor->>'visibility_seconds')::numeric,
                      COALESCE((SELECT max(extract(epoch FROM p.observed_at-p.dispatched_at))
                                FROM provisiond.provider_observations p
                                WHERE p.provider_account=o.provider_account),0))+1)*interval '1 second'
            FROM provisiond.provider_accounts a WHERE a.account=o.provider_account AND o.id='{op}'""")
        h.sql(f"DELETE FROM provisiond.tenant_provider_accounts WHERE tenant_id='{tenant['tenant_id']}'")

    def interrupted():
        admit(w, fresh())
        p = probe()
        p.command('engine_start')
        p.command('claim')
        p.finish()

    def due():
        start = datetime.now(timezone.utc) - timedelta(hours=1)
        h.sql(f"""UPDATE provisiond.meter_totals SET billing_period='{start:%Y-%m}',high_water_mark='{start.isoformat()}' WHERE subject_id='{machine}'""")

    def exhausted():
        spent = create(w, fresh())[2]
        h.sql(f"UPDATE provisiond.machines SET runway_until=clock_timestamp() WHERE id='{spent}'")

    def aged():
        """The listing is due again, however soon this run follows the one before."""
        h.sql("UPDATE provisiond.offer_listings SET read_at=read_at-interval '1 minute'")

    def leaving():
        owner, _, old = create(w, fresh())
        deletion(w, owner, old, fresh())

    def bought():
        """Its key is still registered: only the account's pass deletes it."""
        op = admit(w, fresh())[2]
        p = probe()
        p.command('engine_start')
        p.send('dispatch_provider')
        w.wait_status(op, 'succeeded')
        p.command('wait_records', ok=None)
        p.finish()

    def priced():
        currencies = dict(RATES['currencies'], TTZ=RATES['currencies']['USD'])
        w.parameters.write_text(json.dumps(dict(PARAMETERS, rates=dict(RATES, sources=SOURCES, cadence_seconds=1, currencies=currencies))))
        quote(w, TTZ=10)

    def settled(unfinished):
        """The window of an account is its longest lag so far, over every case before this one: no read waits for it."""
        h.sql("""UPDATE provisiond.operations SET mutation_wait_ended_at=mutation_wait_ended_at-interval '1 hour'
            WHERE status='needs_reconciliation' AND mutation_wait_ended_at>clock_timestamp()-interval '1 hour'""")
        return h.sql(f"SELECT count(*) FROM provisiond.operations WHERE status IN ({unfinished})") == '0'

    def probe():
        return core_probe(h, PROVISIOND_LOCAL_PARAMETERS=str(w.parameters), PROVISIOND_TEST_CONTROL=str(w.control))

    def run(prepare, command, wanted, refused=None):
        """One run of a path. With `refused`, that transaction meets another generation."""
        h.event('superseded_path_run', path=command, transaction=refused)
        prepare()
        p = probe()
        if command != 'engine_start':
            p.command('engine_start')
            p.command('dispatcher')
        gates = [h.proxy.arm(FIRST, 'send') for _ in range(0 if refused is None else refused + 1)]
        marker, answered = len(h.events), len(p.events)
        p.send(command)
        if refused is None:
            ended = 'settlement_finished' if command == 'dispatch_provider' else 'result'
            eventually(lambda: any(e['event'] == ended for e in p.events[answered:]) if command != 'pass rates'
                       else wanted <= set().union(*transactions(h.events[marker:])))
            missing = wanted - set().union(*transactions(h.events[marker:]))
            assert not missing, (command, missing, transactions(h.events[marker:]))
            p.p.kill()
            p.p.wait(timeout=5)
            p.finished = True
            return transactions(h.events[marker:])
        for gate in gates[:-1]:
            gate.wait()
            gate.release()
        gates[-1].wait()
        h.sql('UPDATE provisiond.startup_generation SET generation=gen_random_uuid()')
        before, marker, calls = h.sql(TABLES), len(h.events), len(w.external()['events'])
        gates[-1].release()
        eventually(lambda: any(e['event'] == 'engine_superseded' for e in p.events))
        try:
            p.send('owners')  # The probe leaves at its next command at the latest.
        except BrokenPipeError:
            pass
        assert p.p.wait(timeout=5) == 71
        p.expected_status = 71
        p.finish()
        assert h.sql(TABLES) == before, 'a superseded engine committed a write'
        checks = [e for e in p.events if e['event'] in ('generation_checked', 'engine_superseded', 'whole_transaction_retry')]
        assert checks[-1]['event'] == 'engine_superseded' and not began(w, marker)[0], 'a superseded engine began again'
        assert not any(e['event'] == 'whole_transaction_retry' for e in checks), checks
        assert 'engine superseded' in p.stderr_path.read_text()
        assert len(w.external()['events']) == calls, 'a superseded engine asked the provider'

    nothing = lambda: None
    paths = [
        ('engine_start', interrupted, {'UPDATE operations', 'UPDATE commitments'}),
        ('dispatch_provider', leaving, {'UPDATE operations', 'UPDATE episodes', 'UPDATE machines'}),
        ('pass meter', due, {'INSERT INTO ledger_entries'}),
        ('pass runways', nothing, {'UPDATE machines'}),
        ('pass cancellations', exhausted, {'INSERT INTO operations'}),
        ('pass operations', lost, {'UPDATE operations', 'INSERT INTO machines', 'INSERT INTO tenant_provider_accounts'}),
        ('pass account ' + account, bought, {'UPDATE machines'}),
        ('pass alarms', lambda: h.sql(f"INSERT INTO provisiond.alarm_episodes(name,subject,details) VALUES('meter_late','{fresh()}','{{}}')"),
         {'INSERT INTO alarm_episodes', 'UPDATE alarm_episodes'}),
        ('listing_refresh 1', aged, {'INSERT INTO offer_listings'}),
        # From here on a create that is refused between its licence and its order stays open for an operator.
        ('dispatch_provider', lambda: admit(w, fresh()), {'UPDATE operations', 'INSERT INTO ledger_entries', 'INSERT INTO machines'}),
        ('pass rates', priced, {'INSERT INTO rate_observations'}),
    ]
    shown = []
    for command, prepare, wanted in paths:
        found = run(prepare, command, wanted)
        shown.append([command, [sorted(t) for t in found]])
        for kind in sorted(set(filter(None, found)), key=found.index):
            # The engine itself ends what the run before left open.
            unfinished = "'queued','running'" + ('' if (command, prepare) in [path[:2] for path in paths[-2:]] else ",'needs_reconciliation'")
            w.start_engine()
            eventually(lambda: settled(unfinished))
            w.stop_engine()
            run(prepare, command, wanted, found.index(kind))
    h.event('w5_causal_trace', scenario=w.case, seen=shown)


CASES = dict(w5_superseded=superseded)
