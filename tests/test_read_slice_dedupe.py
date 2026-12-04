"""Overlapping line slices must not re-deliver the same bytes.

The paidz session read one 1,700-line file as 17 overlapping windows (1-400,
401-800, 650-800, ...). Each call looked like new work; `_LAST_READ_WINDOWS`
already existed for edit autoscoping, so the read path now consults it.
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import tokensafe.mcp_server as mcp


class ReadSliceDedupeTest(unittest.TestCase):
    def setUp(self):
        # The quota verdict comes from the cloud ledger of this machine, and the
        # read path soft-degrades to raw chunks (no pointer dedupe) once it is
        # over the plan limit. Any interpreter where the stored licence does not
        # verify (a system python without cryptography>=42 reports tier "guest")
        # therefore fails these tests inside the full suite while they pass under
        # the managed venv — the assertion target was the quota, not the slicer.
        # These four cases are about slicing, so the verdict is stubbed.
        quota_ok = {"tier": "team", "max_tokens_monthly": 10_000_000, "is_quota_exceeded": False}
        patcher = patch.object(mcp.LicenseManager, "check_quota", return_value=quota_ok)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.ws = tempfile.mkdtemp(prefix="tokensafe_slices_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.path = os.path.join(self.ws, "big.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            for index in range(1, 301):
                handle.write(f"line_{index:04d} = {index}\n")
        patcher = patch.object(mcp, "_workspace_root", return_value=self.ws)
        patcher.start()
        self.addCleanup(patcher.stop)
        mcp._LAST_READ_WINDOWS.clear()
        mcp._READ_SNAPSHOTS.clear()
        self.addCleanup(mcp._LAST_READ_WINDOWS.clear)
        self.addCleanup(mcp._READ_SNAPSHOTS.clear)

    def _read(self, start, end, **extra):
        args = {"path": self.path, "start_line": start, "end_line": end}
        args.update(extra)
        return mcp.handle_tool_call("smart_read_file", args)["content"][0]["text"]

    def test_exact_repeat_is_a_pointer(self):
        first = self._read(1, 100)
        self.assertIn("line_0001", first)
        again = self._read(1, 100)
        self.assertIn("already delivered", again)
        self.assertIn("force_full=true", again)
        self.assertNotIn("line_0001", again)

    def test_most_overlap_returns_only_the_gap(self):
        self._read(1, 100)
        # 21-120 overlaps 1-100 by 80 of 100 requested lines.
        remainder = self._read(21, 120)
        self.assertIn("already delivered", remainder)
        self.assertIn("uncovered lines", remainder)
        self.assertIn("// --- L101-L120", remainder)
        self.assertIn("line_0101", remainder)
        self.assertNotIn("line_0021", remainder)

    def test_force_full_bypasses_the_pointer(self):
        self._read(1, 100)
        full = self._read(1, 100, force_full=True)
        self.assertIn("line_0001", full)
        self.assertNotIn("already delivered", full)

    def test_fourth_slice_adds_a_symbol_hint(self):
        self._read(1, 10)
        self._read(11, 20)
        self._read(21, 30)
        fourth = self._read(31, 40)
        self.assertIn("4 line slices", fourth)
        self.assertIn("symbol=", fourth)
        self.assertIn("targets=[...]", fourth)


if __name__ == "__main__":
    unittest.main()
