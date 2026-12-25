"""A focused, partial, failed or unclean W6 run cannot satisfy aggregate acceptance."""
from collections import Counter
import copy
import json
import unittest
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock,patch
from w6 import CASES,ORDERS,inventory_complete,parts,run_parts

class Inventory(unittest.TestCase):
    def test_only_complete_clean_inventory(self):
        complete=dict(result='pass',scenarios=[dict(test=name,result='pass') for name in CASES],
            events=[dict(event='w6_inventory_complete',required=CASES,observed=CASES),dict(event='cleanup_complete',result='pass')])
        self.assertTrue(inventory_complete(complete))
        self.assertFalse(inventory_complete({}))
        for change in ('missing','duplicate','failed','focused','cleanup'):
            candidate=copy.deepcopy(complete)
            if change=='missing':candidate['scenarios'].pop()
            if change=='duplicate':candidate['scenarios'].append(candidate['scenarios'][0])
            if change=='failed':candidate['scenarios'][0]['result']='inconclusive'
            if change=='focused':candidate['events'][0]['required']=CASES[:1]
            if change=='cleanup':candidate['events'][1]['result']='fail'
            with self.subTest(change=change):self.assertFalse(inventory_complete(candidate))

class Parts(unittest.TestCase):
    def test_every_case_is_in_exactly_one_part_in_either_order(self):
        for order in ORDERS:
            with self.subTest(order=order):
                self.assertEqual(Counter(name for part in parts(order) for name in part),Counter(CASES))
        self.assertEqual([sorted(part) for part in parts('reversed')],[sorted(part) for part in parts()])
        self.assertNotEqual(parts('reversed'),parts())

    def run_with(self,change):
        """The phase with every part passing, after `change` spoils the manifest or exit of part 2."""
        with tempfile.TemporaryDirectory() as directory:
            events=[]
            h=SimpleNamespace(root=Path(directory),evidence=None,seed=1,env={},results=[],port_reservations=[],
                release_slot=Mock(),event=lambda kind,**data:events.append(dict(event=kind,**data)))
            def children(jobs):
                for number,((_,path,_),cases) in enumerate(zip(jobs,parts(),strict=True),1):
                    manifest=dict(result='pass',scenarios=[dict(test=name,result='pass') for name in cases],
                        events=[dict(event='w6_inventory_complete',required=cases,observed=cases),dict(event='cleanup_complete',result='pass')])
                    code=change(manifest) or 0 if number==2 else 0
                    path.write_text(json.dumps(manifest));yield dict(exit_status=code,wall_seconds=1,path=str(path))
            try:
                with patch('runner.children',children):run_parts(h,'listed')
            finally:self.assertEqual([r['test'] for r in h.results if r['test'] in CASES],CASES)
            return dict(result='pass',scenarios=h.results,events=[*events,dict(event='cleanup_complete',result='pass')])

    def test_the_phase_passes_only_when_every_part_is_complete(self):
        self.assertTrue(inventory_complete(self.run_with(lambda manifest:0)))
        for change in (lambda manifest:1,lambda manifest:manifest['scenarios'].pop() and 0,
                       lambda manifest:manifest['events'][1].update(result='fail')):
            with self.assertRaisesRegex(AssertionError,r'incomplete: \[2\]'):self.run_with(change)

if __name__=='__main__':unittest.main()
