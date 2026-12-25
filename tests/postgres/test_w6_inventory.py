"""A focused, partial, failed or unclean W6 run cannot satisfy aggregate acceptance."""
from collections import Counter
import copy
import json
import unittest
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock,patch
from w6 import CASES,inventory_complete,run_cases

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

class Cases(unittest.TestCase):
    def run_with(self,change,order='listed'):
        """The phase with every case passing, after `change` spoils the manifest or exit of w6_r3."""
        with tempfile.TemporaryDirectory() as directory:
            events=[];self.ran=[]
            h=SimpleNamespace(root=Path(directory),evidence=None,seed=1,env={},results=[],port_reservations=[],
                release_slot=Mock(),event=lambda kind,**data:events.append(dict(event=kind,**data)))
            def children(jobs):
                for command,path,_ in jobs:
                    name=command[command.index('--case')+1];self.ran.append(name)
                    manifest=dict(result='pass',scenarios=[dict(test=name,result='pass')],
                        events=[dict(event='w6_inventory_complete',required=[name],observed=[name]),dict(event='cleanup_complete',result='pass')])
                    code=change(manifest) or 0 if name=='w6_r3' else 0
                    path.write_text(json.dumps(manifest));yield dict(exit_status=code,wall_seconds=1,path=str(path))
            try:
                with patch('runner.children',children):run_cases(h,order)
            finally:self.assertEqual(Counter(r['test'] for r in h.results),Counter(CASES))
            return dict(result='pass',scenarios=h.results,events=[*events,dict(event='cleanup_complete',result='pass')])

    def test_each_case_is_started_once_by_itself_in_either_order(self):
        for order,expected in (('listed',CASES),('reversed',CASES[::-1])):
            with self.subTest(order=order):
                self.assertTrue(inventory_complete(self.run_with(lambda manifest:0,order)))
                self.assertEqual(self.ran,[name for name in expected if name!='w6_default_hooks']+['w6_default_hooks'])

    def test_the_phase_passes_only_when_every_case_is_complete(self):
        for change in (lambda manifest:1,lambda manifest:manifest['scenarios'].pop() and 0,
                       lambda manifest:manifest['events'][1].update(result='fail')):
            with self.assertRaisesRegex(AssertionError,r"incomplete: \['w6_r3'\]"):self.run_with(change)

if __name__=='__main__':unittest.main()
