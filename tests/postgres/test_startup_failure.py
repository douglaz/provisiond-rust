"""STO-7 (D-119): fixture component starts are single attempts that keep their evidence."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

with patch.dict(os.environ,PROVISIOND_HARNESS_ROOT=str(Path.cwd()/'target/retry-test'),
                PROVISIOND_HARNESS_UNIT='retry-test.service'):
    from workflow import Workflow

def process(events,status):
    p=Mock()
    p.log.read_text.return_value=''.join(json.dumps(e)+'\n' for e in events)
    p.log.read_bytes.return_value=p.log.read_text.return_value.encode()
    p.error.read_text.return_value='whole pool checkout deadline' if status else ''
    p.error.read_bytes.return_value=p.error.read_text.return_value.encode()
    p.poll.return_value=status;p.returncode=status
    return p


class StartupFailure(unittest.TestCase):
    def test_failed_api_start_survives_reservation_error(self):
        # STO-7: a secondary fixture error must preserve the actual failed start.
        import hashlib
        w=self.fixture([])
        failed=process([],73)
        failed.error.read_text.return_value='Address already in use (os error 98)'
        failed.error.read_bytes.return_value=failed.error.read_text.return_value.encode()
        w.start=Mock(return_value=failed)
        w.reserve_api_ports=lambda:Workflow.reserve_api_ports(w)
        w.h.reserve_port=Mock(side_effect=OSError(98,'Address already in use'))
        try:
            Workflow.launch_api(w)
        except (AssertionError,OSError) as error:
            failure=error
        else:
            self.fail('failed startup must propagate')
        self.assertEqual(w.start.call_count,1)
        calls=w.h.event.call_args_list
        exits=[c.kwargs for c in calls if c.args==('api_fixture_deployment_exit',)]
        self.assertEqual(len(exits),1)
        self.assertEqual((exits[0]['exit_status'],exits[0]['result']),(73,'fail'))
        self.assertEqual(exits[0]['stderr_excerpt'],failed.error.read_text.return_value)
        self.assertEqual(exits[0]['stdout_sha256'],hashlib.sha256(failed.log.read_bytes()).hexdigest())
        self.assertEqual(exits[0]['stderr_sha256'],hashlib.sha256(failed.error.read_bytes()).hexdigest())
        self.assertIsInstance(failure,AssertionError)
        self.assertIn('current API startup failed before readiness: Address already in use',str(failure))
        errors=[c.kwargs for c in calls if c.args==('api_fixture_reservation_error',)]
        self.assertEqual(len(errors),1);self.assertEqual(errors[0]['errno'],98)
        self.assertLess(next(i for i,c in enumerate(calls) if c.args==('api_fixture_deployment_exit',)),
                        next(i for i,c in enumerate(calls) if c.args==('api_fixture_reservation_error',)))

    def fixture(self,events):
        h=SimpleNamespace(ports=list(range(25500,25510)),proxy=SimpleNamespace(gates=[]),event=Mock())
        w=SimpleNamespace(h=h,reserve_api_ports=Mock(),operator_env={},parameters='parameters',control='control',defect=None,case='w7_reporting',
            start=Mock(side_effect=[process(events,1),process([dict(event='api_listening')],None)]))
        return w

    def test_failed_engine_start_recorded_before_cleanup_reservation_error(self):
        # STO-7: engine deployment evidence survives a later listener cleanup error.
        import hashlib
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            w=self.engine_fixture([],status=71)
            failed=process([],71);failed.name='engine'
            failed.log=Path(directory)/'engine.stdout';failed.log.write_text('')
            failed.error=Path(directory)/'engine.stderr';failed.error.write_text('Address already in use (os error 98)')
            w.start=Mock(return_value=failed);w.children=[failed];w.h.root=Path(directory)
            w.reserve_api_ports=lambda:Workflow.reserve_api_ports(w)
            w.h.reserve_port=Mock(side_effect=OSError(98,'Address already in use'))
            with self.assertRaisesRegex(AssertionError,'current engine startup failed before readiness'):
                Workflow.start_engine(w)
            with self.assertRaises(OSError):Workflow.close(w)
            calls=w.h.event.call_args_list
            exits=[c.kwargs for c in calls if c.args==('engine_fixture_deployment_exit',)]
            self.assertEqual(len(exits),1);self.assertEqual(exits[0]['exit_status'],71)
            self.assertEqual(exits[0]['result'],'fail')
            self.assertEqual(exits[0].get('stderr_excerpt'),failed.error.read_text())
            self.assertEqual(exits[0]['stdout_sha256'],hashlib.sha256(failed.log.read_bytes()).hexdigest())
            self.assertEqual(exits[0]['stderr_sha256'],hashlib.sha256(failed.error.read_bytes()).hexdigest())
            errors=[c for c in calls if c.args==('api_fixture_reservation_error',)]
            self.assertEqual(len(errors),1)
            self.assertLess(next(i for i,c in enumerate(calls) if c.args==('engine_fixture_deployment_exit',)),calls.index(errors[0]))
            self.assertEqual(w.start.call_count,1)

    def engine_fixture(self,events,status=1):
        w=self.fixture(events)
        w.start=Mock(side_effect=[process(events,status),process([dict(event='restart_pass_complete')],None)])
        return w

    def test_checkout_refusal_is_not_repeated(self):
        # D-119: a startup checkout refusal fails the case on its first start.
        events=[dict(event='check_target',kind='admission'),dict(event='check_observation',kind='admission')]
        for name,w,run in (('api',self.fixture(events),Workflow.launch_api),
                           ('engine',self.engine_fixture(events),Workflow.start_engine)):
            with self.subTest(name),self.assertRaisesRegex(AssertionError,f'current {"API" if name=="api" else name} startup failed before readiness: whole pool checkout deadline'):
                run(w)
            self.assertEqual(w.start.call_count,1)
            exits=[c.kwargs for c in w.h.event.call_args_list if c.args==(name+'_fixture_deployment_exit',)]
            self.assertEqual([(e['result'],e['exit_status']) for e in exits],[('fail',1)])


if __name__=='__main__':unittest.main()
