"""Fold policy: a band of the model window, capped by an absolute cost ceiling.

A percentage-only policy folds a 1M-token window at 800k. That is late by both
price and attention, so the trigger is min(band * window, ceiling) and the
budget HUD reports both figures: `used_pct` stays the truthful share of the
window, `budget_pct` is the share of the budget that actually triggers folding.
"""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch


class TestFoldPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_fold_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db")})
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("TOKENSAFE_FOLD_BAND", None)
        os.environ.pop("TOKENSAFE_CONTEXT_CEILING", None)
        os.environ.pop("TOKENSAFE_CONTEXT_WINDOW", None)
        from tokensafe.metrics import MetricsTracker
        self.tracker = MetricsTracker()
        self.addCleanup(self.tracker.close)
        self.snapshot = patch("tokensafe.burn_monitor.collect_live_burn_snapshot", lambda **kwargs: None)
        self.snapshot.start()
        self.addCleanup(self.snapshot.stop)

    def test_effective_limit_is_band_of_window_capped_by_ceiling(self):
        from tokensafe.governor import ContextBudget
        self.assertEqual(ContextBudget.effective_limit("gemini-3.8-flash"), 200_000)
        self.assertEqual(ContextBudget.effective_limit("claude-opus-4.6"), 200_000)
        self.assertEqual(ContextBudget.effective_limit("gpt-4o"), 89_600)
        self.assertEqual(ContextBudget.effective_limit("gpt-5.5"), 180_880)
        self.assertEqual(ContextBudget.effective_limit(""), 140_000)

    def test_band_and_ceiling_are_overridable(self):
        from tokensafe.governor import ContextBudget
        with patch.dict(os.environ, {"TOKENSAFE_FOLD_BAND": "0.50"}):
            self.assertEqual(ContextBudget.effective_limit("claude-haiku-4.5"), 100_000)
        with patch.dict(os.environ, {"TOKENSAFE_CONTEXT_CEILING": "100000"}):
            self.assertEqual(ContextBudget.effective_limit("gemini-3.8-flash"), 100_000)
        # Nonsense values fall back to the defaults instead of crashing.
        with patch.dict(os.environ, {"TOKENSAFE_FOLD_BAND": "nonsense", "TOKENSAFE_CONTEXT_CEILING": "-1"}):
            self.assertEqual(ContextBudget.effective_limit("claude-opus-4.6"), 200_000)

    def test_the_warning_band_follows_the_fold_budget_not_the_window(self):
        from tokensafe.governor import ContextBudget
        # 130k of a 200k window is 65% of the window but 92.9% of the 140k budget.
        budget = ContextBudget.estimate(
            self.tracker, session_id="s", window_tokens=200_000, prompt_tokens=130_000
        )
        self.assertEqual(budget["used_pct"], 65.0)
        self.assertEqual(budget["effective_limit_tokens"], 140_000)
        self.assertEqual(budget["budget_pct"], 92.9)
        self.assertEqual(budget["threshold"], "warning")
        self.assertEqual(budget["window_tokens"], 200_000)

    def test_crossing_the_budget_is_critical_and_a_1m_window_folds_at_the_ceiling(self):
        from tokensafe.governor import ContextBudget
        budget = ContextBudget.estimate(
            self.tracker, session_id="s2", model="gemini-3.8-flash", prompt_tokens=150_000
        )
        self.assertEqual(budget["window_tokens"], 1_000_000)
        self.assertEqual(budget["effective_limit_tokens"], 200_000)
        self.assertEqual(budget["used_pct"], 15.0)
        self.assertEqual(budget["budget_pct"], 75.0)
        self.assertEqual(budget["threshold"], "notice")

        over = ContextBudget.estimate(
            self.tracker, session_id="s3", model="gemini-3.8-flash", prompt_tokens=210_000
        )
        self.assertEqual(over["used_pct"], 21.0)
        self.assertEqual(over["budget_pct"], 105.0)
        self.assertEqual(over["threshold"], "critical")

    def test_estimated_budgets_never_trigger_a_warning(self):
        from tokensafe.governor import ContextBudget
        self.tracker.record_event("s4", "TOOL_READ", 400_000, 400_000)
        budget = ContextBudget.estimate(self.tracker, session_id="s4", window_tokens=200_000)
        self.assertEqual(budget["measurement"], "estimated")
        self.assertEqual(budget["budget_pct"], 285.7)
        self.assertEqual(budget["threshold"], "notice")

    def test_unknown_budget_reports_no_budget_pct(self):
        from tokensafe.governor import ContextBudget
        budget = ContextBudget.estimate(self.tracker, session_id="empty", window_tokens=200_000)
        self.assertIsNone(budget["budget_pct"])
        self.assertIsNone(budget["used_pct"])
        self.assertEqual(budget["threshold"], "unknown")


if __name__ == "__main__":
    unittest.main()
