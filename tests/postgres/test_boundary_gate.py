"""CNF-70/71/72/73/104/149/151/153/248/251 (OVR-9, OVR-10a, OVR-10b, OVR-17, API-48, API-49, WIR-9a): the
gate's own checks of the module edges, the routing table and the closed lists, as recordable tests."""
import json
import os
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipIf(os.environ.get('PROVISIOND_BLOCKING_UNITS') == '1', 'tools/check.sh runs these beside the units')
class BoundaryGate(unittest.TestCase):
    def output(self, *command):
        done = subprocess.run(command, cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(done.returncode, 0, done.stdout[-4000:])
        return done.stdout

    def rust(self, module, *names):
        out = self.output('cargo', 'test', '--all-features', '--locked', '--bin', 'api', '--', f'api::{module}::tests')
        for name in names:
            self.assertIn(f'test api::{module}::tests::{name} ... ok', out)

    def test_the_compiler_refuses_each_forbidden_edge(self):
        lines = len(json.loads((ROOT/'tools/boundary_cases.json').read_text()))
        self.assertIn(f'{lines} forbidden lines, each beside a twin that compiles; 0 wrong results',
                      self.output('python3', '-B', 'tools/boundary_compile.py'))

    def test_the_source_check_refuses_each_planted_change(self):
        self.assertRegex(self.output('python3', '-B', 'tools/boundary.py'),
                         r'files keep the module edges; (\d+) of \1 planted violations refused')

    def test_the_routing_table_is_the_pinned_surface(self):
        self.rust('routes', 'the_extract_is_of_the_pinned_specification', 'the_routes_are_the_pinned_surface', 'the_requirements_name_each_route',
                  'the_synchronous_routes_are_the_pinned_list', 'the_routes_not_built_are_named',
                  'the_closed_sets_are_the_pinned_ones')

    def test_the_examples_of_the_contract_are_valid_input(self):
        self.rust('routes', 'the_extract_is_of_the_pinned_specification', 'the_pinned_examples_are_valid_input')

    def test_the_runbook_records_each_ceiling(self):
        out = self.output('cargo', 'test', '--all-features', '--locked', '--lib', '--', 'local::tests')
        self.assertIn('test local::tests::ceilings_have_no_default_and_the_override_is_bounded ... ok', out)

    def test_the_pace_follows_the_kind_the_state_and_the_account(self):
        self.rust('pacing', 'the_pace_follows_the_kind_the_state_and_the_account',
                  'a_response_without_an_unfinished_operation_is_not_paced')


if __name__ == '__main__':
    unittest.main()
