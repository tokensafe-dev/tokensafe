"""Regression tests for verified DeepSeek blindspot audit fixes (proxy_pkg + hooks)."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tokensafe.proxy_pkg import ingress_compactor, loop_breaker, micro_offload

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestBlindspotAuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="ts_bs_")
        self._env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self._td.name,
            "TOKENSAFE_LOOP_BREAKER": "1",
        })
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._td.cleanup()

    def test_loop_breaker_does_not_mutate_caller_messages(self) -> None:
        msgs = [
            {
                "role": "assistant",
                "tool_calls": [{"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "ok1"},
            {
                "role": "assistant",
                "tool_calls": [{"id": "c2", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "ok2"},
        ]
        snap = copy.deepcopy(msgs)
        out, stats = loop_breaker.detect_and_nudge_loop(msgs)
        self.assertTrue(stats["nudged"])
        self.assertEqual(msgs, snap)
        self.assertIsNot(out, msgs)
        self.assertIn(loop_breaker.LOOP_MARKER, out[-1]["content"])

    def test_loop_breaker_anthropic_does_not_mutate_caller_messages(self) -> None:
        msgs = [
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "u1", "name": "read_file", "input": {"path": "a.py"}}],
            },
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u1", "content": "ok1"}]},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "u2", "name": "read_file", "input": {"path": "a.py"}}],
            },
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u2", "content": "ok2"}]},
        ]
        snap = copy.deepcopy(msgs)
        out, stats = loop_breaker.detect_and_nudge_loop(msgs)
        self.assertTrue(stats["nudged"])
        self.assertEqual(msgs, snap)
        self.assertIsNot(out, msgs)
        self.assertIn(loop_breaker.LOOP_MARKER, out[-1]["content"][0]["content"])

    def test_ingress_compactor_bad_cache_ts_skips_only_bad_entry(self) -> None:
        import time
        now = time.time()
        cache_file = Path(self._td.name) / "ingress_cache.json"
        cache_file.write_text(json.dumps({
            "entries": {
                "bad": ["not-a-float", "old"],
                "good": [now, "kept"],
            }
        }), encoding="utf-8")
        ingress_compactor.reset_ingress_cache()
        with ingress_compactor._CACHE_LOCK:
            ingress_compactor._load_cache_locked()
            self.assertNotIn("bad", ingress_compactor._CACHE)
            self.assertIn("good", ingress_compactor._CACHE)

    def test_ingress_compactor_persist_ts_updates_only_on_success(self) -> None:
        ingress_compactor._LAST_PERSIST_TS = 0.0
        with patch.object(ingress_compactor, "_should_persist", return_value=True), \
             patch.object(ingress_compactor, "write_text_atomic", side_effect=OSError("disk full")):
            ingress_compactor._persist_cache_locked(force=True)
        self.assertEqual(ingress_compactor._LAST_PERSIST_TS, 0.0)

    def test_ingress_compactor_does_not_mutate_caller_messages(self) -> None:
        body = "line\n" * 600
        msgs = [
            {
                "role": "assistant",
                "tool_calls": [{"id": "c1", "function": {"name": "Bash", "arguments": '{"command": "echo hi"}'}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": body},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "next"},
        ]
        snap = copy.deepcopy(msgs)
        out, stats = ingress_compactor.compact_ingress_tool_results(msgs, record_metrics=False)
        self.assertEqual(msgs, snap)
        if stats["compacted"]:
            self.assertIsNot(out, msgs)

    def test_micro_offload_clip_respects_tiny_budget(self) -> None:
        text = "x" * 500
        clipped = micro_offload._clip_to_tokens(text, 10)
        self.assertLess(len(clipped), 80)

    def test_cursor_hook_invalid_json_emits_allow_response(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hooks" / "cursor_hook.py")],
            input="{not json",
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0)
        data = json.loads(proc.stdout.strip())
        self.assertEqual(data.get("permission"), "allow")

    def test_server_postprocess_orders_demux_and_wire_guard_before_translation(self) -> None:
        src = (REPO_ROOT / "tokensafe" / "proxy_pkg" / "server.py").read_text(encoding="utf-8")
        idx_demux = src.index("if _mux_allowed_names:")
        idx_wg = src.index("if wire_active:\n                        # Screen BEFORE")
        idx_anth = src.index("if client_anthropic and provider != \"anthropic\":")
        idx_resp = src.index("elif client_responses:")
        self.assertLess(idx_demux, idx_wg)
        self.assertLess(idx_wg, idx_anth)
        self.assertLess(idx_wg, idx_resp)


if __name__ == "__main__":
    unittest.main()
