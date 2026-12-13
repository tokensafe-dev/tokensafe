"""`tokensafe telemetry preview`: the next request, composed but never sent.

The point of these cases is parity, not formatting. A preview that builds its
own version of the body would be a comforting lie exactly where a user looks to
check what leaves the machine, so the central test captures the body the real
`sync` posts and compares it field by field with what `preview` showed.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import tokensafe.telemetry_sync as ts_mod
from tokensafe.telemetry_sync import TelemetrySync, mask_secret
from tokensafe.metrics import MetricsTracker

_LIVE_KEY = "ts_live_0123456789abcdefghijklmnop"


class TelemetryPreviewTestBase(unittest.TestCase):
    def setUp(self):
        self._prev_telemetry_disabled = os.environ.pop("TOKENSAFE_TELEMETRY_DISABLED", None)
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig = {
            "DATA_DIR": ts_mod.DATA_DIR,
            "SYNC_STATE_PATH": ts_mod.SYNC_STATE_PATH,
            "SYNC_LOCK_PATH": ts_mod.SYNC_LOCK_PATH,
            "METRICS_DB_PATH": ts_mod.METRICS_DB_PATH,
        }
        ts_mod.DATA_DIR = self.tmp_dir.name
        ts_mod.SYNC_STATE_PATH = os.path.join(self.tmp_dir.name, "sync_state.json")
        ts_mod.SYNC_LOCK_PATH = os.path.join(self.tmp_dir.name, ".sync.lock")
        ts_mod.METRICS_DB_PATH = os.path.join(self.tmp_dir.name, "metrics.db")
        self._validate_patch = patch.object(
            ts_mod.LicenseManager,
            "validate_license",
            return_value=(True, {"tier": "solo", "email": "test@domain.com"}, "License is active and valid"),
        )
        self._validate_patch.start()

    def tearDown(self):
        self._validate_patch.stop()
        ts_mod.DATA_DIR = self.orig["DATA_DIR"]
        ts_mod.SYNC_STATE_PATH = self.orig["SYNC_STATE_PATH"]
        ts_mod.SYNC_LOCK_PATH = self.orig["SYNC_LOCK_PATH"]
        ts_mod.METRICS_DB_PATH = self.orig["METRICS_DB_PATH"]
        self.tmp_dir.cleanup()
        if self._prev_telemetry_disabled is not None:
            os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = self._prev_telemetry_disabled

    def _record(self, count=2):
        tracker = MetricsTracker(db_path=ts_mod.METRICS_DB_PATH)
        for idx in range(count):
            tracker.record_event("s1", "PROMPT", 200 + idx, 50 + idx)


class TestPreviewParity(TelemetryPreviewTestBase):
    @patch("urllib.request.urlopen")
    def test_preview_events_match_what_sync_posts(self, mock_urlopen):
        self._record(2)
        # The install id is minted on first contact with the cloud. Seed it so
        # this case compares the whole event, idempotency key included.
        ts_mod._sync_meta_write(ts_mod.METRICS_DB_PATH, {"install_id": "deadbeef"})
        preview = TelemetrySync.preview(
            cloud_url="http://mock-cloud.internal", license_key=_LIVE_KEY, sample=5
        )
        self.assertEqual(preview["sample_size"], 2)

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"status": "synced", "records_saved": 2}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        TelemetrySync.sync(cloud_url="http://mock-cloud.internal", license_key=_LIVE_KEY)

        sent = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        posted = [
            ev for ev in sent["events"]
            if ev.get("event_type") != "ROLLUP_LIFETIME"
        ]
        self.assertEqual(len(posted), 2)
        self.assertEqual(preview["body"]["events"], posted)
        # Attribution is shared logic, not a second guess.
        self.assertEqual(preview["body"]["email"], sent["email"])

    def test_install_id_placeholder_before_first_sync(self):
        self._record(1)
        preview = TelemetrySync.preview(
            cloud_url="http://mock-cloud.internal", license_key=_LIVE_KEY
        )
        key = preview["body"]["events"][0]["client_event_id"]
        # Sync mints a random install id on its first send, so a preview taken
        # before that send says which part it cannot know instead of inventing
        # one that would not match the upload.
        self.assertIn("<new install id>", key)

    @patch("urllib.request.urlopen")
    def test_preview_does_not_move_the_sync_cursor(self, mock_urlopen):
        self._record(1)
        TelemetrySync.preview(cloud_url="http://mock-cloud.internal", license_key=_LIVE_KEY)
        self.assertEqual(TelemetrySync.get_state().get("last_synced_event_id", 0), 0)

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"status": "synced", "records_saved": 1}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp
        TelemetrySync.sync(cloud_url="http://mock-cloud.internal", license_key=_LIVE_KEY)

        # The event previewed is the one the next real sync uploaded.
        sent = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(len(sent["events"]), 1)


class TestPreviewMasking(TelemetryPreviewTestBase):
    def test_license_key_is_never_printed_in_clear(self):
        self._record(1)
        preview = TelemetrySync.preview(
            cloud_url="http://mock-cloud.internal", license_key=_LIVE_KEY
        )
        rendered = json.dumps(preview)
        self.assertNotIn(_LIVE_KEY, rendered)
        self.assertIn("ts_live_", rendered)
        self.assertTrue(preview["body"]["license_key"].endswith("chars)"))
        self.assertNotIn(_LIVE_KEY, preview["headers"]["Authorization"])

    def test_mask_keeps_the_head_and_the_length(self):
        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret("community"), "comm…(9 chars)")
        masked = mask_secret(_LIVE_KEY)
        self.assertTrue(masked.startswith("ts_live_"))
        self.assertNotIn(_LIVE_KEY[-8:], masked)

    def test_preview_reports_no_endpoint_as_nothing_sent(self):
        with patch.object(ts_mod, "_get_cloud_url", return_value=""):
            preview = TelemetrySync.preview(license_key=_LIVE_KEY)
        self.assertFalse(preview["configured"])
        self.assertEqual(preview["url"], "")
        self.assertIn("nothing would be sent", preview["message"])

    def test_preview_respects_the_off_switch(self):
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        try:
            preview = TelemetrySync.preview(
                cloud_url="http://mock-cloud.internal", license_key=_LIVE_KEY
            )
        finally:
            os.environ.pop("TOKENSAFE_TELEMETRY_DISABLED", None)
        self.assertFalse(preview["enabled"])
        self.assertIn("switched off", preview["message"])
        self.assertNotIn("events", preview.get("body") or {})

    def test_empty_database_is_zero_events_not_an_error(self):
        preview = TelemetrySync.preview(
            cloud_url="http://mock-cloud.internal", license_key=_LIVE_KEY
        )
        self.assertEqual(preview["sample_size"], 0)
        self.assertNotIn("db_error", preview)
        self.assertNotIn("prompt text", json.dumps(preview["body"]))


class TestPreviewCli(TelemetryPreviewTestBase):
    def test_cli_preview_prints_masked_body(self):
        from tokensafe import cli

        preview = {
            "enabled": True,
            "configured": True,
            "url": "http://mock-cloud.internal/api/telemetry/sync",
            "method": "POST",
            "headers": {"Authorization": "Bearer " + mask_secret(_LIVE_KEY)},
            "license_state": "active",
            "body": {"email": "test@domain.com", "license_key": mask_secret(_LIVE_KEY), "events": []},
            "pending_events": 3,
            "sample_size": 0,
            "never_sent": ["prompt text", "code"],
        }
        with patch("builtins.print") as mock_print, \
                patch.object(TelemetrySync, "preview", return_value=preview):
            cli.main(["telemetry", "preview"])
        printed = "".join(str(call.args[0]) for call in mock_print.call_args_list if call.args)
        self.assertNotIn(_LIVE_KEY, printed)
        self.assertIn("PREVIEW", printed)
        self.assertIn("Never sent", printed)
        self.assertIn("3 event(s) pending", printed)


if __name__ == "__main__":
    unittest.main()
