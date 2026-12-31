import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import agent_rules, budget_warn
from tokensafe.guard import TokenSafeGuard
from tokensafe.metrics import MetricsTracker


class TestEnvNamesOnlyGuard(unittest.TestCase):
    def test_allows_key_name_only_env_pipelines(self):
        for cmd in (
            "env | cut -d= -f1 | grep -iE 'FOO|BAR'",
            "env | cut -f1 -d= | sort",
            "env | awk -F= '{print $1}'",
            "env | sed 's/=.*//'",
            "env FOO=bar python3 -c 'pass' > /tmp/ok.txt",
        ):
            res = TokenSafeGuard.inspect_command(cmd)
            self.assertFalse(res.blocked, f"should allow {cmd!r}: {res.reason}")

    def test_still_blocks_value_leaking_env_commands(self):
        for cmd in (
            "env",
            "env > /tmp/out.txt",
            "env | grep MYAPP",
            "env | cut -d= -f2",
            "env | cut -d= -f1,2",
            "env | cat",
            "env && cut -d= -f1",
            "env ; cut -d= -f1",
            "env || cut -d= -f1",
            "env > /tmp/x | cut -d= -f1",
            "printenv MYAPP_API_KEY",
        ):
            res = TokenSafeGuard.inspect_command(cmd)
            self.assertTrue(res.blocked, f"should block {cmd!r}")


class TestAgentRuleFooter(unittest.TestCase):
    def test_footer_rule_discourages_noop_session_context_calls(self):
        rule = agent_rules.UNIFIED_TOKENSAFE_RULE
        self.assertIn("only if a TokenSafe MCP tool ran this turn", rule)
        self.assertIn("never call `session_context(action='turn')` solely for the footer", rule)
        self.assertIn("MCP not attached", rule)


class TestBudgetWarnLargeWindow(unittest.TestCase):
    def test_large_window_requires_80k_growth_and_shows_window_pct(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "metrics.db")
            tracker = MetricsTracker(db_path=db_path)
            sid = "s-budget-test"
            tracker.record_event(
                session_id=sid,
                event_type="BUDGET_WARNING",
                original_tokens=0,
                optimized_tokens=0,
                details={
                    "used_pct": 11.0,
                    "budget_pct": 243.6,
                    "used_tokens": 110_000,
                    "effective_limit": 200_000,
                    "window": 1_000_000,
                    "band": "critical",
                    "turn_id": 1,
                    "measurement": "measured",
                    "agent": "antigravity",
                },
            )
            from tokensafe.agent import context as kernel
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td, "TOKENSAFE_QUOTA_AUTOPILOT": "0"}, clear=False):
                with patch.object(kernel, "estimate_budget", return_value={
                    "measurement": "measured",
                    "budget_pct": 377.8,
                    "used_tokens": 170_000,
                    "effective_limit_tokens": 45_000,
                    "window_tokens": 1_000_000,
                    "used_pct": 17.0,
                    "threshold": "critical",
                    "recommendation": "",
                }):
                    with patch.object(budget_warn, "_proxy_active", return_value=False):
                        suppressed = budget_warn.budget_warning(tracker, sid, agent="antigravity")
                        self.assertEqual(suppressed, {})
                with patch.object(kernel, "estimate_budget", return_value={
                    "measurement": "measured",
                    "budget_pct": 433.3,
                    "used_tokens": 195_000,
                    "effective_limit_tokens": 45_000,
                    "window_tokens": 1_000_000,
                    "used_pct": 19.5,
                    "threshold": "critical",
                    "recommendation": "",
                }):
                    with patch.object(budget_warn, "_proxy_active", return_value=False):
                        shown = budget_warn.budget_warning(tracker, sid, agent="antigravity")
                        self.assertIn("window 1,000,000 (19.5%)", shown["text"])
                        self.assertIn("~433.3% of fold budget", shown["text"])


class TestPreToolUseAuditFixes(unittest.TestCase):
    def test_guard_secret_file_read_does_not_inflate_saved_tokens(self):
        from hooks import pre_tool_use
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "metrics.db")
            tracker = MetricsTracker(db_path=db_path)
            payload = {
                "conversationId": "s-guard-0",
                "cwd": td,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "cat .env"}},
            }
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td}, clear=False):
                with patch.object(pre_tool_use, "MetricsTracker", return_value=tracker):
                    res = pre_tool_use._handle(payload)
            self.assertEqual(res["decision"], "deny")
            ev = tracker.get_last_event("s-guard-0", "GUARD_SECRET_FILE_READ")
            self.assertIsNotNone(ev)
            self.assertEqual(int(ev["saved_tokens"] or 0), 0)

    def test_native_edit_advisory_fires_on_third_edit(self):
        from hooks import pre_tool_use
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "app.ts")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("const a = 1;\n")
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td, "TOKENSAFE_ENFORCEMENT": "advisory"}, clear=False):
                r1 = pre_tool_use._note_native_edit_count(target, "s-ne")
                r2 = pre_tool_use._note_native_edit_count(target, "s-ne")
                r3 = pre_tool_use._note_native_edit_count(target, "s-ne")
            self.assertEqual((r1, r2, r3), (1, 2, 3))

    def test_image_read_policy_marks_reread(self):
        from hooks import pre_tool_use
        with tempfile.TemporaryDirectory() as td:
            img = os.path.join(td, "shot.png")
            with open(img, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 256)
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": td}, clear=False):
                e1, d1, rr1 = pre_tool_use._image_read_policy(img, "s-img", return_reread=True)
                e2, d2, rr2 = pre_tool_use._image_read_policy(img, "s-img", return_reread=True)
            self.assertFalse(rr1)
            self.assertTrue(rr2)
            self.assertEqual(e2, 384)
            self.assertIsNone(d1)
            self.assertEqual(d2, "shot.png")


if __name__ == "__main__":
    unittest.main()
