"""Incremental byte-offset transcript parsing and offline metrics maintenance."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import transcript_analyzer  # noqa: E402
from tokensafe.metrics import MetricsTracker  # noqa: E402
from tokensafe.transcript_analyzer import usage_from_transcript  # noqa: E402


class TestIncrementalTranscriptUsage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        transcript_analyzer._USAGE_CACHE.clear()
        transcript_analyzer._USAGE_INCREMENTAL_STATE.clear()

    def tearDown(self):
        transcript_analyzer._USAGE_CACHE.clear()
        transcript_analyzer._USAGE_INCREMENTAL_STATE.clear()
        self.tmp.cleanup()

    def _row(self, inp: int, cache: int, out: int) -> str:
        return json.dumps({
            "type": "PLANNER_RESPONSE",
            "input_tokens": inp,
            "cache_read_tokens": cache,
            "output_tokens": out,
        })

    def test_append_uses_incremental_seek_without_rereading_tail(self):
        path = os.path.join(self.tmp.name, "session.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self._row(100, 900, 10) + "\n")

        first = usage_from_transcript(path)
        self.assertIsNotNone(first)
        self.assertEqual(first["steps"], 1)
        self.assertEqual(first["peak_context_tokens"], 1000)

        with open(path, "a", encoding="utf-8") as fh:
            fh.write(self._row(200, 1800, 20) + "\n")

        # Must NOT invoke full tail reader when growing in-place on same inode.
        with patch.object(transcript_analyzer, "_read_usage_tail", side_effect=AssertionError("re-read tail")):
            second = usage_from_transcript(path)

        self.assertEqual(second["steps"], 2)
        self.assertEqual(second["input_tokens"], 300)
        self.assertEqual(second["cache_read_tokens"], 2700)
        self.assertEqual(second["output_tokens"], 30)
        self.assertEqual(second["peak_context_tokens"], 2000)
        self.assertEqual(second["last_context_tokens"], 2000)

    def test_partial_trailing_line_waits_for_newline(self):
        path = os.path.join(self.tmp.name, "partial.jsonl")
        row1 = self._row(10, 40, 5)
        row2 = self._row(20, 80, 15)
        half = len(row2) // 2
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(row1 + "\n" + row2[:half])

        first = usage_from_transcript(path)
        self.assertEqual(first["steps"], 1)
        self.assertEqual(first["input_tokens"], 10)

        with open(path, "a", encoding="utf-8") as fh:
            fh.write(row2[half:] + "\n")

        second = usage_from_transcript(path)
        self.assertEqual(second["steps"], 2)
        self.assertEqual(second["input_tokens"], 30)
        self.assertEqual(second["last_context_tokens"], 100)

    def test_truncation_resets_incremental_state(self):
        path = os.path.join(self.tmp.name, "rotate.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self._row(100, 100, 10) + "\n" + self._row(100, 100, 10) + "\n")

        first = usage_from_transcript(path)
        self.assertEqual(first["steps"], 2)

        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self._row(7, 3, 1) + "\n")

        reset = usage_from_transcript(path)
        self.assertEqual(reset["steps"], 1)
        self.assertEqual(reset["input_tokens"], 7)
        self.assertEqual(reset["last_context_tokens"], 10)

    def test_record_event_skips_autoprune_and_maintenance_runs_it(self):
        db = os.path.join(self.tmp.name, "metrics.db")
        tracker = MetricsTracker(db)
        with patch.object(MetricsTracker, "_maybe_autoprune") as mock_prune:
            tracker.record_event("s1", "SMART_READ", 100, 20)
        mock_prune.assert_not_called()

        with patch.object(MetricsTracker, "_maybe_autoprune") as mock_prune:
            res = MetricsTracker.run_maintenance(db)
        mock_prune.assert_called_once_with(os.path.abspath(db))
        self.assertTrue(res["pruned"])
        self.assertTrue(res["wal_checkpointed"])


if __name__ == "__main__":
    unittest.main()
