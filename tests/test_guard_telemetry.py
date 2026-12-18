"""Guard scan counters: scanned vs blocked per agent, and the doctor line.

A guard that blocks 2 of 18,525 run_command calls looks identical to a guard
that never ran until the scan count is recorded too. Every live shell scan
bumps data/guard_scans.json; `tokensafe doctor` prints the ratio.
"""

import json
import os
import tempfile
import unittest

from tokensafe import guard_telemetry
from tokensafe import metrics as metrics_mod


class _DataDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev = {
            key: os.environ.get(key)
            for key in ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")
        }
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp.name
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp.name, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()

    def tearDown(self):
        for key, value in self._prev.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        self._tmp.cleanup()


class TestGuardTelemetry(_DataDirTest):
    def test_counts_scanned_blocked_and_warned(self):
        for _ in range(3):
            guard_telemetry.record_scan("antigravity", decision="allow")
        guard_telemetry.record_scan("antigravity", decision="deny", check="SECRET_IN_COMMAND")
        guard_telemetry.record_scan("antigravity", decision="warn", check="GIT_PUSH_MAIN")
        snap = guard_telemetry.snapshot()
        entry = snap["agents"]["antigravity"]
        self.assertEqual(entry["scanned"], 5)
        self.assertEqual(entry["blocked"], 1)
        self.assertEqual(entry["warned"], 1)
        self.assertEqual(entry["by_check"], {"SECRET_IN_COMMAND": 1, "GIT_PUSH_MAIN": 1})
        self.assertIsInstance(snap["updated"], float)

    def test_format_line_shows_ratio_and_top_check(self):
        for _ in range(3):
            guard_telemetry.record_scan("antigravity", decision="allow")
        guard_telemetry.record_scan("antigravity", decision="deny", check="DESTRUCTIVE")
        line = guard_telemetry.format_line()
        self.assertIn("antigravity: 4 scanned", line)
        self.assertIn("1 blocked (25.00%)", line)
        self.assertIn("DESTRUCTIVE 1", line)

    def test_empty_state_says_no_scan_yet(self):
        line = guard_telemetry.format_line()
        self.assertIn("no shell command scanned yet", line)

    def test_guard_command_records_the_verdict(self):
        from tokensafe.adapter_core import guard_command

        guard_command("ls -la", "antigravity", session_id="gt1", cwd=self._tmp.name)
        guard_command("rm -rf / --no-preserve-root", "antigravity", session_id="gt1", cwd=self._tmp.name)
        entry = guard_telemetry.snapshot()["agents"]["antigravity"]
        self.assertGreaterEqual(entry["scanned"], 2)
        self.assertGreaterEqual(entry["blocked"], 1)

    def test_antigravity_hook_records_every_run_command(self):
        from hooks.pre_tool_use import _handle

        payload = {
            "conversationId": "gt_hook",
            "cwd": self._tmp.name,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "ls -la"}},
        }
        _handle(payload)
        _handle(payload)
        entry = guard_telemetry.snapshot()["agents"]["antigravity"]
        self.assertEqual(entry["scanned"], 2)
        self.assertEqual(entry["blocked"], 0)

    def test_doctor_prints_the_guard_scan_line(self):
        import contextlib
        import io

        from tokensafe import cli

        guard_telemetry.record_scan("antigravity", decision="allow")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["doctor"])
        out = buf.getvalue()
        self.assertIn("GUARD SCANS", out)
        self.assertIn("1 scanned", out)

    def test_corrupt_state_fails_open(self):
        path = os.path.join(self._tmp.name, "guard_scans.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        guard_telemetry.record_scan("antigravity", decision="allow")
        self.assertEqual(guard_telemetry.snapshot()["agents"]["antigravity"]["scanned"], 1)
        self.assertTrue(json.load(open(path, encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
