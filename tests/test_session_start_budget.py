"""Tests for consolidated SessionStart brief & non-blocking cold graph warm."""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)


class TestSessionStartBudget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        open(os.path.join(self.tmp.name, ".git"), "w").close()
        with open(os.path.join(self.tmp.name, "package.json"), "w", encoding="utf-8") as fh:
            json.dump({"dependencies": {"react": "^18.3.1", "vite": "^5.4.0"}}, fh)

    def test_antigravity_session_start_no_duplicate_matrix_and_no_sync_cold_scan(self):
        from hooks import session_start

        payload = {"conversationId": "ss-budget-1", "workspacePaths": [self.tmp.name]}
        with patch("tokensafe.graph_engine.GraphEngine.get_cached", return_value=None), \
             patch("tokensafe.graph_engine.GraphEngine.get_instance", side_effect=AssertionError("sync cold scan")), \
             patch("tokensafe.startup_warm.warm_async", return_value=True) as mock_warm, \
             patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False}), \
             patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"), \
             patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            session_start.main()

        raw = out.getvalue()
        self.assertIn("[TokenSafe OUMV routing brief]", raw)
        self.assertNotIn("[TokenSafe OUMV Workspace Matrix", raw)
        self.assertIn("Graph index warming in background", raw)
        mock_warm.assert_called_once()

    def test_claude_session_start_skips_sync_cold_scan(self):
        from hooks.claude_code_hook import handle

        with patch("tokensafe.graph_engine.GraphEngine.get_cached", return_value=None), \
             patch("tokensafe.graph_engine.GraphEngine.get_instance", side_effect=AssertionError("sync cold scan")), \
             patch("tokensafe.startup_warm.warm_async", return_value=True), \
             patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False}), \
             patch("tokensafe.version_checker.VersionChecker.notify_os_update_background"):
            res = handle("SessionStart", {"cwd": self.tmp.name, "session_id": "cc-budget-1"})

        ctx = res["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[TokenSafe OUMV routing brief]", ctx)
        self.assertIn("Graph index warming in background", ctx)


if __name__ == "__main__":
    unittest.main()
