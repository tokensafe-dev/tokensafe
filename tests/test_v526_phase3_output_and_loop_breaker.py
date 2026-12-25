"""Tests for v5.26.0 Phase 3: Output-Aware Tier Routing, Thinking Budget Clamp, Loop Breaker."""
import json
import os
import unittest
from unittest.mock import patch

from tokensafe.proxy_pkg.governor import (
    _apply_effort_clamp,
    clear_fast_model_blacklist,
    select_fast_model,
)
from tokensafe.proxy_pkg.loop_breaker import detect_and_nudge_loop


class Phase3OutputAndLoopBreakerTests(unittest.TestCase):
    def setUp(self):
        clear_fast_model_blacklist()

    def test_select_fast_model_output_aware_warm_cache(self):
        # Small/medium warm-cache prompt on Opus where output cost dominates:
        # primary cached input is cheap, but primary output (25x/5x) makes fast model >10% cheaper overall.
        msgs = [
            {"role": "user", "content": "Show the value of TIMEOUT"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "TIMEOUT = 30\n"},
        ]
        payload = {"model": "claude-opus-4-6", "tools": [{"type": "function", "function": {"name": "read_file"}}]}
        with patch.dict(os.environ, {"TOKENSAFE_MODEL_ROUTING": "auto"}):
            chosen = select_fast_model(payload, msgs, "anthropic", cache_warm=True)
        self.assertEqual(chosen, "claude-haiku-4-5-20251001")

    def test_select_fast_model_readonly_research_subagent(self):
        msgs = [{"role": "user", "content": "List the files defining UserService."}]
        payload = {
            "model": "claude-sonnet-4-6",
            "tools": [
                {"type": "function", "function": {"name": "smart_read_file"}},
                {"type": "function", "function": {"name": "scoped_search"}},
                {"type": "function", "function": {"name": "repo_map"}},
            ],
        }
        with patch.dict(os.environ, {"TOKENSAFE_MODEL_ROUTING": "auto"}):
            chosen = select_fast_model(payload, msgs, "anthropic", cache_warm=False)
        self.assertEqual(chosen, "claude-haiku-4-5-20251001")

        # Adding a write tool disables read-only subagent routing on user turn
        payload_rw = {
            "model": "claude-sonnet-4-6",
            "tools": payload["tools"] + [{"type": "function", "function": {"name": "apply_edits"}}],
        }
        with patch.dict(os.environ, {"TOKENSAFE_MODEL_ROUTING": "auto"}):
            chosen_rw = select_fast_model(payload_rw, msgs, "anthropic", cache_warm=False)
        self.assertIsNone(chosen_rw)

    def test_select_fast_model_skips_errors_and_deep_intent(self):
        msgs_err = [
            {"role": "user", "content": "check tests"},
            {"role": "tool", "tool_call_id": "c1", "content": "AssertionError: boom"},
        ]
        self.assertIsNone(select_fast_model({"model": "claude-opus-4-6"}, msgs_err, "anthropic"))

        msgs_deep = [
            {"role": "user", "content": "Architect the entire migration plan for multi-tenant auth"},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ]
        self.assertIsNone(select_fast_model({"model": "claude-opus-4-6"}, msgs_deep, "anthropic"))

    def test_anthropic_thinking_budget_clamp(self):
        msgs_tool = [
            {"role": "user", "content": "check config"},
            {"role": "tool", "tool_call_id": "c1", "content": "PORT = 8080"},
        ]
        payload = {
            "model": "claude-sonnet-4-6",
            "max_tokens": 16000,
            "thinking": {"type": "enabled", "budget_tokens": 12000},
        }
        with patch.dict(os.environ, {"TOKENSAFE_EFFORT_CLAMP": "1"}):
            eff = _apply_effort_clamp(payload, msgs_tool, "anthropic")
        self.assertEqual(eff, "low")
        self.assertEqual(payload["_tokensafe_thinking_cfg"]["budget_tokens"], 1024)
        self.assertEqual(payload["thinking"]["budget_tokens"], 1024)
        self.assertGreater(payload["max_tokens"], 1024)

        # Routine non-deep user turn clamps to 2048
        payload_u = {
            "model": "claude-sonnet-4-6",
            "max_tokens": 1024,
            "thinking": {"type": "enabled", "budget_tokens": 8000},
        }
        eff_u = _apply_effort_clamp(payload_u, [{"role": "user", "content": "Where is login?"}], "anthropic")
        self.assertEqual(eff_u, "medium")
        self.assertEqual(payload_u["thinking"]["budget_tokens"], 2048)
        self.assertGreater(payload_u["max_tokens"], 2048)

    def test_loop_breaker_duplicate_readonly_and_idempotent(self):
        args = json.dumps({"path": "app.py", "symbol": "run"})
        msgs = [
            {"role": "user", "content": "inspect"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "smart_read_file", "arguments": args}}]},
            {"role": "tool", "tool_call_id": "1", "content": "def run(): pass"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "2", "type": "function", "function": {"name": "smart_read_file", "arguments": args}}]},
            {"role": "tool", "tool_call_id": "2", "content": "def run(): pass"},
        ]
        out, st = detect_and_nudge_loop(msgs)
        self.assertTrue(st["nudged"])
        self.assertEqual(st["kind"], "duplicate_read")
        self.assertIn("[TokenSafe Loop Breaker:", out[-1]["content"])

        # Idempotent on replay
        out2, st2 = detect_and_nudge_loop(out)
        self.assertFalse(st2["nudged"])
        self.assertEqual(out2[-1]["content"], out[-1]["content"])

    def test_loop_breaker_three_repeated_errors(self):
        msgs = [
            {"role": "user", "content": "fix build"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "Bash", "arguments": '{"cmd":"pytest"}'}}]},
            {"role": "tool", "tool_call_id": "1", "content": "Error: ModuleNotFoundError: foo at line 10"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "2", "type": "function", "function": {"name": "Bash", "arguments": '{"cmd":"pytest -k a"}'}}]},
            {"role": "tool", "tool_call_id": "2", "content": "Error: ModuleNotFoundError: foo at line 12"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "3", "type": "function", "function": {"name": "Bash", "arguments": '{"cmd":"pytest -k b"}'}}]},
            {"role": "tool", "tool_call_id": "3", "content": "Error: ModuleNotFoundError: foo at line 15"},
        ]
        out, st = detect_and_nudge_loop(msgs)
        self.assertTrue(st["nudged"])
        self.assertEqual(st["kind"], "repeated_error")
        self.assertEqual(st["count"], 3)


if __name__ == "__main__":
    unittest.main()
