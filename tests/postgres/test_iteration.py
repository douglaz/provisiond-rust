"""Iteration selection and command failures retain the complete requested inventory."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.dict(os.environ, PROVISIOND_HARNESS_ROOT=str(Path.cwd() / 'target' / 'iteration-test'),
                PROVISIOND_HARNESS_UNIT='iteration-test.service'):
    import harness
import runner


class IterationSelector(unittest.TestCase):
    def run_selector(self, selector, exits, complete=True):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            evidence=root/'parent.json'
            invocations=[]
            @contextmanager
            def invocation(path,jobs,candidates=False):
                invocations.append((path,jobs,candidates))
                yield
            scheduled=[]
            def children(jobs):
                scheduled.extend(jobs)
                records=[]
                for command,path,env in jobs:
                    phase=command[command.index('--phase')+1]
                    path.write_text(json.dumps(dict(result='pass')))
                    records.append(dict(command=command,path=str(path),exit_status=exits.get(phase,0),wall_seconds=1))
                return records
            with patch.object(harness,'ROOT',root),patch.object(harness,'cap_check'),patch.object(
                    runner,'invocation',invocation),patch.object(runner,'children',children),patch(
                    'w7.inventory_complete',return_value=complete),patch('w6.inventory_complete',return_value=True),patch(
                    'w5.inventory_complete',return_value=True),patch.dict(os.environ,PROVISIOND_HARNESS_JOBS='3'),patch.object(
                    sys,'argv',['harness.py','--phase',selector,'--jobs','3','--seed','20261113','--evidence',str(evidence)]),patch(
                    'sys.stdout',new_callable=io.StringIO),patch('sys.stderr',new_callable=io.StringIO):
                try:status=harness.main()
                except SystemExit as error:status=error.code
            expected_status=1 if any(exits.values()) or not complete else 0
            self.assertEqual(status,expected_status,'selector must return the aggregate phase verdict')
            self.assertTrue(evidence.is_file(),'selector must write one parent manifest')
            manifest=json.loads(evidence.read_text())
            phases=runner.PHASES if selector=='all' else ['w7','controls']
            self.assertEqual([command[command.index('--phase')+1] for command,_,_ in scheduled],phases)
            self.assertEqual(invocations,[(root,3,True)])
            self.assertEqual(manifest['jobs'],3)
            self.assertEqual(manifest['result'],'pass' if expected_status==0 else 'fail')
            self.assertEqual([record['phase'] for record in manifest['phases']],phases)
            self.assertEqual([record['exit_status'] for record in manifest['phases']],[exits.get(p,0) for p in phases])
            for command,path,env in scheduled:
                self.assertEqual(command[-4:],['--seed','20261113','--evidence',str(path)])
                self.assertEqual(env['PROVISIOND_HARNESS_JOBS'],'3')
                # Only the iteration check queues exclusive cases last.
                self.assertEqual(env.get('PROVISIOND_HARNESS_EXCLUSIVE_LAST'),'1' if selector=='iteration' else None)
            return manifest

    def test_iteration_schedules_exactly_w7_and_controls(self):
        self.run_selector('iteration',{})

    def test_iteration_fails_if_either_phase_fails(self):
        for exits in ({'w7':7},{'controls':9},{'w7':7,'controls':9}):
            with self.subTest(exits=exits):self.run_selector('iteration',exits)

    def test_iteration_rejects_incomplete_w7_inventory_despite_zero_exit(self):
        manifest=self.run_selector('iteration',{},complete=False)
        self.assertEqual(manifest['phases'][0]['result'],'fail')

    def test_all_retains_all_twelve_phases(self):
        self.assertEqual(len(runner.PHASES),12)
        self.run_selector('all',{})


class IterationInventory(unittest.TestCase):
    """The check's composition: every W7 case, control and candidate red runs exactly once."""

    def test_inventory_sizes_are_pinned(self):
        import candidate_reds,controls,w7
        # Iteration base 6e146f5: 23 W7 children, 44 controls, five candidate reds.
        self.assertEqual(len(w7.CASES),23)
        self.assertEqual(len(controls.CONTROLS),44)
        self.assertEqual(len(candidate_reds.ASSERTIONS),5)
        self.assertEqual(len(set(w7.CASES)),23)
        self.assertEqual(len({c[0] for c in controls.CONTROLS}),44)

    def run_controls(self,**subset):
        import controls
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            calls=[]
            def children(jobs):
                calls.append(list(jobs))
                return [dict(command=command,path=str(path),exit_status=1,wall_seconds=1) for command,path,env in jobs]
            with patch.object(controls,'ROOT',root),patch.object(controls,'cap_check'),patch.object(
                    runner,'children',children),patch('w5_release_control.sensitivity',return_value=dict(result='pass')),patch(
                    'sys.stdout',new_callable=io.StringIO):
                status=controls.controls(20261113,root/'controls.json',**subset)
                manifest=json.loads((root/'controls.json').read_text())
            return status,calls,manifest

    def test_controls_run_every_control_and_candidate_red_in_one_pool(self):
        import candidate_reds,controls
        status,calls,manifest=self.run_controls()
        self.assertEqual(len(calls),1,'controls and candidate reds share one pool')
        scheduled=calls[0]
        expected=[['python3','tests/postgres/harness.py','--phase',phase,'--case',case,'--defect',defect,'--seed','20261113']
                  for defect,phase,case,assertion,observation in controls.CONTROLS]
        expected+=[[sys.executable,'tests/postgres/candidate_reds.py','--phase','w7','--case',case,'--seed','20261113']
                   for case in candidate_reds.ASSERTIONS]
        self.assertEqual([command[:-2] for command,path,env in scheduled],expected)
        self.assertEqual([command[-2] for command,path,env in scheduled],['--evidence']*49)
        self.assertEqual([r['defect'] for r in manifest['controls']],[c[0] for c in controls.CONTROLS])
        self.assertEqual([r['case'] for r in manifest['candidate_regressions']],list(candidate_reds.ASSERTIONS))
        # The fabricated children never activate their defects: each must be refused.
        self.assertEqual(status,1)
        self.assertTrue(all(r['result']=='fail' for r in manifest['controls']+manifest['candidate_regressions']))

    def test_control_subsets_keep_their_scope(self):
        import controls
        for flag,prefix in (('w5_only','w5_'),('w6_only','w6_'),('w7_only','w7_')):
            with self.subTest(flag=flag):
                status,calls,manifest=self.run_controls(**{flag:True})
                self.assertEqual(len(calls),1)
                defects=[c[0] for c in controls.CONTROLS if c[0].startswith(prefix)]
                self.assertEqual([command[command.index('--defect')+1] for command,path,env in calls[0]],defects)
                self.assertEqual(manifest['candidate_regressions'],[])

    def test_w7_phase_schedules_every_case(self):
        import w7
        scheduled=[]
        def children(jobs):
            scheduled.extend(jobs)
            return [dict(command=command,path=str(path),exit_status=0,wall_seconds=1) for command,path,env in jobs]
        with tempfile.TemporaryDirectory() as directory:
            events=[]
            h=SimpleNamespace(port_reservations={},release_slot=lambda:None,root=Path(directory),seed=20261113,env={},
                              results=[],event=lambda kind,**data:events.append(dict(event=kind,**data)))
            for name in w7.CASES:
                (h.root/(name+'.json')).write_text(json.dumps(dict(result='pass')))
            with patch.object(runner,'children',children):w7.w7(h)
        self.assertEqual([command[command.index('--case')+1] for command,path,env in scheduled],w7.CASES)
        self.assertEqual([e['scenario'] for e in events if e['event']=='w7_child_result'],w7.CASES)


class ExclusiveLast(unittest.TestCase):
    """Iteration scheduling: exclusive cases are queued last and still run alone."""

    def test_exclusive_selection_is_unchanged(self):
        alone={('w7',c,None) for c in ('w7_lossy','w7_lossy_widened','w7_lossy_late_poll','w7_reporting')}
        alone|={('w6','w6_default_hooks',None),('w6','w6_conflicting','w6_non_exact'),('w7','w7_reporting','w7_finite_guess')}
        for phase,case,defect in alone:self.assertTrue(harness.exclusive(phase,case,defect),(phase,case,defect))
        for phase,case,defect in (('w7','w7_ordinary',None),('w7',None,None),('controls',None,None),('w7','w7_lossless','w7_no_ack')):
            self.assertFalse(harness.exclusive(phase,case,defect),(phase,case,defect))
        self.assertTrue(runner.exclusive_command(['python3','tests/postgres/candidate_reds.py','--phase','w7','--case','w7_reporting','--seed','1']))
        self.assertFalse(runner.exclusive_command(['python3','tests/postgres/harness.py','--phase','w7','--seed','1']))

    def test_children_queue_exclusive_last_and_return_inventory_order(self):
        script='''import sys
from pathlib import Path
with Path(sys.argv[1]).open('a') as log:log.write(sys.argv[2]+'\\n')
raise SystemExit(int(sys.argv[2]))
'''
        cases=[('w7_ordinary',None),('w7_lossy',None),('w7_lossless','w7_no_ack'),('w7_reporting','w7_finite_guess'),('w7_rebuild',None)]
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            jobs=[]
            for i,(case,defect) in enumerate(cases):
                command=[sys.executable,'-c',script,str(root/'order'),str(i),'--phase','w7','--case',case,*(['--defect',defect] if defect else [])]
                jobs.append((command,root/f'child-{i}.json',None))
            for flag,order in (('1',['0','2','4','1','3']),('',['0','1','2','3','4'])):
                with self.subTest(flag=flag):
                    (root/'order').unlink(missing_ok=True)
                    with patch.dict(os.environ,PROVISIOND_HARNESS_JOBS='1',PROVISIOND_HARNESS_EXCLUSIVE_LAST=flag):
                        results=runner.children(jobs)
                    self.assertEqual((root/'order').read_text().split(),order)
                    self.assertEqual([r['exit_status'] for r in results],[0,1,2,3,4])
                    self.assertEqual([r['command'] for r in results],[j[0] for j in jobs])

    def test_an_exclusive_slot_still_holds_every_token(self):
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,
                PROVISIOND_HARNESS_INVOCATION=directory,PROVISIOND_HARNESS_JOBS='4',PROVISIOND_HARNESS_EXCLUSIVE_LAST='1',
                PROVISIOND_HARNESS_SLOT_BASE='25880',PROVISIOND_HARNESS_PORT_BASE='25880'):
            root=Path(directory)
            import fcntl
            def available(token):
                with (root/f'slot-{token}.lock').open('w') as lock:
                    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError:return False
                    return True
            with runner.port_pool(root,25880):
                with runner.worker_slot(exclusive=True):
                    self.assertEqual([available(i) for i in range(4)],[False]*4)
                self.assertEqual([available(i) for i in range(4)],[True]*4)


class IterationScript(unittest.TestCase):
    def test_runs_every_command_in_order_and_reports_true_exits(self):
        script=Path('tools/iteration.sh')
        self.assertTrue(script.is_file(),'per-iteration command must exist')
        for exits in ((0,0,0),(7,0,0),(0,9,0),(0,0,11),(7,9,11)):
            with self.subTest(exits=exits),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                (root/'tools').mkdir();(root/'bin').mkdir()
                shutil.copy2(script,root/'tools/iteration.sh')
                (root/'tools/check.sh').write_text('echo check >> "$ITERATION_CALLS"\nexit "$CHECK_EXIT"\n')
                python=root/'bin/python3'
                python.write_text('''#!/usr/bin/env bash
if [[ "$1" == -m ]]; then
    echo units >> "$ITERATION_CALLS"
    printf '%s\\n' "$@" > "$ITERATION_UNITS_ARGS"
    exit "$UNITS_EXIT"
fi
echo harness >> "$ITERATION_CALLS"
printf '%s\\n' "$@" > "$ITERATION_HARNESS_ARGS"
exit "$HARNESS_EXIT"
''')
                python.chmod(0o755)
                calls=root/'calls';units=root/'units';args=root/'args'
                result=subprocess.run(['bash',str(root/'tools/iteration.sh'),'--seed','20261113','--evidence','raw path.json'],
                    cwd=root/'bin',env=dict(os.environ,PATH=str(root/'bin')+os.pathsep+os.environ['PATH'],
                        ITERATION_CALLS=str(calls),ITERATION_UNITS_ARGS=str(units),ITERATION_HARNESS_ARGS=str(args),
                        CHECK_EXIT=str(exits[0]),UNITS_EXIT=str(exits[1]),HARNESS_EXIT=str(exits[2])),capture_output=True,text=True)
                self.assertEqual(result.returncode,next((code for code in exits if code),0),result.stderr)
                self.assertEqual(calls.read_text().splitlines(),['check','units','harness'])
                self.assertEqual(units.read_text().splitlines(),['-m','unittest','discover','-s','tests/postgres','-p','test_*.py'])
                self.assertEqual(args.read_text().splitlines(),['tests/postgres/harness.py','--phase','iteration',
                    '--seed','20261113','--evidence','raw path.json'])
                reports=[line for line in result.stdout.splitlines() if 'exit_status=' in line]
                self.assertEqual(len(reports),3,result.stdout)
                for report,code in zip(reports,exits,strict=True):
                    self.assertIn(f'exit_status={code} ',report)
                    self.assertRegex(report,r'wall_seconds=\d+$')


if __name__=='__main__':unittest.main()
