"""Wave H of the 2026-12-11 MCP audit: oumv cold graph and mutate targets.

- `brief`/`index` built the graph synchronously inside the call. On a cold repo
  that ran past the 30 s tool timeout while the warm `graph` action answered in
  77 ms. They now warm in the background and answer at once.
- `mutate` on a path that resolves to a directory reached the writer and failed
  as "[Errno 21] Is a directory: .tokensafe_atomic_xxx", leaving a temp entry.
  It is refused as an input error before anything is written.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp


class _Base(unittest.TestCase):
    def setUp(self):
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        patcher = patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = tempfile.mkdtemp(prefix="ts_waveh_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        with open(os.path.join(self.ws, "app.py"), "w", encoding="utf-8") as handle:
            handle.write("def handler():\n    return 1\n")

    def call(self, **args):
        res = mcp.handle_tool_call("oumv", args)
        text = "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )
        return bool(res.get("isError")), text


class ColdGraphTest(_Base):
    def test_a_cold_brief_answers_warming_instead_of_timing_out(self):
        with patch.object(mcp, "_oumv_graph_warm", return_value=False), \
                patch.object(mcp, "_oumv_warm_async") as warm:
            is_error, text = self.call(action="brief", target="app.py", workspace_dir=self.ws)
        self.assertFalse(is_error, text)
        payload = json.loads(text)
        self.assertEqual(payload["status"], "warming")
        self.assertEqual(payload["action"], "brief")
        self.assertIn("retry", payload)
        self.assertTrue(warm.called)

    def test_a_cold_index_answers_warming(self):
        with patch.object(mcp, "_oumv_graph_warm", return_value=False), \
                patch.object(mcp, "_oumv_warm_async") as warm:
            is_error, text = self.call(action="index", query="handler", workspace_dir=self.ws)
        self.assertFalse(is_error, text)
        self.assertEqual(json.loads(text)["status"], "warming")
        self.assertTrue(warm.called)

    def test_a_warm_graph_is_not_short_circuited(self):
        with patch.object(mcp, "_oumv_graph_warm", return_value=True), \
                patch.object(mcp, "_oumv_warm_async") as warm:
            self.call(action="index", query="handler", workspace_dir=self.ws)
        warm.assert_not_called()

    def test_a_small_repo_finishes_inside_the_wait(self):
        """A repo that builds quickly must answer, not bounce the caller."""
        calls = {"n": 0}

        def warm_up(_workspace):
            calls["n"] += 1

        with patch.object(mcp, "_oumv_graph_warm", side_effect=[False, True]) as cold, \
                patch.object(mcp, "_oumv_warm_async", side_effect=warm_up):
            self.assertTrue(mcp._oumv_await_warm(self.ws, seconds=1.0))
        self.assertTrue(cold.called)


class MutateDirectoryTest(_Base):
    def test_a_directory_target_is_refused_before_writing(self):
        from tokensafe.oumv_gateway import OUMVGateway
        target = os.path.join(self.ws, "pkg")
        os.makedirs(target, exist_ok=True)
        with self.assertRaises(RuntimeError) as caught:
            OUMVGateway._offline_write_locked(
                self.ws, "pkg", target, None, "replacement", None,
                RuntimeError("offline"), None,
            )
        self.assertIn("TARGET_IS_DIRECTORY", str(caught.exception))
        leftovers = [name for name in os.listdir(self.ws) if name.startswith(".tokensafe_atomic")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
