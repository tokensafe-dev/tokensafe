"""Honest savings report: measured headline, estimated and legacy apart.

Covers the user_version 7 lifetime split (pre-v7 rollup mass is legacy
unclassified, never measured), the v7 GUARD_* relabel, the measured-first
Markdown/terminal/HTML report and SessionStart banner, per-row basis markers,
and the file-size counterfactual for blocked junk reads.
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe import metrics as metrics_mod
from tokensafe.metrics import MetricsTracker, SCHEMA_VERSION, source_basis

_V6_LIFETIME_DDL = """
    CREATE TABLE lifetime_aggregates (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        total_events INTEGER DEFAULT 0,
        total_original_tokens INTEGER DEFAULT 0,
        total_optimized_tokens INTEGER DEFAULT 0,
        total_saved_tokens INTEGER DEFAULT 0,
        total_usd_saved REAL DEFAULT 0.0,
        breakdown TEXT DEFAULT '{}',
        pruned_synced_orig_tokens INTEGER NOT NULL DEFAULT 0,
        pruned_synced_saved_tokens INTEGER NOT NULL DEFAULT 0,
        pruned_synced_usd REAL NOT NULL DEFAULT 0.0
    )
"""


class _TrackerCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_honest_")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self.db_path = os.path.join(self._tmp, "metrics.db")
        for key, value in (("TOKENSAFE_DB_PATH", self.db_path), ("TOKENSAFE_TELEMETRY_DISABLED", "1")):
            prev = os.environ.get(key)
            os.environ[key] = value
            self.addCleanup(self._restore_env, key, prev)
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.tracker = MetricsTracker(self.db_path)
        self.addCleanup(self.tracker.close)

    @staticmethod
    def _restore_env(key, prev):
        if prev is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = prev

    def _make_v6_with_legacy_rollup(self, saved=1_000_000, orig=1_200_000, usd=3.0):
        """Rewinds the DB to a v6 shape whose lifetime rollup has no split."""
        self.tracker.close()
        con = sqlite3.connect(self.db_path)
        con.execute("DROP TABLE lifetime_aggregates")
        con.execute(_V6_LIFETIME_DDL)
        con.execute(
            "INSERT INTO lifetime_aggregates (id, total_events, total_original_tokens, total_optimized_tokens,"
            " total_saved_tokens, total_usd_saved, breakdown) VALUES (1, 10, ?, ?, ?, ?,"
            " '{\"HISTORY_FOLD\": {\"count\": 10, \"saved\": 1000000, \"estimated_saved\": 0}}')",
            (orig, orig - saved, saved, usd),
        )
        con.execute("PRAGMA user_version = 6")
        con.commit()
        con.close()
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.tracker = MetricsTracker(self.db_path)
        self.addCleanup(self.tracker.close)


class TestLifetimeSplitMigration(_TrackerCase):
    def test_fresh_db_is_current_schema_with_split_columns(self):
        con = sqlite3.connect(self.db_path)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        cols = {r[1] for r in con.execute("PRAGMA table_info(lifetime_aggregates)")}
        for col in ("measured_saved_tokens", "estimated_saved_tokens", "measured_usd_saved",
                    "estimated_usd_saved", "measured_original_tokens", "estimated_original_tokens"):
            self.assertIn(col, cols)

    def test_pre_v7_rollup_is_legacy_not_measured(self):
        self._make_v6_with_legacy_rollup()
        s = self.tracker.get_summary()
        self.assertEqual(s["total_saved_tokens_legacy"], 1_000_000)
        self.assertEqual(s["total_saved_tokens_measured"], 0)
        self.assertEqual(s["total_saved_tokens_estimated"], 0)
        self.assertAlmostEqual(s["total_usd_saved_legacy"], 3.0)
        self.assertEqual(s["total_usd_saved_measured"], 0.0)
        # Compatibility sum still carries everything.
        self.assertEqual(s["total_saved_tokens"], 1_000_000)

    def test_post_migration_prune_fills_split_and_keeps_legacy(self):
        self._make_v6_with_legacy_rollup()
        self.tracker.record_event("s", "TOOL_READ", 1000, 200)       # +800 measured
        self.tracker.record_event("s", "HISTORY_FOLD", 5000, 1000)   # +4000 estimated
        self.tracker.record_event("s", "TOOL_READ", 100, 50)         # +50 measured (kept active)
        self.tracker.prune(max_events=1, vacuum=False)
        s = self.tracker.get_summary()
        self.assertEqual(s["total_saved_tokens_legacy"], 1_000_000)
        self.assertEqual(s["total_saved_tokens_measured"], 850)
        self.assertEqual(s["total_saved_tokens_estimated"], 4000)
        self.assertEqual(s["total_original_tokens_measured"], 1100)
        self.assertAlmostEqual(s["measured_reduction_pct"], round(850 / 1100 * 100, 1))
        self.assertAlmostEqual(s["total_usd_saved_measured"], 850 * metrics_mod.USD_PER_TOKEN, delta=1e-4)
        self.assertAlmostEqual(s["total_usd_saved_estimated"], 4000 * metrics_mod.USD_PER_TOKEN, delta=1e-4)
        self.assertAlmostEqual(s["total_usd_saved_legacy"], 3.0, delta=1e-4)

    def test_v7_relabels_legacy_guard_rows(self):
        self.tracker.close()
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO events (session_id, timestamp, event_type, original_tokens, optimized_tokens,"
            " saved_tokens, reduction_pct, est_usd_saved, details, measurement)"
            " VALUES ('s', '2026-01-01', 'GUARD_GIT_SECRET_STAGING', 300, 0, 300, 100, 0.0009, '{}', 'measured')"
        )
        con.execute(
            "INSERT INTO events (session_id, timestamp, event_type, original_tokens, optimized_tokens,"
            " saved_tokens, reduction_pct, est_usd_saved, details, measurement)"
            " VALUES ('s', '2026-01-01', 'TOOL_LEDGER', 900, 100, 800, 88.9, 0.0024, '{}', 'measured')"
        )
        con.execute("PRAGMA user_version = 6")
        con.commit()
        con.close()
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        s = MetricsTracker(self.db_path).get_summary()
        self.assertEqual(s["total_saved_tokens_estimated"], 300)
        self.assertEqual(s["total_saved_tokens_measured"], 800)

    def test_stale_edit_ask_defaults_to_estimated(self):
        r = self.tracker.record_event("s", "STALE_EDIT_ASK", 2000, 0)
        self.assertEqual(r["measurement"], "estimated")

    def test_repo_compute_defaults_to_estimated(self):
        r = self.tracker.record_event("s", "REPO_COMPUTE", 4000, 1000)
        self.assertEqual(r["measurement"], "estimated")

    def test_v13_relabels_repo_compute_and_refunds_quota(self):
        from tokensafe.timeutil import local_day_key, utc_now_iso

        now_iso = utc_now_iso()
        day = local_day_key()
        self.tracker.close()
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO events (session_id, timestamp, event_type, original_tokens, optimized_tokens,"
            " saved_tokens, reduction_pct, est_usd_saved, details, measurement, conversation_id)"
            " VALUES ('s', ?, 'REPO_COMPUTE', 6500, 1500, 5000, 76.9, 0.015, '{}', 'measured', 'c1')",
            (now_iso,),
        )
        con.execute(
            "INSERT INTO events (session_id, timestamp, event_type, original_tokens, optimized_tokens,"
            " saved_tokens, reduction_pct, est_usd_saved, details, measurement, conversation_id)"
            " VALUES ('s', ?, 'TOOL_READ', 900, 400, 500, 55.6, 0.0015, '{}', 'measured', 'c1')",
            (now_iso,),
        )
        con.execute(
            "INSERT INTO conversation_totals (conversation_id, measured_saved, estimated_saved,"
            " first_event_at, updated_at) VALUES ('c1', 5500, 0, ?, ?)",
            (now_iso, now_iso),
        )
        con.execute(
            "INSERT INTO quota_daily (day_key, measured_saved, updated_at) VALUES (?, 5500, ?)",
            (day, now_iso),
        )
        con.execute("PRAGMA user_version = 12")
        con.commit()
        con.close()
        mirror_path = self.tracker._quota_mirror_path()
        with open(mirror_path, "w", encoding="utf-8") as f:
            json.dump({"days": {day: 5500}, "server_floor": 0, "server_floor_ts": 0}, f)
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self.tracker = MetricsTracker(self.db_path)
        self.addCleanup(self.tracker.close)

        con = sqlite3.connect(self.db_path)
        self.addCleanup(con.close)
        labels = dict(con.execute("SELECT event_type, measurement FROM events").fetchall())
        self.assertEqual(labels["REPO_COMPUTE"], "estimated")
        self.assertEqual(labels["TOOL_READ"], "measured")
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        quota = con.execute(
            "SELECT measured_saved FROM quota_daily WHERE day_key = ?", (day,)
        ).fetchone()[0]
        self.assertEqual(quota, 500)
        conv = con.execute(
            "SELECT measured_saved, estimated_saved FROM conversation_totals WHERE conversation_id = 'c1'"
        ).fetchone()
        self.assertEqual(tuple(conv), (500, 5000))
        with open(mirror_path, "r", encoding="utf-8") as f:
            mirror = json.load(f)
        self.assertEqual(mirror["days"].get(day), 500)
        summary = self.tracker.get_summary()
        self.assertEqual(summary["total_saved_tokens_measured"], 500)
        self.assertEqual(summary["total_saved_tokens_estimated"], 5000)

    def test_reset_clears_split(self):
        self.tracker.record_event("s", "TOOL_READ", 1000, 200)
        self.tracker.prune(max_events=0, vacuum=False)
        self.tracker.reset()
        s = self.tracker.get_summary()
        self.assertEqual(s["total_saved_tokens_measured"], 0)
        self.assertEqual(s["total_saved_tokens_legacy"], 0)


class TestSourceBasis(unittest.TestCase):
    def test_markers(self):
        self.assertEqual(source_basis("TOOL_LEDGER", {"saved": 10, "estimated_saved": 0}), "measured")
        self.assertEqual(source_basis("HISTORY_FOLD", {"saved": 10, "estimated_saved": 10}), "estimated")
        self.assertEqual(source_basis("PROMPT", {"saved": 10, "estimated_saved": 6}), "mixed")
        # GUARD_* is always a counterfactual, whatever the legacy labels said.
        self.assertEqual(source_basis("GUARD_GIT_SECRET_STAGING", {"saved": 10, "estimated_saved": 4}), "estimated")
        # An estimated type with only legacy 'measured' labels still reads estimated.
        self.assertEqual(source_basis("DIR_LIST", {"saved": 10, "estimated_saved": 0}), "estimated")


class TestHonestReport(_TrackerCase):
    def _seed(self):
        self.tracker.record_event("s", "TOOL_LEDGER", 10_000, 2_000, measurement="measured")  # +8,000 measured
        self.tracker.record_event("s", "GUARD_JUNK_READ", 4_000, 0)                          # +4,000 estimated

    def test_markdown_headline_is_measured_with_estimated_apart(self):
        from tokensafe.dashboard import Dashboard
        self._seed()
        md = Dashboard(self.tracker).render_markdown()
        self.assertIn("# ⚡ TokenSafe Context & Token Optimizer Report", md)
        self.assertIn("**Measured savings:** **8,000 tokens**", md)
        self.assertIn("| **Measured Tokens Saved** | **8,000 tokens**", md)
        self.assertIn("Estimated savings (counterfactual, not measured) | 4,000 tokens", md)
        # No summed headline and no blended reduction / USD figure.
        self.assertNotIn("Total Tokens Saved", md)
        self.assertNotIn("12,000", md)
        self.assertNotIn("Cumulative Resource Efficiency", md)
        self.assertIn("≈$0.02 USD", md)  # 8,000 measured tokens × $3/M
        # Per-row basis markers in the source table.
        self.assertIn("| Pipeline Stage | Basis | Events | Tokens Saved |", md)
        self.assertIn("| **Tool Result Ledger (proxy)** | measured | 1 |", md)
        self.assertIn("| **GUARD_JUNK_READ** | estimated | 1 |", md)
        # No legacy line on a fresh DB.
        self.assertNotIn("Legacy rollup", md)

    def test_markdown_shows_legacy_line_separately(self):
        from tokensafe.dashboard import Dashboard
        self._make_v6_with_legacy_rollup()
        self._seed()
        md = Dashboard(self.tracker).render_markdown()
        self.assertIn("**Measured savings:** **8,000 tokens**", md)
        self.assertIn("Legacy rollup (unclassified) | 1,000,000 tokens", md)

    def test_terminal_and_html_lead_with_measured(self):
        from tokensafe.dashboard import Dashboard
        self._seed()
        dash = Dashboard(self.tracker)
        text = dash.render_terminal()
        self.assertIn("Measured Tokens Saved:", text)
        self.assertIn("Estimated (not measured):", text)
        self.assertNotIn("Total Tokens Saved", text)
        html = dash.render_html()
        self.assertIn("Measured Tokens Saved", html)
        self.assertIn("Estimated (not measured)", html)
        self.assertNotIn(">Total Tokens Saved<", html)

    def test_cumulative_banner_prefers_measured(self):
        from tokensafe.adapter_core import format_cumulative_banner
        self._seed()
        banner = format_cumulative_banner(self.tracker)
        self.assertTrue(banner.startswith("[TokenSafe Cumulative: 8.0K measured tokens saved"), banner)
        self.assertIn("+4.0K estimated, not measured", banner)
        self.assertNotIn("12.0K", banner)

    def test_savings_report_exposes_split(self):
        from tokensafe.savings import build_savings_report
        self._seed()
        report = build_savings_report(self.tracker)
        self.assertEqual(report["saved_tokens_measured"], 8000)
        self.assertEqual(report["saved_tokens_estimated"], 4000)
        self.assertEqual(report["saved_tokens_legacy_unclassified"], 0)
        self.assertEqual(report["last_event"]["measurement"], "estimated")


class TestJunkReadCounterfactual(_TrackerCase):
    def _last_junk_event(self):
        events = [e for e in self.tracker.get_recent_events(limit=5) if e["event_type"] == "GUARD_JUNK_READ"]
        self.assertTrue(events)
        return events[0]

    def test_uses_real_file_size_relative_to_cwd(self):
        from tokensafe.adapter_core import guard_read
        proj = os.path.join(self._tmp, "proj")
        os.makedirs(proj)
        with open(os.path.join(proj, "package-lock.json"), "w", encoding="utf-8") as fh:
            fh.write("x" * 8000)  # 8,000 bytes -> 2,000 tokens (bytes/4)
        verdict = guard_read("package-lock.json", "claude", "s_junk", cwd=proj)
        self.assertEqual(verdict["decision"], "deny")
        self.assertEqual(verdict["saved_tokens"], 2000)
        ev = self._last_junk_event()
        self.assertEqual(ev["original_tokens"], 2000)
        self.assertEqual(ev["measurement"], "estimated")
        self.assertEqual(ev["details"]["estimate_basis"], "file_size_bytes/4")

    def test_large_file_is_capped_at_one_read(self):
        from tokensafe.adapter_core import guard_read
        path = os.path.join(self._tmp, "yarn.lock")
        with open(path, "wb") as fh:
            fh.truncate(4_000_000)  # sparse 4 MB -> capped
        self.assertEqual(guard_read(path, "claude", "s_big")["saved_tokens"], 25_000)

    def test_missing_file_keeps_labelled_constant(self):
        from tokensafe.adapter_core import guard_read
        verdict = guard_read("/nonexistent/dir/bun.lock", "cursor", "s_missing")
        self.assertEqual(verdict["saved_tokens"], 4000)
        ev = self._last_junk_event()
        self.assertEqual(ev["measurement"], "estimated")
        self.assertEqual(ev["details"]["estimate_basis"], "constant_floor")


if __name__ == "__main__":
    unittest.main()
