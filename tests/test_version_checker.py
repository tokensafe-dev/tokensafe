import unittest
import os
import sys
import json
import time
import subprocess
import tempfile
import shutil
from contextlib import contextmanager
from unittest.mock import patch

from tokensafe import license_manager as _lm
from tokensafe.version_checker import VersionChecker

# A dialog may only be dispatched for a payload whose signature verifies, so
# the notify fixtures below are signed with a throwaway key that this module
# pins as the embedded one (see `pinned_test_signing_key`).
_TEST_SEED = bytes.fromhex("5c" * 32)


def _test_public_hex() -> str:
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    return (
        ed25519.Ed25519PrivateKey.from_private_bytes(_TEST_SEED)
        .public_key()
        .public_bytes(Encoding.Raw, PublicFormat.Raw)
        .hex()
    )


@contextmanager
def pinned_test_signing_key():
    with patch.object(_lm, "EMBEDDED_ED25519_PUBLIC_KEY", _test_public_hex()):
        yield


def signed_cache(data: dict) -> dict:
    """Returns `data` with `signed_at` and a valid signature attached."""
    from cryptography.hazmat.primitives.asymmetric import ed25519

    body = dict(data)
    body.setdefault("signed_at", int(time.time()))
    msg = VersionChecker.signed_payload(body).encode("utf-8")
    body["signature"] = ed25519.Ed25519PrivateKey.from_private_bytes(_TEST_SEED).sign(msg).hex()
    return body


class TestVersionChecker(unittest.TestCase):
    def setUp(self):
        # Hermetic: the real ~/.tokensafe/data/version_cache.json is written by the
        # installed engine's own hooks while the suite runs (this machine is used
        # for development), which made the notify-marker assertions flaky. Point
        # the data dir at a temp directory for the duration of each test.
        self._prev_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._tmp_data_dir = tempfile.mkdtemp(prefix="ts-version-cache-")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp_data_dir
        self.cache_backup = None

    def tearDown(self):
        if self._prev_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._prev_data_dir
        shutil.rmtree(self._tmp_data_dir, ignore_errors=True)

    def test_cache_save_and_load(self):
        data = {
            "checked_at": int(time.time()),
            "client_version": "1.2.0",
            "latest_version": "1.2.0",
            "update_available": False,
            "force_update": False
        }
        VersionChecker.save_cache(data)
        loaded = VersionChecker.load_cache()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["client_version"], "1.2.0")

    def test_banner_rendering_soft_nudge(self):
        # Mock cached data with update available
        mock_data = {
            "checked_at": int(time.time()),
            "client_version": "1.1.0",
            "latest_version": "1.2.0",
            "min_supported_version": "1.0.0",
            "update_available": True,
            "force_update": False,
            "update_command": "tokensafe update"
        }
        VersionChecker.save_cache(mock_data)
        banner = VersionChecker.get_banner(current_version="1.1.0")
        self.assertIsNotNone(banner)
        self.assertIn("tokensafe update", banner)
        self.assertIn("1.2.0", banner)

    def test_banner_rendering_critical_forced_update(self):
        mock_data = {
            "checked_at": int(time.time()),
            "client_version": "0.9.0",
            "latest_version": "1.2.0",
            "min_supported_version": "1.1.0",
            "update_available": True,
            "force_update": True,
            "update_command": "tokensafe update"
        }
        VersionChecker.save_cache(mock_data)
        banner = VersionChecker.get_banner(current_version="0.9.0")
        self.assertIsNotNone(banner)
        self.assertIn("CRITICAL UPDATE REQUIRED", banner)
        self.assertIn("deprecated", banner)

    def test_banner_rendering_up_to_date(self):
        mock_data = {
            "checked_at": int(time.time()),
            "client_version": "1.2.0",
            "latest_version": "1.2.0",
            "min_supported_version": "1.1.0",
            "update_available": False,
            "force_update": False
        }
        VersionChecker.save_cache(mock_data)
        banner = VersionChecker.get_banner(current_version="1.2.0")
        self.assertIsNone(banner)

    def test_notify_os_update_throttled(self):
        mock_data = {
            "checked_at": int(time.time()),
            "client_version": "1.2.0",
            "latest_version": "1.3.0",
            "update_available": True,
            "last_os_notify_at": int(time.time()),
            "last_os_notify_version": "1.3.0"
        }
        VersionChecker.save_cache(mock_data)
        # Should not notify because last_os_notify_at is current
        res = VersionChecker.notify_os_update(current_version="1.2.0", force=False)
        self.assertFalse(res)

    def test_notify_os_update_force(self):
        from unittest.mock import patch
        mock_data = signed_cache({
            "checked_at": int(time.time()),
            "client_version": "1.2.0",
            "latest_version": "1.3.0",
            "update_available": True
        })
        VersionChecker.save_cache(mock_data)
        with pinned_test_signing_key(), \
             patch.object(VersionChecker, "show_os_dialog", return_value=True) as mock_dialog:
            res = VersionChecker.notify_os_update(current_version="1.2.0", force=True)
            self.assertTrue(res)
            self.assertTrue(mock_dialog.called)

    def test_notify_os_update_background_spawns_process(self):
        from unittest.mock import patch
        mock_data = {
            "checked_at": int(time.time()) - 100000,
            "client_version": "1.2.0",
            "latest_version": "1.3.0",
            "update_available": True
        }
        VersionChecker.save_cache(mock_data)
        with patch("subprocess.Popen") as mock_popen:
            VersionChecker.notify_os_update_background(current_version="1.2.0", force=True)
            self.assertTrue(mock_popen.called)
            args, kwargs = mock_popen.call_args
            self.assertIn("--check-bg", args[0])
            self.assertIn("--force", args[0])

    def test_background_rechecks_a_stale_no_update_cache(self):
        from unittest.mock import patch
        VersionChecker.save_cache({
            "checked_at": int(time.time()) - 7200,
            "client_version": "1.2.0",
            "latest_version": "1.2.0",
            "update_available": False,
            "ttl": 86400,
        })
        with patch("subprocess.Popen") as mock_popen:
            VersionChecker.notify_os_update_background(current_version="1.2.0")
        self.assertTrue(mock_popen.called)

    def test_background_trusts_a_fresh_no_update_cache(self):
        from unittest.mock import patch
        VersionChecker.save_cache({
            "checked_at": int(time.time()) - 60,
            "client_version": "1.2.0",
            "latest_version": "1.2.0",
            "update_available": False,
            "ttl": 86400,
        })
        with patch("subprocess.Popen") as mock_popen:
            VersionChecker.notify_os_update_background(current_version="1.2.0")
        mock_popen.assert_not_called()

    def test_notify_passes_force_fetch_to_check_version(self):
        from unittest.mock import patch
        with patch.object(VersionChecker, "check_version", return_value={
                "state": "online", "update_available": True, "latest_version": "1.3.0"}) as check, \
             patch.object(VersionChecker, "show_os_dialog", return_value=True):
            self.assertTrue(VersionChecker.notify_os_update(
                current_version="1.2.0", force=True, timeout=10.0, force_fetch=True))
        _, kwargs = check.call_args
        self.assertTrue(kwargs.get("force_fetch"))
        self.assertEqual(kwargs.get("timeout"), 10.0)

    def test_windows_dialog_runs_in_a_detached_helper(self):
        from unittest.mock import patch
        with patch("tokensafe.version_checker.subprocess.Popen") as popen:
            ok = VersionChecker._show_windows_dialog("1.2.0", "1.3.0", "tokensafe update")
        self.assertTrue(ok)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][0], sys.executable)
        self.assertEqual(args[0][1], "-c")
        script = args[0][2]
        self.assertIn("MessageBoxW", script)
        self.assertIn("cmd.exe", script)
        self.assertTrue(kwargs.get("close_fds"))

    def test_check_bg_script_mode_imports_and_caches(self):
        """Regression: `python3 tokensafe/version_checker.py --check-bg` used to die
        on `from tokensafe.paths import ...` (sys.path[0] = tokensafe/, no PROJECT_ROOT on
        the path) and the bare except swallowed it — version_cache.json was
        never written. The subprocess must now exit cleanly and create the
        cache (fallback payload via an unroutable version URL)."""
        tmp_data = tempfile.mkdtemp(prefix="ts_vcheck_")
        try:
            project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            env = dict(os.environ)
            env["TOKENSAFE_DATA_DIR"] = tmp_data
            env["TOKENSAFE_VERSION_URL"] = "http://127.0.0.1:9/api/version/check"
            proc = subprocess.run(
                [sys.executable, os.path.join(project_root, "tokensafe", "version_checker.py"), "--check-bg"],
                cwd=project_root, env=env, capture_output=True, text=True, timeout=60
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
            cache_path = os.path.join(tmp_data, "version_cache.json")
            self.assertTrue(os.path.exists(cache_path), "background check must persist the version cache")
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertIn("client_version", data)
        finally:
            shutil.rmtree(tmp_data, ignore_errors=True)

    def test_notify_marks_cache_only_after_dialog_dispatch(self):
        """last_os_notify_version must be written only when the dialog actually
        dispatched — a silently TCC-blocked osascript must not buy 24h of silence."""
        from unittest.mock import patch
        mock_data = signed_cache({
            "checked_at": int(time.time()),
            "client_version": "1.2.0",
            "latest_version": "1.3.0",
            "update_available": True
        })
        VersionChecker.save_cache(mock_data)
        with pinned_test_signing_key():
            with patch.object(VersionChecker, "show_os_dialog", return_value=False):
                res = VersionChecker.notify_os_update(current_version="1.2.0", force=True)
                self.assertFalse(res)
                cached = VersionChecker.load_cache() or {}
                self.assertNotIn("last_os_notify_version", cached)
            with patch.object(VersionChecker, "show_os_dialog", return_value=True):
                res = VersionChecker.notify_os_update(current_version="1.2.0", force=True)
                self.assertTrue(res)
                cached = VersionChecker.load_cache() or {}
                self.assertEqual(cached.get("last_os_notify_version"), "1.3.0")

    def test_cache_invalidated_when_client_version_changes(self):
        from unittest.mock import patch, MagicMock
        VersionChecker.save_cache({
            "checked_at": int(time.time()),
            "client_version": "2.2.1",
            "latest_version": "2.4.2",
            "update_available": True,
            "force_update": False,
        })
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({
            "status": "up_to_date",
            "client_version": "2.4.2",
            "latest_version": "2.4.2",
            "update_available": False,
            "force_update": False,
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_url:
            res = VersionChecker.check_version(current_version="2.4.2", license_key="TS2.dummy")
        self.assertTrue(mock_url.called)
        self.assertEqual(res["client_version"], "2.4.2")
        self.assertFalse(res["update_available"])

    def test_offline_fallback_marks_failure_and_preserves_verdict(self):
        """A failed recheck must never masquerade as 'up to date': the fallback
        payload records the failure state and keeps the previous cache's update
        verdict instead of overwriting it with False (the overwrite hid real
        updates for up to 24h after an outage)."""
        from unittest.mock import patch
        VersionChecker.save_cache({
            "checked_at": int(time.time()) - 90000,
            "client_version": "2.4.2",
            "latest_version": "2.4.3",
            "update_available": True,
            "force_update": False,
        })
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            res = VersionChecker.check_version(current_version="2.4.2", license_key="TS2.dummy")
        self.assertEqual(res["client_version"], "2.4.2")
        self.assertTrue(res["update_available"])
        self.assertEqual(res["state"], "offline")
        self.assertEqual(res["source"], "offline")
        self.assertEqual(res["latest_version"], "2.4.3")
        # The failure state is persisted, not a fresh "up to date" answer.
        saved = VersionChecker.load_cache() or {}
        self.assertEqual(saved["state"], "offline")
        self.assertTrue(saved["update_available"])
        self.assertEqual(saved["latest_version"], "2.4.3")

    def test_offline_fallback_marks_mismatched_version_cache_failed(self):
        """Even a stale cache from another client version must not silently
        flip update_available to False when the check fails."""
        from unittest.mock import patch
        VersionChecker.save_cache({
            "checked_at": int(time.time()),
            "client_version": "2.2.1",
            "latest_version": "2.4.2",
            "update_available": True,
            "force_update": False,
        })
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            res = VersionChecker.check_version(current_version="2.4.2", license_key="TS2.dummy")
        self.assertEqual(res["client_version"], "2.4.2")
        self.assertEqual(res["state"], "offline")
        self.assertEqual(res["source"], "offline")
        self.assertTrue(res["update_available"])

    def test_network_success_records_source_and_state(self):
        """Successful network answers carry provenance for the panel."""
        from unittest.mock import patch, MagicMock
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({
            "ok": True,
            "latest_version": "2.4.3",
            "update_available": True,
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        with patch("urllib.request.urlopen", return_value=mock_resp):
            res = VersionChecker.check_version(current_version="2.4.2", license_key="TS2.dummy")
        self.assertEqual(res["source"], "network")
        self.assertEqual(res["state"], "ok")
        self.assertTrue(res["update_available"])

    def test_cache_only_never_touches_network(self):
        """cache_only reads must never dial the network: a fresh data dir gets
        the offline-fallback payload so the panel never shows 'unknown' forever."""
        from unittest.mock import patch
        from tokensafe.version_checker import CACHE_FILE
        # A fresh data dir really means no cache: an earlier test in this class
        # can leave a fresh matching cache behind, and cache_only is then
        # correct to answer from it. Remove the path the class actually reads
        # (it honours TOKENSAFE_DATA_DIR, so the module constant can differ).
        for stale in {CACHE_FILE, VersionChecker.get_cache_path()}:
            if os.path.exists(stale):
                os.remove(stale)
        with patch("urllib.request.urlopen", side_effect=AssertionError("network touched in cache_only mode")):
            res = VersionChecker.check_version(current_version="2.4.2", cache_only=True)
        self.assertEqual(res["client_version"], "2.4.2")
        self.assertEqual(res["state"], "offline")
        self.assertFalse(res["update_available"])
        saved = VersionChecker.load_cache() or {}
        self.assertEqual(saved["state"], "offline")

    def test_cache_only_returns_matching_cache_without_network(self):
        from unittest.mock import patch
        VersionChecker.save_cache({
            "checked_at": int(time.time()),
            "client_version": "2.4.2",
            "latest_version": "2.4.3",
            "update_available": True,
            "force_update": False,
        })
        with patch("urllib.request.urlopen", side_effect=AssertionError("network touched in cache_only mode")):
            res = VersionChecker.check_version(current_version="2.4.2", cache_only=True)
        self.assertTrue(res["update_available"])
        self.assertEqual(res["latest_version"], "2.4.3")

    def test_notify_background_not_skipped_after_client_upgrade(self):
        from unittest.mock import patch
        VersionChecker.save_cache({
            "checked_at": int(time.time()),
            "client_version": "2.2.1",
            "latest_version": "2.2.1",
            "update_available": False,
        })
        with patch("subprocess.Popen") as mock_popen:
            VersionChecker.notify_os_update_background(current_version="2.4.2", force=False)
            self.assertTrue(mock_popen.called)

    def test_downgrade_rejected_and_sanity_check(self):
        """Sanity check: older versions returned as latest must never trigger updates or OS dialogs."""
        from unittest.mock import patch, MagicMock
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({
            "ok": True,
            "latest_version": "4.4.3",
            "update_available": True
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp):
            info = VersionChecker.check_version(current_version="4.4.8", force_fetch=True)
            self.assertFalse(info["update_available"])
            self.assertEqual(info["client_version"], "4.4.8")

        # notify_os_update should not show dialog for older version
        with patch.object(VersionChecker, "show_os_dialog") as mock_dialog:
            notified = VersionChecker.notify_os_update(current_version="4.4.8", force=False)
            self.assertFalse(notified)
            self.assertFalse(mock_dialog.called)

    def test_notification_metadata_preserved_across_cache_refresh(self):
        """Ensures last_os_notify_at is not erased when check_version fetches fresh data."""
        from unittest.mock import patch, MagicMock
        now = int(time.time())
        VersionChecker.save_cache({
            "checked_at": now - 3600,
            "client_version": "4.4.8",
            "latest_version": "4.5.0",
            "update_available": True,
            "last_os_notify_version": "4.5.0",
            "last_os_notify_at": now - 3600
        })

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({
            "ok": True,
            "latest_version": "4.5.0",
            "update_available": True
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp):
            info = VersionChecker.check_version(current_version="4.4.8", force_fetch=True)
            self.assertEqual(info.get("last_os_notify_version"), "4.5.0")
            self.assertEqual(info.get("last_os_notify_at"), now - 3600)


class TestUpdatePromptIsRemembered(unittest.TestCase):
    """A prompt the user answered must not come back on the next tool call.

    Hooks fire per tool call and each one can spawn a background version check, so
    "Later" only works if the marker survives a concurrent payload write and is
    written before the dialog is dispatched.
    """

    def setUp(self):
        # Same isolation as TestVersionChecker: the real cache belongs to the
        # installed engine and is written by live hooks.
        self._prev_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        self._tmp_data_dir = tempfile.mkdtemp(prefix="ts-version-cache-")
        os.environ["TOKENSAFE_DATA_DIR"] = self._tmp_data_dir
        self.cache_backup = None

    def tearDown(self):
        if self._prev_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._prev_data_dir
        shutil.rmtree(self._tmp_data_dir, ignore_errors=True)

    def test_payload_write_never_drops_the_notified_marker(self):
        VersionChecker.save_cache({
            "checked_at": int(time.time()),
            "client_version": "5.5.3",
            "latest_version": "5.6.0",
            "update_available": True,
            "last_os_notify_version": "5.6.0",
            "last_os_notify_at": 12345,
        })
        # A background check that read the cache BEFORE the dialog claimed the
        # marker writes its own snapshot afterwards; the marker must survive.
        VersionChecker.save_cache({
            "checked_at": int(time.time()),
            "client_version": "5.5.3",
            "latest_version": "5.6.0",
            "update_available": True,
        })
        loaded = VersionChecker.load_cache()
        self.assertEqual(loaded.get("last_os_notify_version"), "5.6.0")
        self.assertEqual(loaded.get("last_os_notify_at"), 12345)

    def test_marker_is_claimed_before_dispatch_and_snoozes_the_next_prompt(self):
        seen = {"shown": 0, "cache_during_dialog": None}
        original_check = VersionChecker.__dict__["check_version"]
        original_show = VersionChecker.__dict__["show_os_dialog"]

        def fake_check(cls, current_version="5.5.3", license_key="", force_fetch=False,
                       timeout=1.5, cache_only=False):
            return {
                "checked_at": int(time.time()),
                "client_version": current_version,
                "latest_version": "5.6.0",
                "update_available": True,
                "state": "ok",
                "source": "network",
            }

        def fake_show(cls, current_version="5.5.3", latest_version="5.5.3",
                      update_command="tokensafe update"):
            seen["shown"] += 1
            seen["cache_during_dialog"] = VersionChecker.load_cache() or {}
            return True

        VersionChecker.check_version = classmethod(fake_check)
        VersionChecker.show_os_dialog = classmethod(fake_show)
        self.addCleanup(lambda: setattr(VersionChecker, "check_version", original_check))
        self.addCleanup(lambda: setattr(VersionChecker, "show_os_dialog", original_show))

        self.assertTrue(VersionChecker.notify_os_update(current_version="5.5.3"))
        # Written before the dialog, so a concurrent hook sees it already.
        self.assertEqual(
            (seen["cache_during_dialog"] or {}).get("last_os_notify_version"), "5.6.0"
        )

        # The user clicked Later: the next tool call must stay quiet.
        self.assertFalse(VersionChecker.notify_os_update(current_version="5.5.3"))
        self.assertEqual(seen["shown"], 1)

    def test_failed_dispatch_does_not_burn_the_snooze(self):
        original_check = VersionChecker.__dict__["check_version"]
        original_show = VersionChecker.__dict__["show_os_dialog"]

        def fake_check(cls, current_version="5.5.3", license_key="", force_fetch=False,
                       timeout=1.5, cache_only=False):
            return {
                "checked_at": int(time.time()),
                "client_version": current_version,
                "latest_version": "5.6.0",
                "update_available": True,
                "state": "ok",
                "source": "network",
            }

        shown = {"n": 0}

        def fake_show(cls, **kwargs):
            shown["n"] += 1
            return shown["n"] > 1  # first attempt: nothing appeared

        VersionChecker.check_version = classmethod(fake_check)
        VersionChecker.show_os_dialog = classmethod(fake_show)
        self.addCleanup(lambda: setattr(VersionChecker, "check_version", original_check))
        self.addCleanup(lambda: setattr(VersionChecker, "show_os_dialog", original_show))

        self.assertFalse(VersionChecker.notify_os_update(current_version="5.5.3"))
        # A prompt the user never saw must not suppress the next one.
        self.assertTrue(VersionChecker.notify_os_update(current_version="5.5.3"))


if __name__ == "__main__":
    unittest.main()
