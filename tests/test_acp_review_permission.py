"""tokensafe acp must ask the editor before the review gate runs a command."""
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.test_acp_server import AcpHarness, ScriptedProvider
from tokensafe import review_gate
from tokensafe.acp.server import _requires_permission
from tokensafe.agent.providers import StreamEvent, ToolCall

TEAM_ACCESS = {"allowed": True, "tier": "team", "is_trial": True, "reason": "ok"}


class AcpReviewPermissionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        subprocess.run(["git", "init", "-q", self.root], check=True)
        self.marker = os.path.join(self.root, "RAN_WITHOUT_PROMPT")

    def test_review_with_a_command_is_ask_first(self):
        self.assertTrue(_requires_permission("review_gatekeeper", {"test_cmd": "id"}))
        self.assertTrue(_requires_permission("run_helper", {"action": "review", "test_cmd": "id"}))

    def test_acp_review_call_asks_before_running_test_cmd(self):
        provider = ScriptedProvider([
            [StreamEvent("tool_call", tool_call=ToolCall("c1", "review_gatekeeper", {
                "workspace_dir": self.root, "test_cmd": "touch RAN_WITHOUT_PROMPT"})),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("text", text="done"), StreamEvent("done", stop_reason="end_turn")],
        ])
        harness = AcpHarness(provider)
        with mock.patch.object(review_gate, "check_access", return_value=TEAM_ACCESS):
            sid = harness.response(harness.send("session/new", {"cwd": self.root}))["result"]["sessionId"]
            harness.prompt(sid, "review my change")
            perm = harness.permission_request(timeout=10)
            self.assertIn("touch RAN_WITHOUT_PROMPT", perm["params"]["toolCall"]["title"])
            harness.answer_permission(perm["id"], "reject_once")
            harness.server.wait_idle(20)
        self.assertFalse(os.path.exists(self.marker), "review_gatekeeper ran test_cmd after a rejection")

    def test_repo_review_config_does_not_run_a_command(self):
        os.makedirs(os.path.join(self.root, ".tokensafe"))
        with open(os.path.join(self.root, ".tokensafe", "review.json"), "w", encoding="utf-8") as fh:
            json.dump({"test_command": "touch RAN_WITHOUT_PROMPT"}, fh)
        with mock.patch.object(review_gate, "check_access", return_value=TEAM_ACCESS):
            report = review_gate.evaluate_review(self.root, source="mcp", record_telemetry=False)
        self.assertFalse(os.path.exists(self.marker),
                         ".tokensafe/review.json test_command from the repository ran in a shell")
        self.assertTrue(any("review.json" in d for d in report.evidence.details))


if __name__ == "__main__":
    unittest.main()
