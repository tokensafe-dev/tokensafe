"""Per-conversation footer binding, Session totals and the schema upgrade."""

import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.adapter_core import record_turn_start
from tokensafe.metrics import MetricsTracker, SCHEMA_VERSION
from tokensafe.host_session import (
    clear_conversation,
    live_conversations,
    record_prompt,
    record_tool_call,
    resolve_conversation_details,
)


def resolve_conversation(tool, args, workspace=""):
    conv, exact, _reason = resolve_conversation_details(tool, args, workspace)
    return conv, exact


class HostSessionBindingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_host_session_")
        self.data = os.path.join(self.tmp, "data")
        self.db = os.path.join(self.tmp, "metrics.db")
        os.makedirs(self.data, exist_ok=True)
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(self.root, exist_ok=True)
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.data,
            "TOKENSAFE_DB_PATH": self.db,
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _tracker(self):
        return MetricsTracker(db_path=self.db)

    def test_footer_and_session_are_isolated_between_two_conversations_on_one_root(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.root, agent="antigravity", prompt_hash="a")
        record_turn_start(tracker, "convB", root=self.root, agent="antigravity", prompt_hash="b")
        tracker.record_event("mcp:x", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="convA")
        tracker.record_event("mcp:x", "AST_SLICE", 9000, 1000,
                             measurement="measured", conversation_id="convB")

        turn_a = tracker.get_turn_summary(root=self.root, session_id="mcp:x",
                                          conversation_id="convA")
        turn_b = tracker.get_turn_summary(root=self.root, session_id="mcp:x",
                                          conversation_id="convB")
        self.assertEqual(turn_a["saved_tokens"], 800)
        self.assertEqual(turn_b["saved_tokens"], 8000)
        self.assertEqual(turn_a["session_saved_tokens"], 800)
        self.assertEqual(turn_b["session_saved_tokens"], 8000)
        self.assertNotIn("8,000", turn_a["footer"])
        self.assertNotIn("+800 tokens", turn_b["footer"])

    def test_session_total_includes_hook_and_mcp_and_estimated(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.root, agent="antigravity", prompt_hash="a")
        tracker.record_event("mcp:x", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="convA")
        tracker.record_event("mcp:x", "COMMAND_FILTER", 5000, 0,
                             measurement="estimated", conversation_id="convA")
        turn = tracker.get_turn_summary(root=self.root, session_id="mcp:x",
                                        conversation_id="convA")
        self.assertEqual(turn["saved_tokens"], 800)
        self.assertEqual(turn["session_saved_tokens"], 5800)
        self.assertIn("Session 5,800", turn["footer"])

    def test_unbound_call_never_borrows_another_root(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.root, agent="antigravity", prompt_hash="a")
        tracker.record_event("mcp:x", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="convA")
        turn = tracker.get_turn_summary(root=self.root, session_id="mcp:x",
                                        conversation_id="")
        self.assertEqual(turn["basis"], "unknown")
        self.assertFalse(turn["boundary_known"])
        self.assertFalse(turn["session_known"])
        self.assertTrue(turn["mcp_shared"])
        self.assertIn("turn boundary unknown", turn["footer"])
        self.assertIn("Session unknown", turn["footer"])

    def test_known_boundary_with_no_events_says_no_calls(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convC", root=self.root, agent="antigravity", prompt_hash="c")
        turn = tracker.get_turn_summary(root=self.root, session_id="mcp:x",
                                        conversation_id="convC")
        self.assertTrue(turn["boundary_known"])
        self.assertEqual(turn["turn_events"], 0)
        self.assertIn("no TokenSafe calls this turn", turn["footer"])

    def test_unbound_mcp_calls_make_the_footer_partial_not_zero(self):
        # Older hooks.json had no PreToolUse matcher for mcp__tokensafe__*, so
        # the call was recorded with no conversation_id and the bound window
        # stayed empty. The footer must say "unbound", not "no calls".
        tracker = self._tracker()
        record_turn_start(tracker, "convD", root=self.root, agent="zcode", prompt_hash="d")
        tracker.record_event("mcp:zcode", "TOOL_CALL", 0, 0,
                             measurement="estimated", conversation_id="",
                             details={"tool": "scoped_search"})
        tracker.record_event("mcp:zcode", "TOOL_CALL", 0, 0,
                             measurement="estimated", conversation_id="",
                             details={"tool": "apply_edits"})
        turn = tracker.get_turn_summary(root=self.root, session_id="mcp:zcode",
                                        conversation_id="convD")
        self.assertEqual(turn["unbound_tools"], 2)
        self.assertEqual(turn["basis"], "partial")
        self.assertEqual(turn["unknown_reason"], "unbound_events")
        self.assertIn("2 unbound calls", turn["footer"])
        self.assertNotIn("no TokenSafe calls this turn", turn["footer"])
        self.assertIn("unbound", turn["note"])

    def test_a_late_turn_start_does_not_swallow_the_calls_before_it(self):
        # The PreInvocation fallback writes TURN_START after the first calls of
        # the turn. Anchoring on it dropped them and the footer read "no calls";
        # the window starts at the previous footer instead.
        tracker = self._tracker()
        record_turn_start(tracker, "convF", root=self.root, agent="zcode", prompt_hash="f")
        tracker.record_event("mcp:zcode", "TOOL_CALL", 0, 0, measurement="measured",
                             conversation_id="convF", details={"tool": "scoped_search"})
        tracker.get_turn_summary(root=self.root, session_id="mcp:zcode", conversation_id="convF")
        tracker.record_event("mcp:zcode", "FOOTER_SERVED", 0, 0, measurement="estimated",
                             conversation_id="convF", details={"action": "turn"})
        # late anchor: this TURN_START lands after the call below is made
        record_turn_start(tracker, "convF", root=self.root, agent="zcode", prompt_hash="f2")
        tracker.record_event("mcp:zcode", "TOOL_CALL", 0, 0, measurement="measured",
                             conversation_id="convF", details={"tool": "apply_edits"})
        turn = tracker.get_turn_summary(root=self.root, session_id="mcp:zcode",
                                        conversation_id="convF")
        self.assertEqual(turn["window"], "since_last_footer")
        self.assertEqual(turn["token_tools"], 1)
        self.assertIn("window=since_last_footer", turn["note"])

    def test_tool_marker_matches_normalized_name_and_args(self):
        record_tool_call("convA", self.root, "antigravity",
                         "mcp_tokensafe_tokensafe_smart_read_file",
                         {"path": "a.ts", "root": self.root})
        record_tool_call("convB", self.root, "antigravity",
                         "mcp_tokensafe_tokensafe_smart_read_file",
                         {"path": "b.ts", "root": self.root})
        self.assertEqual(
            resolve_conversation("smart_read_file", {"path": "a.ts", "root": self.root}, self.root),
            ("convA", True),
        )
        self.assertEqual(
            resolve_conversation("smart_read_file", {"path": "b.ts", "root": self.root}, self.root),
            ("convB", True),
        )
        self.assertEqual(
            resolve_conversation("smart_read_file", {"path": "c.ts", "root": self.root}, self.root),
            ("", False),
        )

    def test_two_conversations_same_tool_and_args_stay_unknown(self):
        # The old heuristic picked the newest marker (0.5s newer) and borrowed
        # another window's savings. Without an exact args-hash match and a
        # unique conversation id the answer must be "unbound".
        args = {"path": "a.ts", "root": self.root}
        record_tool_call("convA", self.root, "zcode", "mcp__tokensafe__smart_read_file", args)
        record_tool_call("convB", self.root, "zcode", "mcp__tokensafe__smart_read_file", args)
        self.assertEqual(
            resolve_conversation("smart_read_file", args, self.root),
            ("", False),
        )

    def test_tool_marker_survives_a_slow_mcp_queue(self):
        args = {"path": "slow.ts", "root": self.root}
        record_tool_call("convA", self.root, "zcode", "mcp__tokensafe__smart_read_file", args)
        import time as _time
        base = _time.time()
        with patch("tokensafe.host_session.time.time", return_value=base + 10):
            self.assertEqual(
                resolve_conversation("smart_read_file", args, self.root),
                ("convA", True),
            )
        with patch("tokensafe.host_session.time.time", return_value=base + 31):
            self.assertEqual(resolve_conversation("smart_read_file", args, self.root), ("", False))

    def test_call_mcp_tool_bridge_unwraps_for_marker_match(self):
        # Antigravity reports an MCP call as toolCall.name="call_mcp_tool" with
        # the real tool in args.Name and args.Arguments; the server sees only
        # the inner name/args, so the marker must be written unwrapped.
        args = {"path": "a.ts", "root": self.root}
        record_tool_call("convM", self.root, "antigravity", "call_mcp_tool",
                         {"Name": "tokensafe:smart_read_file", "Arguments": args})
        conv, exact, reason = resolve_conversation_details("smart_read_file", args)
        self.assertEqual(conv, "convM")
        self.assertTrue(exact)
        self.assertTrue(reason.startswith("tool_marker"), reason)
        record_tool_call("convS", self.root, "antigravity", "call_mcp_tool",
                         {"Name": "tokensafe:scoped_search",
                          "Arguments": json.dumps({"query": "needle"})})
        conv2, exact2, reason2 = resolve_conversation_details("scoped_search", {"query": "needle"})
        self.assertEqual(conv2, "convS")
        self.assertTrue(exact2)
        self.assertTrue(reason2.startswith("tool_marker"), reason2)

    def test_binding_is_exposed_on_the_turn_payload(self):
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.root, agent="zcode", prompt_hash="a")
        exact = tracker.get_turn_summary(root=self.root, session_id="mcp:zcode",
                                         conversation_id="convA", bound_exact=True)
        prompt = tracker.get_turn_summary(root=self.root, session_id="mcp:zcode",
                                          conversation_id="convA", bound_exact=False)
        unbound = tracker.get_turn_summary(root=self.root, session_id="mcp:zcode",
                                           conversation_id="")
        self.assertEqual(exact["binding"], "exact")
        self.assertFalse(exact["mcp_shared"])
        self.assertEqual(prompt["binding"], "prompt")
        self.assertIn("binding=prompt", prompt["note"])
        self.assertEqual(unbound["binding"], "unknown")
        self.assertTrue(unbound["mcp_shared"])

    def test_markers_are_written_under_the_isolated_data_dir(self):
        import glob
        record_prompt("convA", self.root, "zcode")
        record_tool_call("convA", self.root, "zcode",
                         "mcp__tokensafe__smart_read_file", {"path": "a.ts"})
        self.assertTrue(glob.glob(os.path.join(self.data, "active_prompt_*.json")))
        self.assertTrue(glob.glob(os.path.join(self.data, "active_conv_*.json")))

    def test_prompt_fallback_is_used_only_for_one_live_conversation(self):
        record_prompt("convA", self.root, "antigravity")
        self.assertEqual(resolve_conversation("session_context", {}, self.root), ("convA", False))
        record_prompt("convB", self.root, "antigravity")
        self.assertEqual(resolve_conversation("session_context", {}, self.root), ("", False))
        clear_conversation("convA")
        self.assertEqual(resolve_conversation("session_context", {}, self.root), ("convB", False))

    def test_mcp_turn_call_uses_the_per_call_marker(self):
        from tokensafe import mcp_server
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.root, agent="antigravity", prompt_hash="a")
        tracker.record_event("mcp_session", "AST_SLICE", 1000, 200,
                             measurement="measured", conversation_id="convA")
        record_tool_call("convA", self.root, "antigravity",
                         "mcp_tokensafe_tokensafe_session_context",
                         {"action": "turn", "root": self.root})
        res = mcp_server.handle_tool_call("session_context",
                                          {"action": "turn", "root": self.root})
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(payload["basis"], "measured")
        self.assertEqual(payload["saved_tokens"], 800)
        self.assertIn("+800 measured", payload["footer"])

        clear_conversation("convA")
        res2 = mcp_server.handle_tool_call("session_context",
                                           {"action": "turn", "root": self.root})
        payload2 = json.loads(res2["content"][0]["text"])
        self.assertEqual(payload2["basis"], "unknown")
        self.assertIn("turn boundary unknown", payload2["footer"])

    def test_budget_uses_own_transcript_not_foreign_rollout(self):
        from tokensafe import mcp_server
        from tokensafe.transcript_recall import remember_session
        tracker = self._tracker()
        record_turn_start(tracker, "convA", root=self.root, agent="antigravity", prompt_hash="a")
        transcript = os.path.join(self.tmp, "session_transcript.jsonl")
        with open(transcript, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "created_at": "2026-12-06T21:48:25Z",
                "type": "PLANNER_RESPONSE",
                "input_tokens": 3477,
                "cache_read_tokens": 135183,
            }) + "\n")
        remember_session("convA", transcript, agent="antigravity", cwd=self.root)
        home = os.path.join(self.tmp, "home")
        rollout = os.path.join(home, ".zcode", "cli", "rollout", "model-io-other.jsonl")
        os.makedirs(os.path.dirname(rollout), exist_ok=True)
        with open(rollout, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "startedAt": "2026-12-06T19:49:00Z",
                "model": {"modelId": "deepseek-flash"},
                "response": {"usage": {"inputTokens": 398139, "outputTokens": 100}},
            }) + "\n")
        record_tool_call("convA", self.root, "antigravity",
                         "mcp_tokensafe_tokensafe_session_context",
                         {"action": "budget", "root": self.root})
        with patch.object(mcp_server, "_MCP_CLIENT_NAME", "antigravity-client"), \
             patch.dict(os.environ, {"HOME": home}):
            res = mcp_server.handle_tool_call("session_context",
                                              {"action": "budget", "root": self.root})
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(payload["measurement"], "measured")
        self.assertEqual(payload["used_tokens"], 138660)
        self.assertEqual(payload["used_source"], "transcript_usage:antigravity")
        self.assertIn(transcript, payload["measured_from"])
        self.assertNotEqual(payload["used_tokens"], 398139)

    def test_session_context_marker_binds_exact_with_pid(self):
        record_tool_call(
            "convA", self.root, "antigravity",
            "mcp_tokensafe_tokensafe_session_context",
            {"action": "turn", "root": self.root},
            host_pid=101, host_pid_chain=[101, 1],
        )
        with patch("tokensafe.host_session._host_chain", return_value=[101, 1]):
            conv, exact, reason = resolve_conversation_details(
                "mcp_tokensafe_tokensafe_session_context",
                {"action": "turn", "root": self.root},
                self.root,
            )
        self.assertEqual((conv, exact, reason), ("convA", True, "tool_marker_pid"))
        self.assertEqual(live_conversations(self.root), 1)

    def test_two_windows_distinct_pid_chains_bind_to_their_own_conversation(self):
        args = {"action": "turn", "root": self.root}
        record_tool_call("convA", self.root, "antigravity",
                         "mcp_tokensafe_tokensafe_session_context", args,
                         host_pid=101, host_pid_chain=[101, 1])
        record_tool_call("convB", self.root, "antigravity",
                         "mcp_tokensafe_tokensafe_session_context", args,
                         host_pid=202, host_pid_chain=[202, 1])
        self.assertEqual(live_conversations(self.root), 2)
        with patch("tokensafe.host_session._host_chain", return_value=[101, 1]):
            self.assertEqual(
                resolve_conversation_details("mcp_tokensafe_tokensafe_session_context", args, self.root)[:2],
                ("convA", True),
            )
        with patch("tokensafe.host_session._host_chain", return_value=[202, 1]):
            self.assertEqual(
                resolve_conversation_details("mcp_tokensafe_tokensafe_session_context", args, self.root)[:2],
                ("convB", True),
            )
        # A shared Electron main process: no safe tie-break.
        with patch("tokensafe.host_session._host_chain", return_value=[1]):
            conv, exact, reason = resolve_conversation_details(
                "mcp_tokensafe_tokensafe_session_context", args, self.root,
            )
        self.assertEqual((conv, exact, reason), ("", False, "ambiguous_tool_marker"))

    def test_schema_upgrade_adds_conversation_id(self):
        legacy = os.path.join(self.tmp, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.execute("""
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                event_type TEXT NOT NULL,
                original_tokens INTEGER NOT NULL,
                optimized_tokens INTEGER NOT NULL,
                saved_tokens INTEGER NOT NULL,
                reduction_pct REAL NOT NULL,
                est_usd_saved REAL NOT NULL,
                details TEXT,
                measurement TEXT NOT NULL DEFAULT 'measured'
            )
        """)
        conn.execute("""
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                last_updated TEXT NOT NULL,
                total_original_tokens INTEGER DEFAULT 0,
                total_optimized_tokens INTEGER DEFAULT 0,
                total_saved_tokens INTEGER DEFAULT 0,
                total_usd_saved REAL DEFAULT 0.0
            )
        """)
        conn.execute("PRAGMA user_version = 7;")
        conn.commit()
        conn.close()

        tracker = MetricsTracker(db_path=legacy)
        with tracker._get_connection() as check:
            columns = {row[1] for row in check.execute("PRAGMA table_info(events)")}
            version = int(check.execute("PRAGMA user_version;").fetchone()[0])
        self.assertIn("conversation_id", columns)
        self.assertEqual(version, SCHEMA_VERSION)
        tracker.record_event("convA", "TOOL_CALL", 0, 0, conversation_id="convA")
        with tracker._get_connection() as check:
            row = check.execute(
                "SELECT conversation_id FROM events WHERE event_type = 'TOOL_CALL'"
            ).fetchone()
        self.assertEqual(row[0], "convA")


if __name__ == "__main__":
    unittest.main()
