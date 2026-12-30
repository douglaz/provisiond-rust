"""Offline checks for the stop lever and the LNVPS journey."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, mock_open, patch
from uuid import UUID, uuid4

import harness
from gated_server import GatedServer
from harness import Harness, eventually
from journey import LNVPS_INVOICE_QUERY, Journey, LnvpsJourney, LnvpsWorkflow, appended_ledger
from runner import WARM_BUILD, checkout_identity, invocation, journey_target, worker_slot
from w5 import events, snapshot
from w6 import deletion, eligible, operation_state, operator
from w7 import bootstrap, establish, promote, seed_cleanup
from workflow import PARAMETERS, Workflow


def paid_reserve_after_worker(journey, upstream):
    """OPS-33/LDG-39: continue from the matching paid provisioning step of the Rust case."""
    w, tenant = journey.workflow, journey.tenant
    offer = journey.offer
    expires = upstream.expires
    payment_hash, _, _ = upstream.invoice
    body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0],
                max_commitment_sats=15_000)
    before = journey.money_rows()
    w.stop_engine()
    queued = w.request('POST', '/v1/machines', body, tenant, 'paid-gap-create', status=202)
    op = str(UUID(queued['id']))
    # PRV-9 (ADR-0056): only the first key is bound to the create; its row records that
    # registration's identifier. Key 2 copies the create's tag and key 3 has none.
    upstream.keys.update({1: op, 2: op, 3: 'operator-fixture'})
    reserve = snapshot(w, op)['commitment']
    assert reserve['state'] == 'open' and reserve['reserved_sats'] >= 10_000
    # Age only this fixture's retained evidence past the 120s delivery and 900s negative windows.
    marked = datetime.now(timezone.utc) - timedelta(minutes=20)
    history = dict(ssh_key=dict(id=1), order=dict(vm_id='1', subscription_id='1'), invoice_requested={},
                   invoice=dict(provider_payment_id=payment_hash, decoded=dict(
                       payment_hash=payment_hash, amount_msat=10_000_000, expires_at=expires)),
                   payable=dict(status='payable'),
                   payment=dict(status='paid', payment_hash=payment_hash, amount_msat=10_000_000,
                                read_at=marked.isoformat()),
                   delivery_in_progress=dict(matched_in_progress=True))
    w.h.sql(f"""BEGIN;
        UPDATE provisiond.operations SET status='needs_reconciliation', request=NULL,
          claim_number=1, about_to_order_at='{marked}', mutation_wait_ended_at='{marked}',
          request_summary=request_summary||'{{"temporary_key_ids":["1"]}}' WHERE id='{op}';
        INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome,recorded_at)
          SELECT '{op}', key, value, '{marked}' FROM jsonb_each('{json.dumps(history)}'::jsonb);
        INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
          SELECT id, tenant_id, provider_account, 'BTC' FROM provisiond.operations WHERE id='{op}';
        COMMIT;""")
    w.start_engine()

    def completed_read(status):
        seen = False
        for event in w.events('engine'):
            if event.get('event') == 'lnvps_request':
                seen |= journey.request_shape(event['request']) == ('GET', '/api/v1/vm/1', status)
            if seen and event.get('event') == 'resolution_sweep_complete':
                return journey.steps_for(op)['resolution_read']

    for stage, code in [('incomplete', 200), ('outage', 503)]:
        upstream.stage = stage
        observed = eventually(lambda: completed_read(code))
        assert observed['matched_in_progress'] is True, f'{stage} cleared the paid match'
        assert snapshot(w, op)['commitment'] == reserve, f'{stage} released the reserve'
        assert journey.money_rows() == before
        assert upstream.deleted_keys == [], "PRV-9 retains a pending create's key"
    upstream.stage = 'delivered'
    # OPS-32: a paid order that stopped has a machine with no row, and only the operator can attach it.
    eventually(lambda: cleanup_reports(w.h, 'machine') == {'1'})
    eventually(lambda: journey.steps_for(op)['resolution_read'].get('machine', {}).get('expires') == expires)
    w.stop_engine()
    # API-58/OPS-27: the local fixture supplies an existing suspended tenant.
    # Hold the engine down so the settlement transaction alone can enqueue cleanup.
    w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant['tenant_id']}'")
    path = f'/v1/operations/{op}/actions/resolve'
    body = dict(resolution='observed', external_id='1', operator_ref='paid-gap-fixture')
    response = operator(w, path, body, 'paid-gap-resolution')
    assert operator(w, path, body, 'paid-gap-resolution') == response
    final = snapshot(w, op)
    (debit,) = appended_ledger(before, journey.money_rows())
    assert final['operation']['resolution'] == 'observed'
    assert final['commitment']['state'] == 'open' and final['commitment']['reserved_sats'] == reserve['reserved_sats'] - 10_000
    assert debit['kind'] == 'first_unit_debit' and debit['amount_sats'] == -10_000
    assert final['machines'][0]['first_unit_debit_id'] == debit['id']
    cancellations = w.h.sql(f"""SELECT o.id FROM provisiond.operations o
        JOIN provisiond.episodes e ON e.id=o.episode_id AND e.current_operation_id=o.id
        JOIN provisiond.operations c ON c.machine_id=o.machine_id
        WHERE c.id='{op}' AND o.kind='delete' AND o.status='queued'
          AND o.requested_by='system' AND o.system_reason='tenant_suspended'
          AND e.key='delete' AND e.reasons ? 'tenant_suspended'""").splitlines()
    assert len(cancellations) == 1, 'OPS-27 must enqueue exactly one cancellation on suspended pay-first attach'
    w.h.event('ops33_ldg39_paid_gap', commitment_retained=True, first_unit_debit_sats=debit['amount_sats'])

    # The pinned provider keeps the registration while a VM references it.
    w.start_engine()
    eventually(lambda: upstream.vm_delete_started)
    pass_count = len(w.events('engine', 'account_pass_complete'))
    eventually(lambda: len(w.events('engine', 'account_pass_complete')) >= pass_count + 2)
    assert upstream.deleted_keys == [], 'PRV-9 sweep must retain keys used by the provider VM'

    assert cleanup_reports(w.h, 'machine') == set(), 'the machine has its row'

    upstream.stage = 'gone'
    w.wait_status(cancellations[0], 'succeeded')
    pass_count = len(w.events('engine', 'account_pass_complete'))
    eventually(lambda: len(w.events('engine', 'account_pass_complete')) >= pass_count + 2)
    assert upstream.deleted_keys == [1], "PRV-9 must sweep the settled operation's owned key once unbound"
    assert set(upstream.keys) == {2, 3}, 'PRV-9 must retain keys without registration evidence'
    assert cleanup_reports(w.h) == {'2', '3'}, 'PRV-9 must report each key with no stored owner'


iteration_only = unittest.skipIf(os.environ.get('PROVISIOND_BLOCKING_UNITS') == '1',
                                 'real PostgreSQL journey runs in the iteration gate')


@contextmanager
def journey_database(variant='default'):
    cache = journey_target(os.environ.get('CARGO_TARGET_DIR', 'target'))
    ready = cache / WARM_BUILD / 'ready.json'
    prepared = variant == 'default' and ready.exists() and json.loads(ready.read_text())['source'] == checkout_identity()
    root = Path(os.environ['PROVISIOND_HARNESS_ROOT'])
    unit = os.environ['PROVISIOND_HARNESS_UNIT']
    with patch.multiple(harness, ROOT=root, UNIT=unit), \
            invocation(root, 1, journey_variant=variant, prepared=prepared), worker_slot():
        h = Harness('journey', 20261124)
        try:
            yield h
        except BaseException:
            # A test that fails before its own cleanup would leave servers and a listener that keep the process.
            if not any(e['event'] == 'cleanup_complete' for e in h.events):
                h.cleanup()
            raise


def disable_orders(w, account):
    w.stop_engine()
    w.stop_api()
    w.h.sql(f"""UPDATE provisiond.provider_accounts
        SET descriptor=jsonb_set(descriptor, '{{allow_orders}}', 'false')
        WHERE account='{account}'""")
    # Restart the API with the retained accounts, offers and machine rows.
    Workflow.launch_api(w)
    w.start_engine()


def assert_create_disabled(w, tenant, body):
    result = w.request('POST', '/v1/machines', body, tenant, 'stopped-new', status=501)
    error = result['error']
    assert error['kind'] == 'unsupported' and error['retryable'] is False
    assert error['details'] == dict(provider_account=tenant['account'], capability='provision_virtual')


# OVR-20 / PRV-51 / CNF-375. This wallet lives in the test controller.
# The simulated provider reveals settlement only when the test publishes it.
class SimulatedPayer:
    def __init__(self, cap_sats, read_payable, *, expected_payee=None):
        self.cap_sats = cap_sats
        self.read_payable = read_payable
        self.expected_payee = expected_payee
        self.payments = {}

    def pay(self, operation, approval, invoice):
        payment_hash, encoded, amount_msat = invoice
        if approval != (operation, payment_hash):
            return 'unapproved'
        record = self.read_payable(operation)
        if record is None or record['encoded_invoice'] != encoded:
            return 'unrecorded'
        decoded = record['decoded']
        if self.expected_payee is not None and decoded['payee_pubkey'] != self.expected_payee:
            return 'unexpected_payee'
        if (decoded['payment_hash'], decoded['amount_msat'], decoded['network']) != (
                payment_hash, amount_msat, 'regtest'):
            return 'mismatch'
        if payment_hash in self.payments:
            return 'duplicate'
        # Round the outgoing amount up and include the fixture's one-sat fee.
        outgoing_sats = (amount_msat + 999) // 1000 + 1
        if sum(self.payments.values()) + outgoing_sats > self.cap_sats:
            return 'over_cap'
        self.payments[payment_hash] = outgoing_sats
        return 'paid'


# Public fixture scalars for the loopback signer. Payment stays in SimulatedPayer.
SECP_FIELD = 2**256 - 2**32 - 977
SECP_ORDER = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141
SECP_GENERATOR = (0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798,
                  0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8)


def point_add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    x, y = a
    u, v = b
    if x == u and (y + v) % SECP_FIELD == 0:
        return None
    num, den = (3 * x * x, 2 * y) if a == b else (v - y, u - x)
    slope = num * pow(den, -1, SECP_FIELD) % SECP_FIELD
    new_x = (slope**2 - x - u) % SECP_FIELD
    return new_x, (slope * (x - new_x) - y) % SECP_FIELD


def fixture_signature(message, key):
    digest = sha256(message).digest()
    nonce = int.from_bytes(sha256(key.to_bytes(32, 'big') + digest).digest(), 'big') % SECP_ORDER
    point, current, bits = None, SECP_GENERATOR, nonce
    while bits:
        if bits & 1:
            point = point_add(point, current)
        current = point_add(current, current)
        bits >>= 1
    x, y = point
    r = x % SECP_ORDER
    s = (int.from_bytes(digest, 'big') + r * key) * pow(nonce, -1, SECP_ORDER) % SECP_ORDER
    recovery = (2 if x >= SECP_ORDER else 0) | (y & 1)
    if s > SECP_ORDER // 2:
        s = SECP_ORDER - s
        recovery ^= 1
    return r.to_bytes(32, 'big') + s.to_bytes(32, 'big') + bytes([recovery])


def simulated_invoice(now, amount_msat=10_000_000, *, expiry=3600, signing_key=1,
                      payment_hash='11' * 32, corrupt_signature=False):
    alphabet = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l'
    # An amountless invoice carries no amount in its human-readable part.
    hrp = 'lnbcrt' if amount_msat is None else f'lnbcrt{amount_msat * 10}p'

    def digits(value, width):
        return [(value >> shift) & 31 for shift in range((width - 1) * 5, -1, -5)]

    words = digits(int(now.timestamp()), 7)
    words += [alphabet.index('p'), 1, 20] + digits(int(payment_hash, 16) << 4, 52)
    words += [alphabet.index('s'), 1, 20] + [0] * 52
    words += [alphabet.index('d'), 0, 2, 12, 4]
    lifetime = digits(expiry, max(1, (expiry.bit_length() + 4) // 5))
    words += [alphabet.index('x'), 0, len(lifetime)] + lifetime
    payload = 0
    for word in words:
        payload = (payload << 5) | word
    bits = len(words) * 5
    payload = (payload << (-bits % 8)).to_bytes((bits + 7) // 8, 'big')
    signature = fixture_signature(hrp.encode() + payload, signing_key)
    if corrupt_signature:
        signature = signature[:-1] + bytes([4])
    words += digits(int.from_bytes(signature, 'big'), 104)
    checksum = 1
    expanded = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    for word in expanded + words + [0] * 6:
        top, checksum = checksum >> 25, ((checksum & 0x1ffffff) << 5) ^ word
        for bit, generator in enumerate((0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)):
            if top & (1 << bit):
                checksum ^= generator
    checksum ^= 1
    words += [(checksum >> shift) & 31 for shift in range(25, -1, -5)]
    return payment_hash, hrp + '1' + ''.join(alphabet[word] for word in words), amount_msat


@contextmanager
def lnvps_database(*, paid=False, custom=False, saved_methods=(), rate_available=True,
                   pilot_cap=None, invoice_msat=10_000_000, late_delivery=False, reject_delete=False,
                   evidence='pilot', rate_age=timedelta(0), lose_invoice_reply=False,
                   standard_throttle_gb=None, price_msat=10_000_000,
                   daily_ceiling=100_000, monthly_ceiling=200_000, held_sats=None, journey_type=LnvpsJourney):
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(days=30)).replace(microsecond=0).isoformat()
    invoice = simulated_invoice(now, invoice_msat)
    # CNF-379/380 fixture: 42,283 EUR/BTC is 1,000,000/42,283 sats per cent.
    upstream = SimpleNamespace(stage='incomplete' if paid else 'absent', keys={}, deleted_keys=[],
                               vm_delete_started=False, paid=paid, renewal=True, requests=Counter(), received=Counter(),
                               expires=expires, invoice=invoice, eur_rate=42_283,
                               payment_expires=None, machine_expires=None, balances=[],
                               rate_updated=(now - rate_age).isoformat(), payment_page_complete=True,
                               historical_payments=[], machine_overrides={}, payment_lightning=None,
                               before_invoice_read=lambda: None, before_payment_read=lambda: None,
                               after_key_upload=lambda: None, after_order=lambda: None, before_renewal_off=lambda: None,
                               after_vm_delete=lambda: None, before_key_list_reply=lambda: None,
                               invoice_issued=True, credential_refused=False, refuse_from=None, key_data={}, next_key_id=1,
                               attached_key=1 if paid else None, enumeration_blocked=False,
                               redirect_path=None, malformed_key_reply=False, delete_status=None,
                               drop_reply=None, payments_status=None, unreadable={})
    template = dict(id=1, name='Fixture monthly VM', region=dict(id=1), transfer_gb=None,
                    cost_plan=dict(currency='BTC', amount=price_msat, interval_amount=1, interval_type='month'))
    upstream.standard_template = template
    catalogue = dict(templates=[template])
    account_overrides = {}
    if standard_throttle_gb is not None:
        # Standard offers with a transfer quota take their bound from the descriptor.
        template['transfer_gb'] = standard_throttle_gb
        account_overrides = dict(
            traffic_bound={'1': dict(throttled_no_overage_gb=standard_throttle_gb)},
            traffic_evidence=[dict(
                offer='1', throttled_no_overage_gb=standard_throttle_gb, billed_overage=False,
                post_pay_traffic=False, observed_on=(now.date() - timedelta(days=1)).isoformat(),
                reference='fixture provider terms')])
    if custom:
        spec = dict(pricing_id=7, cpu=1, memory=1 << 30, disk=10 << 30, disk_type='ssd',
                    disk_interface='pcie', transfer_gb=500)
        bounds = dict(id=7, name='Fixture custom VM', region=dict(id=1), interval_type='month', interval_amount=1,
                      min_cpu=1, max_cpu=1, min_memory=1 << 30, max_memory=24 << 30,
                      min_ip4=1, max_ip4=1, min_ip6=1, max_ip6=1,
                      disks=[dict(disk_type='ssd', disk_interface='pcie', min_disk=10 << 30, max_disk=500 << 30)],
                      transfer=dict(min=500, max=200_000, default=1_000))
        catalogue = dict(templates=[], custom_template=[bounds, dict(bounds, id=9, interval_type='hour')])
        valid = dict(spec, id='monthly-fixture', name='Fixture monthly custom VM')
        variants = [dict(cpu=2), dict(memory=1), dict(disk_type='hdd'), dict(ip4_count=2),
                    dict(ip6_count=0), dict(transfer_gb=499), dict(pricing_id=9)]
        account_overrides = dict(currency='EUR', custom_offers=[valid] + [
            dict(valid, id=f'ineligible-{i}') | change for i, change in enumerate(variants)])
    if pilot_cap is not None:
        # OVR-20 / D-110: the pilot admission record approves the basis. PRV-13b evidence for
        # the throttle sits in that record or in the account's provider-notes evidence.
        account_overrides['internal_pilot'] = dict(
            max_invoice_sats=pilot_cap, max_daily_invoice_sats=daily_ceiling,
            max_monthly_invoice_sats=monthly_ceiling, dedicated_payer=True, operator_only=True,
            eur_rate=dict(source='lnvps_exchange_rate', max_age_seconds=900,
                          offers=['custom:monthly-fixture'], approval='fixture admission record'))
        terms = [dict(offer='custom:monthly-fixture', throttled_no_overage_gb=500, billed_overage=False,
                      post_pay_traffic=False, observed_on=(now.date() - timedelta(days=1)).isoformat(),
                      reference=f'fixture {evidence}')]
        if evidence == 'pilot':
            account_overrides['internal_pilot']['traffic_evidence'] = terms
        else:
            account_overrides['traffic_evidence'] = terms
    if late_delivery:
        account_overrides.update(delivery_seconds=3, negative_seconds=1)
    vm = dict(id=1, template=template, image=dict(id=1), ssh_key=dict(id=1), subscription_id=1,
              created=now.isoformat(), mac_address='02:00:00:00:00:01',
              status=dict(state='running'), ip_assignments=[dict(ip='192.0.2.1/24')])
    if custom:
        vm['template'] = dict(id=8, region=template['region'])

    unpaid_vm = dict(vm, expires=None, status=dict(state='unknown'), ip_assignments=[],
                     mac_address='ff:ff:ff:ff:ff:ff')

    def accepts_login(address, public_key):
        """CNF-386: offline authentication against the key attached to the delivered VM."""
        return (upstream.stage == 'delivered'
                and address in [entry['ip'].split('/')[0] for entry in vm['ip_assignments']]
                and upstream.key_data.get(upstream.attached_key) == public_key)

    upstream.accepts_login = accepts_login

    class Provider(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_):
            pass

        def parse_request(self):
            parsed = super().parse_request()
            if parsed:
                upstream.received[self.command, self.path] += 1
                upstream.credential_refused |= (self.command, self.path) == upstream.refuse_from
                if upstream.drop_reply == (self.command, self.path, 'before'):
                    return self.drop()
            return parsed

        def drop(self):
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return False

        def reply(self, status, data):
            if upstream.drop_reply == (self.command, self.path, 'after'):
                return self.drop()
            if upstream.credential_refused:
                status, data = 401, None
            upstream.requests[self.command, self.path, status] += 1
            data = upstream.unreadable.get((self.command, self.path), data)
            value = (dict(error='fixture refusal') if status >= 400 else
                     data if self.path.endswith('/payments') else dict(data=data))
            encoded = json.dumps(value).encode()
            try:
                pause = getattr(upstream, 'pause_reply', None)
                if pause and pause[:2] == (self.command, self.path) and not pause[2]:
                    pause[3].set()
                    pause[4].wait(10)
                self.send_response(status)
                self.send_header('Content-Length', str(len(encoded)))
                self.send_header('Connection', 'close')
                if status == 303:
                    self.send_header('Location', '/redirect-target')
                self.end_headers()
                if pause and pause[:2] == (self.command, self.path) and pause[2]:
                    self.wfile.write(encoded[:1])
                    pause[3].set()
                    pause[4].wait(10)
                    encoded = encoded[1:]
                self.wfile.write(encoded)
            except (BrokenPipeError, ConnectionResetError):
                # CNF-386 drill: the engine was killed while this request was in flight.
                pass

        def do_GET(self):
            payment_hash, encoded, _ = upstream.invoice
            stage = upstream.stage
            if self.path == '/api/v1/subscriptions/1/payments':
                upstream.before_payment_read()
                if upstream.payments_status:
                    self.reply(upstream.payments_status, None)
                    return
                payment = dict(id=payment_hash, subscription_id=1, expires=upstream.payment_expires or expires,
                               payment_type='Purchase', is_paid=upstream.paid,
                               data=dict(lightning=upstream.payment_lightning or encoded))
                payments = [payment, *upstream.historical_payments] if upstream.invoice_issued else []
                if stage == 'gone' and upstream.paid:
                    # A deletion credits the unused time, and lists it as one more paid entry.
                    payments = [dict(payment, id='ee'*32, payment_type='Refund', data=dict(lightning='')), *payments]
                total = len(payments) + (not upstream.payment_page_complete)
                self.reply(200, dict(data=payments, total=total, limit=50, offset=0))
                return
            if self.path == '/api/v1/vm/1/renew':
                upstream.invoice_issued = True
                upstream.before_invoice_read()
                payment_hash, encoded, _ = upstream.invoice
                if lose_invoice_reply:
                    self.reply(503, None)
                    return
            if stage == 'unpaid':
                machine = unpaid_vm
            elif stage == 'incomplete':
                machine = dict(unpaid_vm, expires=upstream.machine_expires or expires, status=dict(state='creating'))
            else:
                machine = dict(vm, expires=(upstream.machine_expires or expires) if stage == 'delivered' else None,
                               **(upstream.machine_overrides if stage == 'delivered' else {}))
            if self.path == '/api/v1/vm' and upstream.enumeration_blocked:
                self.reply(503, None)
                return
            machine = dict(machine, ssh_key=dict(id=upstream.attached_key))
            keys = [dict(id=key, name=name,
                         vms=[1] if key == upstream.attached_key and stage in ('unpaid', 'delivered') else [])
                    for key, name in upstream.keys.items()]
            data = {
                '/api/v1/ssh-key': keys,
                # The real provider lists an order as a machine from the moment it is accepted.
                '/api/v1/vm': [machine] if stage not in ('absent', 'gone') else [],
                '/api/v1/vm/templates': catalogue,
                '/api/v1/account/credit': dict(balance=0, currency='EUR', balances=upstream.balances, auto_apply=False),
                '/api/v1/payment-methods': list(saved_methods),
                '/api/v1/exchange-rate': dict(base='BTC', rates=dict(EUR=upstream.eur_rate),
                                              updated=upstream.rate_updated),
                '/api/v1/vm/1': machine if stage not in ('absent', 'gone') else None,
                '/api/v1/subscriptions/1': dict(id=1, expires=expires if upstream.paid else None,
                                                is_active=upstream.paid and stage != 'gone',
                                                auto_renewal_enabled=upstream.renewal),
                '/api/v1/vm/1/renew': dict(id=payment_hash, vm_id=1, data=dict(lightning=encoded)),
            }.get(self.path)
            if self.path == '/api/v1/exchange-rate':
                if 'Authorization' in self.headers:
                    self.reply(400, None)
                    return
                if not rate_available:
                    self.reply(503, None)
                    return
            status = 503 if self.path == '/api/v1/vm/1' and stage == 'outage' else 200 if data is not None else 404
            if self.path == '/api/v1/ssh-key':
                upstream.before_key_list_reply()
            self.reply(status, data)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path == '/api/v1/vm/custom-template/price' and custom:
                if body == dict(spec, ip4_count=1, ip6_count=1) and 'Authorization' not in self.headers:
                    self.reply(200, dict(currency='EUR', amount=450, interval_amount=1, interval_type='month'))
                else:
                    self.reply(400, None)
            elif self.path == '/api/v1/ssh-key' and not upstream.keys:
                key = upstream.next_key_id
                upstream.next_key_id += 1
                upstream.keys[key] = body['name']
                upstream.key_data[key] = body['key_data']
                upstream.after_key_upload()
                reply = {} if upstream.malformed_key_reply else dict(id=key, name=body['name'])
                self.reply(303 if self.path == upstream.redirect_path else 200, reply)
            elif custom and self.path == '/api/v1/vm/custom-template' and upstream.stage == 'absent' and (
                    body.get('ssh_key_id') in upstream.keys
                    and body == dict(spec, ip4_count=1, ip6_count=1, image_id=1, ssh_key_id=body['ssh_key_id'])
                    and 'Authorization' in self.headers):
                upstream.stage, upstream.attached_key = 'unpaid', body['ssh_key_id']
                self.reply(200, dict(unpaid_vm, ssh_key=dict(id=upstream.attached_key)))
            elif (not custom and self.path == '/api/v1/vm' and upstream.stage == 'absent'
                  and body.get('ssh_key_id') in upstream.keys
                  and body == {'template_id': 1, 'image_id': 1, 'ssh_key_id': body['ssh_key_id']}):
                upstream.stage, upstream.attached_key = 'unpaid', body['ssh_key_id']
                upstream.after_order()
                self.reply(303 if self.path == upstream.redirect_path else 200,
                           dict(unpaid_vm, ssh_key=dict(id=upstream.attached_key)))
            else:
                self.reply(409, None)

        def do_PATCH(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path == '/api/v1/subscriptions/1' and body == {'auto_renewal_enabled': False}:
                upstream.before_renewal_off()
                upstream.renewal = False
                self.reply(200, dict(id=1, expires=None, is_active=False, auto_renewal_enabled=False))
            else:
                self.reply(404, None)

        def do_DELETE(self):
            if self.path == '/api/v1/vm/1':
                upstream.vm_delete_started = True
                upstream.after_vm_delete()
                status = upstream.delete_status or (303 if self.path == upstream.redirect_path
                                                    else 409 if reject_delete else 200)
                self.reply(status, None)
            elif self.path.startswith('/api/v1/ssh-key/'):
                key = int(self.path.rsplit('/', 1)[1])
                if key == upstream.attached_key and upstream.stage in ('unpaid', 'delivered'):
                    self.reply(400, None)
                elif key not in upstream.keys:
                    self.reply(404, None)
                else:
                    del upstream.keys[key]
                    upstream.key_data.pop(key, None)
                    upstream.deleted_keys.append(key)
                    self.reply(200, None)
            else:
                self.reply(404, None)

    with journey_database() as h:
        path = h.root / 'fixture-signer'
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as out:
            out.write(secrets.token_hex(32))
        # LDG-53/75: the simulator supplies the payables read and alarm with confirmed outputs.
        parameters = None if held_sats is None else dict(PARAMETERS, channel_balance_treatment='exclude_encumbered')
        args = SimpleNamespace(smoke=False, key_file=path, run_dir=h.root, account_overrides=account_overrides,
                               parameters=parameters, holdings_sats=held_sats)
        journey = journey_type(h, args)
        try:
            h.release_port(h.ports[5])
            with GatedServer(('127.0.0.1', h.ports[5]), Provider) as server:
                upstream.server = server
                args.base_url = f'http://127.0.0.1:{server.server_port}'
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    Journey.boot(journey)
                    if custom:
                        journey.enrol()
                        journey.fund()
                        if pilot_cap is not None:
                            journey.top_up()
                    else:
                        journey.offer, = listed_offers(h)
                        if price_msat == 10_000_000:
                            journey.customer()
                        else:
                            # customer() expects the whole-satoshi quote. Fund this tenant the same way.
                            journey.enrol()
                            journey.fund()
                            journey.top_up()
                    yield journey, upstream
                finally:
                    server.shutdown()
                    thread.join()
        finally:
            path.unlink(missing_ok=True)
            assert journey.cleanup()


def listed_offers(h):
    return eventually(lambda: json.loads(h.sql(
        "SELECT offers::text FROM provisiond.offer_listings WHERE provider_account='lab'") or '[]'))


PROVIDER_SECRET = 'TEST-ONLY-PROVIDER-SECRET'


def refresh_offers(w):
    """The engine reads the catalogue again at its next start."""
    w.stop_engine()
    w.h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 day'")
    w.start_engine()


def kept_in(w):
    """Where a secret of the provider's replies is found: in the whole store, or in a log of the service."""
    stored = w.h.run(['pg_dump', '-h', '127.0.0.1', '-p', str(w.h.ports[0]), '-U', 'administrator', '-d', 'postgres',
                      '--data-only', '--inserts']).stdout
    assert 'INSERT INTO provisiond.offer_listings' in stored
    logs = [p.read_text() for child in w.children if getattr(child, 'name', None) in ('api', 'engine') for p in (child.log, child.error)]
    return [place for place, text in (('store', stored), ('log', ''.join(logs))) if PROVIDER_SECRET in text]


def submit_order(journey, key):
    w, tenant = journey.workflow, journey.tenant
    (offer,) = listed_offers(w.h)
    body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0],
                max_commitment_sats=15_000)
    op = str(UUID(w.request('POST', '/v1/machines', body, tenant, key, status=202)['id']))
    return op


def payable_order(journey, key):
    op = submit_order(journey, key)
    eventually(lambda: journey.payable_invoice(op))
    return op


def pay_eur_pilot(journey, upstream, key):
    op = payable_order(journey, key)
    payer = SimulatedPayer(10_919, journey.payable_invoice)
    assert payer.pay(op, (op, upstream.invoice[0]), upstream.invoice) == 'paid'
    return op


def removed_order(journey, upstream, key, payment_hash):
    """PRV-51: an unpaid order whose invoice ended 400 seconds ago, while the engine was stopped, and that the
    provider has since removed. The invoice is made to last an hour, and its recorded end then moves back."""
    w = journey.workflow
    made = datetime.now(timezone.utc).replace(microsecond=0)
    end, ended = made + timedelta(hours=1), made - timedelta(seconds=400)
    upstream.invoice, upstream.payment_expires = simulated_invoice(made, payment_hash=payment_hash), end.isoformat()
    op = submit_order(journey, key)
    wanted = 'payment' if upstream.paid else 'payable'
    eventually(lambda: journey.steps_for(op).get(wanted))
    w.stop_engine()
    moved = [f'{t:%Y-%m-%dT%H:%M:%SZ}' for t in (end, ended)]
    rows = w.h.sql(f"""SET session_replication_role=replica; UPDATE provisiond.pay_first_steps
        SET outcome=replace(outcome::text,'{moved[0]}','{moved[1]}')::jsonb WHERE operation_id='{op}' AND outcome::text LIKE '%{moved[0]}%'
        RETURNING step""").splitlines()
    assert 'invoice' in rows, rows
    upstream.stage, upstream.payments_status = 'absent', 404
    return op, ended


def expire_operation_receipts(w, op):
    w.h.sql(f"""UPDATE provisiond.idempotency_records SET expires_at=clock_timestamp()-interval '1 second'
               WHERE resource_kind='operation' AND resource_id='{op}'""")


def age_deleted_machine(w, machine):
    aged = w.h.sql(f"""WITH aged AS (
        UPDATE provisiond.machines SET meter_stopped_at=clock_timestamp()-interval '2 days'
        WHERE id='{machine}' AND state='deleted' RETURNING id
    ) SELECT id FROM aged""")
    assert aged == machine


def retire(w, op):
    """STO-33: age only this operation's receipts and wait for retention to prune its row."""
    expire_operation_receipts(w, op)
    eventually(lambda: w.h.sql(f"""SELECT (SELECT count(*) FROM provisiond.operations WHERE id='{op}')
        ||':'||(SELECT count(*) FROM provisiond.retired_operations WHERE id='{op}')""") == '0:1')


def check_declarations(test, created, capabilities, fields, paths):
    """CNF-18 (DOM-10, DOM-15, PRV-44): the engine's descriptor against the table of one driver. Each capability and
    each field with a value has a request or a stored value that came of it, and a field without one says so."""
    sold = created['operation']['request_summary']['offer']
    declared = sold['accepted_terms']['pricing_descriptor']
    paths = dict(paths, cancellation_bound=sold['declared_cancellation_bound'][:10] == declared['cancellation_bound'][sold['offer_id']])
    test.assertEqual(set(declared['capabilities']), set(capabilities))
    names = ('account', 'kind', 'ordering_channels', 'evidence_sources', 'visibility_window', 'cancellation_bound', 'traffic_bound',
             'billing_unit', 'rescue_address_family', 'surviving_attachments')
    test.assertEqual({name: declared[name] for name in names}, fields)
    test.assertEqual([name for name, seen in (capabilities | paths).items() if not seen], [])
    test.assertEqual(set(paths), {'ordering_channels', *(name for name in ('evidence_sources', *names[5:8]) if fields[name])})


def order_coverage(h):
    """STO-61/LDG-75: the retained attribution, each order's matched cost and uncovered accrual."""
    coverage = json.loads(h.sql("""SELECT jsonb_build_object(
        'orders',(SELECT COALESCE(jsonb_object_agg(operation_id,to_jsonb(a)),'{}')
                  FROM provisiond.pay_first_attribution a),
        'costs',(SELECT COALESCE(jsonb_agg(jsonb_build_array(
                    operation_id,record,cause,currency,native_minor,month,discharged)),'[]')
                 FROM provisiond.pay_first_order_costs),
        'uncovered',(SELECT COALESCE(jsonb_agg(jsonb_build_array(provider_account,currency,month,native_minor)),'[]')
                     FROM provisiond.pay_first_uncovered_cost))::text"""))
    coverage['costs'].sort()
    return coverage


def unpaid_order(h, paid, native_minor):
    """LDG-75 fixture: another order of the same tenant whose invoice stays unpaid. Its cost is
    an estimate of the kind recorded before only confirmed payments opened deficiencies."""
    op, payment_hash = str(uuid4()), '22' * 32
    order = order_coverage(h)['orders'][paid]
    basis = order['basis']
    steps = dict(order=dict(vm_id='2', subscription_id='2'), invoice_requested=dict(basis=basis),
                 invoice=dict(provider_payment_id=payment_hash,
                              decoded=dict(order['invoice'], payment_hash=payment_hash)),
                 payable=dict(status='payable'))
    h.sql(f"""BEGIN;
        INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
          VALUES('{op}','{order['tenant_id']}','lab','{basis['currency']}');
        INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
          SELECT '{op}', key, value FROM jsonb_each('{json.dumps(steps)}'::jsonb);
        INSERT INTO provisiond.operator_deficiencies(provider_account,subject_kind,subject_id,operation_id,
            cause,absorbed_seconds,native_minor,currency,rate_num,rate_den,idempotency_key)
          VALUES('lab','operation','{op}','{op}','unrecoverable_first_unit',0,{native_minor},
            '{basis['currency']}',{basis['rate_num']},{basis['rate_den']},
            'unrecoverable_first_unit:lab:{payment_hash}');
        COMMIT;""")
    return op, h.sql(f"""SELECT to_char(opened_at AT TIME ZONE 'UTC','YYYY-MM')
        FROM provisiond.operator_deficiencies WHERE operation_id='{op}'""")


def cleanup_reports(h, kind='key'):
    """PRV-9/OPS-32: the key registrations, or machines, the latest complete account pass kept and reported."""
    rows = h.sql(f"SELECT resource_id FROM provisiond.cleanup_reports WHERE resource_kind='{kind}'")
    return set(rows.splitlines()) if rows else set()


def account_passes(w, count=2):
    """Wait for whole account passes and resolution sweeps, with the alarms that follow a sweep, that
    started after this call."""
    def ended():
        return len(w.events('engine', 'account_pass_complete')), len(w.events('engine', 'resolution_sweep_complete'))
    passes, sweeps = ended()
    eventually(lambda: (now := ended()) and now[0] >= passes + count and now[1] >= sweeps + count + 1)


class SpendFixture:
    """Use the deployed decision function with a clock installed only in this database."""

    def __init__(self, journey, *, instant='2027-01-01T00:00:00Z'):
        self.journey = journey
        self.h = journey.h
        self.h.sql(f"""CREATE TABLE fixture.decision_clock (
                operation_id uuid PRIMARY KEY, instant timestamptz NOT NULL, anchor timestamptz);
            CREATE FUNCTION fixture.decision_instant(transaction_time timestamptz, op uuid)
                RETURNS timestamptz LANGUAGE sql STABLE AS $$
                SELECT COALESCE((SELECT CASE WHEN anchor IS NULL THEN instant
                    ELSE instant + (transaction_time-anchor) END FROM fixture.decision_clock
                    WHERE operation_id=op), '{instant}'::timestamptz) $$;
            GRANT SELECT ON fixture.decision_clock TO app;
            DO $clock$
            DECLARE
                definition text := pg_get_functiondef('provisiond.record_pay_first_decision(uuid)'::regprocedure);
            BEGIN
                ASSERT position(':= now();' IN definition)>0, 'decision clock must be transaction-start time';
                EXECUTE replace(definition, ':= now();', ':= fixture.decision_instant(now(), op);');
            END $clock$;""")

    def account(self, label, day, month):
        self.h.sql(f"""INSERT INTO provisiond.provider_accounts(account,assignable,descriptor)
            SELECT '{label}',false,jsonb_build_object('internal_pilot',jsonb_build_object(
                'max_invoice_sats',12000,'max_daily_invoice_sats',{day},'max_monthly_invoice_sats',{month},
                'dedicated_payer',true,'operator_only',true))""")
        return label

    def stage(self, account, instant, *, crossing=False, amount=10_643_000, payee=None):
        op = uuid4()
        anchor = "now()+interval '2 seconds'" if crossing else 'NULL'
        # Start at the database entry after decoding. Driver tests exercise signed replies.
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        key = payee or f'02{SECP_GENERATOR[0]:064x}'
        payload = json.dumps(dict(status='recorded', decoded=dict(
            payee_pubkey=key, payment_hash='12' * 32, amount_msat=amount, expires_at=expires)))
        self.h.sql(f"""BEGIN;
            INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
                VALUES('{op}','{self.journey.tenant['tenant_id']}','{account}','BTC');
            INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome) VALUES
                ('{op}','invoice_requested','{{"basis":{{"admission_cap_msat":12000000}}}}'),
                ('{op}','invoice',$invoice${payload}$invoice$);
            INSERT INTO fixture.decision_clock VALUES('{op}','{instant}',{anchor});
            COMMIT;""")
        return op

    def decide(self, op):
        return self.h.sql(f"""SELECT provisiond.record_pay_first_decision('{op}');""", role='app') == 't'

    def evidence(self, op):
        return json.loads(self.h.sql(f"""SELECT json_build_array(provider_account,
            to_char(decided_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"'),
            decoded_amount_msat,status,reason) FROM provisiond.pay_first_decisions
            WHERE operation_id='{op}'""") or 'null')

    @contextmanager
    def lock(self, account):
        h = self.h
        command = ['psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-h', '127.0.0.1', '-p',
                   str(h.ports[0]), '-U', 'administrator', 'postgres']
        with subprocess.Popen(command, env=h.env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as client:
            client.stdin.write(f"BEGIN;\nSELECT account FROM provisiond.provider_accounts "
                               f"WHERE account='{account}' FOR UPDATE;\n")
            client.stdin.flush()
            assert [client.stdout.readline().strip() for _ in range(2)] == ['BEGIN', account]
            try:
                yield
            finally:
                client.stdin.write('COMMIT;\n\\q\n')
                client.stdin.flush()
                assert client.wait(timeout=5) == 0

    def wait_for_decisions(self, count):
        eventually(lambda: self.h.sql("""SELECT count(*) FROM pg_stat_activity
            WHERE usename='app' AND wait_event_type='Lock'
            AND query LIKE 'SELECT provisiond.record_pay_first_decision%'""") == str(count))


class PilotSpendTests(unittest.TestCase):
    @iteration_only
    def test_unpaid_first_payee_does_not_pin_the_account(self):
        # PRV-51 steps 4–6: the external payer refuses the unexpected signing key.
        with lnvps_database() as (journey, upstream):
            h, w = journey.h, journey.workflow
            expected = f'02{SECP_GENERATOR[0]:064x}'
            payer = SimulatedPayer(10_001, journey.payable_invoice, expected_payee=expected)
            now = datetime.now(timezone.utc).replace(microsecond=0)
            upstream.invoice = simulated_invoice(now, signing_key=2, expiry=8)
            upstream.payment_expires = (now + timedelta(seconds=8)).isoformat()
            first = payable_order(journey, 'unexpected-payee')
            self.assertEqual(payer.pay(first, (first, upstream.invoice[0]), upstream.invoice),
                             'unexpected_payee')
            w.wait_status(first, 'needs_reconciliation')
            upstream.stage = 'absent'
            eventually(lambda: journey.steps_for(first).get('resolution_read', {}).get('all_unpaid_expired'))
            operator(w, f'/v1/operations/{first}/actions/resolve',
                     dict(resolution='absent', operator_ref='fixture-unpaid-expiry'), 'unpaid-payee-absent')
            # PRV-9: once retention removes the row, nothing binds its key, so let the sweep act first.
            eventually(lambda: not upstream.keys)
            retire(w, first)
            w.stop_engine()
            w.start_engine()

            upstream.payment_expires, upstream.renewal = None, True
            upstream.invoice = simulated_invoice(datetime.now(timezone.utc), payment_hash='22' * 32)
            second = submit_order(journey, 'expected-payee')
            verdict = eventually(lambda: h.sql(f"SELECT status||':'||COALESCE(reason,'') "
                                               f"FROM provisiond.pay_first_decisions "
                                               f"WHERE operation_id='{second}'"))
            self.assertEqual(verdict, 'payable:')
            eventually(lambda: journey.payable_invoice(second))
            self.assertEqual(payer.pay(second, (second, upstream.invoice[0]), upstream.invoice), 'paid')
            upstream.paid, upstream.stage = True, 'delivered'
            w.wait_status(second, 'succeeded')
            self.assertNotIn(upstream.attached_key, upstream.deleted_keys,
                             'CNF-386: a later registration receives a fresh identifier')
            self.assertEqual(h.sql("SELECT pubkey FROM provisiond.pay_first_active_payees WHERE provider_account='lab'"),
                             expected)

    @iteration_only
    def test_confirmed_payee_refuses_other_keys_and_can_rotate(self):
        # PRV-51: provider payment pins a key, and the owner can record a verified rotation.
        with lnvps_database(pilot_cap=12_000) as (journey, upstream):
            h, w = journey.h, journey.workflow
            spend = SpendFixture(journey)
            day = '2027-01-01T00:00:00Z'
            other = f'02{point_add(SECP_GENERATOR, SECP_GENERATOR)[0]:064x}'
            paid = spend.stage('lab', day)
            self.assertTrue(spend.decide(paid))
            h.sql(f"""INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                VALUES ('{paid}','payment',jsonb_build_object('status','paid','payment_hash',repeat('12',32)))""",
                  role='app')
            upstream.invoice = simulated_invoice(datetime.now(timezone.utc), signing_key=2)
            wrong = submit_order(journey, 'different-payee')
            self.assert_refused(journey, upstream, wrong, 'payee')
            upstream.stage = 'absent'
            operator(w, f'/v1/operations/{wrong}/actions/resolve',
                     dict(resolution='abandoned', operator_ref='fixture-payee-refusal'), 'different-payee-abandoned')
            eventually(lambda: not upstream.keys)
            upstream.renewal = True
            upstream.invoice = simulated_invoice(datetime.now(timezone.utc), payment_hash='44' * 32)
            pending = payable_order(journey, 'before-payee-rotation')
            self.assertEqual(h.sql("""SELECT to_regprocedure(
                'provisiond.advance_pay_first_payee(text,bigint,text,text)') IS NOT NULL"""), 't')
            active = h.sql("SELECT sequence FROM provisiond.pay_first_active_payees WHERE provider_account='lab'")
            advance = f"SELECT provisiond.advance_pay_first_payee('lab',{active},'{other}','rotation-fixture')"
            self.assertEqual(h.sql(advance, role='app', ok=False), '')
            self.assertEqual(h.sql(advance, role='observer', ok=False), '')
            self.assertTrue(h.sql(advance, role='migrator').isdigit())
            self.assertEqual(h.sql(advance, role='migrator', ok=False), '')
            self.assertIsNone(journey.payable_invoice(pending))
            self.assertTrue(spend.decide(spend.stage('lab', day, payee=other)))
            self.assertFalse(spend.decide(spend.stage('lab', day)))
            self.assertEqual(h.sql("DELETE FROM provisiond.pay_first_payee_history WHERE sequence=" + active,
                                   role='migrator', ok=False), '')
            self.assertEqual(h.sql("""SELECT CASE WHEN payment_step IS NOT NULL THEN 'payment' ELSE operator_ref END
                                       FROM provisiond.pay_first_payee_history ORDER BY sequence"""),
                             'payment\nrotation-fixture')

    @iteration_only
    def test_cnf381_startup_validates_both_ceilings(self):
        # This standard BTC account starts with no opt-in and no pilot settings.
        with lnvps_database() as (journey, _):
            h, w = journey.h, journey.workflow
            w.stop_engine()
            valid = dict(max_invoice_sats=12_000, max_daily_invoice_sats=21_285,
                         max_monthly_invoice_sats=31_929, dedicated_payer=True, operator_only=True)
            for name in ('max_daily_invoice_sats', 'max_monthly_invoice_sats'):
                for value in (None, 0, -1, 1.5):
                    with self.subTest(ceiling=name, value=value):
                        pilot = dict(valid, **{name: value})
                        if value is None:
                            pilot.pop(name)
                        h.sql(f"""UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(
                            descriptor,'{{internal_pilot}}','{json.dumps(pilot)}') WHERE account='lab'""")
                        child = w.start('engine', dict(PROVISIOND_PROVIDER_SIMULATOR='',
                                                        CREDENTIALS_DIRECTORY=str(w.credentials)))
                        self.assertEqual(child.wait(timeout=10), 1)
                        self.assertIn('invalid LNVPS internal_pilot', child.error.read_text())

    @iteration_only
    def test_cnf381_day_boundary_and_concurrent_decisions(self):
        with lnvps_database() as (journey, _):
            spend = SpendFixture(journey)
            last = '2027-01-08T23:59:59Z'
            midnight = '2027-01-09T00:00:00Z'
            for label, cap, expected in [('day-low', 21_285, False), ('day-exact', 21_286, True)]:
                with self.subTest(day=cap):
                    account = spend.account(label, cap, 31_929)
                    self.assertTrue(spend.decide(spend.stage(account, last)))
                    if expected:
                        over = spend.stage(account, last, amount=10_643_001)
                        self.assertFalse(spend.decide(over))
                        self.assertEqual(spend.evidence(over)[-1], 'daily_ceiling')
                    op = spend.stage(account, last)
                    self.assertEqual(spend.decide(op), expected)
                    if not expected:
                        self.assertEqual(spend.evidence(op)[-2:], ['refused', 'daily_ceiling'])
                    op = spend.stage(account, midnight)
                    self.assertTrue(spend.decide(op))
                    self.assertEqual(spend.evidence(op)[:4], [account, midnight, 10_643_000, 'payable'])
            independent = spend.account('day-independent', 21_285, 31_929)
            self.assertTrue(spend.decide(spend.stage(independent, last)))
            race = spend.account('day-race', 21_285, 31_929)
            left, right = (spend.stage(race, last) for _ in range(2))
            with ThreadPoolExecutor(max_workers=2) as pool:
                with spend.lock(race):
                    pending = [pool.submit(spend.decide, op) for op in (left, right)]
                    spend.wait_for_decisions(2)
                self.assertEqual(sorted(result.result() for result in pending), [False, True])

    @iteration_only
    def test_cnf381_gross_survives_unpaid_expiry_and_absent(self):
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000,
                            daily_ceiling=21_285, monthly_ceiling=31_929) as (journey, upstream):
            spend = SpendFixture(journey)
            h, w = journey.h, journey.workflow
            timestamp = datetime.now(timezone.utc).replace(microsecond=0)
            upstream.invoice = simulated_invoice(timestamp, 10_643_000, expiry=8)
            upstream.payment_expires = (timestamp + timedelta(seconds=8)).isoformat()
            first = payable_order(journey, 'unpaid-spend')
            w.wait_status(first, 'needs_reconciliation')
            self.assertIsNone(journey.payable_invoice(first))
            day = '2027-01-01T15:00:00Z'
            self.assertFalse(spend.decide(spend.stage('lab', day)))
            upstream.stage = 'absent'
            path = f'/v1/operations/{first}/actions/resolve'
            body = dict(resolution='absent', operator_ref='fixture-unpaid-expiry')
            eventually(lambda: journey.steps_for(first).get('resolution_read', {}).get('all_unpaid_expired'))
            operator(w, path, body, 'unpaid-absent')
            self.assertEqual(h.sql(f"SELECT resolution FROM provisiond.operations WHERE id='{first}'"), 'absent')
            retire(w, first)
            w.stop_engine()
            w.start_engine()
            op = spend.stage('lab', day)
            self.assertFalse(spend.decide(op))
            self.assertEqual(spend.evidence(op)[-2:], ['refused', 'daily_ceiling'])
            self.assertEqual(spend.evidence(first)[2:4], [10_643_000, 'payable'])

    @iteration_only
    def test_cnf381_gross_survives_payment_debit_refund_and_delete_credit(self):
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000,
                            daily_ceiling=21_285, monthly_ceiling=31_929) as (journey, upstream):
            spend = SpendFixture(journey)
            h, w = journey.h, journey.workflow
            day = '2027-01-01T15:00:00Z'
            first = payable_order(journey, 'paid-spend')
            payer = SimulatedPayer(11_000, journey.payable_invoice)
            self.assertEqual(payer.pay(first, (first, upstream.invoice[0]), upstream.invoice), 'paid')
            upstream.paid, upstream.stage = True, 'delivered'
            w.wait_status(first, 'succeeded')
            (machine,) = snapshot(w, first)['machines']
            self.assertIsNotNone(machine['first_unit_debit_id'])
            self.assertFalse(spend.decide(spend.stage('lab', day)))

            # Refund outside the simulated dedicated payer and its gross payment record.
            self.assertGreater(payer.payments[upstream.invoice[0]], 0)
            upstream.paid = False
            self.assertFalse(spend.decide(spend.stage('lab', day)))

            deleted = deletion(w, journey.tenant, machine['id'], 'spend-delete')
            eventually(lambda: upstream.vm_delete_started)
            upstream.balances = [dict(currency='BTC', balance=1000)]
            upstream.stage = 'gone'
            w.wait_status(deleted, 'succeeded')
            credit = journey.steps_for(deleted)['provider_credit']
            self.assertEqual((credit['balances'], credit['refund']), (upstream.balances, False))
            self.assertFalse(spend.decide(spend.stage('lab', day)))
            self.assertEqual(spend.evidence(first)[2:4], [10_643_000, 'payable'])

            eventually(lambda: not upstream.keys)
            upstream.stage, upstream.renewal = 'absent', True
            upstream.invoice = simulated_invoice(datetime.now(timezone.utc), 10_643_000,
                                                 payment_hash='22' * 32)
            next_op = submit_order(journey, 'held-by-gross')
            w.wait_status(next_op, 'needs_reconciliation')
            self.assertEqual(spend.evidence(next_op)[-2:], ['refused', 'daily_ceiling'])
            self.assertIsNone(journey.payable_invoice(next_op))
            account_passes(w)
            self.assertEqual(upstream.requests['GET', '/api/v1/vm/1/renew', 200], 2)

    @iteration_only
    def test_cnf382_month_boundary_retention_and_restart(self):
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000,
                            daily_ceiling=12_000, monthly_ceiling=31_928) as (journey, upstream):
            h, w = journey.h, journey.workflow
            spend = SpendFixture(journey)
            first = payable_order(journey, 'month-first')
            payer = SimulatedPayer(11_000, journey.payable_invoice)
            self.assertEqual(payer.pay(first, (first, upstream.invoice[0]), upstream.invoice), 'paid')
            upstream.paid, upstream.stage = True, 'delivered'
            w.wait_status(first, 'succeeded')
            self.assertEqual(spend.evidence(first), ['lab', '2027-01-01T00:00:00Z', 10_643_000, 'payable', None])

            self.assertTrue(spend.decide(spend.stage('lab', '2027-01-02T00:00:00Z')))
            third = spend.stage('lab', '2027-01-03T00:00:00Z')
            self.assertFalse(spend.decide(third))
            self.assertEqual(spend.evidence(third)[-1], 'monthly_ceiling')

            # D-176: a live machine keeps its temporary key owner. End the machine
            # before making its create eligible for retirement under the account lock.
            (machine,) = snapshot(w, first)['machines']
            deleted = deletion(w, journey.tenant, machine['id'], 'month-delete')
            eventually(lambda: upstream.vm_delete_started)
            upstream.stage = 'gone'
            w.wait_status(deleted, 'succeeded')
            eventually(lambda: not upstream.keys)
            age_deleted_machine(w, machine['id'])

            # Retire the first operation while a decision from the old month waits on its account.
            boundary = '2027-02-01T00:00:00Z'
            held = spend.stage('lab', boundary, crossing=True)
            with ThreadPoolExecutor(max_workers=1) as pool:
                with spend.lock('lab'):
                    decision = pool.submit(spend.decide, held)
                    spend.wait_for_decisions(1)
                    self.assertEqual(h.sql(f"SELECT (clock_timestamp()<anchor)::text "
                                           f"FROM fixture.decision_clock WHERE operation_id='{held}'"), 'true')
                    eventually(lambda: h.sql(f"SELECT clock_timestamp()>=anchor FROM fixture.decision_clock "
                                              f"WHERE operation_id='{held}'") == 't')
                    retire(w, first)
                    self.assertEqual(spend.evidence(first), ['lab', '2027-01-01T00:00:00Z',
                                                            10_643_000, 'payable', None])
                self.assertFalse(decision.result())
            evidence = spend.evidence(held)
            self.assertTrue(evidence[1].startswith('2027-01-31T23:59:'))
            self.assertEqual(evidence[-1], 'monthly_ceiling')

            w.stop_engine()
            w.start_engine()
            self.assertFalse(spend.decide(spend.stage('lab', '2027-01-04T00:00:00Z')))
            fresh = spend.stage('lab', boundary)
            self.assertTrue(spend.decide(fresh))
            self.assertEqual(spend.evidence(fresh)[:4], ['lab', boundary, 10_643_000, 'payable'])

    @iteration_only
    def test_cnf382_lossless_promotion_refuses_while_incident_open(self):
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000,
                            daily_ceiling=12_000, monthly_ceiling=31_929) as (journey, _):
            h, w = journey.h, journey.workflow
            spend = SpendFixture(journey)
            first = payable_order(journey, 'promotion-first')
            retained = spend.evidence(first)
            self.assertEqual(retained[2:4], [10_643_000, 'payable'])
            second = spend.stage('lab', '2027-01-02T00:00:00Z')
            h.wait_for_standby_flush()
            promote(w)
            self.assertEqual(spend.evidence(first), retained)
            bootstrap(w)
            incident, _ = establish(w)
            self.assertEqual(h.sql("SELECT id FROM provisiond.recovery_incidents WHERE closed_at IS NULL"), incident)
            self.assertFalse(spend.decide(second))
            self.assertEqual(spend.evidence(second)[-2:], ['refused', 'recovery_incident'])

    @iteration_only
    def test_cnf382_disabling_after_claim_records_refused(self):
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000) as (journey, upstream):
            h = journey.h

            def disable():
                h.sql("""UPDATE provisiond.provider_accounts
                    SET descriptor=jsonb_set(descriptor,'{internal_pilot}','false') WHERE account='lab'""")

            upstream.before_invoice_read = disable
            op = submit_order(journey, 'disabled-after-claim')
            self.assert_refused(journey, upstream, op, 'pilot_disabled_or_invalid')

    def assert_refused(self, journey, upstream, op, reason):
        decision = eventually(lambda: journey.h.sql(f"SELECT status||':'||COALESCE(reason,'') "
            f"FROM provisiond.pay_first_decisions WHERE operation_id='{op}'"))
        self.assertEqual(decision, f'refused:{reason}')
        journey.workflow.wait_status(op, 'needs_reconciliation')
        self.assertIsNone(journey.payable_invoice(op))
        self.assertEqual(upstream.requests['GET', '/api/v1/vm/1/renew', 200], 1)

    @iteration_only
    def test_bolt11_refusals_never_reach_the_payer(self):
        cases = [
            ('excessive_expiry', dict(expiry=86_401), 0),
            ('future_timestamp', {}, 3600),
            ('undecodable', dict(corrupt_signature=True), 0),
        ]
        for reason, options, offset in cases:
            with self.subTest(reason=reason), lnvps_database() as (journey, upstream):
                upstream.invoice = simulated_invoice(datetime.now(timezone.utc) + timedelta(seconds=offset),
                                                     **options)
                op = submit_order(journey, f'refuse-{reason}')
                self.assert_refused(journey, upstream, op, reason)


class LnvpsJourneyTests(unittest.TestCase):
    @iteration_only
    def test_unbound_key_upload_reconciles_without_ordering(self):
        # PRV-5/9/51, OPS-11: a registered key can remain after an upload that sent no order.
        for malformed in (False, True):
            with self.subTest(malformed=malformed), lnvps_database() as (journey, upstream):
                w = journey.workflow
                upstream.malformed_key_reply = malformed
                if not malformed:
                    w.h.sql("""ALTER TABLE provisiond.operations ADD CONSTRAINT fixture_no_key_binding
                               CHECK (NOT (request_summary ? 'temporary_key_ids'))""")
                op = submit_order(journey, 'unbound-key')
                eventually(lambda: w.status(op) not in ('queued', 'running'))
                state = operation_state(w, op)
                self.assertEqual(upstream.keys, {1: op})
                self.assertEqual({(p, s): n for (m, p, s), n in upstream.requests.copy().items() if m == 'POST'},
                                 {('/api/v1/ssh-key', 200): 1})
                if not malformed:
                    self.assertNotIn('ssh_key', journey.steps_for(op))
                operation = state['operation']
                self.assertEqual(operation['status'], 'needs_reconciliation')
                self.assertIs(operation['error']['details']['accepted'], False)
                self.assertIs(operation['error']['details']['key_upload_accepted'], True)

    @iteration_only
    def test_order_evidence_survives_recording_rejection(self):
        # OPS-13, PRV-5/51: keep reply identifiers or the original ambiguous failure.
        for status in (200, 303):
            with self.subTest(status=status), lnvps_database() as (journey, upstream):
                w = journey.workflow
                path = '/api/v1/vm'
                if status == 303:
                    upstream.redirect_path = path
                w.h.sql("""ALTER TABLE provisiond.pay_first_steps ADD CONSTRAINT fixture_no_order
                           CHECK (step <> 'order')""")
                op = submit_order(journey, 'unrecorded-order')
                w.wait_status(op, 'needs_reconciliation')
                self.assertEqual(upstream.stage, 'unpaid')
                self.assertEqual(upstream.requests['POST', path, status], 1)
                self.assertNotIn('order', journey.steps_for(op))
                self.assertTrue(upstream.renewal)
                self.assertIsNone(journey.payable_invoice(op))
                error = operation_state(w, op)['operation']['error']
                if status == 200:
                    self.assertIs(error['details']['accepted'], True)
                    self.assertEqual(error['details'].get('order'), dict(
                        accepted=True, vm_id='1', subscription_id='1'))
                    eventually(lambda: 'resolution_read' in journey.steps_for(op))
                    self.assertGreater(upstream.requests['GET', '/api/v1/subscriptions/1/payments', 200], 0)
                else:
                    self.assertEqual(error['kind'], 'provider')
                    self.assertEqual(error['details']['status'], 303)
                    self.assertIsNone(error['details']['accepted'])

    @iteration_only
    def test_conflicting_order_identifiers_withhold_resolution(self):
        # OPS-13 and PRV-51: preserve both order records and use neither as proof.
        with lnvps_database() as (journey, upstream):
            w = journey.workflow
            upstream.after_order = lambda: w.h.sql("""
                INSERT INTO provisiond.pay_first_steps(operation_id, step, outcome)
                SELECT id, 'order', '{"accepted":true,"vm_id":"2","subscription_id":"1"}'
                FROM provisiond.operations WHERE kind='create' AND status='running'""")
            op = submit_order(journey, 'conflicting-order')
            w.wait_status(op, 'needs_reconciliation')
            error = operation_state(w, op)['operation']['error']
            self.assertEqual(error['details']['order'], dict(accepted=True, vm_id='1', subscription_id='1'))
            account_passes(w, count=1)
            self.assertEqual(upstream.requests['GET', '/api/v1/subscriptions/1/payments', 200], 0,
                             'PRV-51 reconciliation read a subscription despite conflicting order identifiers')
            steps = journey.steps_for(op)
            self.assertEqual(steps['order']['vm_id'], '2')
            self.assertNotIn('resolution_read', steps)
            self.assertTrue(any(event['operation'] == op for event in
                                w.events('engine', 'pay_first_order_identifier_conflict')))
            operator(w, f'/v1/operations/{op}/actions/resolve',
                     dict(resolution='abandoned', operator_ref='fixture-order-conflict'), 'conflicting-resolution',
                     status=409)
            self.assertEqual(w.status(op), 'needs_reconciliation')

    @iteration_only
    def test_delete_acceptance_survives_recording_errors(self):
        # PRV-5/51 and OPS-11: an accepted DELETE and a provider 404 are different facts.
        # CNF-238: where nothing fails, that 404 is the state that was asked for, and it ends the deletion.
        cases = [(status, kind) for status in (200, 404) for kind in ('conflict', 'internal')] + [(404, None)]
        for status, error_kind in cases:
            with self.subTest(status=status, error_kind=error_kind), lnvps_database() as (journey, upstream):
                w = journey.workflow
                create = payable_order(journey, 'delete-record-create')
                upstream.paid, upstream.stage = True, 'delivered'
                w.wait_status(create, 'succeeded')
                machine = operation_state(w, create)['machine']['id']
                upstream.delete_status = status
                if status == 404:
                    # Keep the resolver from settling the conflict before observing the worker error.
                    upstream.stage = 'outage' if error_kind == 'conflict' else 'gone'
                if error_kind == 'conflict':
                    # A different singleton step outcome makes the store refuse the write.
                    upstream.after_vm_delete = lambda: w.h.sql("""
                        INSERT INTO provisiond.pay_first_steps (operation_id, step, outcome)
                        SELECT id, 'delete_request', '{}'::jsonb FROM provisiond.operations
                        WHERE kind='delete' AND status='running'""")
                elif error_kind:
                    w.h.sql("""ALTER TABLE provisiond.pay_first_steps ADD CONSTRAINT fixture_no_delete_read
                               CHECK (step <> 'resolution_read')""")
                op = deletion(w, journey.tenant, machine, 'delete-record')
                eventually(lambda: w.status(op) not in ('queued', 'running'))
                self.assertEqual(upstream.requests['DELETE', '/api/v1/vm/1', status], 1)
                history = journey.steps_for(op)
                if error_kind is None:
                    state = operation_state(w, op)
                    self.assertEqual((state['operation']['status'], state['machine']['state']), ('succeeded', 'deleted'))
                    self.assertEqual([(c['state'], c['reserved_sats']) for c in state['commitments']], [('closed', 0)])
                    self.assertIs(history['delete_request']['already_absent'], True)
                    continue
                if error_kind == 'internal':
                    self.assertNotIn('resolution_read', history)
                else:
                    self.assertNotIn('accepted', history['delete_request'])
                operation = operation_state(w, op)['operation']
                self.assertEqual(operation['error']['kind'], error_kind)
                if status == 200:
                    self.assertEqual(operation['status'], 'needs_reconciliation')
                self.assertIs(operation['error']['details']['accepted'], status == 200)
                if status == 404:
                    self.assertIs(operation['error']['details']['already_absent'], True)
                if error_kind == 'internal':
                    self.assertIs(history['delete_request']['accepted'], status == 200)
                    self.assertIs(history['delete_request']['already_absent'], status == 404)

    @iteration_only
    def test_cut_off_mutation_reply(self):
        # CNF-32/362, OPS-21, PRV-5, WIR-9a: count requests at both cut points and after restart.
        for step, streaming in [('order', False), ('delete', False),
                                ('order', True), ('delete', True), ('keys', True),
                                ('renewal_off', False), ('invoice', False)]:
            with self.subTest(step=step, streaming=streaming), lnvps_database() as (journey, upstream):
                w = journey.workflow
                if step == 'delete':
                    create = payable_order(journey, 'cut-off-create')
                    upstream.paid, upstream.stage = True, 'delivered'
                    w.wait_status(create, 'succeeded')
                    machine = operation_state(w, create)['machine']['id']
                method, path = {'order': ('POST', '/api/v1/vm'), 'keys': ('POST', '/api/v1/ssh-key'),
                                'delete': ('DELETE', '/api/v1/vm/1'),
                                'renewal_off': ('PATCH', '/api/v1/subscriptions/1'),
                                'invoice': ('GET', '/api/v1/vm/1/renew')}[step]
                if step == 'invoice':
                    upstream.invoice_issued = False
                held, release = Event(), Event()
                upstream.pause_reply = (method, path, streaming, held, release)
                try:
                    op = (deletion(w, journey.tenant, machine, 'cut-off-delete') if step == 'delete'
                          else submit_order(journey, 'cut-off-order'))
                    self.assertTrue(held.wait(5))
                    if streaming:
                        eventually(lambda: any(e['operation'] == op and e['path'] == '/' + step
                                               for e in w.events('engine', 'provider_mutation_2xx')), seconds=2)
                    lock = w.events('engine', 'startup_lock_acquired')[-1]['session']
                    self.assertEqual(w.h.sql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                                             f"WHERE pid={lock} AND state='idle'"), 't')
                    self.assertEqual(w.engine.wait(timeout=5), 1)
                finally:
                    release.set()
                upstream.pause_reply = None
                view = w.request('GET', '/v1/operations/' + op, tenant=journey.tenant)
                self.assertEqual((view['status'], view['retryable'], view['error']['kind'], view['error']['retryable']),
                                 ('needs_reconciliation', False, 'conflict', False))
                details = view['error']['details']
                self.assertEqual(details['reason'], 'cut_off')
                if step in ('invoice', 'renewal_off'):
                    applied = upstream.invoice_issued if step == 'invoice' else not upstream.renewal
                    self.assertTrue(applied, f'{step} must act before its reply is cut off')
                else:
                    self.assertNotIn('order', details)
                    if streaming and step != 'keys':
                        self.assertIs(details.get('accepted'), True)
                    else:
                        self.assertNotIn('accepted', details)
                self.assertEqual(view['kind'], 'delete_machine' if step == 'delete' else 'create_machine')
                self.assertEqual(details.get('attempted'), view['kind'])
                if step == 'keys':
                    self.assertFalse(any(m == 'POST' and p == '/api/v1/vm' for m, p, _ in upstream.requests))
                elif step == 'order':
                    self.assertEqual(details['temporary_key_ids'], ['1'])
                w.start_engine()
                account_passes(w)
                if step == 'delete':
                    # PRV-13, CNF-375: the provider still lists the machine past PRV-36's window.
                    eligible(w, op)
                    account_passes(w)
                    self.assertEqual(w.status(op), 'needs_reconciliation')
                w.stop_engine()
                self.assertEqual(upstream.received[method, path], 1,
                                 f'CNF-32: only one {step} request through reply loss and restart')
                if step == 'delete':
                    # Only the operator's resolution and a new request end the machine.
                    operator(w, f'/v1/operations/{op}/actions/resolve',
                             dict(resolution='not_applied', operator_ref='opref-still-listed'), 'cut-off-resolve')
                    again = deletion(w, journey.tenant, machine, 'cut-off-delete-again')
                    upstream.after_vm_delete = lambda: setattr(upstream, 'stage', 'gone')
                    w.start_engine()
                    w.wait_status(again, 'succeeded')
                    self.assertEqual((w.status(op), upstream.received[method, path]), ('failed', 2))

    @iteration_only
    def test_refusal_under_two_credentials(self):
        # CNF-284 (PRV-41, OPS-11, OPS-33): the account pass is refused while an accepted order waits for its next
        # read, and refused again with another key.
        with lnvps_database() as (journey, upstream):
            w = journey.workflow
            op = payable_order(journey, 'prevented-order')
            state = lambda: {k: v for k, v in operation_state(w, op).items() if k != 'operation'}
            requested = lambda: sum(n for (_, path), n in upstream.received.items() if path != '/api/v1/exchange-rate')
            before, stops = state(), []
            for key in ('first', 'second'):
                if key == 'second':
                    w.stop_engine()
                    upstream.credential_refused = False
                    (w.credentials/w.account['credential_name']).write_text(secrets.token_hex(32))
                    operator(w, '/v1/provider-accounts/lab/actions/record-status', dict(
                        status='healthy', observed_at=f'{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}', operator_ref='replaced'), 'replaced')
                    w.start_engine()
                upstream.refuse_from = ('GET', '/api/v1/vm')
                eventually(lambda: events(w.engine, 'provider_credentials_stop_recorded'))
                asked = requested()
                if key == 'first':
                    w.wait_status(op, 'needs_reconciliation')
                    (prevented,) = events(w.engine, 'provider_read_prevented')
                    self.assertEqual((prevented['path'], prevented['error']['kind']), ('/payments', 'authentication'))
                    self.assertNotIn('status', prevented['error']['details'])
                    error = operation_state(w, op)['operation']['error']
                    self.assertEqual((error['kind'], error['details']), ('authentication', dict(
                        reason='token', accepted=True, attempted='create_machine')))
                    # SEC-46, CNF-188: the operator carries the open commitment, once however often the key is refused.
                    before['deficiencies'] = state()['deficiencies']
                    self.assertEqual([d['cause'] for d in before['deficiencies']], ['account_loss'])
                sweeps = len(events(w.engine, 'resolution_sweep_complete'))
                eventually(lambda: len(events(w.engine, 'resolution_sweep_complete')) >= sweeps + 2)
                self.assertEqual((requested(), state()), (asked, before))
                row = json.loads(w.h.sql("SELECT to_jsonb(s) FROM provisiond.provider_account_status s WHERE provider_account='lab'"))
                logged = events(w.engine, 'provider_credentials_rejected') + events(w.engine, 'provider_credentials_stop_recorded') + [
                    json.loads(line) for line in w.engine.error.read_text().splitlines() if 'provider_credential_refused' in line]
                stops.append([{k: v for k, v in e.items() if k not in ('updated_at', 'observed_at', 'episode_id')} for e in (row, *logged)])
            self.assertEqual(len(stops[0]), 4)
            self.assertEqual(*stops)

    @iteration_only
    def test_stop_preserves_accepted_unrecorded_mutation(self):
        # OPS-21, PRV-5: lose the startup lock after a 2xx and before its step commits.
        for step, method, path in [('order', 'POST', '/api/v1/vm'),
                                   ('delete_request', 'DELETE', '/api/v1/vm/1')]:
            with self.subTest(step=step), lnvps_database() as (journey, upstream):
                w = journey.workflow
                gates = []

                def hold_record():
                    gates.append(w.h.proxy.arm('INSERT INTO provisiond.pay_first_steps', 'send'))

                if step == 'order':
                    upstream.after_order = hold_record
                    op = submit_order(journey, 'stop-before-order-record')
                else:
                    create = payable_order(journey, 'stop-before-delete-record-create')
                    upstream.paid, upstream.stage = True, 'delivered'
                    w.wait_status(create, 'succeeded')
                    machine = operation_state(w, create)['machine']['id']
                    upstream.after_vm_delete = hold_record
                    op = deletion(w, journey.tenant, machine, 'stop-before-delete-record')

                gate = eventually(lambda: gates and gates[0])
                try:
                    gate.wait()
                    self.assertEqual(upstream.requests[method, path, 200], 1)
                    lock = w.events('engine', 'startup_lock_acquired')[-1]['session']
                    self.assertEqual(w.h.sql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                                             f"WHERE pid={lock} AND state='idle'"), 't')
                    eventually(lambda: any(e.get('operation') == op
                                           for e in w.events('engine', 'stop_record_started')), seconds=2)
                finally:
                    gate.release()
                self.assertEqual(w.engine.wait(timeout=5), 1)
                self.assertNotIn(step, journey.steps_for(op))
                operation = operation_state(w, op)['operation']
                self.assertEqual(operation['status'], 'needs_reconciliation')
                details = operation['error']['details']
                self.assertEqual(details['reason'], 'cut_off')
                self.assertEqual(details.get('attempted'), 'create_machine' if step == 'order' else 'delete_machine')
                self.assertIs(details.get('accepted'), True)
                if step == 'order':
                    self.assertEqual(details['order'], dict(accepted=True, vm_id='1', subscription_id='1'))

    @iteration_only
    def test_local_admission_failure_leaves_mutation_unsent(self):
        # OPS-11/PRV-5: a store error before dispatch supplies no provider acceptance evidence. Its kind
        # is `internal`, which the statement does not reach: past the boundary it stays open (ADR-0065).
        for action, method, path in [('/keys', 'POST', '/api/v1/ssh-key'),
                                     ('/order', 'POST', '/api/v1/vm'),
                                     ('/delete', 'DELETE', '/api/v1/vm/1')]:
            with self.subTest(action=action), lnvps_database() as (journey, upstream):
                w = journey.workflow
                if action == '/delete':
                    create = payable_order(journey, 'local-delete-create')
                    upstream.paid, upstream.stage = True, 'delivered'
                    w.wait_status(create, 'succeeded')
                    machine = operation_state(w, create)['machine']['id']
                    rejected = w.h.proxy.reject_credential_admission(action)
                    op = deletion(w, journey.tenant, machine, 'local-delete')
                else:
                    rejected = w.h.proxy.reject_credential_admission(action)
                    if action == '/keys':
                        # The same account's unrelated status transaction keeps its COMMIT.
                        w.h.sql(r"""BEGIN READ ONLY;
SELECT status FROM provisiond.provider_account_status WHERE provider_account=$1
\bind lab
\g
SHOW synchronous_commit /* precommit verify */;
COMMIT /* store COMMIT */;
""", port=w.h.ports[3])
                        self.assertFalse(rejected.is_set())
                    op = submit_order(journey, 'local-create')

                eventually(lambda: w.status(op) not in ('queued', 'running'))
                self.assertTrue(rejected.is_set())
                state = operation_state(w, op)
                error = state['operation']['error']
                self.assertEqual(error['kind'], 'internal')
                self.assertFalse(any((m, p) == (method, path) for m, p, _ in upstream.requests.copy()))
                self.assertEqual(state['operation']['status'],
                                 'failed' if action == '/keys' else 'needs_reconciliation')

    @iteration_only
    def test_delete_redirect_reconciles_without_repeating_mutation(self):
        # OPS-11/12/27: unknown acceptance goes to the independent read, never a second DELETE.
        path = '/api/v1/vm/1'
        for still_present in (False, True):
            with self.subTest(still_present=still_present), lnvps_database() as (journey, upstream):
                w = journey.workflow
                create = payable_order(journey, 'redirect-delete-create')
                tenant = journey.tenant['tenant_id']
                w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{tenant}'")
                upstream.redirect_path = path
                if not still_present:
                    upstream.after_vm_delete = lambda: setattr(upstream, 'stage', 'gone')
                sweep = w.h.proxy.arm("WHERE o.status='needs_reconciliation' AND o.resolution IS NULL AND (", 'send')
                try:
                    upstream.paid, upstream.stage = True, 'delivered'
                    w.wait_status(create, 'succeeded')
                    (episode,) = operation_state(w, create)['episodes']
                    delete = episode['current_operation_id']
                    eventually(lambda: w.status(delete) not in ('queued', 'running'))
                    pending = operation_state(w, delete)
                    self.assertEqual(pending['operation']['status'], 'needs_reconciliation')
                    error = pending['operation']['error']
                    self.assertEqual(error['kind'], 'provider')
                    self.assertFalse(error['retryable'])
                    self.assertEqual(error['details']['status'], 303)
                    self.assertIsNone(error['details']['accepted'])
                    self.assertEqual(pending['episodes'][0]['state'], 'uncertain')
                    self.assertNotIn('resolution_read', journey.steps_for(delete))
                    sweep.wait()
                finally:
                    sweep.release()

                if still_present:
                    read = eventually(lambda: journey.steps_for(delete).get('resolution_read'))
                    self.assertEqual(read['status'], 'present')
                    current = operation_state(w, delete)
                    self.assertEqual(current['operation']['status'], 'needs_reconciliation')
                    self.assertTrue(any(c['state'] == 'open' for c in current['commitments']))
                    upstream.stage = 'gone'
                w.wait_status(delete, 'succeeded', seconds=40)
                final = operation_state(w, delete)
                self.assertEqual(journey.steps_for(delete)['delete_gone']['http_status'], 404)
                self.assertEqual(final['operation']['resolution'], 'applied')
                self.assertEqual(final['episodes'][0]['state'], 'closed')
                requests = upstream.requests.copy()
                self.assertEqual({key: count for key, count in requests.items() if key[:2] == ('DELETE', path)},
                                 {('DELETE', path, 303): 1})
                self.assertFalse(any(p == '/redirect-target' for _, p, _ in requests))

    @iteration_only
    def test_cnf10_cnf11_cnf14_stored_ids_and_catalogue_secrets(self):
        with lnvps_database() as (journey, upstream):
            w = journey.workflow
            # CNF-14, DOM-6: the keys of the requirement, inside objects and arrays of the catalogue.
            keys = ('password', 'secret', 'private_key', 'token', 'api_key', 'authorization', 'credential', 'Root_PASSWORD_hash')
            secret = dict.fromkeys(keys, PROVIDER_SECRET)
            upstream.standard_template['notes'] = dict(secret, kept='plain', deep=[[dict(secret, kept=1)], dict(more=secret)])
            refresh_offers(w)
            (offer,) = eventually(lambda: [o for o in listed_offers(w.h) if 'notes' in o['metadata']])
            hidden = dict.fromkeys(keys, '[redacted]')
            self.assertEqual(offer['metadata']['notes'], dict(hidden, kept='plain', deep=[[dict(hidden, kept=1)], dict(more=hidden)]))
            self.assertEqual(kept_in(w), [])

            # CNF-10, CNF-11, PRV-6: the paths of the requests that the driver built, by the provider's own count.
            create = payable_order(journey, 'stored-id-create')
            upstream.paid, upstream.stage = True, 'delivered'
            w.wait_status(create, 'succeeded', seconds=40)
            machine = operation_state(w, create)['machine']['id']
            targets = lambda: {path for _, path in upstream.received.copy()}
            usual = targets()
            self.assertIn('/api/v1/vm/1', usual)
            # The account's list has no such machine, so each pass asks for it by the stored identifier.
            refused = lambda: len([e for e in w.events('engine', 'account_pass_complete') if e.get('error_kind') == 'invalid_request'])
            for external in ('1/../../other/endpoint', '1?admin=true', '1#fragment', '1%2F..%2F..%2Fother', '..', '1 '):
                w.h.sql(f"UPDATE provisiond.machines SET external_id='{external}' WHERE id='{machine}'")
                before = refused()
                eventually(lambda: targets() - usual or refused() >= before + 2)
                self.assertEqual(targets() - usual, set(), external)
            w.h.sql(f"UPDATE provisiond.machines SET external_id='1' WHERE id='{machine}'")

    @iteration_only
    def test_cnf15_a_success_that_cannot_be_read(self):
        # DOM-18, SEC-4: the order's 200 carries secrets and no machine that the driver can read.
        with lnvps_database() as (journey, upstream):
            w = journey.workflow
            upstream.unreadable['POST', '/api/v1/vm'] = dict(
                id=[PROVIDER_SECRET], password=PROVIDER_SECRET, text=PROVIDER_SECRET, nested=[dict(token=PROVIDER_SECRET)])
            op = submit_order(journey, 'unreadable-success')
            w.wait_status(op, 'needs_reconciliation', seconds=40)
            self.assertEqual(upstream.requests['POST', '/api/v1/vm', 200], 1)
            error = operation_state(w, op)['operation']['error']
            self.assertEqual((error['kind'], error['message'], error['details']['status']),
                             ('provider', 'invalid LNVPS response data', 200))
            shown = w.request('GET', f'/v1/operations/{op}', tenant=journey.tenant)
            self.assertNotIn(PROVIDER_SECRET, json.dumps(shown))
            self.assertEqual(kept_in(w), [])
            # CNF-85, OPS-28: what follows an unknown outcome only reads at the provider.
            before, sweeps = upstream.received.copy(), lambda: len(w.events('engine', 'resolution_sweep_complete'))
            seen = sweeps()
            eventually(lambda: sweeps() >= seen + 4, 40)
            asked = upstream.received.copy() - before
            self.assertEqual({method for method, _ in asked}, {'GET'})
            self.assertEqual(w.status(op), 'needs_reconciliation')

    @iteration_only
    def test_create_redirect_preserves_unknown_acceptance(self):
        # OPS-11/12, PRV-5: the key upload and unpaid order each start mutating work.
        for step, path in [('ssh_key', '/api/v1/ssh-key'), ('order', '/api/v1/vm')]:
            with self.subTest(step=step), lnvps_database() as (journey, upstream):
                w = journey.workflow
                upstream.redirect_path = path
                op = submit_order(journey, 'redirect-create')
                eventually(lambda: w.status(op) not in ('queued', 'running'))
                state = operation_state(w, op)
                self.assertEqual(state['operation']['status'], 'needs_reconciliation')
                error = state['operation']['error']
                self.assertEqual(error['kind'], 'provider')
                self.assertFalse(error['retryable'])
                self.assertEqual(error['details']['status'], 303)
                self.assertIs(error['details']['accepted'], False if step == 'ssh_key' else None)
                self.assertEqual(journey.steps_for(op)[step]['error']['details'],
                                 {'status': 303, 'accepted': None})
                self.assertEqual([c['state'] for c in state['commitments']], ['open'])
                self.assertFalse(state['ledger'])
                self.assertIsNone(journey.payable_invoice(op))
                requests = upstream.requests.copy()
                self.assertEqual({(p, s): n for (m, p, s), n in requests.items() if m == 'POST'},
                                 {(path, 303): 1} | ({('/api/v1/ssh-key', 200): 1} if step == 'order' else {}))
                self.assertFalse(any(p == '/redirect-target' for _, p, _ in requests))

    @iteration_only
    def test_reconciliation_values_legacy_paid_sibling(self):
        # PRV-51/STO-61: a complete provider listing values both confirmed payments.
        with lnvps_database() as (journey, upstream):
            w = journey.workflow
            op = payable_order(journey, 'legacy-paid-sibling')
            w.stop_engine()
            old_hash, encoded, _ = simulated_invoice(
                datetime.now(timezone.utc) - timedelta(days=1), 2_001,
                payment_hash='33' * 32, corrupt_signature=True)
            upstream.historical_payments = [dict(id=old_hash, subscription_id=1, expires=upstream.expires,
                                                 is_paid=True, data=dict(lightning=encoded))]
            upstream.paid = True
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            read = eventually(lambda: journey.steps_for(op).get('resolution_read'))
            self.assertEqual((read['paid_msat'], read['paid_amount_unconfirmed'],
                              read['recorded_invoice_paid']), (10_002_001, False, True))
            self.assertEqual(journey.h.sql("""
                SELECT count(*) FROM provisiond.pay_first_payee_history k
                JOIN provisiond.pay_first_steps s ON s.sequence=k.payment_step
                WHERE k.provider_account='lab' AND s.step='resolution_read'"""), '1')

    @iteration_only
    def test_stop_lever_refuses_queued_simulator_order(self):
        # DOM-16 / OPS-43 / CNF-55: change only the persisted opt-in flag.
        with journey_database() as h:
            journey = Journey(h, 'journey_smoke', None, expected_findings=())
            try:
                journey.boot()
                journey.enrol()
                journey.fund()
                journey.order_claim_settlement()
                w, tenant = journey.workflow, journey.tenant
                account = tenant['account']
                observed = snapshot(w, journey.order)['machines'][0]['state_observed_at']
                w.stop_engine()
                body = w.create_body(tenant)
                queued = w.request('POST', '/v1/machines', body, tenant, 'stopped-queued', status=202)
                op = str(UUID(queued['id']))
                before = snapshot(w, op)
                assert before['operation']['status'] == 'queued' and before['operation']['claim_number'] == 0
                assert before['commitment']['state'] == 'open' and before['commitment']['reserved_sats'] > 0

                disable_orders(w, account)
                assert_create_disabled(w, tenant, body)
                w.wait_status(op, 'failed')
                replay = w.request('POST', '/v1/machines', body, tenant, 'stopped-queued', status=202)
                assert replay['id'] == op and replay['status'] == 'failed'
                w.operation_reads(tenant, op, 'unsupported', details=dict(
                    provider_account=account, capability='provision_virtual'))
                after = snapshot(w, op)
                assert after['operation']['claim_number'] == 1 and after['operation']['about_to_order_at'] is None
                assert after['commitment']['state'] == 'closed' and after['commitment']['reserved_sats'] == 0
                assert not after['ledger'] and not after['machines']
                steps = [e['step'] for e in w.events('engine', 'dispatch_step') if e['operation'] == op]
                assert steps == [1, 2, 3]
                assert not [e for e in w.external()['events'] if e.get('command') == op]

                eventually(lambda: snapshot(w, journey.order)['machines'][0]['state_observed_at'] > observed)
                journey.delete()
                h.event('stop_lever_observed', queued_claim_steps=steps, new_create_refused=True,
                        queued_commitment_released=True, provider_order_count=1, refresh_and_delete=True)
            finally:
                self.assertTrue(journey.cleanup())

    @iteration_only
    def test_paid_reserve_survives_expiry_gap_through_settlement(self):
        with lnvps_database(paid=True) as (journey, upstream):
            paid_reserve_after_worker(journey, upstream)

    @iteration_only
    def test_hosted_custom_eur_catalogue_is_indicative(self):
        # DOM-9/PRV-13b/44/51: validate the hosted quote and refuse purchase before any mutation.
        with lnvps_database(custom=True) as (journey, upstream):
            w, tenant = journey.workflow, journey.tenant
            offer, = listed_offers(w.h)
            self.assertEqual((offer['id'], offer['currency'], offer['recurring_price']),
                             ('custom:monthly-fixture', 'EUR', '4.5'))
            self.assertEqual(offer['traffic_bound'], dict(throttled_no_overage_gb=500))
            spec = offer['metadata']['custom_spec']
            self.assertEqual((spec['pricing_id'], spec['ip4_count'], spec['ip6_count']), (7, 1, 1))
            rate = offer['metadata']['quote_rate']
            self.assertEqual((rate['minor_scale'], rate['rate_num'], rate['rate_den']), (2, 1_000_000, 42_283))
            # CNF-380 / OVR-20: outside the pilot a lone provider rate cannot sell EUR.
            self.assertFalse(offer['sellable'])
            self.assertEqual(w.h.sql("SELECT count(*) FROM provisiond.rate_observations WHERE currency='EUR'"), '0')
            self.assertEqual(w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers'], [])
            before = journey.money_rows()
            body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0])
            response = w.request('POST', '/v1/machines', body, tenant, 'hosted-quote-only', status=400)
            self.assertEqual(response['error']['details']['reason'], 'offer_not_sellable')
            self.assertEqual(journey.money_rows(), before)
            requests = upstream.requests.copy()
            self.assertGreater(requests['POST', '/api/v1/vm/custom-template/price', 200], 0)
            self.assertGreater(requests['GET', '/api/v1/exchange-rate', 200], 0)
            self.assertFalse([path for method, path, status in requests if method == 'POST'
                              and (path != '/api/v1/vm/custom-template/price' or status != 200)])

    @iteration_only
    def test_hosted_custom_native_quote_survives_rate_outage(self):
        # DOM-9: a missing indicative rate leaves the native quote available.
        with lnvps_database(custom=True, rate_available=False) as (journey, upstream):
            eventually(lambda: upstream.requests['GET', '/api/v1/exchange-rate', 503])
            offer, = listed_offers(journey.workflow.h)
            self.assertEqual((offer['id'], offer['currency'], offer['recurring_price']),
                             ('custom:monthly-fixture', 'EUR', '4.5'))
            self.assertNotIn('quote_rate', offer['metadata'])
            self.assertFalse(offer['sellable'])

    @iteration_only
    def test_internal_pilot_custom_eur_order(self):
        # CNF-377-380 / PRV-51 / STO-61: pay only through the durable approval boundary.
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000) as (journey, upstream):
            w, tenant = journey.workflow, journey.tenant
            (native,) = listed_offers(w.h)
            self.assertTrue(native['sellable'])
            (quote,) = w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers']
            self.assertEqual((quote['id'], quote['first_unit_sats'], quote['traffic_bound']),
                             (native['id'], 10_643, {'throttled_no_overage_gb': 500}))
            self.assertIn('above 500 GB is throttled', quote['traffic_disclosure'])
            self.assertIn('no traffic overage charge', quote['traffic_disclosure'])
            body = dict(w.create_body(tenant), offer=quote['id'], region=quote['regions'][0],
                        max_commitment_sats=15_000)
            before = journey.money_rows()
            w.stop_engine()
            queued = w.request('POST', '/v1/machines', body, tenant, 'custom-order', status=202)
            op = str(UUID(queued['id']))
            accepted = snapshot(w, op)['operation']['request_summary']['offer']['accepted_terms']['rate']
            self.assertEqual((accepted['rate_num'], accepted['rate_den']), (1_000_000, 42_283))
            # OVR-20: a provider rate replaced before claim leaves the accepted rational in force.
            upstream.eur_rate = 21_000
            w.start_engine()
            payable = eventually(lambda: journey.payable_invoice(op))
            self.assertEqual(payable['decoded']['amount_msat'], 10_643_000)
            self.assertEqual(upstream.requests['POST', '/api/v1/vm/custom-template', 200], 1)
            self.assertEqual(upstream.requests['GET', '/api/v1/vm/1/renew', 200], 1)
            history = journey.steps_for(op)
            self.assertTrue(history['saved_payment_methods']['empty'])
            self.assertLess(history['saved_payment_methods']['recorded_at'], history['invoice_requested']['recorded_at'])
            payer = SimulatedPayer(10_919, journey.payable_invoice)
            self.assertEqual(payer.pay(op, (op, upstream.invoice[0]), upstream.invoice), 'paid')
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'succeeded')
            self.assertEqual(journey.steps_for(op)['delivery']['machine']['state'], 'running')
            (machine,) = snapshot(w, op)['machines']
            self.assertEqual(machine['state'], 'cancellation_scheduled')
            (debit,) = appended_ledger(before, journey.money_rows())
            self.assertEqual((debit['kind'], debit['amount_sats']), ('first_unit_debit', -10_643))
            # STO-61: the restricted record survives restart with the exact basis and invoice.
            w.stop_engine()
            w.start_engine()
            history = journey.steps_for(op)
            basis = history['invoice_requested']['basis']
            self.assertEqual(basis, dict(
                currency='EUR', minor_scale=2, period_minor=450, setup_minor=0, rate_num=1_000_000,
                rate_den=42_283, rate_source='lnvps_exchange_rate', rate_observed_at=accepted['observed_at'],
                rounding_rule_version='ceil-v1', ceiling_msat=10_643_000, admission_cap_msat=12_000_000,
                dispatch_cap_msat=12_000_000, limit_msat=10_643_000, approval='fixture admission record'))
            decoded = history['invoice']['decoded']
            self.assertEqual((decoded['amount_msat'], decoded['currency'], decoded['network'],
                              decoded['payment_hash'], decoded['expires_at'] > decoded['timestamp']),
                             (10_643_000, 'BTC', 'regtest', upstream.invoice[0], True))
            self.assertEqual((history['payment']['amount_msat'], history['payment']['currency']),
                             (10_643_000, 'BTC'))
            # OVR-20: the provider observation never enters the LDG-58 customer window.
            self.assertEqual(w.h.sql("SELECT count(*) FROM provisiond.rate_observations WHERE currency='EUR'"), '0')

    @iteration_only
    def test_unpriceable_eur_offer_is_withheld_and_refused(self):
        # API-7 / WIR-30: one unavailable quote leaves the other offers usable.
        with lnvps_database(custom=True, pilot_cap=12_000) as (journey, _):
            w, tenant = journey.workflow, journey.tenant
            (valid,) = listed_offers(w.h)
            w.stop_engine()
            w.stop_api()
            # Both offers have the same fresh 42283.123456789013 EUR/BTC rate.
            # Only the 451-cent price has a reduced per-second denominator above i64::MAX.
            rate = Fraction(1_000_000) / Fraction('42283.123456789013')
            valid['metadata']['quote_rate'].update(
                rate_num=rate.numerator, rate_den=rate.denominator,
                observed_at=datetime.now(timezone.utc).isoformat())
            invalid = dict(valid, id='custom:unpriceable', recurring_price='4.51',
                           cancellation_bound=w.account['cancellation_bound'][valid['id']])
            w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor ||
                jsonb_build_object(
                    'internal_pilot', jsonb_set(descriptor->'internal_pilot', '{eur_rate,offers}',
                        '["custom:monthly-fixture","custom:unpriceable"]'),
                    'traffic_evidence', jsonb_build_array(
                        (descriptor #> '{internal_pilot,traffic_evidence,0}') ||
                        '{"offer":"custom:unpriceable"}'))
                WHERE account='lab'""")
            w.h.sql(f"""UPDATE provisiond.offer_listings SET offers='{json.dumps([invalid, valid])}',
                read_at=clock_timestamp() WHERE provider_account='lab'""")
            Workflow.launch_api(w)
            with self.subTest(route='listing'):
                quotes = w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers']
                self.assertEqual([o['id'] for o in quotes], [valid['id']])
            with self.subTest(route='create'):
                body = dict(w.create_body(tenant), offer=invalid['id'], region=invalid['regions'][0])
                error = w.request('POST', '/v1/machines', body, tenant, 'overflow-quote', status=400)['error']
                self.assertEqual((error['kind'], error['details']['reason']),
                                 ('invalid_request', 'offer_not_sellable'))
                self.assertEqual(error['details']['not_checked'], [
                    dict(check=check, because='offer_not_sellable') for check in ('commitment_cap', 'balance')])

    @iteration_only
    def test_standard_throttle_change_refuses_claim_before_mutation(self):
        # CNF-378 / OPS-43: fresh evidence keeps the offer sellable at the new bound.
        with lnvps_database(standard_throttle_gb=500) as (journey, upstream):
            w, tenant = journey.workflow, journey.tenant
            (quote,) = w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers']
            self.assertEqual((quote['id'], quote['traffic_bound']), ('1', dict(throttled_no_overage_gb=500)))
            body = dict(w.create_body(tenant), offer='1', region=quote['regions'][0], max_commitment_sats=15_000)
            w.stop_engine()
            op = str(UUID(w.request('POST', '/v1/machines', body, tenant, 'standard-terms', status=202)['id']))
            upstream.standard_template['transfer_gb'] = 400
            w.stop_api()
            w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor ||
                jsonb_build_object(
                    'traffic_bound', '{"1":{"throttled_no_overage_gb":400}}'::jsonb,
                    'traffic_evidence', jsonb_build_array((descriptor #> '{traffic_evidence,0}') ||
                        jsonb_build_object('throttled_no_overage_gb', 400, 'observed_on', CURRENT_DATE)))
                WHERE account='lab'""")
            w.h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 day'")
            Workflow.launch_api(w)
            w.start_engine()
            mutations = lambda: [path for method, path, _ in upstream.requests.copy()
                                 if method == 'POST' and path in ('/api/v1/ssh-key', '/api/v1/vm')]
            eventually(lambda: w.status(op) == 'failed' or mutations())
            self.assertEqual(mutations(), [])
            w.operation_reads(tenant, op, 'conflict', details=dict(reason='state'))
            eventually(lambda: listed_offers(w.h)[0]['metadata']['transfer_gb'] == 400)
            (current,) = w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers']
            self.assertEqual(current['traffic_bound'], dict(throttled_no_overage_gb=400))
            w.stop_engine()
            upstream.standard_template['transfer_gb'] = 401
            w.h.sql("UPDATE provisiond.offer_listings SET read_at=clock_timestamp()-interval '1 day'")
            w.start_engine()
            eventually(lambda: listed_offers(w.h)[0]['metadata']['transfer_gb'] == 401)
            self.assertEqual(w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers'], [])

    @iteration_only
    def test_throttle_terms_change_before_claim_refuses_before_key_upload(self):
        # CNF-378 / OPS-43: terms that now bill overage fail the claim's sale re-test.
        with lnvps_database(custom=True, pilot_cap=12_000) as (journey, upstream):
            w, tenant = journey.workflow, journey.tenant
            (offer,) = listed_offers(w.h)
            body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0],
                        max_commitment_sats=15_000)
            w.stop_engine()
            op = str(UUID(w.request('POST', '/v1/machines', body, tenant, 'terms-changed', status=202)['id']))
            w.stop_api()
            w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor ||
                jsonb_build_object('traffic_evidence', jsonb_build_array(
                    (descriptor #> '{internal_pilot,traffic_evidence,0}') ||
                    jsonb_build_object('billed_overage', true, 'observed_on', CURRENT_DATE)))
                WHERE account='lab'""")
            Workflow.launch_api(w)
            w.start_engine()
            w.wait_status(op, 'failed')
            w.operation_reads(tenant, op, 'invalid_request', details=dict(reason='offer_not_sellable'))
            self.assertEqual(w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers'], [])
            refused = w.request('POST', '/v1/machines', body, tenant, 'terms-changed-new', status=400)
            self.assertEqual(refused['error']['details']['reason'], 'offer_not_sellable')
            self.assertFalse([path for method, path, _ in upstream.requests if method == 'POST'
                              and path in ('/api/v1/ssh-key', '/api/v1/vm/custom-template')])

    @iteration_only
    def test_internal_pilot_paid_loss_without_invoice_reply(self):
        # OVR-20 / CNF-380: reject stale evidence before taking a commitment.
        with lnvps_database(custom=True, pilot_cap=12_000, rate_age=timedelta(hours=1),
                            invoice_msat=10_643_000, lose_invoice_reply=True) as (journey, upstream):
            w, tenant = journey.workflow, journey.tenant
            (offer,) = listed_offers(w.h)
            self.assertTrue(offer['sellable'])
            self.assertIn('quote_rate', offer['metadata'])
            self.assertEqual(w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers'], [])
            before = journey.money_rows()
            body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0],
                        max_commitment_sats=15_000)
            refused = w.request('POST', '/v1/machines', body, tenant, 'stale-rate', status=503)
            self.assertEqual(refused['error']['details']['gate'], 'rate_unavailable')
            self.assertEqual(journey.money_rows(), before)

            # Age the cached listing to ask the ordinary scheduler to refresh it on restart.
            w.stop_engine()
            upstream.rate_updated = datetime.now(timezone.utc).isoformat()
            w.h.sql("""UPDATE provisiond.offer_listings SET read_at=now() - interval '16 minutes'
                       WHERE provider_account='lab'""")
            w.start_engine()
            eventually(lambda: w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers'])
            op = str(UUID(w.request('POST', '/v1/machines', body, tenant, 'lost-reply', status=202)['id']))
            w.wait_status(op, 'needs_reconciliation')
            history = journey.steps_for(op)
            self.assertEqual(history['invoice']['status'], 'unavailable')
            self.assertIsNone(journey.payable_invoice(op))

            # LDG-39 / pvr-6ngd: settlement is discovered on the provider's later read.
            upstream.stage, upstream.paid = 'gone', True
            eventually(lambda: journey.steps_for(op).get('resolution_read', {}).get('paid_msat') == 10_643_000)
            operator(w, f'/v1/operations/{op}/actions/resolve',
                     dict(resolution='abandoned', operator_ref='lost-invoice-reply'), 'lost-reply-resolution')
            self.assertEqual(upstream.requests['GET', '/api/v1/vm/1/renew', 503], 1,
                             'CNF-32: the invoice fixture must return the injected fault')
            self.assertEqual(upstream.received['GET', '/api/v1/vm/1/renew'], 1,
                             'CNF-32: one invoice creation request across all response statuses')
            settled = operation_state(w, op)
            self.assertEqual(settled['ledger'], [])
            (loss,) = settled['deficiencies']
            self.assertEqual((loss['cause'], loss['currency'], loss['native_minor']),
                             ('unrecoverable_first_unit', 'EUR', 450))
            self.assertEqual(w.h.sql("SELECT idempotency_key FROM provisiond.operator_deficiencies"),
                             f'unrecoverable_first_unit:lab:{op}')

    @iteration_only
    def test_internal_pilot_eur_late_delivery_deficiency(self):
        # OPS-33 / LDG-39/66: post the native loss after the expired reserve is released.
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000,
                            late_delivery=True) as (journey, upstream):
            w = journey.workflow
            op = pay_eur_pilot(journey, upstream, 'eur-late-delivery')
            upstream.stage, upstream.paid = 'gone', True
            w.wait_status(op, 'needs_reconciliation')
            eventually(lambda: snapshot(w, op)['commitment']['state'] == 'closed')
            pending = snapshot(w, op)
            self.assertEqual(pending['commitment']['reserved_sats'], 0)
            self.assertEqual(journey.steps_for(op)['payment']['status'], 'paid')
            charge = pending['operation']['request_summary']['first_unit']

            # pvr-9l5t: the matching paid invoice is visible on an incomplete page.
            upstream.payment_page_complete = False
            upstream.stage = 'delivered'
            # CNF-380: a provider rate replaced before recovery leaves the accepted rational.
            upstream.eur_rate = 30_000
            def observed():
                read = journey.steps_for(op).get('resolution_read', {})
                return read if read.get('machine') and read.get('paid_amount_unconfirmed') else None
            self.assertIsNone(eventually(observed)['paid_msat'])
            path, body = f'/v1/operations/{op}/actions/resolve', dict(
                resolution='observed', external_id='1', operator_ref='late-delivery')
            response = operator(w, path, body, 'eur-observed')
            self.assertEqual(operator(w, path, body, 'eur-observed'), response)
            settled = operation_state(w, op)
            self.assertEqual(settled['operation']['resolution'], 'observed')
            self.assertEqual(settled['ledger'], [])
            # LDG-39: 10,643 paid sats at the accepted rational is one 450-cent native loss.
            (loss,) = settled['deficiencies']
            self.assertEqual(loss['cause'], 'unrecoverable_first_unit')
            self.assertEqual((charge['rate_num'], charge['rate_den']), (1_000_000, 42_283))
            self.assertEqual((loss['currency'], loss['native_minor'], loss['rate_num'], loss['rate_den']),
                             ('EUR', 450, 1_000_000, 42_283))
            self.assertEqual(w.h.sql("SELECT idempotency_key FROM provisiond.operator_deficiencies"),
                             f'unrecoverable_first_unit:lab:{upstream.invoice[0]}')

    @iteration_only
    def test_internal_pilot_eur_keep_retains_runway(self):
        # PRV-51 / API-68: operator keep retains the accepted paid-period pricing.
        # PRV-13b: this account's throttle evidence sits with its provider notes.
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000,
                            reject_delete=True, evidence='notes') as (journey, upstream):
            w = journey.workflow
            op = pay_eur_pilot(journey, upstream, 'eur-keep')
            terms = snapshot(w, op)['operation']['request_summary']['offer']['accepted_terms']
            rate = dict(terms['rate'], rate_num=1_000, rate_den=1)
            w.h.sql(f"INSERT INTO provisiond.rates VALUES('EUR','{json.dumps(rate)}',true)")
            w.h.sql(f"UPDATE provisiond.tenants SET status='suspended' WHERE id='{journey.tenant['tenant_id']}'")

            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'succeeded')
            (episode,) = operation_state(w, op)['episodes']
            w.wait_status(episode['current_operation_id'], 'failed')
            before = operation_state(w, op)
            self.assertEqual(before['episodes'][0]['state'], 'stalled')
            self.assertEqual(upstream.requests['DELETE', '/api/v1/vm/1', 409], 1)
            self.assertEqual(w.h.sql("SELECT value->>'rate_num' FROM provisiond.current_rates "
                                     "WHERE currency='EUR' AND available"), '1000')

            fields = ('customer_rate_num', 'customer_rate_den', 'protected_sats', 'runway_until')
            runway = tuple(before['machine'][field] for field in fields)
            accepted = Fraction(450 * terms['rate']['rate_num'],
                                terms['offer']['period_seconds'] * terms['rate']['rate_den'])
            self.assertEqual(Fraction(*runway[:2]), accepted)
            self.assertGreater(runway[2], 0)
            self.assertIsNotNone(runway[3])
            kept = operator(w, f"/v1/episodes/{episode['id']}/actions/keep",
                            dict(operator_ref='keep-paid-eur'), 'eur-episode-keep')
            self.assertEqual((kept['state'], kept['close_reason']), ('closed', 'kept'))
            after = operation_state(w, op)['machine']
            self.assertEqual(tuple(after[field] for field in fields), runway)

            # WIR-30: the offer states no maximum, for the bound does not reach what is bought.
            (quote,) = w.request('GET', '/v1/providers/lab/offers', tenant=journey.tenant)['offers']
            self.assertIsNone(quote['max_rate_outage_seconds'])
            # PRV-51, LDG-64: its period is paid. An outage of its currency, however long, neither
            # cancels it nor gives it a deadline, and raises no alarm on its account's behalf.
            w.h.sql("UPDATE provisiond.rate_observations SET observed_at=observed_at-interval '2 hours',"
                    "accepted_at=accepted_at-interval '2 hours'", role='migrator')
            self.assertEqual(w.h.sql("SELECT provisiond.rate_outage_start('EUR',clock_timestamp())"
                                     "<clock_timestamp()-interval '600 seconds'"), 't')
            account_passes(w)
            self.assertEqual([e['close_reason'] for e in operation_state(w, op)['episodes']], ['kept'])
            self.assertEqual(w.h.sql("SELECT body->>'rate_outage_deadline' IS NULL FROM provisiond.machine_views"), 't')
            self.assertEqual(w.h.sql("SELECT count(*) FROM provisiond.rate_conditions"), '0')
            # OPS-41 step 4: past the bound, with the history or without a row of it, a funding cancellation
            # that is already queued still waits, and nothing is sent.
            w.h.sql(f"UPDATE provisiond.tenants SET status='active' WHERE id='{journey.tenant['tenant_id']}'")
            queued, _ = seed_cleanup(w, journey.tenant, before['machine']['id'], 'paid-outage')
            def waits():
                decided = lambda: [e['decision'] for e in w.events('engine', 'delete_decision') if e['operation'] == queued]
                seen = len(decided())
                eventually(lambda: len(decided()) >= seen + 2)
                self.assertEqual(set(decided()), {'no_rate'})
            waits()
            w.h.sql("DELETE FROM provisiond.rate_observations", role='migrator')
            waits()
            self.assertEqual(w.h.sql("SELECT body->>'rate_outage_deadline' IS NULL FROM provisiond.machine_views"), 't')
            self.assertEqual(upstream.requests['DELETE', '/api/v1/vm/1', 409], 1)

    @iteration_only
    def test_internal_pilot_custom_eur_refuses_invoice_above_either_cap(self):
        # CNF-379: the two cases isolate the operator cap and the exact converted ceiling.
        for cap_sats, invoice_msat in [(10_642, 10_643_000), (12_000, 10_643_001)]:
            with self.subTest(cap_sats=cap_sats, invoice_msat=invoice_msat), \
                    lnvps_database(custom=True, pilot_cap=cap_sats, invoice_msat=invoice_msat) as (journey, upstream):
                w, tenant = journey.workflow, journey.tenant
                (offer,) = listed_offers(w.h)
                body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0],
                            max_commitment_sats=15_000)
                before = journey.money_rows()
                queued = w.request('POST', '/v1/machines', body, tenant, 'custom-over-cap', status=202)
                op = str(UUID(queued['id']))
                history = eventually(lambda: journey.steps_for(op).get('invoice'))
                self.assertEqual((history['status'], history['reason']), ('refused', 'amount'))
                w.wait_status(op, 'needs_reconciliation')
                self.assertNotIn('payable', journey.steps_for(op))
                self.assertIsNone(journey.payable_invoice(op))
                self.assertEqual(journey.money_rows()['ledger'], before['ledger'])
                self.assertEqual(upstream.requests['GET', '/api/v1/vm/1/renew', 200], 1)
                self.assertFalse(upstream.paid)

    @iteration_only
    def test_saved_payment_method_refuses_invoice(self):
        # PRV-51: once the unpaid order is accepted, refusal leaves it in reconciliation.
        with lnvps_database(saved_methods=[dict(id=1)]) as (journey, upstream):
            w, tenant = journey.workflow, journey.tenant
            before = journey.money_rows()
            body = dict(w.create_body(tenant), offer=journey.offer['id'], region=journey.offer['regions'][0],
                        max_commitment_sats=15_000)
            queued = w.request('POST', '/v1/machines', body, tenant, 'saved-method-refusal', status=202)
            op = str(UUID(queued['id']))
            w.wait_status(op, 'needs_reconciliation')
            history = journey.steps_for(op)
            self.assertFalse(history['saved_payment_methods']['empty'])
            self.assertTrue(history['order']['accepted'])
            self.assertNotIn('invoice_requested', history)
            self.assertEqual(journey.money_rows()['ledger'], before['ledger'])
            self.assertEqual(upstream.requests['GET', '/api/v1/vm/1/renew', 200], 0)

    @iteration_only
    def test_internal_pilot_payer_stop_and_cleanup(self):
        # OVR-20 / CNF-374 / CNF-375: one external fixture payment, one machine.
        with lnvps_database() as (journey, upstream):
            h, w, tenant = journey.h, journey.workflow, journey.tenant
            # The payer's role reads the handoff view and nothing beneath it.
            h.sql("""GRANT USAGE ON SCHEMA provisiond TO observer;
                GRANT SELECT ON provisiond.pay_first_payable TO observer;""")
            assert {p.name for p in w.credentials.iterdir()} == {w.account['credential_name']}
            body = dict(w.create_body(tenant), offer=journey.offer['id'], region=journey.offer['regions'][0],
                        ssh_public_keys=[journey.guest_key.with_suffix('.pub').read_text().strip()],
                        max_commitment_sats=15_000)
            w.stop_engine()
            before = journey.money_rows()
            queued = w.request('POST', '/v1/machines', body, tenant, 'pilot-order', status=202)
            op = str(UUID(queued['id']))
            payment_hash, encoded, _ = upstream.invoice
            approval = (op, payment_hash)

            def read_payable(operation):
                query = LNVPS_INVOICE_QUERY.format(operation=UUID(operation))
                rows = h.sql(f'BEGIN READ ONLY;\n{query};\nCOMMIT;', role='observer').splitlines()
                assert rows[0] == 'BEGIN' and rows[-1] == 'COMMIT' and len(rows) in (2, 3)
                return json.loads(rows[1]) if len(rows) == 3 else None

            funded = SimulatedPayer(10_001, read_payable)
            assert funded.pay(op, approval, upstream.invoice) == 'unrecorded'
            assert not funded.payments
            # PRV-26 (CNF-82): no field of this provider is free. The order names the key that was made for
            # this create, and the row held that key when the order arrived.
            bound = []
            upstream.after_order = lambda: bound.append((str(upstream.attached_key), h.sql(
                f"SELECT request_summary->>'temporary_key_ids' FROM provisiond.operations WHERE id='{op}'")))
            w.start_engine()
            eventually(lambda: read_payable(op))
            assert bound == [('1', '["1"]')], bound
            short = SimulatedPayer(9_999, read_payable)
            assert short.pay(op, approval, upstream.invoice) == 'over_cap'
            assert not short.payments
            assert funded.pay(op, approval, upstream.invoice) == 'paid'
            assert funded.payments == {payment_hash: 10_001}
            assert funded.pay(op, approval, upstream.invoice) == 'duplicate'

            # CNF-375: a simulated wallet success and a delivered VM still need
            # provider payment evidence. The second poll follows handling of the
            # first unpaid reply. Also stop waiting if a faulty worker records payment.
            upstream.stage = 'delivered'
            payment_read = ('GET', '/api/v1/subscriptions/1/payments', 200)
            reads = upstream.requests[payment_read]
            eventually(lambda: upstream.requests[payment_read] >= reads + 2 or 'payment' in journey.steps_for(op))
            assert 'payment' not in journey.steps_for(op), 'provider still lists the invoice as unpaid'
            unpaid = snapshot(w, op)
            assert unpaid['operation']['status'] == 'running' and not unpaid['ledger'] and not unpaid['machines']
            upstream.paid = True
            w.wait_status(op, 'succeeded')
            settled = snapshot(w, op)
            (machine,), (debit,) = settled['machines'], appended_ledger(before, journey.money_rows())
            assert debit['amount_sats'] == -10_000 and debit['kind'] == 'first_unit_debit'
            assert journey.steps_for(op)['payment']['payment_hash'] == payment_hash
            assert machine['state'] == 'cancellation_scheduled' and upstream.keys == {1: op}
            assert encoded not in json.dumps(w.request('GET', f'/v1/operations/{op}', tenant=tenant))
            assert encoded not in json.dumps(settled['operation']['request_summary'])

            disable_orders(w, 'lab')
            assert_create_disabled(w, tenant, body)
            eventually(lambda: snapshot(w, op)['machines'][0]['state_observed_at'] > machine['state_observed_at'])
            view = w.request('GET', f"/v1/machines/{machine['id']}", tenant=tenant)
            assert view['state'] == 'cancellation_scheduled' and upstream.keys == {1: op}
            deleted = deletion(w, tenant, machine['id'], 'pilot-delete')
            eventually(lambda: upstream.vm_delete_started)
            assert upstream.keys == {1: op}
            upstream.stage = 'gone'
            w.wait_status(deleted, 'succeeded')
            assert journey.steps_for(deleted)['delete_gone']['http_status'] == 404
            passes = len(w.events('engine', 'account_pass_complete'))
            eventually(lambda: len(w.events('engine', 'account_pass_complete')) > passes
                       and upstream.deleted_keys == [1])
            state = snapshot(w, op)
            assert state['machines'][0]['state'] == 'deleted' and state['commitment']['state'] == 'closed'
            assert not upstream.keys
            requests = upstream.requests.copy()
            orders = sum(count for (method, path, _), count in requests.items()
                         if (method, path) == ('POST', '/api/v1/vm'))
            invoices = sum(count for (method, path, _), count in requests.items()
                           if (method, path) == ('GET', '/api/v1/vm/1/renew'))
            assert orders == invoices == 1
            h.event('internal_pilot_observed', payer_cap_sats=10_001, gross_paid_sats=10_001,
                    insufficient_funds_sats=9_999, provider_orders=orders, provider_invoices=invoices,
                    recorded_only=True, new_create_refused=True, provider_gone_http_status=404,
                    operation_keys_deleted=len(upstream.deleted_keys))

    @iteration_only
    def test_msat_btc_order_keeps_its_own_cost_and_key_through_retention(self):
        # LDG-4 (pvr-c8g1), STO-61 / LDG-75 (pvr-17vs), PRV-9 (pvr-tb4o).
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001) as (journey, upstream):
            h, w, tenant = journey.h, journey.workflow, journey.tenant
            payment_hash = upstream.invoice[0]
            self.assertEqual((journey.offer['recurring_price'], journey.offer['sellable']),
                             ('0.00010000001', True))
            (quote,) = w.request('GET', '/v1/providers/lab/offers', tenant=tenant)['offers']
            self.assertEqual(quote['first_unit_sats'], 10_001)
            before = journey.money_rows()
            op = payable_order(journey, 'msat-order')
            accepted = snapshot(w, op)['operation']['request_summary']
            rate = accepted['offer']['accepted_terms']['rate']
            self.assertEqual((rate['minor_scale'], rate['rate_num'], rate['rate_den'], rate['source']),
                             (11, 1, 1000, 'btc_unit_identity'))
            self.assertEqual((accepted['first_unit']['native_minor'], accepted['first_unit']['sats']),
                             (10_000_001, 10_001))
            history = journey.steps_for(op)
            basis = history['invoice_requested']['basis']
            self.assertEqual(
                [basis[key] for key in ('currency', 'minor_scale', 'period_minor', 'setup_minor', 'rate_num',
                                        'rate_den', 'ceiling_msat', 'limit_msat', 'rounding_rule_version')],
                ['BTC', 11, 10_000_001, 0, 1, 1000, 10_000_001, 10_000_001, 'exact-msat'])
            self.assertEqual(history['invoice']['decoded']['amount_msat'], 10_000_001)
            payer = SimulatedPayer(10_002, journey.payable_invoice)
            self.assertEqual(payer.pay(op, (op, payment_hash), upstream.invoice), 'paid')
            # PRV-9: only the registration the create recorded is attributable to it.
            upstream.keys.update({2: op, 3: 'operator-fixture'})
            upstream.stage, upstream.paid = 'delivered', True
            w.wait_status(op, 'succeeded')
            created = snapshot(w, op)
            (machine,) = created['machines']
            (debit,) = appended_ledger(before, journey.money_rows())
            self.assertEqual(
                [debit[key] for key in ('kind', 'amount_sats', 'native_minor', 'native_currency',
                                        'rate_num', 'rate_den', 'rate_source')],
                ['first_unit_debit', -10_001, 10_000_001, 'BTC', 1, 1000, 'btc_unit_identity'])
            self.assertEqual(journey.steps_for(op)['payment']['amount_msat'], 10_000_001)

            # LDG-75: the payment discharges this order only. The unpaid order of the same
            # tenant, account and currency stays accrued.
            other, month = unpaid_order(h, op, 10_000_001)
            paid_cost = [op, 'ledger_entry', 'first_unit_debit', 'BTC', 10_000_001, debit['created_at'][:7], True]
            unpaid_cost = [other, 'deficiency', 'unrecoverable_first_unit', 'BTC', 10_000_001, month, False]
            coverage = order_coverage(h)
            self.assertEqual(coverage['costs'], sorted([paid_cost, unpaid_cost]))
            self.assertEqual(coverage['uncovered'], [['lab', 'BTC', month, 10_000_001]])
            order = coverage['orders'][op]
            self.assertEqual(
                [order[key] for key in ('provider_account', 'native_currency', 'provider_vm',
                                        'provider_subscription', 'paid_msat', 'discharged')],
                ['lab', 'BTC', '1', '1', 10_000_001, True])
            self.assertEqual((order['basis'], order['invoice']['payment_hash'], order['invoice']['amount_msat']),
                             (basis, payment_hash, 10_000_001))
            self.assertEqual((coverage['orders'][other]['paid_msat'], coverage['orders'][other]['discharged']),
                             (None, False))

            # D-176: the customer history expires while the live machine keeps its key owner.
            expire_operation_receipts(w, op)
            w.request('GET', f'/v1/operations/{op}', tenant=tenant, status=410)
            w.stop_engine()
            w.start_engine()
            account_passes(w)
            self.assertEqual(order_coverage(h), coverage)
            self.assertEqual(h.sql(f"SELECT count(*) FROM provisiond.operations WHERE id='{op}'"), '1')
            self.assertEqual(upstream.deleted_keys, [], 'PRV-9 retains a key the provider VM still uses')

            deleted = deletion(w, tenant, machine['id'], 'msat-delete')
            eventually(lambda: upstream.vm_delete_started)
            upstream.stage = 'gone'
            w.wait_status(deleted, 'succeeded')
            # The retained owner permits deletion of its key. Unbound registrations remain.
            eventually(lambda: cleanup_reports(h) == {'2', '3'} and upstream.deleted_keys == [1])
            age_deleted_machine(w, machine['id'])
            retire(w, op)
            account_passes(w)
            self.assertEqual(upstream.deleted_keys, [1])
            self.assertEqual(upstream.keys, {2: op, 3: 'operator-fixture'},
                             'PRV-9 retains registrations without a stored owner')
            # LDG-4: the BTC leg read no exchange rate and opened no outage.
            self.assertEqual(h.sql("SELECT count(*) FROM provisiond.rate_observations WHERE currency='BTC'"), '0')
            self.assertEqual(h.sql("SELECT string_agg(cause,',') FROM provisiond.operator_deficiencies"),
                             'unrecoverable_first_unit')
            self.assertEqual(order_coverage(h), coverage)
            done = upstream.requests
            check_declarations(
                self, created, dict(list_offers=done['GET', '/api/v1/vm/templates', 200], provision_virtual=done['POST', '/api/v1/vm', 200],
                                  delete_machine=done['DELETE', '/api/v1/vm/1', 200]),
                dict(account='lab', kind='lnvps', ordering_channels=[dict(
                    name='pay_first', provider_payment='pay_first', correlator='none', offer_is_resource=False,
                    order_budget=dict(limit=20, per=3600))], evidence_sources=dict(delete=['write_goal_state', 'resource_read']),
                    visibility_window=dict(declared_seconds=5, sample_size=0, unmeasured=True), cancellation_bound=w.account['cancellation_bound'],
                    traffic_bound=None, billing_unit=None, rescue_address_family=None, surviving_attachments=[]),
                dict(ordering_channels=done['GET', '/api/v1/vm', 200], evidence_sources=done['GET', '/api/v1/vm/1', 404]))

    @iteration_only
    def test_btc_create_admitted_in_micro_btc_settles_at_its_identity(self):
        # LDG-4 / D-111 (pvr-c8g1): a create admitted before the millisatoshi unit keeps its rate.
        with lnvps_database() as (journey, upstream):
            h, w, tenant = journey.h, journey.workflow, journey.tenant
            body = dict(w.create_body(tenant), offer=journey.offer['id'], region=journey.offer['regions'][0],
                        max_commitment_sats=15_000)
            w.stop_engine()
            before = journey.money_rows()
            op = str(UUID(w.request('POST', '/v1/machines', body, tenant, 'micro-btc-order', status=202)['id']))
            summary = snapshot(w, op)['operation']['request_summary']
            rate = summary['offer']['accepted_terms']['rate']
            self.assertEqual((rate['minor_scale'], rate['rate_num'], rate['rate_den']), (11, 1, 1000))
            rate.update(minor_scale=6, rate_num=100, rate_den=1)
            for charge in (summary['first_unit'], summary['setup_fee']):
                if 'rate_num' in charge:
                    charge.update(native_minor=charge['native_minor'] // 100_000, rate_num=100, rate_den=1)
            self.assertEqual(summary['first_unit']['native_minor'], 100)
            h.sql(f"UPDATE provisiond.operations SET request_summary=$fixture${json.dumps(summary)}$fixture$ "
                  f"WHERE id='{op}'")
            w.start_engine()
            payable = eventually(lambda: journey.payable_invoice(op))
            self.assertEqual(payable['decoded']['amount_msat'], 10_000_000)
            basis = journey.steps_for(op)['invoice_requested']['basis']
            self.assertEqual(
                [basis[key] for key in ('minor_scale', 'period_minor', 'rate_num', 'rate_den', 'ceiling_msat')],
                [6, 100, 100, 1, 10_000_000])

            # Recovery: a restart between the recorded invoice and its payment.
            w.stop_engine()
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            payer = SimulatedPayer(10_001, journey.payable_invoice)
            self.assertEqual(payer.pay(op, (op, upstream.invoice[0]), upstream.invoice), 'paid')
            # The provider lists the matching invoice as paid on an incomplete page.
            upstream.payment_page_complete = False
            upstream.stage, upstream.paid = 'delivered', True
            read = eventually(lambda: journey.steps_for(op).get('resolution_read', {}).get('machine')
                              and journey.steps_for(op)['resolution_read'])
            self.assertEqual((read['paid_msat'], read['recorded_invoice_paid']), (None, True))
            self.assertIsNone(journey.payable_invoice(op), 'PRV-51 withholds a recorded paid invoice')
            operator(w, f'/v1/operations/{op}/actions/resolve',
                     dict(resolution='observed', external_id='1', operator_ref='micro-btc'), 'micro-btc-observed')
            (debit,) = appended_ledger(before, journey.money_rows())
            self.assertEqual(
                [debit[key] for key in ('kind', 'amount_sats', 'native_minor', 'rate_num', 'rate_den')],
                ['first_unit_debit', -10_000, 100, 100, 1])
            # The micro-BTC row reads as the same 10,000,000 msat cost, discharged by its payment.
            coverage = order_coverage(h)
            self.assertIsNone(coverage['orders'][op]['paid_msat'])
            self.assertEqual(coverage['costs'], [[op, 'ledger_entry', 'first_unit_debit', 'BTC', 10_000_000,
                                                  debit['created_at'][:7], True]])
            self.assertEqual(coverage['uncovered'], [])
            self.assertEqual(h.sql('SELECT count(*) FROM provisiond.operator_deficiencies'), '0')

    @iteration_only
    def test_unvalued_confirmed_payment_keeps_exposure_open(self):
        # LDG-39: keep confirmed BTC payment evidence if the accepted EUR rational is missing.
        with lnvps_database() as (journey, _):
            h, w = journey.h, journey.workflow
            op, already_marked = str(uuid4()), str(uuid4())
            tenant = journey.tenant['tenant_id']
            h.sql(f"""BEGIN;
                INSERT INTO provisiond.pay_first_orders(operation_id,tenant_id,provider_account,native_currency)
                  VALUES('{op}','{tenant}','lab','EUR'), ('{already_marked}','{tenant}','lab','EUR');
                INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome)
                  SELECT operation_id, step, outcome
                  FROM provisiond.pay_first_orders
                  CROSS JOIN (VALUES
                    ('invoice_requested','{{"basis":{{"currency":"EUR"}}}}'::jsonb),
                    ('resolution_read','{{"paid_seen":true,"paid_msat":10643000}}'::jsonb)
                  ) evidence(step,outcome) WHERE operation_id IN ('{op}','{already_marked}');
                INSERT INTO provisiond.pay_first_steps(operation_id,step,outcome) VALUES
                  ('{already_marked}','exposure_closed','{{"reason":"paid"}}');
                COMMIT;""")
            account_passes(w)
            self.assertEqual(order_coverage(h)['costs'], [])
            with self.subTest('new closure'):
                self.assertNotIn('exposure_closed', journey.steps_for(op),
                                 'LDG-39 requires a booked cost before closing a paid exposure')
            with self.subTest('retained exposure'):
                self.assertEqual(h.sql(f"SELECT count(*) FROM provisiond.pay_first_open_exposures "
                                       f"WHERE operation_id IN ('{op}','{already_marked}')"), '2',
                                 'LDG-39 keeps previously misclosed orders visible for valuation')

    @iteration_only
    def test_listed_order_is_unrecorded_only_once_its_reserve_is_released(self):
        # PRV-51/OPS-32/33: the provider lists an unpaid order as a machine. While its create holds the
        # customer's reserve, that is no stray machine; after an abandonment it is the operator's problem.
        def check_is_complete(w):
            """LDG-20/40: only a complete check lifts a halt. Every account and balance is stated here."""
            w.h.sql("""UPDATE provisiond.provider_accounts SET descriptor=descriptor||'{"bitcoin_direct":true}';
                UPDATE provisiond.funding_health SET solvency_halt=true""")
            account_passes(w)
            covered = operator(w, '/v1/provider-accounts/lab/billing', method='GET')['coverage']
            self.assertIs(covered['halt_in_force'], not covered['complete'], covered)
            return covered['complete']

        with lnvps_database(held_sats=1_000_000) as (journey, upstream):
            h, w = journey.h, journey.workflow
            op = payable_order(journey, 'listed-order')
            account_passes(w)
            self.assertEqual(cleanup_reports(h, 'machine'), set(), 'the order that waits for its payer')
            self.assertTrue(check_is_complete(w), 'CNF-88: the order that waits for its payer')
            w.stop_engine()
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            account_passes(w)
            self.assertEqual(cleanup_reports(h, 'machine'), set(), 'the order in reconciliation')
            self.assertTrue(check_is_complete(w), 'CNF-88: the order in reconciliation')
            # CNF-88: a payment that only the payer reports changes nothing.
            refusal = operator(w, f'/v1/operations/{op}/actions/resolve', dict(
                resolution='absent', operator_ref='payer-paid', payer_evidence=dict(
                    payment_hash='11' * 32, payment='succeeded', no_authorization_since='2026-12-28T10:00:00Z',
                    read_at='2026-12-28T10:00:00Z')), 'payer-paid', status=409)
            self.assertEqual(refusal['error']['details'], dict(reason='state'))
            account_passes(w)
            self.assertEqual(cleanup_reports(h, 'machine'), set(), 'only the payer says it is paid')
            operator(w, f'/v1/operations/{op}/actions/resolve',
                     dict(resolution='abandoned', operator_ref='payer-record-uncertain'), 'listed-order')
            eventually(lambda: cleanup_reports(h, 'machine') == {'1'})
            self.assertFalse(check_is_complete(w), 'an unrecorded machine can still bill the operator')
            upstream.stage = 'absent'
            eventually(lambda: cleanup_reports(h, 'machine') == set())
        # The provider's record shows the invoice paid, or OPS-33 releases the reserve: it is reported.
        for arm in ('paid', 'released'):
            with self.subTest(arm), lnvps_database() as (journey, upstream):
                h, w = journey.h, journey.workflow
                op = payable_order(journey, 'listed-' + arm)
                w.stop_engine()
                w.start_engine()
                w.wait_status(op, 'needs_reconciliation')
                account_passes(w)
                self.assertEqual(cleanup_reports(h, 'machine'), set())
                if arm == 'paid':
                    upstream.paid = True
                else:
                    h.sql(f"UPDATE provisiond.operations SET mutation_wait_ended_at=clock_timestamp()-interval '1 day' WHERE id='{op}'")
                eventually(lambda: cleanup_reports(h, 'machine') == {'1'})
                state = operation_state(w, op)
                self.assertEqual((state['operation']['status'], [c['state'] for c in state['commitments']]),
                                 ('needs_reconciliation', ['open' if arm == 'paid' else 'closed']))

    @iteration_only
    def test_removed_order_ends_only_on_the_payers_record(self):
        # CNF-375, PRV-51, WIR-35, OPS-27/31: the provider removed the unpaid order before anyone read that its
        # invoice had ended.
        with lnvps_database() as (journey, upstream):
            h, w = journey.h, journey.workflow
            clock = lambda t: f'{t:%Y-%m-%dT%H:%M:%SZ}'
            removed = lambda op: journey.steps_for(op).get('resolution_read', {}).get('order_removed')

            def resolve(op, key, status=200, resolution='absent', **payer):
                body = dict(resolution=resolution, operator_ref='opref-node-record')
                if payer:
                    body['payer_evidence'] = payer
                return operator(w, f'/v1/operations/{op}/actions/resolve', body, key, status=status)

            def refused(op, name, **payer):
                before = operation_state(w, op)
                with self.subTest(name):
                    error = resolve(op, 'refused-' + name.replace(' ', '-'), 409, **payer)['error']
                    self.assertEqual((error['kind'], error['details']), ('conflict', dict(reason='state')))
                    self.assertEqual(operation_state(w, op), before)
                    self.assertNotIn('payer_evidence', journey.steps_for(op))

            def ended_free(op, evidence):
                """The reserve is released in full, nothing is charged, and the restricted record says why."""
                state, steps = operation_state(w, op), journey.steps_for(op)
                self.assertEqual((state['operation']['status'], state['operation']['resolution'], state['ledger'],
                                  state['deficiencies'], [c['state'] for c in state['commitments']]),
                                 ('failed', 'absent', [], [], ['closed']))
                kept = steps['payer_evidence']
                self.assertEqual((kept['evidence'], kept['operator'], kept['operator_ref']),
                                 (evidence, 'operator-a', 'opref-node-record'))
                self.assertTrue(kept['decided_at'])
                # LDG-39: the invoice can cost nothing any more, so the solvency check waits for nothing.
                self.assertEqual(h.sql(f"SELECT count(*) FROM provisiond.pay_first_open_exposures WHERE operation_id='{op}'"), '0')

            def swept(op):
                """PRV-36: sweeps that began past the create's window, so that what they read could count."""
                past = f"SELECT clock_timestamp()-COALESCE(mutation_wait_ended_at,updated_at)>interval '6 seconds' FROM provisiond.operations WHERE id='{op}'"
                eventually(lambda: h.sql(past) == 't')
                account_passes(w)

            def forget(op):
                """PRV-9: a pruned row binds no key, and the provider takes no second one. So the sweep comes first."""
                eventually(lambda: not upstream.keys)
                retire(w, op)

            op, end = removed_order(journey, upstream, 'removed-none', '11' * 32)
            read = datetime.now(timezone.utc)
            good = dict(payment_hash='11' * 32, payment='none', read_at=clock(read),
                        no_authorization_since=clock(read - timedelta(seconds=30)))
            # First a payment read that fails, then a listing that still shows the machine, then one that fails.
            for name, stage, status, blocked in (('payment read failed', 'absent', 503, False),
                                                 ('machine shown', 'unpaid', 404, False),
                                                 ('listing failed', 'absent', 404, True)):
                upstream.stage, upstream.payments_status, upstream.enumeration_blocked = stage, status, blocked
                w.start_engine()
                w.wait_status(op, 'needs_reconciliation')
                swept(op)
                self.assertIsNone(removed(op), name)
                refused(op, name, **good)
                w.stop_engine()
            upstream.enumeration_blocked = False
            w.start_engine()
            eventually(lambda: removed(op))
            account_passes(w)
            state = operation_state(w, op)
            self.assertEqual((state['operation']['status'], state['operation']['resolution'],
                              [c['state'] for c in state['commitments']]), ('needs_reconciliation', None, ['open']),
                             'OPS-27: no pass resolves it')
            refused(op, 'no evidence')
            for payment in ('succeeded', 'in_flight', 'unknown'):
                refused(op, payment, **dict(good, payment=payment))
            refused(op, 'another hash', **dict(good, payment_hash='22' * 32))
            inside = clock(end + timedelta(seconds=300))
            refused(op, 'inside the margin', **dict(good, read_at=inside, no_authorization_since=inside))
            refused(op, 'still authorized', **dict(good, no_authorization_since=clock(read + timedelta(seconds=1))))
            refused(op, 'read in the future', **dict(good, read_at=clock(read + timedelta(hours=1))))
            error = resolve(op, 'wrong-form', 400, 'abandoned', **good)['error']
            self.assertEqual((error['kind'], error['details']), ('invalid_request', dict(field='/payer_evidence')))
            self.assertEqual(resolve(op, 'node-record', **good), resolve(op, 'node-record', **good))
            ended_free(op, good)

            # Once more with a payment that finally failed.
            forget(op)
            op, _ = removed_order(journey, upstream, 'removed-failed', '33' * 32)
            w.start_engine()
            eventually(lambda: removed(op))
            failed = dict(good, payment_hash='33' * 32, payment='failed', read_at=clock(datetime.now(timezone.utc)))
            resolve(op, 'node-record-failed', **failed)
            ended_free(op, failed)
            # LDG-39: a payment that the provider shows after all is the operator's cost, once.
            upstream.payments_status, upstream.paid = None, True
            eventually(lambda: operation_state(w, op)['deficiencies'])
            account_passes(w)
            state = operation_state(w, op)
            self.assertEqual(([d['cause'] for d in state['deficiencies']], state['ledger']), (['unrecoverable_first_unit'], []))

            # The provider's record showed this one paid before it was removed.
            forget(op)
            op, _ = removed_order(journey, upstream, 'removed-paid', '44' * 32)
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            swept(op)
            refused(op, 'shown paid', **dict(good, payment_hash='44' * 32, read_at=clock(datetime.now(timezone.utc))))

    @iteration_only
    def test_expired_reserve_released_before_blocking_exposure_read(self):
        # OPS-33: a payment read on a settled order must not hold another order's funds.
        with lnvps_database() as (journey, upstream):
            h, w, tenant = journey.h, journey.workflow, journey.tenant
            op = payable_order(journey, 'blocking-exposure')
            w.stop_engine()
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            w.stop_engine()
            operator(w, f'/v1/operations/{op}/actions/resolve',
                     dict(resolution='abandoned', operator_ref='payer-record-uncertain'), 'block-read')

            body = dict(w.create_body(tenant), offer=journey.offer['id'], region=journey.offer['regions'][0],
                        max_commitment_sats=15_000)
            pending = str(UUID(w.request('POST', '/v1/machines', body, tenant, 'expired-reserve', status=202)['id']))
            h.sql(f"""UPDATE provisiond.operations SET status='needs_reconciliation', request=NULL,
                claim_number=1, about_to_order_at=clock_timestamp()-interval '1 day',
                mutation_wait_ended_at=clock_timestamp()-interval '1 day' WHERE id='{pending}'""")
            self.assertEqual(snapshot(w, pending)['commitment']['state'], 'open')

            entered, release = Event(), Event()

            def block_payment_read():
                entered.set()
                release.wait(15)

            upstream.before_payment_read = block_payment_read
            try:
                w.start_engine()
                self.assertTrue(entered.wait(10), 'the exposure payment read must reach the provider')
                state = snapshot(w, pending)
                self.assertEqual((state['commitment']['state'], state['commitment']['reserved_sats']),
                                 ('closed', 0), 'OPS-33 must release before the exposure read returns')
                self.assertEqual(state['operation']['status'], 'needs_reconciliation')
            finally:
                release.set()

    @iteration_only
    def test_late_payment_after_uncertain_abandonment_is_one_order_cost(self):
        # CNF-375 / LDG-39 / LDG-75 / STO-61 (pvr-17vs).
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000) as (journey, upstream):
            h, w = journey.h, journey.workflow
            payment_hash = upstream.invoice[0]
            op = payable_order(journey, 'eur-late-payment')
            # A restart between the recorded invoice and its payment leaves the create unresolved.
            w.stop_engine()
            w.start_engine()
            w.wait_status(op, 'needs_reconciliation')
            eventually(lambda: 'resolution_read' in journey.steps_for(op))
            before = journey.money_rows()
            operator(w, f'/v1/operations/{op}/actions/resolve',
                     dict(resolution='abandoned', operator_ref='payer-record-uncertain'), 'uncertain-abandon')
            abandoned = operation_state(w, op)
            self.assertEqual((abandoned['operation']['status'], abandoned['operation']['resolution'],
                              abandoned['operation']['resolution_evidence']['operator_deficiency_msat']),
                             ('failed', 'abandoned', 0))
            self.assertEqual([c['state'] for c in abandoned['commitments']], ['closed'])
            # LDG-39/67: the invoice is still payable, and an unpaid abandonment is no cost.
            self.assertEqual(journey.money_rows(), before)
            other, month = unpaid_order(h, op, 450)
            unpaid_cost = [other, 'deficiency', 'unrecoverable_first_unit', 'EUR', 450, month, False]
            self.assertEqual(order_coverage(h)['costs'], [unpaid_cost])

            # STO-61: the payment arrives after retention pruned the operation row.
            retire(w, op)
            payments = ('GET', '/api/v1/subscriptions/1/payments', 200)
            reads = upstream.requests[payments]
            eventually(lambda: upstream.requests[payments] > reads)
            self.assertNotIn('exposure_closed', journey.steps_for(op))
            upstream.payment_page_complete = False
            upstream.stage, upstream.paid = 'gone', True
            eventually(lambda: journey.steps_for(op).get('resolution_read', {}).get('recorded_invoice_paid'))
            account_passes(w)
            history = journey.steps_for(op)
            self.assertIsNone(history['resolution_read']['paid_msat'], 'the partial page has no aggregate total')
            self.assertEqual(history.get('exposure_closed', {}).get('reason'), 'paid',
                             'LDG-39 values a matching paid invoice even from an incomplete page')

            def losses():
                return json.loads(h.sql(f"""SELECT COALESCE(jsonb_agg(to_jsonb(d)),'[]')
                    FROM provisiond.operator_deficiencies d WHERE operation_id='{op}'"""))
            # 10,643 paid sats at the accepted rational is one 450-cent native loss.
            (loss,) = losses()
            self.assertEqual(
                [loss[key] for key in ('provider_account', 'subject_kind', 'machine_id', 'cause', 'currency',
                                       'native_minor', 'rate_num', 'rate_den', 'idempotency_key')],
                ['lab', 'operation', None, 'unrecoverable_first_unit', 'EUR', 450, 1_000_000, 42_283,
                 f'unrecoverable_first_unit:lab:{payment_hash}'])
            paid_cost = [op, 'deficiency', 'unrecoverable_first_unit', 'EUR', 450, loss['opened_at'][:7], True]

            # Exactly one cost through restart and replay, with no customer debit.
            w.stop_engine()
            w.start_engine()
            reads = upstream.requests[payments]
            account_passes(w)
            self.assertEqual(upstream.requests[payments], reads, 'a closed exposure is not read again')
            self.assertEqual(losses(), [loss])
            self.assertEqual(journey.money_rows()['ledger'], before['ledger'])
            coverage = order_coverage(h)
            self.assertEqual(coverage['costs'], sorted([paid_cost, unpaid_cost]))
            self.assertEqual((coverage['orders'][op]['paid_msat'], coverage['orders'][op]['discharged'],
                              coverage['orders'][other]['discharged']), (None, True, False))
            # LDG-75: the late payment covers its own order and nothing else in the month.
            self.assertEqual(coverage['uncovered'], [['lab', 'EUR', month, 450]])
            # CNF-385 / WIR-54: the operator read keeps the retired order's link and its rational.
            read = operator(w, '/v1/provider-accounts/lab/billing', method='GET')
            orders = {o['operation_id']: o for o in read['pay_first_orders']}
            self.assertEqual(sorted(orders), sorted([op, other]))
            accepted = coverage['orders'][op]['basis']
            self.assertEqual(
                {key: orders[op][key] for key in ('provider_order', 'payment_hash', 'decoded_invoice_msat',
                                                  'native_currency', 'native_amount_minor', 'conversion',
                                                  'first_unit', 'setup_fee')} | dict(
                    payment=orders[op]['payment']['amount_msat']),
                dict(provider_order='1', payment_hash=payment_hash, decoded_invoice_msat='10643000',
                     native_currency='EUR', native_amount_minor='450',
                     conversion=dict(rate_num='1000000', rate_den='42283', source='lnvps_exchange_rate',
                                     observed_at=accepted['rate_observed_at'][:19] + 'Z', rounding_version='ceil-v1'),
                     first_unit=dict(kind='deficiency', id=str(loss['id'])), setup_fee=None,
                     # The provider listed the recorded invoice itself as paid: its decoded amount.
                     payment='10643000'))
            self.assertEqual(read['currencies'], [dict(
                currency='EUR', balance_minor=450, accrual_minor=450,
                accrued_months=[dict(billing_period=month, amount_minor=450)])])

    @contextmanager
    def late_btc_delivery(self, first_split):
        with lnvps_database(price_msat=10_000_001, invoice_msat=10_000_001,
                            late_delivery=True) as (journey, upstream):
            h, w, tenant = journey.h, journey.workflow, journey.tenant
            payment_hash = upstream.invoice[0]
            op = payable_order(journey, 'btc-late-delivery')
            payer = SimulatedPayer(10_002, journey.payable_invoice)
            self.assertEqual(payer.pay(op, (op, payment_hash), upstream.invoice), 'paid')
            upstream.stage, upstream.paid = 'gone', True
            w.wait_status(op, 'needs_reconciliation')
            eventually(lambda: snapshot(w, op)['commitment']['state'] == 'closed')
            if first_split:
                # An earlier valuation of the same invoice recorded one millisatoshi as setup.
                h.sql(f"""INSERT INTO provisiond.operator_deficiencies(provider_account,subject_kind,subject_id,
                    operation_id,cause,absorbed_seconds,native_minor,currency,rate_num,rate_den,idempotency_key)
                    VALUES('lab','operation','{op}','{op}','unrecoverable_setup_fee',0,1,'BTC',1,1000,
                           'unrecoverable_setup_fee:lab:{payment_hash}')""")
            upstream.stage = 'delivered'
            eventually(lambda: journey.steps_for(op).get('resolution_read', {}).get('machine'))
            operator(w, f'/v1/operations/{op}/actions/resolve',
                     dict(resolution='observed', external_id='1', operator_ref='late-delivery'), 'btc-observed')
            settled = operation_state(w, op)
            self.assertEqual((settled['operation']['resolution'], settled['ledger']), ('observed', []))
            recorded = sorted((loss['cause'], loss['currency'], loss['native_minor'], loss['rate_num'],
                               loss['rate_den'], loss['idempotency_key']) for loss in settled['deficiencies'])
            if first_split:
                self.assertEqual(recorded, [('unrecoverable_setup_fee', 'BTC', 1, 1, 1000,
                                             f'unrecoverable_setup_fee:lab:{payment_hash}')])
            else:
                self.assertEqual(recorded, [('unrecoverable_first_unit', 'BTC', 10_000_001, 1, 1000,
                                             f'unrecoverable_first_unit:lab:{payment_hash}')])
            yield h, w, tenant, upstream, settled

    @iteration_only
    def test_btc_late_delivery_loss_is_exact_and_opens_no_rate_outage(self):
        # LDG-4 / LDG-39 / LDG-40 (pvr-c8g1): the BTC leg needs no exchange rate, including at exit.
        with self.late_btc_delivery(first_split=False) as (h, w, tenant, upstream, settled):
            deleted = deletion(w, tenant, settled['machine']['id'], 'late-delete')
            eventually(lambda: upstream.vm_delete_started)
            upstream.stage = 'gone'
            w.wait_status(deleted, 'succeeded')
            self.assertEqual(
                h.sql("SELECT count(*) FROM provisiond.operator_deficiencies WHERE cause='rate_outage'"), '0')
            self.assertEqual(h.sql("SELECT count(*) FROM provisiond.rate_observations WHERE currency='BTC'"), '0')

    @iteration_only
    def test_first_recorded_split_stands_through_a_later_valuation(self):
        # LDG-39 (pvr-17vs): one split per provider account and invoice hash, whatever replays later.
        with self.late_btc_delivery(first_split=True):
            pass

    @iteration_only
    def test_disabling_the_pilot_withholds_the_payable_handoff(self):
        # OVR-19 / OVR-20: with the pilot off, an approved but unsubmitted payment cannot be
        # submitted and no new pilot order starts. Re-enabling needs a fresh approval.
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000) as (journey, upstream):
            h, w, tenant = journey.h, journey.workflow, journey.tenant
            op = payable_order(journey, 'pilot-disable')
            approval = (op, upstream.invoice[0])
            payer = SimulatedPayer(10_919, journey.payable_invoice)
            before = journey.money_rows()
            pilot = h.sql("SELECT descriptor->'internal_pilot' FROM provisiond.provider_accounts WHERE account='lab'")

            def set_pilot(value):
                w.stop_engine()
                w.stop_api()
                h.sql(f"""UPDATE provisiond.provider_accounts
                    SET descriptor=jsonb_set(descriptor, '{{internal_pilot}}', $fixture${value}$fixture$)
                    WHERE account='lab'""")
                Workflow.launch_api(w)
                w.start_engine()

            # A cap lowered below the recorded invoice withholds it, and the approved cap returns it.
            for cap, payable in [(10_642, False), (10_643, True)]:
                h.sql(f"""UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(
                    descriptor, '{{internal_pilot,max_invoice_sats}}', '{cap}') WHERE account='lab'""")
                self.assertEqual(journey.payable_invoice(op) is not None, payable)
            # The stored flag withholds the handoff at once, before any restart.
            h.sql("""UPDATE provisiond.provider_accounts
                SET descriptor=jsonb_set(descriptor, '{internal_pilot}', 'false') WHERE account='lab'""")
            self.assertIsNone(journey.payable_invoice(op))
            self.assertEqual(payer.pay(op, approval, upstream.invoice), 'unrecorded')
            # OVR-19: the deployment starts with a stated false and no cap.
            set_pilot('false')
            w.wait_status(op, 'needs_reconciliation')
            self.assertIsNone(journey.payable_invoice(op))
            self.assertEqual(payer.pay(op, approval, upstream.invoice), 'unrecorded')
            self.assertEqual(payer.payments, {})
            (offer,) = listed_offers(h)
            body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0],
                        max_commitment_sats=15_000)
            refused = w.request('POST', '/v1/machines', body, tenant, 'pilot-off-create', status=400)
            self.assertEqual(refused['error']['details']['reason'], 'offer_not_sellable')
            self.assertEqual(upstream.requests['POST', '/api/v1/vm/custom-template', 200], 1)
            self.assertEqual(journey.money_rows(), before)

            # The suspended authorization stays unusable. A fresh approval pays the same invoice.
            set_pilot(pilot)
            self.assertEqual(journey.payable_invoice(op)['decoded']['payment_hash'], approval[1])
            self.assertEqual(payer.pay(op, None, upstream.invoice), 'unapproved')
            self.assertEqual(payer.pay(op, (op, upstream.invoice[0]), upstream.invoice), 'paid')
            self.assertEqual(payer.payments, {approval[1]: 10_644})

    @iteration_only
    def test_invalid_pilot_record_withholds_the_payable_handoff(self):
        # OVR-19 / OVR-20: the payer reads the current opt-in record before any restart.
        with lnvps_database(custom=True, pilot_cap=12_000, invoice_msat=10_643_000) as (journey, _):
            h = journey.h
            op = payable_order(journey, 'pilot-invalid')
            h.sql("""GRANT USAGE ON SCHEMA provisiond TO observer;
                GRANT SELECT ON provisiond.pay_first_payable TO app, observer;""")
            query = LNVPS_INVOICE_QUERY.format(operation=UUID(op))
            pilot = json.loads(h.sql(
                "SELECT descriptor->'internal_pilot' FROM provisiond.provider_accounts WHERE account='lab'"))
            rate = pilot['eur_rate']

            def set_pilot(value):
                h.sql(f"""UPDATE provisiond.provider_accounts
                    SET descriptor=jsonb_set(descriptor, '{{internal_pilot}}', $fixture${json.dumps(value)}$fixture$)
                    WHERE account='lab'""")

            def visible(role):
                begin, *rows, end = h.sql(f'BEGIN READ ONLY;\n{query};\nCOMMIT;', role=role).splitlines()
                self.assertEqual((begin, end), ('BEGIN', 'COMMIT'))
                return len(rows) == 1

            self.assertTrue(visible('observer'))
            self.assertTrue(visible('app'))
            max_age = (2**63 - 1) // 1000
            max_cap = (2**64 - 1) // 1000
            invalid_rates = {
                'wrong source': dict(rate, source='other'),
                'blank approval': dict(rate, approval=' \t\n\u00a0\u2003'),
                'empty offers': dict(rate, offers=[]),
                'nonstring offer': dict(rate, offers=['custom:monthly-fixture', 1]),
                'wrong offers type': dict(rate, offers='custom:monthly-fixture'),
                'zero age': dict(rate, max_age_seconds=0),
                'negative age': dict(rate, max_age_seconds=-1),
                'fractional age': dict(rate, max_age_seconds=1.5),
                'overflow age': dict(rate, max_age_seconds=max_age + 1),
                'unknown EUR key': dict(rate, extra=None),
                'wrong EUR type': [],
            }
            invalid_pilots = {
                'dedicated payer off': dict(pilot, dedicated_payer=False),
                'operator only off': dict(pilot, operator_only=False),
                'missing operator only': {k: v for k, v in pilot.items() if k != 'operator_only'},
                'wrong payer type': dict(pilot, dedicated_payer='true'),
                'fractional cap': dict(pilot, max_invoice_sats=12_000.5),
                'decimal cap': dict(pilot, max_invoice_sats=12_000.0),
                'zero cap': dict(pilot, max_invoice_sats=0),
                'overflow cap': dict(pilot, max_invoice_sats=max_cap + 1),
                'unknown pilot key': dict(pilot, extra=None),
            }
            invalid_pilots.update({case: dict(pilot, eur_rate=value) for case, value in invalid_rates.items()})
            for field in ('max_daily_invoice_sats', 'max_monthly_invoice_sats'):
                invalid_pilots[f'{field} missing'] = {k: v for k, v in pilot.items() if k != field}
                for bad in (0, -1, 1.5, 1.0, '1', (2**63 - 1) // 1000 + 1):
                    invalid_pilots[f'{field} {bad!r}'] = dict(pilot, **{field: bad})
            for case, value in invalid_pilots.items():
                with self.subTest(pilot=case):
                    set_pilot(value)
                    self.assertFalse(visible('observer'))
                    self.assertFalse(visible('app'))

            for value in (dict(pilot, eur_rate=None),
                          dict(pilot, max_invoice_sats=max_cap, eur_rate=dict(rate, max_age_seconds=max_age))):
                set_pilot(value)
                self.assertTrue(visible('observer'))

    @iteration_only
    def test_dispatch_pilot_cap_gates_btc_payer_handoff(self):
        # PRV-51 / OVR-20: a cap first applied at dispatch still gates the payable read.
        for dispatch_cap in (None, 12_000):
            with self.subTest(dispatch_cap=dispatch_cap), lnvps_database() as (journey, _):
                h, w, tenant = journey.h, journey.workflow, journey.tenant

                def set_pilot(value):
                    h.sql(f"""UPDATE provisiond.provider_accounts SET descriptor=jsonb_set(
                        descriptor, '{{internal_pilot}}', '{json.dumps(value)}') WHERE account='lab'""")

                w.stop_engine()
                offer = journey.offer
                body = dict(w.create_body(tenant), offer=offer['id'], region=offer['regions'][0],
                            max_commitment_sats=15_000)
                queued = w.request('POST', '/v1/machines', body, tenant, 'btc-pilot-dispatch', status=202)
                op = str(UUID(queued['id']))
                w.wait_status(op, 'queued')
                pilot = dict(max_invoice_sats=dispatch_cap, max_daily_invoice_sats=100_000,
                             max_monthly_invoice_sats=200_000, dedicated_payer=True, operator_only=True)
                if dispatch_cap is not None:
                    set_pilot(pilot)
                w.start_engine()
                invoice = eventually(lambda: journey.payable_invoice(op))
                self.assertEqual(invoice['decoded']['amount_msat'], 10_000_000)
                basis = journey.steps_for(op)['invoice_requested']['basis']
                self.assertIsNone(basis['admission_cap_msat'])
                expected_cap_msat = None if dispatch_cap is None else dispatch_cap * 1000
                self.assertEqual(basis['dispatch_cap_msat'], expected_cap_msat)

                valid = dict(pilot, max_invoice_sats=9_999)
                invalid = {key: value for key, value in valid.items() if key != 'max_daily_invoice_sats'}
                for state, value, visible in [
                    ('lowered', valid, dispatch_cap is None),
                    ('invalid', invalid, False),
                    ('disabled', False, dispatch_cap is None),
                ]:
                    with self.subTest(pilot=state):
                        set_pilot(value)
                        self.assertEqual(journey.payable_invoice(op) is not None, visible)

    def test_payer_reserves_the_cap_including_fees(self):
        record = dict(encoded_invoice='fixture', decoded=dict(payment_hash='first', amount_msat=1000, network='regtest'))
        payer = SimulatedPayer(3, lambda _: record)
        assert payer.pay('op', ('op', 'first'), ('first', 'fixture', 1000)) == 'paid'
        record['decoded']['payment_hash'] = 'second'
        assert payer.pay('op2', ('op2', 'second'), ('second', 'fixture', 1000)) == 'over_cap'
        assert payer.payments == {'first': 2}

    def test_engine_start_disables_the_simulator(self):
        workflow = LnvpsWorkflow.__new__(LnvpsWorkflow)
        workflow.h = SimpleNamespace(root=Path("fixture"), target=Path("fixture/target"),
                                     env={}, ports=list(range(25500, 25510)),
                                     passwords={"app": "fixture"}, event=Mock(), extra=[])
        workflow.quiesced = False
        workflow.defect = None
        workflow.children = []
        workflow.parameters = workflow.h.root / "parameters"
        workflow.control = workflow.h.root / "control"
        workflow.credentials = workflow.h.root / "credentials"
        workflow.builds = {"engine": {"features": []}}
        workflow.build_identity = Mock(return_value=workflow.builds["engine"])

        with patch.object(Path, "open", mock_open(read_data="restart_pass_complete")), \
                patch("workflow.subprocess.Popen") as launch:
            launch.return_value.poll.return_value = None
            self.assertIs(workflow.start_engine(), launch.return_value)

        launch.assert_called_once()
        env = launch.call_args.kwargs["env"]
        self.assertEqual(env["PROVISIOND_PROVIDER_SIMULATOR"], "")
        self.assertEqual(env["CREDENTIALS_DIRECTORY"], str(workflow.credentials))

    def test_expiry_command_only_gets_provider_identity_and_stage(self):
        journey = LnvpsJourney.__new__(LnvpsJourney)
        journey.args = SimpleNamespace(expire_command=Path(__file__), run_dir=Path.cwd())
        with patch("journey.subprocess.run") as run, \
                patch.dict("os.environ", {"PROVISIOND_HARNESS_UNIT": "fixture.service", "PGPORT": "25500"}):
            journey.move_provider_expiry("23", "stop")
            with self.assertRaises(AssertionError):
                journey.move_provider_expiry("23", "renew")
        run.assert_called_once()
        args, = run.call_args.args
        self.assertEqual(args, [Path(__file__).resolve(), "23", "stop"])
        self.assertNotIn("PGPORT", run.call_args.kwargs["env"])
        self.assertNotIn("PROVISIOND_HARNESS_UNIT", run.call_args.kwargs["env"])

    def test_credit_witness_requires_a_unique_btc_balance_and_opt_out(self):
        record = {"auto_apply": False, "balances": [{"currency": "BTC", "balance": 9_999_902}]}
        self.assertEqual(LnvpsJourney.btc_credit(record), 9_999_902)
        with self.assertRaises(AssertionError):
            LnvpsJourney.btc_credit(dict(record, auto_apply=True))
        with self.assertRaises(ValueError):
            LnvpsJourney.btc_credit(dict(record, balances=record["balances"] * 2))
