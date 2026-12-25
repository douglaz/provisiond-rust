"""Iteration selection and command failures retain the complete requested inventory."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.dict(os.environ, PROVISIOND_HARNESS_ROOT=str(Path.cwd() / 'target' / 'iteration-test'),
                PROVISIOND_HARNESS_UNIT='iteration-test.service'):
    import harness
import runner
from multi_provider import MultiProviderWorkflow
from workflow import Workflow, http


class IterationSelector(unittest.TestCase):
    def run_selector(self, selector, exits, complete=True, missing_root=False):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            evidence=root/'parent.json'
            if missing_root:
                root=root/'missing'/'harness'
            invocations=[]
            @contextmanager
            def invocation(path,jobs,candidates=False):
                invocations.append((path,jobs,candidates))
                yield
            scheduled=[]
            def children(jobs, workers=None):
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
            phases=runner.PHASES if selector=='all' else ['w7','controls','journey']
            expected = list(phases)
            if selector == 'all':
                expected.insert(expected.index('workflow') + 1, 'default-workflow')
            self.assertEqual([command[command.index('--phase')+1] for command,_,_ in scheduled],expected)
            self.assertEqual(invocations,[(root,3,True)])
            self.assertEqual(manifest['jobs'],3)
            self.assertEqual(manifest['result'],'pass' if expected_status==0 else 'fail')
            self.assertEqual([record['phase'] for record in manifest['phases']],phases)
            self.assertEqual([record['exit_status'] for record in manifest['phases']],[exits.get(p,0) for p in phases])
            for command,path,env in scheduled:
                self.assertEqual(command[-4:],['--seed','20261113','--evidence',str(path)])
                self.assertEqual(env['PROVISIOND_HARNESS_JOBS'],'3')
            return manifest

    def test_iteration_schedules_w7_controls_and_the_multi_provider_journey(self):
        self.run_selector('iteration',{})

    def test_iteration_fails_if_a_phase_fails(self):
        for exits in ({'w7':7},{'controls':9},{'journey':1},{'w7':7,'controls':9}):
            with self.subTest(exits=exits):self.run_selector('iteration',exits)

    def test_iteration_rejects_incomplete_w7_inventory_despite_zero_exit(self):
        manifest=self.run_selector('iteration',{},complete=False)
        self.assertEqual(manifest['phases'][0]['result'],'fail')

    def test_all_retains_all_twelve_phases(self):
        self.assertEqual(len(runner.PHASES),12)
        self.run_selector('all',{})
        self.run_selector('all',{'default-workflow':1})

    def test_selectors_create_missing_harness_root(self):
        for phase in ('all', 'iteration'):
            with self.subTest(phase=phase):
                self.run_selector(phase, {}, missing_root=True)


class MultiProviderCleanup(unittest.TestCase):
    @contextmanager
    def fixture(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as reservation:
            address = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, 'big'))
            reservation.bind((address, 0))
            api_port = reservation.getsockname()[1]
            h = harness.Harness.__new__(harness.Harness)
            h.root = Path(directory)
            h.ports = [0] * 9
            h.ports[4] = api_port
            h.port_reservations = {api_port: reservation}
            h.events = []

            def event(kind, **data):
                h.events.append(dict(event=kind, **data))

            h.event = event
            resources = SimpleNamespace(workflow=None, server=None, thread=None)
            children = []

            def initialize(workflow, fixture, *, default_build, operator, drain_provider):
                resources.workflow = workflow
                workflow.h = fixture
                workflow.descriptor = {}
                workflow.drain_provider = drain_provider
                workflow.operator_env = {}
                workflow.children = children
                for _ in range(3):
                    children.append(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']))
                workflow.provider, _, workflow.api = children
                fixture.release_port(api_port)

            try:
                with patch.object(Workflow, '__init__', initialize):
                    yield h, resources
            finally:
                server = resources.server or getattr(resources.workflow, 'lnvps', None)
                thread = resources.thread or getattr(resources.workflow, 'lnvps_thread', None)
                try:
                    if server is not None:
                        try:
                            stop = getattr(resources.workflow, '_lnvps_stop', None)
                            if stop is not None:
                                stop.set()
                            elif thread is not None and thread.is_alive():
                                server.shutdown()
                            if thread is not None and thread.is_alive():
                                thread.join(timeout=5)
                        finally:
                            server.server_close()
                finally:
                    for child in children:
                        if child.poll() is None:
                            child.kill()
                        child.wait(timeout=5)
                    h.release_port(api_port)

    def assert_cleaned_up(self, h, resources, *, started):
        self.assertEqual(resources.server.socket.fileno(), -1)
        self.assertEqual(resources.thread.ident is not None, started)
        self.assertFalse(resources.thread.is_alive())
        workflow = resources.workflow
        self.assertEqual(len(workflow.children), 3)
        for child in workflow.children:
            with self.assertRaises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)
            self.assertIsNotNone(child.poll())
        self.assertFalse((h.root / 'lnvps-fixture-key').exists())
        self.assertEqual([event for event in h.events if event['event'] == 'workflow_children_reaped'],
                         [dict(event='workflow_children_reaped', count=len(workflow.children))])
        events = h.events.copy()
        workflow.close()
        self.assertEqual(h.events, events)

    def test_startup_handoff_failure_reaps_children_and_real_listener(self):
        with self.fixture() as (h, resources):
            real_start = Thread.start

            def interrupted_start(thread):
                if thread is not resources.workflow.lnvps_thread:
                    return real_start(thread)
                resources.thread = thread
                resources.server = resources.workflow.lnvps
                real_start(thread)
                status, _, _ = http(resources.server.server_port, 'GET', '/api/v1/vm')
                self.assertEqual(status, 200)
                raise KeyboardInterrupt

            with patch.object(Thread, 'start', interrupted_start):
                with self.assertRaises(KeyboardInterrupt):
                    MultiProviderWorkflow(h)
            self.assert_cleaned_up(h, resources, started=True)

    def test_add_account_failure_reaps_children_and_real_listener(self):
        with self.fixture() as (h, resources):
            def interrupted_add_account(workflow, descriptor):
                resources.server = workflow.lnvps
                resources.thread = workflow.lnvps_thread
                status, _, _ = http(resources.server.server_port, 'GET', '/api/v1/vm')
                self.assertEqual(status, 200)
                raise KeyboardInterrupt

            with patch.object(MultiProviderWorkflow, 'add_account', interrupted_add_account):
                with self.assertRaises(KeyboardInterrupt):
                    MultiProviderWorkflow(h)
            self.assert_cleaned_up(h, resources, started=True)

    def test_thread_start_error_before_spawn_closes_socket_without_deadlock(self):
        with self.fixture() as (h, resources):
            def failed_start(thread):
                resources.thread = thread
                resources.server = resources.workflow.lnvps
                raise RuntimeError('cannot start')

            with patch.object(Thread, 'start', failed_start):
                with self.assertRaisesRegex(RuntimeError, '^cannot start$'):
                    MultiProviderWorkflow(h)
            self.assert_cleaned_up(h, resources, started=False)

    def test_interrupted_native_start_exits_without_using_closed_socket(self):
        with self.fixture() as (h, resources):
            bootstrapping = Event()
            resume = Event()
            errors = []
            real_start = Thread.start

            def interrupted_start(thread):
                resources.thread = thread
                resources.server = resources.workflow.lnvps
                set_ident = thread._set_ident

                def delayed_ident():
                    bootstrapping.set()
                    if not resume.wait(5):
                        raise TimeoutError('listener bootstrap did not resume')
                    set_ident()

                def interrupt_wait():
                    self.assertTrue(bootstrapping.wait(5))
                    self.assertIsNone(thread.ident)
                    raise KeyboardInterrupt

                with patch.object(thread, '_set_ident', delayed_ident), patch.object(
                        thread._started, 'wait', interrupt_wait):
                    real_start(thread)

            with patch('threading.excepthook', errors.append):
                try:
                    with patch.object(Thread, 'start', interrupted_start):
                        with self.assertRaises(KeyboardInterrupt):
                            MultiProviderWorkflow(h)
                    self.assertEqual(resources.server.socket.fileno(), -1)
                finally:
                    resume.set()
                    if bootstrapping.is_set():
                        self.assertTrue(resources.thread._started.wait(5))
                        resources.thread.join(timeout=5)

            self.assertEqual(errors, [])
            self.assert_cleaned_up(h, resources, started=True)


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
if [[ "$1" == tests/postgres/suite.py ]]; then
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
                self.assertEqual(units.read_text().splitlines(),['tests/postgres/suite.py',
                    '--seed','20261113','--evidence','raw path.json'])
                self.assertEqual(args.read_text().splitlines(),['tests/postgres/harness.py','--phase','iteration',
                    '--seed','20261113','--evidence','raw path.json'])
                reports=[line for line in result.stdout.splitlines() if 'exit_status=' in line]
                self.assertEqual(len(reports),3,result.stdout)
                for report,code in zip(reports,exits,strict=True):
                    self.assertIn(f'exit_status={code} ',report)
                    self.assertRegex(report,r'wall_seconds=\d+$')


if __name__=='__main__':unittest.main()
