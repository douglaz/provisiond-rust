"""CNF-92/219: currency addition and the acknowledged ledger audit latch."""
import subprocess
import unittest

from core import binary
from test_lnvps_journey import iteration_only, journey_database
from w4_regressions import funded
from workflow import Workflow


@iteration_only
class AmountTests(unittest.TestCase):
    def test_mixed_currency_addition(self):
        check = subprocess.run(
            ['cargo', 'test', '--locked', '--lib', 'pricing::tests::cnf_92_rejects_mixed_currency_addition',
             '--', '--exact'], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn('1 passed', check.stdout)

    def test_balance_audit(self):
        with journey_database() as h:
            w = Workflow(h, default_build=True)
            try:
                tenant = funded(w, 'balance-audit')
                tenant_id = tenant['tenant_id']
                path = '/v1/balance'
                entry = f"FROM provisiond.ledger_entries WHERE tenant_id='{tenant_id}'"
                # CNF-157: these GETs use the API's read-only request scope.
                latest = int(h.sql(f'SELECT balance_after {entry} ORDER BY seq DESC LIMIT 1'))
                self.assertEqual(int(h.sql(f'SELECT sum(amount_sats) {entry}')), latest)
                self.assertEqual(w.request('GET', path, tenant=tenant)['balance_sats'], latest)
                binary(h, 'recovery', 'audit-ledger', tenant_id)
                h.sql(f"""INSERT INTO provisiond.ledger_entries
                    (tenant_id,seq,kind,amount_sats,balance_after,idempotency_key)
                    SELECT tenant_id,seq+1,'operation_fee_debit',-1,balance_after+3,'audit-fixture'
                    {entry} ORDER BY seq DESC LIMIT 1""", role='migrator')
                broken = binary(h, 'recovery', 'audit-ledger', tenant_id, ok=False)
                self.assertIn('ledger audit mismatch', broken.stderr)
                self.assertEqual(h.sql('SELECT ledger_valid FROM provisiond.spending_health'), 'f')
                for query in ('', '?commitments=true'):
                    refusal = w.request('GET', path + query, tenant=tenant, status=503)
                    self.assertEqual((refusal['error']['kind'], refusal['error']['details']['gate']),
                                     ('halted', 'solvency'))
                    self.assertNotIn('balance_sats', refusal)
            finally:
                try:
                    w.close()
                finally:
                    assert h.cleanup()
