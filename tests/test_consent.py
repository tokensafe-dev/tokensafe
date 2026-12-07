import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tokensafe import consent as consent_mod
from tokensafe.consent import Consent
from tokensafe.distiller_cache import DistillationCache


class ConsentTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ts_consent_")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(
            os.environ,
            {"TOKENSAFE_HOME": self.home, "TOKENSAFE_DATA_DIR": os.path.join(self.home, "data")},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TOKENSAFE_TEAM_CACHE", None)

    def test_team_cache_is_off_by_default(self):
        self.assertFalse(Consent.team_cache_enabled())
        status = {row["feature"]: row for row in Consent.status()}
        self.assertFalse(status["team_cache"]["granted"])
        self.assertEqual(status["team_cache"]["source"], "default")

    def test_grant_and_revoke_round_trip(self):
        Consent.grant("team_cache")
        self.assertTrue(Consent.team_cache_enabled())
        path = consent_mod.consent_path()
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertIn("team_cache", data["granted"])

        Consent.revoke("team_cache")
        self.assertFalse(Consent.team_cache_enabled())

    def test_env_override_wins_over_the_file(self):
        Consent.grant("team_cache")
        with mock.patch.dict(os.environ, {"TOKENSAFE_TEAM_CACHE": "0"}, clear=False):
            self.assertFalse(Consent.team_cache_enabled())
        Consent.revoke("team_cache")
        with mock.patch.dict(os.environ, {"TOKENSAFE_TEAM_CACHE": "1"}, clear=False):
            self.assertTrue(Consent.team_cache_enabled())

    def test_unknown_feature_is_refused(self):
        with self.assertRaises(ValueError):
            Consent.grant("teleport")

    def test_distiller_skips_l3_without_consent(self):
        def explode(*_a, **_k):
            raise AssertionError("the L3 prompt cache must not be read without consent")

        with mock.patch("tokensafe.team_cache.TeamCache.get_many", new=explode):
            result = DistillationCache.get("a very long prompt text for the cache")
        self.assertIsNone(result)

    def test_distiller_uses_l3_when_consented(self):
        Consent.grant("team_cache")
        with mock.patch.dict(os.environ, {"TOKENSAFE_L3_MIN_PROMPT_CHARS": "0"}), mock.patch(
            "tokensafe.team_cache.TeamCache.get_many",
            return_value={("PROMPT", "a very long prompt text for the cache"): "distilled!"},
        ):
            result = DistillationCache.get("a very long prompt text for the cache")
        self.assertEqual(result, "distilled!")

    def test_cli_status_and_grant(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, TOKENSAFE_HOME=self.home)
        env.pop("TOKENSAFE_TEAM_CACHE", None)
        status = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "consent", "status"],
            cwd=repo_root, capture_output=True, text=True, timeout=120, env=env,
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("not granted", status.stdout)

        grant = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "consent", "grant", "team-cache"],
            cwd=repo_root, capture_output=True, text=True, timeout=120, env=env,
        )
        self.assertEqual(grant.returncode, 0, grant.stderr)
        self.assertTrue(Consent.team_cache_enabled())


if __name__ == "__main__":
    unittest.main()
