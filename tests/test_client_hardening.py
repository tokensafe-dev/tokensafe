"""Client-side hardening regressions: cloud URL scheme, per-operation cooldowns,
and the telemetry opt-out covering the live relay."""

import os
import unittest
from unittest import mock

from tokensafe.cloud_url import cloud_base_url
from tokensafe.live_relay import LiveRelay
from tokensafe.team_cache import TeamCache


class CloudUrlTest(unittest.TestCase):
    def test_plain_http_is_rejected_outside_loopback(self):
        with mock.patch.dict(os.environ, {"TOKENSAFE_CLOUD_URL": "http://api.example.com"}, clear=False):
            self.assertEqual(cloud_base_url(), "https://api.tokensafe.dev")

    def test_plain_http_is_allowed_for_local_development(self):
        with mock.patch.dict(os.environ, {"TOKENSAFE_CLOUD_URL": "http://localhost:8787/"}, clear=False):
            self.assertEqual(cloud_base_url(), "http://localhost:8787")

    def test_https_override_is_kept(self):
        with mock.patch.dict(os.environ, {"TOKENSAFE_CLOUD_URL": "https://staging.tokensafe.dev"}, clear=False):
            self.assertEqual(cloud_base_url(), "https://staging.tokensafe.dev")


class RepoScopeTest(unittest.TestCase):
    def test_repo_scoped_types_differ_per_checkout_but_prompts_do_not(self):
        with mock.patch("os.getcwd", return_value="/tmp/repo-a"):
            a = TeamCache.scoped_key("SKELETON", "src/a.py::f")
        with mock.patch("os.getcwd", return_value="/tmp/repo-b"):
            b = TeamCache.scoped_key("SKELETON", "src/a.py::f")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("repo:"))
        with mock.patch("os.getcwd", return_value="/tmp/repo-b"):
            self.assertEqual(TeamCache.scoped_key("PROMPT", "hello"), "hello")


class CooldownTest(unittest.TestCase):
    def setUp(self):
        TeamCache._cooldowns.clear()
        TeamCache._cooldown_until = 0.0

    def tearDown(self):
        TeamCache._cooldowns.clear()
        TeamCache._cooldown_until = 0.0

    def test_failed_put_does_not_silence_reads(self):
        url = "https://api.tokensafe.dev"
        TeamCache._trip_cooldown(url, "put")
        self.assertTrue(TeamCache._is_in_cooldown(url, "put"))
        self.assertFalse(TeamCache._is_in_cooldown(url, "get"))


class LiveRelayOptOutTest(unittest.TestCase):
    def test_telemetry_disabled_stops_the_relay_before_it_queues(self):
        import tempfile
        with mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": tempfile.mkdtemp()}, clear=False):
            relay = LiveRelay()
            with mock.patch.dict(os.environ, {"TOKENSAFE_TELEMETRY_DISABLED": "1"}, clear=False):
                relay.record("optimization", {"saved_tokens": 10})
        self.assertEqual(len(relay._ring), 0)


if __name__ == "__main__":
    unittest.main()
