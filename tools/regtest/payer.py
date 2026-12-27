#!/usr/bin/env python3
"""The operator's payer: the only thing here that can pay a provider. The service has no part in it.

It reads one view of the service's database with a role that can read nothing else, checks each invoice
at the operator's own node, and pays the one that a person approved by its operation and payment hash.
The node keeps one payment for a hash, so to approve the same invoice again pays nothing. `payments.jsonl`
is the operator's record: what was approved, and what the node says was paid. LDG-75: the payment of a
pay-first order is not recorded in the service as a provider's bill, because the service reads it itself."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

from network import HOST, private

# Decode an invoice, pay one, and ask what became of a payment. It reads no balance and makes no invoice.
METHODS = ('/lnrpc.Lightning/DecodePayReq', '/routerrpc.Router/SendPaymentV2', '/routerrpc.Router/TrackPaymentV2')
LIMITS = dict(max_payment_sats=15_000, max_fee_sats=20, min_seconds_left=30)
# The role holds nothing but this view.
ROLE = """CREATE ROLE payer LOGIN PASSWORD '{password}';
ALTER ROLE payer SET default_transaction_read_only = on;
GRANT USAGE ON SCHEMA provisiond TO payer;
GRANT SELECT ON provisiond.pay_first_payable TO payer;"""


class Refused(Exception):
    pass


def prepare(folder, network, port, password):
    """The payer's own folder: its limits, its database login and its credential at the operator's node."""
    folder = Path(folder)
    network.write_credential(folder, network.operator, METHODS)
    private(folder/'pgpass', f'{HOST}:{port}:postgres:payer:{password}\n')
    private(folder/'settings.json', json.dumps(dict(
        LIMITS, database=port, node=network.operator.rpc,
        payee=network.provider.cli('getinfo')['identity_pubkey']), indent=2)+'\n')


class Payer:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.settings = json.loads((self.folder/'settings.json').read_text())

    def payable(self):
        """The invoices that the service has recorded and nobody has paid, by operation."""
        result = subprocess.run(
            ['psql', '-XAtq', '-v', 'ON_ERROR_STOP=1', '-h', HOST, '-p', str(self.settings['database']), '-U', 'payer',
             '-d', 'postgres', '-c', "SELECT jsonb_build_object('operation', operation_id, 'invoice', invoice) "
                                     'FROM provisiond.pay_first_payable ORDER BY operation_id'],
            env=dict(os.environ, PGPASSFILE=str(self.folder/'pgpass')), capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise Refused('the view cannot be read: '+result.stderr.strip()[-300:])
        return {row['operation']: row['invoice'] for row in map(json.loads, result.stdout.splitlines())}

    def node(self, *arguments, timeout=30):
        return subprocess.run(
            ['lncli', f"--rpcserver={HOST}:{self.settings['node']}", '--network=regtest',
             f"--tlscertpath={self.folder/'lnd-certificate'}", f"--macaroonpath={self.folder/'lnd-macaroon'}", *arguments],
            capture_output=True, text=True, timeout=timeout)

    def check(self, invoice, payment_hash):
        """What the node reads in the invoice itself, held against the record and the limits."""
        encoded, recorded = invoice['encoded_invoice'], invoice['decoded']
        if not encoded.startswith('lnbcrt'):
            raise Refused('this is not a regtest invoice')
        reply = self.node('decodepayreq', encoded)
        if reply.returncode:
            raise Refused('the node cannot read the invoice: '+reply.stderr.strip()[-300:])
        decoded = json.loads(reply.stdout)
        amount = int(decoded['num_msat'])
        left = int(decoded['timestamp'])+int(decoded['expiry'])-datetime.now(timezone.utc).timestamp()
        for wrong, reason in (
                (decoded['payment_hash'] != payment_hash, 'the approval names another payment hash'),
                (recorded['payment_hash'] != payment_hash, 'the service recorded another payment hash'),
                (recorded['amount_msat'] != amount, 'the service recorded another amount'),
                (decoded['destination'] != self.settings['payee'], 'the invoice pays a node that is not the provider\'s'),
                (not 0 < amount <= self.settings['max_payment_sats']*1000, 'the amount is over the limit of one payment'),
                (left < self.settings['min_seconds_left'], 'the invoice expires too soon')):
            if wrong:
                raise Refused(reason)
        return amount

    def known(self, payment_hash):
        """The node's own record of this hash, once it is final. None: it never tried to pay it."""
        reply = self.node('trackpayment', '--json', payment_hash, timeout=180)
        if reply.returncode:
            if "isn't initiated" in reply.stderr:
                return None
            raise Refused('the node does not say whether this was paid: '+reply.stderr.strip()[-300:])
        return json.loads(reply.stdout)

    def record(self, **event):
        with open(self.folder/'payments.jsonl', 'a') as file:
            file.write(json.dumps(dict(at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), **event))+'\n')
            file.flush()
            os.fsync(file.fileno())
        return event

    def pay(self, operation, payment_hash):
        """Pay one approved invoice once. Returns what the node says, and whether this call paid it."""
        with open(self.folder/'lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            before = self.known(payment_hash)
            if before is None or before['status'] == 'FAILED':
                invoice = self.payable().get(operation)
                if invoice is None:
                    raise Refused('the service has no payable invoice for this operation')
                amount = self.check(invoice, payment_hash)
                self.record(event='approved', operation=operation, payment_hash=payment_hash, amount_msat=amount)
                self.node('payinvoice', '--force', '--json', f"--fee_limit={self.settings['max_fee_sats']}", '--timeout=60s',
                          invoice['encoded_invoice'], timeout=180)
            # The node's record decides, and not the reply: a lost reply says nothing about the payment.
            after = self.known(payment_hash)
            if after is None:
                raise Refused('the node did not try to pay')
            return self.record(event='payment', operation=operation, payment_hash=payment_hash, status=after['status'],
                               amount_msat=int(after['value_msat']), fee_msat=int(after['fee_msat']),
                               paid_now=before is None or before['status'] == 'FAILED')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dir', type=Path, required=True, help='the payer\'s folder')
    parser.add_argument('--approve', nargs=2, metavar=('OPERATION', 'HASH'),
                        help='approve without a question, for a script; both must match the invoice')
    args = parser.parse_args()
    payer = Payer(args.dir)
    try:
        if args.approve:
            approved = [args.approve]
        else:
            approved = []
            for operation, invoice in payer.payable().items():
                decoded = invoice['decoded']
                print(f"operation  {operation}\namount     {decoded['amount_msat']/1000:g} sats\npays       {decoded['payee_pubkey']}\n"
                      f"expires    {decoded['expires_at']}\nhash       {decoded['payment_hash']}\ninvoice    {invoice['encoded_invoice']}")
                print('To approve this payment, type the first 8 characters of its hash: ', end='', flush=True)
                if sys.stdin.readline().strip() == decoded['payment_hash'][:8]:
                    approved.append((operation, decoded['payment_hash']))
                else:
                    print('not approved')
            if not approved:
                print('nothing to pay')
        for operation, payment_hash in approved:
            paid = payer.pay(operation, payment_hash)
            print(f"{'paid now' if paid['paid_now'] else 'paid before, nothing paid now'}: {paid['status']}, "
                  f"{paid['amount_msat']/1000:g} sats and {paid['fee_msat']/1000:g} sats of routing fee")
            if paid['status'] != 'SUCCEEDED':
                return 1
        return 0
    except Refused as error:
        print(f'refused: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
