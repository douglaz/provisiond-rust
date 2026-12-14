"""The LNVPS journey overrides the simulator default when launching its engine."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, mock_open, patch

from journey import LnvpsWorkflow


class LnvpsJourney(unittest.TestCase):
    def test_engine_start_disables_the_simulator(self):
        workflow = LnvpsWorkflow.__new__(LnvpsWorkflow)
        workflow.h = SimpleNamespace(root=Path("fixture"), target=Path("fixture/target"),
                                     env={}, ports=list(range(25500, 25510)),
                                     passwords={"app": "fixture"}, event=Mock(), extra=[])
        workflow.quiesced = False
        workflow.defect = None
        workflow.children = []
        workflow.parameters = workflow.h.root / "parameters"
        workflow.control = workflow.h.root / "control"
        workflow.credentials = workflow.h.root / "credentials"
        workflow.builds = {"engine": {"features": []}}
        workflow.build_identity = Mock(return_value=workflow.builds["engine"])

        with patch.object(Path, "open", mock_open(read_data="restart_pass_complete")), \
                patch("workflow.subprocess.Popen") as launch:
            launch.return_value.poll.return_value = None
            self.assertIs(workflow.start_engine(), launch.return_value)

        launch.assert_called_once()
        env = launch.call_args.kwargs["env"]
        self.assertEqual(env["PROVISIOND_PROVIDER_SIMULATOR"], "")
        self.assertEqual(env["CREDENTIALS_DIRECTORY"], str(workflow.credentials))
