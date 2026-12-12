"""The shared context-budget warning: measured only, one per (turn, band).

The Claude Code family (ZCode, Claude, Kimi) used to have no harness-side
budget signal, which is why the protocol rule told the model to poll
`session_context(action='budget')` by hand. These tests pin the replacement.
"""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.adapter_core import record_turn_start
from tokensafe.budget_warn import budget_warning
from tokensafe.metrics import MetricsTracker


def _budget(measurement="measured", threshold="warning", pct=75.0):
    return {
        "measurement": measurement,
        "threshold": threshold,
        "budget_pct": pct,
        "used_pct": 52.0,
        "used_tokens": 104_000,
        "used_estimated": 104_000,
        "effective_limit_tokens": 140_000,
        "window_tokens": 200_000,
        "recommendation": "Fold history before continuing.",
    }


class BudgetWarnTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_budget_warn_")
        self.data = os.path.join(self.tmp, "data")
        self.db = os.path.join(self.tmp, "metrics.db")
        os.makedirs(self.data, exist_ok=True)
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.data,
            "TOKENSAFE_DB_PATH": self.db,
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _tracker(self):
        tracker = MetricsTracker(db_path=self.db)
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        return tracker

    def test_a_measured_warning_is_emitted_once_per_band(self):
        tracker = self._tracker()
        with patch("tokensafe.agent.context.estimate_budget", return_value=_budget()):
            first = budget_warning(tracker, "convA")
            second = budget_warning(tracker, "convA")
        self.assertIn("Context Budget", first["text"])
        self.assertIn("140,000", first["text"])
        self.assertEqual(second, {})
        self.assertIsNotNone(tracker.get_last_event("convA", "BUDGET_WARNING"))

    def test_a_new_band_warns_again(self):
        tracker = self._tracker()
        with patch("tokensafe.agent.context.estimate_budget", return_value=_budget()):
            self.assertTrue(budget_warning(tracker, "convA")["text"])
        with patch("tokensafe.agent.context.estimate_budget",
                   return_value=_budget(threshold="critical", pct=96.0)):
            critical = budget_warning(tracker, "convA")
        self.assertIn("critical", critical["band"])
        self.assertIn("96.0", critical["text"])

    def test_an_estimate_never_warns(self):
        tracker = self._tracker()
        with patch("tokensafe.agent.context.estimate_budget",
                   return_value=_budget(measurement="estimated")):
            self.assertEqual(budget_warning(tracker, "convA"), {})
        self.assertIsNone(tracker.get_last_event("convA", "BUDGET_WARNING"))

    def test_a_healthy_figure_never_warns(self):
        tracker = self._tracker()
        with patch("tokensafe.agent.context.estimate_budget",
                   return_value=_budget(threshold="healthy", pct=12.0)):
            self.assertEqual(budget_warning(tracker, "convA"), {})

    def test_a_transcript_names_the_fold_call(self):
        tracker = self._tracker()
        with patch("tokensafe.agent.context.estimate_budget", return_value=_budget()):
            warn = budget_warning(tracker, "convA", transcript_path="/tmp/t.jsonl")
        self.assertIn("session_context(action='compact'", warn["text"])
        self.assertIn("/tmp/t.jsonl", warn["text"])


class BudgetWarningHookTest(unittest.TestCase):
    """The Claude Code family hook must carry the warning in additionalContext."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_budget_hook_")
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data, exist_ok=True)
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.data,
            "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.env_backup = os.environ.get("TOKENSAFE_MCP_PROFILE")
        os.environ.pop("TOKENSAFE_MCP_PROFILE", None)
        self.addCleanup(self._restore_profile)

    def _restore_profile(self):
        if self.env_backup is None:
            os.environ.pop("TOKENSAFE_MCP_PROFILE", None)
        else:
            os.environ["TOKENSAFE_MCP_PROFILE"] = self.env_backup

    def test_user_prompt_submit_carries_the_measured_warning(self):
        from hooks import claude_code_hook

        with patch("tokensafe.agent.context.estimate_budget", return_value=_budget()):
            event = claude_code_hook.handle("UserPromptSubmit", {
                "prompt": "fix the failing test",
                "session_id": "budget_hook_1",
                "cwd": self.tmp,
            })
        context = (event.get("hookSpecificOutput") or {}).get("additionalContext") or ""
        self.assertIn("Context Budget", context)

    def test_an_estimated_budget_adds_nothing(self):
        from hooks import claude_code_hook

        with patch("tokensafe.agent.context.estimate_budget",
                   return_value=_budget(measurement="estimated")):
            event = claude_code_hook.handle("UserPromptSubmit", {
                "prompt": "fix the failing test",
                "session_id": "budget_hook_2",
                "cwd": self.tmp,
            })
        context = (event.get("hookSpecificOutput") or {}).get("additionalContext") or ""
        self.assertNotIn("Context Budget", context)


if __name__ == "__main__":
    unittest.main()
