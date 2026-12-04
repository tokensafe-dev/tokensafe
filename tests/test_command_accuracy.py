"""Tests for command accuracy classification, rollout analyzer, telemetry, CLI, and panel."""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.cli import main as cli_main  # noqa: E402
from tokensafe.command_accuracy import analyze_rollout, classify_command  # noqa: E402
from tokensafe.metrics import MetricsTracker  # noqa: E402
from tokensafe.panel import data as panel_data  # noqa: E402
from tokensafe.project_memory import ProjectMemory  # noqa: E402


class CommandAccuracyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_acc_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data_dir = os.path.join(self.tmp, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.data_dir,
                "TOKENSAFE_DB_PATH": os.path.join(self.data_dir, "metrics.db"),
                "TOKENSAFE_HOME": os.path.join(self.tmp, "home"),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_classify_command_flags(self):
        s1 = classify_command("python3 -m unittest discover tests | tail -20", platform="darwin")
        self.assertTrue(s1["masked_exit"])
        self.assertTrue(s1["manual_test_runner"])
        self.assertTrue(s1["repairable"])

        s2 = classify_command("grep -rn foo src/", platform="darwin")
        self.assertTrue(s2["raw_search"])

        s3 = classify_command('pkill -f "foo(bar)"', platform="darwin")
        self.assertTrue(s3["unescaped_pkill"])

        with patch("tokensafe.command_sanitizer.shutil.which", return_value=None):
            s4 = classify_command("timeout 5 echo hi", platform="darwin")
        self.assertTrue(s4["timeout_darwin"])

    def test_rollout_fixture_matches_baseline_audit_counts(self):
        fixture = os.path.join(PROJECT_ROOT, "tests", "fixtures", "rollout_command_accuracy.jsonl")
        report = analyze_rollout(fixture)
        self.assertNotIn("error", report)
        self.assertEqual(report["total_calls"], 218)
        self.assertEqual(report["isError"], 12)
        self.assertEqual(report["apply_edits"]["failures"], 6)
        self.assertGreaterEqual(report["masked_exit"], 50)
        self.assertEqual(report["read_vs_smart_read"]["smart_read_file"], 0)
        self.assertAlmostEqual(report["accuracy"], 0.9037, delta=0.02)

    def test_project_memory_record_command_stores_error_class_and_blocked(self):
        mem = ProjectMemory(self.tmp)
        entry = mem.record_command(
            "python3 -m unittest discover tests",
            cwd=self.tmp,
            exit_code=1,
            error_class="masked_exit",
            blocked=True,
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry["error_class"], "masked_exit")
        self.assertTrue(entry["blocked"])
        self.assertEqual(entry["fail"], 1)

    def test_metrics_and_panel_overview_expose_command_accuracy(self):
        tracker = MetricsTracker()
        tracker.record_event("sess_acc", "TOOL_CALL", 0, 0, {"tool": "apply_edits"})
        tracker.record_event("sess_acc", "COMMAND_REPAIR", 0, 0, {"rule_class": 3})
        tracker.record_event("sess_acc", "READ_DEDUPE", 1000, 0, {"file": "a.py"})
        tracker.record_event("sess_acc", "COMMAND_SHAPE", 0, 0, {"error_class": "invalid_input", "invalid_input": True})
        panel_data.invalidate()
        ov = panel_data.overview()
        acc = ov.get("command_accuracy") or {}
        self.assertEqual(acc["repairs"], 1)
        self.assertEqual(acc["read_dedupes"], 1)
        self.assertEqual(acc["input_errors"], 1)
        self.assertIsNotNone(acc["accuracy"])

    def test_cli_transcripts_accuracy_json(self):
        fixture = os.path.join(PROJECT_ROOT, "tests", "fixtures", "rollout_command_accuracy.jsonl")
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as cm:
                cli_main(["transcripts", "--accuracy", "--json", "--path", fixture])
        self.assertEqual(cm.exception.code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(len(payload["results"]), 1)
        self.assertEqual(payload["results"][0]["total_calls"], 218)


if __name__ == "__main__":
    unittest.main()
