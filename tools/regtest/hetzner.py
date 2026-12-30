#!/usr/bin/env python3
"""A stand-in for the Hetzner Cloud API on loopback, which sells machines that do not exist.

The shapes, error bodies, actions, pages, labels and rate-limit headers follow the published description
(docs.hetzner.cloud, read 2026-12-29), for the calls that the driver makes. The server types, their prices in
dollars and the number formats are those that the API gave to an account billed in USD on 2026-12-30. What is sold out at
the start is the state of one moment of that day: the real stock changes within hours.
A project billed in EUR has the same numbers here, with a tax of 19% in the gross price. Other identifiers are invented.
`GET /inspect` shows what it holds, and `POST /control` changes it: see `Cloud.control`. Neither needs the
token, and neither exists at the real provider."""
import argparse
import base64
import binascii
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

HOST = '127.0.0.1'
TB = 2**40  # what the provider calls a terabyte of traffic
LOCATIONS = dict(
    fsn1=dict(id=1, description='Falkenstein DC Park 1', country='DE', city='Falkenstein', network_zone='eu-central'),
    nbg1=dict(id=2, description='Nuremberg DC Park 1', country='DE', city='Nuremberg', network_zone='eu-central'),
    hel1=dict(id=3, description='Helsinki DC Park 1', country='FI', city='Helsinki', network_zone='eu-central'))
# name: (id, cores, GB of memory, GB of disk, architecture, {place: net price of an hour and of a month}, category). The
# API states the IPv4 address apart from them.
EVERYWHERE = lambda *amounts: dict.fromkeys(LOCATIONS, amounts)
TYPES = dict(
    cpx02=(118, 1, 1, 20, 'x86', dict(EVERYWHERE('0.0120', '7.49'), hel1=('0.0096', '5.99')), 'regular_purpose'),
    cpx12=(108, 1, 2, 40, 'x86', dict(EVERYWHERE('0.0216', '13.49'), hel1=('0.0176', '10.99')), 'regular_purpose'),
    cpx22=(109, 2, 4, 80, 'x86', dict(EVERYWHERE('0.0368', '22.99'), hel1=('0.0312', '19.49')), 'regular_purpose'),
    cx23=(114, 2, 4, 40, 'x86', EVERYWHERE('0.0104', '6.49'), 'cost_optimized'),
    cax11=(45, 2, 4, 40, 'arm', EVERYWHERE('0.0112', '6.99'), 'cost_optimized'))
SOLD_OUT = {('cx23', place) for place in LOCATIONS} | {('cax11', 'fsn1'), ('cax11', 'hel1')}
IMAGES = {'debian-13': 'x86 arm', 'ubuntu-24.04': 'x86 arm', 'ubuntu-26.04': 'x86 arm'}
LABEL = re.compile(r'([A-Za-z0-9.-]{1,253}/)?[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?')
HOSTNAME = re.compile(r'(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*')
CREATE = set('name location server_type start_after_create image placement_group ssh_keys volumes networks firewalls '
             'user_data labels automount public_net'.split())


class Refusal(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(code)
        self.status, self.body = status, dict(error=dict(code=code, message=message, details=details or {}))


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def price(net, tax=0):
    """The provider's own number of digits."""
    return dict(net=f'{Decimal(net):.10f}', gross=f'{Decimal(net)*(100+tax)/100:.16f}')


def selected(labels, selector):
    """The published selector language, without its set operators."""
    for term in selector.split(','):
        if match := re.fullmatch(r'([^!=]+)(==|=|!=)([^!=]*)', term):
            key, operator, value = match.groups()
            if key not in labels or (labels[key] == value) != (operator != '!='):
                return False
        elif term.startswith('!'):
            if term[1:] in labels:
                return False
        elif term not in labels:
            return False
    return True


class Cloud:
    """One project. Every method runs under `lock`."""
    def __init__(self, token, boot_seconds=1):
        self.token, self.boot_seconds, self.lock = token, boot_seconds, threading.RLock()
        self.servers, self.keys, self.addresses = {}, {}, {}
        self.next, self.used = 4_000_000_000, 0
        self.requests, self.faults, self.released = [], [], threading.Event()
        self.stock = {(name, place): (name, place) not in SOLD_OUT for name, kind in TYPES.items() for place in kind[5]}
        self.currency = 'USD'
        self.budget, self.refilled = 3600.0, time.monotonic()
        self.prices = {name: dict(kind[5]) for name, kind in TYPES.items()}
        self.refuse_token = self.keep_addresses = self.elsewhere = False
        # The operator's own key that marks the project. It is apart, because no order makes it.
        self.marker = dict(id=self.id(), name='lab-project', fingerprint='00', public_key='', labels={}, created=now())
        self.delete_seconds = 0.2

    def control(self, change):
        """What a test or a developer can do to the project:
        `stock`: {type: available}; `traffic`: {server: bytes sent this month}; `status`: {server: status};
        (`{server: "running"}` is somebody who switches it on in the console);
        `locked`: {server: how many deletions are refused}; `blocked`, `hidden` (in no list),
        `ignores_shutdown` (its system does not react to a shutdown): {server: bool};
        `included_traffic`: {server: bytes}; `prices`: {type: [net of an hour, net of a month]}, in all its places;
        `keep_addresses`: a server's addresses outlive it; `elsewhere`: the token is one of another project, which is empty;
        `currency`: what the account is billed in, USD or EUR; `token`: the one that is accepted from now on;
        `refuse_token`, `delete_seconds`, `boot_seconds`, `budget`;
        `faults`: requests to spoil, each {method, path (its start), kind, times}, where kind is `lose` (do it, then
        close without a reply), `drop` (close without doing it), `hold` (do it, wait for `release`, then close
        without a reply, or answer if `answer` is set), `slow` (wait `seconds` first) or `status` (do nothing and
        answer `status`)."""
        for kind, available in change.pop('stock', {}).items():
            self.stock.update({(kind, place): available for place in TYPES[kind][5]})
        for kind, amounts in change.pop('prices', {}).items():
            self.prices[kind] = dict.fromkeys(TYPES[kind][5], amounts)
        for field in ('traffic', 'status', 'locked', 'blocked', 'hidden', 'ignores_shutdown', 'included_traffic'):
            for server, value in change.pop(field, {}).items():
                self.servers[int(server)][field] = value
        for fault in change.pop('faults', []):
            self.faults.append(dict(dict(times=1), **fault))
        if change.pop('release', False):
            self.released.set()
        for name, value in change.items():
            assert name in ('currency', 'token', 'refuse_token', 'keep_addresses', 'elsewhere', 'delete_seconds', 'boot_seconds', 'budget'), name
            setattr(self, name, value)

    def inspect(self):
        self.settle()
        return dict(servers=[dict(self.server(s), user_data=s['user_data'], ssh_keys=s['ssh_keys']) for s in self.servers.values()],
                    ssh_keys=list(self.keys.values()), primary_ips=list(self.addresses.values()), requests=self.requests)

    def id(self):
        self.next += 1
        return self.next

    def remove(self, server):
        del self.servers[server]
        for address in [a for a in self.addresses.values() if a['assignee_id'] == server]:
            address['assignee_id'] = None
            if not self.keep_addresses:
                del self.addresses[address['id']]

    def settle(self):
        """What the provider finishes by itself: a start, a stop, and a deletion with the addresses."""
        at = time.monotonic()
        for server in list(self.servers.values()):
            if server['status'] == 'initializing' and at >= server['since']+self.boot_seconds:
                server['status'] = 'running'
            if server['switching'] and at >= server['switching'][0]:
                server['status'], server['switching'] = server['switching'][1], None
            if server['deleting'] and at >= server['deleting']+self.delete_seconds:
                self.remove(server['id'])

    def action(self, command, resource):
        return dict(id=self.id(), command=command, status='running', started=now(), finished=None, progress=0,
                    resources=[dict(id=resource, type='server')], error=None)

    def location(self, name):
        return dict(LOCATIONS[name], name=name, latitude=50.47612, longitude=12.370071)

    def server_type(self, name):
        number, cores, memory, disk, architecture, *_, category = TYPES[name]
        return dict(id=number, name=name, description=name.upper(), cores=cores, memory=memory, disk=disk,
                    prices=[dict(location=place, price_hourly=self.price(hour), price_monthly=self.price(month), included_traffic=20*TB,
                                 price_per_tb_traffic=self.price('1.20')) for place, (hour, month) in self.prices[name].items()],
                    storage_type='local', cpu_type='shared', category=category, architecture=architecture, deprecation=None,
                    locations=[dict(id=LOCATIONS[place]['id'], name=place, deprecation=None, recommended=False,
                                    available=self.stock[name, place]) for place in TYPES[name][5]])

    def server(self, s):
        net = {}
        for kind in ('ipv4', 'ipv6'):
            address = next((a for a in self.addresses.values() if a['assignee_id'] == s['id'] and a['type'] == kind), None)
            net[kind] = address and dict(id=address['id'], ip=address['ip'], blocked=s['blocked'],
                                         dns_ptr=[] if kind == 'ipv6' else 'static.example.com')
        return dict(id=s['id'], name=s['name'], status='deleting' if s['deleting'] else s['status'], created=s['created'],
                    public_net=dict(net, floating_ips=[], firewalls=[]), private_net=[],
                    server_type=self.server_type(s['server_type']), location=self.location(s['location']),
                    image=dict(id=1, type='system', status='available', name=s['image'], description=s['image']),
                    iso=None, rescue_enabled=False, locked=s['locked'] > 0, backup_window=None,
                    outgoing_traffic=s['traffic'], ingoing_traffic=0, included_traffic=0 if s['status'] == 'initializing' else s['included_traffic'],
                    protection=dict(delete=False, rebuild=False), labels=s['labels'], volumes=[], load_balancers=[],
                    primary_disk_size=TYPES[s['server_type']][3], placement_group=None)

    def labels(self, body):
        labels = body.get('labels') or {}
        for key, value in labels.items():
            if not LABEL.fullmatch(key) or key.startswith('hetzner.cloud/') or value and not (LABEL.fullmatch(value) and '/' not in value):
                raise Refusal(422, 'invalid_input', 'invalid label', dict(fields=[dict(name='labels', messages=['invalid'])]))
        return labels

    def create_server(self, body):
        def invalid(field, message):
            return Refusal(422, 'invalid_input', f'invalid input in field \'{field}\'', dict(fields=[dict(name=field, messages=[message])]))
        if unknown := set(body)-CREATE:
            raise invalid(min(unknown), 'unknown field')
        if not HOSTNAME.fullmatch(str(body.get('name'))):
            raise invalid('name', 'not a valid hostname')
        if any(s['name'] == body['name'] for s in self.servers.values()):
            raise Refusal(409, 'uniqueness_error', 'server name is already used')
        kind, place, image = body.get('server_type'), body.get('location', 'fsn1'), body.get('image')
        if kind not in TYPES or place not in TYPES[kind][5]:
            raise invalid('server_type', 'server type or location not found')
        if TYPES[kind][4] not in IMAGES.get(image, ''):
            raise invalid('image', 'image not found')
        if len((body.get('user_data') or '').encode()) > 32768:
            raise invalid('user_data', 'Length must be between 0 and 32768.')
        for key in body.get('ssh_keys', []):
            if key not in self.keys:
                raise Refusal(404, 'not_found', f'SSH key {key} not found')
        labels = self.labels(body)
        if not self.stock[kind, place]:
            raise Refusal(412, 'resource_unavailable', 'the requested resource is currently unavailable')
        number = self.id()
        self.servers[number] = dict(
            id=number, name=body['name'], server_type=kind, location=place, image=image, labels=labels, created=now(),
            since=time.monotonic(), status='initializing', deleting=None, locked=0, traffic=0, blocked=False,
            hidden=False, ignores_shutdown=False, switching=None, included_traffic=20*TB,
            user_data=body.get('user_data'), ssh_keys=[self.keys[key]['public_key'] for key in body.get('ssh_keys', [])])
        for family in ('ipv4', 'ipv6'):
            if body.get('public_net', {}).get('enable_'+family, True):
                self.used += 1
                ip = f'198.51.100.{self.used % 254+1}' if family == 'ipv4' else f'2001:db8:{self.used:x}::/64'
                address = self.id()
                self.addresses[address] = dict(id=address, name=f'primary_ip-{address}', labels={}, created=now(), blocked=False,
                                               location=self.location(place), ip=ip, dns_ptr=[], protection=dict(delete=False),
                                               type=family, auto_delete=True, assignee_type='server', assignee_id=number)
        return 201, dict(server=self.server(self.servers[number]), action=self.action('create_server', number),
                         next_actions=[self.action('start_server', number)],
                         root_password=None if body.get('ssh_keys') else secrets.token_hex(10))

    def create_key(self, body):
        words = str(body.get('public_key')).split()
        try:
            blob = base64.b64decode(words[1], validate=True)
        except (IndexError, binascii.Error):
            raise Refusal(422, 'invalid_input', 'SSH key format is invalid') from None
        digest = hashlib.md5(blob).hexdigest()
        fingerprint = ':'.join(digest[i:i+2] for i in range(0, 32, 2))
        if any(k['fingerprint'] == fingerprint for k in self.keys.values()):
            raise Refusal(409, 'uniqueness_error', 'SSH key with the same fingerprint already exists')
        if any(k['name'] == body.get('name') for k in self.keys.values()):
            raise Refusal(409, 'uniqueness_error', 'name is already used')
        number = self.id()
        self.keys[number] = dict(id=number, name=body['name'], fingerprint=fingerprint, public_key=body['public_key'],
                                 labels=self.labels(body), created=now())
        return 201, dict(ssh_key=self.keys[number])

    def listing(self, name, items, query):
        if selector := query.get('label_selector'):
            items = [item for item in items if selected(item['labels'], selector)]
        if name_filter := query.get('name'):
            items = [item for item in items if item['name'] == name_filter]
        page, size = int(query.get('page', 1)), min(int(query.get('per_page', 25)), 50)
        last = max(1, -(-len(items)//size))
        return 200, {name: items[(page-1)*size:page*size], 'meta': dict(pagination=dict(
            page=page, per_page=size, previous_page=page-1 or None, next_page=page+1 if page < last else None,
            last_page=last, total_entries=len(items)))}

    def pricing(self):
        address = [dict(location=place, price_hourly=self.price('0.001'), price_monthly=self.price('0.60')) for place in LOCATIONS]
        types = [dict(id=t['id'], name=t['name'], prices=t['prices']) for t in map(self.server_type, TYPES)]
        return 200, dict(pricing=dict(currency=self.currency, vat_rate=f'{self.tax():.6f}',
                                      primary_ips=[dict(type='ipv4', prices=address)], server_types=types))

    def tax(self):
        return 19 if self.currency == 'EUR' else 0

    def price(self, net):
        return price(net, self.tax())

    def images(self):
        return [dict(id=number, type='system', status='available', name=name, description=name, architecture=architecture, deprecated=None)
                for number, (name, architecture) in enumerate(((n, a) for n, kinds in IMAGES.items() for a in kinds.split()), 1)]

    def delete(self, kind, number):
        if kind == 'servers':
            server = self.servers[number]
            if server['locked'] or server['deleting']:
                server['locked'] = max(0, server['locked']-1)
                raise Refusal(423, 'locked', 'server is locked by a running action')
            server['deleting'] = time.monotonic()
            return 200, dict(action=self.action('delete_server', number))
        if kind == 'primary_ips' and self.addresses[number]['assignee_id']:
            raise Refusal(422, 'must_be_unassigned', 'primary IP must be unassigned')
        del getattr(self, dict(ssh_keys='keys', primary_ips='addresses')[kind])[number]
        return 204, None

    def switch(self, number, command):
        """One of the power actions, which end some time after their answer. A shutdown only asks the server's system."""
        server = self.servers[number]
        if server['switching'] or server['deleting']:
            raise Refusal(423, 'locked', 'server is locked by a running action')
        target = 'running' if command == 'poweron' else 'off'
        if server['status'] != target and not (command == 'shutdown' and server['ignores_shutdown']):
            server['switching'] = time.monotonic()+self.boot_seconds, target
            server['status'] = 'starting' if command == 'poweron' else server['status']
        return 201, dict(action=self.action(dict(poweron='start_server', poweroff='stop_server', shutdown='shutdown_server')[command], number))

    def serve(self, method, path, query, body):
        self.settle()
        found = dict(servers=self.servers, ssh_keys=self.keys, primary_ips=self.addresses)
        if self.elsewhere:
            found = dict.fromkeys(found, {})
        kind, _, number = path.removeprefix('/v1/').partition('/')
        match method, kind, number:
            case 'GET', 'server_types', '':
                return self.listing(kind, [self.server_type(name) for name in TYPES], query)
            case 'GET', 'images', '':
                return self.listing(kind, self.images(), query)
            case 'GET', 'pricing', '':
                return self.pricing()
            case 'POST', 'servers', '':
                return self.create_server(body)
            case 'POST', 'ssh_keys', '':
                return self.create_key(body)
            case 'GET', 'servers' | 'ssh_keys' | 'primary_ips', '':
                items = list(found[kind].values())
                if kind == 'servers':
                    items = [self.server(s) for s in items if not s['hidden']]
                elif kind == 'ssh_keys' and not self.elsewhere:
                    items.append(self.marker)
                return self.listing(kind, items, query)
            case 'POST', 'servers', _ if match := re.fullmatch(r'(\d+)/actions/(poweron|poweroff|shutdown)', number):
                if int(match[1]) in found[kind]:
                    return self.switch(int(match[1]), match[2])
            case 'GET' | 'DELETE', 'servers' | 'ssh_keys' | 'primary_ips', _ if number.isdigit():
                number = int(number)
                if number not in found[kind]:
                    raise Refusal(404, 'not_found', f'{kind[:-1]} with ID \'{number}\' not found')
                if method == 'DELETE':
                    return self.delete(kind, number)
                item = found[kind][number]
                return 200, {kind[:-1]: self.server(item) if kind == 'servers' else item}
        raise Refusal(404, 'not_found', 'not found')

    def spend(self):
        """The published limit: 3600 requests in an hour, and one more each second."""
        at = time.monotonic()
        self.budget, self.refilled = min(3600, self.budget+at-self.refilled), at
        if self.budget < 1:
            raise Refusal(429, 'rate_limit_exceeded', 'limit of 3600 requests per hour reached')
        self.budget -= 1


class Handler(BaseHTTPRequestHandler):
    protocol_version, server_version, sys_version = 'HTTP/1.1', 'stand-in', ''

    def log_message(self, *_):
        pass

    def reply(self, status, body):
        cloud = self.server.cloud
        data = b'' if body is None else json.dumps(body).encode()
        self.send_response(status)
        if body is not None:
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
        for name, value in (('Limit', 3600), ('Remaining', int(cloud.budget)), ('Reset', int(time.time()+3600-cloud.budget))):
            self.send_header('RateLimit-'+name, str(value))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def fault(self, method, path):
        for fault in self.server.cloud.faults:
            if fault['times'] > 0 and method == fault['method'] and path.startswith(fault['path']):
                fault['times'] -= 1
                return fault
        return {}

    def answer(self):
        cloud, url = self.server.cloud, urlsplit(self.path)
        raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if url.path in ('/inspect', '/control'):
            with cloud.lock:
                if url.path == '/control':
                    cloud.control(json.loads(raw))
                return self.reply(200, cloud.inspect())
        with cloud.lock:
            fault = self.fault(self.command, url.path)
            if fault.get('kind') == 'hold':
                cloud.released.clear()
        if fault.get('kind') == 'slow':
            time.sleep(fault['seconds'])
        record = dict(at=time.time(), method=self.command, path=self.path, status=None)
        with cloud.lock:
            try:
                cloud.spend()
                if cloud.refuse_token or self.headers.get('Authorization') != 'Bearer '+cloud.token:
                    raise Refusal(401, 'unauthorized', 'unable to authenticate')
                if fault.get('kind') == 'status':
                    raise Refusal(fault['status'], fault.get('code', 'server_error'), 'fault')
                query = {name: values[-1] for name, values in parse_qs(url.query).items()}
                status = body = None
                if fault.get('kind') != 'drop':
                    status, body = cloud.serve(self.command, url.path, query, json.loads(raw or b'{}'))
            except Refusal as refusal:
                status, body = refusal.status, refusal.body
            record['status'] = status
            cloud.requests.append(record)
        if fault.get('kind') == 'hold':
            cloud.released.wait(60)
        if fault.get('kind') in ('lose', 'hold', 'drop') and not fault.get('answer'):
            self.close_connection = True
            return
        self.reply(status, body)

    do_GET = do_POST = do_DELETE = answer


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, cloud):
        self.cloud = cloud
        super().__init__((HOST, port), Handler)

    def handle_error(self, _request, _address):
        """A client that went away is one of the faults."""
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(_request, _address)


class Hetzner:
    """The stand-in as the lab's provider."""
    name = 'hetzner'

    def __init__(self, folder, port, venues):
        self.folder, self.port, self.venues, self.vm, self.exchange = Path(folder).absolute(), port, venues, None, None
        self.token = secrets.token_hex(32)

    def start(self):
        self.folder.mkdir(parents=True, mode=0o700)
        from network import die_with_parent, private
        private(self.folder/'token', self.token)
        with (self.folder/'machine.log').open('w') as log:
            self.vm = subprocess.Popen(
                [sys.executable, '-B', __file__, '--port', str(self.port), '--token-file', str(self.folder/'token'), '--boot-seconds', '5'],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=die_with_parent)

        from exchange import Exchange
        self.exchange = Exchange(self.venues)
        (self.folder/'control/rates').mkdir(parents=True)
        (self.folder/'control/rates/venues').write_text(f'http://{HOST}:{self.venues}')

    def engine(self):
        """The service's build with the test hooks takes the addresses of both stand-ins, and an ordinary one takes none."""
        return dict(PROVISIOND_TEST_CONTROL=str(self.folder/'control'))

    def rates(self):
        return dict(sources=['kraken', 'bitvavo', 'binance'], staleness_seconds=60, deviation_band_bps=200, cadence_seconds=1,
                    usd_per_eur=dict(reference='1.06', band_bps=500, staleness_seconds=300),
                    currencies=dict(USD=dict(window_seconds=900, quorum=3, minor_scale=2, haircut_bps=100)))

    def ready(self):
        from network import until
        until(lambda: 'ready' in (self.folder/'machine.log').read_text(), 30, 'the stand-in answers')

    def account(self):
        return account(f'http://{HOST}:{self.port}', self.name)

    def credential(self):
        return self.token

    def stop(self):
        from network import stop_process
        stop_process(self.vm)
        if self.exchange:
            self.exchange.stop()


def account(base_url, credential_name, **changes):
    """The service's description of an account here. Every bound suits a person at a keyboard, or a test."""
    return dict(dict(
        kind='hetzner_cloud', allow_orders=True, base_url=base_url, credential_name=credential_name, currency='USD',
        project_marker='lab-project', price_basis='net', max_servers=5, max_month_cents=12_000, traffic_unread_seconds=600, offers=[
            dict(id='small', name='2 cores, 4 GB, 80 GB', server_type='cpx22', location='hel1', image='ubuntu-26.04'),
            dict(id='small-cx', name='2 shared cores, 4 GB, 40 GB', server_type='cx23', location='hel1', image='ubuntu-26.04')],
        meter_seconds=1, call_seconds=10, read_seconds=5, visibility_seconds=5, resolution_seconds=5, hold_seconds=1,
        margin_seconds=1, margin_bps=1000, max_rate_outage_seconds=600, negative_seconds=60), **changes)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--token-file', type=Path, required=True, help='holds the one token that is accepted')
    parser.add_argument('--boot-seconds', type=float, default=1)
    args = parser.parse_args()
    server = Server(args.port, Cloud(args.token_file.read_text().strip(), args.boot_seconds))
    print('ready', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
