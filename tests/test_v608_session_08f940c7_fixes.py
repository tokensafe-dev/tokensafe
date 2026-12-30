"""Regression tests for v6.0.8 fixes from session 08f940c7 & 1ac1a742 audit."""
from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tokensafe import batch_editor, compaction_recovery, protocol_enforcement as pe
from tokensafe.mcp import _shared, read_tools
from tokensafe.metrics import MetricsTracker


class TestV608Session08f940c7Fixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_v608_")
        self._data_dir = os.path.join(self._tmp.name, "data")
        os.makedirs(self._data_dir, exist_ok=True)
        self._db_path = os.path.join(self._data_dir, "metrics.db")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self._data_dir,
                "TOKENSAFE_DB_PATH": self._db_path,
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
                "TOKENSAFE_MCP_ENFORCEMENT": "deny",
            },
            clear=False,
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_verify_allows_symlinked_node_modules_bin_and_blocks_escape(self) -> None:
        ws = os.path.join(self._tmp.name, "hive-web")
        bin_dir = os.path.join(ws, "node_modules", ".bin")
        pkg_dir = os.path.join(ws, "node_modules", "vitest")
        os.makedirs(bin_dir, exist_ok=True)
        os.makedirs(pkg_dir, exist_ok=True)
        real_vitest = os.path.join(pkg_dir, "vitest.mjs")
        with open(real_vitest, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env node\n")
        os.chmod(real_vitest, os.stat(real_vitest).st_mode | stat.S_IXUSR)
        sym_vitest = os.path.join(bin_dir, "vitest")
        os.symlink(real_vitest, sym_vitest)

        argv, err, code = batch_editor.validate_verify_command(f"{sym_vitest} run", base_dir=ws)
        self.assertIsNone(err)
        self.assertIsNone(code)
        self.assertEqual(argv, [sym_vitest, "run"])

        # A symlink inside node_modules/.bin pointing outside node_modules MUST stay blocked.
        outside = os.path.join(self._tmp.name, "evil_vitest")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho pwn\n")
        os.chmod(outside, os.stat(outside).st_mode | stat.S_IXUSR)
        bad_sym = os.path.join(bin_dir, "jest")
        os.symlink(outside, bad_sym)
        argv_b, err_b, code_b = batch_editor.validate_verify_command(f"{bad_sym}", base_dir=ws)
        self.assertIsNone(argv_b)
        self.assertEqual(code_b, "VERIFY_COMMAND_BLOCKED")
        self.assertIn("disallowed", err_b)

    def test_native_edit_fallback_after_two_json_parse_drops_and_clears_on_success(self) -> None:
        ws = os.path.join(self._tmp.name, "ws_fb")
        os.makedirs(ws, exist_ok=True)
        target = os.path.join(ws, "index.html")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("<html></html>\n")

        # Initially blocked in strict mode.
        v0 = pe.native_edit_verdict("edit_file", {"Path": target}, workspace=ws, session_id="s1")
        self.assertEqual(v0["decision"], "deny")

        # First json_parse drop still denies.
        self.assertEqual(pe.record_apply_edit_json_parse_fail(target), 1)
        v1 = pe.native_edit_verdict("edit_file", {"Path": target}, workspace=ws, session_id="s1")
        self.assertEqual(v1["decision"], "deny")

        # Second consecutive drop unlocks native edit_file fallback for this file only.
        self.assertEqual(pe.record_apply_edit_json_parse_fail(target), 2)
        v2 = pe.native_edit_verdict("edit_file", {"Path": target}, workspace=ws, session_id="s1")
        self.assertEqual(v2["decision"], "allow")

        other = os.path.join(ws, "other.ts")
        with open(other, "w", encoding="utf-8") as fh:
            fh.write("export const x = 1;\n")
        v_other = pe.native_edit_verdict("edit_file", {"Path": other}, workspace=ws, session_id="s1")
        self.assertEqual(v_other["decision"], "deny")

        # Clearing after successful apply_edits restores strict deny.
        pe.clear_apply_edit_json_parse_fail(target)
        self.assertFalse(pe.allow_native_edit_fallback(target))
        v3 = pe.native_edit_verdict("edit_file", {"Path": target}, workspace=ws, session_id="s-after-clear")
        self.assertEqual(v3["decision"], "deny")

    def test_pre_invocation_dedups_quota_autopilot_nudge_by_gear_change(self) -> None:
        from hooks import pre_invocation

        tr = MetricsTracker(self._db_path)
        try:
            sid = "conv-nudge-dedup"
            qa_g3 = MagicMock(enabled=True, gear=3, gear_name="Reserve Shield", handoff_threshold_tokens=24000, hud_line="G3")
            qa_g2 = MagicMock(enabled=True, gear=2, gear_name="Endurance", handoff_threshold_tokens=30000, hud_line="G2")
            payload = json.dumps({"conversationId": sid, "cwd": self._tmp.name, "invocationNum": 2, "lastUserInput": "hi"})

            def _run(qa_obj, text):
                p = json.dumps({"conversationId": sid, "cwd": self._tmp.name, "invocationNum": 2, "lastUserInput": text})
                out = io.StringIO()
                with patch("sys.stdin", io.StringIO(p)), \
                     patch("sys.stdout", out), \
                     patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_obj), \
                     patch("tokensafe.budget_warn.budget_warning", return_value={}), \
                     patch("tokensafe.budget_warn.cold_cache_warning", return_value={}):
                    pre_invocation.main()
                data = json.loads(out.getvalue() or "{}")
                return "\n".join(
                    s["systemMessage"]["systemMessage"]
                    for s in data.get("injectSteps", [])
                    if "systemMessage" in s
                )

            # First Gear 3 turn fires nudge.
            self.assertIn("Quota Autopilot Gear 3", _run(qa_g3, "first user turn"))
            # New user turn at SAME Gear 3 must NOT re-fire.
            self.assertNotIn("Quota Autopilot Gear 3", _run(qa_g3, "second user turn"))
            # Switching to Gear 2 fires immediately.
            self.assertIn("Quota Autopilot Gear 2", _run(qa_g2, "third user turn"))
        finally:
            tr.close()

    def test_slice_dedup_gear2_trims_15pct_overlap_and_early_symbol_hint(self) -> None:
        path = os.path.join(self._tmp.name, "main.ts")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(f"const line_{i} = {i};" for i in range(1, 201)))

        with _shared._LAST_READ_WINDOWS_LOCK:
            _shared._LAST_READ_WINDOWS.clear()
            _shared._READ_SNAPSHOTS.clear()
        _shared._remember_read_window(path, 50, 120)

        # Request 35..100 => overlap 50..100 = 51/66; test small overlap 35..150? Even better: 1..100 has 51/100;
        # specifically test ~20% overlap: cover 100..120 (21 lines), request 1..120 (120 lines) = 17.5%.
        with _shared._LAST_READ_WINDOWS_LOCK:
            _shared._LAST_READ_WINDOWS.clear()
            _shared._READ_SNAPSHOTS.clear()
        _shared._remember_read_window(path, 100, 120)

        qa_g1 = MagicMock(enabled=True, gear=1)
        qa_g2 = MagicMock(enabled=True, gear=2)
        with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g1):
            self.assertIsNone(_shared._slice_dedup_response(path, 1, 120))
        with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g2):
            deduped = _shared._slice_dedup_response(path, 1, 120)
            self.assertIsNotNone(deduped)
            assert deduped is not None
            self.assertIn("100-120", deduped)
            self.assertIn("const line_1 = 1;", deduped)
            self.assertNotIn("const line_110 = 110;", deduped)

        saved_counts = dict(read_tools._RAW_SLICE_COUNTS)
        saved_shown = set(read_tools._RAW_SLICE_HINT_SHOWN)
        saved_sym = set(read_tools._SYMBOL_USED_SESSIONS)
        read_tools._RAW_SLICE_COUNTS.clear()
        read_tools._RAW_SLICE_HINT_SHOWN.clear()
        read_tools._SYMBOL_USED_SESSIONS.clear()
        orig_fget = read_tools.fget
        try:
            def _fake_fget(name, fb):
                if name == "_mcp_session_id":
                    return lambda: "sess-g2-hint"
                return orig_fget(name, fb)

            with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=qa_g2), \
                 patch.object(read_tools, "fget", side_effect=_fake_fget):
                big_slice = "\n".join(f"const x_{i} = {i};" for i in range(130))
                tip = read_tools._raw_slice_symbol_hint(path, big_slice)
                self.assertIn("💡 Tip:", tip)
        finally:
            read_tools._RAW_SLICE_COUNTS.clear()
            read_tools._RAW_SLICE_COUNTS.update(saved_counts)
            read_tools._RAW_SLICE_HINT_SHOWN.clear()
            read_tools._RAW_SLICE_HINT_SHOWN.update(saved_shown)
            read_tools._SYMBOL_USED_SESSIONS.clear()
            read_tools._SYMBOL_USED_SESSIONS.update(saved_sym)

    def test_compaction_recovery_orientation_orders_files_by_recency(self) -> None:
        records = [
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": "/repo/aaa_old.py"}}]},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/bbb_old.py"}}]},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": "/repo/zzz_new.py"}}]},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/yyy_new.py"}}]},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": "/repo/mmm_latest.py"}}]},
        ]
        orient = compaction_recovery._orientation(records)
        files = orient.get("_files") or []
        self.assertEqual(files[:4], ["mmm_latest.py", "zzz_new.py", "aaa_old.py", "yyy_new.py"])


if __name__ == "__main__":
    unittest.main()
