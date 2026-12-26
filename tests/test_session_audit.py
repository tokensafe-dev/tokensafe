"""Unit tests for local recent-session self-audit (`tokensafe doctor --audit-recent`)."""

import io
import json
import os
import shutil
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from tokensafe import error_telemetry, session_audit
from tokensafe.commands import misc as misc_cmd
from tokensafe.metrics import MetricsTracker


class SessionAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_saudit_")
        self.db = os.path.join(self.tmp, "metrics.db")
        self.log = os.path.join(self.tmp, "proxy.log")
        self.swallowed = os.path.join(self.tmp, "swallowed_errors.json")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.tmp,
                "TOKENSAFE_DB_PATH": self.db,
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
                "TOKENSAFE_TESTS": "1",
            },
        )
        self._env.start()
        error_telemetry.reset()
        self.addCleanup(self._env.stop)
        self.addCleanup(error_telemetry.reset)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_clean_data_dir_reports_clean(self):
        report = session_audit.audit_recent_sessions(days=7, data_dir=self.tmp, db_path=self.db, proxy_log_path=self.log)
        self.assertEqual(report["status"], "clean")
        self.assertTrue(report["ok"])
        self.assertEqual(report["findings"], [])
        self.assertIn("OK:", session_audit.render_session_audit(report))

    def test_surfaces_unknown_unbound_parse_drop_swallowed_and_http_errors_without_leaking_secrets(self):
        tracker = MetricsTracker(db_path=self.db)
        tracker.record_event("mcp:ag", "UNKNOWN_TOOL", 0, 0, details={"tool": "bad"}, conversation_id="c1")
        tracker.record_event("mcp:ag", "PARSE_DROP", 0, 0, details={"tool": "apply_edits"}, conversation_id="c1")
        tracker.record_event("mcp:ag", "STUCK_BREAKER", 0, 0, details={"kind": "repeated_error"}, conversation_id="c1")
        tracker.record_event("mcp:ag", "SMART_READ", 500, 100, details={}, conversation_id="")

        with open(self.swallowed, "w", encoding="utf-8") as fh:
            json.dump({"counts": {"proxy_pkg.server": 3}}, fh)

        secret_tok = "sk-" + "proj-ShouldNeverEchoInAuditReport0123456789ABCD"
        with open(self.log, "w", encoding="utf-8") as fh:
            fh.write(f"[TokenSafe] 2026-12-26T10:00:00Z /v1/messages -> 400: bad key {secret_tok}\n")
            fh.write("[TokenSafe] 2026-12-26T10:01:00Z /v1/messages -> 502: upstream died\n")

        report = session_audit.audit_recent_sessions(days=7, data_dir=self.tmp, db_path=self.db, proxy_log_path=self.log)
        self.assertEqual(report["status"], "issues")
        self.assertFalse(report["ok"])
        codes = {f["code"] for f in report["findings"]}
        for expected in ("UNKNOWN_TOOL", "UNBOUND_MCP_CALLS", "PARSE_DROP", "UPSTREAM_HTTP_ERRORS", "SWALLOWED_ERRORS", "STUCK_BREAKER"):
            self.assertIn(expected, codes)
        self.assertEqual(report["http_errors"], {"400": 1, "502": 1})
        self.assertNotIn(secret_tok, json.dumps(report))
        self.assertNotIn(secret_tok, session_audit.render_session_audit(report))

    def test_doctor_cli_audit_recent_json_and_strict(self):
        tracker = MetricsTracker(db_path=self.db)
        tracker.record_event("mcp:ag", "UNKNOWN_TOOL", 0, 0, details={"tool": "bad"}, conversation_id="c1")
        stub_cli = types.SimpleNamespace(
            sys=__import__("sys"),
            os=os,
            re=__import__("re"),
            json=json,
            shutil=shutil,
            shlex=__import__("shlex"),
            subprocess=__import__("subprocess"),
            time=__import__("time"),
            Optional=object,
            List=list,
            Dict=dict,
            Any=object,
            Tuple=tuple,
            MetricsTracker=MetricsTracker,
            oumv_policy=None,
            command_registry=None,
            SCRIPT_DIR="",
            PROJECT_ROOT="",
            _run_wrapped_command=None,
            summarize_unittest_output=None,
            _describe_age=None,
            _first_path_arg=None,
            _run_config_command=None,
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            misc_cmd.handle_doctor("doctor", ["--audit-recent", "--days", "3", "--json"], stub_cli)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["days"], 3)
        self.assertEqual(parsed["status"], "issues")

        buf2 = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, redirect_stdout(buf2):
            misc_cmd.handle_doctor("doctor", ["--audit-recent", "--strict", "--json"], stub_cli)
        self.assertEqual(ctx.exception.code, 1)

    def test_filters_old_proxy_log_lines_and_separates_client_disconnects(self):
        now = datetime.now(timezone.utc)
        old_ts = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(self.log, "w", encoding="utf-8") as fh:
            fh.write(f"[TokenSafe] {old_ts} POST /v1/messages -> 502: old outage\n")
            fh.write(f"[TokenSafe] {old_ts} POST /v1/messages -> 400: old bad req\n")
            fh.write(f"[TokenSafe] {recent_ts} POST /v1/messages -> 502: BrokenPipeError: [Errno 32] Broken pipe\n")
            fh.write(f"[TokenSafe] {recent_ts} POST /v1/messages client disconnected (ConnectionResetError)\n")

        report = session_audit.audit_recent_sessions(days=1, data_dir=self.tmp, db_path=self.db, proxy_log_path=self.log)
        self.assertEqual(report["http_errors"], {})
        self.assertEqual(report["client_disconnects"], 2)
        self.assertEqual(report["status"], "warn")
        codes = {f["code"]: f["severity"] for f in report["findings"]}
        self.assertEqual(codes, {"CLIENT_DISCONNECTS": "low"})

        with open(self.log, "a", encoding="utf-8") as fh:
            fh.write(f"[TokenSafe] {recent_ts} POST /v1/messages -> 502: real upstream error\n")
        report2 = session_audit.audit_recent_sessions(days=1, data_dir=self.tmp, db_path=self.db, proxy_log_path=self.log)
        self.assertEqual(report2["http_errors"], {"502": 1})
        self.assertEqual(report2["client_disconnects"], 2)
        self.assertEqual(report2["status"], "issues")


if __name__ == "__main__":
    unittest.main()
