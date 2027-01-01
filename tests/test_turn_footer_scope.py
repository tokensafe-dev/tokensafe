import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.metrics import MetricsTracker


class TestTurnFooterScope(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.tracker = MetricsTracker(db_path=self.tmp.name)

    def tearDown(self):
        self.tracker.close()
        if os.path.exists(self.tmp.name):
            os.remove(self.tmp.name)

    def test_parent_root_other_session_is_not_summed(self):
        with tempfile.TemporaryDirectory() as parent:
            child = os.path.join(parent, "child")
            os.makedirs(child)
            self.tracker.record_event("convA", "TURN_START", 0, 0, {"root": parent})
            self.tracker.record_event(
                "convA", "TOOL_READ", 1000, 0, details={"target_file": "shot.png"}
            )
            self.tracker.record_event("mcp:x", "TOOL_CALL", 0, 0, {"tool": "scoped_search"})
            turn = self.tracker.get_turn_summary(root=child, session_id="mcp:x")
        self.assertTrue(turn["root_fallback"])
        self.assertEqual(turn["saved_tokens"], 0)
        self.assertEqual(turn["steps"], 1)
        self.assertIn("Session", turn["footer"])
        self.assertIn("Lifetime", turn["footer"])
        self.assertNotIn(" | T", turn["footer"])


class TestFooterReportsFolds(unittest.TestCase):
    """Output folded into an expand_ref marker must be visible in the footer:
    the model widened only 13 of 330 folds in the 2026-12 sample, so a silent
    fold count hid how much of the answer was still compressed."""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.tracker = MetricsTracker(db_path=self.tmp.name)

    def tearDown(self):
        self.tracker.close()
        if os.path.exists(self.tmp.name):
            os.remove(self.tmp.name)

    def test_folds_without_expand_are_named(self):
        t = self.tracker
        t.record_event("conv1", "TURN_START", 0, 0, {"root": "/w"}, conversation_id="conv1")
        t.record_event("mcp:s", "MCP_FOLD", 900, 200, {"tool": "smart_read_file"},
                       measurement="estimated", conversation_id="conv1")
        t.record_event("mcp:s", "MCP_FOLD", 800, 100, {"tool": "scoped_search"},
                       measurement="estimated", conversation_id="conv1")
        t.record_event("mcp:s", "TOOL_CALL", 0, 0, {"tool": "smart_read_file"}, conversation_id="conv1")
        turn = t.get_turn_summary(root="/w", conversation_id="conv1")
        self.assertEqual(turn["folded_blocks"], 2)
        self.assertEqual(turn["expanded_blocks"], 0)
        self.assertIn("2 folded, none expanded", turn["footer"])

    def test_expand_is_counted(self):
        t = self.tracker
        t.record_event("conv2", "TURN_START", 0, 0, {"root": "/w"}, conversation_id="conv2")
        t.record_event("mcp:s", "MCP_FOLD", 900, 200, {"tool": "smart_read_file"},
                       measurement="estimated", conversation_id="conv2")
        t.record_event("mcp:s", "TOOL_CALL", 0, 0, {"tool": "expand_ref"}, conversation_id="conv2")
        turn = t.get_turn_summary(root="/w", conversation_id="conv2")
        self.assertEqual(turn["folded_blocks"], 1)
        self.assertEqual(turn["expanded_blocks"], 1)
        self.assertIn("1 folded, 1 expanded", turn["footer"])

    def test_subagent_savings_reach_the_parents_footer(self):
        t = self.tracker
        t.record_event("c", "TURN_START", 0, 0, {"root": "/w"}, conversation_id="c")
        for conv, saved in (("c", 100), ("c:subagent:a1", 1000), ("c:subagent:b2", 2000), ("c2", 50000)):
            t.record_event("mcp:s", "TOOL_CALL", saved, 0, {"tool": "smart_read_file"},
                           measurement="measured", conversation_id=conv)
        turn = t.get_turn_summary(root="/w", conversation_id="c")
        self.assertEqual(turn["saved_tokens"], 3100)
        self.assertIn("Session 3,100", turn["footer"])

    def test_no_folds_leaves_footer_unchanged(self):
        t = self.tracker
        t.record_event("conv3", "TURN_START", 0, 0, {"root": "/w"}, conversation_id="conv3")
        t.record_event("mcp:s", "TOOL_CALL", 0, 0, {"tool": "scoped_search"}, conversation_id="conv3")
        turn = t.get_turn_summary(root="/w", conversation_id="conv3")
        self.assertNotIn("folded", turn["footer"])


class TestFooterPiggyback(unittest.TestCase):
    """Suggestion (9): the footer must reach the model without a dedicated
    `session_context(action='turn')` call. It rides on the tool result, so the
    model quotes the footer line from the last result it already has."""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.tracker = MetricsTracker(db_path=self.tmp.name)
        self.tracker.record_event("conv-p", "TURN_START", 0, 0, {"root": "/w"}, conversation_id="conv-p")
        self.tracker.record_event("mcp:s", "TOOL_READ", 1000, 200, {"target_file": "a.py"},
                                  conversation_id="conv-p")
        from tokensafe.mcp import protocol
        self.protocol = protocol

    def tearDown(self):
        self.tracker.close()
        if os.path.exists(self.tmp.name):
            os.remove(self.tmp.name)

    def _shape(self, tool_name="smart_read_file", conversation_id="conv-p", body="result body"):
        shaped = {"content": [{"type": "text", "text": body}]}
        with patch("tokensafe.mcp_server._get_safe_tracker", return_value=self.tracker):
            return self.protocol._attach_turn_footer(shaped, tool_name, conversation_id)

    def test_footer_rides_on_the_tool_result(self):
        text = self._shape()["content"][0]["text"]
        self.assertTrue(text.startswith("result body\n\n⚡ **TokenSafe**"), text)
        self.assertIn("Session", text)
        self.assertIn("Lifetime", text)

    def test_no_footer_without_a_bound_conversation(self):
        self.assertEqual(self._shape(conversation_id="")["content"][0]["text"], "result body")

    def test_session_context_keeps_its_own_output(self):
        self.assertEqual(
            self._shape(tool_name="session_context")["content"][0]["text"], "result body")

    def test_an_error_result_is_left_alone(self):
        shaped = {"isError": True, "content": [{"type": "text", "text": "boom"}]}
        with patch("tokensafe.mcp_server._get_safe_tracker", return_value=self.tracker):
            out = self.protocol._attach_turn_footer(shaped, "scoped_search", "conv-p")
        self.assertEqual(out["content"][0]["text"], "boom")

    def test_a_result_that_already_has_the_footer_is_not_doubled(self):
        body = "body\n\n⚡ **TokenSafe**: +1 measured | Session 1 | Lifetime 1 measured"
        out = self._shape(body=body)["content"][0]["text"]
        self.assertEqual(out.count("⚡ **TokenSafe**"), 1)

    def test_the_piggyback_can_be_turned_off(self):
        with patch.dict(os.environ, {"TOKENSAFE_FOOTER_PIGGYBACK": "0"}):
            self.assertFalse(self.protocol._footer_piggyback_enabled())
        with patch.dict(os.environ, {"TOKENSAFE_FOOTER_PIGGYBACK": "1"}):
            self.assertTrue(self.protocol._footer_piggyback_enabled())

    def test_call_context_accepts_the_bound_conversation(self):
        """The transport thread reads the binding from CallContext after the
        worker sets it; a missing __slots__ entry made every assignment a
        silent AttributeError and the footer never piggybacked."""
        from tokensafe.call_context import CallContext
        ctx = CallContext("smart_read_file")
        ctx.host_conversation_id = "conv-p"

        class _Call:
            pass

        call = _Call()
        call.ctx = ctx
        self.assertEqual(self.protocol._call_conversation(call), "conv-p")

    def test_handle_tool_call_hands_the_binding_to_the_context(self):
        from tokensafe import call_context
        from tokensafe.mcp import protocol
        ctx = call_context.CallContext("scoped_search")
        with patch("tokensafe.host_session.resolve_conversation_details",
                   return_value=("conv-p", True, "tool_marker")):
            with call_context.bind(ctx):
                protocol.handle_tool_call("zz_probe_noop", {})
        self.assertEqual(ctx.host_conversation_id, "conv-p")
        self.assertEqual(protocol._call_conversation(type("C", (), {"ctx": ctx})()), "conv-p")


class TestFooterUnits(unittest.TestCase):
    """The footer shows tokens only (no dollar guess) and scales to billions."""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.tracker = MetricsTracker(db_path=self.tmp.name)

    def tearDown(self):
        self.tracker.close()
        if os.path.exists(self.tmp.name):
            os.remove(self.tmp.name)

    def test_footer_has_no_dollar_and_uses_b_for_billions(self):
        t = self.tracker
        t.record_event("convL", "TURN_START", 0, 0, {"root": "/w"}, conversation_id="convL")
        t.record_event("convL", "PROMPT", 1_500_000_000, 0, measurement="measured",
                       conversation_id="convL")
        turn = t.get_turn_summary(root="/w", session_id="convL", conversation_id="convL")
        self.assertIn("Lifetime 1.50B measured", turn["footer"])
        self.assertNotIn("$", turn["footer"])
        self.assertNotIn("~", turn["footer"])

    def test_tokens_below_a_billion_still_use_m_and_commas(self):
        from tokensafe.metrics import _short_tokens
        self.assertEqual(_short_tokens(1_234_567_890), "1.23B")
        self.assertEqual(_short_tokens(16_350_000), "16.35M")
        self.assertEqual(_short_tokens(999), "999")

    def test_footer_line_carries_no_service_tokens(self):
        """The printed line is numbers only: no ledger, hash or call syntax.

        The model is told to quote this line verbatim, so any service detail
        that leaks here is repeated to the user (v8 report note).
        """
        t = self.tracker
        t.record_event("convS", "TURN_START", 0, 0, {"root": "/w"}, conversation_id="convS")
        t.record_event("mcp:s", "MCP_FOLD", 900, 200, {"tool": "smart_read_file"},
                       measurement="estimated", conversation_id="convS")
        t.record_event("mcp:s", "TOOL_CALL", 0, 0, {"tool": "smart_read_file"}, conversation_id="convS")
        footer = t.get_turn_summary(root="/w", conversation_id="convS")["footer"]
        self.assertTrue(footer.startswith("⚡ **TokenSafe**"), footer)
        for token in ("ledger", "sha256", "hash=", "run_helper", "{", "}", "tool_call"):
            self.assertNotIn(token, footer.lower(), f"{token!r} leaked into the footer: {footer}")

    def test_footer_reminders_forbid_service_details(self):
        from tokensafe import protocol_enforcement as pe
        for text in (pe.FOOTER_REMINDER_TEXT, pe.FOOTER_UNPRINTED_TEXT, pe.FOOTER_PLACEHOLDER_TEXT):
            low = text.lower()
            self.assertIn("only that ⚡ line itself", low, text)
            self.assertIn("no hashes", low, text)
            self.assertIn("no ledger", low, text)
            self.assertIn("no tool-call syntax", low, text)


if __name__ == "__main__":
    unittest.main()
