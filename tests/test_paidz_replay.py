"""Replay of the 2026-12-06 paidz Antigravity turn/footer sequence.

The transcript is not vendored: the sequence is encoded here. It covers the
mid-turn Stop that used to split one user turn, a second conversation on the
same root, the hook+MCP Session total, the unbound footer, and the budget that
must read the conversation's own Antigravity transcript instead of a foreign
ZCode rollout.
"""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from hooks import pre_invocation, stop_hook, user_prompt_submit
from tokensafe.adapter_core import record_turn_start
from tokensafe.host_session import clear_conversation, record_prompt, record_tool_call
from tokensafe.metrics import MetricsTracker
from tokensafe.transcript_recall import remember_session


class PaidzReplayTest(unittest.TestCase):
    def setUp(self):
        # SessionStart/telemetry workers keep writing into the temp HOME while
        # cleanup walks it; a non-empty dir is a teardown race, not a failure.
        self.tmp = tempfile.TemporaryDirectory(prefix="ts_paidz_replay_", ignore_cleanup_errors=True)
        self.root = os.path.join(self.tmp.name, "paidz")
        os.makedirs(self.root, exist_ok=True)
        self.env = patch.dict(os.environ, {
            "HOME": self.tmp.name,
            "TOKENSAFE_DATA_DIR": os.path.join(self.tmp.name, "data"),
            "TOKENSAFE_DB_PATH": os.path.join(self.tmp.name, "metrics.db"),
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.quota = patch(
            "tokensafe.license_manager.LicenseManager.check_quota",
            return_value={"is_quota_exceeded": False, "tier": "free"},
        )
        self.quota.start()
        self.addCleanup(self.quota.stop)

    def _hook(self, module, payload):
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdout", new_callable=io.StringIO):
            module.main()

    def _prompt(self, text, conversation_id, invocation=1):
        self._hook(pre_invocation, {
            "lastUserInput": text,
            "conversationId": conversation_id,
            "invocationNum": invocation,
            "cwd": self.root,
        })

    def _stop(self, fully_idle):
        self._hook(stop_hook, {
            "conversationId": "paidz-conv",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": fully_idle,
        })

    def _tracker(self):
        return MetricsTracker(db_path=os.environ["TOKENSAFE_DB_PATH"])

    def _turn(self, conversation_id="paidz-conv", record_marker=True):
        from tokensafe import mcp_server
        if record_marker:
            record_tool_call(conversation_id, self.root, "antigravity",
                             "mcp_tokensafe_tokensafe_session_context",
                             {"action": "turn", "root": self.root})
        res = mcp_server.handle_tool_call("session_context",
                                          {"action": "turn", "root": self.root})
        return json.loads(res["content"][0]["text"])

    def test_mid_turn_stop_keeps_one_turn_and_the_real_session_total(self):
        self._prompt("Марк - админ с полным доступом", "paidz-conv")
        tracker = self._tracker()
        tracker.record_event("mcp:antigravity-client", "TOOL_CALL", 0, 0,
                             {"tool": "smart_read_file"}, conversation_id="paidz-conv")
        tracker.record_event("mcp:antigravity-client", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="paidz-conv")
        tracker.record_event("mcp:antigravity-client", "COMMAND_FILTER", 5000, 0,
                             measurement="estimated", conversation_id="paidz-conv")

        # The host pauses for a background task: this Stop is a continuation.
        self._stop(fully_idle=False)
        self._prompt("Марк - админ с полным доступом", "paidz-conv")
        with tracker._get_connection() as conn:
            starts = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = 'TURN_START'"
            ).fetchone()[0]
        self.assertEqual(starts, 1)

        turn = self._turn()
        self.assertEqual(turn["basis"], "measured")
        self.assertEqual(turn["saved_tokens"], 800)
        self.assertEqual(turn["steps"], 2)
        self.assertEqual(turn["session_saved_tokens"], 5800)
        self.assertIn("+800 measured +5,000 est | 2 steps", turn["footer"])
        self.assertIn("Session 5,800", turn["footer"])
        self.assertNotIn("no TokenSafe calls", turn["footer"])

    def test_second_window_on_the_same_root_is_not_counted(self):
        self._prompt("Марк - админ с полным доступом", "paidz-conv")
        tracker = self._tracker()
        tracker.record_event("mcp:antigravity-client", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="paidz-conv")

        # The second Antigravity window on the same repo.
        record_prompt("other-conv", self.root, "antigravity")
        record_turn_start(tracker, "other-conv", root=self.root,
                          agent="antigravity", prompt_hash="other")
        tracker.record_event("mcp:antigravity-client", "AST_SLICE", 9000, 1000,
                             measurement="measured", conversation_id="other-conv")

        turn = self._turn("paidz-conv")
        self.assertEqual(turn["saved_tokens"], 800)
        self.assertEqual(turn["session_saved_tokens"], 800)
        self.assertNotIn("+8,000", turn["footer"])

    def test_final_stop_opens_a_new_turn_and_unbound_is_unknown(self):
        self._prompt("fix", "paidz-conv")
        tracker = self._tracker()
        self._stop(fully_idle=True)
        self._prompt("fix", "paidz-conv")
        with tracker._get_connection() as conn:
            starts = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = 'TURN_START'"
            ).fetchone()[0]
        self.assertEqual(starts, 2)

        clear_conversation("paidz-conv")
        unbound = self._turn("paidz-conv", record_marker=False)
        self.assertEqual(unbound["basis"], "unknown")
        self.assertFalse(unbound["boundary_known"])
        self.assertIn("turn boundary unknown", unbound["footer"])

    def _submit(self, text, conversation_id):
        self._hook(user_prompt_submit, {
            "prompt": text,
            "conversationId": conversation_id,
            "cwd": self.root,
        })

    def test_prompt_submit_starts_turn_before_first_tool(self):
        self._submit("найди deploy", "paidz-conv")
        tracker = self._tracker()
        tracker.record_event("mcp:antigravity-client", "SCOPED_SEARCH", 5000, 0,
                             measurement="estimated", conversation_id="paidz-conv")
        turn = self._turn()
        self.assertEqual(turn["estimated_saved_tokens"], 5000)
        with tracker._get_connection() as conn:
            details = conn.execute(
                "SELECT details FROM events WHERE event_type = 'TURN_START' ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
        self.assertIn('"source": "prompt"', details)

    def test_a_new_prompt_supersedes_an_open_turn(self):
        self._submit("первый", "paidz-conv")
        self._submit("второй", "paidz-conv")
        tracker = self._tracker()
        with tracker._get_connection() as conn:
            superseded = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = 'TURN_SUPERSEDED'"
            ).fetchone()[0]
            starts = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = 'TURN_START'"
            ).fetchone()[0]
        self.assertEqual(starts, 2)
        self.assertEqual(superseded, 1)

    def test_scoped_search_only_turn_is_estimated_not_zero(self):
        self._prompt("найди deploy", "paidz-conv")
        tracker = self._tracker()
        tracker.record_event("mcp:antigravity-client", "SCOPED_SEARCH", 5000, 0,
                             measurement="estimated", conversation_id="paidz-conv")
        turn = self._turn()
        self.assertEqual(turn["basis"], "estimated")
        self.assertEqual(turn["saved_tokens"], 0)
        self.assertEqual(turn["estimated_saved_tokens"], 5000)
        self.assertIn("+0 measured +5,000 est", turn["footer"])
        self.assertNotIn("+0 tokens", turn["footer"])
        self.assertIn("(all estimated)", turn["footer"])

    def test_footer_splits_session_measured_and_estimated(self):
        self._prompt("сделай фичу", "paidz-conv")
        tracker = self._tracker()
        tracker.record_event("mcp:antigravity-client", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="paidz-conv")
        tracker.record_event("mcp:antigravity-client", "SCOPED_SEARCH", 5000, 0,
                             measurement="estimated", conversation_id="paidz-conv")
        turn = self._turn()
        self.assertEqual(turn["saved_tokens"], 800)
        self.assertEqual(turn["estimated_saved_tokens"], 5000)
        self.assertEqual(turn["session_measured_tokens"], 800)
        self.assertEqual(turn["session_estimated_tokens"], 5000)
        self.assertIn("Session 5,800 (14% measured)", turn["footer"])
        self.assertIn("Lifetime", turn["footer"])
        self.assertIn("measured", turn["footer"])
        self.assertIn("mcp_server.py", turn["runtime"]["path"])

    def test_final_stop_flags_a_missing_footer_once(self):
        self._prompt("сделай", "paidz-conv")
        tracker = self._tracker()
        tracker.record_event("mcp:antigravity-client", "MCP_TOOL_USED", 0, 0,
                             {"tool": "smart_read_file"}, conversation_id="paidz-conv")
        self._hook(stop_hook, {
            "conversationId": "paidz-conv",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastAssistantMessage": "Implemented the feature.",
        })
        missing = tracker.get_last_event("paidz-conv", "FOOTER_MISSING")
        self.assertIsNotNone(missing)
        self.assertEqual(missing["details"]["turn_id"], missing["details"]["turn_id"])
        # A second idle Stop cannot duplicate the row.
        self._hook(stop_hook, {
            "conversationId": "paidz-conv",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastAssistantMessage": "Implemented the feature.",
        })
        with tracker._get_connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = 'FOOTER_MISSING'"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_final_stop_accepts_a_printed_footer(self):
        self._prompt("сделай", "paidz-conv")
        tracker = self._tracker()
        tracker.record_event("mcp:antigravity-client", "MCP_TOOL_USED", 0, 0,
                             {"tool": "smart_read_file"}, conversation_id="paidz-conv")
        self._hook(stop_hook, {
            "conversationId": "paidz-conv",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastAssistantMessage": "Done.\n⚡ **TokenSafe**: +1,000 tokens / 2 steps | Session 1,000",
        })
        self.assertIsNone(tracker.get_last_event("paidz-conv", "FOOTER_MISSING"))

    def test_turn_payload_reports_context_burn(self):
        self._prompt("контекст", "paidz-conv")
        transcript = os.path.join(self.tmp.name, "session_context.jsonl")
        with open(transcript, "w", encoding="utf-8") as handle:
            for inp, cache, out in ((100000, 50000, 100), (120000, 60000, 200)):
                handle.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "input_tokens": inp,
                    "cache_read_tokens": cache,
                    "output_tokens": out,
                }) + "\n")
        remember_session("paidz-conv", transcript, agent="antigravity", cwd=self.root)
        turn = self._turn()
        self.assertEqual(turn["context"]["peak_context_tokens"], 180000)
        self.assertEqual(turn["context"]["measurement"], "measured")
        self.assertIn("ctx 180k/1000k", turn["footer"])

    def test_budget_reads_the_own_antigravity_transcript(self):
        from tokensafe import mcp_server
        self._prompt("budget", "paidz-conv")
        transcript = os.path.join(self.tmp.name, "session_transcript.jsonl")
        with open(transcript, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "created_at": "2026-12-06T21:48:25Z",
                "type": "PLANNER_RESPONSE",
                "input_tokens": 3477,
                "cache_read_tokens": 135183,
            }) + "\n")
        remember_session("paidz-conv", transcript, agent="antigravity", cwd=self.root)
        home = self.tmp.name
        rollout = os.path.join(home, ".zcode", "cli", "rollout", "model-io-other.jsonl")
        os.makedirs(os.path.dirname(rollout), exist_ok=True)
        with open(rollout, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "startedAt": "2026-12-06T19:49:00Z",
                "model": {"modelId": "deepseek-flash"},
                "response": {"usage": {"inputTokens": 398139, "outputTokens": 100}},
            }) + "\n")
        record_tool_call("paidz-conv", self.root, "antigravity",
                         "mcp_tokensafe_tokensafe_session_context",
                         {"action": "budget", "root": self.root})
        with patch.object(mcp_server, "_MCP_CLIENT_NAME", "antigravity-client"):
            res = mcp_server.handle_tool_call("session_context",
                                              {"action": "budget", "root": self.root})
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(payload["measurement"], "measured")
        self.assertEqual(payload["used_tokens"], 138660)
        self.assertEqual(payload["used_source"], "transcript_usage:antigravity")
        self.assertIn(transcript, payload["measured_from"])


if __name__ == "__main__":
    unittest.main()
