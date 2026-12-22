"""pvr-9xdb: a failed child phase leaves its failed entries in the parent manifest."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.dict(os.environ,PROVISIOND_HARNESS_ROOT=str(Path.cwd()/'target/summary-test'),
                PROVISIOND_HARNESS_UNIT='summary-test.service'):
    from harness import LOOPBACK, CommandFailure, failure_summary


class FailureSummary(unittest.TestCase):
    def summary(self,data):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'child.json'
            path.write_text(json.dumps(data))
            return failure_summary(path)

    def test_failed_scenarios(self):
        data=dict(scenarios=[dict(test='a',result='pass'),dict(test='b',result='fail',reason='boom')])
        self.assertEqual(self.summary(data),[dict(test='b',result='fail',reason='boom')])

    def test_failed_control_and_candidate(self):
        failed=dict(defect='w7_retry_reset',result='fail',exit_status=1,reason=['checkout refused'])
        red=dict(case='w7_x',result='fail',exit_status=0,reason=[])
        data=dict(result='fail',controls=[dict(defect='claim_guard',result='expected negative demonstration'),failed],
                  candidate_regressions=[red],release_assertion_sensitivity=dict(result='pass'))
        self.assertEqual(self.summary(data),[failed,red])

    def test_missing_child_evidence(self):
        self.assertEqual(failure_summary(Path('/nonexistent/child.json')),'child evidence unreadable: FileNotFoundError')

    def test_command_failure_names_the_connection(self):
        # pvr-6qvp: sanitized evidence keeps the program, port and timeout.
        result=SimpleNamespace(returncode=2,stderr=f'psql: error: connection to server at "{LOOPBACK}", port 25701 failed: timeout expired\n')
        error=CommandFailure(['psql','-XAt','-h',LOOPBACK,'-p','25701','-U','administrator'],result)
        self.assertIsInstance(error,AssertionError)
        self.assertEqual(error.summary,dict(program='psql',exit_status=2,port='25701',connection_failure=True,connection_timeout=True))


if __name__=='__main__':unittest.main()
