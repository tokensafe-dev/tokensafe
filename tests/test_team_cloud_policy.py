"""Owner-managed Team Cloud policy: API, cache, opt-out and managed mode."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import team_cloud, team_outbox
from tokensafe.team_cloud import TeamCloudPolicy


class _Response:
    def __init__(self, payload, status=200):
        self.status = status
        self._body = json.dumps(payload).encode("utf-8") if isinstance(payload, dict) else payload

    def read(self, _limit=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _TempHome(unittest.TestCase):
    def setUp(self):
        self._orig = {k: os.environ.get(k) for k in
                      ("TOKENSAFE_HOME", "TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH",
                       "TOKENSAFE_TEAM_CLOUD", "TOKENSAFE_TEAM_CACHE")}
        self.tmp = tempfile.mkdtemp(prefix="ts_team_cloud_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.environ["TOKENSAFE_HOME"] = os.path.join(self.tmp, "home")
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.tmp, "data")
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.tmp, "data", "metrics.db")
        os.environ.pop("TOKENSAFE_TEAM_CLOUD", None)
        os.environ.pop("TOKENSAFE_TEAM_CACHE", None)
        TeamCloudPolicy.clear()

    def tearDown(self):
        TeamCloudPolicy.clear()
        for key, value in self._orig.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _activate_team(self):
        for patcher in (
            patch("tokensafe.license_manager.LicenseManager.get_active_license_key",
                  return_value="TS2.fake"),
            patch("tokensafe.license_manager.LicenseManager.validate_license",
                  return_value=(True, {"tier": "team"}, None)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _policy(self, payload):
        self._activate_team()
        with patch("tokensafe.team_cloud.urllib.request.urlopen",
                   return_value=_Response(payload)):
            return TeamCloudPolicy.get(force=True)


class TeamCloudPolicyTest(_TempHome):
    def test_no_team_license_never_touches_the_network(self):
        with patch("tokensafe.license_manager.LicenseManager.get_active_license_key",
                   return_value=""), \
             patch("tokensafe.team_cloud.urllib.request.urlopen") as urlopen:
            self.assertFalse(TeamCloudPolicy.effective("team_cache"))
            self.assertFalse(TeamCloudPolicy.status()["supported"])
        self.assertEqual(urlopen.call_count, 0)

    def test_legacy_api_falls_back_to_local_consent(self):
        self._activate_team()
        with patch("tokensafe.team_cloud.urllib.request.urlopen", side_effect=__import__("urllib.error", fromlist=["HTTPError"]).HTTPError(
                 "https://api.tokensafe.dev/api/team/cloud", 404, "Not Found", {}, None)), \
             patch("tokensafe.consent.Consent.team_cache_enabled", return_value=True):
            self.assertTrue(TeamCloudPolicy.effective("team_cache"))

    def test_owner_policy_enables_sharing_and_local_opt_out_disables_it(self):
        self._policy({
            "configured": True, "enabled": True,
            "features": {"team_cache": True, "team_memory": True},
            "enforcement": "opt_out", "team_id": "owner@example.com", "revision": 1,
        })
        self.assertTrue(TeamCloudPolicy.effective("team_cache"))
        TeamCloudPolicy.set_opt_out(True)
        self.assertFalse(TeamCloudPolicy.effective("team_cache"))
        self.assertFalse(TeamCloudPolicy.effective("team_memory"))

    def test_managed_mode_ignores_local_opt_out(self):
        self._policy({
            "configured": True, "enabled": True,
            "features": {"team_cache": True, "team_memory": True},
            "enforcement": "managed", "team_id": "owner@example.com", "revision": 2,
        })
        TeamCloudPolicy.set_opt_out(True)
        self.assertTrue(TeamCloudPolicy.effective("team_cache"))
        self.assertIn("managed by owner", TeamCloudPolicy.notice_text())

    def test_disabled_owner_policy_stays_off(self):
        self._policy({
            "configured": True, "enabled": False,
            "features": {"team_cache": True, "team_memory": True},
            "enforcement": "opt_out", "team_id": "owner@example.com", "revision": 3,
        })
        self.assertFalse(TeamCloudPolicy.effective("team_cache"))
        self.assertIn("OFF", TeamCloudPolicy.notice_text())

    def test_feature_toggles_are_independent(self):
        self._policy({
            "configured": True, "enabled": True,
            "features": {"team_cache": False, "team_memory": True},
            "enforcement": "opt_out", "team_id": "owner@example.com", "revision": 4,
        })
        self.assertFalse(TeamCloudPolicy.effective("team_cache"))
        self.assertTrue(TeamCloudPolicy.effective("team_memory"))
        self.assertTrue(TeamCloudPolicy.effective_for_type("TEAM_MISTAKE"))
        self.assertFalse(TeamCloudPolicy.effective_for_type("SKELETON"))

    def test_policy_is_cached_for_the_ttl(self):
        payload = {
            "configured": True, "enabled": True,
            "features": {"team_cache": True, "team_memory": True},
            "enforcement": "opt_out", "team_id": "owner@example.com", "revision": 5,
        }
        self._activate_team()
        with patch("tokensafe.team_cloud.urllib.request.urlopen",
                   return_value=_Response(payload)) as urlopen:
            TeamCloudPolicy.get(force=True)
            TeamCloudPolicy.get()
            TeamCloudPolicy.get()
        self.assertEqual(urlopen.call_count, 1)

    def test_auth_error_falls_back_to_local_consent(self):
        self._activate_team()
        with patch("tokensafe.team_cloud.urllib.request.urlopen", side_effect=__import__("urllib.error", fromlist=["HTTPError"]).HTTPError(
                 "https://api.tokensafe.dev/api/team/cloud", 403, "Forbidden", {}, None)), \
             patch("tokensafe.consent.Consent.team_cache_enabled", return_value=True):
            self.assertTrue(TeamCloudPolicy.effective("team_cache"))

    def test_network_failure_without_cache_is_fail_closed(self):
        self._activate_team()
        with patch("tokensafe.team_cloud.urllib.request.urlopen",
                   side_effect=OSError("offline")):
            self.assertFalse(TeamCloudPolicy.effective("team_cache"))

    def test_env_kill_switch_disables_sharing(self):
        os.environ["TOKENSAFE_TEAM_CLOUD"] = "0"
        self.assertFalse(TeamCloudPolicy.effective("team_cache"))

    def test_outbox_does_not_send_when_policy_is_off(self):
        team_outbox.enqueue({"type": "SKELETON", "hash": "h", "value": "v"})
        with patch("tokensafe.team_cloud.TeamCloudPolicy.effective_any", return_value=False), \
             patch("tokensafe.team_outbox.urllib.request.urlopen") as urlopen:
            stats = team_outbox.flush(cloud_url="https://example.invalid", lic_key="TS2.fake")
        self.assertEqual(stats["sent"], 0)
        self.assertEqual(urlopen.call_count, 0)
        self.assertEqual(team_outbox.pending_count(), 1)
        team_outbox.drop_all()

    def test_license_change_does_not_reuse_the_previous_policy(self):
        first = {
            "configured": True, "enabled": True,
            "features": {"team_cache": True, "team_memory": True},
            "enforcement": "opt_out", "team_id": "first@example.com", "revision": 1,
        }
        second = {
            "configured": True, "enabled": False,
            "features": {"team_cache": True, "team_memory": True},
            "enforcement": "opt_out", "team_id": "second@example.com", "revision": 1,
        }
        self._activate_team()
        with patch("tokensafe.team_cloud.urllib.request.urlopen",
                   return_value=_Response(first)):
            TeamCloudPolicy.get(force=True)
        with patch("tokensafe.license_manager.LicenseManager.get_active_license_key",
                   return_value="TS2.other"), \
             patch("tokensafe.license_manager.LicenseManager.validate_license",
                   return_value=(True, {"tier": "team"}, None)), \
             patch("tokensafe.team_cloud.urllib.request.urlopen",
                   return_value=_Response(second)):
            self.assertFalse(TeamCloudPolicy.effective("team_cache"))


if __name__ == "__main__":
    unittest.main()
