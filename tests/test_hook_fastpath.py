"""Hook fast paths: reads must not write, and search tools skip quota work.

The 110 ms baseline is dominated by interpreter start plus imports, but the
structural costs are real: a memory read used to create ``.tokensafe`` and edit
``.gitignore``, every verified license paid Ed25519 again in a fresh process,
and every search tool paid tracker/quota work it never used.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from src.license_manager import LicenseManager
from src.mistakes import MistakesLedger

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class HookFastPathTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_fast_ws_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_fast_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_listing_mistakes_does_not_create_project_state(self):
        self.assertEqual(MistakesLedger.list_mistakes(project_root=self.ws), [])
        self.assertFalse(os.path.exists(os.path.join(self.ws, ".tokensafe")))
        self.assertFalse(os.path.exists(os.path.join(self.ws, ".gitignore")))

    def test_recording_a_failure_still_creates_the_ledger(self):
        MistakesLedger.record_failure(
            summary="Command failed (exit 1): pytest -q",
            source="command_failure",
            project_root=self.ws,
        )
        self.assertTrue(os.path.exists(os.path.join(self.ws, ".tokensafe", "mistakes.jsonl")))
        entries = MistakesLedger.list_mistakes(project_root=self.ws)
        self.assertEqual(len(entries), 1)

    def test_a_verified_license_is_reused_across_processes(self):
        payload = json.dumps({"tier": "solo", "expires_at": int(time.time()) + 3600}).encode()
        import base64

        b64 = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        key = f"TS2.{b64}.{base64.urlsafe_b64encode(b'sig').decode().rstrip('=')}"

        with patch("src.license_manager._ed25519_verify_bytes", return_value=True):
            ok1, _p1, reason1 = LicenseManager.validate_license(key)
            # A hook is a fresh interpreter: drop the in-process memo to exercise
            # the cross-process cache the same way the next tool call would.
            LicenseManager._VALIDATION_CACHE.clear()
            ok2, _p2, reason2 = LicenseManager.validate_license(key)

        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertNotIn("disk cache", reason1)
        self.assertIn("disk cache", reason2)

    def test_a_search_tool_short_circuits_before_quota(self):
        sys.path.insert(0, ROOT)
        import hooks.pre_tool_use as hook

        payload = {
            "toolCall": {"name": "grep_search", "args": {"Query": "x"}},
            "conversationId": "fastpath-test",
            "workspacePaths": [self.ws],
            "cwd": self.ws,
        }
        with patch.object(hook.LicenseManager, "check_quota", side_effect=AssertionError("quota consulted")):
            result = hook._handle(payload)
        self.assertEqual(result, {"decision": "allow"})

    def test_pre_invocation_does_not_import_the_agent_kernel_at_module_level(self):
        code = (
            "import sys; import hooks.pre_invocation; "
            "print('agent.context' in ' '.join(sys.modules))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "False", "agent kernel must be a lazy import")


if __name__ == "__main__":
    unittest.main()
