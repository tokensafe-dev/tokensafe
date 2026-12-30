import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.budget_warn import budget_warning
from tokensafe.mcp import _shared, protocol, read_tools
from tokensafe.metrics import MetricsTracker


class TestSession29536380Fixes(unittest.TestCase):
    def test_read_windows_persist_across_mcp_restart_and_invalidate_on_change(self):
        saved_data = os.environ.get("TOKENSAFE_DATA_DIR")
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(tmp, "tsdata")
            target = os.path.join(tmp, "sample.py")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("".join(f"line_{i} = {i}\n" for i in range(1, 121)))
            try:
                _shared._ensure_delivered_loaded()
                _shared._remember_read_window(target, 10, 40)
                _shared._flush_delivered_snapshot()

                # Simulate a fresh MCP server process after restart.
                with _shared._LAST_READ_WINDOWS_LOCK:
                    _shared._LAST_READ_WINDOWS.clear()
                    _shared._READ_SNAPSHOTS.clear()
                with _shared._DELIVERED_LOCK:
                    _shared._IN_PROCESS_DELIVERED.clear()
                    _shared._DELIVERED_SESSION_CACHE.clear()
                    _shared.gset("_DELIVERED_SESSION", "")
                    _shared.gset("_EPOCH_GEN", 0)

                covered, req = _shared._slice_coverage(target, 15, 35, include_global=False)
                self.assertEqual(req, 21)
                self.assertEqual(sum(hi - lo + 1 for lo, hi in covered), 21)

                # Modifying the file invalidates persisted read windows safely.
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write("changed = True\n")
                with _shared._LAST_READ_WINDOWS_LOCK:
                    _shared._LAST_READ_WINDOWS.clear()
                    _shared._READ_SNAPSHOTS.clear()
                with _shared._DELIVERED_LOCK:
                    _shared._IN_PROCESS_DELIVERED.clear()
                    _shared._DELIVERED_SESSION_CACHE.clear()
                    _shared.gset("_DELIVERED_SESSION", "")

                covered_after, _ = _shared._slice_coverage(target, 15, 35, include_global=False)
                self.assertEqual(covered_after, [])
            finally:
                if saved_data is None:
                    os.environ.pop("TOKENSAFE_DATA_DIR", None)
                else:
                    os.environ["TOKENSAFE_DATA_DIR"] = saved_data

    def test_budget_warning_resolves_model_window_from_transcript_when_model_omitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = os.path.join(tmp, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-helium-high",
                    "input_tokens": 170000,
                    "cache_read_tokens": 0,
                    "output_tokens": 200,
                }) + "\n")
            tracker = MetricsTracker(db_path=os.path.join(tmp, "metrics.db"))
            warn = budget_warning(tracker, "conv-gem", transcript_path=tp, agent="antigravity")
            self.assertTrue(warn.get("text"), warn)
            self.assertIn("window 1,000,000", warn["text"])
            self.assertIn("200,000", warn["text"])
            self.assertNotIn("window 200,000", warn["text"])

    def test_raw_slice_symbol_hint_fires_once_after_fourth_code_slice_and_skips_when_symbol_used(self):
        saved_counts = dict(read_tools._RAW_SLICE_COUNTS)
        saved_shown = set(read_tools._RAW_SLICE_HINT_SHOWN)
        saved_sym = set(read_tools._SYMBOL_USED_SESSIONS)
        read_tools._RAW_SLICE_COUNTS.clear()
        read_tools._RAW_SLICE_HINT_SHOWN.clear()
        read_tools._SYMBOL_USED_SESSIONS.clear()
        try:
            with tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ, {"TOKENSAFE_QUOTA_AUTOPILOT": "0"}, clear=False):
                path = os.path.join(tmp, "mod.py")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("def fn_a():\n    return 1\n\n" + "".join(f"x_{i} = {i}\n" for i in range(1, 80)))
                for idx in range(1, 6):
                    res = protocol.handle_tool_call(
                        "smart_read_file",
                        {"path": path, "start_line": idx, "end_line": idx + 2, "root": tmp},
                    )
                    txt = res["content"][0]["text"]
                    if idx == 4:
                        self.assertIn("💡 Tip:", txt)
                        self.assertIn("symbol=", txt)
                    else:
                        self.assertNotIn("💡 Tip:", txt)

                # Once symbol= is used in a session, raw slices emit no tip.
                read_tools._RAW_SLICE_COUNTS.clear()
                read_tools._RAW_SLICE_HINT_SHOWN.clear()
                read_tools._SYMBOL_USED_SESSIONS.clear()
                sym_res = protocol.handle_tool_call("smart_read_file", {"path": path, "symbol": "fn_a", "root": tmp})
                self.assertFalse(sym_res.get("isError"), sym_res)
                for idx in range(1, 5):
                    res = protocol.handle_tool_call(
                        "smart_read_file",
                        {"path": path, "start_line": idx + 10, "end_line": idx + 12, "root": tmp},
                    )
                    self.assertNotIn("💡 Tip:", res["content"][0]["text"])
        finally:
            read_tools._RAW_SLICE_COUNTS.clear()
            read_tools._RAW_SLICE_COUNTS.update(saved_counts)
            read_tools._RAW_SLICE_HINT_SHOWN.clear()
            read_tools._RAW_SLICE_HINT_SHOWN.update(saved_shown)
            read_tools._SYMBOL_USED_SESSIONS.clear()
            read_tools._SYMBOL_USED_SESSIONS.update(saved_sym)


if __name__ == "__main__":
    unittest.main()
