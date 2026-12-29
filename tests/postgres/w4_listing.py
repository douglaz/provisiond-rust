"""OPS-51, STO-60, PRV-41, OVR-19, STO-55 (pvr-e0vd, D-94): the engine's offer-listing refresh.

The real engine reads every account declaring `list_offers` through the simulator's List offers and
publishes each successful read to `provisiond.offer_listings`. These cases observe it from outside:
the rows read through the harness's own database session, the calls the provider simulator
journalled (a refresh read carries no operation), the replies of the API and the lines the engine
printed. Short listing ages and refresh intervals are set through the profile, as a deployment would.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from workflow import PARAMETERS, RATES
from w4_regressions import funded
from w4_pools import engine_probe, finish_probe, hold_commit, RECONCILIATION_FIRST

ACCOUNTS = ('sim-a', 'sim-b')


def within(check, seconds):
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value or time.monotonic() >= end:
            return value
        time.sleep(.05)


def profile(w, age, refresh):
    """The API and the next engine read the same profile file."""
    w.restart_api(dict(PARAMETERS, listing_age_seconds=age, listing_refresh_seconds=refresh))


def restore(w):
    """Leave the fixture's state for later cases: its profile, healthy accounts, no provider fault,
    the fixture offer listed by the simulator and stored fresh, and no engine running."""
    w.stop_engine()
    w.provider_control(offers={a: [w.offer] for a in ACCOUNTS}, authentication_fault=None)
    w.h.sql("UPDATE provisiond.provider_account_status SET status='healthy' WHERE provider_account IN ('sim-a','sim-b')")
    for account in ACCOUNTS:
        w.h.sql("INSERT INTO provisiond.offer_listings VALUES('%s','%s',clock_timestamp()) ON CONFLICT(provider_account) "
                "DO UPDATE SET offers=EXCLUDED.offers,read_at=EXCLUDED.read_at" % (account, json.dumps([w.offer])))
    w.restart_api()


def rows(w):
    """account -> (read_at as epoch seconds, offers), read by the harness's own session."""
    value = json.loads(w.h.sql("SELECT COALESCE(jsonb_object_agg(provider_account,jsonb_build_array(extract(epoch FROM read_at),offers)),'{}')::text "
                               "FROM provisiond.offer_listings"))
    return {k: (float(v[0]), v[1]) for k, v in value.items()}


def clock(w):
    return float(w.h.sql('SELECT extract(epoch FROM clock_timestamp())'))


def reads(w, marker, account=None, stage='request_received'):
    """List offers calls the simulator journalled after marker that carry no operation: the refresh's."""
    return [e for e in w.external()['events'][marker:] if e.get('path') == '/offers' and e.get('command') is None
            and e['stage'] == stage and (account is None or e.get('account') == account)]


def since(w, name, marker):
    """The engine lines named name printed after marker (a count of them taken earlier)."""
    return w.events('engine', name)[marker:]


def listing_accounts(w):
    """Precondition of every case: the fixture's two accounts declare list_offers. In the whole phase an
    earlier case leaves another listing account (`sim-secret-error`, its credential stopped); the cases
    observe the fixture's two only."""
    found = w.h.sql("SELECT string_agg(account,',' ORDER BY account) FROM provisiond.provider_accounts "
                    "WHERE descriptor->'capabilities' ? 'list_offers'").split(',')
    w.h.event('listing_accounts_observed', accounts=found)
    assert set(ACCOUNTS) <= set(found), f'the fixture\'s accounts must declare list_offers: {found}'


def checked(failed, ok, message):
    if not ok:
        failed.append(message)
    return ok


def fresh_service(w):
    # pvr-e0vd's acceptance: with nothing written to the listing table by the test, creates are
    # admitted from the engine's start and still after more than the listing age.
    age, refresh = 6, 4
    w.stop_engine()
    listing_accounts(w)
    t = funded(w, 'listing-fresh')
    profile(w, age, refresh)
    w.provider_control(offers={a: [w.offer] for a in ACCOUNTS})
    # A fresh service: the table starts empty (the fixture's own rows are removed, nothing is written).
    w.h.sql('DELETE FROM provisiond.offer_listings')
    marker = len(w.external()['events'])
    started = clock(w)
    w.start_engine()
    first = within(lambda: (lambda r: r if all(a in r and r[a][0] > started for a in ACCOUNTS) else None)(rows(w)), refresh)
    w.h.event('listing_fresh_first_rows', rows=first, engine_started=started)
    assert first, 'every listing account must have a row read after the engine started, within one refresh interval'
    assert all(first[a][1] == [w.offer] for a in ACCOUNTS), 'the published row must be the simulator\'s List offers result'
    created = w.request('POST', '/v1/machines', w.create_body(t), t, 'listing-fresh-first', status=202)
    # Sample the row past the listing age: read_at advances, with no gap over the interval.
    account = t['account']
    seen = [first[account][0]]
    while clock(w) - first[account][0] <= age + 1:
        current = rows(w)[account][0]
        if current != seen[-1]:
            seen.append(current)
        time.sleep(.1)
    gaps = [b - a for a, b in zip(seen, seen[1:])]
    w.h.event('listing_fresh_read_at_sampled', account=account, read_at=seen, gaps=gaps)
    assert len(seen) >= 3 and all(g > 0 for g in gaps), 'the stored read_at must advance while the service runs'
    assert max(gaps) <= refresh + 1, 'no gap between two published reads may exceed the refresh interval (1 s tolerance)'
    later = w.request('POST', '/v1/machines', w.create_body(t), t, 'listing-fresh-later', status=202)
    assert clock(w) - first[account][0] > age
    for op in (created['id'], later['id']):
        w.wait_status(op, 'succeeded')
    calls = {a: len(reads(w, marker, a)) for a in ACCOUNTS}
    w.h.event('listing_fresh_refresh_calls', calls=calls)
    assert all(n >= 3 for n in calls.values()), 'every listing account must be read repeatedly by the refresh pass'
    restore(w)
    w.h.results.append(dict(test='OPS-51-fresh-service-keeps-admitting', result='pass'))


def publication(w):
    # STO-60: a later read replaces the row; a read dispatched before the stored read_at does not;
    # a failed read leaves the row unchanged.
    age, refresh = 20, 10  # a read every 5 s
    w.stop_engine()
    listing_accounts(w)
    profile(w, age, refresh)
    not_replaced_mark = len(w.events('engine', 'offer_listing_not_replaced'))
    failed_mark = len(w.events('engine', 'offer_listing_read_failed'))
    listed = [dict(w.offer, recurring_price='0.02')]
    w.provider_control(offers={a: listed for a in ACCOUNTS})
    w.h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 hour'")
    failed = []
    marker = len(w.external()['events'])
    w.start_engine()
    replaced = within(lambda: (lambda r: r if all(r[a][1] == listed and r[a][0] > clock(w) - 5 for a in ACCOUNTS) else None)(rows(w)), 4)
    w.h.event('listing_later_read_replaced', rows=replaced)
    assert replaced, 'a successful read later than the stored one must replace the row'
    # A stored read_at in the future: the next read of sim-a is dispatched before it and must not replace it.
    future = [dict(w.offer, name='stored later than any read')]
    w.h.sql("UPDATE provisiond.offer_listings SET offers='%s',read_at=clock_timestamp()+interval '1 hour' WHERE provider_account='sim-a'" % json.dumps(future))
    kept = rows(w)['sim-a']
    marker = len(w.external()['events'])
    within(lambda: reads(w, marker, 'sim-a', 'read_only') and reads(w, marker, 'sim-b', 'read_only'), 7)
    time.sleep(.5)
    not_replaced = [e for e in since(w, 'offer_listing_not_replaced', not_replaced_mark) if e.get('provider_account') == 'sim-a']
    after = rows(w)
    w.h.event('listing_earlier_read_not_replaced', kept=kept, after=after, sim_a_reads=len(reads(w, marker, 'sim-a')),
              not_replaced=not_replaced)
    checked(failed, reads(w, marker, 'sim-a', 'read_only') and not_replaced, 'sim-a must be read while its stored read_at is later')
    checked(failed, after['sim-a'] == kept, 'a read dispatched before the stored read_at must leave the row unchanged')
    checked(failed, after['sim-b'][0] > replaced['sim-b'][0], 'the other account must still be replaced')
    w.h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 hour' WHERE provider_account='sim-a'")
    # A failed read: the simulator withholds one refresh read's reply past the 1 s read bound.
    before_fault = within(lambda: (lambda r: r if r['sim-a'][1] == listed and r['sim-a'][0] > clock(w) - 6 else None)(rows(w)), 7)
    checked(failed, before_fault, 'sim-a must be read again once its stored read_at is in the past')
    changed = [dict(w.offer, recurring_price='0.03')]
    marker = len(w.external()['events'])
    w.provider_control(offers={a: changed for a in ACCOUNTS}, deadline_delay=dict(operation=None, path='/offers', seconds=3))
    delayed = within(lambda: [e for e in w.external()['events'][marker:] if e['stage'] == 'deadline_delay_started'], 7)
    subject = delayed[0]['account'] if delayed else None
    before = rows(w).get(subject)
    failure = within(lambda: [e for e in since(w, 'offer_listing_read_failed', failed_mark) if e.get('provider_account') == subject], 3)
    unchanged = []
    if failure:
        # Until the subject's next read (a period after the failed one was dispatched), sample the row.
        end = time.monotonic() + 2.5
        while time.monotonic() < end:
            unchanged.append(rows(w)[subject] == before)
            time.sleep(.1)
    recovered = within(lambda: (lambda r: r if r[subject][1] == changed else None)(rows(w)), 6) if subject else None
    w.h.event('listing_failed_read_unchanged', subject=subject, before=before, failure=failure, samples=len(unchanged),
              all_unchanged=all(unchanged), recovered=recovered)
    checked(failed, failure and failure[-1].get('kind') == 'timeout' and failure[-1].get('row_unchanged') is True,
            'the withheld read must fail at the read bound')
    checked(failed, unchanged and all(unchanged), 'a failed read must leave the row unchanged')
    checked(failed, recovered and recovered[subject][0] > before[0], 'a later read must succeed and replace the row')
    # CNF-166: `read_at` is the instant of the dispatch. The reply is held for longer than the clocks can differ.
    hold = w.h.root / 'provider/hold-offers'
    marker = len(w.external()['events'])
    hold.touch()
    asked = within(lambda: reads(w, marker, stage='request_held'), 7)
    arrived = clock(w)
    time.sleep(.5)
    hold.unlink()
    account = asked[0]['account']
    stamped = within(lambda: (lambda r: r if r[account][0] > recovered[account][0] else None)(rows(w)), 7)
    w.h.event('listing_read_at_is_the_dispatch', account=account, arrived=arrived, rows=stamped)
    checked(failed, stamped and stamped[account][0] <= arrived, 'read_at must be the dispatch and not the reply or the publication')
    # CNF-166: two reads that end in reverse order. The product's own statement publishes the first read of
    # this case again, after the later ones. Without its condition it would replace the row.
    (statement,) = re.findall(r'"(INSERT INTO provisiond\.offer_listings[^"]*OPS-51 offer-listing publication \*/)"', Path('src/engine/listing.rs').read_text())
    condition = ' WHERE provisiond.offer_listings.read_at<EXCLUDED.read_at'
    assert statement.count(condition) == 1
    for n, value in enumerate((account, json.dumps(listed), datetime.fromtimestamp(replaced[account][0], timezone.utc).isoformat()), 1):
        statement = statement.replace(f'${n}', f"'{value}'")
    latest = rows(w)[account]
    late, unconditional = (w.h.sql(f'BEGIN;{text};ROLLBACK').splitlines().count(account) for text in (statement, statement.replace(condition, '')))
    w.h.sql(statement)
    after = rows(w)[account]
    w.h.event('listing_reads_ended_in_reverse', late=late, unconditional=unconditional, before=latest, after=after)
    checked(failed, (late, unconditional) == (0, 1), 'only the condition on read_at keeps the later read')
    checked(failed, after[0] >= latest[0] and after[1] == changed, 'the row must keep the later read, its read_at and its offers')
    restore(w)
    assert not failed, '; '.join(failed)
    w.h.results.append(dict(test='STO-60-publication-order-and-failed-read', result='pass'))


def authentication_stop(w):
    # PRV-41 via OPS-51: an account whose List offers fails authentication is not read again while
    # the stop holds, also after a restart; the other account keeps being read.
    age, refresh = 6, 2  # a read every second
    w.stop_engine()
    listing_accounts(w)
    profile(w, age, refresh)
    surfaced_mark = len(w.events('engine', 'provider_credentials_rejected'))
    skipped_mark = len(w.events('engine', 'offer_listing_read_skipped'))
    w.h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 hour'")
    w.provider_control(offers={a: [w.offer] for a in ACCOUNTS}, authentication_fault=dict(account='sim-a', path='/offers'))
    marker = len(w.external()['events'])
    w.start_engine()
    rejected = within(lambda: [e for e in w.external()['events'][marker:] if e['stage'] == 'authentication_rejected'
                               and e.get('account') == 'sim-a' and e.get('command') is None], 4)
    failed = []
    checked(failed, rejected, "sim-a's refresh read must be rejected for authentication")
    if rejected:
        after = w.external()['events'].index(rejected[0]) + 1
        b_read = rows(w)['sim-b'][0]
        time.sleep(3 * refresh + .5)  # three refresh intervals
        events = w.external()['events'][after:]
        a_calls = [e for e in events if e['stage'] == 'request_received' and e.get('account') == 'sim-a']
        b_calls = [e for e in events if e['stage'] == 'request_received' and e.get('account') == 'sim-b' and e.get('path') == '/offers']
        status = w.h.sql("SELECT status FROM provisiond.provider_account_status WHERE provider_account='sim-a'")
        surfaced = [e for e in since(w, 'provider_credentials_rejected', surfaced_mark)
                    if e.get('provider_account') == 'sim-a' and e.get('path') == '/offers']
        skipped = [e for e in since(w, 'offer_listing_read_skipped', skipped_mark) if e.get('provider_account') == 'sim-a']
        w.h.event('listing_authentication_stop', rejected=rejected, sim_a_calls=a_calls, sim_b_reads=len(b_calls), status=status,
                  surfaced=surfaced, skipped=len(skipped))
        checked(failed, not a_calls, 'no call may reach the stopped account after its rejection')
        checked(failed, len(b_calls) >= 3 and rows(w)['sim-b'][0] > b_read, 'the other account must keep being read and published')
        checked(failed, status == 'credentials_rejected' and surfaced and surfaced[0].get('scheduled_retry') is False,
                'the stop must be recorded durably and surfaced as for the other driver calls')
        checked(failed, len(skipped) >= 2, 'the pass must skip the stopped account on its schedule')
        # The durable stop holds across a restart, with the fault removed.
        w.stop_engine()
        w.provider_control(authentication_fault=None)
        restart = len(w.external()['events'])
        w.start_engine()
        time.sleep(2.5)
        events = w.external()['events'][restart:]
        a_calls = [e for e in events if e['stage'] == 'request_received' and e.get('account') == 'sim-a']
        b_calls = [e for e in events if e['stage'] == 'request_received' and e.get('account') == 'sim-b' and e.get('path') == '/offers']
        w.h.event('listing_authentication_stop_restart', sim_a_calls=a_calls, sim_b_reads=len(b_calls))
        checked(failed, not a_calls and b_calls, 'after a restart the stopped account must stay unread and the other read')
    restore(w)
    assert not failed, '; '.join(failed)
    w.h.results.append(dict(test='OPS-51-PRV-41-authentication-stop', result='pass'))


def setting(w):
    # OVR-19: the refresh interval is a stated value of the profile; none, zero, negative, not
    # finite, equal to and longer than the listing age are refused at startup before the lock. So is a
    # conversion haircut (PRV-13b) that is missing or negative.
    w.stop_engine()
    started_mark = len(w.events('engine', 'offer_listing_refresh_started'))
    generation = w.h.sql('SELECT generation FROM provisiond.startup_generation')
    without = {k: v for k, v in PARAMETERS.items() if k != 'listing_refresh_seconds'}
    def haircut(**stated):
        usd = {k: v for k, v in RATES['currencies']['USD'].items() if k != 'haircut_bps'}
        return json.dumps(dict(PARAMETERS, rates=dict(RATES, currencies=dict(RATES['currencies'], USD=dict(usd, **stated)))))

    interval, bps = 'listing_refresh_seconds', 'rates.currencies.USD.haircut_bps'
    variants = [('none', json.dumps(without), interval), ('zero', json.dumps(dict(PARAMETERS, listing_refresh_seconds=0)), interval),
                ('negative', json.dumps(dict(PARAMETERS, listing_refresh_seconds=-1)), interval),
                ('not_finite_text', json.dumps(dict(PARAMETERS, listing_refresh_seconds='Infinity')), interval),
                ('not_finite_number', json.dumps(dict(PARAMETERS, listing_refresh_seconds=float('inf'))), None),
                ('fraction', json.dumps(dict(PARAMETERS, listing_refresh_seconds=1.5)), interval),
                ('equal', json.dumps(dict(PARAMETERS, listing_refresh_seconds=3600)), interval),
                ('longer', json.dumps(dict(PARAMETERS, listing_refresh_seconds=7200)), interval),
                ('no_haircut', haircut(), bps), ('negative_haircut', haircut(haircut_bps=-1), bps)]
    failed = []
    for name, text, named in variants:
        w.parameters.write_text(text)
        p = w.start('engine', dict(PROVISIOND_TEST_CONTROL=str(w.control)))
        try:
            exited = within(lambda: p.poll() is not None, 10)
        finally:
            if p.poll() is None:
                p.terminate()
                p.wait(timeout=5)
        stdout, stderr = p.log.read_text(), p.error.read_text()
        refused = bool(exited) and p.returncode != 0 and 'startup_lock_acquired' not in stdout and 'generation_advanced' not in stdout
        w.h.event('listing_refresh_setting_refused', variant=name, exit_status=p.returncode, refused=refused,
                  named=bool(named) and named in stderr, stderr_tail=stderr[-300:])
        checked(failed, refused, f'profile {name}: the engine must refuse to start before its startup lock')
        if named:
            checked(failed, named in stderr, f'profile {name}: the refusal must name the setting')
    unchanged = w.h.sql('SELECT generation FROM provisiond.startup_generation') == generation
    checked(failed, unchanged, 'no refused start may advance the generation')
    # The accounts are in the store, so one that bills in a currency without a haircut is met after the lock.
    w.parameters.write_text(json.dumps(dict(PARAMETERS, rates=dict(RATES, currencies=dict(EUR=RATES['currencies']['USD'])))))
    p = w.start('engine', dict(PROVISIOND_TEST_CONTROL=str(w.control)))
    exited = within(lambda: p.poll() is not None, 10)
    stderr = p.error.read_text()
    checked(failed, exited and p.returncode != 0 and bps in stderr and 'account sim-' in stderr
            and 'offer_listing_refresh_started' not in p.log.read_text(),
            f'an account that bills in a currency without a haircut must refuse the start: {stderr[-300:]}')
    w.parameters.write_text(json.dumps(dict(PARAMETERS, listing_age_seconds=6, listing_refresh_seconds=5)))
    p = w.start_engine()
    refreshed = within(lambda: [e for e in since(w, 'offer_listing_refresh_started', started_mark) if e.get('interval_ms') == 5000], 5)
    w.h.event('listing_refresh_setting_valid', started=p.poll() is None, refresh_started=refreshed)
    checked(failed, p.poll() is None and refreshed, 'a valid interval must start the engine and its refresh pass')
    w.parameters.write_text(json.dumps(PARAMETERS))
    restore(w)
    assert not failed, '; '.join(failed)
    w.h.results.append(dict(test='OVR-19-refresh-interval-validated-at-startup', result='pass'))


def descriptors(w, read_seconds):
    for account in ACCOUNTS:
        w.h.sql("UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(descriptor,'{read_seconds}','%d') WHERE account='%s'"
                % (read_seconds, account))


def pool_workers(w):
    # STO-55: with every worker's write checkout held, the refresh pass obtains the checkout set
    # aside for it and publishes.
    listing_accounts(w)
    w.h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 hour'")
    w.provider_control(offers={a: [w.offer] for a in ACCOUNTS})
    p = engine_probe(w, 'w4_listing_pool_workers')
    passed = False
    try:
        p.command('engine_start')
        p.command('dispatcher')
        before = rows(w)
        p.command('pool_fill')  # the worker count's ordinary engine write checkouts, held
        started = time.monotonic()
        extra = p.command('begin', ok=None)
        refused_after = time.monotonic() - started
        assert not extra['ok'] and 'pool checkout' in extra['error'] and refused_after >= .25, \
            'a checkout beyond the stated worker count must be refused at the checkout bound'
        marker = len(p.events)
        result = p.command('listing_refresh 2', ok=None)
        retries = [e for e in p.events[marker:] if e.get('event') == 'whole_transaction_retry']
        published = [e['provider_account'] for e in p.events[marker:] if e.get('event') == 'offer_listing_published']
        after = rows(w)
        w.h.event('listing_refresh_with_workers_held', ok=result['ok'], error=result.get('error'), retries=len(retries),
                  published=published, before=before, after=after)
        assert result['ok'] and not retries and set(ACCOUNTS) <= set(published) \
            and all(after[a][0] > before[a][0] for a in ACCOUNTS), \
            'the refresh pass must obtain its checkout and publish while every worker holds one'
        p.command('pool_release', ok=None)
        passed = True
    finally:
        finish_probe(p, passed)
        restore(w)
    w.h.results.append(dict(test='STO-55-listing-refresh-reserved', result='pass'))


def pool_held(w):
    # STO-55: while the provider's reply to List offers is held, the pass holds no checkout and no
    # transaction; the same observation sees a reconciliation pass held in its COMMIT. The API is
    # stopped so that only the probe's sessions can be in a transaction.
    listing_accounts(w)
    w.stop_api()
    w.h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 hour'")
    w.provider_control(offers={a: [w.offer] for a in ACCOUNTS})
    descriptors(w, 5)  # the held reply stays inside the read bound
    hold = w.h.root / 'provider' / 'hold-offers'
    p = engine_probe(w, 'w4_listing_pool_held')
    passed = False
    commit = None
    try:
        p.command('engine_start')
        p.command('dispatcher')
        # Probe replies are read with ok=None, so a probe without these commands (the base's) reaches the
        # case's own assertions below instead of stopping at the probe's reply.
        free_idle = p.command('periodic_free', ok=None).get('value')
        marker = len(w.external()['events'])
        hold.touch()
        p.command('listing_refresh_start 2', ok=None)
        held = within(lambda: [e for e in w.external()['events'][marker:] if e['stage'] == 'request_held'
                               and e.get('path') == '/offers' and e.get('command') is None], 4)
        free_held = p.command('periodic_free', ok=None).get('value')
        in_transaction = w.h.sql("SELECT count(*) FROM pg_stat_activity WHERE usename='app' AND state LIKE 'idle in transaction%'")
        hold.unlink()
        joined = p.command('listing_refresh_join', ok=None)
        published = [e['provider_account'] for e in p.events if e.get('event') == 'offer_listing_published']
        first = w.h.proxy.arm(RECONCILIATION_FIRST, 'send')
        p.command('reconcile_start')
        commit = hold_commit(w, first)
        free_reconciling = p.command('periodic_free', ok=None).get('value') if commit else None
        if commit:
            commit.release()
        p.command('reconcile_join', ok=None)
        w.h.event('listing_refresh_reply_held', held=held, free_idle=free_idle, free_held=free_held,
                  sessions_in_transaction=in_transaction, joined=joined['ok'], published=published,
                  free_while_reconciliation_commits=free_reconciling)
        assert held, 'the refresh read must reach the provider and be held'
        assert free_idle == 3 and free_reconciling == 2, 'the reserved checkouts must be observable as taken'
        assert free_held == 3 and in_transaction == '0', \
            'while its List offers reply is held, the refresh pass must hold no checkout and no transaction'
        assert joined['ok'] and set(ACCOUNTS) <= set(published), 'the pass must publish once the reply arrives'
        passed = True
    finally:
        hold.unlink(missing_ok=True)
        if commit:
            commit.release()
        finish_probe(p, passed)
        descriptors(w, 1)
        restore(w)
    w.h.results.append(dict(test='STO-55-listing-refresh-holds-nothing-across-the-call', result='pass'))


CASES = dict(w4_listing_fresh=fresh_service, w4_listing_publication=publication,
             w4_listing_stop=authentication_stop, w4_listing_setting=setting,
             w4_listing_pool_workers=pool_workers, w4_listing_pool_held=pool_held)
