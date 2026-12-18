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


    def test_footer_reminder_names_printing_when_the_tool_was_called(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        tracker.record_event("mcp:zcode", "FOOTER_SERVED", 0, 0,
                             details={"action": "turn"}, measurement="estimated",
                             conversation_id="convA")
        self.assertIsNotNone(audit_footer(tracker, "convA", final_text="Done, no footer."))
        note = footer_reminder(tracker, "convA")
        # Calling the tool prints nothing: a reminder that blames the call sends
        # the model to call it again and still end the turn without a footer.
        self.assertIn("did not print the footer", note)
        self.assertNotIn("but did not call", note)
        self.assertIn("never print 'MCP not attached'", note)

    def test_pasted_host_placeholder_is_not_a_footer(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        text = ("[TokenSafe Turn Footer — append verbatim] tokensafe.turn | turn_saved: yes "
                "| tokens: N/A (hook unavailable) | spend: N/A (hook unavailable) "
                "| saved: N/A (hook unavailable) | recommend: session_context(action='turn')")
        summary = audit_footer(tracker, "convA", final_text=text)
        self.assertIsNotNone(summary)
        self.assertTrue(summary["placeholder"])
        note = footer_reminder(tracker, "convA")
        # The placeholder is the host's instruction to quote the footer, not the
        # footer: the reminder has to name that mistake, not just "no footer".
        self.assertIn("host's reminder line", note)
        self.assertIn("not the line itself", note)
        self.assertIn("⚡ **TokenSafe**", note)

    def test_plain_missing_footer_is_not_flagged_as_placeholder(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        summary = audit_footer(tracker, "convA", final_text="Done, no footer.")
        self.assertFalse(summary["placeholder"])
        self.assertNotIn("reminder line", footer_reminder(tracker, "convA"))

    def test_a_printed_footer_records_footer_printed(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        self.assertIsNone(audit_footer(
            tracker, "convA",
            final_text="Done.\n\n⚡ **TokenSafe**: +1,000 tokens / 2 steps | Session 1,000",
        ))
        printed = tracker.get_last_event("convA", "FOOTER_PRINTED")
        self.assertIsNotNone(printed)
        self.assertEqual(printed["details"]["token_tools"], 1)
        # Printed is not a step and not a saving: the turn summary is untouched.
        turn = tracker.get_turn_summary(root=self.tmp, session_id="mcp:zcode",
                                        conversation_id="convA", bound_exact=True)
        self.assertEqual(turn["turn_events"], 1)

    def test_footer_printed_is_recorded_once_per_turn(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        text = "Done.\n⚡ **TokenSafe**: +1 | Session 1"
        audit_footer(tracker, "convA", final_text=text)
        audit_footer(tracker, "convA", final_text=text)
        with tracker._get_connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = 'FOOTER_PRINTED'"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_compliance_reports_printed_share(self):
        tracker = self._tracker()
        for conv in ("convA", "convB"):
            record_turn_start(tracker, conv, root=self.tmp, agent="zcode", prompt_hash=conv)
            tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                                 details={"tool": "smart_read_file"}, conversation_id=conv)
        audit_footer(tracker, "convA",
                     final_text="Done.\n⚡ **TokenSafe**: +1 | Session 1")
        audit_footer(tracker, "convB", final_text="Done, no footer.")
        compliance = tracker.get_footer_compliance(days=30)
        self.assertEqual(compliance["printed"], 1)
        self.assertEqual(compliance["missing"], 1)
        self.assertEqual(compliance["turns"], 2)
        self.assertEqual(compliance["printed_share"], 0.5)
        # An all-time read keeps the two lifetime keys it always had.
        lifetime = tracker.get_footer_compliance()
        self.assertEqual(lifetime["missing"], 1)

    def test_unprinted_footer_window_carries_over_to_the_next_summary(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        tracker.record_event("mcp:zcode", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="convA")
        tracker.record_event("mcp:zcode", "FOOTER_SERVED", 0, 0,
                             details={"action": "turn"}, measurement="estimated",
                             conversation_id="convA")
        audit_footer(tracker, "convA", final_text="Done, no footer.")
        # Next turn: one small call; the unprinted turn's 800 measured tokens
        # are still unseen by the user and must appear in this window.
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="b")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "scoped_search"}, conversation_id="convA")
        tracker.record_event("mcp:zcode", "AST_SLICE", 100, 50,
                             measurement="measured", conversation_id="convA")
        turn = tracker.get_turn_summary(root=self.tmp, session_id="mcp:zcode",
                                        conversation_id="convA", bound_exact=True)
        self.assertEqual(turn["window"], "since_last_footer")
        self.assertEqual(turn["saved_tokens"], 850)
        self.assertEqual(turn["steps"], 2)
        # Once a served footer is printed, the next window starts after it.
        tracker.record_event("mcp:zcode", "FOOTER_SERVED", 0, 0,
                             details={"action": "turn"}, measurement="estimated",
                             conversation_id="convA")
        self.assertIsNone(audit_footer(
            tracker, "convA",
            final_text="Done.\n⚡ **TokenSafe**: +850 measured | Session 850",
        ))
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        turn2 = tracker.get_turn_summary(root=self.tmp, session_id="mcp:zcode",
                                         conversation_id="convA", bound_exact=True)
        self.assertEqual(turn2["window"], "since_last_footer")
        self.assertEqual(turn2["saved_tokens"], 0)
        self.assertEqual(turn2["steps"], 1)


class TranscriptTextTest(unittest.TestCase):
    """The footer audit reads the final answer from either host's transcript."""

    def test_claude_code_shape_reads_text_blocks_only(self):
        from tokensafe.protocol_enforcement import _assistant_text_of_record

        record = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "internal only"},
                    {"type": "text", "text": "Done.\n⚡ **TokenSafe**: +1"},
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                ],
            },
        }
        text = _assistant_text_of_record(record)
        self.assertIn("⚡ **TokenSafe**", text)
        self.assertNotIn("internal only", text)

    def test_a_user_record_is_not_an_answer(self):
        from tokensafe.protocol_enforcement import _assistant_text_of_record

        record = {"type": "user", "message": {"role": "user", "content": "fix it"}}
        self.assertEqual(_assistant_text_of_record(record), "")

    def test_last_assistant_text_reads_a_claude_code_jsonl(self):
        import json

        from tokensafe.protocol_enforcement import last_assistant_text

        path = os.path.join(tempfile.mkdtemp(prefix="ts_cc_tp_"), "transcript.jsonl")
        lines = [
            {"type": "user", "message": {"role": "user", "content": "go"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "first answer"}]}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "..."},
                {"type": "text", "text": "final\n⚡ **TokenSafe**: +1"}]}},
        ]
        with open(path, "w", encoding="utf-8") as handle:
            for line in lines:
                handle.write(json.dumps(line) + "\n")
        text = last_assistant_text("convA", path)
        self.assertIn("⚡ **TokenSafe**", text)
        self.assertNotIn("first answer", text)


class FooterBoundaryTest(unittest.TestCase):
    """Stop-hook boundary and dedupe for the footer reminder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_footer_boundary_")
        self.db = os.path.join(self.tmp, "metrics.db")
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.tmp,
            "TOKENSAFE_DB_PATH": self.db,
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _tracker(self):
        return MetricsTracker(db_path=self.db)

    def test_footer_reminder_dedupes_a_missing_row_without_turn_id(self):
        tracker = self._tracker()
        tracker.record_event("convA", "FOOTER_MISSING", 0, 0,
                             details={"token_tools": 2})
        note = footer_reminder(tracker, "convA")
        self.assertIn("TokenSafe footer", note)
        # No turn id used to mean no dedupe key: the same row was reminded on
        # every prompt.
        self.assertEqual(footer_reminder(tracker, "convA"), "")

    def test_printed_footer_is_not_re_audited_without_text(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.tmp, agent="zcode", prompt_hash="a")
        tracker.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0,
                             details={"tool": "smart_read_file"}, conversation_id="convA")
        # Stop hook audits with the final text and sees the printed footer.
        self.assertIsNone(audit_footer(
            tracker, "convA",
            final_text="Done.\n⚡ **TokenSafe**: +1 | Session 1",
        ))
        self.assertIsNotNone(tracker.get_last_event("convA", "FOOTER_PRINTED"))
        # The next prompt boundary has no text and footer_served was never
        # recorded: it must not turn the verified turn into FOOTER_MISSING.
        self.assertIsNone(audit_footer(tracker, "convA"))
        self.assertIsNone(tracker.get_last_event("convA", "FOOTER_MISSING"))
if __name__ == "__main__":
    unittest.main()
