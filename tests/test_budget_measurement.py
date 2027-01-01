"""Regression tests for measured/estimated/unknown context budget semantics."""
try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch


class TestBudgetMeasurement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_budget_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.tmp, "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        from tokensafe.metrics import MetricsTracker
        self.tracker = MetricsTracker()
        self._no_snapshot = patch(
            "tokensafe.burn_monitor.collect_live_burn_snapshot", lambda **kwargs: None
        )
        self._no_snapshot.start()
        self.addCleanup(self._no_snapshot.stop)

    def test_measured_prompt_tokens_win(self):
        from tokensafe.governor import ContextBudget
        budget = ContextBudget.estimate(
            self.tracker, session_id="s", window_tokens=200_000, prompt_tokens=150_000
        )
        self.assertEqual(budget["measurement"], "measured")
        self.assertEqual(budget["used_tokens"], 150_000)
        self.assertEqual(budget["used_pct"], 75.0)
        self.assertFalse(budget["used_pct_is_estimate"])
        self.assertNotEqual(budget["quality_score"]["grade"], "?")

    def test_cumulative_events_are_estimated_and_capped_at_notice(self):
        from tokensafe.governor import ContextBudget
        self.tracker.record_event("s", "TOOL_READ", 300_000, 300_000)
        budget = ContextBudget.estimate(self.tracker, session_id="s", window_tokens=200_000)
        self.assertEqual(budget["measurement"], "estimated")
        self.assertEqual(budget["used_pct"], 150.0)
        self.assertEqual(budget["threshold"], "notice")
        self.assertTrue(budget["used_pct_is_estimate"])
        # An estimate may never produce the "Critical" grade.
        self.assertEqual(budget["quality_score"]["grade"], "C")
        self.assertTrue(budget["quality_score"]["estimate_limited"])

    def test_no_sources_is_unknown_not_zero(self):
        from tokensafe.governor import ContextBudget
        budget = ContextBudget.estimate(self.tracker, session_id="empty", window_tokens=200_000)
        self.assertEqual(budget["measurement"], "unknown")
        self.assertIsNone(budget["used_pct"])
        self.assertIsNone(budget["used_tokens"])
        self.assertEqual(budget["threshold"], "unknown")
        self.assertEqual(budget["quality_score"]["grade"], "?")
        self.assertIsNone(budget["quality_score"]["score"])

    def test_savings_report_labels_its_basis(self):
        self.tracker.record_event("s", "TOOL_READ", 1000, 500)
        summary = self.tracker.get_summary()
        self.assertIn(summary["total_saved_tokens_basis"], {"measured", "estimated", "mixed"})
        from tokensafe.savings import build_savings_report
        report = build_savings_report(self.tracker)
        self.assertIn(report["saved_tokens_basis"], {"measured", "estimated", "mixed"})


if __name__ == "__main__":
    unittest.main()
