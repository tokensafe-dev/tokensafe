import unittest
import tempfile
import os
import sqlite3
from unittest.mock import patch

from tokensafe.metrics import MetricsTracker

class TestMetricsTracker(unittest.TestCase):
    def setUp(self):
        self.temp_db = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.temp_db.close()
        self.tracker = MetricsTracker(db_path=self.temp_db.name)

    def tearDown(self):
        # Windows cannot unlink a database that still has an open handle.
        self.tracker.close()
        if os.path.exists(self.temp_db.name):
            os.remove(self.temp_db.name)

    def test_record_and_summary(self):
        res = self.tracker.record_event(
            session_id="test_sess_1",
            event_type="PROMPT",
            original_tokens=100,
            optimized_tokens=40,
            details={"action": "REFACTOR"}
        )
        self.assertEqual(res["saved_tokens"], 60)
        self.assertEqual(res["reduction_pct"], 60.0)

        summary = self.tracker.get_summary()
        self.assertEqual(summary["total_saved_tokens"], 60)
        self.assertEqual(summary["total_original_tokens"], 100)
        self.assertEqual(summary["overall_reduction_pct"], 60.0)
        self.assertEqual(summary["total_events"], 1)

    def test_reset(self):
        self.tracker.record_event("sess", "PROMPT", 50, 20)
        self.tracker.reset()
        summary = self.tracker.get_summary()
        self.assertEqual(summary["total_saved_tokens"], 0)
        self.assertEqual(summary["total_events"], 0)

    def test_prune_by_max_events(self):
        # Record 10 events
        for i in range(10):
            self.tracker.record_event(
                session_id=f"sess_{i}",
                event_type="PROMPT" if i % 2 == 0 else "COMMAND_FILTER",
                original_tokens=100,
                optimized_tokens=40
            )

        summary_before = self.tracker.get_summary()
        self.assertEqual(summary_before["total_events"], 10)
        self.assertEqual(summary_before["total_saved_tokens"], 600)
        self.assertEqual(summary_before["total_original_tokens"], 1000)

        # Prune down to 3 most recent events
        res = self.tracker.prune(max_events=3, vacuum=True)
        self.assertEqual(res["pruned_events"], 7)

        # Raw events in db should now be 3
        recent = self.tracker.get_recent_events(limit=20)
        self.assertEqual(len(recent), 3)

        # But cumulative summary MUST preserve all 10 events and 600 saved tokens!
        summary_after = self.tracker.get_summary()
        self.assertEqual(summary_after["total_events"], 10)
        self.assertEqual(summary_after["total_saved_tokens"], 600)
        self.assertEqual(summary_after["total_original_tokens"], 1000)
        self.assertEqual(summary_after["overall_reduction_pct"], 60.0)
        self.assertEqual(summary_after["breakdown"]["PROMPT"]["count"], 5)
        self.assertEqual(summary_after["breakdown"]["COMMAND_FILTER"]["count"], 5)

    def test_prune_by_days(self):
        from datetime import datetime, timedelta
        # Insert an old event (40 days ago) and a new one
        self.tracker.record_event("sess_old", "TOOL_READ", 200, 50)
        old_time = (datetime.now() - timedelta(days=40)).isoformat()

        with self.tracker._get_connection() as conn:
            conn.execute("UPDATE events SET timestamp = ? WHERE session_id = 'sess_old'", (old_time,))

        self.tracker.record_event("sess_new", "TOOL_READ", 300, 100)

        # Prune older than 30 days
        res = self.tracker.prune(days=30, vacuum=True)
        self.assertEqual(res["pruned_events"], 1)

        recent = self.tracker.get_recent_events(limit=10)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["session_id"], "sess_new")

        # Summary must still reflect both events (200-50=150 + 300-100=200 => 350 saved)
        summary = self.tracker.get_summary()
        self.assertEqual(summary["total_events"], 2)
        self.assertEqual(summary["total_saved_tokens"], 350)
        self.assertEqual(summary["total_original_tokens"], 500)

    def test_reset_clears_lifetime_aggregates(self):
        self.tracker.record_event("s1", "PROMPT", 100, 40)
        self.tracker.prune(max_events=0, vacuum=False)  # prune all into lifetime
        summary = self.tracker.get_summary()
        self.assertEqual(summary["total_saved_tokens"], 60)

        self.tracker.reset()
        summary_reset = self.tracker.get_summary()
        self.assertEqual(summary_reset["total_saved_tokens"], 0)
        self.assertEqual(summary_reset["total_events"], 0)
        self.assertEqual(summary_reset["breakdown"], {})

    def test_weekly_saved_window(self):
        from datetime import datetime, timedelta
        # Old event (10 days ago) must fall outside the rolling 7-day window
        self.tracker.record_event("w_old", "TOOL_READ", 200, 50)
        old_time = (datetime.now() - timedelta(days=10)).isoformat()
        with self.tracker._get_connection() as conn:
            conn.execute("UPDATE events SET timestamp = ? WHERE session_id = 'w_old'", (old_time,))
        self.tracker.record_event("w_new", "TOOL_READ", 300, 100)

        weekly = self.tracker.get_weekly_saved()
        self.assertEqual(weekly["events"], 1)
        self.assertEqual(weekly["saved_tokens"], 200)
        self.assertGreater(weekly["usd_saved"], 0)

    def test_weekly_saved_empty_db(self):
        weekly = self.tracker.get_weekly_saved()
        self.assertEqual(weekly, {
            "events": 0, "saved_tokens": 0, "usd_saved": 0.0,
            "events_estimated": 0, "saved_tokens_estimated": 0, "usd_saved_estimated": 0.0,
        })

    def test_weekly_saved_headline_is_measured_only(self):
        self.tracker.record_event("w", "TOOL_READ", 300, 100)        # +200 measured
        self.tracker.record_event("w", "GUARD_JUNK_READ", 4000, 0)   # +4000 estimated
        weekly = self.tracker.get_weekly_saved()
        self.assertEqual(weekly["saved_tokens"], 200)
        self.assertEqual(weekly["events"], 1)
        self.assertEqual(weekly["saved_tokens_estimated"], 4000)
        self.assertEqual(weekly["events_estimated"], 1)

    def test_vacuum(self):
        self.tracker.record_event("s1", "PROMPT", 100, 40)
        self.tracker.vacuum()  # Should execute without errors


class TestMetricsConnectionsAndBatching(unittest.TestCase):
    """Hook-side costs: one connection per tracker/thread, one query per batch."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_metrics_conn_")
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "metrics.db")
        self.tracker = MetricsTracker(db_path=self.db_path)
        self.addCleanup(self.tracker.close)

    def test_a_tracker_reuses_one_connection(self):
        with self.tracker._get_connection() as first:
            pass
        with self.tracker._get_connection() as second:
            pass
        self.assertIs(first, second)
        self.assertEqual(len(self.tracker._conns), 1)

    def test_the_connection_is_reopened_when_the_database_file_is_replaced(self):
        with self.tracker._get_connection() as first:
            pass
        replacement = self.db_path + ".new"
        copy = sqlite3.connect(replacement)
        copy.execute("CREATE TABLE marker (x INTEGER)")
        copy.commit()
        copy.close()
        os.replace(replacement, self.db_path)

        with self.tracker._get_connection() as second:
            self.assertIsNot(first, second)
            self.assertIsNotNone(second.execute("SELECT COUNT(*) FROM marker").fetchone())

    def test_get_last_events_batches_and_matches_single_lookups(self):
        self.tracker.record_event("s1", "PROMPT", 100, 40)
        self.tracker.record_event("s1", "GUARD_RAW_CODE_SEARCH", 100, 0, {"query": "x"})
        self.tracker.record_event("s1", "PROMPT", 200, 50)
        self.tracker.record_event("s2", "PROMPT", 300, 100)

        batched = self.tracker.get_last_events(
            "s1", ["PROMPT", "GUARD_RAW_CODE_SEARCH", "BUDGET_WARNING"]
        )
        self.assertEqual(set(batched), {"PROMPT", "GUARD_RAW_CODE_SEARCH"})
        self.assertEqual(batched["PROMPT"]["original_tokens"], 200)
        self.assertEqual(batched["GUARD_RAW_CODE_SEARCH"]["details"], {"query": "x"})
        self.assertEqual(self.tracker.get_last_event("s1", "PROMPT")["id"], batched["PROMPT"]["id"])
        self.assertIsNone(self.tracker.get_last_event("s1", "BUDGET_WARNING"))

    def test_turn_summary_reads_savings_since_prompt_marker(self):
        self.tracker.record_event("conv1", "TURN_START", 0, 0, {"root": "/repo/a"})
        self.tracker.record_event(
            "conv1", "PROMPT", 1000, 600, {"action": "REFACTOR"}, measurement="measured"
        )
        self.tracker.record_event("mcp:zcode", "TOOL_CALL", 0, 0, {"tool": "scoped_search"})
        self.tracker.record_event("other_conv", "TOOL_CALL", 0, 0, {"tool": "leak"})

        turn = self.tracker.get_turn_summary(root="/repo/a", session_id="mcp:zcode")
        self.assertEqual(turn["basis"], "measured")
        self.assertEqual(turn["saved_tokens"], 400)
        self.assertEqual(turn["steps"], 1)
        self.assertEqual(turn["turn_events"], 2)
        self.assertGreaterEqual(turn["total_measured_tokens"], 400)
        self.assertIsNotNone(turn["since"])
        self.assertFalse(any(
            e["event_type"] in ("TOOL_CALL", "TURN_START")
            for e in self.tracker.get_recent_events(limit=10)
        ))

    def test_turn_summary_without_marker_is_unknown(self):
        self.tracker.record_event("mcp:zcode", "TOOL_CALL", 0, 0, {"tool": "scoped_search"})
        turn = self.tracker.get_turn_summary(root="/repo/a", session_id="mcp:zcode")
        self.assertEqual(turn["basis"], "unknown")
        self.assertEqual(turn["saved_tokens"], 0)
        self.assertEqual(turn["steps"], 0)
        self.assertIsNone(turn["since"])

    def test_the_batch_issues_exactly_one_query(self):
        self.tracker.record_event("s1", "PROMPT", 100, 40)
        with patch.object(self.tracker, "_get_connection", wraps=self.tracker._get_connection) as opened:
            self.tracker.get_last_events("s1", ["PROMPT", "GUARD_RAW_CODE_SEARCH", "BUDGET_WARNING"])
        self.assertEqual(opened.call_count, 1)

    def test_initialisation_and_the_first_query_share_a_connection(self):
        tracker = MetricsTracker(db_path=os.path.join(self._tmp.name, "shared.db"))
        self.addCleanup(tracker.close)
        with tracker._get_connection() as conn:
            pass
        self.assertEqual(list(tracker._conns.values())[0][0], conn)

class TestUsageSessionsContextSchema(unittest.TestCase):
    """A v5 database must gain the context/cache columns without losing rows."""

    def test_v5_database_gains_columns_and_keeps_rows(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_metrics_v5_")
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        db = os.path.join(tmp, "metrics.db")
        con = sqlite3.connect(db)
        con.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, timestamp TEXT, "
            "event_type TEXT, original_tokens INTEGER, optimized_tokens INTEGER, saved_tokens INTEGER, "
            "reduction_pct REAL, est_usd_saved REAL, details TEXT, measurement TEXT)"
        )
        con.execute(
            "CREATE TABLE usage_sessions (session_id TEXT PRIMARY KEY, updated_at TEXT NOT NULL, "
            "agent TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'measured', "
            "llm_turns INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0, "
            "input_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0, "
            "output_tokens INTEGER NOT NULL DEFAULT 0, reasoning_chars INTEGER NOT NULL DEFAULT 0, "
            "visible_chars INTEGER NOT NULL DEFAULT 0, offset INTEGER NOT NULL DEFAULT 0)"
        )
        con.execute("INSERT INTO usage_sessions (session_id, updated_at, output_tokens) VALUES ('old', '2026-01-01', 123)")
        con.execute("PRAGMA user_version = 5")
        con.commit()
        con.close()

        tracker = MetricsTracker(db_path=db)
        self.addCleanup(tracker.close)
        row = tracker.get_usage_session("old")
        self.assertEqual(row["output_tokens"], 123)
        for column in ("peak_context_tokens", "last_context_tokens", "compactions", "miss_tokens", "miss_events"):
            self.assertEqual(row[column], 0)

        tracker.upsert_usage(
            session_id="old", agent="zcode", model="m", source="measured", llm_turns=1, tool_calls=0,
            input_tokens=10, cache_read_tokens=9, output_tokens=1, reasoning_chars=0, visible_chars=0, offset=1,
            peak_context_tokens=874_012, last_context_tokens=451_797, compactions=6, miss_tokens=1000, miss_events=2,
        )
        updated = tracker.get_usage_session("old")
        self.assertEqual(updated["peak_context_tokens"], 874_012)
        self.assertEqual(updated["compactions"], 6)
        self.assertEqual(updated["miss_events"], 2)


class ToolAdoptionTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        from tokensafe.metrics import MetricsTracker
        self.tracker = MetricsTracker(db_path=self.tmp.name)

    def tearDown(self):
        self.tracker.close()
        if os.path.exists(self.tmp.name):
            os.remove(self.tmp.name)

    def test_counts_repo_map_views_and_actions(self):
        tr = self.tracker
        tr.record_event("s1", "TOOL_CALL", 0, 0, details={"tool": "repo_map", "view": "graph"})
        tr.record_event("s1", "TOOL_CALL", 0, 0, details={"tool": "repo_map", "view": "tree"})
        tr.record_event("s2", "TOOL_CALL", 0, 0, details={"tool": "repo_map"})  # legacy row
        tr.record_event("s2", "TOOL_CALL", 0, 0, details={"tool": "scoped_search", "mode": "regex"})
        tr.record_event("s2", "TOOL_CALL", 0, 0, details={"tool": "run_helper", "action": "guard"})
        tr.record_event("s2", "TOOL_CALL", 0, 0, details={"tool": "oumv", "action": "brief"})
        tr.record_event("s2", "TOOL_CALL", 0, 0, details={"tool": "smart_read_file"})
        adoption = tr.get_tool_adoption()
        self.assertEqual(adoption["repo_map"]["graph"], 1)
        self.assertEqual(adoption["repo_map"]["tree"], 1)
        self.assertEqual(adoption["repo_map"]["unknown"], 1)
        self.assertEqual(adoption["repo_map_sessions"]["graph"], 1)
        self.assertEqual(adoption["oumv_actions"], {"brief": 1})
        self.assertEqual(adoption["scoped_search_modes"], {"regex": 1})
        self.assertEqual(adoption["run_helper_actions"], {"guard": 1})
        self.assertEqual(adoption["smart_read_file"], {"calls": 1, "sessions": 1})
        self.assertEqual(adoption["god_nodes"], {"calls": 1, "sessions": 1})


if __name__ == "__main__":
    unittest.main()
