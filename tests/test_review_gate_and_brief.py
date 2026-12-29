import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.review_brief import STICKY_COMMENT_MARKER, render_markdown, render_terminal
from tokensafe.review_gate import evaluate_review, format_agent_loopback_message


class _FakeHTTPResp:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self, amt=None):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _init_repo(tmp: str) -> None:
    subprocess.run(["git", "-C", tmp, "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", tmp, "config", "user.email", "dev@tokensafe.test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", tmp, "config", "user.name", "Test"], check=True, capture_output=True)
    with open(os.path.join(tmp, "worker.py"), "w", encoding="utf-8") as fh:
        fh.write("def run():\n    return 1\n")
    subprocess.run(["git", "-C", tmp, "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", tmp, "commit", "-m", "init"], check=True, capture_output=True)


class TestReviewGateAndBrief(unittest.TestCase):
    def setUp(self):
        self._thome = tempfile.TemporaryDirectory()
        self._env_patch = patch.dict(os.environ, {"TOKENSAFE_HOME": self._thome.name})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._thome.cleanup()

    def test_license_required_blocks_eval(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("solo", {})):
                report = evaluate_review(tmp)
                self.assertFalse(report.allowed)
                self.assertIn("Team or Enterprise", report.access_error)

    def test_security_guard_blocks_and_escalates(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            # Dynamically construct test token pattern (>=24 chars after prefix) inside temp repo
            fake_tok = "sk_" + "live_" + "a1b2c3d4e5f6g7h8i9j0k1l2m3n4"
            with open(os.path.join(tmp, "worker.py"), "w", encoding="utf-8") as fh:
                fh.write(f"def run():\n    return '{fake_tok}'\n")
            with patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})):
                report = evaluate_review(tmp, run_critic=False)
                self.assertTrue(report.allowed)
                self.assertFalse(report.gate_passed)
                self.assertEqual(report.tier, "tier_2")
                self.assertTrue(any(f.severity == "blocker" for f in report.findings))
                loop_msg = format_agent_loopback_message(report)
                self.assertIn("worker.py", loop_msg)

    def test_optional_cloud_critic_and_brief_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            with open(os.path.join(tmp, "worker.py"), "w", encoding="utf-8") as fh:
                fh.write("def run():\n    return 2\n")

            critic_payload = {
                "success": True,
                "result": json.dumps([
                    {
                        "file": "worker.py",
                        "symbol": "run",
                        "line": 2,
                        "severity": "warning",
                        "category": "edge_case",
                        "quote": "    return 2",
                        "fix_hint": "Document return value change.",
                    }
                ]),
            }
            with (
                patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})),
                patch("tokensafe.license_manager.LicenseManager.get_active_license_key", return_value="TS2_FAKE_KEY"),
                patch("urllib.request.urlopen", return_value=_FakeHTTPResp(200, critic_payload)) as mock_open,
            ):
                report = evaluate_review(tmp, run_critic=True, include_bundle=True)
                self.assertTrue(report.allowed)
                self.assertEqual(report.critic_status, "cloud_ok")
                self.assertTrue(mock_open.called)
                req_obj = mock_open.call_args[0][0]
                sent = json.loads(req_obj.data.decode("utf-8"))
                self.assertTrue(req_obj.full_url.endswith("/api/review/critic"))
                self.assertNotIn("mode", sent)
                self.assertIsNotNone(report.critic_bundle)

                md = render_markdown(report)
                self.assertIn(STICKY_COMMENT_MARKER, md)
                self.assertIn("Blast Radius", md)
                self.assertIn("Proof of Verification", md)
                self.assertIn("Dry-Run ROI", md)

                term = render_terminal(report)
                self.assertIn("TokenSafe Review Gatekeeper", term)

    def _write_critic_policy(self, tmp, blocking):
        os.makedirs(os.path.join(tmp, ".tokensafe"), exist_ok=True)
        with open(os.path.join(tmp, ".tokensafe", "review.json"), "w", encoding="utf-8") as fh:
            json.dump({"semantic_critic": {"enabled": True, "blocking": blocking}}, fh)

    def _run(self, blocking):
        critic_payload = {
            "success": True,
            "result": json.dumps([{
                "file": "worker.py",
                "symbol": "run",
                "line": 2,
                "severity": "blocker",
                "category": "invariant",
                "quote": "    return 2",
                "fix_hint": "Restore the invariant.",
            }]),
        }
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            self._write_critic_policy(tmp, blocking)
            with open(os.path.join(tmp, "worker.py"), "w", encoding="utf-8") as fh:
                fh.write("def run():\n    return 2\n")
            with (
                patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})),
                patch("tokensafe.license_manager.LicenseManager.get_active_license_key", return_value="TS2_FAKE_KEY"),
                patch("urllib.request.urlopen", return_value=_FakeHTTPResp(200, critic_payload)),
            ):
                return evaluate_review(tmp, run_critic=True)

    def test_critic_findings_without_quoted_line_are_dropped(self):
        critic_payload = {
            "success": True,
            "result": json.dumps([
                {
                    "file": "worker.py",
                    "symbol": "run",
                    "line": 2,
                    "severity": "warning",
                    "category": "edge_case",
                    "quote": "    return 2",
                    "fix_hint": "Document return value change.",
                },
                {
                    "file": "worker.py",
                    "symbol": "run",
                    "line": 99,
                    "severity": "blocker",
                    "category": "invented",
                    "quote": "this line is not in the diff",
                    "fix_hint": "Drop this one.",
                },
            ]),
        }
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            with open(os.path.join(tmp, "worker.py"), "w", encoding="utf-8") as fh:
                fh.write("def run():\n    return 2\n")
            with (
                patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("team", {})),
                patch("tokensafe.license_manager.LicenseManager.get_active_license_key", return_value="TS2_FAKE_KEY"),
                patch("urllib.request.urlopen", return_value=_FakeHTTPResp(200, critic_payload)),
            ):
                report = evaluate_review(tmp, run_critic=True)
        self.assertTrue(report.gate_passed)
        self.assertEqual(report.critic_findings_dropped, 1)
        semantic = [f for f in report.findings if f.category == "semantic"]
        self.assertEqual(len(semantic), 1)
        self.assertEqual(semantic[0].quote, "    return 2")
        md = render_markdown(report)
        self.assertIn("return 2", md)
        self.assertIn("dropped", md)

    def test_critic_blocker_is_advisory_when_blocking_false(self):
        report = self._run(blocking=False)
        self.assertTrue(report.gate_passed)
        self.assertNotEqual(report.tier, "tier_2")
        self.assertTrue(any(f.severity == "blocker" and f.category == "semantic" for f in report.findings))

    def test_critic_blocker_blocks_when_blocking_true(self):
        report = self._run(blocking=True)
        self.assertFalse(report.gate_passed)
        self.assertEqual(report.tier, "tier_2")


if __name__ == "__main__":
    unittest.main()
