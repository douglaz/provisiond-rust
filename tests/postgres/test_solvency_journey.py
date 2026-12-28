"""CNF-311 (LDG-20, LDG-40, LDG-75, LDG-76, OVR-19, WIR-54; ADR-0060): the solvency check with its
forward stress term, against real PostgreSQL and the loopback provider and rail simulators."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from fractions import Fraction
from hashlib import sha256
import json
from math import ceil
import time
import unittest

from harness import eventually
from test_cleanup_journey import alarms
from test_lnvps_journey import iteration_only, journey_database
from w4_regressions import funded
from w5 import events
from w6 import deletion, operation_state, operator
from w7 import seed_cleanup
from workflow import PARAMETERS, Workflow, http

HALT = 'SELECT solvency_halt FROM provisiond.funding_health WHERE singleton'


def required(balances, payable, margin=0, haircut=0):
    """LDG-76's worked calculation with exact fractions, for one EUR account at one sat per cent."""
    cost = Fraction(balances) / ((1 + Fraction(margin, 10000)) * (1 + Fraction(haircut, 10000)))
    return balances + payable + ceil(payable * Fraction(3, 17)) + max(0, ceil(cost / Fraction(17, 20)) - balances)


@contextmanager
def solvency_workflow(*, margin=0, haircut=0):
    """sim-a is declared and EUR-priced; sim-b is declared, BTC-priced and open to no tenant."""
    with journey_database() as h:
        w = Workflow(h, default_build=True, operator=True)
        try:
            w.stop_api()
            for currency in ('EUR', 'USD'):
                rate = dict(w.rate, currency=currency, rate_num=1, rate_den=1, haircut_bps=haircut)
                h.sql(f"""INSERT INTO provisiond.rates VALUES('{currency}','{json.dumps(rate)}',true)
                          ON CONFLICT(currency) DO UPDATE SET value=EXCLUDED.value""")
            for account, currency in (('sim-a', 'EUR'), ('sim-b', 'BTC')):
                changes = dict(bitcoin_direct=True, currency=currency, margin_bps=margin)
                h.sql(f"""UPDATE provisiond.provider_accounts SET assignable=(account='sim-a'),
                          descriptor=descriptor||'{json.dumps(changes)}' WHERE account='{account}'""")
            store_offers(w, 'sim-a', offer(w, 'test-small', '0.01'))
            store_offers(w, 'sim-b', offer(w, 'test-btc', '0.00000001', currency='BTC'))
            w.launch_api()
            yield w
        finally:
            try:
                w.close()
            finally:
                assert h.cleanup()


def offer(w, name, price, currency='EUR', setup_fee='0'):
    return dict(w.offer, id=name, recurring_price=price, setup_fee=setup_fee, currency=currency)


def store_offers(w, account, *offers):
    """STO-60: the stored listing, and the same offers at the provider."""
    known = getattr(w, 'solvency_offers', {})
    w.solvency_offers = dict(known, **{account: offers})
    w.provider_control(offers=w.solvency_offers)
    w.h.sql(f"""INSERT INTO provisiond.offer_listings VALUES('{account}','{json.dumps(offers)}',clock_timestamp())
                ON CONFLICT(provider_account) DO UPDATE SET offers=EXCLUDED.offers,read_at=EXCLUDED.read_at""")


def bill(w, key, amount=None, *, account='sim-a', currency='EUR', period='2026-10', kind='invoice', voids=None):
    body = dict(kind=kind, currency=currency, amount_minor=amount, provider_ref=None if voids else key,
                billing_period=period if kind == 'invoice' else None, occurred_at='2026-11-01T00:00:00Z',
                voids_row_id=voids, operator_ref='solvency-fixture')
    return operator(w, f'/v1/provider-accounts/{account}/actions/record-billing', body, 'solvency-' + key)['row']['id']


def read(w, account='sim-a', query=''):
    return operator(w, f'/v1/provider-accounts/{account}/billing{query}', method='GET')


def coverage(w):
    """WIR-54: every account's read, on any page, reports the same deployment pool."""
    reads = [read(w, account, query)['coverage'] for account in ('sim-a', 'sim-b') for query in ('', '?limit=1')]
    assert all(r == reads[0] for r in reads), reads
    c = reads[0]
    assert c['headroom_sats'] == max(0, c['held_sats'] - c['required_sats']), c
    return c['required_sats'], c['complete'], c['omitted_currencies']


def hold(w, held):
    """The rail reports a holding. The next engine pass checks it."""
    w.stop_engine()
    w.rail_holdings(held)
    w.restart_api(dict(PARAMETERS, spend_limit=10_000_000, channel_balance_treatment='exclude_encumbered'))


def check(w, held):
    """Run whole solvency checks with this holding. Returns whether a halt is then in force."""
    hold(w, held)
    w.start_engine()
    eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= 3)
    halted = w.h.sql(HALT) == 't'
    assert read(w)['coverage']['halt_in_force'] is halted
    return halted


def mint(w, tenant, key, status=200):
    return w.request('POST', '/v1/deposits', dict(amount_sats=60), tenant, 'solvency-' + key, status=status)


def buy(w, tenant, name, key, status=202):
    body = dict(w.create_body(tenant), offer=name, runway_seconds=3603, max_commitment_sats=1_000_000)
    return w.request('POST', '/v1/machines', body, tenant, 'solvency-' + key, status=status)


def settled(rail, **fields):
    return dict(rail=rail, settled_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), **fields)


@iteration_only
class SolvencyJourneyTests(unittest.TestCase):
    def assert_halted(self, w, tenant, deposit, key):
        """LDG-20: the invoice is cancelled, and minting and bill-increasing work are refused."""
        def view():
            return w.request('GET', '/v1/deposits/' + deposit['id'], tenant=tenant)
        eventually(lambda: view()['lightning']['cancelled'])
        self.assertEqual(view()['gate'], 'solvency')
        for refused in (mint(w, tenant, 'halted-mint-' + key, 503), buy(w, tenant, 'test-small', 'halted-buy-' + key, 503)):
            self.assertEqual((refused['error']['kind'], refused['error']['details']['gate']), ('halted', 'solvency'))

    def view(self, w, tenant, deposit):
        """CNF-242: the three fields of a deposit that a halt and an expiry change, and the rest of it."""
        read = w.request('GET', '/v1/deposits/' + deposit['id'], tenant=tenant)
        return (read.pop('gate'), read['lightning'].pop('cancelled'), read.pop('expired')), read

    def assert_ending_work_admitted(self, w, tenant, deleted, cancelled):
        """LDG-20: a caller's deletion and the system's cancellation still run to completion."""
        def ended(op):
            w.wait_status(op, 'succeeded')
            self.assertEqual(operation_state(w, op)['machine']['state'], 'deleted')
        refused = w.request('POST', f'/v1/machines/{deleted}/actions/extend-runway',
                            dict(additional_seconds=3600), tenant, 'solvency-extend', status=503)
        self.assertEqual((refused['error']['kind'], refused['error']['details']['gate']),
                         ('halted', 'solvency'))
        ended(deletion(w, tenant, deleted, 'solvency-delete'))
        # OPS-41: a funded tenant's cleanup would close without a cancellation; a suspended tenant's does not.
        w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant['tenant_id']}'")
        ended(seed_cleanup(w, tenant, cancelled, 'solvency-cancel')[0])
        self.assertEqual(w.h.sql(HALT), 't')

    def test_read_only_holdings(self):
        """CNF-126/134: both rails without a spending key, under both encumbrance treatments."""
        with solvency_workflow() as w:
            tenant = funded(w, 'holdings', 100)
            rail = w.h.ports[6]
            legs = dict(channels=dict(local_sats=90, encumbered_sats=40, remote_sats=500),
                        outputs=[dict(amount_sats=40, confirmations=2),
                                 dict(amount_sats=500, confirmations=0)])

            def report(holdings):
                http(rail, 'POST', '/control', dict(holdings=holdings))

            def alarm_count():
                return len(alarms(w, 'holdings_unavailable'))

            def recovered():
                return w.h.sql("SELECT count(*) FROM provisiond.alarm_episodes "
                               "WHERE name='holdings_unavailable'") == '0'

            report(legs)
            for treatment, counted, verdict in (('face_value', 130, 'f'), ('exclude_encumbered', 90, 't')):
                w.stop_engine()
                w.restart_api(dict(PARAMETERS, channel_balance_treatment=treatment))
                self.assertEqual(read(w)['coverage']['held_sats'], counted)
                w.start_engine()
                eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= 2)
                self.assertEqual(w.h.sql(HALT), verdict)
                deposit = mint(w, tenant, 'missing-holdings') if verdict == 'f' else None
                # LDG-40: losing a leg or aging out the pair leaves either verdict in force.
                before = alarm_count()
                report(dict(legs, channels=None))
                eventually(lambda: alarm_count() > before)
                self.assertFalse(read(w)['coverage']['complete'])
                self.assertEqual(w.h.sql(HALT), verdict)
                report(legs)
                eventually(recovered)

                before = alarm_count()
                w.stop_api()
                eventually(lambda: alarm_count() > before)
                self.assertEqual(w.h.sql("SELECT count(*) FROM provisiond.current_holdings"), '0')
                self.assertEqual(w.h.sql(HALT), verdict)
                w.launch_api()
                eventually(recovered)
                if deposit:
                    view = w.request('GET', '/v1/deposits/' + deposit['id'], tenant=tenant)
                    self.assertFalse(view['lightning']['cancelled'])
                    invoice = deposit['lightning']['invoice']
                    rail_log = http(rail, 'GET', '/inspect')[1]
                    self.assertFalse(any(event['stage'] == 'cancel_requested' and
                                         event.get('destination') == invoice
                                         for event in rail_log['events']))
            report(dict(legs, outputs=[dict(amount_sats=100, confirmations=2)]))
            eventually(lambda: w.h.sql(HALT) == 'f')

    def test_a_credit_that_the_holdings_do_not_show_yet_starts_no_halt(self):
        """LDG-20/40/53: a payment is credited at once, and the holdings that include it are read up to a second later."""
        with solvency_workflow() as w:
            tenant = funded(w, 'credits', 100)
            self.assertFalse(check(w, 335))
            bystander = mint(w, tenant, 'bystander')
            for n in range(1, 7):
                deposit = mint(w, tenant, f'credit-{n}')
                payment_hash = w.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
                http(w.h.ports[6], 'POST', '/control', dict(
                    settlement=settled('lightning', destination=deposit['lightning']['invoice'], settled=True,
                                       payment_hash=payment_hash, amount_sats=200, preimage_known=True),
                    holdings=dict(channels=dict(local_sats=335 + 200 * n, encumbered_sats=0), outputs=[])))
                swept = len(events(w.engine, 'resolution_sweep_complete'))
                eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= swept + 3)
            self.assertEqual(w.h.sql('SELECT count(*) FROM provisiond.payments'), '7')
            self.assertEqual(alarms(w, 'payables_headroom_shortfall'), [])
            view = w.request('GET', '/v1/deposits/' + bystander['id'], tenant=tenant)
            self.assertFalse(view['lightning']['cancelled'])
            # What the credits do not explain is a shortfall as before.
            w.rail_holdings(1300)
            eventually(lambda: w.h.sql(HALT) == 't')

    def test_an_old_check_stops_new_sales_and_nothing_else(self):
        """CNF-390 (LDG-20/40, API-7, OVR-19, WIR-9a/15): the greatest age of a counted check."""
        # An admission is tried under `wide`, so that it does not have to end within the short age.
        age, wide, held = 6, 3600, dict(channels=dict(local_sats=100_000, encumbered_sats=0), outputs=[])
        with solvency_workflow() as w:
            h = w.h
            clock = lambda: h.sql('SELECT clock_timestamp()')
            health = lambda what: h.sql(f'SELECT {what} FROM provisiond.funding_health')
            counted = lambda since: eventually(lambda: health(f"solvency_checked_at>'{since}'") == 't')
            rows = lambda: h.sql('SELECT ' + '||'.join(f"(SELECT count(*) FROM provisiond.{table})||' '" for table in (
                'deposits', 'commitments', 'operations', 'idempotency_records')))

            def report(delay=0, **legs):
                http(w.h.ports[6], 'POST', '/control', dict(holdings=dict(held, **legs), holdings_delay=delay))

            def run(seconds):
                w.stop_engine()
                w.restart_api(dict(PARAMETERS, spend_limit=10_000_000, channel_balance_treatment='exclude_encumbered',
                                   solvency_check_age_seconds=seconds))
                w.start_engine()

            def sales(key, gate=None):
                """A deposit, a create and an extension with these keys: admitted, or refused by `gate`."""
                before = rows()
                replies = [mint(w, tenant, 'mint-' + key, 503 if gate else 200), buy(w, tenant, 'test-small', 'buy-' + key, 503 if gate else 202),
                           w.request('POST', f'/v1/machines/{kept}/actions/extend-runway', dict(additional_seconds=3600),
                                     tenant, 'solvency-extend-' + key, status=503 if gate else 200)]
                for error in (reply['error'] for reply in replies if gate):
                    self.assertEqual((error['kind'], error['details']['gate'], error['retryable']), ('halted', gate, True))
                    self.assertGreater(error['details']['retry_after_ms'], 0)
                self.assertTrue(not gate or rows() == before, 'a refusal commits nothing')

            report()
            w.start_engine()
            w.converged('sim-a')
            tenant = funded(w, 'age', 10_000)
            bought = [buy(w, tenant, 'test-small', name)['id'] for name in ('kept', 'ended')]
            for op in bought:
                w.wait_status(op, 'succeeded')
            kept, ended = (operation_state(w, op)['machine']['id'] for op in bought)
            deposit = mint(w, tenant, 'unpaid')
            run(wide)
            counted(clock())

            # A check on balances that an earlier one used leaves the time where the read put it.
            w.stop_api()
            swept = len(events(w.engine, 'resolution_sweep_complete'))
            eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= swept + 3)
            self.assertEqual(health('solvency_checked_at=(SELECT read_at FROM provisiond.holdings_observation)'), 't')
            w.launch_api()
            counted(clock())

            # The check keeps running with one balance unreadable.
            report(channels=None)
            unreadable = clock()
            sales('covered')
            self.assertEqual(alarms(w, 'solvency_check_stale'), [])
            run(age)
            (alarm,) = eventually(lambda: alarms(w, 'solvency_check_stale'))
            self.assertEqual(alarm['details']['max_age_seconds'], age)
            eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= 3)
            sales('old', 'solvency_check_stale')
            self.assertEqual(health(f"solvency_halt||' '||(solvency_checked_at<'{unreadable}')"), 'false true')
            # Nothing else stops: the invoice is good, the meter posts, and a machine can be deleted.
            view = lambda: w.request('GET', '/v1/deposits/' + deposit['id'], tenant=tenant)
            self.assertEqual((view()['gate'], view()['lightning']['cancelled']), (None, False))
            payment_hash = h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")
            w.settlement(settled('lightning', destination=deposit['lightning']['invoice'], payment_hash=payment_hash,
                                 amount_sats=60, settled=True, preimage_known=True))
            eventually(lambda: view()['credited_sats'] == 60)
            w.wait_status(deletion(w, tenant, ended, 'solvency-old-delete'), 'succeeded')
            eventually(lambda: h.sql(f"SELECT max(high_water_mark)>'{unreadable}' FROM provisiond.meter_totals WHERE subject_id='{kept}'") == 't')

            # A read slower than the greatest age: its check counts from before the read, so it is old at once.
            report(1.3)
            run(1)
            for _ in range(2):
                counted(health('solvency_checked_at'))
                self.assertEqual(health("clock_timestamp()-solvency_checked_at>interval '1.3 seconds'"), 't')
                sales('old', 'solvency_check_stale')
            report()
            run(wide)
            counted(clock())
            sales('old')

            # A store in which no check has counted yet.
            w.stop_engine()
            h.sql('UPDATE provisiond.funding_health SET solvency_checked_at=NULL')
            sales('none', 'solvency_check_stale')
            w.start_engine()
            eventually(lambda: health('solvency_checked_at IS NOT NULL') == 't')
            sales('none')

            # An incomplete check counts. Its time moves on, so the short age is met however long this takes.
            run(age)
            bill(w, 'usd', 7, currency='USD')
            h.sql("""UPDATE provisiond.rates SET available=false WHERE currency='USD';
                UPDATE provisiond.provider_accounts SET descriptor=descriptor-'bitcoin_direct' WHERE account='sim-b'""")
            self.assertEqual(coverage(w)[1:], (False, ['USD']))
            start = clock()
            eventually(lambda: health(f"solvency_checked_at>'{start}'::timestamptz+interval '{age} seconds'") == 't')
            sales('incomplete')

    def test_one_snapshot_orders_a_purchase_and_a_halt(self):
        """CNF-390 (LDG-35/40, STO-27): the snapshot that supplies the verdict is the one that decides."""
        with solvency_workflow() as w, ThreadPoolExecutor(1) as pool:
            tenant = funded(w, 'order', 10_000)
            self.assertFalse(check(w, 100_000))
            def create(key):
                body = dict(w.create_body(tenant), offer='test-small', runway_seconds=3603, max_commitment_sats=1_000_000)
                return pool.submit(http, w.h.ports[4], 'POST', '/v1/machines', body, tenant['spending_token'], key)
            # The failing check has decided and not yet written. It commits while the create holds its snapshot.
            # The engine starts only when the gate is armed, so its first check cannot write the halt before that.
            w.stop_engine()
            w.rail_holdings(1)
            eventually(lambda: w.h.sql('SELECT held_sats FROM provisiond.current_holdings') == '1')
            writing = w.h.proxy.arm('SET solvency_halt=$1', 'send')
            taken = w.h.proxy.arm('provisiond.solvency_verdict($5)', 'execute_reply')
            try:
                w.start_engine()
                writing.wait()
                first = create('order-first')
                taken.wait()
                writing.release()
                eventually(lambda: w.h.sql(HALT) == 't')
            finally:
                writing.release()
                taken.release()
            status, admitted, _ = first.result()
            self.assertEqual(status, 202, admitted)
            before = w.h.sql('SELECT solvency_checked_at FROM provisiond.funding_health')
            eventually(lambda: w.h.sql(f"SELECT solvency_checked_at>'{before}' FROM provisiond.funding_health") == 't')
            self.assertEqual(w.h.sql(HALT), 't')

            # A create that waits for the tenant's lock takes its snapshot only then.
            self.assertFalse(check(w, 100_000))
            w.stop_engine()
            lock = f"(1347572814,hashtext('{tenant['tenant_id']}'))"
            waiting = "SELECT 1 FROM pg_locks WHERE locktype='advisory' AND classid=1347572814 AND NOT granted"
            with ThreadPoolExecutor(1) as session:
                locked = session.submit(w.h.sql, f"""SELECT pg_advisory_lock{lock};
                    DO $$ BEGIN FOR i IN 1..1000 LOOP EXIT WHEN EXISTS({waiting}); PERFORM pg_sleep(0.01); END LOOP; END $$;
                    UPDATE provisiond.funding_health SET solvency_halt=true; SELECT pg_advisory_unlock{lock}""")
                eventually(lambda: w.h.sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=1347572814 AND granted") == '1')
                status, refused, _ = create('order-second').result()
                locked.result()
            self.assertEqual(status, 503, refused)
            self.assertEqual(refused['error']['details']['gate'], 'solvency', refused)

    def test_payable_floors_payment_and_omission(self):
        with solvency_workflow() as w:
            funded(w, 'floors', 100)
            # A credit on another account, or in another currency of the same account, pays no debt.
            bill(w, 'credit', -100, account='sim-b')
            bill(w, 'debt', 60)
            hold(w, 200)
            self.assertEqual(coverage(w), (189, True, []))
            self.assertEqual(read(w)['coverage']['headroom_sats'], 11)
            bill(w, 'usd-credit', -100, currency='USD')
            self.assertEqual(coverage(w), (189, True, []))
            # Drawing 60 before the payment is recorded fails the check; recording it first passes.
            self.assertTrue(check(w, 140))
            self.assertEqual(coverage(w), (189, True, []))
            paid = bill(w, 'paid', 60, kind='payment')
            eventually(lambda: w.h.sql(HALT) == 'f')
            self.assertEqual(coverage(w), (118, True, []))
            # The same payment, recorded before the draw and with no halt in force.
            self.assertFalse(check(w, 200))
            self.assertFalse(check(w, 140))
            w.stop_engine()

            def balances():
                return {(account, c['currency']): c['balance_minor'] for account in ('sim-a', 'sim-b')
                        for c in read(w, account)['currencies']}
            bill(w, 'unpaid', kind='void', voids=paid)
            bill(w, 'part-paid', 25, kind='payment')
            self.assertEqual(balances(), {('sim-a', 'EUR'): 35, ('sim-a', 'USD'): -100, ('sim-b', 'EUR'): -100})

            bill(w, 'usd-debt', 134, currency='USD', period='2026-09')
            part = required(100, 35)
            self.assertEqual(coverage(w), (part + 34 + 6, True, []))
            w.h.sql("UPDATE provisiond.rates SET available=false WHERE currency='USD'")
            self.assertEqual(coverage(w), (part, False, ['USD']))
            w.h.sql("UPDATE provisiond.rates SET available=true WHERE currency='USD'")
            open_outage(w)
            self.assertEqual(coverage(w), (part, False, ['USD']))

    def test_open_outage_cost_neither_starts_nor_hides_a_halt(self):
        with solvency_workflow() as w:
            w.start_engine()
            w.converged('sim-a')
            tenant = funded(w, 'outage', 102)
            machines = []
            for key in ('delete', 'cancel'):
                op = buy(w, tenant, 'test-small', 'outage-' + key)['id']
                w.wait_status(op, 'succeeded')
                machines.append(operation_state(w, op)['machine']['id'])
            w.stop_engine()
            # Two first units left the 102 sats of balances as they entered the payable; 58 more make 60.
            bill(w, 'debt', 58)
            row = open_outage(w)
            deposit, racing = mint(w, tenant, 'existing'), mint(w, tenant, 'racing')
            self.assertFalse(check(w, 200))
            self.assertEqual(coverage(w), (189, False, ['USD']))
            mint(w, tenant, 'fresh')
            before = self.view(w, tenant, deposit)
            self.assertEqual((before[0], before[1]['credited_sats']), ((None, False, False), 0))

            # This payment settles as its invoice's cancellation reaches the rail.
            payment_hash = w.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{racing['id']}'")
            http(w.h.ports[6], 'POST', '/control', dict(cancel_fault=dict(settlement=settled(
                'lightning', destination=racing['lightning']['invoice'], payment_hash=payment_hash, amount_sats=60,
                settled=True, preimage_known=True))))
            w.stop_engine()
            bill(w, 'more-debt', 40, period='2026-09')
            self.assertEqual(coverage(w), (236, False, ['USD']))
            self.assertTrue(check(w, 200))
            self.assert_halted(w, tenant, deposit, 'outage')
            self.assertEqual(self.view(w, tenant, deposit), (('solvency', True, False), before[1]))
            w.settlement(settled('onchain', destination=deposit['onchain']['address'], confirmations=2, amount_sats=55,
                                 txid=sha256(b'solvency-onchain').hexdigest(), vout=0))
            for paid, sats in ((deposit, 55), (racing, 60)):
                eventually(lambda: w.request('GET', '/v1/deposits/' + paid['id'], tenant=tenant)['credited_sats'] == sats)
            self.assert_ending_work_admitted(w, tenant, *machines)
            self.assertEqual(open_outage(w, seed=False), row)

    def test_funded_halt_needs_every_stress_input_to_clear(self):
        with solvency_workflow(margin=1000, haircut=500) as w:
            h = w.h
            def declare(value):
                h.sql("UPDATE provisiond.provider_accounts SET descriptor=descriptor-'bitcoin_direct'"
                      + ("||'{\"bitcoin_direct\":true}'" if value else '') + " WHERE account='sim-a'")

            def describe(**changes):
                h.sql(f"UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{json.dumps(changes)}'"
                      " WHERE account='sim-a'")
            offers = [offer(w, 'test-small', '0.01'), offer(w, 'part', '1729.20'), offer(w, 'whole', '4323.00')]
            store_offers(w, 'sim-a', *offers)
            tenant = funded(w, 'stress', 1_000_000)
            owed = bill(w, 'debt', 200_000)
            deposit = mint(w, tenant, 'before')
            before = self.view(w, tenant, deposit)
            self.assertEqual(before[0], (None, False, False))
            whole = (1_253_885, True, [])
            self.assertEqual(whole[0], required(1_000_000, 200_000, 1000, 500))

            with self.subTest('funded and one satoshi short'):
                self.assertTrue(check(w, 1_253_884))
                self.assertEqual(coverage(w), whole)
                self.assert_halted(w, tenant, deposit, 'short')
                self.assertEqual(self.view(w, tenant, deposit), (('solvency', True, False), before[1]))
            with self.subTest('undeclared, with a halt in force'):
                declare(False)
                self.assertTrue(check(w, 2_000_000))
                self.assertEqual(coverage(w), (1_200_000, False, []))
                mint(w, tenant, 'undeclared', 503)
                declare(True)
            with self.subTest('no stored listing, with a halt in force'):
                # The provider withholds its offers, so the engine cannot store the listing again.
                w.stop_engine()
                withheld = h.root / 'provider' / 'hold-offers'
                withheld.touch()
                h.sql("DELETE FROM provisiond.offer_listings WHERE provider_account='sim-a'")
                self.assertTrue(check(w, 2_000_000))
                self.assertEqual(coverage(w)[1:], (False, []))
                w.stop_engine()
                withheld.unlink()
                store_offers(w, 'sim-a', *offers)
            with self.subTest('covered'):
                self.assertFalse(check(w, 1_253_885))
                self.assertEqual(coverage(w), whole)
                self.assertEqual(self.view(w, tenant, deposit), ((None, True, False), before[1]))
                expiring = mint(w, tenant, 'covered')
                h.sql(f"UPDATE provisiond.deposits SET expires_at=clock_timestamp() WHERE id='{expiring['id']}'")
                self.assertEqual(self.view(w, tenant, expiring)[0], (None, False, True))
            with self.subTest('undeclared, with no halt in force'):
                declare(False)
                self.assertFalse(check(w, 2_000_000))
                self.assertEqual(coverage(w), (1_200_000, False, []))
                self.assertTrue(check(w, 1_199_999))
                declare(True)

            self.assertFalse(check(w, 3_000_000))
            w.stop_engine()
            with self.subTest('a second account, priced in BTC'):
                assigned = f"('{tenant['tenant_id']}','sim-b',clock_timestamp(),'fixture')"
                h.sql(f'INSERT INTO provisiond.tenant_provider_accounts VALUES{assigned}')
                self.assertEqual(coverage(w), whole)
                h.sql("DELETE FROM provisiond.tenant_provider_accounts WHERE provider_account='sim-a'")
                bill(w, 'move-debt', kind='void', voids=owed)
                owed = bill(w, 'btc-debt', 200_000_000, account='sim-b', currency='BTC')
                self.assertEqual(coverage(w), (1_200_000, True, []))
                bill(w, 'move-back', kind='void', voids=owed, account='sim-b', currency='BTC')
                bill(w, 'debt-again', 200_000)
                h.sql("UPDATE provisiond.tenant_provider_accounts SET provider_account='sim-a'")
                self.assertEqual(coverage(w), whole)
            with self.subTest('an offer with a setup fee'):
                store_offers(w, 'sim-a', *offers, offer(w, 'fee', '0.01', setup_fee='0.01'))
                self.assertEqual(coverage(w), (1_200_000 + 35_295 + 120_449, True, []))
                store_offers(w, 'sim-a', *offers)
            with self.subTest('a pay-first account sells without the haircut'):
                describe(kind='lnvps')
                self.assertEqual(coverage(w), (required(1_000_000, 200_000, 1000, 0), True, []))
                describe(kind='local_simulator')
            with self.subTest('a stored offer that names no currency'):
                store_offers(w, 'sim-a', *offers, dict(offer(w, 'nameless', '0.01'), currency=None))
                self.assertEqual(coverage(w), (whole[0], False, []))
                store_offers(w, 'sim-a', *offers)

            def reserved(op):
                return h.sql(f"SELECT reserved_sats FROM provisiond.commitments WHERE operation_id='{op}' AND state='open'")
            with self.subTest('an unsettled create whose offer was withdrawn'):
                withdrawn = buy(w, tenant, 'whole', 'withdrawn')['id']
                self.assertEqual(reserved(withdrawn), '1000000')
                store_offers(w, 'sim-a')
                self.assertEqual(coverage(w), whole)
                # LDG-24: metering uses the account's current margin, so a lowered one is in force.
                describe(margin_bps=0)
                self.assertEqual(coverage(w), (required(1_000_000, 200_000, 0, 500), True, []))
                describe(margin_bps=1000)
                store_offers(w, 'sim-a', *offers)
                w.provider_control(mode='reject_order')
                w.start_engine()
                w.wait_status(withdrawn, 'failed')
                w.stop_engine()
                w.provider_control(mode='normal')
            with self.subTest('a commitment, then its first debit'):
                op = buy(w, tenant, 'part', 'part')['id']
                self.assertEqual(reserved(op), '400000')
                self.assertEqual(coverage(w), whole)
                w.start_engine()
                w.wait_status(op, 'succeeded')
                spent = ceil(172_920 * Fraction(11, 10) * Fraction(105, 100))
                self.assertEqual(read(w)['currencies'][0]['balance_minor'], 200_000 + 172_920)
                self.assertEqual(coverage(w),
                                 (required(1_000_000 - spent, 200_000 + 172_920, 1000, 500), True, []))
            with self.subTest('a later halt still admits ending work'):
                other = buy(w, tenant, 'test-small', 'other')['id']
                w.wait_status(other, 'succeeded')
                deposit = mint(w, tenant, 'last')
                self.assertTrue(check(w, 1))
                self.assert_halted(w, tenant, deposit, 'last')
                self.assert_ending_work_admitted(w, tenant, *(operation_state(w, o)['machine']['id'] for o in (op, other)))


def open_outage(w, seed=True):
    """LDG-40: a USD outage cost with no end, beside finalized USD costs. Returns the stored row."""
    if seed:
        w.h.sql("""INSERT INTO provisiond.operator_deficiencies(provider_account,subject_kind,subject_id,operation_id,
            cause,native_minor,currency,idempotency_key,absorbed_from) SELECT 'sim-b','operation',id,id,'rate_outage',
            0,'USD','solvency-outage',clock_timestamp()-interval '1 minute' FROM gen_random_uuid() id""")
        bill(w, 'usd-final', 7, currency='USD', period='2026-08')
    return w.h.sql("SELECT row_to_json(d)::text FROM provisiond.operator_deficiencies d WHERE cause='rate_outage'")


if __name__ == '__main__':
    unittest.main()
