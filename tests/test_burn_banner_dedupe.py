"""Burn Guard banner dedupe: an unchanged banner is not re-injected every cooldown.

The per-code cooldown (300 s) only stops immediate repeats; a session that
keeps the same numbers got the identical banner again on every prompt tick.
The banner hash keeps it quiet for repeat_cooldown_seconds, and max_tokens
caps how much the banner can cost.
"""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import burn_monitor as bm


class BurnBannerDedupeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_burn_dedupe_")
        self.state = os.path.join(self.tmp, "burn_alerts_state.json")
        self.warnings = [
            {"code": "context_bloat", "message": "Context is 112,536 tokens (56% of window)."},
            {"code": "tool_schema_bloat", "message": "Schemas add ~24,836 tokens per turn."},
        ]
        self.now = [1000.0]
        self.patches = [
            patch.object(bm, "_dedup_state_path", return_value=self.state),
            patch.object(bm, "collect_live_burn_snapshot", return_value={"file_path": "", "guessed_transcript": False}),
            patch.object(bm, "evaluate_burn_warnings", side_effect=lambda snap: list(self.warnings)),
            patch.object(bm.time, "time", side_effect=lambda: self.now[0]),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def _warn(self, **kw):
        return bm.get_burn_warnings(session_id="sess1", **kw)

    def test_unchanged_banner_waits_for_repeat_cooldown(self):
        first = self._warn(cooldown_seconds=300, repeat_cooldown_seconds=1800)
        self.assertIn("Live Burn Guard", first)
        # Past the per-code cooldown but the banner is byte-identical.
        self.now[0] = 1400.0
        self.assertIsNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=1800))
        # Still unchanged, still inside the repeat window.
        self.now[0] = 2000.0
        self.assertIsNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=1800))
        # Window elapsed: the unchanged banner is emitted again.
        self.now[0] = 2900.0
        again = self._warn(cooldown_seconds=300, repeat_cooldown_seconds=1800)
        self.assertEqual(again, first)

    def test_changed_banner_is_emitted_right_after_cooldown(self):
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=1800))
        self.now[0] = 1400.0
        self.warnings[0]["message"] = "Context is 140,000 tokens (70% of window)."
        changed = self._warn(cooldown_seconds=300, repeat_cooldown_seconds=1800)
        self.assertIn("140,000", changed)

    def test_max_tokens_drops_trailing_bullets_but_keeps_the_header(self):
        full = self._warn(cooldown_seconds=0)
        self.assertIn("• ", full)
        trimmed = self._warn(cooldown_seconds=0, max_tokens=12)
        self.assertIn("Live Burn Guard", trimmed)
        self.assertLess(len(trimmed.splitlines()), len(full.splitlines()))

    def test_zero_repeat_cooldown_keeps_the_old_behaviour(self):
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        self.now[0] = 1400.0
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))

    def test_identical_warning_backs_off_between_emissions(self):
        single = [{"code": "context_bloat", "message": "Context is 112,536 tokens (56% of window)."}]
        self.warnings[:] = single
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        # Same numbers: the wait doubles on every emission of the same text.
        self.now[0] = 1300.0
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        self.now[0] = 1750.0
        self.assertIsNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        self.now[0] = 1901.0
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        self.now[0] = 3100.0
        self.assertIsNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        self.now[0] = 3102.0
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))

    def test_changed_numbers_reset_the_backoff(self):
        single = [{"code": "context_bloat", "message": "Context is 112,536 tokens (56% of window)."}]
        self.warnings[:] = single
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        self.now[0] = 1300.0
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        self.now[0] = 1600.0
        self.assertIsNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))
        self.warnings[0]["message"] = "Context is 150,000 tokens (75% of window)."
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0))

    def test_backoff_is_capped(self):
        single = [{"code": "context_bloat", "message": "Context is 112,536 tokens (56% of window)."}]
        self.warnings[:] = single
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0, max_cooldown_seconds=500))
        self.now[0] = 1300.0
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0, max_cooldown_seconds=500))
        self.now[0] = 1600.0
        self.assertIsNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0, max_cooldown_seconds=500))
        self.now[0] = 1801.0
        self.assertIsNotNone(self._warn(cooldown_seconds=300, repeat_cooldown_seconds=0, max_cooldown_seconds=500))


if __name__ == "__main__":
    unittest.main()
