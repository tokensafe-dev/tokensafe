"""apply_edits must not replace raw lines the model never received."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp


class ApplyEditsCoverageTest(unittest.TestCase):
    def setUp(self):
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        patcher = patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = tempfile.mkdtemp(prefix="ts_apply_coverage_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        patcher = patch.object(mcp, "_workspace_root", return_value=self.ws)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = os.path.join(self.ws, "app.txt")
        with open(self.path, "w", encoding="utf-8") as handle:
            for index in range(1, 101):
                handle.write(f"line {index:03d}\n")
        mcp._LAST_READ_WINDOWS.clear()
        mcp._READ_SNAPSHOTS.clear()
        self.addCleanup(mcp._LAST_READ_WINDOWS.clear)
        self.addCleanup(mcp._READ_SNAPSHOTS.clear)

    def _edit(self, start, end, **extra):
        args = {
            "root": self.ws,
            "verify": "off",
            "edits": [{
                "path": "app.txt",
                "hunks": [{"start_line": start, "end_line": end,
                           "replacement": [f"replaced {start}-{end}"]}],
            }],
        }
        args.update(extra)
        res = mcp.handle_tool_call("apply_edits", args)
        return res, "".join(
            part.get("text", "") for part in (res.get("content") or [])
            if isinstance(part, dict)
        )

    def test_targetless_hunk_on_unread_range_is_blocked(self):
        res, text = self._edit(10, 12)
        self.assertIn("only 0 of 3 were delivered", text)
        self.assertIn("allow_unread_range=true", text)
        with open(self.path, encoding="utf-8") as handle:
            self.assertIn("line 010", handle.read())

    def test_read_range_then_edit_succeeds(self):
        read = mcp.handle_tool_call(
            "smart_read_file",
            {"path": self.path, "start_line": 10, "end_line": 12},
        )
        self.assertNotIn("isError", read, read)
        res, text = self._edit(10, 12)
        self.assertNotIn("only 0 of 3", text)
        with open(self.path, encoding="utf-8") as handle:
            self.assertIn("replaced 10-12", handle.read())

    def test_allow_unread_range_override(self):
        res, text = self._edit(50, 52, allow_unread_range=True)
        self.assertNotIn("only 0 of 3", text)
        with open(self.path, encoding="utf-8") as handle:
            self.assertIn("replaced 50-52", handle.read())


if __name__ == "__main__":
    unittest.main()
