"""STO-7/54: failed children retain their exits and cannot hide later children."""
import json
import fcntl
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from runner import children, journey_target, worker_slot, port_pool, port_request


class JourneyBuildIdentity(unittest.TestCase):
    def test_shared_cache_keeps_checkout_and_source_artifacts_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / 'cache'
            for name in ('first', 'second'):
                checkout = root / name
                subprocess.run(['git', 'init', '-q', checkout], check=True)
                source = checkout / 'source.rs'
                source.write_text('first revision')
                original = Path.cwd()
                try:
                    os.chdir(checkout)
                    target = journey_target(cache)
                    artifact = target / 'debug' / 'engine'
                    self.assertFalse(artifact.exists(), 'shared cache reused a foreign executable')
                    artifact.parent.mkdir(parents=True)
                    artifact.write_text(name)
                    self.assertEqual(journey_target(cache), target)
                    if name == 'second':
                        source.write_text('next revision')
                        self.assertFalse((journey_target(cache) / 'debug' / 'engine').exists(),
                                         'shared cache reused an executable after a source edit')
                finally:
                    os.chdir(original)


class ForegroundWorkers(unittest.TestCase):
    def test_adjacent_port_banks_can_allocate_independently(self):
        first = int(os.environ['PROVISIOND_HARNESS_PORT_BASE'])
        second = first + 10
        with tempfile.TemporaryDirectory(dir=os.environ['PROVISIOND_HARNESS_ROOT']) as directory:
            lower = Path(directory) / 'lower'
            upper = Path(directory) / 'upper'
            lower.mkdir()
            upper.mkdir()
            with patch.dict(os.environ, PROVISIOND_HARNESS_PORT_LIMIT=str(second)), port_pool(lower, first):
                with patch.dict(os.environ, PROVISIOND_HARNESS_PORT_LIMIT=str(second + 10)), port_pool(upper, second):
                    self.assertEqual(port_request(upper, 'allocate')['base'], second,
                                     'the lower bank must leave every upper-bank slot available')
                    self.assertEqual(port_request(lower, 'allocate')['base'], first,
                                     'the lower bank must keep its own slot')
                    self.assertIsNone(port_request(lower, 'allocate')['base'],
                                      'the lower bank must refuse a second lease instead of allocating the upper slot')

    def test_timed_history_excludes_other_slots_without_releasing_its_ports(self):
        # STO-7: keep a serial phase's live cluster lease while its fixed-window
        # case owns every token; exceptional exit must restore ordinary overlap.
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,
                PROVISIOND_HARNESS_INVOCATION=directory,PROVISIOND_HARNESS_JOBS='3',
                PROVISIOND_HARNESS_SLOT_BASE=os.environ['PROVISIOND_HARNESS_PORT_BASE']):
            root=Path(directory)
            def available(token):
                with (root/f'slot-{token}.lock').open('w') as lock:
                    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError:return False
                    return True
            with port_pool(root,int(os.environ['PROVISIOND_HARNESS_PORT_BASE'])):
                with worker_slot() as alone:
                    base=os.environ['PROVISIOND_HARNESS_PORT_BASE']
                    self.assertEqual([available(i) for i in range(3)],[False,True,True])
                    with self.assertRaisesRegex(RuntimeError,'case failed'):
                        with alone():
                            self.assertEqual([available(i) for i in range(3)],[False,False,False])
                            self.assertEqual(os.environ['PROVISIOND_HARNESS_PORT_BASE'],base)
                            raise RuntimeError('case failed')
                    self.assertEqual([available(i) for i in range(3)],[False,True,True])
                    self.assertEqual(os.environ['PROVISIOND_HARNESS_PORT_BASE'],base)
                self.assertEqual([available(i) for i in range(3)],[True,True,True])
            leases=[json.loads(line) for line in (root/'ports.jsonl').read_text().splitlines()]
            self.assertEqual([e['action'] for e in leases],['allocate','release'])
            self.assertEqual(leases[0]['base'],leases[1]['base'])
            events=[json.loads(line) for line in (root/'workers.jsonl').read_text().splitlines()]
            self.assertEqual([e['event'] for e in events],['worker_started','worker_exclusive_started',
                'worker_exclusive_finished','worker_finished'])
            self.assertEqual([e['tokens'] for e in events],[1,3,3,1])

    def test_completed_worker_does_not_immediately_recycle_ports(self):
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,
                PROVISIOND_HARNESS_INVOCATION=directory,PROVISIOND_HARNESS_JOBS='1',
                PROVISIOND_HARNESS_SLOT_BASE=os.environ['PROVISIOND_HARNESS_PORT_BASE']):
            configured=os.environ['PROVISIOND_HARNESS_PORT_BASE']
            with port_pool(Path(directory),int(configured)):
                with worker_slot():first=int(os.environ['PROVISIOND_HARNESS_PORT_BASE'])
                with worker_slot():second=int(os.environ['PROVISIOND_HARNESS_PORT_BASE'])
            self.assertNotEqual(first,second)
            self.assertTrue(all(25500<=base<=25990 and base%10==0 for base in (first,second)))
            self.assertEqual(os.environ['PROVISIOND_HARNESS_PORT_BASE'],configured)

    def test_bounded_children_keep_failure_and_complete_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            # An advisory lock serializes updates to the measured live count.
            # The failure is deliberate; all five later assertions must run.
            script='''import fcntl,json,sys,time
from pathlib import Path
root=Path(sys.argv[1]);index=int(sys.argv[2])
def update(delta):
 with (root/'lock').open('w') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  path=root/'counts'
  state=json.loads(path.read_text()) if path.exists() else dict(live=0,peak=0,done=[])
  state['live']+=delta;state['peak']=max(state['peak'],state['live'])
  if delta<0:state['done'].append(index)
  path.write_text(json.dumps(state))
update(1);time.sleep(.04);update(-1)
print(index);print('diagnostic',file=sys.stderr)
raise SystemExit(7 if index==0 else 0)
'''
            jobs=[([sys.executable,'-c',script,str(root),str(i)],root/f'child-{i}.json',None) for i in range(6)]
            with patch.dict(os.environ,PROVISIOND_HARNESS_JOBS='2'):
                results=children(jobs)
            self.assertEqual([r['exit_status'] for r in results],[7,0,0,0,0,0])
            state=json.loads((root/'counts').read_text())
            self.assertEqual(sorted(state['done']),list(range(6)))
            self.assertEqual(state['live'],0)
            self.assertLessEqual(state['peak'],2)
            for i in range(6):
                self.assertEqual((root/f'child-{i}.stdout').read_text(),f'{i}\n')
                self.assertEqual((root/f'child-{i}.stderr').read_text(),'diagnostic\n')


if __name__=='__main__':unittest.main()
