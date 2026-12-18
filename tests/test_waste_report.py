"""`tokensafe report --waste` builds from the metrics DB and writes nothing."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.cli import main
from tokensafe.metrics import MetricsTracker
from tokensafe.timeutil import utc_now_iso
from tokensafe.waste_report import build_waste_report, render_waste_report


class WasteReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_waste_")
        self.db = os.path.join(self.tmp, "metrics.db")
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": os.path.join(self.tmp, "data"),
            "TOKENSAFE_DB_PATH": self.db,
            "TOKENSAFE_TELEMETRY_DISABLED": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.tracker = MetricsTracker(db_path=self.db)

    def _section(self, report, key):
        for section in report["sections"]:
            if section["key"] == key:
                return section
        self.fail(f"section {key!r} missing")

    def test_sections_count_events_and_tokens(self):
        t = self.tracker
        t.record_event("s1", "READ_DEDUPE", 1200, 0, measurement="estimated")
        t.record_event("s1", "APPLY_EDITS_NO_PATH", 0, 0)
        t.record_event("s1", "MCP_FOLD", 5000, 800, measurement="estimated",
                       details={"tool": "smart_read_file"})
        t.record_event("s1", "TOOL_CALL", 0, 0,
                       details={"tool": "run_helper", "action": "expand"})
        t.record_event("s1", "LOOP_GUARD", 900, 0, measurement="estimated")
        t.record_event("s1", "GUARD_DESTRUCTIVE", 300, 0, measurement="estimated")
        t.record_event("s1", "WIRE_GUARD_BLOCK", 400, 0, measurement="estimated")
        now = utc_now_iso()
        t.record_usage_turns("s1", "zcode", [
            {"turn_index": 1, "ts": now, "model": "m", "fresh": 5000, "cache_read": 0},
            {"turn_index": 2, "ts": now, "model": "m", "fresh": 0, "cache_read": 9000},
        ])

        report = build_waste_report(days=7, tracker=t, project_root=self.tmp)

        self.assertEqual(report["days"], 7)
        self.assertEqual(self._section(report, "rereads")["count"], 1)
        self.assertEqual(self._section(report, "rereads")["tokens"], 1200)
        self.assertEqual(self._section(report, "edits_no_path")["count"], 1)
        self.assertEqual(self._section(report, "loops")["count"], 1)
        self.assertEqual(self._section(report, "loops")["tokens"], 900)
        large = self._section(report, "large_results")
        self.assertEqual(large["count"], 1)
        self.assertEqual(large["tokens"], 4200)
        fold_expand = self._section(report, "fold_expand")
        self.assertEqual(fold_expand["count"], 1)
        self.assertEqual(fold_expand["evidence"]["folds"], 1)
        self.assertEqual(self._section(report, "guards")["count"], 2)
        self.assertEqual(self._section(report, "guards")["tokens"], 700)
        cache = self._section(report, "cache_miss")
        self.assertEqual(cache["count"], 1)
        self.assertEqual(cache["tokens"], 5000)
        self.assertEqual(report["total_tokens"],
                         1200 + 900 + 4200 + 5000 + 700)
        for section in report["sections"]:
            self.assertTrue(section["action"], section["key"])

    def test_events_outside_the_window_are_ignored(self):
        t = self.tracker
        t.record_event("s1", "READ_DEDUPE", 1000, 0, measurement="estimated")
        t.record_event("s1", "APPLY_EDITS_NO_PATH", 0, 0)
        with t._get_connection() as conn:
            conn.execute("UPDATE events SET timestamp = '2020-01-01T00:00:00+00:00'")
        report = build_waste_report(days=7, tracker=t, project_root=self.tmp)
        self.assertEqual(report["events_scanned"], 0)
        self.assertEqual(self._section(report, "rereads")["count"], 0)
        self.assertEqual(report["total_tokens"], 0)

    def test_render_is_clean_for_an_empty_window(self):
        report = build_waste_report(days=7, tracker=self.tracker, project_root=self.tmp)
        text = render_waste_report(report)
        self.assertIn("No waste detected", text)
        self.assertNotIn("| Repeated reads |", text)

    def test_cli_report_waste_json(self):
        self.tracker.record_event("s1", "MCP_FOLD", 1000, 100, measurement="estimated",
                                  details={"tool": "scoped_search"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            main(["report", "--waste", "--days", "7", "--json"])
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["days"], 7)
        keys = {section["key"] for section in payload["sections"]}
        self.assertIn("large_results", keys)
        self.assertIn("cache_miss", keys)

    def test_cli_report_waste_text(self):
        self.tracker.record_event("s1", "READ_DEDUPE", 1500, 0, measurement="estimated")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            main(["report", "--waste"])
        out = buf.getvalue()
        self.assertIn("TokenSafe waste report", out)
        self.assertIn("Repeated reads", out)


if __name__ == "__main__":
    unittest.main()
