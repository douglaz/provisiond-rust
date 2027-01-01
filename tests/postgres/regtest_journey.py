"""SEC-48, LDG-20, LDG-46 to LDG-57: customer deposits through a real Lightning network and chain, in regtest.

Real binaries, PostgreSQL, bitcoind and LND nodes (tools/regtest/network.py). Every case ends with `agree`: what
the operator's node and the watch-only wallet hold accounts for every credit, and every credit for one payment."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection, HTTPResponse
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import ssl
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).parents[2]/'tools/regtest'))
from harness import ROOT, Harness, eventually
from network import LIGHTNING_METHODS, SERVICE_METHODS, NodeError, private, running
from runner import invocation, port_request, worker_slot
from w6 import deletion, operator
from workflow import PARAMETERS, Workflow, http, secrets_unprinted

DEPTH = PARAMETERS['confirmation_depth']
# CNF-127: one case pays less than this floor on the chain.
SETTINGS = dict(PARAMETERS, onchain_floor_sats=25_000)


class NodeWorkflow(Workflow):
    """The service with the regtest nodes in the place of the simulated rail."""
    def __init__(self, h, network, parameters=SETTINGS, default_build=False):
        self.network = network
        self.service = network.folder/'service'
        super().__init__(h, operator=True, parameters=parameters, default_build=default_build)

    def api_env(self):
        env = super().api_env()
        del env['PROVISIOND_RAIL_SIMULATOR']
        return dict(env, PROVISIOND_RAIL_NODES=str(self.service/'rail-nodes.json'),
                    CREDENTIALS_DIRECTORY=str(self.service/'credentials'))

    def deposit(self, tenant, key, sats=50_000):
        made = self.request('POST', '/v1/deposits', dict(amount_sats=sats), tenant, 'regtest-'+key)
        invoice = self.network.customer.cli('decodepayreq', made['lightning']['invoice'])
        # LDG-46, WIR-14: a payable invoice for the amount, which ends exactly when the deposit does.
        assert (int(invoice['num_satoshis']), invoice['description']) == (sats, 'provisiond deposit'), invoice
        ends = int(invoice['timestamp'])+int(invoice['expiry'])
        assert time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ends)) == made['expires_at'], (invoice, made)
        assert made['onchain']['address'].startswith('bcrt1p') and made['onchain']['floor_sats'] == 25_000, made
        return made

    def view(self, tenant, deposit):
        return self.request('GET', '/v1/deposits/'+deposit['id'], tenant=tenant)

    def credits(self, tenant, deposit):
        return sorted((c['rail'], c['amount_sats']) for c in self.view(tenant, deposit)['credits'])

    def credited(self, tenant, deposit, *expected):
        eventually(lambda: self.credits(tenant, deposit) == sorted(expected), 30)

    def hash(self, deposit):
        return self.h.sql(f"SELECT payment_hash FROM provisiond.deposits WHERE id='{deposit['id']}'")

    def polled(self):
        """The service has read the chain again, twice, so that one read began after this call."""
        log = self.network.folder/'bitcoind/regtest/debug.log'
        reads = lambda: log.read_text().count('method=listsinceblock user=watch')
        before = reads()
        eventually(lambda: reads() >= before+2)

    def kill_api(self):
        self.api.kill()
        self.api.wait()
        self.reserve_api_ports()

    @contextmanager
    def held(self):
        """No payment is credited, whatever the nodes know."""
        hold = self.control/'hold-funding'
        seen = len(self.events('api', 'funding_held'))
        hold.touch()
        try:
            eventually(lambda: len(self.events('api', 'funding_held')) > seen)
            yield
        finally:
            hold.unlink()


@contextmanager
def payments_locked(w):
    """The database can take no payment, while everything else goes on."""
    holder = Popen(['psql', '-qXAt', '-h', '127.0.0.1', '-p', str(w.h.ports[0]), '-U', 'administrator', '-d', 'postgres'],
                   env=w.h.env, stdin=PIPE, stdout=PIPE, stderr=DEVNULL, text=True)
    try:
        holder.stdin.write("BEGIN; LOCK TABLE provisiond.payments IN SHARE MODE; SELECT 'locked';\n")
        holder.stdin.flush()
        assert holder.stdout.readline().strip() == 'locked'
        yield
    finally:
        holder.stdin.close()
        holder.wait(10)


def agree(w):
    """The nodes' own records against the ledger, payment by payment and in total."""
    net = w.network

    def records():
        paid = {i['r_hash']: (i['payment_request'], int(i['amt_paid_sat']))
                for i in net.operator.cli('listinvoices', '--max_invoices=10000')['invoices'] if i['state'] == 'SETTLED' and not i['is_amp']}
        for o in net.bitcoin('listunspent', DEPTH, wallet='deposits'):
            paid[f"{o['txid']}:{o['vout']}"] = (o['address'], round(o['amount']*1e8))
        ledger = {ref: (to, sats) for ref, to, sats in json.loads(w.h.sql("""
            SELECT COALESCE(jsonb_agg(jsonb_build_array(p.payment_ref,
              CASE p.rail WHEN 'lightning' THEN d.invoice ELSE d.address END, l.amount_sats)),'[]')
            FROM provisiond.payments p JOIN provisiond.deposits d ON d.id=p.deposit_id
            JOIN provisiond.ledger_entries l ON l.id=p.ledger_entry_id AND l.amount_sats=p.amount_sats"""))}
        balance = net.operator.cli('channelbalance')
        held = int(balance['local_balance']['msat'])+int(balance['unsettled_remote_balance']['msat'])
        # What the operator itself paid to a provider, with its routing fees.
        spent = sum(int(p['value_msat'])+int(p['fee_msat']) for p in net.operator.cli('listpayments')['payments'])
        return paid, ledger, held+spent-w.opening

    def equal():
        paid, ledger, gained = records()
        return paid == ledger and gained == 1000*sum(sats for to, sats in paid.values() if to.startswith('lnbcrt'))
    try:
        eventually(equal, 30)
    except AssertionError as error:
        raise AssertionError(('the nodes and the ledger differ', records())) from error
    topups = int(w.h.sql("SELECT COALESCE(sum(amount_sats),0) FROM provisiond.ledger_entries WHERE kind='topup'"))
    paid, _, _ = records()
    assert topups == sum(sats for _, sats in paid.values())
    w.h.event('nodes_and_ledger_agree', payments=len(paid), sats=topups)


def not_paid(reason, pay, *arguments):
    try:
        pay(*arguments)
    except NodeError as error:
        assert reason in str(error), error
        return
    raise AssertionError('a payment that must fail succeeded')


def payments(w, net):
    """LDG-46/47/52/55, CNF-117/120/121/127/128: either rail or both, below, at and above the amount."""
    t = w.enrol()
    first = w.deposit(t, 'first')
    net.pay_invoice(first['lightning']['invoice'])
    w.credited(t, first, ('lightning', 50_000))
    assert w.request('GET', '/v1/enrol/'+t['handle']) == {'status': 'active'}
    # A second payment of the same invoice is refused by the payer's node or by the operator's.
    not_paid('', net.pay_invoice, first['lightning']['invoice'])
    # The payer may send more than the invoice asks for: what arrived is credited.
    more = w.deposit(t, 'more')
    net.pay_amount(more['lightning']['invoice'], 60_000)
    w.credited(t, more, ('lightning', 60_000))
    # LDG-49/50: no two deposits share a destination, and a repeated request is the same deposit.
    chain = {sats: w.deposit(t, f'chain-{sats}') for sats in (20_000, 50_000, 70_000)}
    both, other = w.deposit(t, 'both'), w.deposit(w.enrol(), 'both')
    assert w.deposit(t, 'both') == both
    made = [first, more, *chain.values(), both, other]
    assert len({d['lightning']['invoice'] for d in made}) == len({d['onchain']['address'] for d in made}) == len(made)
    assert w.h.sql('SELECT count(*)=count(DISTINCT payment_hash) FROM provisiond.deposits') == 't'
    for sats, deposit in [*chain.items(), (30_000, both)]:
        net.send(deposit['onchain']['address'], sats)
    # The customer's own node pays on-chain as well: this address is paid twice.
    net.pay_address(both['onchain']['address'], 40_000)
    net.pay_invoice(both['lightning']['invoice'])
    net.mine(DEPTH)
    for sats, deposit in chain.items():
        w.credited(t, deposit, ('onchain', sats))
    w.credited(t, both, ('lightning', 50_000), ('onchain', 30_000), ('onchain', 40_000))
    assert w.request('GET', '/v1/balance', tenant=t)['balance_sats'] == 50_000+60_000+140_000+120_000


def depth(w, net):
    """LDG-47/48, CNF-118: nothing below the depth, nothing from a block that is replaced, once afterwards."""
    t = w.enrol()
    d, bumped = w.deposit(t, 'depth'), w.deposit(t, 'bumped')
    txid = net.send(d['onchain']['address'], 45_000)
    first = net.send(bumped['onchain']['address'], 46_000, replaceable=True, fee_rate=2)
    w.polled()
    assert not w.credits(t, d), 'an unconfirmed payment was credited'
    lower = net.bitcoin('bumpfee', first, dict(outputs=[{bumped['onchain']['address']: '0.00040000'}]), wallet='miner')['txid']
    (block,) = net.mine()
    w.polled()
    assert not w.credits(t, d) and not w.credits(t, bumped), 'a payment below the depth was credited'
    # The block is replaced by a longer branch without the payments.
    net.bitcoin('invalidateblock', block)
    address = net.miner_address()
    for _ in range(DEPTH+1):
        net.bitcoin('generateblock', address, [], wallet='miner')
    eventually(lambda: all(node.synced(net.height()) for node in net.nodes), 60)
    w.polled()
    assert net.bitcoin('gettransaction', txid, wallet='miner')['confirmations'] == 0
    assert not w.credits(t, d) and not w.credits(t, bumped), 'a payment of a replaced block was credited'
    net.mine()
    w.polled()
    assert not w.credits(t, d), 'a payment below the depth was credited'
    net.mine(DEPTH-1)
    w.credited(t, d, ('onchain', 45_000))
    w.credited(t, bumped, ('onchain', 40_000))
    assert w.h.sql(f"SELECT payment_ref LIKE '{lower}:%' FROM provisiond.payments WHERE deposit_id='{bumped['id']}'") == 't'


def expiry(w, net):
    """WIR-14, LDG-51/57, CNF-122/130: the node refuses an expired invoice. One read covers every address of the
    wallet, so a late payment on the chain is credited once, and changes neither the expiry nor the watch."""
    t = w.enrol()
    w.restart_api(dict(SETTINGS, deposit_seconds=8))
    try:
        d = w.deposit(t, 'expiry')
        eventually(lambda: w.view(t, d)['expired'])
        invoice = net.customer.cli('decodepayreq', d['lightning']['invoice'])
        eventually(lambda: net.operator.cli('lookupinvoice', invoice['payment_hash'])['state'] == 'CANCELED')
        # The payer's node refuses first. Past its check, the operator's node is the one that refuses.
        not_paid('invoice expired', net.pay_invoice, d['lightning']['invoice'])
        not_paid('INCORRECT_PAYMENT_DETAILS', net.pay_amount, d['lightning']['invoice'], 50_000)
        net.send(d['onchain']['address'], 48_000)
        net.mine(DEPTH)
        w.credited(t, d, ('onchain', 48_000))
        # Paid before its expiry while the API and the engine are both down, and seen only after it.
        w.stop_engine()
        down = w.deposit(t, 'expiry-down')
        w.stop_api()
        unexpired = f"SELECT expires_at>clock_timestamp() FROM provisiond.deposits WHERE id='{down['id']}'"
        assert w.h.sql(unexpired) == 't'
        net.send(down['onchain']['address'], 49_000)
        eventually(lambda: w.h.sql(unexpired) == 'f')
        net.mine(DEPTH)
        w.launch_api()
        w.credited(t, down, ('onchain', 49_000))
        w.polled()
        for deposit, sats in ((d, 48_000), (down, 49_000)):
            view = w.view(t, deposit)
            assert (view['expired'], view['expires_at']) == (True, deposit['expires_at']), view
            assert w.credits(t, deposit) == [('onchain', sats)], view
    finally:
        w.restart_api(SETTINGS)


def restarts(w, net):
    """STO-31, CNF-73, CNF-119: each side is killed at the worst moment, and every payment is credited once."""
    t = w.enrol()
    killed = w.deposit(t, 'api-killed')
    with w.held():
        net.pay_invoice(killed['lightning']['invoice'])
        net.send(killed['onchain']['address'], 47_000)
        net.mine(DEPTH)
        w.kill_api()
        assert w.h.sql(f"SELECT count(*) FROM provisiond.payments WHERE deposit_id='{killed['id']}'") == '0'
    w.launch_api()
    w.credited(t, killed, ('lightning', 50_000), ('onchain', 47_000))
    # Payments while the service is down: first with its stored positions, then with positions that
    # neither node knows, as after a node lost its history.
    for i, lost in enumerate(('', """UPDATE provisiond.rail_cursors SET settle_index=settle_index+50,
            settle_hash=repeat('0',64), block_hash=repeat('0',64)""")):
        d = w.deposit(t, f'api-down-{i}')
        w.stop_api()
        assert int(w.h.sql('SELECT settle_index FROM provisiond.rail_cursors')) > 0
        if lost:
            w.h.sql(lost)
        net.pay_invoice(d['lightning']['invoice'])
        net.send(d['onchain']['address'], 21_000)
        net.mine(DEPTH)
        w.launch_api()
        w.credited(t, d, ('lightning', 50_000), ('onchain', 21_000))
    for replaced in ('settlement_history_replaced', 'chain_history_replaced'):
        assert w.events('api', replaced), replaced
    # A settlement whose credit fails is tried again each second, also when new invoices follow it.
    d = w.deposit(t, 'credit-fails')
    failed = lambda: len(w.events('api', 'rail_credit_retry_pending'))
    with payments_locked(w):
        before = failed()
        net.pay_invoice(d['lightning']['invoice'])
        eventually(lambda: failed() > before)
        w.deposit(t, 'follows')
        time.sleep(1)
        assert not w.credits(t, d)
    eventually(lambda: w.credits(t, d) == [('lightning', 50_000)], 8)
    # The node does not tell of one settlement, but of the one after it: both are credited.
    untold, told = w.deposit(t, 'untold'), w.deposit(t, 'told')
    lose = w.control/('lose-'+w.hash(untold))
    lose.touch()
    net.pay_invoice(untold['lightning']['invoice'])
    eventually(lambda: not lose.exists())
    net.pay_invoice(told['lightning']['invoice'])
    w.credited(t, told, ('lightning', 50_000))
    w.credited(t, untold, ('lightning', 50_000))
    # The operator's own AMP invoice settles with an index that LND shows for no invoice.
    own = net.operator.cli('addinvoice', '--amt=5000', '--amp')
    net.customer.cli('payinvoice', '--force', '--json', '--amp', own['payment_request'])
    w.opening += 5_000_000
    d = w.deposit(t, 'after-amp')
    net.pay_invoice(d['lightning']['invoice'])
    w.credited(t, d, ('lightning', 50_000))
    assert w.events('api', 'settlement_index_unused')
    # The operator's node takes the payment's lock and dies before it answers.
    d = w.deposit(t, 'node-killed')
    hash = w.hash(d)
    with ThreadPoolExecutor(1) as pool:
        net.operator.process.send_signal(signal.SIGSTOP)
        paying = pool.submit(net.pay_invoice, d['lightning']['invoice'], 90)
        eventually(lambda: any(h['hash_lock'] == hash for c in net.router.cli('listchannels')['channels']
                               for h in c['pending_htlcs']))
        net.operator.process.kill()
        net.operator.process.wait()
        assert not paying.done() and not w.credits(t, d)
        net.operator.start()
        net.operator.ready()
        paying.result()
    w.credited(t, d, ('lightning', 50_000))
    net.usable()


def unreachable(w, net):
    """STO-32, SEC-48: without a node no deposit is made and nothing hangs; reads and a deletion go on."""
    t = w.enrol()
    d = w.deposit(t, 'before')
    net.pay_invoice(d['lightning']['invoice'])
    w.credited(t, d, ('lightning', 50_000))
    t['account'] = w.request('GET', '/v1/providers', tenant=t)['providers'][0]['account']
    w.start_engine()
    w.converged(t['account'])
    create = w.request('POST', '/v1/machines', w.create_body(t), t, 'regtest-machine', status=202)['id']
    w.wait_status(create, 'succeeded')
    machine = w.request('GET', '/v1/operations/'+create, tenant=t)['machine_id']

    def refused(key):
        started = time.monotonic()
        code, value, _ = http(w.h.ports[4], 'POST', '/v1/deposits', dict(amount_sats=50_000), t['spending_token'], key)
        assert (code, value['error']['kind'], value['error']['retryable'], value['error']['details']) == \
            (502, 'network', True, {}), (code, value)
        # CNF-121: the answer names neither rail, and the key stays free for the same request.
        assert not any(rail in json.dumps(value).lower() for rail in ('chain', 'bitcoin', 'lightning', 'lnd')), value
        assert w.h.sql(f"SELECT count(*) FROM provisiond.idempotency_records WHERE key='{key}'") == '0'
        assert time.monotonic()-started < 4
        assert w.request('GET', '/v1/balance', tenant=t)['balance_sats'] <= 50_000
        assert w.h.sql(f"SELECT count(*) FROM provisiond.deposits WHERE tenant_id='{t['tenant_id']}'") == '1'

    # A node that does not answer, and one that is gone.
    bitcoind = net.children['bitcoind']
    for process in (bitcoind, net.operator.process):
        process.send_signal(signal.SIGSTOP)
        try:
            refused('regtest-stopped')
        finally:
            process.send_signal(signal.SIGCONT)
    net.operator.stop()
    refused('regtest-stopped')
    w.wait_status(deletion(w, t, machine, 'regtest-delete'), 'succeeded')
    w.stop_engine()
    net.operator.start()
    net.operator.ready()
    net.usable()
    # The refused request itself is repeated, and gives one deposit.
    again = eventually(lambda: (r := http(w.h.ports[4], 'POST', '/v1/deposits', dict(amount_sats=50_000),
                                          t['spending_token'], 'regtest-stopped'))[0] == 200 and r[1])
    assert w.request('POST', '/v1/deposits', dict(amount_sats=50_000), t, 'regtest-stopped') == again
    assert w.h.sql(f"SELECT count(*) FROM provisiond.deposits WHERE tenant_id='{t['tenant_id']}'") == '2'
    net.pay_invoice(again['lightning']['invoice'])
    w.credited(t, again, ('lightning', 50_000))


def in_flight(w, net, held, nodes):
    """LDG-53: at face value, money on its way in is not held yet, and money on its way out still is."""
    w.restart_api(dict(SETTINGS, spend_limit=10**12, channel_balance_treatment='face_value'))
    eventually(lambda: held() == nodes())
    before, channel = held(), nodes()[0]
    for payer, payee in ((net.customer, net.operator), (net.operator, net.customer)):
        hash = hashlib.sha256(os.urandom(32)).hexdigest()
        invoice = payee.cli('addholdinvoice', hash, '--amt=30000')['payment_request']
        with ThreadPoolExecutor(1) as pool:
            paying = pool.submit(not_paid, '', payer.cli, 'payinvoice', '--force', '--json', '--timeout=60s', invoice)
            try:
                eventually(lambda: payee.cli('lookupinvoice', hash)['state'] == 'ACCEPTED')
                assert (nodes()[0] < channel) == (payer is net.operator), 'the payment is not in flight'
                now = w.h.sql('SELECT clock_timestamp()')
                eventually(lambda: w.h.sql(f"SELECT read_at>'{now}' FROM provisiond.holdings_observation") == 't')
                assert held() == before, (payer.name, held(), before)
            finally:
                payee.cli('cancelinvoice', hash)
            paying.result()
        eventually(lambda: nodes()[0] == channel)


def halt(w, net):
    """LDG-20/40/53, CNF-311: the engine's own halt, from the real holdings, cancels at the node."""
    t = w.enrol()
    seed = w.deposit(t, 'before-halt')
    net.pay_invoice(seed['lightning']['invoice'])
    w.credited(t, seed, ('lightning', 50_000))
    lost, raced, unpaid = (w.deposit(t, key) for key in ('lost', 'raced', 'unpaid'))
    # The node lost this invoice. It is the oldest, and must not keep the others from their cancellation.
    w.h.sql(f"UPDATE provisiond.deposits SET payment_hash=repeat('1',64) WHERE id='{lost['id']}'")
    held = lambda: tuple(map(int, w.h.sql(
        'SELECT channel_sats,onchain_sats FROM provisiond.holdings_observation WHERE singleton').split('|')))
    nodes = lambda: (int(net.operator.cli('channelbalance')['local_balance']['sat']),
                     int(net.operator.cli('walletbalance')['confirmed_balance'])
                     + round(net.bitcoin('getbalance', '*', DEPTH, wallet='deposits')*1e8))
    in_flight(w, net, held, nodes)
    w.restart_api(dict(SETTINGS, spend_limit=10**12, channel_balance_treatment='exclude_encumbered'))
    eventually(lambda: held() == nodes())
    # A provider bill that all of it cannot cover.
    bill = dict(kind='invoice', currency='USD', amount_minor=sum(held()), provider_ref='regtest', billing_period='2026-10',
                occurred_at='2026-11-01T00:00:00Z', voids_row_id=None, operator_ref='regtest')
    halted = lambda: w.h.sql('SELECT solvency_halt FROM provisiond.funding_health WHERE singleton') == 't'
    w.start_engine()
    eventually(lambda: any(e['event'] == 'resolution_sweep_complete' for e in w.events('engine')))
    assert not halted()
    with w.held():
        operator(w, '/v1/provider-accounts/sim-a/actions/record-billing', bill, 'regtest-bill')
        eventually(halted)
        net.pay_invoice(raced['lightning']['invoice'])
        # LND's reply to one cancellation is lost: its record tells the result at once.
        (w.control/('lose-'+w.hash(unpaid))).touch()
        # A new process cancels before it subscribes, so the cancellation is what finds the payment.
        w.kill_api()
        w.launch_api()
        assert not w.credits(t, raced)
    # The payment that won the race is credited; the other invoice is cancelled at the node.
    w.credited(t, raced, ('lightning', 50_000))
    eventually(lambda: w.view(t, unpaid)['lightning']['cancelled'])
    assert not (w.control/('lose-'+w.hash(unpaid))).exists()
    failed = [e for e in w.events('api', 'invoice_cancellation_pending') if 'error_contexts' in e]
    assert not failed, failed
    assert not w.view(t, raced)['lightning']['cancelled'] and not w.view(t, lost)['lightning']['cancelled']
    before = net.customer.cli('channelbalance')['local_balance']
    not_paid('INCORRECT_PAYMENT_DETAILS', net.pay_invoice, unpaid['lightning']['invoice'], 10)
    eventually(lambda: net.customer.cli('channelbalance')['local_balance'] == before)
    refused = w.request('POST', '/v1/deposits', dict(amount_sats=50_000), t, 'regtest-halted', status=503)
    assert refused['error']['details']['gate'] == 'solvency', refused
    w.stop_engine()


def permissions(w, net):
    """SEC-48, CNF-254: the node refuses the service's credential each thing it may not do."""
    trusted = ssl.create_default_context(cadata=(net.operator.folder/'tls.cert').read_text())
    trusted.check_hostname = False
    receive = (w.service/'credentials/rail-lnd').read_text()
    owner = (net.operator.folder/'data/chain/bitcoin/regtest/admin.macaroon').read_bytes().hex()

    def call(macaroon, method, path):
        body = b'{}' if method == 'POST' else None
        request = Request(f'https://127.0.0.1:{net.operator.rest}{path}', body, {'Grpc-Metadata-macaroon': macaroon}, method=method)
        try:
            with urlopen(request, context=trusted, timeout=10) as reply:
                return reply.read().decode()
        except HTTPError as error:
            return error.read().decode()

    point = net.operator.cli('listchannels')['channels'][0]['channel_point'].replace(':', '/')
    forbidden = dict(pay_or_keysend=('POST', '/v2/router/send'), pay_by_route=('POST', '/v2/router/route/send'),
                     send_on_chain=('POST', '/v1/transactions'), send_to_many=('POST', '/v1/transactions/many'),
                     open_channel=('POST', '/v1/channels'), close_channel=('DELETE', '/v1/channels/'+point),
                     sign=('POST', '/v1/signmessage'), sign_output=('POST', '/v2/signer/signraw'),
                     sign_psbt=('POST', '/v2/wallet/psbt/sign'), restore_backup=('POST', '/v1/channels/backup/restore'),
                     add_peer=('POST', '/v1/peers'), change_fees=('POST', '/v1/chanpolicy'),
                     new_address=('GET', '/v1/newaddress'), make_credential=('POST', '/v1/macaroon'),
                     read_identity=('GET', '/v1/getinfo'), stop=('POST', '/v1/stop'))
    for name, (method, path) in forbidden.items():
        answer = call(receive, method, path)
        assert 'permission denied' in answer, (name, answer)
        # The same request reaches the operation with the owner's credential, so the scope refused it.
        if name not in ('stop', 'close_channel'):
            assert 'permission denied' not in call(owner, method, path), name
        w.h.event('forbidden_call_refused', operation=name)
    # bitcoind: the login reads only, and its wallet has no key to give.
    for method, *arguments in (('sendtoaddress', net.miner_address(), 0.001), ('walletcreatefundedpsbt', [], []),
                               ('getnewaddress',), ('importdescriptors', []), ('stop',), ('generatetoaddress', 1, 'x')):
        try:
            net.bitcoin(method, *arguments, wallet='deposits', login='watch')
            raise AssertionError(method)
        except NodeError as error:
            assert 'HTTP 403' in str(error), error
    assert net.bitcoin('getwalletinfo', wallet='deposits')['private_keys_enabled'] is False

    # OVR-10b: each configuration that is not exactly this one stops the service before it listens.
    settings = json.loads((w.service/'rail-nodes.json').read_text())
    other = net.router.folder/'tls.cert'
    net.bitcoin('createwallet', 'hot')
    hot = next(d['desc'] for d in net.bitcoin('listdescriptors', wallet='hot')['descriptors']
               if d['desc'].startswith('tr(') and not d['internal'])
    unlisted = net.operator.cli('bakemacaroon', *('uri:'+m for m in SERVICE_METHODS if not m.endswith('/ListInvoices')))
    wrong = {'another network': (dict(settings, network='bitcoin'), {}, 'another network than regtest'),
             'another certificate': (dict(settings, lnd_certificate=other.read_text()), {}, 'the Lightning node'),
             'a wallet with keys': (dict(settings, wallet='hot'), {}, 'can hold private keys'),
             'a descriptor nobody watches': (dict(settings, descriptor=hot), {}, 'does not watch the deposit address'),
             'an unknown setting': (dict(settings, allow_mainnet=True), {}, 'exactly the settings'),
             'both rails': (settings, dict(PROVISIOND_RAIL_SIMULATOR='127.0.0.1:9'), 'name one rail'),
             'a broad credential': (settings, dict(PROVISIOND_RAIL_LND=owner), 'permits more than SEC-48'),
             'a credential that cannot list': (settings, dict(PROVISIOND_RAIL_LND=unlisted), 'refused its invoices'),
             'no node': (dict(settings, bitcoind_url='http://127.0.0.1:9'), {}, 'bitcoind')}
    private = [receive, owner, unlisted, *(password for _, password in net.logins.values()), settings['descriptor'], hot]
    w.stop_api()
    invoices = lambda: len(net.operator.cli('listinvoices', '--max_invoices=10000')['invoices'])
    before = invoices()
    try:
        for name, (value, extra, message) in wrong.items():
            path = w.h.root/'wrong-nodes.json'
            path.write_text(json.dumps(value))
            env = dict(w.api_env(), PROVISIOND_RAIL_NODES=str(path), **extra)
            if 'PROVISIOND_RAIL_LND' in extra:
                folder = w.h.root/'wrong-credentials'
                folder.mkdir(exist_ok=True)
                (folder/'rail-bitcoind').write_bytes((w.service/'credentials/rail-bitcoind').read_bytes())
                env['CREDENTIALS_DIRECTORY'] = str(folder)
            process = w.start('api', env)
            try:
                assert process.wait(15) != 0, name
            except TimeoutExpired as error:
                process.kill()
                process.wait()
                raise AssertionError('the service started with '+name) from error
            printed = process.error.read_text()
            assert message in printed and 'api_listening' not in process.log.read_text(), (name, printed)
            w.reserve_api_ports()
            assert invoices() == before, 'the service wrote to the Lightning node with '+name
            w.h.event('configuration_refused', case=name)
    finally:
        w.launch_api()
    # SEC-3/52: neither credential, nor the descriptor, is in any output of the service.
    secrets_unprinted(w, private)



class LightningWorkflow(NodeWorkflow):
    def __init__(self, h, network):
        self.configuration = network.folder/'service'/'rail-lightning.json'
        self.settings = dict(json.loads(self.configuration.read_text()),
                             invoice_expiry_seconds=30, holdings_cap_sats=1_000_000)
        self.configuration.write_text(json.dumps(self.settings))
        super().__init__(h, network, dict(SETTINGS, channel_balance_treatment='exclude_encumbered'))

    def api_env(self):
        env = super().api_env()
        del env['PROVISIOND_RAIL_NODES']
        self.h.release_port(self.h.ports[9])
        # One customer fills the watched deposits below, past the default for an active one.
        return dict(env, PROVISIOND_RAIL_LIGHTNING=str(self.configuration), PROVISIOND_ENROLMENT='invitation',
                    PROVISIOND_ACTIVE_DEPOSIT_LIMIT='10',
                    PROVISIOND_STATUS_LISTEN=f'127.0.0.1:{self.h.ports[9]}', PROVISIOND_STATUS_ENGINE='127.0.0.1:1',
                    PROVISIOND_STATUS_DUMP=str(self.control/'dump.json'),
                    PROVISIOND_STATUS_TEST_ALARM=str(self.control/'test-alarm'),
                    PROVISIOND_TRUSTED_PROXIES='none', PROVISIOND_API_WRITE_REQUESTS='4', PROVISIOND_API_CONNECTIONS='4')

    def status(self):
        conn = HTTPConnection('localhost', self.h.ports[9], timeout=8)
        try:
            conn.request('GET', '/status')
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    def deposit(self, tenant, key, sats=1_000):
        made = self.request('POST', '/v1/deposits', dict(amount_sats=sats), tenant, 'regtest-'+key)
        assert made['onchain'] is None
        assert [d['code'] for d in made['disclosures']] == [
            'test_only', 'below_activation_minimum', 'orphan_recovery_is_operator_only']
        return made

    def invite(self):
        code, invite, _ = http(self.h.ports[7], 'POST', '/v1/invitations', {}, self.operator_tokens[0])
        assert code == 200
        self.private.append(invite['invitation_code'])
        return invite

    def signup_body(self, invite=None):
        body = dict(admission_token=self.request('POST', '/v1/enrol/token', {})['admission_token'])
        self.private.append(body['admission_token'])
        if invite is not None:
            body['invitation_code'] = invite
        return body

    def signup(self, invite):
        tenant = self.request('POST', '/v1/enrol', self.signup_body(invite))
        self.private.extend([tenant['spending_token'], tenant['recovery_credential']])
        return tenant


def lightning_permissions(w, net):
    w.stop_api()
    settings_path = w.h.root/'wrong-lightning.json'
    creds = w.h.root/'wrong-lightning'
    creds.mkdir()
    lnd_file = creds/'rail-lnd'
    cases = [(m.rsplit('/', 1)[1], tuple(x for x in LIGHTNING_METHODS if x != m), {}) for m in LIGHTNING_METHODS]
    for method in ('/lnrpc.Lightning/SendCoins', '/routerrpc.Router/SendPaymentV2', '/lnrpc.Lightning/ListInvoices',
                   '/invoicesrpc.Invoices/CancelInvoice', '/lnrpc.Lightning/NewAddress'):
        cases.append((method.rsplit('/', 1)[1], (*LIGHTNING_METHODS, method), {}))
    cases += [
        ('tls_server_name', LIGHTNING_METHODS, dict(tls_server_name='wrong.invalid')),
        ('pinned certificate', LIGHTNING_METHODS, dict(certificate_file=str(net.router.folder/'tls.cert'))),
        ('public key', LIGHTNING_METHODS, dict(node_key=net.router.cli('getinfo')['identity_pubkey'])),
        ('admission_capacity', LIGHTNING_METHODS, dict(network='bitcoin')),
        ('network differs', LIGHTNING_METHODS, dict(network='bitcoin')),
    ]
    # D-219: with real money the start compares the room for used tokens before it asks the node.
    roomy = w.h.root/'roomy-parameters.json'
    roomy.write_text(json.dumps(dict(json.loads(w.parameters.read_text()), admission_capacity=16_384)))
    for reason, methods, settings in cases:
        macaroon = net.operator.cli('bakemacaroon', *('uri:'+m for m in methods))
        w.private.append(macaroon)
        private(lnd_file, macaroon)
        settings_path.write_text(json.dumps(dict(w.settings, **settings)))
        process = w.start('api', dict(w.api_env(), PROVISIOND_RAIL_LIGHTNING=str(settings_path),
                                     CREDENTIALS_DIRECTORY=str(creds),
                                     **(dict(PROVISIOND_LOCAL_PARAMETERS=str(roomy)) if reason == 'network differs' else {})))
        assert process.wait(timeout=8) == 1, reason
        assert 'api_listening' not in process.log.read_text() and reason in process.error.read_text(), reason
        w.reserve_api_ports()
    w.launch_api()


def lightning_entrance(w):
    customer, operator_port = w.h.ports[4], w.h.ports[7]
    # Slow heads occupy the customer slots. The private operator listener still answers.
    held = []
    try:
        for _ in range(4):
            conn = socket.create_connection(('localhost', customer), timeout=2)
            held.append(conn)
            conn.sendall(b'GET /v1/balance HTTP/1.1\r\n')
        with socket.create_connection(('localhost', customer), timeout=.2) as conn:
            conn.sendall(b'GET /v1/balance HTTP/1.1\r\n\r\n')
            assert http(operator_port, 'GET', '/v1/invitations', token=w.operator_tokens[0])[0] == 200
            try:
                conn.recv(1)
            except TimeoutError:
                pass
            else:
                raise AssertionError('the listener accepted beyond its connection limit')
    finally:
        for conn in held:
            conn.close()
    # An unrecognized token and an unarrived large body must not reach PostgreSQL.
    before = sum('WHERE credential_digest=$1' in e.get('query','') for e in w.h.events)
    with socket.create_connection(('localhost', customer), timeout=1) as conn:
        conn.sendall(b'POST /v1/machines HTTP/1.1\r\nAuthorization: Bearer malformed\r\n'
                     b'Content-Length: 2000000\r\n\r\n')
        response = HTTPResponse(conn)
        response.begin()
        assert response.status == 401
        response.close()
    assert sum('WHERE credential_digest=$1' in e.get('query','') for e in w.h.events) == before

    # D-195: only the last entry counts, and only from the trusted peer: whatever a caller wrote before it
    # chooses nothing. Two callers inside the same IPv6 /64 share its single held admission slot.
    w.stop_api()
    previous = w.parameters.read_bytes()
    parameters = dict(json.loads(previous), admission_delay_ms=1500, source_concurrency=1)
    w.parameters.write_text(json.dumps(parameters))
    proxy = socket.gethostbyname('localhost')
    w.api = w.start('api', dict(w.api_env(), PROVISIOND_TRUSTED_PROXIES=f'{proxy}/32'))
    eventually(lambda:'api_listening' in w.api.log.read_text())
    first = ipaddress.IPv6Address((0x20010DB8 << 96) + 1)
    neighbor = first + 1
    other = first + (1 << 64)
    request = lambda addr, forged='192.0.2.1': http(customer, 'POST', '/v1/enrol/token', {},
                                                    headers={'X-Forwarded-For':f'{forged}, {addr}'})
    assert http(customer, 'POST', '/v1/enrol/token', {})[0] == 400
    seen = len(w.events('api','token_request_held'))
    with ThreadPoolExecutor(2) as workers:
        pending = workers.submit(request, first)
        eventually(lambda:len(w.events('api','token_request_held'))>seen)
        assert request(neighbor)[0] == request(neighbor, '192.0.2.2')[0] == request(first, other)[0] == 429
        assert workers.submit(request, other).result()[0] == pending.result()[0] == 200
    # A caller beside the proxy, inside the trusted range, is charged as itself and not as what it wrote.
    seen = len(w.events('api','token_request_held'))
    with ThreadPoolExecutor(1) as workers:
        pending = workers.submit(request, proxy)
        eventually(lambda:len(w.events('api','token_request_held'))>seen)
        assert request(proxy, '192.0.2.2')[0] == 429
        assert pending.result()[0] == 200
    w.stop_api()
    w.parameters.write_bytes(previous)
    w.launch_api()


def forgotten_invoice(w, net, t):
    """D-194: an invoice that the node forgot frees its slot by itself, and only after unbroken answers."""
    limit = w.control/'forgotten-seconds'
    limit.write_text('12')
    lost = w.deposit(t, 'forgotten')
    hash_ = w.hash(lost)
    kinds = lambda: {a['kind'] for a in w.status()['alarms']}
    final = lambda: w.h.sql(f"SELECT lightning_final FROM provisiond.deposits WHERE id='{lost['id']}'") == 't'
    net.operator.cli('cancelinvoice', hash_)
    net.operator.cli('deletecanceledinvoice', hash_)
    eventually(lambda: 'lightning_invoice_not_found' in kinds())
    eventually(lambda: w.view(t, lost)['expired'], 40)
    net.operator.stop()
    eventually(lambda: 'lightning_rail_unreachable' in kinds())
    time.sleep(13)
    assert not final(), 'a node that is away released the slot'
    net.operator.start()
    net.operator.ready()
    eventually(lambda: 'lightning_rail_unreachable' not in kinds())
    eventually(final, 40)
    # The line comes after the commit that `final` reads.
    (line,) = eventually(lambda: [l for l in w.api.error.read_text().splitlines() if '"lightning_invoice_released"' in l])
    assert json.loads(line)['details'] == dict(deposit=lost['id'])
    # The page keeps the alarm until a person ends it, also while the engine keeps its own.
    assert 'lightning_invoice_released' in kinds() and 'lightning_invoice_not_found' not in kinds()
    assert w.status()['healthy'] is False
    w.h.sql(f"DELETE FROM provisiond.alarm_episodes WHERE name='lightning_invoice_released' AND subject='{lost['id']}'")
    assert 'lightning_invoice_released' not in kinds()
    limit.unlink()


def lightning(w, net):
    """A lookup-only rail and the invitation lifecycle against LND, PostgreSQL and the customer API."""
    lightning_permissions(w, net)
    lightning_entrance(w)
    assert net.operator.rest is None
    assert w.h.sql('SELECT held_sats FROM provisiond.current_holdings') == '1000000'
    original = w.invite()
    invitation = original['invitation_code']
    refused = lambda candidate: http(w.h.ports[4], 'POST', '/v1/enrol', w.signup_body(candidate))
    for candidate, reason in ((None, 'invitation_required'), ('wrong', 'invitation_not_valid')):
        status, body, _ = refused(candidate)
        assert status == 400 and body['error']['details']['reason'] == reason
    assert w.h.sql('SELECT count(*) FROM provisiond.tenants') == '0'

    # WIR-12: close before either credential can be delivered, after the enrolment committed.
    body = w.signup_body(invitation)
    hold = w.control/'hold-http-response'
    hold.touch()
    conn = HTTPConnection('localhost', w.h.ports[4], timeout=5)
    try:
        conn.request('POST', '/v1/enrol', json.dumps(body))
        eventually(lambda: w.events('api', 'http_response_held'))
    finally:
        conn.close()
        hold.unlink()
    assert w.h.sql('SELECT count(*) FROM provisiond.tenants') == '1'
    t, other = w.signup(invitation), w.signup(invitation)

    # The same key consumes one invoice even while multiple writes contend.
    list_count = lambda: len(net.operator.cli('listinvoices', '--max_invoices=100')['invoices'])
    before = list_count()
    attempt = lambda: http(w.h.ports[4], 'POST', '/v1/deposits', dict(amount_sats=1_000),
                           t['spending_token'], 'regtest-first')
    with ThreadPoolExecutor(4) as workers:
        replies = list(workers.map(lambda _: attempt(), range(8)))
    first = w.deposit(t, 'first')
    assert any(status == 200 for status, _, _ in replies) and list_count() == before+1
    assert all(status in (200, 429, 503) and (status != 200 or body == first) for status, body, _ in replies)
    second = w.deposit(t, 'second')
    over = w.deposit(other, 'over')
    limited = w.request('POST', '/v1/deposits', dict(amount_sats=1_000), t, 'regtest-third', status=429)
    assert limited['error']['details']['reason'] == 'open_deposit_limit'
    assert first['lightning']['invoice'] != second['lightning']['invoice']
    not_paid('', lambda invoice, sats: net.pay_amount(invoice, sats, seconds=3), first['lightning']['invoice'], 900)
    assert not w.credits(t, first)
    net.pay_amount(over['lightning']['invoice'], 1_100)
    w.credited(other, over, ('lightning', 1_100))
    status, body, _ = refused(invitation)
    assert status == 400 and body['error']['details']['reason'] == 'invitation_not_valid'
    net.pay_invoice(first['lightning']['invoice'])
    not_paid('', net.pay_invoice, first['lightning']['invoice'])
    not_paid('FAILURE_REASON_INCORRECT_PAYMENT_DETAILS',
             lambda invoice: net.router.cli('payinvoice', '--force', '--json', '--timeout=3s', invoice),
             first['lightning']['invoice'])
    w.credited(t, first, ('lightning', 1_000))
    assert all(w.request('GET', '/v1/enrol/'+tenant['handle'])['status'] == 'active' for tenant in (t, other))

    withdrawn = w.invite()
    waiting = w.signup(withdrawn['invitation_code'])
    status, _, _ = http(w.h.ports[7], 'POST', f"/v1/invitations/{withdrawn['id']}/actions/withdraw", {},
                        w.operator_tokens[0])
    assert status == 200
    status, body, _ = refused(withdrawn['invitation_code'])
    assert status == 400 and body['error']['details']['reason'] == 'invitation_not_valid'
    status, page, _ = http(w.h.ports[7], 'GET', '/v1/invitations', token=w.operator_tokens[0])
    assert status == 200 and len(page['invitations']) == 2
    assert all('invitation_code' not in row and 'code_digest' not in row for row in page['invitations'])

    during_outage = w.deposit(waiting, 'during-outage')
    w.stop_api()
    net.pay_invoice(during_outage['lightning']['invoice'])
    net.operator.stop()
    w.launch_api()
    assert 'lightning_rail_unreachable' in w.api.error.read_text()
    assert w.view(t, first)['credited_sats'] == 1_000
    unavailable = w.request('POST', '/v1/deposits', dict(amount_sats=1_000), t, 'regtest-disconnected', status=502)
    assert unavailable['error']['kind'] == 'network'
    net.operator.start()
    net.operator.ready()
    w.credited(waiting, during_outage, ('lightning', 1_000))

    # The last-second payment must really settle before expiry at the node.
    late = w.deposit(t, 'late')
    for attempt in range(3):
        last = w.deposit(t, f'last-{attempt}')
        invoice = net.customer.cli('decodepayreq', last['lightning']['invoice'])
        end = int(invoice['timestamp']) + int(invoice['expiry'])
        assert time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(end)) == last['expires_at']
        time.sleep(max(0, end-time.time()-0.95))
        try:
            net.pay_invoice(last['lightning']['invoice'], seconds=3)
        except NodeError as error:
            if not any(reason in str(error) for reason in (
                'invoice expired', 'FAILURE_REASON_TIMEOUT', 'FAILURE_REASON_INCORRECT_PAYMENT_DETAILS'
            )):
                raise
        actual = net.operator.cli('lookupinvoice', w.hash(last))
        settled = int(actual['settle_date'])
        if settled:
            w.credited(t, last, ('lightning', 1_000))
        if settled == end-1:
            break
    else:
        raise AssertionError('last-second settlement did not occur in three attempts')
    eventually(lambda: w.view(t, late)['expired'])
    not_paid('invoice expired', net.pay_invoice, late['lightning']['invoice'])
    eventually(lambda: w.h.sql(f"SELECT lightning_final FROM provisiond.deposits WHERE id='{late['id']}'") == 't')
    not_paid('FAILURE_REASON_INCORRECT_PAYMENT_DETAILS',
             lambda invoice: net.pay_amount(invoice, 1_000, seconds=3), late['lightning']['invoice'])
    assert not w.credits(t, late) and not w.credits(t, second)

    forgotten_invoice(w, net, t)

    # Unfunded signups can fill half the global watch slots. A funded customer can still mint.
    w.stop_api()
    w.settings['invoice_expiry_seconds'] = 120
    w.configuration.write_text(json.dumps(w.settings))
    w.launch_api()
    for n in range(8):
        # D-212: three pending signups are all that one invitation admits.
        if n % 3 == 0:
            shared_code = w.invite()['invitation_code']
        pending = w.signup(shared_code)
        w.deposit(pending, f'pending-{n}-a')
        w.deposit(pending, f'pending-{n}-b')
    excess = w.signup(shared_code)
    full = w.request('POST', '/v1/deposits', dict(amount_sats=1_000), excess,
                     'regtest-allotment', status=503)
    assert full['error']['kind'] == 'overloaded'
    status, body, _ = refused(shared_code)
    assert status == 400 and body['error']['details']['reason'] == 'invitation_not_valid'
    halted = w.deposit(t, 'halted')
    # D-212: customers without a machine leave the last eight slots to those who have one to lose.
    watched = lambda: int(w.h.sql('SELECT count(*) FROM provisiond.deposits WHERE lightning_only AND NOT lightning_final'))
    while watched() < 24:
        w.deposit(other, f'fill-{watched()}')
    mint = lambda key, status: w.request('POST', '/v1/deposits', dict(amount_sats=1_000), other, 'regtest-'+key, status=status)
    assert mint('reserved', 503)['error']['kind'] == 'overloaded'
    machine = str(uuid4())
    w.h.sql(f"""INSERT INTO provisiond.machines(id,tenant_id,provider_account,external_id,offer_id,kind,state,billing_unit_seconds)
        VALUES('{machine}','{other['tenant_id']}','sim-a','D-212','test-small','virtual','running',3600)""")
    mint('with-a-machine', 200)
    w.h.sql(f"DELETE FROM provisiond.machines WHERE id='{machine}'")
    w.start_engine()
    bill = dict(kind='invoice', currency='USD', amount_minor=2_000_000, provider_ref='regtest',
                billing_period='2026-11', occurred_at='2026-11-01T00:00:00Z', voids_row_id=None, operator_ref='regtest')
    operator(w, '/v1/provider-accounts/sim-a/actions/record-billing', bill, 'regtest-lightning-bill')
    eventually(lambda: w.view(t, halted)['gate'] == 'solvency')
    assert not w.view(t, halted)['lightning']['cancelled']
    refused_mint = w.request('POST', '/v1/deposits', dict(amount_sats=1_000), t, 'regtest-halt-denied', status=503)
    assert refused_mint['error']['details']['gate'] == 'solvency'
    net.pay_invoice(halted['lightning']['invoice'])
    w.credited(t, halted, ('lightning', 1_000))
    secrets_unprinted(w, w.private)

CASES = dict(payments=payments, depth=depth, expiry=expiry, restarts=restarts, unreachable=unreachable,
             permissions=permissions, halt=halt, lightning=lightning)


def run(args):
    """One network, one database and one service for all cases, in this order; the halt is last and stays."""
    selected = [args.case.removeprefix('regtest_')] if args.case else [name for name in CASES if name != 'lightning']
    shared = selected == ['lightning']
    status = 'fail'
    with invocation(ROOT, args.jobs, journey_variant='hooks') as owned, worker_slot():
        port = port_request(owned, 'allocate')['base']
        assert port, 'the network needs a second ten-port block'
        h = Harness('regtest', args.seed)
        try:
            with running(h.root/'network', port, lightning_only=shared) as network:
                network.bitcoin('logging', ['rpc'])
                w = LightningWorkflow(h, network) if shared else NodeWorkflow(h, network)
                try:
                    h.versions.update(bitcoind=network.bitcoin('getnetworkinfo')['subversion'],
                                      lnd=network.operator.cli('getinfo')['version'].split()[0])
                    w.opening = int(network.operator.cli('channelbalance')['local_balance']['msat'])
                    for name in selected:
                        w.case = 'regtest_'+name
                        started = time.monotonic()
                        CASES[name](w, network)
                        agree(w)
                        h.results.append(dict(test=w.case, result='pass'))
                        print(f'{w.case}: pass, {time.monotonic()-started:.0f} s', flush=True)
                    status = 'pass'
                finally:
                    w.close()
        except BaseException as error:
            import traceback
            status = 'fail'
            h.event('failure', type=type(error).__name__, message=str(error))
            h.results.append(dict(test=args.case or 'regtest', result='fail', reason=str(error)))
            traceback.print_exc()
        finally:
            if not h.cleanup():
                status = 'fail'
            manifest = json.dumps(h.manifest(status), indent=2)+'\n'
            (h.root/'manifest.json').write_text(manifest)
            if args.evidence:
                args.evidence.write_text(manifest)
            port_request(owned, 'release', base=port)
    print(json.dumps(dict(result=status, raw_evidence=str(h.root), scenarios=h.results)), flush=True)
    return 0 if status == 'pass' else 1
