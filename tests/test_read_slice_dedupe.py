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

    def test_the_fourth_slice_carries_no_symbol_hint(self):
        # The "consider symbol=... or targets=[...]" line fired 39 times in the
        # 2026-12-04 transcripts and converted nothing (v5.8.0 removed it).
        self._read(1, 10)
        self._read(11, 20)
        self._read(21, 30)
        fourth = self._read(31, 40)
        self.assertNotIn("consider symbol=", fourth)
        self.assertNotIn("targets=[...]", fourth)
        self.assertIn("line_0031 = 31", fourth)

class HostReadExactRepeatDedupeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_host_dedupe_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data_dir = os.path.join(self.tmp, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.data_dir,
                "TOKENSAFE_DB_PATH": os.path.join(self.data_dir, "metrics.db"),
                "TOKENSAFE_HOME": os.path.join(self.tmp, "home"),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = os.path.join(self.tmp, "big.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            for idx in range(1, 150):
                handle.write(f"line_{idx:04d} = {idx}\n")

    def test_exact_repeat_read_denied_with_hash_and_metric(self):
        from tokensafe.adapter_core import evaluate_cc_pre_tool_use
        from tokensafe.metrics import MetricsTracker
        from tokensafe.stash import retrieve_block
        payload = {
            "tool_name": "Read",
            "tool_input": {"file_path": self.path, "offset": 10, "limit": 40},
            "session_id": "s_dedupe_1",
            "cwd": self.tmp,
        }
        first = evaluate_cc_pre_tool_use(payload, agent="zcode")
        self.assertNotIn("permissionDecision", first.get("hookSpecificOutput") or {})

        second = evaluate_cc_pre_tool_use(payload, agent="zcode")
        out = second.get("hookSpecificOutput") or {}
        self.assertEqual(out.get("permissionDecision"), "deny")
        reason = out.get("permissionDecisionReason", "")
        self.assertIn("expand_ref #", reason)
        import re as _re
        m = _re.search(r"#([0-9a-f]{8})", reason)
        self.assertIsNotNone(m)
        restored = retrieve_block(m.group(1))
        self.assertIsNotNone(restored)
        self.assertIn("line_0010", restored)
        self.assertIn("line_0049", restored)
        self.assertNotIn("line_0050", restored)
        ev = MetricsTracker().get_last_event("s_dedupe_1", "READ_DEDUPE")
        self.assertIsNotNone(ev)

    def test_different_range_modified_file_and_kill_switch_allow(self):
        from tokensafe.adapter_core import evaluate_cc_pre_tool_use
        base = {"tool_name": "Read", "tool_input": {"file_path": self.path, "offset": 10, "limit": 40}, "session_id": "s_dedupe_2", "cwd": self.tmp}
        evaluate_cc_pre_tool_use(base, agent="zcode")
        diff_range = {"tool_name": "Read", "tool_input": {"file_path": self.path, "offset": 50, "limit": 40}, "session_id": "s_dedupe_2", "cwd": self.tmp}
        res_diff = evaluate_cc_pre_tool_use(diff_range, agent="zcode")
        self.assertNotEqual((res_diff.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny")
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write("line_0150 = 150\n")
        st = os.stat(self.path)
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        res_changed = evaluate_cc_pre_tool_use(base, agent="zcode")
        self.assertNotEqual((res_changed.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny")
        with patch.dict(os.environ, {"TOKENSAFE_READ_DEDUPE": "0"}):
            res_off = evaluate_cc_pre_tool_use(base, agent="zcode")
        self.assertNotEqual((res_off.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny")

if __name__ == "__main__":
    unittest.main()
