#!/usr/bin/env python3
"""A real Lightning and Bitcoin network in regtest, on loopback, for local work and the tests.

`start` runs bitcoind and three LND nodes below one folder, and stops them when it ends:

    customer ----- router ----- operator        (each channel can carry payments both ways)

The operator's node is the one the service talks to. `DIR/service/` holds what the service is
given: its settings, a credential that can only receive, and a read-only login to a watch-only
wallet. The key of the on-chain deposits is made in a separate folder, `DIR/cold/`, by a bitcoind
that has no peers and is stopped before the network starts.

`start --provider` adds the node of a provider that the operator pays: router ----- provider.
`DIR/for-provider/` holds what the provider's software is given.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes
import hashlib
import hmac
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time

HOST = '127.0.0.1'
PORTS = 10
# SEC-48: the six permitted operations of the service's credential, one method each and no more
# (looking up and listing are two methods, and so are the two balances).
SERVICE_METHODS = ('/lnrpc.Lightning/AddInvoice', '/lnrpc.Lightning/LookupInvoice', '/lnrpc.Lightning/ListInvoices',
                   '/lnrpc.Lightning/SubscribeInvoices', '/invoicesrpc.Invoices/CancelInvoice',
                   '/lnrpc.Lightning/ChannelBalance', '/lnrpc.Lightning/WalletBalance')
LIGHTNING_METHODS = tuple('/lnrpc.Lightning/'+method for method in
                         ('AddInvoice', 'LookupInvoice', 'GetInfo', 'ChannelBalance'))
# What the provider's software asks its own node: it can receive, and cannot pay.
PROVIDER_METHODS = ('/lnrpc.Lightning/AddInvoice', '/lnrpc.Lightning/SubscribeInvoices', '/invoicesrpc.Invoices/CancelInvoice',
                    '/invoicesrpc.Invoices/LookupInvoiceV2', '/lnrpc.Lightning/GetTransactions',
                    '/lnrpc.Lightning/SubscribeTransactions')
# The address of the provider's node inside the provider's virtual machine.
PROVIDER_ADDRESS = '10.0.2.100'
# What the service asks bitcoind: all of it reads.
WATCH_METHODS = ('getblockchaininfo', 'getwalletinfo', 'getaddressinfo', 'listsinceblock', 'getbalance')
WATCH_RANGE = 9999
CHANNEL_SATS, PUSH_SATS = 10_000_000, 5_000_000


class NodeError(RuntimeError):
    pass


def until(check, seconds, what):
    end = time.monotonic()+seconds
    while True:
        try:
            value = check()
        except (NodeError, OSError, ValueError):
            value = None
        if value:
            return value
        if time.monotonic() >= end:
            raise NodeError(f'{what}: not reached in {seconds} s')
        time.sleep(.1)


def die_with_parent():
    """A node never outlives the process that started it, however that process ends."""
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)


def private(path, text):
    """A file that only this user can read, also while it is written."""
    with open(path, 'w', opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        file.write(text)


class Lnd:
    def __init__(self, network, name, rpc, *, rest=None, p2p=None, address=None):
        self.network, self.name, self.rpc, self.rest, self.p2p, self.address = network, name, rpc, rest, p2p, address
        self.folder = network.folder/name
        self.process = None

    def start(self):
        # The login to bitcoind is in a file, because every local user can read a process's arguments.
        self.folder.mkdir(exist_ok=True)
        user, password = self.network.logins['node']
        private(self.folder/'lnd.conf', f'[Bitcoind]\nbitcoind.rpcuser={user}\nbitcoind.rpcpass={password}\n')
        command = ['lnd', f'--lnddir={self.folder}', '--noseedbackup', '--nobootstrap', f'--alias={self.name}',
                   f'--rpclisten={HOST}:{self.rpc}', '--bitcoin.regtest', '--bitcoin.node=bitcoind',
                   f'--bitcoind.rpchost={HOST}:{self.network.ports[0]}', '--bitcoind.rpcpolling', '--bitcoind.blockpollinginterval=500ms',
                   '--bitcoind.txpollinginterval=500ms', '--bitcoin.defaultchanconfs=1', '--trickledelay=100',
                   '--minbackoff=1s', '--maxbackoff=2s', '--tlsdisableautofill',
                   f'--restlisten={HOST}:{self.rest}' if self.rest else '--norest',
                   f'--listen={HOST}:{self.p2p}' if self.p2p else '--nolisten',
                   *([f'--tlsextraip={self.address}'] if self.address else [])]
        self.process = self.network.launch(self.name, command)

    def stop(self):
        stop_process(self.process)
        self.process = None

    def cli(self, *arguments, timeout=60):
        """One `lncli` call as the node's owner."""
        result = subprocess.run(['lncli', f'--lnddir={self.folder}', f'--rpcserver={HOST}:{self.rpc}',
                                 '--network=regtest', *map(str, arguments)],
                                capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            # A failed payment tells its reason among the payment's own fields.
            reason = [line.strip() for line in result.stdout.splitlines() if 'failure_reason' in line]
            raise NodeError(f'{self.name} {arguments[0]}: {result.stderr.strip()[-400:]} {" ".join(reason)}'.rstrip())
        return json.loads(result.stdout) if result.stdout.lstrip().startswith(('{', '[')) else result.stdout.strip()

    def synced(self, height=None):
        info = self.cli('getinfo')
        return info if info['synced_to_chain'] and (height is None or info['block_height'] >= height) else None

    def ready(self, seconds=60):
        def check():
            if self.process.poll() is not None:
                raise SystemExit(f'{self.name} stopped while it started; see {self.folder}.log')
            return self.synced(self.network.height())
        return until(check, seconds, f'{self.name} starts')


def stop_process(process, seconds=30):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class Network:
    def __init__(self, folder, port, provider=False, *, lightning_only=False):
        self.folder, self.ports = Path(folder).absolute(), list(range(port, port+PORTS))
        self.children = {}
        self.logins = {}
        self.lightning_only = lightning_only
        self.operator = Lnd(self, 'operator', port+1, rest=None if lightning_only else port+2, p2p=port+3)
        self.router = Lnd(self, 'router', port+4, p2p=port+5)
        self.customer = Lnd(self, 'customer', port+6)
        self.nodes = [self.operator, self.router, self.customer]
        self.provider = Lnd(self, 'provider', port+7, address=PROVIDER_ADDRESS) if provider else None
        if provider:
            self.nodes.append(self.provider)

    @classmethod
    def attach(cls, folder):
        """The network that another process started below `folder`."""
        state = json.loads((Path(folder)/'network.json').read_text())
        network = cls(folder, state['port'], state['provider'], lightning_only=state.get('lightning_only', False))
        network.logins = state['logins']
        return network

    def launch(self, name, command):
        with (self.folder/f'{name}.log').open('a') as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       preexec_fn=die_with_parent)
        self.children[name] = process
        return process

    # bitcoind -----------------------------------------------------------------------------------
    def bitcoin(self, method, *params, wallet=None, login='owner', timeout=60):
        user, password = self.logins[login]
        connection = HTTPConnection(HOST, self.ports[0], timeout=timeout)
        try:
            connection.request('POST', f'/wallet/{wallet}' if wallet else '/',
                               json.dumps(dict(jsonrpc='2.0', id=1, method=method, params=list(params))),
                               {'Authorization': 'Basic '+base64.b64encode(f'{user}:{password}'.encode()).decode()})
            reply = connection.getresponse()
            body = reply.read()
        finally:
            connection.close()
        if reply.status != 200:
            raise NodeError(f'bitcoind {method}: HTTP {reply.status}')
        value = json.loads(body)
        if 'error' in value:
            raise NodeError(f'bitcoind {method}: {value["error"]["message"]}')
        return value['result']

    def start_bitcoind(self, folder='bitcoind'):
        data = self.folder/folder
        data.mkdir(exist_ok=True)
        # `unsafesqlitesync`: this network is disposable, and wallets that wait for the disk start slowly.
        lines = ['regtest=1', '[regtest]', 'server=1', 'listen=0', 'discover=0', 'dnsseed=0', 'fixedseeds=0',
                 'txindex=1', 'fallbackfee=0.0001', 'unsafesqlitesync=1', 'rpcwhitelistdefault=0', f'rpcbind={HOST}', f'rpcallowip={HOST}',
                 f'rpcport={self.ports[0]}']
        for user, password in self.logins.values():
            salt = secrets.token_hex(16)
            lines.append(f'rpcauth={user}:{salt}$'+hmac.new(salt.encode(), password.encode(), hashlib.sha256).hexdigest())
        lines.append(f'rpcwhitelist={self.logins["watch"][0]}:'+','.join(WATCH_METHODS))
        (data/'bitcoin.conf').write_text('\n'.join(lines)+'\n')
        self.launch(folder, ['bitcoind', f'-datadir={data}', '-printtoconsole=0'])
        until(lambda: self.bitcoin('getblockchaininfo'), 60, f'{folder} starts')

    def stop_bitcoind(self, folder='bitcoind'):
        stop_process(self.children.pop(folder, None), 60)

    def height(self):
        return self.bitcoin('getblockcount')

    def mine(self, blocks=1):
        """Mine, and wait until each node of this process has the new tip."""
        hashes = self.bitcoin('generatetoaddress', blocks, self.miner_address(), wallet='miner')
        height = self.height()
        for node in self.nodes:
            if node.process is not None and node.process.poll() is None:
                until(lambda: node.synced(height), 60, f'{node.name} follows the chain')
        return hashes

    def miner_address(self):
        return self.bitcoin('getnewaddress', '', 'bech32m', wallet='miner')

    def send(self, address, sats, **options):
        """From the miner's wallet, which stands for any other on-chain payer."""
        return self.bitcoin('send', [{address: f'{sats/1e8:.8f}'}], None, 'unset', None, options, wallet='miner')['txid']

    # Start and stop -----------------------------------------------------------------------------
    def start(self):
        self.folder.mkdir(parents=True, mode=0o700)
        for port in self.ports:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind((HOST, port))
        self.logins = {name: (name, secrets.token_hex(24)) for name in ('owner', 'node', 'watch')}
        descriptor = self.make_cold_key()
        self.start_bitcoind()
        self.bitcoin('createwallet', 'miner')
        self.bitcoin('generatetoaddress', 110, self.miner_address(), wallet='miner')
        # The wallet that watches the deposits: it can hold no private key.
        self.bitcoin('createwallet', 'deposits', True, True)
        imported = self.bitcoin('importdescriptors', [dict(desc=descriptor, timestamp='now', range=[0, WATCH_RANGE])],
                                wallet='deposits')
        assert imported[0]['success'], imported
        for node in self.nodes:
            node.start()
        with ThreadPoolExecutor() as pool:
            list(pool.map(lambda node: node.ready(), self.nodes))
        self.open_channels()
        self.write_service(descriptor)
        if self.provider:
            self.write_credential(self.folder/'for-provider', self.provider, PROVIDER_METHODS)
        private(self.folder/'network.json', json.dumps(dict(pid=os.getpid(), port=self.ports[0], logins=self.logins,
                                                            provider=self.provider is not None, lightning_only=self.lightning_only)))

    def make_cold_key(self):
        """SEC-48: the key that can spend the deposits is made apart, and only its public half leaves."""
        self.start_bitcoind('cold')
        try:
            self.bitcoin('createwallet', 'cold')
            return next(d['desc'] for d in self.bitcoin('listdescriptors', wallet='cold')['descriptors']
                        if d['desc'].startswith('tr(') and not d['internal'])
        finally:
            self.stop_bitcoind('cold')

    def open_channels(self):
        for node in (self.customer, self.router):
            for _ in range(2):
                self.send(node.cli('newaddress', 'p2tr')['address'], 5*CHANNEL_SATS)
        # Kept by the operator's node, so that its own wallet is not empty either.
        self.send(self.operator.cli('newaddress', 'p2tr')['address'], 1_000_000)
        self.mine()
        for node, peer in ((self.customer, self.router), (self.router, self.operator)):
            until(lambda: int(node.cli('walletbalance')['confirmed_balance']) >= CHANNEL_SATS, 30, f'{node.name} is funded')
            key = peer.cli('getinfo')['identity_pubkey']
            node.cli('openchannel', f'--node_key={key}', f'--connect={HOST}:{peer.p2p}', f'--local_amt={CHANNEL_SATS}',
                     f'--push_amt={PUSH_SATS}', '--sat_per_vbyte=2')
        if self.provider:
            # The router pays for this channel, so the provider can receive at once and starts with nothing.
            self.provider.cli('connect', f"{self.router.cli('getinfo')['identity_pubkey']}@{HOST}:{self.router.p2p}")
            self.router.cli('openchannel', f"--node_key={self.provider.cli('getinfo')['identity_pubkey']}",
                            f'--local_amt={CHANNEL_SATS}', '--sat_per_vbyte=2')
        self.mine(6)
        self.usable()

    def usable(self, seconds=60):
        """Every channel carries payments, and those who pay know the whole route."""
        edges = len(self.nodes)-1

        def known(node):
            graph = node.cli('describegraph')
            return (len(graph['edges']) == edges and all(e['node1_policy'] and e['node2_policy'] for e in graph['edges'])
                    and sum(n['last_update'] > 0 for n in graph['nodes']) == edges+1)

        def check():
            if any(c['active'] is False for node in self.nodes for count in [edges if node is self.router else 1]
                   for c in [*node.cli('listchannels')['channels'], *[dict(active=False)]*count][:count]):
                return False
            return known(self.customer) and (self.provider is None or known(self.operator))
        until(check, seconds, 'the channels are usable')

    def write_service(self, descriptor):
        """SEC-3/48: the settings hold no secret; each credential is a file of its own, as systemd delivers it."""
        service = self.folder/'service'
        (service/'credentials').mkdir(parents=True)
        methods = LIGHTNING_METHODS if self.lightning_only else SERVICE_METHODS
        macaroon = self.operator.cli('bakemacaroon', *('uri:'+method for method in methods))
        private(service/'credentials'/'rail-lnd', macaroon)
        if self.lightning_only:
            (service/'rail-lightning.json').write_text(json.dumps(dict(
                network='regtest', address=f'{HOST}:{self.operator.rpc}', tls_server_name='localhost',
                certificate_file=str(self.operator.folder/'tls.cert'),
                node_key=self.operator.cli('getinfo')['identity_pubkey']), indent=2)+'\n')
            return
        private(service/'credentials'/'rail-bitcoind', ':'.join(self.logins['watch']))
        (service/'rail-nodes.json').write_text(json.dumps(dict(
            network='regtest', lnd_url=f'https://{HOST}:{self.operator.rest}',
            lnd_certificate=(self.operator.folder/'tls.cert').read_text(),
            bitcoind_url=f'http://{HOST}:{self.ports[0]}', wallet='deposits', descriptor=descriptor), indent=2)+'\n')

    def write_credential(self, folder, node, methods):
        """A credential for `methods` of one node and no other, with the certificate of that node."""
        folder.mkdir(mode=0o700)
        with open(folder/'lnd-macaroon', 'wb', opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
            file.write(bytes.fromhex(node.cli('bakemacaroon', *('uri:'+method for method in methods))))
        private(folder/'lnd-certificate', (node.folder/'tls.cert').read_text())

    def stop(self):
        """Every process of this network, whatever state `start` left it in."""
        with ThreadPoolExecutor() as pool:
            list(pool.map(lambda node: node.stop(), self.nodes))
        for name in list(self.children):
            stop_process(self.children.pop(name), 60)

    # What the customer does ---------------------------------------------------------------------
    def pay_invoice(self, invoice, seconds=30):
        """From the customer's node. Returns the payment; raises when it did not succeed."""
        return self.customer.cli('payinvoice', '--force', '--json', f'--timeout={seconds}s', invoice, timeout=seconds+30)

    def pay_amount(self, invoice, sats, seconds=30):
        """Pay another amount than the invoice asks for, and pay it also when it has expired."""
        to = self.customer.cli('decodepayreq', invoice)
        return self.customer.cli('sendpayment', '--force', '--json', f'--dest={to["destination"]}', f'--amt={sats}',
                                 f'--payment_hash={to["payment_hash"]}', f'--pay_addr={to["payment_addr"]}',
                                 f'--final_cltv_delta={to["cltv_expiry"]}', f'--timeout={seconds}s', timeout=seconds+30)

    def pay_address(self, address, sats):
        return self.customer.cli('sendcoins', f'--addr={address}', f'--amt={sats}', '--sat_per_vbyte=2', '--force')['txid']


@contextmanager
def running(folder, port, provider=False, *, lightning_only=False):
    """A started network that is stopped and removed at the end, also after a failure."""
    network = Network(folder, port, provider, lightning_only=lightning_only)
    try:
        network.start()
        yield network
    finally:
        network.stop()
        shutil.rmtree(network.folder, ignore_errors=True)


def interrupted(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description='A real Lightning and Bitcoin network in regtest, on loopback')
    parser.add_argument('--dir', type=Path, required=True, help='the network\'s own folder; `start` makes it')
    commands = parser.add_subparsers(dest='command', required=True)
    start = commands.add_parser('start', help='run the network until Ctrl-C or `stop`, then remove it')
    start.add_argument('--port', type=int, default=25480, help=f'the first of {PORTS} free ports (default: 25480)')
    start.add_argument('--provider', action='store_true', help='add the node of a provider that the operator can pay')
    start.add_argument('--lightning-only', action='store_true', help='disable operator LND REST and prepare the shared rail')
    commands.add_parser('stop', help='stop the network that `start` runs, and wait until it is gone')
    commands.add_parser('status', help='show the chain, the channels and the balances')
    pay = commands.add_parser('pay-invoice', help='pay an invoice from the customer\'s node')
    pay.add_argument('invoice')
    onchain = commands.add_parser('pay-address', help='pay an address from the customer\'s node')
    onchain.add_argument('address')
    onchain.add_argument('sats', type=int)
    mine = commands.add_parser('mine', help='mine blocks')
    mine.add_argument('blocks', type=int, nargs='?', default=1)
    args = parser.parse_args()
    if args.command == 'start':
        for name in ('bitcoind', 'lnd', 'lncli'):
            if not shutil.which(name):
                parser.error(f'{name} is not on PATH; run this in the development shell')
        if args.dir.exists():
            parser.error(f'{args.dir} exists already; name a new folder')
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, interrupted)
        started = time.monotonic()
        try:
            with running(args.dir, args.port, args.provider, lightning_only=args.lightning_only) as network:
                print(f'ready in {time.monotonic()-started:.0f} s; service settings in {network.folder}/service', flush=True)
                while all(child.poll() is None for child in network.children.values()):
                    time.sleep(.5)
                print('a node stopped by itself; the network ends', file=sys.stderr)
                return 1
        except KeyboardInterrupt:
            print('stopped', flush=True)
            return 0
    if not (args.dir/'network.json').exists():
        print(f'no network runs in {args.dir}', file=sys.stderr)
        return 1
    network = Network.attach(args.dir)
    if args.command == 'stop':
        os.kill(json.loads((args.dir/'network.json').read_text())['pid'], signal.SIGTERM)
        until(lambda: not args.dir.exists(), 90, 'the network stops')
    elif args.command == 'status':
        chain = network.bitcoin('getblockchaininfo')
        print(f"{chain['chain']}, height {chain['blocks']}")
        for node in network.nodes:
            channels = node.cli('listchannels')['channels']
            print(f"{node.name}: {len(channels)} channels, {sum(c['active'] for c in channels)} active; can send "
                  f"{node.cli('channelbalance')['balance']} sats, on-chain {node.cli('walletbalance')['confirmed_balance']} sats")
        print(f"deposit addresses hold {network.bitcoin('getbalance', '*', 1, wallet='deposits'):.8f} BTC")
    elif args.command == 'pay-invoice':
        paid = network.pay_invoice(args.invoice)
        print(f"paid {paid['value_sat']} sats, fee {paid['fee_sat']} sats")
    elif args.command == 'pay-address':
        print(network.pay_address(args.address, args.sats))
    elif args.command == 'mine':
        network.bitcoin('generatetoaddress', args.blocks, network.miner_address(), wallet='miner')
        print(f'height {network.height()}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
