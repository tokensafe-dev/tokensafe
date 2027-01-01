"""Damaged local files: a clear message or a fresh start, never a traceback or a lost file."""
import contextlib
import glob
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import tests._isolation  # noqa: F401


class TestDamagedFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def path(self, name, data):
        full = os.path.join(self.dir, name)
        with open(full, "wb") as fh:
            fh.write(data)
        return full

    def test_a_file_that_is_no_database_is_kept_and_replaced(self):
        from tokensafe.metrics import MetricsTracker

        db = self.path("metrics.db", b"not a database, just text and more text")
        self.path("metrics.db-wal", b"old log")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tracker = MetricsTracker(db_path=db)
        self.addCleanup(tracker.close)
        tracker.record_event("s", "TOOL_CALL", 10, 0, {"tool": "x"})
        kept = [p for p in glob.glob(db + ".damaged-*") if not p.endswith("-wal")]
        self.assertEqual(len(kept), 1)
        with open(kept[0], "rb") as fh:
            self.assertTrue(fh.read().startswith(b"not a database"))
        self.assertTrue(os.path.exists(kept[0] + "-wal"))
        self.assertIn(kept[0], err.getvalue())

    def test_a_healthy_or_empty_database_is_left_alone(self):
        from tokensafe.metrics import MetricsTracker

        for name, data in (("empty.db", b""), ("ok.db", None)):
            db = os.path.join(self.dir, name)
            if data is None:
                with contextlib.closing(sqlite3.connect(db)) as conn:
                    conn.execute("CREATE TABLE mine (a)")
                    conn.commit()
            else:
                self.path(name, data)
            MetricsTracker(db_path=db).close()
            self.assertEqual(glob.glob(db + ".damaged-*"), [])
        with contextlib.closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mine").fetchone()[0], 0)

    def test_the_cli_reports_an_unusable_database_in_one_line(self):
        from tokensafe import cli

        err = io.StringIO()
        with patch.object(cli, "_dispatch", side_effect=sqlite3.DatabaseError("database disk image is malformed")):
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
                cli.main(["status"])
        self.assertEqual(stop.exception.code, 1)
        self.assertIn("malformed", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_gateway_config(self):
        from tokensafe.mcp_gateway import load_gateway_config

        self.assertEqual(load_gateway_config(self.path("a.json", b"  \n")), {})
        good = b'\xef\xbb\xbf{"servers": {"s": {"command": "x"}}}'
        self.assertEqual(load_gateway_config(self.path("b.json", good)), {"s": {"command": "x"}})
        for data in (b"{broken", b"\xff\xfe\x00"):
            with self.assertRaisesRegex(ValueError, "c.json is not valid JSON"):
                load_gateway_config(self.path("c.json", data))

    def test_gateway_command_names_the_broken_file(self):
        from tokensafe import cli

        with self.assertRaisesRegex(SystemExit, "bad.json is not valid JSON"):
            cli.main(["gateway", "list", "--config", self.path("bad.json", b"{broken")])

    def test_wrap_never_prints_pass_for_a_failed_command(self):
        from tokensafe import cli

        script = self.path("t.py", b"print('collected 9 items\\n' + 'x\\n' * 6 + 'Coverage 40% is below 80%\\n"
                                   b"===== 9 passed in 0.10s =====')\nraise SystemExit(1)\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli._run_wrapped_command(f'"{sys.executable}" "{script}"')
        self.assertEqual(rc, 1)
        self.assertIn("Coverage 40%", out.getvalue())


if __name__ == "__main__":
    unittest.main()
