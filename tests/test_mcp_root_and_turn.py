"""Regression tests for multi-repo MCP root resolution and turn metrics."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import metrics as metrics_mod
from tokensafe.metrics import MetricsTracker
from tokensafe.scoped_search import ScopedSearch


class _EnvTest(unittest.TestCase):
    _KEYS = ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")

    def setUp(self):
        self._env_prev = {key: os.environ.get(key) for key in self._KEYS}
        self._tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = self._tmp_obj.name
        os.environ["TOKENSAFE_DATA_DIR"] = self.tmp
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()

    def tearDown(self):
        for key, value in self._env_prev.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        # A telemetry/background thread can still touch the data dir during
        # cleanup; a best-effort rmtree keeps the suite deterministic.
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _repo(self, name: str) -> str:
        path = os.path.join(self.tmp, name)
        os.makedirs(path, exist_ok=True)
        return path


class TestListDirRoot(_EnvTest):
    def test_list_dir_honors_root_argument(self):
        from tokensafe import mcp_server
        server_root = self._repo("server")
        target = self._repo("target")
        os.makedirs(os.path.join(target, "sub"))
        with open(os.path.join(target, "sub", "needle.txt"), "w") as f:
            f.write("x")
        with patch("tokensafe.mcp_server._workspace_root", return_value=server_root):
            res = mcp_server._dispatch_tool_call(
                "list_dir", {"path": "sub", "root": target, "depth": 2}
            )
        self.assertFalse(res.get("isError"), res)
        self.assertIn("needle.txt", res["content"][0]["text"])

    def test_repo_map_tree_with_root_and_relative_path(self):
        from tokensafe import mcp_server
        server_root = self._repo("server")
        target = self._repo("target")
        os.makedirs(os.path.join(target, "sub"))
        with open(os.path.join(target, "sub", "needle.txt"), "w") as f:
            f.write("x")
        with patch("tokensafe.mcp_server._workspace_root", return_value=server_root):
            res = mcp_server._dispatch_tool_call(
                "repo_map", {"view": "tree", "path": "sub", "root": target, "depth": 2}
            )
        self.assertFalse(res.get("isError"), res)
        self.assertIn("needle.txt", res["content"][0]["text"])


class TestTurnRootFallback(_EnvTest):
    def test_fallback_to_latest_turn_from_another_root(self):
        root_a = self._repo("repo-a")
        root_b = self._repo("repo-b")
        tr = MetricsTracker()
        tr.record_event("convA", "TURN_START", 0, 0, {"root": root_a})
        tr.record_event("convA", "PROMPT", 1000, 600, measurement="measured")
        tr.record_event("mcp:x", "TOOL_CALL", 0, 0, {"tool": "scoped_search"})

        turn = tr.get_turn_summary(root=root_b, session_id="mcp:x")
        self.assertEqual(turn["basis"], "measured")
        self.assertEqual(turn["saved_tokens"], 0)
        self.assertEqual(turn["steps"], 1)
        self.assertTrue(turn["root_fallback"])
        self.assertEqual(os.path.realpath(turn["turn_root"]), os.path.realpath(root_a))
        self.assertIn("root_fallback=true", turn["note"])
        self.assertIn("+0 measured | 1 steps", turn["footer"])
        self.assertIn("Lifetime", turn["footer"])

    def test_no_turn_at_all_stays_unknown_with_hint(self):
        tr = MetricsTracker()
        turn = tr.get_turn_summary(root=self._repo("repo-c"))
        self.assertEqual(turn["basis"], "unknown")
        self.assertFalse(turn["root_fallback"])
        self.assertIn("Pass root=", turn["note"])
        self.assertIn("turn boundary unknown", turn["footer"])
        self.assertNotIn("no TokenSafe calls this turn", turn["footer"])
        self.assertRegex(turn["footer"], r"Lifetime [\d.,]+[KMB]? measured")

    def test_measured_zero_still_has_a_numeric_total(self):
        root = self._repo("repo-zero")
        tr = MetricsTracker()
        tr.record_event("convA", "TURN_START", 0, 0, {"root": root})
        tr.record_event("mcp:x", "TOOL_CALL", 0, 0, {"tool": "oumv"})
        turn = tr.get_turn_summary(root=root, session_id="mcp:x")
        self.assertEqual(turn["basis"], "measured")
        self.assertIn("+0 measured | 1 steps", turn["footer"])
        self.assertRegex(turn["footer"], r"Lifetime [\d.,]+[KMB]? measured")

    def test_recent_turn_root_lookup_and_exclusion(self):
        root_a = self._repo("repo-a")
        tr = MetricsTracker()
        tr.record_event("convA", "TURN_START", 0, 0, {"root": root_a})
        self.assertEqual(os.path.realpath(tr.get_recent_turn_start_root()), os.path.realpath(root_a))
        self.assertEqual(tr.get_recent_turn_start_root(exclude_root=root_a), "")

    def test_turn_action_accepts_explicit_root(self):
        from tokensafe import mcp_server
        root_a = self._repo("repo-a")
        root_b = self._repo("repo-b")
        tr = MetricsTracker()
        tr.record_event("convA", "TURN_START", 0, 0, {"root": root_a})
        tr.record_event("convA", "PROMPT", 100, 40, measurement="measured")
        with patch("tokensafe.mcp_server._workspace_root", return_value=self._repo("server")):
            res = mcp_server.handle_tool_call(
                "session_context", {"action": "turn", "root": root_b}
            )
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(os.path.realpath(payload["root"]), os.path.realpath(root_b))
        # An explicit root alone must not borrow another conversation's turn.
        self.assertFalse(payload["root_fallback"])
        self.assertFalse(payload["boundary_known"])
        self.assertTrue(payload["mcp_shared"])
        self.assertIn("turn boundary unknown", payload["footer"])


class TestScopedSearchWrongRootRescue(_EnvTest):
    def test_zero_match_retries_in_recent_hook_workspace(self):
        from tokensafe import mcp_server
        server_root = self._repo("server-root")
        hook_root = self._repo("hook-root")
        os.makedirs(os.path.join(server_root, "src"))
        os.makedirs(os.path.join(hook_root, "src"))
        with open(os.path.join(server_root, "src", "other.ts"), "w") as f:
            f.write("nothing to see\n")
        with open(os.path.join(hook_root, "src", "needle.ts"), "w") as f:
            f.write("export const needle = 1\n")
        MetricsTracker().record_event("convA", "TURN_START", 0, 0, {"root": hook_root})

        with patch("tokensafe.mcp_server._workspace_root", return_value=server_root):
            res = mcp_server._dispatch_tool_call(
                "scoped_search", {"query": "needle", "path": "."}
            )
        self.assertFalse(res.get("isError"), res)
        text = res["content"][0]["text"]
        self.assertIn("retried in the recent hook workspace", text)
        self.assertIn("needle.ts", text)

    def test_zero_match_without_live_hook_root_adds_root_hint(self):
        from tokensafe import mcp_server
        server_root = self._repo("server-root")
        os.makedirs(os.path.join(server_root, "src"))
        with open(os.path.join(server_root, "src", "other.ts"), "w") as f:
            f.write("nothing to see\n")
        with patch("tokensafe.mcp_server._workspace_root", return_value=server_root):
            res = mcp_server._dispatch_tool_call(
                "scoped_search", {"query": "needle", "path": "."}
            )
        text = res["content"][0]["text"]
        self.assertIn("pass root='/abs/repo'", text)


class TestPartialCoverageWarning(unittest.TestCase):
    def test_partial_warning_precedes_hits(self):
        md = ScopedSearch._render_markdown(
            query="q",
            matches=[{"file": "a.py", "line": 1, "text": "q"}],
            total_scanned_files=2500,
            timed_out=False,
            max_results=25,
            root_dir="/repo",
            total_files=5000,
            stopped_reason="file_budget",
            coverage_complete=False,
            max_scanned_files=2500,
        )
        lines = md.splitlines()
        self.assertIn("Partial scan", lines[1])
        self.assertIn("2,500/5,000", lines[1])
        self.assertIn("narrower `project_path`", lines[1])


if __name__ == "__main__":
    unittest.main()
