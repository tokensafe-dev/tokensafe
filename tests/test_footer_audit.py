"""Footer audit: FOOTER_MISSING/FOOTER_REMINDER are turn-scoped and one-shot."""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.adapter_core import record_turn_start
from tokensafe.metrics import MetricsTracker
from tokensafe.protocol_enforcement import audit_footer, footer_reminder


class FooterAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_footer_audit_")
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
        return MetricsTracker(db_path=self.db)

    def test_missing_footer_is_recorded_for_a_turn_with_tool_calls(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "apply_edits"}, conversation_id="convA")
        summary = audit_footer(tracker, "convA")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["token_tools"], 2)
        missing = tracker.get_last_event("convA", "FOOTER_MISSING")
        self.assertIsNotNone(missing)
        self.assertEqual(missing["details"]["token_tools"], 2)

    def test_audit_is_silent_when_the_footer_was_served(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        tracker.record_event("mcp:zcode", "FOOTER_SERVED", 0, 0,
                             details={"action": "turn"}, measurement="estimated",
                             conversation_id="convA")
        self.assertIsNone(audit_footer(tracker, "convA"))

    def test_served_but_not_printed_is_missing(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        tracker.record_event("mcp:zcode", "FOOTER_SERVED", 0, 0,
                             details={"action": "turn"}, measurement="estimated",
                             conversation_id="convA")
        self.assertIsNotNone(
            audit_footer(tracker, "convA", final_text="Implemented the feature.")
        )

    def test_audit_is_deduped_per_turn(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        self.assertIsNotNone(audit_footer(tracker, "convA", final_text="Done."))
        self.assertIsNone(audit_footer(tracker, "convA", final_text="Done."))
        with tracker._get_connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = 'FOOTER_MISSING'"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_a_printed_footer_is_not_missing(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        self.assertIsNone(audit_footer(
            tracker, "convA",
            final_text="Done.\n\n⚡ **TokenSafe**: +1,000 tokens / 2 steps | Session 1,000",
        ))

    def test_audit_is_silent_without_token_tools(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "session_context"}, conversation_id="convA")
        self.assertIsNone(audit_footer(tracker, "convA"))

    def test_footer_reminder_is_one_shot_per_turn(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        audit_footer(tracker, "convA")
        note = footer_reminder(tracker, "convA")
        self.assertIn("session_context(action='turn')", note)
        self.assertIn("never print 'MCP not attached'", note)
        self.assertEqual(footer_reminder(tracker, "convA"), "")

    def test_footer_served_does_not_count_as_a_step(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "FOOTER_SERVED", 0, 0,
                             details={"action": "turn"}, measurement="estimated",
                             conversation_id="convA")
        turn = tracker.get_turn_summary(root=self.tmp, session_id="mcp:zcode",
                                        conversation_id="convA", bound_exact=True)
        self.assertEqual(turn["turn_events"], 0)
        self.assertEqual(turn["steps"], 0)
        self.assertIn("no TokenSafe calls this turn", turn["footer"])


if __name__ == "__main__":
    unittest.main()
