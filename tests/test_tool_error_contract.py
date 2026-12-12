"""Tests for the caller-fixable _input_error contract vs _fallback_error."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import tokensafe.mcp_server as mcp  # noqa: E402


class ToolErrorContractTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_err_contract_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.sample = os.path.join(self.ws, "app.py")
        with open(self.sample, "w", encoding="utf-8") as handle:
            handle.write("def hello():\n    return 1\n")
        p = patch.object(mcp, "_workspace_root", return_value=self.ws)
        p.start()
        self.addCleanup(p.stop)

    def _assert_input_error(self, res, tool_name):
        self.assertTrue(res.get("isError"), res)
        text = res["content"][0]["text"]
        self.assertIn(f"✖ {tool_name}:", text)
        self.assertIn("Fix:", text)
        self.assertNotIn("Try an alternative approach", text)
        self.assertNotIn("fall back to standard", text)
        return text

    def test_input_error_helper_format(self):
        res = mcp._input_error(
            "apply_edits",
            "missing edits",
            fix="pass edits",
            example={"edits": []},
        )
        text = self._assert_input_error(res, "apply_edits")
        self.assertIn('Retry with: {"edits": []}', text)

    def test_apply_edits_missing_edits_and_path_use_input_error(self):
        res1 = mcp.handle_tool_call("apply_edits", {"cwd": self.ws})
        t1 = self._assert_input_error(res1, "apply_edits")
        self.assertIn("Retry with:", t1)

        res2 = mcp.handle_tool_call(
            "apply_edits",
            {"cwd": self.ws, "edits": [{"hunks": [{"target": "a", "replacement": ["b"]}]}]},
        )
        t2 = self._assert_input_error(res2, "apply_edits")
        self.assertIn("edits[0].path is required", t2)
        self.assertIn("Retry with:", t2)

    def test_apply_edits_prints_top_level_error_when_failed_count_is_zero(self):
        fake_res = {
            "success": False,
            "error": "Edits list must be a non-empty array of file edit objects.",
            "applied_count": 0,
            "applied_files": [],
            "failed_count": 0,
            "failed_files": [],
        }
        with patch("tokensafe.batch_editor.execute_batch_edits", return_value=fake_res):
            res = mcp.handle_tool_call(
                "apply_edits",
                {
                    "cwd": self.ws,
                    "edits": [{"path": "app.py", "hunks": [{"target": "return 1", "replacement": ["return 2"]}]}],
                },
            )
        self.assertTrue(res.get("isError"), res)
        text = res["content"][0]["text"]
        self.assertIn("Edits list must be a non-empty array", text)
        self.assertNotIn("(0 error(s))", text)

    def test_scoped_search_and_batch_search_input_errors(self):
        r1 = mcp.handle_tool_call("scoped_search", {"cwd": self.ws})
        self._assert_input_error(r1, "scoped_search")

        r2 = mcp.handle_tool_call("scoped_search", {"query": "hello", "cwd": "/no/such/dir/xyz123"})
        self._assert_input_error(r2, "scoped_search")

        r3 = mcp.handle_tool_call("batch_search", {"cwd": self.ws})
        self._assert_input_error(r3, "batch_search")

        r4 = mcp.handle_tool_call(
            "batch_search",
            {"root": self.ws, "queries": [{"pattern": "hello", "path": "../outside"}]},
        )
        self._assert_input_error(r4, "batch_search")

    def test_smart_read_file_list_dir_and_repo_map_input_errors(self):
        r1 = mcp.handle_tool_call("smart_read_file", {"path": "app.py", "start_line": "bad"})
        self._assert_input_error(r1, "smart_read_file")

        r2 = mcp.handle_tool_call("smart_read_file", {"path": "app.py", "end_line": 0})
        self._assert_input_error(r2, "smart_read_file")

        r3 = mcp.handle_tool_call("smart_read_file", {"targets": []})
        self._assert_input_error(r3, "smart_read_file")

        r4 = mcp.handle_tool_call("list_dir", {})
        self._assert_input_error(r4, "list_dir")

        r5 = mcp.handle_tool_call("list_dir", {"path": "nope", "project_path": self.ws})
        self._assert_input_error(r5, "list_dir")

        r6 = mcp.handle_tool_call("repo_map", {"view": "bogus"})
        self._assert_input_error(r6, "repo_map")

        r7 = mcp.handle_tool_call("repo_map", {"view": "importers"})
        self._assert_input_error(r7, "repo_map")

    def test_unexpected_exception_still_uses_fallback_error(self):
        with patch("tokensafe.mcp_server._dispatch_tool_call", side_effect=RuntimeError("boom")):
            res = mcp.handle_tool_call("list_dir", {"path": "."})
        self.assertTrue(res.get("isError"))
        self.assertIn("Try an alternative approach", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
