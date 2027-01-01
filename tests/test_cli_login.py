"""Unit tests for CLI login (RFC 8628 device flow), hardware machine fingerprinting, and device token refresh."""

import os
import sys
import json
import time
import unittest
from unittest import mock
import tempfile
import shutil

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.license_manager import LicenseManager


class TestCliLogin(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.patcher = mock.patch("tokensafe.license_manager.resolve_data_dir", return_value=self.test_dir)
        self.patcher.start()
        # Without this the licenses saved here stay in the HOME every test module shares.
        for name in ("LICENSE_FILE", "GLOBAL_LICENSE_FILE"):
            path = mock.patch(f"tokensafe.license_manager.{name}", os.path.join(self.test_dir, "license.json"))
            path.start()
            self.addCleanup(path.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TOKENSAFE_LICENSE_KEY", None)

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_machine_fingerprint_stability(self):
        # 1. First probe generates and writes .machine_id
        fp1 = LicenseManager.get_machine_fingerprint()
        self.assertEqual(len(fp1), 32)
        self.assertTrue(all(c in "0123456789abcdef" for c in fp1))

        mid_path = os.path.join(self.test_dir, ".machine_id")
        self.assertTrue(os.path.exists(mid_path))

        # 2. Second probe reuses cached .machine_id
        fp2 = LicenseManager.get_machine_fingerprint()
        self.assertEqual(fp1, fp2)

    def test_save_and_retrieve_device_token(self):
        lic_file = os.path.join(self.test_dir, "license.json")
        with mock.patch("tokensafe.license_manager.LicenseManager._candidate_license_files", return_value=[lic_file]):
            # Generate a valid test license
            test_key = LicenseManager.generate_license(tier="free", email="dev@example.com", duration_days=30, quota_monthly=500_000)
            ok, msg = LicenseManager.save_license(test_key, device_token="ts_dev_1234567890abcdef")
            self.assertTrue(ok)

            saved_tok = LicenseManager.get_device_token()
            self.assertEqual(saved_tok, "ts_dev_1234567890abcdef")

    def _offer(self, key):
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = json.dumps({"success": True, "license_key": key}).encode()
        response.__enter__.return_value = response
        return mock.patch("urllib.request.urlopen", return_value=response)

    def test_a_renewal_never_replaces_a_paid_license_with_a_free_one(self):
        paid = LicenseManager.generate_license("solo", "u@example.com", duration_days=3)
        LicenseManager.save_license(paid, device_token="ts_dev_mock_token")
        free = LicenseManager.generate_license("free", "u@example.com", duration_days=30)
        with self._offer(free):
            self.assertFalse(LicenseManager.renew_if_due())
        self.assertEqual(LicenseManager.get_active_license_key(), paid)
        longer = LicenseManager.generate_license("solo", "u@example.com", duration_days=30)
        with self._offer(longer):
            self.assertTrue(LicenseManager.renew_if_due())
        self.assertEqual(LicenseManager.get_active_license_key(), longer)

    def _expired_since(self, days, tier="solo", trial=False):
        key = LicenseManager.generate_license(tier, "u@example.com", duration_days=-days, is_trial=trial)
        with open(LicenseManager._candidate_license_files()[0], "w", encoding="utf-8") as fh:
            json.dump({"license_key": key, "device_token": "ts_dev_mock_token", "saved_at": 1}, fh)
        return key

    def test_a_paid_license_that_expired_offline_works_three_more_days(self):
        key = self._expired_since(2)
        tier, payload = LicenseManager.get_active_license()
        self.assertEqual(tier, "solo")
        self.assertIn("stay on until", LicenseManager.license_notices()[0])
        self.assertFalse(LicenseManager.validate_license(key)[0])
        self.assertEqual(LicenseManager.get_active_license_key(), "")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertFalse(LicenseManager.renew_if_due())
        self.assertEqual(LicenseManager.get_active_license()[0], "solo")
        self._expired_since(4)
        self.assertEqual(LicenseManager.get_active_license()[0], "guest")

    def test_no_grace_for_trials_free_or_revoked_licenses(self):
        for tier, trial in (("solo", True), ("free", False)):
            self._expired_since(1, tier, trial)
            self.assertEqual(LicenseManager.get_active_license()[0], "guest")
        self._expired_since(1)
        with mock.patch("tokensafe.revocation_feed.RevocationFeed.is_revoked", return_value=True):
            self.assertEqual(LicenseManager.get_active_license()[0], "guest")

    def test_the_server_ends_the_grace_period(self):
        for tier in ("free", "solo"):  # a cancelled and a renewed subscription
            self._expired_since(1)
            offer = LicenseManager.generate_license(tier, "u@example.com", duration_days=30)
            with self._offer(offer):
                self.assertTrue(LicenseManager.renew_if_due())
            self.assertEqual(LicenseManager.get_active_license()[0], tier)
            self.assertEqual(LicenseManager.license_notices(), [])

    def test_the_version_check_renews_when_telemetry_is_off(self):
        from tokensafe.version_checker import VersionChecker
        paid = LicenseManager.generate_license("solo", "u@example.com", duration_days=3)
        LicenseManager.save_license(paid, device_token="ts_dev_mock_token")
        with mock.patch.object(LicenseManager, "refresh_device_license", return_value=(False, "offline")) as renew, \
             mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
            VersionChecker.check_version(force_fetch=True)
        renew.assert_called_once()
        self.assertEqual(LicenseManager.get_active_license()[0], "solo")

    def _status(self):
        import contextlib
        import io
        from tokensafe.cli import main as cli_main
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli_main(["status"])
        return out.getvalue()

    def test_a_bad_env_key_does_not_hide_the_saved_license(self):
        saved = LicenseManager.generate_license("solo", "u@example.com", duration_days=30)
        LicenseManager.save_license(saved)
        expired = LicenseManager.generate_license("team", "u@example.com", duration_days=-1)
        for bad in (expired, "TS2.junk.junk", "nonsense"):
            with mock.patch.dict(os.environ, {"TOKENSAFE_LICENSE_KEY": bad}):
                self.assertEqual(LicenseManager.get_active_license()[0], "solo")
                self.assertEqual(LicenseManager.get_active_license_key(), saved)
                self.assertEqual(self._status().count("TOKENSAFE_LICENSE_KEY is ignored"), 1)

    def test_a_valid_env_key_still_wins_and_is_not_renewed(self):
        LicenseManager.save_license(
            LicenseManager.generate_license("solo", "u@example.com", duration_days=3), device_token="ts_dev_mock_token")
        override = LicenseManager.generate_license("team", "u@example.com", duration_days=3)
        with mock.patch.dict(os.environ, {"TOKENSAFE_LICENSE_KEY": override}), \
             mock.patch("urllib.request.urlopen") as network:
            self.assertEqual(LicenseManager.get_active_license()[0], "team")
            self.assertEqual(LicenseManager.license_notices(), [])
            self.assertFalse(LicenseManager.renew_if_due())
            network.assert_not_called()

    def test_missing_cryptography_is_named_and_nothing_is_accepted(self):
        self.assertEqual(LicenseManager.license_notices(), [])
        LicenseManager.save_license(
            LicenseManager.generate_license("solo", "u@example.com", duration_days=30), device_token="ts_dev_mock_token")
        LicenseManager._VALIDATION_CACHE.clear()
        blocked = {"cryptography.hazmat.primitives.asymmetric": None}
        with mock.patch.dict(sys.modules, blocked), mock.patch("urllib.request.urlopen") as network:
            self.assertEqual(LicenseManager.get_active_license()[0], "guest")
            self.assertFalse(LicenseManager.renew_if_due())
            network.assert_not_called()
            text = self._status()
        self.assertIn("'cryptography' is missing", text)
        self.assertIn("-m pip install", text)

    def test_refresh_device_license_success(self):
        lic_file = os.path.join(self.test_dir, "license.json")
        with mock.patch("tokensafe.license_manager.LicenseManager._candidate_license_files", return_value=[lic_file]):
            fresh_key = LicenseManager.generate_license(tier="free", email="dev@example.com", duration_days=30, quota_monthly=500_000)
            LicenseManager.save_license(fresh_key, device_token="ts_dev_mock_token")

            # Mock server response for /api/auth/device/refresh
            renewed_key = LicenseManager.generate_license(tier="free", email="dev@example.com", duration_days=30, quota_monthly=500_000)
            mock_resp = mock.MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = json.dumps({"success": True, "license_key": renewed_key}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp

            with mock.patch("urllib.request.urlopen", return_value=mock_resp) as m_urlopen:
                ok, msg = LicenseManager.refresh_device_license()
                self.assertTrue(ok)
                self.assertIn("Successfully activated", msg)
                self.assertEqual(LicenseManager.get_active_license_key(), renewed_key)
            # SIGSEGV regression: refresh can fire from background sync paths —
            # must reuse the shared SSL context, never build one lazily in-thread.
            from tokensafe.ssl_context import shared_ssl_context
            self.assertIs(m_urlopen.call_args.kwargs.get("context"), shared_ssl_context())

    @mock.patch("sys.stdin.isatty", return_value=False)
    @mock.patch("sys.stdout.isatty", return_value=False)
    def test_installer_non_interactive_never_prompts_browser(self, mock_stdout, mock_stdin):
        from tokensafe.installer import AgentInstaller
        with mock.patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("free", {"email": "community@tokensafe.dev"})):
            # Should complete without error or blocking
            AgentInstaller.maybe_prompt_account_login(context="install")
            AgentInstaller.maybe_prompt_account_login(context="update")

    @mock.patch("webbrowser.open")
    def test_cli_login_command_flow(self, mock_webopen):
        from tokensafe.cli import main as cli_main

        code_resp = mock.MagicMock()
        code_resp.read.return_value = json.dumps({
            "success": True,
            "device_code": "dev_code_123",
            "user_code": "ABCD-1234",
            "verification_uri": "https://tokensafe.dev/activate",
            "verification_uri_complete": "https://tokensafe.dev/activate?code=ABCD-1234",
            "interval": 0.01
        }).encode("utf-8")
        code_resp.__enter__.return_value = code_resp

        new_key = LicenseManager.generate_license(tier="free", email="alex@company.com", duration_days=30, quota_monthly=500_000)
        poll_resp = mock.MagicMock()
        poll_resp.read.return_value = json.dumps({
            "status": "approved",
            "license_key": new_key,
            "device_token": "ts_dev_xyz",
            "email": "alex@company.com"
        }).encode("utf-8")
        poll_resp.__enter__.return_value = poll_resp

        def urlopen_side_effect(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/api/auth/device/code" in url:
                return code_resp
            elif "/api/auth/device/poll" in url:
                return poll_resp
            return code_resp

        lic_file = os.path.join(self.test_dir, "license.json")
        with mock.patch("urllib.request.urlopen", side_effect=urlopen_side_effect), \
             mock.patch("tokensafe.license_manager.LicenseManager._candidate_license_files", return_value=[lic_file]), \
             mock.patch("tokensafe.telemetry_sync.TelemetrySync.sync", return_value={"success": True, "synced_events": 5}):
            
            cli_main(["login"])

            self.assertEqual(LicenseManager.get_active_license_key(), new_key)
            self.assertEqual(LicenseManager.get_device_token(), "ts_dev_xyz")
            mock_webopen.assert_called_once()

    def test_cli_logout_command_flow(self):
        from tokensafe.cli import main as cli_main
        import tokensafe.cli as cli_module
        import tokensafe.license_manager as lm

        test_lic = os.path.join(self.test_dir, "data", "license.json")
        test_global = os.path.join(self.test_dir, "global", "license.json")
        os.makedirs(os.path.dirname(test_lic), exist_ok=True)
        os.makedirs(os.path.dirname(test_global), exist_ok=True)

        with mock.patch.object(lm, "LICENSE_FILE", test_lic), \
             mock.patch.object(lm, "GLOBAL_LICENSE_FILE", test_global):
            # Setup an active license file in isolated test dir
            test_key = LicenseManager.generate_license(tier="free", email="dev@test.com", duration_days=30)
            LicenseManager.save_license(test_key, device_token="ts_dev_active_123")

            self.assertTrue(os.path.exists(test_lic))

            unlink_resp = mock.MagicMock()
            unlink_resp.read.return_value = b'{"success": true}'
            unlink_resp.__enter__.return_value = unlink_resp

            with mock.patch("urllib.request.urlopen", return_value=unlink_resp):
                cli_main(["logout"])

            # File is removed and device is logged out
            self.assertFalse(os.path.exists(test_lic))
            self.assertFalse(os.path.exists(test_global))
            self.assertEqual(LicenseManager.get_device_token(), "")

    def _make_fake_cli(self, isatty: bool):
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = isatty
        fake_sys = mock.MagicMock()
        fake_sys.stdin = fake_stdin
        fake_cli = mock.MagicMock()
        fake_cli.sys = fake_sys
        fake_cli.os = os
        return fake_cli

    def test_handle_setup_prompts_login_on_all_and_nontty(self):
        from tokensafe.commands.install import handle_setup
        fake_res = {"agents": {}, "project_rules": []}
        for args, isatty in [(["setup", "--all"], True), (["setup", "--all-detected"], True), (["setup"], False)]:
            with self.subTest(args=args, isatty=isatty), \
                 mock.patch("tokensafe.installer.AgentInstaller.install_all", return_value=fake_res), \
                 mock.patch("tokensafe.installer.AgentInstaller.print_team_cloud_notice"), \
                 mock.patch("tokensafe.installer.AgentInstaller.maybe_prompt_account_login") as m_prompt:
                handle_setup("setup", args, self._make_fake_cli(isatty=isatty))
                m_prompt.assert_called_once_with(context="install")

    def test_handle_setup_skips_login_prompt_with_no_login_flag(self):
        from tokensafe.commands.install import handle_setup
        fake_res = {"agents": {}, "project_rules": []}
        for flag in ("--no-login", "--non-interactive"):
            with self.subTest(flag=flag), \
                 mock.patch("tokensafe.installer.AgentInstaller.install_all", return_value=fake_res), \
                 mock.patch("tokensafe.installer.AgentInstaller.print_team_cloud_notice"), \
                 mock.patch("tokensafe.installer.AgentInstaller.maybe_prompt_account_login") as m_prompt:
                handle_setup("setup", ["setup", "--all", flag], self._make_fake_cli(isatty=True))
                m_prompt.assert_not_called()

    def test_is_ci_environment_detection(self):
        from tokensafe.installer import AgentInstaller
        self.assertFalse(AgentInstaller._is_ci_environment({}))
        self.assertFalse(AgentInstaller._is_ci_environment({"CI": "false"}))
        self.assertTrue(AgentInstaller._is_ci_environment({"CI": "true"}))
        self.assertTrue(AgentInstaller._is_ci_environment({"GITHUB_ACTIONS": "true"}))
        self.assertTrue(AgentInstaller._is_ci_environment({"TF_BUILD": "1"}))
        self.assertTrue(AgentInstaller._is_ci_environment({"JENKINS_URL": "https://ci.example"}))

    def test_noninteractive_overrides_test_prompt_and_tty(self):
        from tokensafe.installer import AgentInstaller
        with mock.patch("tokensafe.license_manager.LicenseManager.get_active_license", return_value=("free", {"email": "community@tokensafe.dev"})), \
             mock.patch.dict(os.environ, {"TOKENSAFE_NONINTERACTIVE": "1", "TOKENSAFE_TEST_PROMPT": "1"}), \
             mock.patch("sys.stdin.isatty", return_value=True), \
             mock.patch("sys.stdout.isatty", return_value=True), \
             mock.patch("sys.stdin.readline") as m_readline:
            AgentInstaller.maybe_prompt_account_login(context="install")
            m_readline.assert_not_called()

    def test_windows_bootstrap_disables_interactive_login(self):
        bootstrap_path = os.path.join(PROJECT_ROOT, "installer", "bootstrap.ps1")
        with open(bootstrap_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("$env:TOKENSAFE_NONINTERACTIVE = '1'", content)
        self.assertIn("install --all-detected --no-login", content)
        self.assertIn("setup --all --no-login", content)


if __name__ == "__main__":
    unittest.main()
