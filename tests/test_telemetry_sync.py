import io
import os
import json
import time
import sqlite3
import tempfile
import unittest
import urllib.error
from unittest.mock import patch, MagicMock

import tokensafe.telemetry_sync as ts_mod
from tokensafe.telemetry_sync import TelemetrySync
from tokensafe.metrics import MetricsTracker


class TestTelemetrySync(unittest.TestCase):
    def setUp(self):
        # The suite runs offline by default (tests/_isolation.py sets
        # TOKENSAFE_TELEMETRY_DISABLED=1 so no test can POST to production).
        # These cases drive the sync path itself with urlopen mocked, so the
        # switch is cleared for their duration and restored afterwards.
        self._prev_telemetry_disabled = os.environ.pop("TOKENSAFE_TELEMETRY_DISABLED", None)
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig_data_dir = ts_mod.DATA_DIR
        self.orig_state_path = ts_mod.SYNC_STATE_PATH
        self.orig_lock_path = ts_mod.SYNC_LOCK_PATH
        self.orig_db_path = ts_mod.METRICS_DB_PATH

        ts_mod.DATA_DIR = self.tmp_dir.name
        ts_mod.SYNC_STATE_PATH = os.path.join(self.tmp_dir.name, "sync_state.json")
        ts_mod.SYNC_LOCK_PATH = os.path.join(self.tmp_dir.name, ".sync.lock")
        ts_mod.METRICS_DB_PATH = os.path.join(self.tmp_dir.name, "metrics.db")
        # These cases exercise the HTTP flow, not license validation: an
        # unverifiable key now stops the sync on purpose (see
        # TestTelemetryLicenseGate).
        self._validate_patch = patch.object(
            ts_mod.LicenseManager,
            "validate_license",
            return_value=(True, {"tier": "solo", "email": "test@domain.com"}, "License is active and valid"),
        )
        self._validate_patch.start()

    def tearDown(self):
        self._validate_patch.stop()
        ts_mod.DATA_DIR = self.orig_data_dir
        ts_mod.SYNC_STATE_PATH = self.orig_state_path
        ts_mod.SYNC_LOCK_PATH = self.orig_lock_path
        ts_mod.METRICS_DB_PATH = self.orig_db_path
        self.tmp_dir.cleanup()
        if self._prev_telemetry_disabled is not None:
            os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = self._prev_telemetry_disabled

    def test_get_and_save_state(self):
        st = TelemetrySync.get_state()
        self.assertEqual(st["last_synced_event_id"], 0)
        self.assertEqual(st["total_synced_events"], 0)

        TelemetrySync.save_state({
            "last_synced_event_id": 42,
            "last_synced_at": 1700000000,
            "total_synced_events": 100,
            "lifetime_rollup_synced": True
        })
        loaded = TelemetrySync.get_state()
        self.assertEqual(loaded["last_synced_event_id"], 42)
        self.assertEqual(loaded["total_synced_events"], 100)

    @patch("urllib.request.urlopen")
    def test_sync_success_flow(self, mock_urlopen):
        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        tracker.record_event("s1", "PROMPT", 200, 50)
        tracker.record_event("s1", "TOOL_READ", 400, 100)

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"status": "synced", "records_saved": 2}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = TelemetrySync.sync(
            cloud_url="http://mock-cloud.internal",
            license_key="TS1.mock.key",
            email="test@domain.com"
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["synced_events"], 2)
        # Positional acks are not rows: the panel only moves for inserted rows.
        self.assertEqual(res["records_saved"], 2)
        self.assertEqual(res["duplicates"], 0)
        st = TelemetrySync.get_state()
        self.assertEqual(st["last_synced_event_id"], 2)
        self.assertGreater(st["last_synced_at"], 0)

    @patch("urllib.request.urlopen")
    def test_sync_attributes_agent_from_mcp_session_id(self, mock_urlopen):
        """MCP-server events carry no details.agent; the landing feed must
        still attribute them via the mcp:<client> session id (mirrors
        MetricsTracker._infer_agent) instead of rendering "—"."""
        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        tracker.record_event("mcp:zcode", "BUNDLE", 300, 60)
        tracker.record_event("mcp_session", "SCOPED_SEARCH", 200, 40)
        tracker.record_event("proxy_session", "COMMAND_FILTER", 400, 100)
        # Hook-recorded events already carry details.agent — must not be overridden.
        tracker.record_event("hook_cursor", "PROMPT", 100, 50, details={"agent": "cursor"})

        captured = []

        def make_resp(req, *args, **kwargs):
            captured.append(json.loads(req.data.decode("utf-8")))
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps({"status": "synced"}).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        mock_urlopen.side_effect = make_resp

        res = TelemetrySync.sync(
            cloud_url="http://mock-cloud.internal",
            license_key="TS1.mock.key",
            email="test@domain.com",
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["synced_events"], 4)

        events = [ev for batch in captured for ev in batch.get("events", [])]
        by_type = {ev["event_type"]: ev for ev in events}
        self.assertEqual(by_type["BUNDLE"]["agent"], "zcode")
        self.assertEqual(by_type["SCOPED_SEARCH"]["agent"], "mcp")
        self.assertEqual(by_type["COMMAND_FILTER"]["agent"], "proxy")
        self.assertEqual(by_type["PROMPT"]["agent"], "cursor")
        # Provenance travels with every event so the API refreshes
        # licenses.client_version / platform on plain syncs, without waiting
        # for a separate `version --check` from the upgraded binary.
        self.assertTrue(all(ev.get("client_version") for ev in events))
        self.assertTrue(all(ev.get("platform") for ev in events))

    @patch("urllib.request.urlopen")
    def test_sync_checkpoints_each_batch_on_partial_failure(self, mock_urlopen):
        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        for i in range(5):
            tracker.record_event(f"s_{i}", "PROMPT", 100, 40)

        ok_resp = MagicMock()
        ok_resp.status = 200
        ok_resp.read.return_value = json.dumps({"status": "synced"}).encode("utf-8")
        ok_ctx = MagicMock()
        ok_ctx.__enter__.return_value = ok_resp

        # Batch 1 (2 events) succeeds; batch 2 (2 events) times out
        mock_urlopen.side_effect = [ok_ctx, urllib.error.URLError("timed out")]

        res = TelemetrySync.sync(
            cloud_url="http://mock-cloud.internal",
            license_key="TS1.mock.key",
            email="test@domain.com",
            batch_size=2
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["synced_events"], 2)
        st = TelemetrySync.get_state()
        # Cursor MUST advance to batch 1 max ID so those events are never replayed
        self.assertEqual(st["last_synced_event_id"], 2)
        self.assertEqual(st["total_synced_events"], 2)

    @patch("subprocess.Popen")
    @patch.object(TelemetrySync, "get_sync_status")
    def test_sync_background_spawns_process_when_pending(self, mock_status, mock_popen):
        mock_status.return_value = {"pending_events": 5}
        TelemetrySync.save_state({"last_synced_at": 0})
        TelemetrySync.sync_background(throttle_seconds=60.0)
        self.assertTrue(mock_popen.called)

    @patch("subprocess.Popen")
    @patch.object(TelemetrySync, "get_sync_status")
    def test_sync_background_throttles(self, mock_status, mock_popen):
        mock_status.return_value = {"pending_events": 5}
        TelemetrySync.save_state({"last_synced_at": int(time.time())})
        TelemetrySync.sync_background(throttle_seconds=60.0)
        self.assertFalse(mock_popen.called)

    @patch("subprocess.Popen")
    @patch.object(TelemetrySync, "get_sync_status")
    def test_sync_background_reclaims_legacy_self_lock(self, mock_status, mock_popen):
        mock_status.return_value = {"pending_events": 3}
        TelemetrySync.save_state({"last_synced_at": 0})
        # Simulate the old self-deadlock where a long-lived parent (e.g. mcp_server.py)
        # wrote its own PID into .sync.lock.
        with open(ts_mod.SYNC_LOCK_PATH, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        TelemetrySync.sync_background(throttle_seconds=20.0)
        self.assertTrue(mock_popen.called)
        with open(ts_mod.SYNC_LOCK_PATH, "r", encoding="utf-8") as f:
            self.assertTrue(f.read().startswith("spawn:"))

    def test_sync_background_real_worker_handoff(self):
        import http.server
        import threading
        import subprocess
        import sys

        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.extend(body.get("events", []))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"synced"}')

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        try:
            tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
            tracker.record_event("bg_s1", "PROMPT", 200, 50)
            tracker.record_event("bg_s1", "TOOL_READ", 400, 100)

            env = os.environ.copy()
            env["TOKENSAFE_DATA_DIR"] = self.tmp_dir.name
            env["TOKENSAFE_CLOUD_URL"] = f"http://127.0.0.1:{port}"
            env.pop("TOKENSAFE_TELEMETRY_DISABLED", None)
            # The worker resolves its ledger as TOKENSAFE_DB_PATH first; a sibling
            # test that set it and has not cleaned up yet would otherwise point
            # the child at another test's database (5 events instead of 2).
            env.pop("TOKENSAFE_DB_PATH", None)

            claim_token = "testtoken1234"
            with open(ts_mod.SYNC_LOCK_PATH, "w", encoding="utf-8") as f:
                f.write(f"spawn:{claim_token}:{time.time():.3f}")

            proc = subprocess.run(
                [sys.executable, ts_mod.__file__, "--background", f"--claim-token={claim_token}"],
                env=env,
                timeout=15,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(received), 2)
            self.assertFalse(os.path.exists(ts_mod.SYNC_LOCK_PATH))
            st = TelemetrySync.get_state()
            self.assertEqual(st["last_synced_event_id"], 2)
        finally:
            server.shutdown()
            server.server_close()

    @patch("urllib.request.urlopen")
    def test_sync_drains_more_than_2000_events(self, mock_urlopen):
        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        for i in range(2050):
            tracker.record_event(f"s_{i}", "PROMPT", 100, 40)

        def make_resp(*args, **kwargs):
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps({"status": "synced"}).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        mock_urlopen.side_effect = make_resp

        res = TelemetrySync.sync(
            cloud_url="http://mock-cloud.internal",
            license_key="TS1.mock.key",
            email="test@domain.com",
            batch_size=500,
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["synced_events"], 2050)
        st = TelemetrySync.get_state()
        self.assertEqual(st["last_synced_event_id"], 2050)

    @patch("urllib.request.urlopen")
    def test_rollup_lifetime_not_reemitted_after_upgrade_or_prune_of_synced(self, mock_urlopen):
        sent_events = []

        def fake_urlopen(req, *args, **kwargs):
            payload = json.loads(req.data.decode("utf-8"))
            sent_events.extend(payload.get("events", []))
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps({"status": "synced", "processed": len(payload.get("events", []))}).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        mock_urlopen.side_effect = fake_urlopen

        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        for i in range(5):
            tracker.record_event(f"s_{i}", "PROMPT", 1000, 200)

        # Simulate pre-watermark legacy sync_state.json where lifetime_rollup_synced=True already existed
        import sqlite3
        with sqlite3.connect(ts_mod.METRICS_DB_PATH) as c:
            c.execute("UPDATE lifetime_aggregates SET total_saved_tokens = 5000000, total_original_tokens = 6000000, total_usd_saved = 15.0 WHERE id = 1")
        TelemetrySync.save_state({
            "last_synced_event_id": 0,
            "last_synced_at": 1000,
            "total_synced_events": 10,
            "lifetime_rollup_synced": True,
        })

        res1 = TelemetrySync.sync(cloud_url="http://mock-cloud.internal", license_key="TS1.mock.key", email="test@domain.com")
        self.assertTrue(res1["success"])
        self.assertFalse(any(e["event_type"] == "ROLLUP_LIFETIME" for e in sent_events))
        self.assertEqual(len(sent_events), 5)

        # Now prune events that were ALREADY synced -> ROLLUP_LIFETIME must NOT re-emit them
        sent_events.clear()
        pruned = tracker.prune(max_events=2, vacuum=False)
        self.assertEqual(pruned["pruned_events"], 3)
        tracker.record_event("s_new", "PROMPT", 500, 100)

        res2 = TelemetrySync.sync(cloud_url="http://mock-cloud.internal", license_key="TS1.mock.key", email="test@domain.com")
        self.assertTrue(res2["success"])
        self.assertEqual([e["event_type"] for e in sent_events], ["PROMPT"])
        st = TelemetrySync.get_state()
        self.assertIn("last_synced_rollup_tokens", st)

    @patch("urllib.request.urlopen")
    def test_rollup_lifetime_carries_idempotency_key(self, mock_urlopen):
        """The server dedupes ROLLUP_LIFETIME by key; the key must be the cumulative total."""
        sent_events = []

        def fake_urlopen(req, *args, **kwargs):
            payload = json.loads(req.data.decode("utf-8"))
            sent_events.extend(payload.get("events", []))
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps({"processed": len(payload.get("events", []))}).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        mock_urlopen.side_effect = fake_urlopen

        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        for i in range(3):
            tracker.record_event(f"k_{i}", "PROMPT", 1000, 200)
        # Rollups are emitted for pruned, not-yet-synced history.
        tracker.prune(max_events=1, vacuum=False)

        res = TelemetrySync.sync(cloud_url="http://mock-cloud.internal", license_key="TS1.mock.key", email="test@domain.com")
        self.assertTrue(res["success"])
        rollups = [e for e in sent_events if e["event_type"] == "ROLLUP_LIFETIME"]
        self.assertEqual(len(rollups), 1)
        self.assertEqual(rollups[0]["client_event_id"], "rollup:1600")
        # A replay of the same cumulative total must produce the same key (server-side dedupe).
        self.assertEqual(TelemetrySync.get_state()["last_synced_rollup_tokens"], 1600)

    @patch("urllib.request.urlopen")
    def test_rollup_watermark_survives_sync_state_loss(self, mock_urlopen):
        """Deleting sync_state.json must not replay the whole lifetime rollup.

        The state file is easy to lose; the metrics DB is not. Without the durable
        copy the client re-emits its entire lifetime mass and the server (which has
        no way to tell it apart from real usage) counts it again.
        """
        sent_events = []

        def fake_urlopen(req, *args, **kwargs):
            payload = json.loads(req.data.decode("utf-8"))
            sent_events.extend(payload.get("events", []))
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps({"processed": len(payload.get("events", []))}).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        mock_urlopen.side_effect = fake_urlopen

        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        for i in range(3):
            tracker.record_event(f"w_{i}", "PROMPT", 1000, 200)
        tracker.prune(max_events=1, vacuum=False)

        res1 = TelemetrySync.sync(cloud_url="http://mock-cloud.internal", license_key="TS1.mock.key", email="t@d.com")
        self.assertTrue(res1["success"])
        self.assertEqual(len([e for e in sent_events if e["event_type"] == "ROLLUP_LIFETIME"]), 1)

        # Simulate the loss of the JSON cursor (fresh data dir, manual cleanup).
        os.remove(ts_mod.SYNC_STATE_PATH)
        self.assertEqual(TelemetrySync.get_state()["last_synced_rollup_tokens"], 1600)

        sent_events.clear()
        res2 = TelemetrySync.sync(cloud_url="http://mock-cloud.internal", license_key="TS1.mock.key", email="t@d.com")
        self.assertTrue(res2["success"])
        self.assertEqual([e["event_type"] for e in sent_events if e["event_type"] == "ROLLUP_LIFETIME"], [])


class TestTelemetryLicenseGate(unittest.TestCase):
    """A key that exists but no longer verifies must stop the sync instead of
    being laundered into the community bucket; 401s must explain why."""

    def setUp(self):
        self._prev_telemetry_disabled = os.environ.pop("TOKENSAFE_TELEMETRY_DISABLED", None)
        self.tmp_dir = tempfile.TemporaryDirectory()
        self._orig = (ts_mod.DATA_DIR, ts_mod.SYNC_STATE_PATH, ts_mod.SYNC_LOCK_PATH, ts_mod.METRICS_DB_PATH)
        ts_mod.DATA_DIR = self.tmp_dir.name
        ts_mod.SYNC_STATE_PATH = os.path.join(self.tmp_dir.name, "sync_state.json")
        ts_mod.SYNC_LOCK_PATH = os.path.join(self.tmp_dir.name, ".sync.lock")
        ts_mod.METRICS_DB_PATH = os.path.join(self.tmp_dir.name, "metrics.db")

    def tearDown(self):
        (ts_mod.DATA_DIR, ts_mod.SYNC_STATE_PATH, ts_mod.SYNC_LOCK_PATH, ts_mod.METRICS_DB_PATH) = self._orig
        self.tmp_dir.cleanup()
        if self._prev_telemetry_disabled is not None:
            os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = self._prev_telemetry_disabled

    @patch("urllib.request.urlopen")
    @patch.object(ts_mod.LicenseManager, "validate_license", return_value=(False, {}, "invalid"))
    def test_invalid_key_syncs_anonymously(self, _mock_validate, mock_urlopen):
        captured = []

        def make_resp(req, *args, **kwargs):
            captured.append(json.loads(req.data.decode("utf-8")))
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps({"status": "synced", "records_saved": 1}).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        mock_urlopen.side_effect = make_resp
        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        tracker.record_event("s1", "PROMPT", 200, 50)

        res = TelemetrySync.sync(
            cloud_url="http://mock-cloud.internal",
            license_key="TS1.expired.key",
            email="x@y.com",
        )

        # Nothing piles up on the device: the key cannot prove an identity, so
        # the batch goes out under the anonymous expired sentinel.
        self.assertTrue(res["success"], res)
        self.assertEqual(res["license_state"], "invalid")
        self.assertEqual(captured[0]["license_key"], "expired")
        self.assertEqual(captured[0]["email"], "")
        st = TelemetrySync.get_sync_status()
        self.assertEqual(st["pending_events"], 0)
        self.assertEqual(st["license_state"], "invalid")

    @patch.object(ts_mod.LicenseManager, "get_active_license_key", return_value="")
    @patch("urllib.request.urlopen")
    def test_no_key_still_syncs_as_community(self, mock_urlopen, _mock_active_key):
        captured = []
        def make_resp(req, *args, **kwargs):
            captured.append(json.loads(req.data.decode("utf-8")))
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps({"status": "synced", "records_saved": 1}).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        mock_urlopen.side_effect = make_resp
        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        tracker.record_event("s1", "PROMPT", 200, 50)

        res = TelemetrySync.sync(cloud_url="http://mock-cloud.internal")

        self.assertTrue(res["success"], res)
        self.assertEqual(res["license_state"], "community")
        self.assertEqual(captured[0]["license_key"], "community")
        self.assertEqual(captured[0]["email"], "community@tokensafe.dev")

    @patch("urllib.request.urlopen")
    def test_401_switches_the_next_sync_to_the_expired_bucket(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "http://mock-cloud.internal", 401, "Unauthorized", None,
            io.BytesIO(b'{"license_state": "revoked"}'),
        )
        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        tracker.record_event("s1", "PROMPT", 200, 50)

        with patch.object(ts_mod.LicenseManager, "validate_license",
                          return_value=(True, {"tier": "team", "email": "x@y.com"}, "ok")):
            res = TelemetrySync.sync(
                cloud_url="http://mock-cloud.internal",
                license_key="TS2.revoked.key",
                email="x@y.com",
            )

        self.assertFalse(res["success"])
        self.assertEqual(res["license_state"], "revoked")
        self.assertIn("revoked", res["error"].lower())

        # The dead key is remembered; the next run drains the queue anonymously.
        captured = []

        def ok_resp(req, *args, **kwargs):
            captured.append(json.loads(req.data.decode("utf-8")))
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps({"status": "synced", "records_saved": 1}).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        mock_urlopen.side_effect = ok_resp
        with patch.object(ts_mod.LicenseManager, "validate_license",
                          return_value=(True, {"tier": "team", "email": "x@y.com"}, "ok")):
            res2 = TelemetrySync.sync(
                cloud_url="http://mock-cloud.internal",
                license_key="TS2.revoked.key",
                email="x@y.com",
            )

        self.assertTrue(res2["success"], res2)
        self.assertEqual(captured[0]["license_key"], "expired")
        self.assertEqual(TelemetrySync.get_sync_status()["license_state"], "invalid")


class TestSyncTimeoutBudget(unittest.TestCase):
    """The sync timeout must fit one full batch, not one round of a small one.

    A 100-event batch answered by the hosted API takes 3.3-4.2 s (measured
    2026-12-12) because every event with savings is also written to
    live_events, one round trip each. The detached worker ran with a 2.5 s
    budget, so every tick died with "read operation timed out" and 426
    failures accumulated behind an empty dashboard while local metrics
    looked healthy."""

    @staticmethod
    def _script_timeouts(path):
        """Returns the (background, foreground) budgets of the module entry point."""
        import ast
        import pathlib

        tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr != "sync":
                continue
            for word in node.keywords:
                if word.arg == "timeout" and isinstance(word.value, ast.IfExp):
                    return word.value.body.value, word.value.orelse.value
        raise AssertionError("no conditional sync timeout found")

    def test_worker_budget_covers_a_full_batch(self):
        worker, foreground = self._script_timeouts(ts_mod.__file__)
        self.assertGreaterEqual(worker, 10.0, "detached worker must allow > 4 s per batch")
        self.assertGreaterEqual(foreground, 20.0)

    def test_activation_syncs_share_the_batch_budget(self):
        import ast
        import pathlib

        base_dir = os.path.dirname(os.path.abspath(ts_mod.__file__))
        cli_files = [pathlib.Path(os.path.join(base_dir, "cli.py"))]
        cmd_dir = pathlib.Path(os.path.join(base_dir, "commands"))
        if cmd_dir.is_dir():
            cli_files.extend(sorted(cmd_dir.glob("*.py")))
        budgets = []
        for cli_file in cli_files:
            tree = ast.parse(cli_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                if node.func.attr != "sync":
                    continue
                kwargs = {word.arg: word.value for word in node.keywords}
                if "license_key" not in kwargs or "timeout" not in kwargs:
                    continue
                budgets.append(kwargs["timeout"].value)
        self.assertTrue(budgets, "expected the login/activate sync call sites")
        for budget in budgets:
            self.assertGreaterEqual(budget, 10.0, "activation sync must fit a full batch")


if __name__ == "__main__":
    unittest.main()
