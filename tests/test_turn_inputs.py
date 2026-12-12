"""Composition of one request: what a 134k prompt is actually made of.

`usage_turns` records the four billing buckets, which cannot answer "why is the
prompt this big". These tests pin the ledger that can: parts counted from the
request body (`measured`), a total only when the host sent no body
(`estimated`), and the burn warning that names the dominant part.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.burn_monitor import evaluate_burn_warnings
from tokensafe.metrics import MetricsTracker
from tokensafe.usage_ledger import update_from_transcript


class TestTurnInputsLedger(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp.name
        self.tracker = MetricsTracker()

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._saved

    def test_round_trip_and_latest_row_wins(self):
        self.tracker.record_turn_inputs("s1", [
            {"turn_index": 0, "total_tokens": 1000, "schema_tokens": 100,
             "history_tokens": 700, "tool_result_tokens": 150, "source": "measured"},
            {"turn_index": 1, "total_tokens": 5000, "schema_tokens": 100,
             "history_tokens": 4700, "tool_result_tokens": 150, "source": "measured"},
        ])
        latest = self.tracker.get_last_turn_inputs("s1")
        self.assertEqual(latest["turn_index"], 1)
        self.assertEqual(latest["total_tokens"], 5000)
        self.assertEqual(latest["source"], "measured")
        # Idempotent on (session, turn): a re-read of the same transcript updates.
        self.tracker.record_turn_inputs("s1", [
            {"turn_index": 1, "total_tokens": 5100, "schema_tokens": 100,
             "history_tokens": 4800, "tool_result_tokens": 150, "source": "measured"},
        ])
        self.assertEqual(self.tracker.get_last_turn_inputs("s1")["total_tokens"], 5100)
        self.assertIsNone(self.tracker.get_last_turn_inputs("nobody"))

    def test_a_rewritten_transcript_drops_old_composition(self):
        self.tracker.record_turn_inputs("s1", [{"turn_index": 0, "total_tokens": 900, "source": "measured"}])
        self.tracker.clear_usage_turns("s1")
        self.assertIsNone(self.tracker.get_last_turn_inputs("s1"))

    def test_an_up_to_date_database_still_gets_the_current_table(self):
        """The live DB hit user_version 11 with no `turn_inputs` table.

        The version bump and the table landed in different runs, and the
        `user_ver >= SCHEMA_VERSION` gate then short-circuited every later init,
        so the table was never created and nothing warned. Ensure it on the
        up-to-date path too.
        """
        import sqlite3
        from tokensafe import metrics as metrics_mod

        db = self.tracker.db_path
        conn = sqlite3.connect(db)
        try:
            conn.execute("DROP TABLE IF EXISTS turn_inputs")
            conn.execute("PRAGMA user_version = 11;")
            conn.commit()
        finally:
            conn.close()
        metrics_mod._INITIALIZED_METRICS_DBS.discard(db)
        metrics_mod.MetricsTracker()._init_db()
        conn = sqlite3.connect(db)
        try:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        finally:
            conn.close()
        self.assertIn("turn_inputs", tables)


class TestTranscriptComposition(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self._tmp.name, "data")
        self.tracker = MetricsTracker()
        self.transcript = os.path.join(self._tmp.name, "model-io-test.jsonl")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._saved

    def _write(self, body):
        with open(self.transcript, "w", encoding="utf-8") as handle:
            for line in body:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")

    def _line(self, prompt_tokens, request, model="glm-4.6"):
        return {
            "timestamp": "2026-12-12T10:00:00",
            "model": model,
            "request": request,
            "response": {
                "usage": {"inputTokens": prompt_tokens, "outputTokens": 40,
                          "cacheReadTokens": int(prompt_tokens * 0.9)},
                "text": "ok",
            },
        }

    def test_a_body_with_tools_and_a_tool_result_is_split(self):
        # The shape ZCode really writes: tools and the system prompt inside
        # `request.body`, the messages beside it in `request.messages`.
        request = {
            "body": {
                "system": [{"type": "text", "text": "You are a coding agent. " * 40}],
                "tools": [{"name": "read_file", "description": "Read a whole file."}],
            },
            "messages": [
                {"role": "user", "content": "find the bug in the money module"},
                {"role": "assistant", "content": "looking"},
                {"role": "tool", "tool_call_id": "c1", "content": "x" * 2000},
            ],
        }
        self._write([self._line(120_000, request)])
        update_from_transcript(self.transcript, "zcode", "sess", tracker=self.tracker)
        row = self.tracker.get_last_turn_inputs("sess")
        self.assertIsNotNone(row)
        self.assertEqual(row["total_tokens"], 120_000)
        self.assertEqual(row["source"], "measured")
        self.assertGreater(row["schema_tokens"], 0)
        self.assertGreater(row["tool_result_tokens"], row["history_tokens"])
        # The split never exceeds the prompt the provider reported.
        self.assertLessEqual(
            row["schema_tokens"] + row["history_tokens"] + row["tool_result_tokens"],
            120_000,
        )

    def test_the_system_prompt_counts_as_history_not_as_zero(self):
        request = {
            "body": {"system": [{"type": "text", "text": "rules " * 500}], "tools": []},
            "messages": [{"role": "user", "content": "hi"}],
        }
        self._write([self._line(50_000, request)])
        update_from_transcript(self.transcript, "zcode", "sess3", tracker=self.tracker)
        row = self.tracker.get_last_turn_inputs("sess3")
        self.assertGreater(row["history_tokens"], 100)

    def test_a_body_without_messages_stores_the_total_only(self):
        self._write([self._line(90_000, {"body": {"model": "glm-4.6"}})])
        update_from_transcript(self.transcript, "zcode", "sess2", tracker=self.tracker)
        row = self.tracker.get_last_turn_inputs("sess2")
        self.assertEqual(row["total_tokens"], 90_000)
        self.assertEqual(row["source"], "estimated")
        self.assertEqual((row["schema_tokens"], row["history_tokens"], row["tool_result_tokens"]), (0, 0, 0))


class TestHeavyInputWarning(unittest.TestCase):
    def _codes(self, **overrides):
        snapshot = {
            "agent": "zcode",
            "model": "glm-4.6",
            "turns_sampled": 5,
            "last_input_tokens": 134_000,
            "cache_hit_pct": 92.0,
            "last_cache_read_tokens": 123_000,
            "tool_schema_tokens": 6_000,
            "history_tokens": 104_000,
            "tool_result_tokens": 20_000,
            "active_parallel_sessions": 0,
            "reasoning_chars": 0,
            "visible_chars": 1000,
            "rate_limit_hits": {},
            "max_gap_seconds": 10.0,
        }
        snapshot.update(overrides)
        return {w["code"]: w["message"] for w in evaluate_burn_warnings(snapshot)}

    def test_history_dominance_names_history_and_a_fresh_session(self):
        message = self._codes()["heavy_input"]
        self.assertIn("history", message)
        self.assertIn("fresh session", message)
        # 134,000 - 6,000 schema - 20,000 tool results: the rest is conversation.
        self.assertIn("108,000", message)

    def test_schema_dominance_names_the_profile_switch(self):
        message = self._codes(history_tokens=10_000, tool_result_tokens=5_000,
                              tool_schema_tokens=70_000)["heavy_input"]
        self.assertIn("tool schemas", message)
        self.assertIn("TOKENSAFE_MCP_PROFILE=lean", message)

    def test_tool_result_dominance_names_expand(self):
        message = self._codes(history_tokens=20_000, tool_result_tokens=95_000,
                              tool_schema_tokens=6_000)["heavy_input"]
        self.assertIn("tool results", message)
        self.assertIn("expand", message)

    def test_below_the_threshold_it_stays_quiet(self):
        self.assertNotIn("heavy_input", self._codes(last_input_tokens=90_000))

    def test_without_a_body_it_names_no_cause(self):
        # No composition: naming one would be a guess the snapshot never read.
        self.assertNotIn("heavy_input", self._codes(history_tokens=0, tool_result_tokens=0,
                                                    tool_schema_tokens=0))


if __name__ == "__main__":
    unittest.main()
