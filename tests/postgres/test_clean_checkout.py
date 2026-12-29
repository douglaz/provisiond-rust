"""DEF-14, DEF-15, LDG-1: the project's own CI steps, on a fresh clone that holds nothing but the commit."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
LINT = 'cargo clippy --workspace --all-targets --all-features --locked -- -D warnings'


@unittest.skipIf(os.environ.get('PROVISIOND_BLOCKING_UNITS') == '1', 'tools/iteration.sh and tools/postgres.sh run this full build')
class CleanCheckout(unittest.TestCase):
    def test_cnf1_cnf2_ci_steps_and_lint_gate(self):
        with tempfile.TemporaryDirectory(prefix='clean-checkout-') as folder:
            clone = Path(folder)/'checkout'
            git = lambda *words, at=clone: subprocess.run(['git', '-C', str(at), *words], check=True, capture_output=True, text=True).stdout
            git('clone', '--quiet', '--no-local', str(ROOT), str(clone), at=ROOT)
            self.assertEqual(git('rev-parse', 'HEAD'), git('rev-parse', 'HEAD', at=ROOT))
            self.assertEqual(git('status', '--porcelain', '--ignored'), '')
            # No build output of another checkout, and no crate that the lock file does not name.
            env = {k: v for k, v in os.environ.items() if not k.startswith(('CARGO', 'RUST', 'PROVISIOND'))}
            env.update(CARGO_NET_OFFLINE='true', CARGO_TARGET_DIR=str(clone/'target'), NIX_CONFIG='substitute = false')

            def shell(command):
                done = subprocess.run(['bash', '-e', '-c', command], cwd=clone, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                print(f'{command}: exit {done.returncode}', flush=True)
                return done.returncode, done.stdout

            # CNF-1: CI runs by itself on each proposed change, and its steps are the whole build.
            (workflow,) = (clone/'.github/workflows').iterdir()
            text = workflow.read_text()
            self.assertIn('\non:\n  pull_request:\n', text)
            self.assertNotRegex(text, r'run: *[|>]|continue-on-error|\bif:')
            steps = re.findall(r'^ +(?:- )?run: (.+)$', text, re.M)
            self.assertEqual(steps[-1], 'nix develop --command bash tools/check.sh')
            for step in steps:
                code, output = shell(step)
                self.assertEqual(code, 0, output[-6000:])
            self.assertIn('check.sh: all checks passed', output)
            self.assertEqual(git('status', '--porcelain'), '', 'the build changes no source')

            # CNF-2: the gate that just passed lints everything with warnings as errors. One warning fails it.
            self.assertIn(f'\n{LINT}\n', (clone/'tools/check.sh').read_text())
            source = clone/'src/lib.rs'
            source.write_text(source.read_text()+'\nfn planted_warning() {}\n')
            code, output = shell(f'nix develop --command {LINT}')
            self.assertNotEqual(code, 0)
            self.assertIn('error: function `planted_warning` is never used', output)

            # CNF-91: the same gate knows no floating-point type, and neither does the schema nor any statement.
            git('checkout', '--', 'src/lib.rs')
            source = clone/'src/ledger.rs'
            source.write_text(source.read_text()+'\npub fn planted_price(sats: i64) -> f64 {\n    sats as f64\n}\n')
            code, output = shell(f'nix develop --command {LINT}')
            self.assertNotEqual(code, 0)
            self.assertIn('error: use of a disallowed type `f64`', output)
            git('checkout', '--', 'src/ledger.rs')
            floating = re.compile(r'\bdouble precision\b|\bfloat[48]\b|\bfloat *\(|(::|\s)real\b(?=[\s,);]*(,|\)|;|NOT|DEFAULT|$))', re.I)
            searched = [*(clone/'migrations').glob('*.sql'), *(clone/'src').rglob('*.rs')]
            self.assertGreater(len(searched), 80)
            for planted in ('amount real NOT NULL,', 'x::float8', 'price double precision', 'sats::real)'):
                self.assertRegex(planted, floating)
            self.assertEqual([(str(p.relative_to(clone)), line) for p in searched for line in p.read_text().splitlines()
                              if not line.lstrip().startswith(('--', '//')) and floating.search(line)], [])


if __name__ == '__main__':
    unittest.main()
