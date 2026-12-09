"""Strict Team Cache consent and the OUMV_BRIEF shared cache."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.consent import Consent
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.team_cache import TeamCache
from tokensafe.team_cloud import TeamCloudPolicy


class _TempHome(unittest.TestCase):
    def setUp(self):
        self._orig = {k: os.environ.get(k) for k in
                      ("TOKENSAFE_HOME", "TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH",
                       "TOKENSAFE_TEAM_CACHE", "TOKENSAFE_TEAM_CLOUD")}
        self.tmp = tempfile.mkdtemp(prefix="ts_team_consent_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        os.environ["TOKENSAFE_HOME"] = self.home
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.tmp, "data")
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.tmp, "data", "metrics.db")
        os.makedirs(os.environ["TOKENSAFE_DATA_DIR"], exist_ok=True)
        os.environ.pop("TOKENSAFE_TEAM_CACHE", None)
        os.environ.pop("TOKENSAFE_TEAM_CLOUD", None)
        # Reset class-level transport state: a cooldown or miss cache warmed by
        # an earlier module in the same worker turns the read into None.
        TeamCache._cooldown_until = 0.0
        TeamCache._cooldowns.clear()
        TeamCache._miss_cache.clear()
        self.addCleanup(TeamCache._cooldowns.clear)
        self.addCleanup(TeamCache._miss_cache.clear)
        self._policy_patch = patch.object(
            TeamCloudPolicy, "get", return_value={"supported": False}
        )
        self._policy_patch.start()
        self.addCleanup(self._policy_patch.stop)

    def tearDown(self):
        for key, value in self._orig.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class StrictConsentTest(_TempHome):
    def test_no_consent_means_no_network_and_empty_results(self):
        with patch.object(TeamCache, "_is_team_tier", return_value=(True, "TS2.key")), \
             patch("urllib.request.urlopen") as urlopen:
            self.assertIsNone(TeamCache.get("SKELETON", "k"))
            self.assertEqual(TeamCache.get_many([("SKELETON", "k")]),
                             {("SKELETON", "k"): None})
            self.assertEqual(TeamCache.prefetch([("SKELETON", "k")]),
                             {("SKELETON", "k"): None})
            TeamCache.put("SKELETON", "k", "value")
            self.assertEqual(TeamCache.list_entries("TEAM_MISTAKE"), [])
            self.assertFalse(TeamCache.report_metrics(force=True))
            self.assertFalse(TeamCache.team_dashboard().get("available"))
            self.assertFalse(TeamCache.get_stats().get("active"))
        self.assertEqual(urlopen.call_count, 0)

    def test_env_opt_in_allows_a_read(self):
        os.environ["TOKENSAFE_TEAM_CACHE"] = "1"
        with patch.object(TeamCache, "_is_team_tier", return_value=(True, "TS2.key")), \
             patch("urllib.request.urlopen") as urlopen:
            response = urlopen.return_value
            response.status = 200
            response.read.return_value = json.dumps({"hit": True, "value": "cached"}).encode()
            response.__enter__.return_value = response
            self.assertEqual(TeamCache.get("SKELETON", "k"), "cached")

    def test_owner_disabled_policy_blocks_cache_without_network(self):
        policy = {
            "supported": True, "configured": True, "enabled": False,
            "features": {"team_cache": True, "team_memory": True},
            "enforcement": "opt_out",
        }
        with patch("tokensafe.team_cloud.TeamCloudPolicy.get", return_value=policy), \
             patch("urllib.request.urlopen") as urlopen:
            self.assertIsNone(TeamCache.get("SKELETON", "k"))
        self.assertEqual(urlopen.call_count, 0)

    def test_revoke_cleanup_drops_local_state(self):
        TeamCache._miss_cache[("SKELETON", "h", "TS2.key")] = 9e9
        TeamCache._prefetch_cache[("SKELETON", "h", "TS2.key")] = (9e9, "v")
        TeamCache.clear_local_state()
        self.assertEqual(TeamCache._miss_cache, {})
        self.assertEqual(TeamCache._prefetch_cache, {})


class OumvBriefCacheTest(_TempHome):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(self.root, exist_ok=True)
        self.file = os.path.join(self.root, "app.ts")
        with open(self.file, "w", encoding="utf-8") as handle:
            handle.write("export function demo() { return 1; }\n")

    def _brief(self, calls, cached=None):
        payload = {"target": "app.ts", "targetResolved": True,
                   "workspace": self.root, "timestamp": "now"}
        calls["put"] = []
        with patch("tokensafe.team_cache.TeamCache.get", return_value=cached), \
             patch("tokensafe.team_cache.TeamCache.put",
                   side_effect=lambda *a, **k: calls["put"].append((a, k))), \
             patch("tokensafe.oumv_brief.build_brief",
                   side_effect=lambda *a, **k: calls.setdefault("built", 0) or payload):
            result = OUMVGateway.brief("app.ts", workspace_dir=self.root, mark_used=False)
        return result

    def test_brief_publishes_a_repo_scoped_payload_without_absolute_paths(self):
        calls = {}
        result = self._brief(calls)
        self.assertTrue(calls.get("put"))
        args, _kwargs = calls["put"][0]
        self.assertEqual(args[0], "OUMV_BRIEF")
        self.assertIn("app.ts", args[1])
        self.assertIn("OUMV_BRIEF_V1", args[1])
        stored = json.loads(args[2])
        self.assertNotIn("workspace", stored)
        self.assertNotIn("timestamp", stored)
        self.assertNotIn(self.root, json.dumps(stored))

    def test_cache_hit_skips_build_brief(self):
        cached = json.dumps({"target": "app.ts", "targetResolved": True})
        calls = {}
        result = self._brief(calls, cached=cached)
        self.assertEqual(result, {"target": "app.ts", "targetResolved": True})
        self.assertNotIn("built", calls)

    def test_key_changes_when_the_file_changes(self):
        calls = {}
        self._brief(calls)
        first_key = calls["put"][0][0][1]
        with open(self.file, "a", encoding="utf-8") as handle:
            handle.write("// changed\n")
        calls2 = {}
        self._brief(calls2)
        second_key = calls2["put"][0][0][1]
        self.assertNotEqual(first_key, second_key)


if __name__ == "__main__":
    unittest.main()
