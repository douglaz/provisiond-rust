"""PRV-51, OPS-12, LDG-39/75: whole purchases from the real LNVPS software, paid over real Lightning, in regtest.

The release binaries, PostgreSQL, the nodes of tools/regtest/network.py and the virtual machine of
tools/regtest/provider.py. Every case ends with `four_records`: the ledger, the operator's node, the provider's
own database and the hypervisor's list of machines agree, and the solvency check has read the real balances."""
from collections import Counter
import json
import re
from subprocess import PIPE, STDOUT, Popen, run as command
import sys
import time

from harness import ROOT, Harness, eventually
from regtest_journey import SETTINGS, NodeWorkflow, agree
from network import running
import payer
from provider import FOLDER as SOFTWARE, Provider
from runner import invocation, port_request, worker_slot
from w6 import deletion, operator
from workflow import http

ACCOUNT, PRICE = 'lnvps', 10_000
PAYER = [sys.executable, payer.__file__]


class PurchaseWorkflow(NodeWorkflow):
    """The service with the real nodes and the real provider."""
    def __init__(self, h, network, provider):
        self.lnvps, self.credentials, self.payer = provider, h.root/'credentials', h.root/'payer'
        self.key = h.root/'customer-key'
        self.unpaid = set()
        super().__init__(h, network, dict(SETTINGS, channel_balance_treatment='exclude_encumbered'), default_build=True)

    def launch_api(self):
        if not self.credentials.exists():
            import secrets
            self.credentials.mkdir(mode=0o700)
            key, password = secrets.token_hex(32), secrets.token_hex(24)
            self.private += [key, password]
            (self.credentials/ACCOUNT).write_text(key)
            self.h.sql(f"""DELETE FROM provisiond.offer_listings; DELETE FROM provisiond.provider_account_status;
                DELETE FROM provisiond.provider_accounts; DELETE FROM provisiond.rates;
                INSERT INTO provisiond.provider_accounts(account,assignable,descriptor)
                VALUES('{ACCOUNT}',true,'{json.dumps(self.lnvps.account())}'); {payer.ROLE.format(password=password)}""")
            payer.prepare(self.payer, self.network, self.h.ports[0], password)
            command(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'customer', '-f', self.key], check=True)
        return super().launch_api()

    def start_engine(self, extra=None):
        return super().start_engine(dict(PROVISIOND_PROVIDER_SIMULATOR='', CREDENTIALS_DIRECTORY=str(self.credentials)))

    def customer(self, key):
        """A new customer with a paid deposit of 50,000 sats."""
        t = self.enrol()
        made = self.deposit(t, key)
        self.network.pay_invoice(made['lightning']['invoice'])
        self.credited(t, made, ('lightning', 50_000))
        return t

    def order(self, t, key):
        """A machine ordered through the API, up to the invoice that waits for the payer."""
        eventually(lambda: self.request('GET', '/v1/providers/'+ACCOUNT+'/offers', tenant=t)['offers'], 30)
        body = dict(provider_account=ACCOUNT, offer='1', hostname=key, region='1', image=None, user_data=None, labels={},
                    ssh_public_keys=[self.key.with_suffix('.pub').read_text().strip()], provider_options={},
                    runway_seconds=3600, max_commitment_sats=15_000, acknowledge_purchase=True)
        operation = self.request('POST', '/v1/machines', body, t, 'purchase-'+key, status=202)['id']
        view = lambda: self.h.sql(f"SELECT invoice FROM provisiond.pay_first_payable WHERE operation_id='{operation}'")
        return operation, json.loads(eventually(view, 30))['decoded']['payment_hash']

    def approve(self, operation, payment_hash):
        """The payer's own program, as a person would run it. Returns whether it refused, and what it says."""
        done = command([*PAYER, '--dir', self.payer, '--approve', operation, payment_hash], stdout=PIPE, stderr=STDOUT, text=True,
                       timeout=180)
        return done.returncode, done.stdout

    def machine(self, t, operation):
        self.wait_status(operation, 'succeeded', 150)
        return self.request('GET', '/v1/machines/'+self.h.sql(
            f"SELECT machine_id FROM provisiond.operations WHERE id='{operation}'"), tenant=t)

    def gone(self, t, machine, key):
        """Deleted through the API, up to the confirmed absence. Returns the deletion's own steps."""
        operation = deletion(self, t, machine['id'], 'purchase-delete-'+key)
        self.wait_status(operation, 'succeeded', 150)
        assert self.request('GET', '/v1/machines/'+machine['id'], tenant=t)['state'] == 'deleted'
        return self.steps(operation)

    def steps(self, operation):
        return json.loads(self.h.sql(f"""SELECT COALESCE(jsonb_object_agg(step,outcome ORDER BY sequence),'{{}}')
            FROM provisiond.pay_first_steps WHERE operation_id='{operation}'"""))

    def balance(self, t):
        return self.request('GET', '/v1/balance', tenant=t)

    def provider_machine(self, operation):
        """The provider's number of the machine that it made for this operation."""
        return self.steps(operation)['order']['vm_id']

    def provider_rows(self):
        """How many accounts, keys, orders, machines, payments and addresses the provider has made."""
        tables = ('users', 'user_ssh_key', 'subscription', 'vm', 'subscription_payment', 'vm_ip_assignment')
        ((*counts,),) = self.lnvps.sql('SELECT '+','.join(f'(SELECT COUNT(*) FROM {t})' for t in tables))
        return dict(zip(tables, map(int, counts)))

    def deletions(self, vm):
        """The provider's own audit of the deletions that its customer asked for."""
        ((count,),) = self.lnvps.sql(f"SELECT COUNT(*) FROM audit_log WHERE action='user.vm.delete' AND target_id={int(vm)}")
        return int(count)

    def resolve(self, operation, **body):
        """What an operator does with an order that needs one: they say what the two records show."""
        operator(self, f'/v1/operations/{operation}/actions/resolve', dict(body, operator_ref='purchase'), 'resolve-'+operation)

    def billing(self):
        code, body, _ = http(self.h.ports[7], 'GET', f'/v1/provider-accounts/{ACCOUNT}/billing', token=self.operator_tokens[0])
        assert code == 200, body
        return body

    def reported(self):
        """The machines at the provider that the last whole account pass found without a row."""
        return self.h.sql("SELECT resource_id FROM provisiond.cleanup_reports WHERE resource_kind='machine'")

    def credit(self):
        """The unused time that the provider keeps for the account, in millisatoshis, from its own database."""
        rows = self.lnvps.sql('SELECT currency,balance,auto_apply FROM account_credit')
        assert all(row[::2] == ['BTC', '0'] for row in rows), rows
        return sum(int(row[1]) for row in rows)


def four_records(w):
    """The ledger, the operator's node, the provider's database and the hypervisor, to the millisatoshi."""
    agree(w)
    net, sent = w.network, {}
    for p in net.operator.cli('listpayments', '--include_incomplete')['payments']:
        assert p['status'] == 'SUCCEEDED', p
        sent[p['payment_hash']] = (int(p['value_msat']), int(p['fee_msat']))
    topups, charges = map(int, w.h.sql("""SELECT COALESCE(sum(amount_sats) FILTER (WHERE kind='topup'),0),
        COALESCE(-sum(amount_sats) FILTER (WHERE kind='first_unit_debit'),0) FROM provisiond.ledger_entries""").split('|'))
    others = w.h.sql("SELECT count(*) FROM provisiond.ledger_entries WHERE kind NOT IN ('topup','first_unit_debit')")
    assert others == '0', 'only deposits and purchases move a customer\'s money here'
    # The provider's own books: each paid order, and that its node was paid it.
    orders = {row[0].lower(): (int(row[1]), row[2]) for row in w.lnvps.sql(
        "SELECT HEX(id),amount,currency FROM subscription_payment WHERE payment_type=0 AND is_paid=1")}
    assert orders == {h: (value, 'BTC') for h, (value, _) in sent.items()}, (orders, sent)
    received = sum(int(i['amt_paid_msat']) for i in net.provider.cli('listinvoices', '--max_invoices=1000')['invoices']
                   if i['state'] == 'SETTLED')
    provider_paid, fees = sum(value for value, _ in sent.values()), sum(fee for _, fee in sent.values())
    # One charge for one machine for one payment, at the price that was paid.
    assert charges == len(sent)*PRICE and received == provider_paid == charges*1000, (charges, received, provider_paid)
    gained = int(net.operator.cli('channelbalance')['local_balance']['msat'])-w.opening
    assert topups*1000-provider_paid == gained+fees, (topups, provider_paid, gained, fees)
    # What runs is what the ledger, the provider and the hypervisor each say is not deleted.
    ledger = set(w.h.sql("SELECT external_id FROM provisiond.machines WHERE state<>'deleted'").split())
    listed = {row[0] for row in w.lnvps.sql("""SELECT v.id FROM vm v JOIN subscription_line_item l ON
        l.id=v.subscription_line_item_id JOIN subscription_payment p ON p.subscription_id=l.subscription_id
        WHERE v.deleted=0 AND p.payment_type=0 AND p.is_paid=1""")}
    assert w.lnvps.machines() == {'VM'+vm: 'running' for vm in ledger} and listed == ledger, (ledger, listed, w.lnvps.machines())
    # LDG-40/75: the solvency check has read the nodes' real balances, and owes the provider nothing.
    holdings = lambda: (int(net.operator.cli('channelbalance')['local_balance']['sat'])
                        + int(net.operator.cli('walletbalance')['confirmed_balance']))
    billing = eventually(lambda: (b := w.billing())['coverage']['held_sats'] == holdings() and b['coverage']['complete'] and b, 30)
    owed = topups-charges
    assert not billing['coverage']['halt_in_force'], billing
    assert billing['coverage']['required_sats'] == owed and billing['rows'] == billing['currencies'] == [], billing
    assert {o['payment_hash'] for o in billing['pay_first_orders'] if o['payment']} == set(sent), billing
    w.h.event('four_records_agree', deposits_sats=topups, paid_to_provider_msat=provider_paid, routing_fees_msat=fees,
              operator_gained_msat=gained, customers_hold_sats=owed, solvency_reads_sats=billing['coverage']['held_sats'],
              running=sorted(ledger), provider_credit_msat=w.credit())


def ssh(w, address, key, program):
    return command(['ssh', '-F', w.lnvps.config, '-i', key, 'debian@'+address, program], capture_output=True, text=True, timeout=60)


def whole(w):
    """PRV-51, LDG-39: from the deposit to the confirmed deletion, with nothing let out on the way."""
    t = w.customer('whole')
    operation, payment_hash = w.order(t, 'whole')
    assert w.balance(t)['available_sats'] < 50_000-PRICE and w.balance(t)['balance_sats'] == 50_000
    # The payer's own checks, each against an invoice that is good otherwise.
    settings = w.payer/'settings.json'
    good = json.loads(settings.read_text())
    for change, reason in ((dict(max_payment_sats=PRICE-1), 'over the limit'), (dict(payee='02'+'0'*64), "not the provider's")):
        settings.write_text(json.dumps(dict(good, **change)))
        code, said = w.approve(operation, payment_hash)
        assert code == 1 and reason in said, said
    settings.write_text(json.dumps(good))
    code, said = w.approve(operation, '0'*64)
    assert code == 1 and 'another payment hash' in said, said
    # An invoice replaced after the approval, and one withdrawn or replaced just before the payment.
    own = payer.Payer(w.payer)
    shown = own.payable()[operation]
    other = dict(shown, encoded_invoice=shown['encoded_invoice'].upper())
    for rows, reason in (([other], 'not the one that was approved'), ([shown, None], 'withdrew or changed'),
                         ([shown, other], 'withdrew or changed')):
        reads = iter(rows)
        own.payable = lambda: {operation: next(reads)}
        try:
            own.pay(operation, payment_hash, shown)
            raise AssertionError('paid: '+reason)
        except payer.Refused as refusal:
            assert reason in str(refusal), refusal
    assert w.network.operator.cli('listpayments', '--include_incomplete')['payments'] == []
    # Two approvals at one moment, and one after them: one payment.
    both = [Popen([*PAYER, '--dir', w.payer, '--approve', operation, payment_hash], stdout=PIPE, text=True) for _ in range(2)]
    said = sorted(p.communicate(timeout=180)[0] for p in both)
    assert [p.returncode for p in both] == [0, 0] and said[0].startswith('paid before') and said[1].startswith('paid now'), said
    assert w.approve(operation, payment_hash)[1].startswith('paid before')
    # A payment belongs to the operation it was approved for, and to none that the record does not name.
    record = w.payer/'payments.jsonl'
    written = record.read_text()
    code, said = w.approve(t['tenant_id'], payment_hash)
    assert code == 1 and 'another operation' in said and record.read_text() == written, said
    record.write_text('')
    code, said = w.approve(operation, payment_hash)
    assert code == 1 and 'the record of approvals does not' in said and record.read_text() == '', said
    record.write_text(written)
    machine = w.machine(t, operation)
    assert machine['state'] == 'cancellation_scheduled' and w.balance(t)['balance_sats'] == 50_000-PRICE, machine
    (address,) = machine['public_ips']
    login = eventually(lambda: (r := ssh(w, address, w.key, 'id -un; ip -4 -o addr show scope global')).returncode == 0 and r, 90)
    assert login.stdout.startswith('debian\n') and address in login.stdout, login.stdout
    # Only the customer's key opens it, and not the one that opens the provider's own machine.
    assert 'Permission denied' in ssh(w, address, w.lnvps.folder/'operator', 'id').stderr
    # Neither the provider nor the machine it sold can call out, to the world or to another port of this host.
    before = w.lnvps.refused()
    for target in ('http://192.0.2.1/', f'http://10.0.2.2:{w.network.ports[0]}/', f'http://10.0.2.100:{w.network.ports[0]}/'):
        assert w.lnvps.ssh(f'curl -sS -m 3 {target} 2>&1 || echo refused').endswith('refused')
        assert ssh(w, address, w.key, f'curl -sS -m 3 {target}').returncode != 0
    after = w.lnvps.refused()
    assert all(b >= a+3 for a, b in zip(before, after)), (before, after)
    w.h.event('calls_out_refused', by_the_provider=after[0], by_its_machines=after[1])
    four_records(w)
    vm = w.provider_machine(operation)
    steps = w.gone(t, machine, 'whole')
    assert steps['delete_gone']['http_status'] == 404 and w.deletions(vm) == 1, steps
    assert ssh(w, address, w.key, 'id').returncode != 0
    assert w.balance(t) == dict(w.balance(t), balance_sats=40_000, available_sats=40_000, committed_sats=0)


def credit(w):
    """PRV-51, LDG-39: the provider keeps unused time as its own credit. It is nobody's money here."""
    t = w.customer('credit')
    before = w.credit()
    for number in (1, 2):
        operation, payment_hash = w.order(t, f'credit-{number}')
        # The second order costs the whole price again, although the provider holds nearly as much credit.
        assert w.approve(operation, payment_hash)[1].startswith(f'paid now: SUCCEEDED, {PRICE} sats')
        machine = w.machine(t, operation)
        held, balance = w.credit(), w.balance(t)
        assert held == before, 'an order used the credit'
        steps = w.gone(t, machine, f'credit-{number}')
        after = w.credit()
        assert PRICE*990 < after-held < PRICE*1000, (held, after)
        assert steps['provider_credit']['balances'] == [dict(balance=after, currency='BTC')] and not steps['provider_credit']['auto_apply']
        # The customer has no more than before the deletion, and nothing shows the credit as money.
        assert w.balance(t)['balance_sats'] == balance['balance_sats'] == 50_000-number*PRICE
        assert str(after) not in json.dumps(w.billing())
        before = after


def crash(w):
    """OPS-12, PRV-51: the engine dies between the payment and the delivery. One machine, payment and charge."""
    t = w.customer('crash')
    operation, payment_hash = w.order(t, 'crash')
    assert w.approve(operation, payment_hash)[0] == 0
    eventually(lambda: 'payment' in w.steps(operation))
    w.engine.kill()
    w.engine.wait()
    assert 'delivery' not in w.steps(operation) and w.balance(t)['balance_sats'] == 50_000
    vm = w.provider_machine(operation)
    eventually(lambda: w.lnvps.machines().get('VM'+vm) == 'running', 60)
    rows = w.provider_rows()
    w.start_engine()
    # The engine buys nothing again: it shows the operator what the provider's record says, and they decide.
    w.wait_status(operation, 'needs_reconciliation')
    assert w.provider_rows() == rows, 'PRV-52: a restart leaves the provider\'s records as they were'
    read = eventually(lambda: (r := w.steps(operation).get('resolution_read', {})).get('machine') and r, 60)
    assert read['recorded_payment_seen'] and w.balance(t)['balance_sats'] == 50_000, read
    # OPS-32: a paid machine without a row is reported, and the solvency check incomplete, until it is resolved.
    eventually(lambda: w.reported() == vm and not w.billing()['coverage']['complete'])
    w.resolve(operation, resolution='observed', external_id=vm)
    machine = w.machine(t, operation)
    assert w.balance(t)['balance_sats'] == 50_000-PRICE
    assert w.approve(operation, payment_hash)[1].startswith('paid before')
    four_records(w)
    w.gone(t, machine, 'crash')


def outage(w):
    """OPS-11, OPS-31, OPS-48: the provider's software is away when the customer deletes. It is deleted once, later."""
    t = w.customer('outage')
    operation, payment_hash = w.order(t, 'outage')
    assert w.approve(operation, payment_hash)[0] == 0
    machine = w.machine(t, operation)
    vm = w.provider_machine(operation)
    w.lnvps.stop_software()
    asked = deletion(w, t, machine['id'], 'purchase-delete-outage')
    # The request got no reply, so nobody knows whether it counted. The engine does not send it again.
    w.wait_status(asked, 'needs_reconciliation', 60)
    w.lnvps.start_software()
    eventually(lambda: w.steps(asked).get('resolution_read', {}).get('status') == 'present', 60)
    assert w.status(asked) == 'needs_reconciliation' and w.lnvps.machines()['VM'+vm] == 'running' and w.deletions(vm) == 0
    # The provider's record shows no deletion. The operator says so, and the customer asks again.
    w.resolve(asked, resolution='not_applied')
    assert w.status(asked) == 'failed' and w.request('GET', '/v1/machines/'+machine['id'], tenant=t)['state'] != 'deleted'
    w.gone(t, machine, 'outage-again')
    assert w.deletions(vm) == 1


def unpaid(w):
    """PRV-51 step 6, OPS-33: nobody pays. It begins before the other cases, and ends after the invoice has expired."""
    t = w.customer('unpaid')
    operation, payment_hash = w.order(t, 'unpaid')
    reserved = w.balance(t)['committed_sats']
    assert reserved >= PRICE
    yield
    # The provider's invoice is good for ten minutes, and it is the provider's own record that ends it.
    eventually(lambda: w.steps(operation).get('resolution_read', {}).get('all_unpaid_expired'), 900)
    w.wait_status(operation, 'needs_reconciliation')
    vm = w.provider_machine(operation)
    w.resolve(operation, resolution='absent')
    assert w.status(operation) == 'failed'
    assert w.balance(t) == dict(w.balance(t), balance_sats=50_000, available_sats=50_000, committed_sats=0)
    code, said = w.approve(operation, payment_hash)
    assert code == 1 and 'no payable invoice' in said, said
    # OPS-32: what the provider still lists is now the operator's to see. It drops an unpaid order after an hour.
    eventually(lambda: w.reported() == vm)
    order = int(w.steps(operation)['order']['subscription_id'])
    w.lnvps.sql(f'UPDATE subscription SET created=created-INTERVAL 1 HOUR WHERE id={order}')
    eventually(lambda: w.reported() == '', 60)
    assert w.lnvps.sql(f'SELECT id FROM vm WHERE id={int(vm)}') == [] and 'VM'+vm not in w.lnvps.machines()


def shorten(h):
    """The engine polls for ten minutes while an invoice runs out. A record of a pass keeps what happened, what
    failed, and how many acknowledged transactions it leaves out: written out, they take 70 MB."""
    left_out = Counter()

    def told(event):
        kind = event.get('event')
        routine = (kind in ('generation_checked', 'commit_possible_dispatch', 'commit_owner_completed')
                   or kind == 'commit_classified' and event['outcome'] == 'acknowledged'
                   or kind == 'protocol_response' and event['tag'] in 'CZ')
        left_out[kind] += routine
        return not routine
    h.events[:] = filter(told, h.events)
    for event in h.events:
        if event['event'] == 'application_trace':
            event['events'] = list(filter(told, event['events']))
    h.event('routine_events_left_out', counts=dict(+left_out))


CASES = dict(whole=whole, credit=credit, crash=crash, outage=outage, unpaid=unpaid)


def run(args):
    """One network, one provider and one service for all cases."""
    selected = [args.case.removeprefix('purchase_')] if args.case else list(CASES)
    status = 'fail'
    with invocation(ROOT, args.jobs, journey_variant='default') as owned, worker_slot():
        port = port_request(owned, 'allocate')['base']
        assert port, 'the network and the provider need a second ten-port block'
        h = Harness('purchase', args.seed)
        provider = None
        try:
            with running(h.root/'network', port, True) as network:
                network.bitcoin('logging', ['rpc'])
                provider = Provider(h.root/'lnvps', network, port+8)
                provider.start()
                provider.ready()
                w = PurchaseWorkflow(h, network, provider)
                try:
                    h.versions.update(bitcoind=network.bitcoin('getnetworkinfo')['subversion'],
                                      lnd=network.operator.cli('getinfo')['version'].split()[0],
                                      lnvps=re.search(r'rev = "([0-9a-f]{40})"', (SOFTWARE/'lnvps.nix').read_text())[1])
                    w.opening = int(network.operator.cli('channelbalance')['local_balance']['msat'])
                    # PRV-52, CNF-376: reading with a new key makes one account at the provider, and nothing else.
                    empty = w.provider_rows()
                    w.start_engine()
                    eventually(lambda: w.events('engine', 'account_pass_complete'), 30)
                    assert w.provider_rows() == dict(empty, users=empty['users']+1), (empty, w.provider_rows())
                    waiting = None
                    if 'unpaid' in selected:
                        w.case = 'purchase_unpaid'
                        waiting = CASES['unpaid'](w)
                        next(waiting)
                    for name in selected:
                        w.case = 'purchase_'+name
                        started = time.monotonic()
                        CASES[name](w) if name != 'unpaid' else next(waiting, None)
                        four_records(w)
                        h.results.append(dict(test=w.case, result='pass'))
                        print(f'{w.case}: pass, {time.monotonic()-started:.0f} s', flush=True)
                    status = 'pass'
                finally:
                    w.close()
        except BaseException as error:
            import traceback
            status = 'fail'
            h.event('failure', type=type(error).__name__, message=str(error))
            h.results.append(dict(test=args.case or 'purchase', result='fail', reason=str(error)))
            traceback.print_exc()
        finally:
            if provider:
                provider.stop()
            if not h.cleanup():
                status = 'fail'
            if status == 'pass':
                shorten(h)
            manifest = json.dumps(h.manifest(status), indent=2)+'\n'
            (h.root/'manifest.json').write_text(manifest)
            if args.evidence:
                args.evidence.write_text(manifest)
            port_request(owned, 'release', base=port)
    print(json.dumps(dict(result=status, raw_evidence=str(h.root), scenarios=h.results)), flush=True)
    return 0 if status == 'pass' else 1
