"""Wave G of the 2026-12-11 MCP audit: session_context answers.

- `budget` passed `transcript_path` straight through, so a directory, a missing
  file and no argument produced the identical payload with no hint that the
  measurement had fallen back to an estimate.
- `turn` reported the version the importing module saw on disk, not the engine
  the serving process loaded: a host started before an update kept answering
  with the old number.
- `prune` without `transcript_path` failed with a bare "missing required",
  although the consolidated schema never marks it required.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe import mcp_status


class _Base(unittest.TestCase):
    def setUp(self):
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        patcher = patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, **args):
        res = mcp.handle_tool_call("session_context", args)
        text = "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )
        return bool(res.get("isError")), text

    def payload(self, **args):
        is_error, text = self.call(**args)
        try:
            return is_error, json.loads(text)
        except ValueError:
            return is_error, {}


class BudgetTranscriptTest(_Base):
    def test_a_missing_transcript_is_named(self):
        is_error, data = self.payload(action="budget", transcript_path="/nonexistent/x.jsonl")
        self.assertFalse(is_error)
        self.assertIn("does not exist", data.get("transcript_note", ""))

    def test_a_directory_is_rejected_with_a_reason(self):
        folder = tempfile.mkdtemp(prefix="ts_waveg_")
        self.addCleanup(os.rmdir, folder)
        is_error, data = self.payload(action="budget", transcript_path=folder)
        self.assertFalse(is_error)
        self.assertIn("is a directory", data.get("transcript_note", ""))

    def test_an_estimate_says_so(self):
        is_error, data = self.payload(action="budget")
        self.assertFalse(is_error)
        if data.get("measurement") != "measured":
            self.assertIn("estimate", data.get("measurement_note", ""))


class TurnVersionTest(_Base):
    def test_the_serving_version_wins(self):
        with patch.object(mcp_status, "serving_version", return_value="9.9.9"):
            is_error, data = self.payload(action="turn")
        self.assertFalse(is_error)
        self.assertEqual(data.get("server_version"), "9.9.9")

    def test_serving_version_reads_this_process_record(self):
        tmp = tempfile.mkdtemp(prefix="ts_mcpstatus_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        with patch.object(mcp_status, "_dir", return_value=tmp):
            mcp_status.register("8.8.8", os.getcwd())
            self.assertEqual(mcp_status.serving_version(), "8.8.8")

    def test_a_missing_record_is_empty_not_an_error(self):
        tmp = tempfile.mkdtemp(prefix="ts_mcpstatus_empty_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        with patch.object(mcp_status, "_dir", return_value=tmp):
            self.assertEqual(mcp_status.serving_version(), "")


class PruneArgumentTest(_Base):
    def test_prune_without_a_path_names_the_argument(self):
        with patch.object(mcp, "_HOST_CONVERSATION") as conversation:
            conversation.get.return_value = ("", False)
            is_error, text = self.call(action="prune")
        self.assertTrue(is_error, text)
        self.assertIn("transcript_path", text)
        self.assertIn("action='prune'", text)


if __name__ == "__main__":
    unittest.main()
