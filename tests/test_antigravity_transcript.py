"""`session_context(action='turn')` must answer inside the transport budget.

2026-12-13: it returned "execution exceeded 8.0s timeout". The turn path parsed
the *whole* Antigravity `transcript_full.jsonl` on every call (no tail, no
memo) and then called `get_summary()`, which aggregates every event row and
re-parses every OUTPUT_GUARD payload for a dashboard the footer never shows.

These tests pin the three fixes: tail-bounded read, memoization by
(path, mtime, size), and a footer that never triggers the full rollup.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import transcript_analyzer  # noqa: E402
from tokensafe.transcript_analyzer import (  # noqa: E402
    MAX_USAGE_TAIL_BYTES,
    usage_from_transcript,
)


class TestTranscriptTailRead(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        transcript_analyzer._USAGE_CACHE.clear()

    def tearDown(self):
        transcript_analyzer._USAGE_CACHE.clear()
        self.tmp.cleanup()

    def _write(self, name: str, lines: int, padding: int = 0) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as handle:
            for index in range(lines):
                if padding:
                    handle.write("x" * padding + "\n")
                handle.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "input_tokens": 10,
                    "cache_read_tokens": 90,
                    "output_tokens": 5,
                }) + "\n")
        return path

    def test_small_transcript_is_fully_measured(self):
        path = self._write("small.jsonl", 10)
        usage = usage_from_transcript(path)
        self.assertIsNotNone(usage)
        self.assertEqual(usage["steps"], 10)
        self.assertEqual(usage["last_context_tokens"], 100)
        self.assertNotIn("tail_truncated", usage)

    def test_large_transcript_reads_only_the_tail(self):
        path = self._write("big.jsonl", 40, padding=300_000)  # ~12 MB
        self.assertGreater(os.path.getsize(path), MAX_USAGE_TAIL_BYTES)
        started = time.monotonic()
        usage = usage_from_transcript(path)
        elapsed = time.monotonic() - started
        self.assertIsNotNone(usage)
        self.assertTrue(usage.get("tail_truncated"))
        self.assertLess(elapsed, 2.0, f"tail read took {elapsed:.2f}s")
        # The tail alone is bounded: far fewer steps than the file holds.
        self.assertLess(usage["steps"], 40)

    def test_repeated_calls_hit_the_memo(self):
        path = self._write("memo.jsonl", 5)
        first = usage_from_transcript(path)
        calls = []
        real = transcript_analyzer._read_usage_tail

        def _counted(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)

        with patch.object(transcript_analyzer, "_read_usage_tail", _counted):
            second = usage_from_transcript(path)
        self.assertEqual(calls, [], "a second turn re-read the transcript")
        self.assertEqual(first, second)

    def test_appended_transcript_is_reread(self):
        path = self._write("grow.jsonl", 3)
        usage_from_transcript(path)
        time.sleep(0.01)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "PLANNER_RESPONSE",
                "input_tokens": 1, "cache_read_tokens": 1, "output_tokens": 1,
            }) + "\n")
        self.assertEqual(usage_from_transcript(path)["steps"], 4)


class TestTurnFooterPath(unittest.TestCase):
    def test_footer_does_not_call_the_full_summary(self):
        """get_summary() scans all events; the footer must not need it."""
        from tokensafe import mcp_server
        from tokensafe.metrics import MetricsTracker

        def _boom(self):
            raise AssertionError("the turn footer must not call get_summary()")

        with patch.object(MetricsTracker, "get_summary", _boom):
            result = mcp_server.handle_tool_call("get_turn_savings", {"root": PROJECT_ROOT})
        self.assertIn("content", result)
        payload = json.loads(result["content"][0]["text"])
        self.assertIn("total_measured_tokens", json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
