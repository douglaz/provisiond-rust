"""STO-55, OPS-48, LDG-20, STO-54 (D-142): one order, machine, invoice or payment that cannot go on stops
no other. Real PostgreSQL, with the loopback provider, rail and pay-first fixtures."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
import unittest

from harness import eventually
from journey import LNVPS_INVOICE_QUERY
from multi_provider import A, B, LNVPS, MultiProviderWorkflow
from test_canary_drill import kill_engine
from test_cleanup_journey import alarms
from test_lnvps_journey import iteration_only, journey_database, simulated_invoice
from w4_regressions import funded
from w6 import deletion, operation_state, operator, proof
from w6_subjects import refused
from w7 import new_incident, record, seed_cleanup
from workflow import Workflow, http

HOUR = 3600
NAME = 'cancellation_unfinished'


class PayFirstProvider:
    """A pay-first provider that takes any number of orders. Each gets its own invoice."""

    def __init__(self):
        self.keys, self.machines = {}, {}

    def deliver(self, number):
        self.machines[number]['paid'] = True

    def machine(self, number):
        order = self.machines[number]
        paid = order['paid']
        return dict(id=number, subscription_id=number, created=order['created'], image=dict(id=1),
                    expires=order['expires'] if paid else None, ssh_key=dict(id=order['key']),
                    template=dict(id=1, region=dict(id=1)), status=dict(state='running' if paid else 'unknown'),
                    mac_address=f'02:00:00:00:00:{number:02x}' if paid else 'ff:ff:ff:ff:ff:ff',
                    ip_assignments=[dict(ip=f'192.0.2.{number}/24')] if paid else [])

    def order(self, key):
        number = len(self.machines) + 1
        now = datetime.now(timezone.utc)
        payment_hash, invoice, _ = simulated_invoice(now, 10_000, expiry=HOUR, payment_hash=f'{number:064x}')
        self.machines[number] = dict(key=key, paid=False, renewal=True, payment_hash=payment_hash, invoice=invoice,
                                     created=now.isoformat(), invoice_expires=(now + timedelta(hours=1)).isoformat(),
                                     expires=(now + timedelta(days=30)).replace(microsecond=0).isoformat())
        return self.machine(number)

    def answer(self, method, path, body):
        """The reply's data, or None for a refusal."""
        if (method, path) == ('POST', '/api/v1/ssh-key'):
            number = len(self.keys) + 1
            self.keys[number] = body['name']
            return dict(id=number, name=body['name'])
        if (method, path) == ('POST', '/api/v1/vm'):
            return self.order(body['ssh_key_id'])
        if method == 'GET' and path in ('/api/v1/vm', '/api/v1/ssh-key', '/api/v1/payment-methods'):
            keys = [dict(id=key, name=name, vms=[n for n, m in self.machines.items() if m['key'] == key])
                    for key, name in self.keys.items()]
            return {'/api/v1/vm': [self.machine(n) for n in self.machines], '/api/v1/ssh-key': keys}.get(path, [])
        if (method, path) == ('GET', '/api/v1/account/credit'):
            return dict(balance=0, currency='EUR', balances=[], auto_apply=False)
        found = re.fullmatch(r'/api/v1/(vm|subscriptions)/(\d+)(/renew|/payments)?', path)
        order = self.machines.get(int(found[2])) if found else None
        if order is None:
            return None
        number = int(found[2])
        if method == 'PATCH':
            order['renewal'] = body['auto_renewal_enabled']
        elif method != 'GET':
            return None
        if found[3] == '/renew':
            return dict(id=order['payment_hash'], vm_id=number, data=dict(lightning=order['invoice']))
        if found[3] == '/payments':
            return [dict(id=order['payment_hash'], subscription_id=number, expires=order['invoice_expires'],
                         payment_type='Purchase', is_paid=order['paid'], data=dict(lightning=order['invoice']))]
        if found[1] == 'vm':
            return self.machine(number)
        return dict(id=number, expires=order['expires'] if order['paid'] else None, is_active=order['paid'],
                    auto_renewal_enabled=order['renewal'])


class PayFirstWorkflow(MultiProviderWorkflow):
    def start_lnvps(self):
        self.provider_fixture = fixture = PayFirstProvider()
        server = super().start_lnvps()
        handler = server.RequestHandlerClass
        listing = handler.do_GET

        def answered(request):
            length = int(request.headers.get('Content-Length') or 0)
            body = json.loads(request.rfile.read(length)) if length else None
            data = fixture.answer(request.command, request.path, body)
            if data is None:
                # The template listing, and every refusal, stay the parent fixture's.
                return listing(request) if request.command == 'GET' else handler.refuse_mutation(request)
            reply = dict(data=data)
            if request.path.endswith('/payments'):
                reply.update(total=len(data), limit=50, offset=0)
            encoded = json.dumps(reply).encode()
            request.send_response(200)
            request.send_header('Content-Length', str(len(encoded)))
            request.end_headers()
            request.wfile.write(encoded)
        handler.do_GET = handler.do_POST = handler.do_PATCH = answered
        return server


@contextmanager
def journey(kind):
    with journey_database() as h:
        w = kind(h)
        try:
            yield w
        finally:
            w.close()
            assert h.cleanup()


def control(w, **value):
    """Set the rail simulator's faults."""
    http(w.h.ports[6], 'POST', '/control', value)


def queue_state(w, op):
    return json.loads(w.h.sql(f"""SELECT jsonb_build_array(status,claim_number,revision)
        FROM provisiond.operations WHERE id='{op}'"""))


@iteration_only
class ProgressTests(unittest.TestCase):
    def test_unpaid_orders_leave_one_worker_free(self):
        with journey(PayFirstWorkflow) as w:
            provider = w.provider_fixture
            tenant = funded(w, 'unpaid-orders', 5_000)
            for account in (A, B, LNVPS):
                w.assign(tenant, account)

            def buy(account, key):
                region = w.h.sql(f"SELECT offers->0->'regions'->>0 FROM provisiond.offer_listings WHERE provider_account='{account}'")
                body = dict(w.create_body(tenant), provider_account=account, offer='1', region=region,
                            max_commitment_sats=1_000)
                return w.request('POST', '/v1/machines', body, tenant, 'progress-' + key, status=202)['id']

            def payable(op):
                eventually(lambda: w.h.sql(LNVPS_INVOICE_QUERY.format(operation=op)))

            w.start_engine()
            for account in (A, B, LNVPS):
                w.converged(account)
            eventually(lambda: w.h.sql(f"""SELECT jsonb_array_length(offers) FROM provisiond.offer_listings
                WHERE provider_account='{LNVPS}'""") == '1')
            settled = buy(A, 'settled')
            w.wait_status(settled, 'succeeded')
            machine = operation_state(w, settled)['machine']['id']

            # Three workers. Two unpaid orders take every slot that a pay-first create may take.
            first, second = buy(LNVPS, 'unpaid-1'), buy(LNVPS, 'unpaid-2')
            payable(first)
            payable(second)
            third = buy(LNVPS, 'unpaid-3')
            queued = queue_state(w, third)
            for op in (deletion(w, tenant, machine, 'beside-unpaid-orders'), buy(B, 'beside-unpaid-orders')):
                w.wait_status(op, 'succeeded')
            self.assertEqual(queued[:2], ['queued', 0])
            self.assertEqual(queue_state(w, third), queued, 'an order over the limit waits with nothing changed')
            self.assertEqual([w.status(op) for op in (first, second)], ['running', 'running'])
            self.assertEqual(len(provider.machines), 2)

            # A paid order ends and gives its slot to the waiting one.
            by_key = {provider.keys[order['key']]: number for number, order in provider.machines.items()}
            (number,) = [number for name, number in by_key.items() if first in name]
            provider.deliver(number)
            w.wait_status(first, 'succeeded')
            payable(third)

            # A slot is a worker of this process: after a kill the unpaid orders hold none.
            fourth = buy(LNVPS, 'unpaid-4')
            self.assertEqual(queue_state(w, fourth)[:2], ['queued', 0])
            kill_engine(w)
            w.start_engine()
            payable(fourth)
            self.assertEqual([w.status(op) for op in (second, third, fourth)],
                             ['needs_reconciliation', 'needs_reconciliation', 'running'])

    def test_one_worker_refuses_a_pay_first_account(self):
        with journey(PayFirstWorkflow) as w:
            alone = w.start('engine', dict(CREDENTIALS_DIRECTORY=str(w.credentials), PROVISIOND_WORKERS='1'))
            eventually(lambda: alone.poll() is not None)
            self.assertEqual(alone.returncode, 1)
            self.assertRegex(alone.error.read_text(), f'PROVISIOND_WORKERS is 1.*{LNVPS}.*set at least 2')
            self.assertEqual(w.provider_fixture.keys, {})
            # Without that account one worker is enough, as before.
            w.h.sql(f"""DELETE FROM provisiond.offer_listings WHERE provider_account='{LNVPS}';
                DELETE FROM provisiond.provider_account_status WHERE provider_account='{LNVPS}';
                DELETE FROM provisiond.provider_accounts WHERE account='{LNVPS}'""")
            w.start_engine(dict(PROVISIOND_WORKERS='1'))

    def test_refused_cancellation_keeps_no_other_invoice_payable(self):
        with journey(lambda h: Workflow(h, default_build=True)) as w:
            tenant = funded(w, 'halted-invoices')
            deposits = [w.request('POST', '/v1/deposits', {'amount_sats': 60}, tenant, f'halted-{n}') for n in range(3)]
            stuck, *others = deposits

            def cancelled(deposit):
                return w.request('GET', '/v1/deposits/' + deposit['id'], tenant=tenant)['lightning']['cancelled']

            # The rail refuses the invoice that the pass takes first.
            control(w, cancel_refused=stuck['lightning']['invoice'])
            w.h.sql('UPDATE provisiond.funding_health SET solvency_halt=true')
            for deposit in others:
                eventually(lambda: cancelled(deposit))
            self.assertFalse(cancelled(stuck))
            failures = [e['deposit'] for e in w.events('api', 'invoice_cancellation_failed')]
            self.assertEqual(set(failures), {stuck['id']})
            # The pass is still a failed one, and it is repeated.
            pending = lambda: len([e for e in w.events('api', 'invoice_cancellation_pending') if 'deposit' not in e])
            seen = pending()
            eventually(lambda: pending() >= seen + 2 and seen)
            control(w, cancel_refused=None)
            eventually(lambda: cancelled(stuck))
            w.h.sql('UPDATE provisiond.funding_health SET solvency_halt=false')

    def test_unfinished_cancellation_alarms_once(self):
        with journey(lambda h: Workflow(h, default_build=True, operator=True)) as w:
            w.start_engine()
            tenant = funded(w, 'cancelled')
            created = w.request('POST', '/v1/machines', w.create_body(tenant), tenant, 'cancelled', status=202)['id']
            w.wait_status(created, 'succeeded')
            machine = operation_state(w, created)['machine']['id']
            # OPS-41: only a suspended tenant's cancellation goes on although its balance is enough.
            w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant['tenant_id']}'")
            w.stop_engine()

            def mine(op):
                return [a for a in alarms(w, NAME) if a['details']['operation'] == op]

            def raised(op, state):
                (alarm,) = eventually(lambda: mine(op))
                self.assertEqual({k: alarm['details'][k] for k in ('episode', 'state', 'machine', 'provider_account')},
                                 dict(episode=episode, state=state, machine=machine, provider_account=tenant['account']))

            def not_repeated(op):
                """Still one line for this attempt after more alarm passes and engine starts."""
                for _ in range(2):
                    swept = len(w.events('engine', 'resolution_sweep_complete'))
                    eventually(lambda: len(w.events('engine', 'resolution_sweep_complete')) >= swept + 2)
                    w.stop_engine()
                    w.start_engine()
                self.assertEqual(len(mine(op)), 1)

            failed, episode = seed_cleanup(w, tenant, machine, 'refused-cancellation')
            self.assertEqual(alarms(w, NAME), [])
            proof(w, failed, delete='reject')
            w.start_engine()
            w.wait_status(failed, 'failed')
            raised(failed, 'stalled')
            not_repeated(failed)
            w.stop_engine()

            def retry(key):
                return operator(w, f'/v1/episodes/{episode}/actions/retry', dict(reason='fixture retry'),
                                key)['current_operation_id']
            unknown = retry('retry-cancellation')
            hold = w.h.root / 'provider/hold-reconciliation'
            hold.touch()
            proof(w, unknown, delete='unknown')
            w.start_engine()
            w.wait_status(unknown, 'needs_reconciliation')
            raised(unknown, 'uncertain')
            # The reads then show that the machine still runs. The attempt failed, and it is the same one.
            hold.unlink()
            w.wait_status(unknown, 'failed')
            not_repeated(unknown)
            w.wait_status(retry('retry-cancellation-again'), 'succeeded')
            eventually(lambda: w.h.sql(f"SELECT count(*) FROM provisiond.alarm_episodes WHERE name='{NAME}'") == '0')
            self.assertEqual([a['details']['operation'] for a in alarms(w, NAME)], [failed, unknown])

    def test_recovery_passes_over_only_what_can_never_be_credited(self):
        with journey(lambda h: Workflow(h, default_build=True, operator=True)) as w:
            tenant = funded(w, 'recovered')
            stored, later, good = (w.request('POST', '/v1/deposits', {'amount_sats': 60}, tenant, 'recovered-' + name)
                                   for name in ('stored', 'later', 'good'))

            def credited(deposit):
                return w.h.sql(f"""SELECT COALESCE(string_agg(amount_sats::text,',' ORDER BY amount_sats),'')
                    FROM provisiond.payments WHERE deposit_id='{deposit['id']}'""")

            def output(deposit, number, sats, confirmations=2):
                value = dict(rail='onchain', destination=deposit and deposit['onchain']['address'],
                             txid=f'{number:064x}', vout=0, confirmations=confirmations, amount_sats=sats,
                             settled_at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
                self.assertEqual(w.settlement(value)[1], {'ok': True})

            output(stored, 1, 40)
            eventually(lambda: credited(stored) == '40')
            w.stop_api()
            output(stored, 1, 41)
            output(stored, 2, 0)
            output(None, 3, 50)
            output(later, 4, 42, confirmations=1)
            output(good, 5, 46)
            incident = new_incident(w, api=False)
            w.stop_engine()
            # The store refuses the payment that can be credited: the API stays closed.
            with refused(w, 'payments', 'INSERT', 'deposit_id', good['id'], code='53100'):
                with self.assertRaisesRegex(AssertionError, 'current API startup failed before readiness'):
                    w.launch_api()
                self.assertEqual((record(w)['steps_completed'], credited(good)), (2, ''))
            w.launch_api()
            self.assertEqual(record(w)['steps_completed'], 3)
            self.assertEqual([credited(d) for d in (stored, later, good)], ['40', '', '46'])
            lines = [json.loads(line) for line in w.api.error.read_text().splitlines() if line.startswith('{')]
            passed = [a['details'] for a in lines if a.get('name') == 'subject_skipped']
            self.assertEqual([(d['pass'], d['incident'], d['subject'], d['rail']) for d in passed],
                             [('recovery_replay', incident, stored['id'], 'onchain')] * 2)
            self.assertEqual([d['error'].split(':')[0] for d in passed],
                             ['payment identity conflict', 'invalid rail settlement'])
            self.assertEqual(len(w.events('api', 'recovery_unbound_rail_observation')), 2, 'one for each start')
            self.assertEqual({e['deposit'] for e in w.events('api', 'recovery_observation_not_final')}, {later['id']})
            # What was not final then is credited once it is.
            output(later, 4, 42)
            eventually(lambda: credited(later) == '42')
