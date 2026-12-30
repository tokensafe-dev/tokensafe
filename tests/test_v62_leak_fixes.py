"""Regression tests for v6.2 live leak & telemetry fixes."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tokensafe import compaction_recovery as recovery
from tokensafe import review_policy
from tokensafe.mcp import _shared, read_tools
from tokensafe.metrics import MetricsTracker


class TestV62LeakFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_env = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp.name

    def tearDown(self) -> None:
        if self._orig_env is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_env
        self._tmp.cleanup()

    def test_consume_digest_dedups_context_drop_for_same_checkpoint(self) -> None:
        tr = os.path.join(self._tmp.name, "session.jsonl")
        with open(tr, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "fix bug"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "working"}}) + "\n")

        fake_tracker = MagicMock()
        fake_tracker.get_last_event.return_value = {
            "details": json.dumps({"boundary_step": 1099, "reason": "checkpoint"})
        }
        recovery.mark_pending("sess-dup", tr, agent="antigravity", reason="context_drop")
        with patch.object(recovery, "_latest_checkpoint_step", return_value=1099), \
             patch("tokensafe.metrics.MetricsTracker", return_value=fake_tracker):
            self.assertIsNone(recovery.consume_digest("sess-dup", tr, "antigravity"))

        # Newer checkpoint must still fire even if reason is context_drop.
        fake_tracker.get_last_event.return_value = {
            "details": json.dumps({"boundary_step": 1099, "reason": "checkpoint"})
        }
        recovery.mark_pending("sess-dup", tr, agent="antigravity", reason="context_drop")
        with patch.object(recovery, "_latest_checkpoint_step", return_value=1200), \
             patch.object(recovery, "_build_digest", return_value=("RESTORE", {"decisions": 0})), \
             patch("tokensafe.metrics.MetricsTracker", return_value=fake_tracker):
            self.assertEqual(recovery.consume_digest("sess-dup", tr, "antigravity"), "RESTORE")

    def test_apply_edit_miss_kind_classifies_real_errors(self) -> None:
        cases = [
            ("Hunk #1 is not a valid dictionary (received null)", "json_parse"),
            ("'hunks' arrived as a string, not an array", "json_parse"),
            ("CONFLICT_DETECTED: expected_version mismatch", "conflict"),
            ("TokenSafe Output Guard: 'create'+overwrite re-emits ~90%", "overwrite_guard"),
            ("TokenSafe Security Guard blocked edit: secret", "security_guard"),
            ("File 'x.py' already exists. Set 'overwrite: true'", "exists"),
            ("Must specify either 'create' string or non-empty 'hunks' array.", "bad_schema"),
            ("Hunk #1 needs 'replacement' and either 'target' or ...", "bad_schema"),
            ("start_line out of range", "bad_range"),
            ("No such file: foo.py", "missing_file"),
            ("target not found in foo.py", "not_found"),
            ("whitespace_only mismatch", "whitespace_only"),
            ("content_differs at L10", "content_differs"),
            ("target occurs 3 places", "ambiguous"),
            ("something completely unexpected", "other"),
        ]
        for msg, expected in cases:
            self.assertEqual(_shared._apply_edit_miss_kind(msg), expected, msg=msg)

    def test_slice_dedup_gear_aware_gap_and_single_bound(self) -> None:
        path = os.path.join(self._tmp.name, "big.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(f"line_{i} = {i}" for i in range(1, 121)))

        with _shared._LAST_READ_WINDOWS_LOCK:
            _shared._LAST_READ_WINDOWS.clear()
            _shared._READ_SNAPSHOTS.clear()
        _shared._remember_read_window(path, 20, 50)  # 31 lines covered

        # Request 1..74 => 31/74 = 41.9% coverage.
        fake_g0 = MagicMock(enabled=True, gear=0)
        with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=fake_g0):
            self.assertIsNone(_shared._slice_dedup_response(path, 1, 74))

        fake_g2 = MagicMock(enabled=True, gear=2)
        with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=fake_g2):
            deduped = _shared._slice_dedup_response(path, 1, 74)
            self.assertIsNotNone(deduped)
            assert deduped is not None
            self.assertIn("20-50", deduped)
            self.assertIn("returning only the uncovered lines", deduped)
            self.assertIn("line_1 = 1", deduped)
            self.assertIn("line_74 = 74", deduped)
            self.assertNotIn("line_35 = 35", deduped)

            # Single-bound end_line (start=None) also deduplicates cleanly.
            _shared._remember_read_window(path, 1, 50)
            ptr = _shared._slice_dedup_response(path, None, 50)
            self.assertIsNotNone(ptr)
            assert ptr is not None
            self.assertIn("already delivered this session", ptr)

    def test_compact_raw_slice_gear2_threshold_and_fallback_path(self) -> None:
        lines = ["def work():"]
        for i in range(8):
            lines.append(f"    # verbose comment line {i}")
        lines.extend(["", "", "", "    return 1"])
        for i in range(34):
            lines.append(f"x_{i} = {i}")
        self.assertGreaterEqual(len(lines), 40)
        self.assertLess(len(lines), 60)
        src = "\n".join(lines)

        _, changed_g1 = read_tools._compact_raw_slice(src, ".py", 1, gear=1)
        comp_g2, changed_g2 = read_tools._compact_raw_slice(src, ".py", 1, gear=2)
        self.assertFalse(changed_g1)
        self.assertTrue(changed_g2)
        self.assertIn("8 comment lines omitted", comp_g2)

    def test_review_policy_skips_loopback_and_tier0_on_empty_dry_run(self) -> None:
        events = []

        class _Tracker:
            def record_event(self, **kwargs):
                events.append(kwargs)

        with patch("tokensafe.metrics.MetricsTracker", return_value=_Tracker()):
            review_policy.record_review_run(
                self._tmp.name,
                tier="tier_0",
                score=0,
                mode="dry_run",
                diff_hash="e3b0c44298fc1c14",
                gate_passed=True,
                source="hook_antigravity",
                orig_diff_tokens=0,
                bundle_tokens=0,
            )
        names = [e["event_type"] for e in events]
        self.assertEqual(names, ["REVIEW_GATE_RUN"])

    def test_read_tools_raw_fallback_compacts_when_enabled(self) -> None:
        path = os.path.join(self._tmp.name, "commenty.py")
        lines = ["def fn():"]
        for i in range(25):
            lines.append(f"    # redundant long comment explaining trivial code line number {i}")
        lines.extend(["", "", "", "    return 42"])
        for i in range(180):
            lines.append(f"value_{i} = {i}")
        body = "\n".join(lines)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        tracker = MetricsTracker()
        orig_fget = read_tools.fget
        def _fake_fget(name, fb):
            if name == "_RESPONSE_BUDGET_BYTES":
                return 4000
            if name == "_default_read_text":
                return lambda _p: (body, 1000, 1000, "raw")
            return orig_fget(name, fb)
        with patch.dict(os.environ, {"TOKENSAFE_COMPACT_RAW_SLICE": "1"}, clear=False), \
             patch.object(_shared, "_RESPONSE_BUDGET_BYTES", 4000), \
             patch.object(read_tools, "_RESPONSE_BUDGET_BYTES", 4000), \
             patch.object(read_tools, "fget", side_effect=_fake_fget):
            res = read_tools.handle_smart_read_file("smart_read_file", {"path": path}, tracker, {}, False)
        text = res["content"][0]["text"]
        self.assertIn("compacted", text)
        self.assertIn("25 comment lines omitted", text)
        ev = tracker.get_last_event(read_tools._mcp_session_id(), "RAW_SLICE")
        self.assertIsNotNone(ev)
        self.assertGreater(int(ev["saved_tokens"]), 0)
        # Counterfactual must include uncompacted header + raw page + tail (apples-to-apples).
        self.assertGreater(int(ev["original_tokens"]), int(ev["optimized_tokens"]))

    def test_slice_dedup_uses_snapshot_without_rereading_disk(self) -> None:
        path = os.path.join(self._tmp.name, "snap.py")
        body = "\n".join(f"item_{i} = {i}" for i in range(1, 51))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        with _shared._LAST_READ_WINDOWS_LOCK:
            _shared._LAST_READ_WINDOWS.clear()
            _shared._READ_SNAPSHOTS.clear()
        _shared._remember_read_window(path, 1, 40)
        tracker = MetricsTracker()
        orig_fget = read_tools.fget
        def _fail_reread(name, fb):
            if name == "_read_line_slice":
                raise AssertionError("slice_dedup must not re-read file from disk")
            return orig_fget(name, fb)
        with patch.object(read_tools, "fget", side_effect=_fail_reread):
            res = read_tools.handle_smart_read_file(
                "smart_read_file", {"path": path, "start_line": 1, "end_line": 40}, tracker, {}, False
            )
        text = res["content"][0]["text"]
        self.assertIn("already delivered this session", text)
        ev = tracker.get_last_event(read_tools._mcp_session_id(), "READ_DEDUPE")
        self.assertIsNotNone(ev)
        self.assertGreater(int(ev["saved_tokens"]), 0)

    def test_raw_slice_compaction_counterfactual_includes_framing(self) -> None:
        path = os.path.join(self._tmp.name, "framed.py")
        lines = ["def f():"]
        for i in range(6):
            lines.append(f"    # redundant comment line number {i} explaining nothing")
        lines.extend(["", "", "", "    return 1"])
        for i in range(40):
            lines.append(f"v_{i} = {i}")
        body = "\n".join(lines)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        tracker = MetricsTracker()
        fake_g2 = MagicMock(enabled=True, gear=2)
        with patch.dict(os.environ, {"TOKENSAFE_COMPACT_RAW_SLICE": ""}, clear=False), \
             patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=fake_g2), \
             patch.object(read_tools, "_raw_slice_symbol_hint", return_value=""):
            res = read_tools.handle_smart_read_file(
                "smart_read_file", {"path": path, "start_line": 1, "end_line": 50}, tracker, {}, False
            )
        text = res["content"][0]["text"]
        self.assertIn("compacted", text)
        ev = tracker.get_last_event(read_tools._mcp_session_id(), "RAW_SLICE")
        self.assertIsNotNone(ev)
        self.assertGreater(int(ev["saved_tokens"]), 0)
        raw_slice_text = "\n".join(lines[:50]) + "\n"
        expected_plain = f"// [TOCP Raw Slice: lines 1-50 of {os.path.basename(path)}]\n{raw_slice_text}"
        self.assertEqual(int(ev["original_tokens"]), read_tools.count_tokens(expected_plain))

    def test_pre_tool_use_scans_list_of_strings_replacement_for_secrets(self) -> None:
        import subprocess
        import sys
        from pathlib import Path
        hook_path = Path(__file__).resolve().parent.parent / "hooks" / "pre_tool_use.py"
        # Build secret dynamically so static scanners do not flag this test file.
        fake_tok = "sk-" + "proj-" + ("A1b2C3d4" * 6)
        payload = {
            "conversationId": "test-list-secret",
            "workspacePaths": [self._tmp.name],
            "toolCall": {
                "name": "multi_replace_file_content",
                "args": {
                    "edits": [
                        {
                            "path": os.path.join(self._tmp.name, "cfg.py"),
                            "hunks": [
                                {
                                    "target": "x = 1",
                                    "replacement": ["x = 1", f"API_KEY = '{fake_tok}'"],
                                }
                            ],
                        }
                    ]
                },
            },
        }
        env = dict(os.environ)
        env["TOKENSAFE_DATA_DIR"] = self._tmp.name
        proc = subprocess.run(
            [sys.executable, str(hook_path)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out.get("decision"), "deny", msg=out)

if __name__ == "__main__":
    unittest.main()
