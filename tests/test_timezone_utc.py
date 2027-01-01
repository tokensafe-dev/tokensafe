"""Timezone regressions: metrics store UTC instants, local time only for day keys.

Every script runs in a subprocess with TZ=Europe/Berlin (UTC+1/+2) so a naive
local wall-clock value differs from UTC by two hours and a regression cannot
pass by accident on a UTC machine.
"""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import os
import subprocess
import sys
import textwrap
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run_in_tz(tz: str, script: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["TZ"] = tz
    env["PYTHONPATH"] = REPO + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


class TestMetricsTimestampsAreUtc(unittest.TestCase):
    def test_recorded_event_is_utc_while_day_key_stays_local(self):
        proc = _run_in_tz("Europe/Berlin", """
            import os, tempfile
            from datetime import datetime, timezone
            from tokensafe.metrics import MetricsTracker

            tracker = MetricsTracker(db_path=os.path.join(tempfile.mkdtemp(), "metrics.db"))
            tracker.record_event("s1", "TOOL_READ", 1000, 200)
            with tracker._get_connection() as conn:
                stamp = conn.execute("SELECT timestamp FROM events").fetchone()[0]
                day_key = conn.execute("SELECT day_key FROM quota_daily").fetchone()[0]

            parsed = datetime.fromisoformat(stamp)
            assert parsed.tzinfo is None, "stored timestamp must stay naive UTC: %r" % stamp
            delta = abs((parsed.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds())
            assert delta < 120, "stored timestamp is shifted from UTC by %.0fs: %s" % (delta, stamp)
            # The quota day is the user's local calendar day.
            assert day_key == datetime.now().astimezone().date().isoformat(), day_key
            print("ok")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_first_event_epoch_matches_wall_clock(self):
        proc = _run_in_tz("Europe/Berlin", """
            import os, tempfile, time
            from tokensafe.metrics import MetricsTracker
            from tokensafe.protocol_enforcement import _first_event_epoch

            tracker = MetricsTracker(db_path=os.path.join(tempfile.mkdtemp(), "metrics.db"))
            tracker.record_event("s1", "TURN_START", 0, 0)
            epoch = _first_event_epoch(tracker, "s1")
            age = abs(time.time() - epoch)
            assert age < 120, "epoch is off by %.0fs" % age
            print("ok")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_legacy_local_rows_are_migrated_to_utc(self):
        proc = _run_in_tz("Europe/Berlin", """
            import os, sqlite3, tempfile
            from tokensafe.metrics import MetricsTracker, SCHEMA_VERSION, _INITIALIZED_METRICS_DBS

            db = os.path.join(tempfile.mkdtemp(), "metrics.db")
            tracker = MetricsTracker(db_path=db)
            tracker.record_event("s1", "TOOL_READ", 1000, 200)
            tracker.close()
            _INITIALIZED_METRICS_DBS.discard(db)

            # Simulate a pre-v12 database: local wall-clock row, old user_version.
            con = sqlite3.connect(db)
            con.execute("UPDATE events SET timestamp = '2026-06-15T10:00:00'")
            con.execute("PRAGMA user_version = 11")
            con.commit()
            con.close()

            reopened = MetricsTracker(db_path=db)
            with reopened._get_connection() as conn:
                stamp = conn.execute("SELECT timestamp FROM events").fetchone()[0]
                ver = conn.execute("PRAGMA user_version").fetchone()[0]
            assert stamp == "2026-06-15T08:00:00", stamp
            assert int(ver) == SCHEMA_VERSION, ver
            print("ok")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_telemetry_event_timestamp_is_utc(self):
        proc = _run_in_tz("Europe/Berlin", """
            import os, tempfile, time
            from tokensafe.metrics import MetricsTracker
            from tokensafe.telemetry_sync import _format_event_row

            tracker = MetricsTracker(db_path=os.path.join(tempfile.mkdtemp(), "metrics.db"))
            tracker.record_event("s1", "TOOL_READ", 1000, 200)
            with tracker._get_connection() as conn:
                row = dict(conn.execute("SELECT * FROM events").fetchone())
            formatted = _format_event_row(row, "inst")
            age = abs(time.time() - formatted["timestamp"])
            assert age < 120, "telemetry timestamp is off by %.0fs" % age
            print("ok")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_local_midnight_is_dst_correct(self):
        proc = _run_in_tz("Europe/Berlin", """
            from datetime import date
            from tokensafe.timeutil import local_midnight_utc_iso

            assert local_midnight_utc_iso(date(2026, 6, 15)) == "2026-06-14T22:00:00"
            assert local_midnight_utc_iso(date(2026, 1, 15)) == "2026-01-14T23:00:00"
            print("ok")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_stored_naive_timestamp_is_read_as_utc(self):
        proc = _run_in_tz("Europe/Berlin", """
            from tokensafe.timeutil import stored_ts_epoch
            from datetime import datetime, timezone

            epoch = stored_ts_epoch("2026-06-15T08:00:00")
            expected = datetime(2026, 6, 15, 8, 0, tzinfo=timezone.utc).timestamp()
            assert epoch == expected, (epoch, expected)
            print("ok")
        """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)


if __name__ == "__main__":
    unittest.main()
