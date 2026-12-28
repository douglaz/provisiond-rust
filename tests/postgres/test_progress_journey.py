"""STO-55, PRV-51 (D-142): unpaid pay-first orders stop no other work. Real PostgreSQL, with the loopback
provider, rail and pay-first fixtures."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
import unittest

from harness import eventually
from journey import LNVPS_INVOICE_QUERY
from multi_provider import A, B, LNVPS, MultiProviderWorkflow
from test_canary_drill import kill_engine
from test_lnvps_journey import iteration_only, journey_database, simulated_invoice
from w4_regressions import funded
from w6 import deletion, operation_state

HOUR = 3600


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
