"""Anti-stuck for a repeated identical failure (v5.8.0).

The 2026-12-04 Antigravity transcripts showed the same failing apply_edits sent
three times in a row. The second identical failure now gets a first line that
says repeating it cannot succeed, and a row in the project mistakes ledger.
"""
import unittest
from unittest.mock import patch

from tokensafe import mcp_server


def _failure(text="Hunk #1 failed: Target not found"):
    return {"isError": True, "content": [{"type": "text", "text": text}]}


class TestAntiStuckRepeat(unittest.TestCase):
    def setUp(self):
        mcp_server._FAILED_CALLS.clear()
        self.addCleanup(mcp_server._FAILED_CALLS.clear)
        ledger = patch("tokensafe.mistakes.MistakesLedger.record_failure")
        self.record_failure = ledger.start()
        meter = patch.object(mcp_server, "_record_anti_stuck_event")
        self.record_event = meter.start()
        self.addCleanup(meter.stop)
        self.addCleanup(ledger.stop)

    def _mark(self, args, result):
        return mcp_server._anti_stuck_mark("apply_edits", args, result)

    def test_first_failure_is_returned_unchanged(self):
        result = self._mark({"edits": []}, _failure())
        self.assertNotIn("Anti-Stuck", result["content"][0]["text"])
        self.record_failure.assert_not_called()

    def test_second_identical_failure_gets_the_anti_stuck_line(self):
        self._mark({"edits": []}, _failure())
        result = self._mark({"edits": []}, _failure())
        text = result["content"][0]["text"]
        self.assertTrue(text.startswith("[TokenSafe Anti-Stuck] This exact apply_edits call has now failed 2x"), text)
        self.assertTrue(text.endswith("Hunk #1 failed: Target not found"))
        self.record_failure.assert_called_once()
        self.record_event.assert_called_once_with("apply_edits", 2)
        self.assertEqual(self.record_failure.call_args.kwargs["source"], "mcp_repeat")

    def test_third_failure_counts_up(self):
        for _ in range(2):
            self._mark({"edits": []}, _failure())
        result = self._mark({"edits": []}, _failure())
        self.assertIn("failed 3x in a row", result["content"][0]["text"])

    def test_success_resets_the_counter(self):
        self._mark({"edits": []}, _failure())
        self._mark({"edits": []}, {"content": [{"type": "text", "text": "ok"}]})
        result = self._mark({"edits": []}, _failure())
        self.assertNotIn("Anti-Stuck", result["content"][0]["text"])

    def test_a_different_error_starts_a_new_count(self):
        self._mark({"edits": []}, _failure())
        result = self._mark({"edits": []}, _failure("Hunk #1 failed: something else"))
        self.assertNotIn("Anti-Stuck", result["content"][0]["text"])

    def test_different_arguments_do_not_count(self):
        self._mark({"edits": [{"path": "a"}]}, _failure())
        result = self._mark({"edits": [{"path": "b"}]}, _failure())
        self.assertNotIn("Anti-Stuck", result["content"][0]["text"])

    def test_key_order_does_not_matter(self):
        self._mark({"edits": [], "dry_run": True}, _failure())
        result = self._mark({"dry_run": True, "edits": []}, _failure())
        self.assertIn("Anti-Stuck", result["content"][0]["text"])

    def test_a_result_without_content_gets_a_text_block(self):
        self._mark({"edits": []}, {"isError": True})
        result = self._mark({"edits": []}, {"isError": True})
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertIn("Anti-Stuck", result["content"][0]["text"])

    def test_ledger_failure_never_breaks_the_result(self):
        self.record_failure.side_effect = OSError("disk")
        self._mark({"edits": []}, _failure())
        result = self._mark({"edits": []}, _failure())
        self.assertIn("Anti-Stuck", result["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
