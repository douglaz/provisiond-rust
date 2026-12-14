"""Local checks for launching and resuming the LNVPS journey."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, mock_open, patch

from journey import LnvpsJourney, LnvpsWorkflow


class LnvpsJourneyTests(unittest.TestCase):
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

    def test_restarted_order_sends_both_operator_resolutions(self):
        journey = Mock(spec=LnvpsJourney)
        journey.workflow = workflow = Mock()
        workflow.h.ports = list(range(25500, 25510))
        workflow.operator_tokens = ["fixture"]
        workflow.engine.pid = 1
        workflow.engine.poll.return_value = 0
        workflow.start_engine.side_effect = lambda: setattr(workflow, "engine", SimpleNamespace(pid=2))
        journey.payable.return_value = {"operation": "test-order", "order": {"vm_id": "test-vm"}}
        journey.steps_for.return_value = {
            "resolution_read": {"recorded_invoice_paid": True, "machine": {"external_id": "test-vm"}},
        }
        journey.baseline = dict(vms=0, subscriptions=0, subscription_payments=0)
        journey.witness.return_value = dict.fromkeys(journey.baseline, 2)
        journey.settled.return_value = {}
        pending = {"operation": {"status": "needs_reconciliation"}, "ledger": [], "machines": []}

        with patch("journey.snapshot", return_value=pending), patch("workflow.http") as send:
            send.side_effect = [(409, {"error": {"kind": "conflict"}}, {}), (200, {}, {})]
            LnvpsJourney.restarted_order(journey)

        path = "/v1/operations/test-order/actions/resolve"
        reference = "lnvps-approval-test-order"
        self.assertEqual(send.call_args_list, [
            call(25507, "POST", path, dict(resolution="absent", operator_ref=reference),
                 "fixture", "lnvps-absent", headers=None),
            call(25507, "POST", path, dict(resolution="observed", operator_ref=reference, external_id="test-vm"),
                 "fixture", "lnvps-observed", headers=None),
        ])
