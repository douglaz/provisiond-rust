"""Hetzner Robot auction stand-in. Run only on a private loopback port."""
from base64 import b64decode, b64encode
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from getpass import getuser
from hashlib import md5
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv6Address
import json
import secrets
import socket
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, unquote
from zoneinfo import ZoneInfo

from network import HOST
from robot_ssh import Guest


MARKER = 'auction-account'
MARKET = '/order/server_market/product'
ORDERS = '/order/server_market/transaction'
BERLIN = ZoneInfo('Europe/Berlin')


def product(number, **changes):
    ipv4 = dict(id='primary_ipv4', min=0, max=1, prices=[
        dict(location='FSN1', price=dict(net='1.70', gross='2.023',
             hourly_net='0.0027', hourly_gross='0.003213'),
             price_setup=dict(net='0', gross='0'))])
    return dict(dict(id=number, name='Auction server', architecture='x86_64',
                     cpu='AMD Ryzen 5', cpu_cores=6, memory_size=32, hdd_size=512,
                     hdd_count=2, traffic='unlimited', datacenter='FSN1-DC5',
                     network_speed='1 Gbit/s', price='30.00', price_vat='35.70',
                     price_hourly='0.048', price_hourly_vat='0.05712',
                     price_setup='0', price_setup_vat='0', orderable_addons=[ipv4]), **changes)


def server(number):
    return dict(server_number=number, server_name='Auction server', dc='FSN1-DC5',
                status='ready', cancelled=False, locked=False,
                server_ip=str(IPv4Address(0xC0000200 + number % 251 + 1)),
                server_ipv6_net=str(IPv6Address(0x20010DB8000000000000000000000000 + number * 2**64)))


def error(status, code, **details):
    return status, dict(error=dict(status=status, code=code, **details))


class Robot:
    def __init__(self, user, password, *, disk_root=None, ssh_port=None):
        self.authorization = 'Basic ' + b64encode(f'{user}:{password}'.encode()).decode()
        self.lock = Lock()
        self.offers = {n: product(n) for n in range(1, 10)}
        self.keys = {'marker': dict(name=MARKER)}
        self.orders = {}
        self.servers = {}
        self.addresses = {}
        self.foreign = set()
        self.requests = []
        self.violations = []
        self.budgets = defaultdict(deque)
        self.delivery = 0
        self.hide_list = 0
        self.hide_read = 0
        self.keyless = False
        self.hide_orders = False
        self.effective_override = None
        self.cancel_order = False
        self.keep_address = False
        self.cancel_delay = 0
        self.future_days = 0
        self.refuse_now = False
        self.login = True
        self.ordering = True
        self.failed_logins = 0
        self.locked_until = 0
        self.next_fault = {}
        self.disk_root, self.ssh_port = disk_root, ssh_port
        self.guests = {}
        self.rescue_faults = deque()
        self.start_faults = deque()
        self.keep_rescue_active = False
        self.manual_resets = set()

    def close_guests(self):
        with self.lock:
            for guest in self.guests.values():
                guest.stop()
                events = guest.folder / 'events'
                if events.exists():
                    for expected in ('unexpected-command', 'unexpected-installer-input'):
                        if expected in events.read_text():
                            self.violations.append(expected)


    def add_foreign(self, number):
        with self.lock:
            self.foreign.add(number)
            self.servers[number] = dict(view=server(number), listed=0, readable=0, gone=None)

    def remove_server(self, number):
        self.servers.pop(number, None)
        if number in self.guests:
            self.guests[number].stop()
        if not self.keep_address:
            self.addresses.pop(number, None)

    def remove_keys(self):
        with self.lock:
            assert all(o['transaction']['status'] != 'in process' for o in self.orders.values())
            self.keys = {'marker': self.keys['marker']}

    def fault(self, method, path, kind):
        with self.lock:
            self.next_fault[method, path] = kind

    def sent(self, method, path):
        with self.lock:
            return [r for r in self.requests if r == (method, path)]

    def advance(self):
        now = monotonic()
        for record in self.orders.values():
            t = record['transaction']
            if t['status'] != 'in process' or record['due'] > now:
                continue
            if record['cancel']:
                t['status'] = 'cancelled'
                continue
            number = t['product']['id'] + 100
            view = server(number)
            if self.disk_root is not None:
                ip = str(IPv4Address(int(IPv4Address(socket.gethostbyname('localhost'))) + number))
                view.update(server_ip=ip, fixture_ssh_port=self.ssh_port)
                self.guests[number] = Guest(self.disk_root / str(number), ip, self.ssh_port, getuser())
            t.update(status='ready', server_number=number, server_ip=view['server_ip'])
            self.servers[number] = dict(view=view, listed=now+self.hide_list,
                                        readable=now+self.hide_read, gone=None)
            self.addresses[number] = view
        for number, item in list(self.servers.items()):
            if item['gone'] is not None and item['gone'] <= now:
                self.remove_server(number)

    def refuse(self, reason):
        self.violations.append(reason)
        return error(500, 'INTERNAL_ERROR')

    def serve(self, method, path, args):
        now = monotonic()
        self.advance()
        if path == '/key' and method == 'GET':
            return 200, [dict(key=k) for k in self.keys.values()]
        if path == '/key' and method == 'POST':
            name, data = args['name'][0], args['data'][0]
            digest = md5(b64decode(data.split()[1]), usedforsecurity=False).hexdigest()
            fingerprint = ':'.join(digest[i:i+2] for i in range(0, 32, 2))
            if fingerprint in self.keys:
                return error(409, 'KEY_ALREADY_EXISTS')
            self.keys[fingerprint] = dict(name=name, fingerprint=fingerprint, type='ED25519', size=256, data=data)
            return 201, dict(key=self.keys[fingerprint])
        if path.startswith('/key/') and method == 'DELETE':
            key = unquote(path.removeprefix('/key/'))
            if key not in self.keys:
                return error(404, 'NOT_FOUND')
            if key == 'marker' or key in self.orders:
                return self.refuse('delete marker or post-acceptance key')
            del self.keys[key]
            return 200, {}
        if path == '/order/currency' and method == 'GET':
            return 200, dict(currency='EUR')
        if path == MARKET and method == 'GET':
            return (200, [dict(product=p) for p in self.offers.values()]) if self.offers else error(404, 'NOT_FOUND')
        if path.startswith(MARKET + '/') and method == 'GET':
            offer = self.offers.get(int(path.rsplit('/', 1)[1]))
            return (200, dict(product=offer)) if offer else error(404, 'NOT_FOUND')
        if path == ORDERS and method == 'GET':
            if self.hide_orders or not self.orders:
                return error(404, 'NOT_FOUND')
            return 200, [dict(transaction=dict(o['transaction'], authorized_key=[])
                              if self.keyless else o['transaction']) for o in self.orders.values()]
        if path == ORDERS and method == 'POST':
            if 'comment' in args or set(args) != {'product_id', 'authorized_key[]', 'addon[]', 'test'}:
                return self.refuse('unexpected auction fields')
            (key,) = args['authorized_key[]']
            if key in self.orders:
                return self.refuse('second order with the same fingerprint')
            offer = self.offers.get(int(args['product_id'][0]))
            if not offer:
                return error(412, 'PRECONDITION_FAILED')
            if key not in self.keys or args['addon[]'] != ['primary_ipv4']:
                return self.refuse('missing key or IPv4')
            test = args['test'] == ['true']
            transaction = dict(id=f'A-{len(self.orders) + 1}', status='cancelled' if test else 'in process',
                               date=datetime.now(BERLIN).isoformat(), product=offer, server_number=None,
                               authorized_key=[dict(key=self.keys[key])], addons=['primary_ipv4'])
            if not test:
                del self.offers[offer['id']]
                self.orders[key] = dict(transaction=transaction, due=now+self.delivery, cancel=self.cancel_order)
            return 201, dict(transaction=transaction)
        if path == '/ip' and method == 'GET':
            rows = [dict(ip=dict(ip=v['server_ip'], server_number=n, locked=v['locked']))
                    for n, v in self.addresses.items()]
            return (200, rows) if rows else error(404, 'NOT_FOUND')
        if path == '/subnet' and method == 'GET':
            rows = [dict(subnet=dict(ip=v['server_ipv6_net'], mask=64, server_number=n, locked=v['locked']))
                    for n, v in self.addresses.items() if n in self.servers]
            return (200, rows) if rows else error(404, 'NOT_FOUND')
        if path == '/server' and method == 'GET':
            rows = [dict(server=s['view']) for s in self.servers.values() if s['listed'] <= now]
            return (200, rows) if rows else error(404, 'SERVER_NOT_FOUND')
        if path.startswith(('/boot/', '/reset/')):
            _, family, raw, *tail = path.split('/')
            number = int(raw)
            if (method != 'GET' and number in self.foreign) or number not in self.guests:
                return self.refuse('rescue write without a delivered server') if method != 'GET' else error(404, 'NOT_FOUND')
            if number not in self.servers:
                return error(404, 'SERVER_NOT_FOUND')
            guest = self.guests[number]
            ip = self.servers[number]['view']['server_ip']
            record = dict(server_number=number, server_ip=ip, active=guest.active,
                          authorized_key=[dict(key=dict(fingerprint=guest.activation_fingerprint))]
                          if guest.active else [])
            if family == 'reset' and not tail and method == 'POST':
                if args != {'type': ['hw']}:
                    return self.refuse('non-hardware reset')
                if number in self.manual_resets:
                    return error(409, 'RESET_MANUAL_ACTIVE')
                faults = self.rescue_faults if guest.active else self.start_faults
                guest.boot(faults.popleft() if faults else None, self.keep_rescue_active)
                return 200, dict(reset=dict(server_number=number))
            if family == 'boot' and tail == ['rescue', 'last'] and method == 'GET':
                return (200, dict(rescue=dict(record, **guest.last))) if guest.last else error(404, 'NOT_FOUND')
            if family == 'boot' and tail == ['rescue']:
                if method == 'POST':
                    keys = args.get('authorized_key[]', [])
                    if guest.active or set(args) != {'os', 'authorized_key[]'} or args['os'] != ['linux'] or len(keys) != 1:
                        return self.refuse('unsafe rescue activation')
                    key = self.keys.get(keys[0], {})
                    if not key.get('name', '').startswith('rescue-'):
                        return self.refuse('activation reused an order or customer key')
                    guest.activate(key['data'], keys[0])
                    record.update(active=True, password=secrets.token_hex(16))
                elif method == 'DELETE':
                    guest.active = False
                    record.update(active=False)
                return 200, dict(rescue=record)
            return self.refuse('undeclared rescue endpoint')
        if path.startswith('/server/'):

            _, _, raw, *rest = path.split('/')
            number = int(raw)
            if method != 'GET' and number in self.foreign:
                return self.refuse('write to a foreign server')
            item = self.servers.get(number)
            if not item or item['readable'] > now:
                return error(404, 'SERVER_NOT_FOUND')
            view = item['view']
            if not rest and method == 'GET':
                return 200, dict(server=view)
            if rest == ['cancellation']:
                today = datetime.now(BERLIN).date()
                earliest = str(today + timedelta(days=self.future_days))
                if method == 'POST':
                    assert args['reserve_location'] == ['false']
                    if view['cancelled']:
                        return error(409, 'CONFLICT')
                    if self.refuse_now and args['cancellation_date'] == ['now']:
                        return error(409, 'CONFLICT')
                    choice = args['cancellation_date'][0]
                    if choice not in ('now', earliest):
                        return self.refuse('invalid cancellation date')
                    view['cancelled'] = True
                    item['effective'] = self.effective_override or earliest
                    if not self.future_days:
                        item['gone'] = now + self.cancel_delay
                return 200, dict(cancellation=dict(server_number=number, cancelled=view['cancelled'],
                                 earliest_cancellation_date=earliest, cancellation_date=item.get('effective'),
                                 reservation_possible=False, reserved=False))
        return self.refuse('undeclared endpoint')


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args):
        pass

    def answer(self):
        robot = self.server.robot
        args = parse_qs(self.rfile.read(int(self.headers.get('Content-Length', 0))).decode(),
                        keep_blank_values=True, strict_parsing=True)
        path = self.path
        method = self.command
        with robot.lock:
            robot.requests.append((method, path))
            now = monotonic()
            order_path = path.startswith('/order/')
            fault = robot.next_fault.pop((method, path), None)
            family = next((stem for stem in ('/server', '/boot', '/reset')
                           if path == stem or path.startswith(stem + '/')), (method, path))
            limit, interval = (20, 86400) if method == 'POST' and path == ORDERS else (
                ({'/server': 200, '/reset': 50}.get(family, 500), 3600))
            calls = robot.budgets[family]
            while calls and calls[0] <= now - interval:
                calls.popleft()
            if now < robot.locked_until or not robot.login or not secrets.compare_digest(
                self.headers.get('Authorization', ''), robot.authorization
            ):
                robot.failed_logins += 1
                if robot.failed_logins == 3:
                    robot.locked_until = now + 600
                status, body = error(401, 'UNAUTHORIZED')
            elif order_path and not robot.ordering:
                status, body = error(401, 'UNAUTHORIZED')
            elif fault == 'throttle' or len(calls) >= limit:
                status, body = error(403, 'RATE_LIMIT_EXCEEDED', max_request=limit,
                                     interval=5 if fault == 'throttle' else interval)
            else:
                calls.append(now)
                if fault == 'sold':
                    robot.offers.pop(int(path.rsplit('/', 1)[1]), None)
                if fault == 'dearer':
                    robot.offers[int(path.rsplit('/', 1)[1])].update(price_hourly='0.052')
                if fault == 'smaller':
                    robot.offers[int(path.rsplit('/', 1)[1])].update(memory_size=16)
                status, body = robot.serve(method, path, args)
            data = json.dumps(body).encode()
        if fault == 'lost':
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True
            return
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Connection', 'close')
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    do_GET = do_POST = do_DELETE = answer


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, robot):
        self.robot = robot
        super().__init__(('localhost', port), Handler)

    def handle_error(self, _request, _address):
        with self.robot.lock:
            self.robot.violations.append('stand-in handler failed')


def descriptor(url, credential, **changes):
    return dict(dict(kind='hetzner_robot', allow_orders=True, base_url=url,
                     credential_name=credential, project_marker=MARKER,
                     currency='EUR', price_basis='net', max_servers=5, max_month_cents=20000,
                     max_offer_month_cents=5000, min_memory_gb=16, max_offers=10,
                     image='ubuntu-24.04', delivery_alarm_seconds=5400, margin_bps=1000,
                     rescue_seconds=900, first_start_seconds=900, installation_seconds=3600,
                     min_ready_seconds=3600, fixture_ssh_user=getuser(),
                     meter_seconds=1, call_seconds=3, read_seconds=3, visibility_seconds=1,
                     resolution_seconds=1, hold_seconds=1, margin_seconds=1,
                     negative_seconds=3, max_rate_outage_seconds=600), **changes)


class RobotLab:
    name = 'robot'
    vm = None

    def __init__(self, folder, port, ssh_port, rates_port):
        self.folder, self.port = folder, port
        self.rates_port = rates_port
        self.password = secrets.token_hex(32)
        self.robot = Robot(self.name, self.password, disk_root=folder / 'servers', ssh_port=ssh_port)
        self.server = self.thread = self.exchange = None

    def start(self):
        from exchange import Exchange
        from threading import Thread

        (self.folder / 'servers').mkdir(parents=True, mode=0o700)
        (self.folder / 'control/rates').mkdir(parents=True)
        (self.folder / 'control/rates/venues').write_text(f'http://{HOST}:{self.rates_port}')
        (self.folder / 'machine.log').touch()
        self.exchange = Exchange(self.rates_port)
        self.server = Server(self.port, self.robot)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def account(self):
        return descriptor(f'http://{HOST}:{self.port}', self.name)

    def credential(self):
        return f'{self.name}\n{self.password}\n'

    def ready(self):
        assert self.thread.is_alive()

    def engine(self):
        return dict(PROVISIOND_TEST_CONTROL=str(self.folder / 'control'))

    def rates(self):
        from hetzner import Hetzner
        rates = Hetzner.rates(self)
        rates['currencies']['EUR'] = rates['currencies'].pop('USD')
        rates['currencies']['EUR']['minor_scale'] = 2
        return rates

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(3)
        self.robot.close_guests()
        if self.exchange is not None:
            self.exchange.stop()
        assert not self.robot.violations, self.robot.violations
