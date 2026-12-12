"""Model routes and the silent-misroute guard in the local proxy.

A custom provider in ZCode keeps its API key encrypted in `credentials.json`,
so the installer cannot fingerprint it and cannot clone the provider. The model
name is in the request body in clear text and the client sends its own key, so a
model route is the only way such a provider can go through the proxy — and a
wired proxy that cannot place a request must refuse instead of forwarding it to
the default upstream.
"""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import proxy as proxy_mod
from tokensafe.installer import AgentInstaller


class _RoutesFile(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.routes_path = os.path.join(self._tmp.name, "proxy_routes.json")
        for patcher in (
            patch.object(AgentInstaller, "_proxy_routes_path", staticmethod(lambda: self.routes_path)),
            patch.object(proxy_mod, "_load_proxy_routes", side_effect=lambda: self._routes()),
            patch.dict(os.environ, {}, clear=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("TOKENSAFE_ALLOW_UNROUTED", None)

    def _routes(self):
        try:
            with open(self.routes_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except OSError:
            return {}


class TestModelRoutes(_RoutesFile):
    def test_add_list_remove_round_trip(self):
        ok, msg = AgentInstaller.register_model_route("deepseek-chat", "https://api.deepseek.com/v1")
        self.assertTrue(ok, msg)
        self.assertEqual(AgentInstaller.list_model_routes(),
                         {"deepseek-chat": "https://api.deepseek.com/v1"})
        ok, msg = AgentInstaller.remove_model_route("deepseek-chat")
        self.assertTrue(ok, msg)
        self.assertEqual(AgentInstaller.list_model_routes(), {})

    def test_the_key_routes_and_the_model_routes_live_side_by_side(self):
        AgentInstaller.register_model_route("deepseek-chat", "https://api.deepseek.com/v1")
        # A key route written by the wiring must survive a model-route write.
        with open(self.routes_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["abcdef0123456789"] = {"upstream_url": "https://api.z.ai/api/anthropic/v1/messages",
                                    "label": "zcode:builtin:zai-coding-plan"}
        with open(self.routes_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        self.assertTrue(AgentInstaller.register_model_route("glm-4.6", "https://api.z.ai")[0])
        self.assertEqual(sorted(AgentInstaller.list_model_routes()), ["deepseek-chat", "glm-4.6"])
        self.assertIn("abcdef0123456789", self._routes())

    def test_a_bad_upstream_is_refused(self):
        self.assertFalse(AgentInstaller.register_model_route("m", "api.deepseek.com")[0])
        self.assertFalse(AgentInstaller.register_model_route("", "https://x")[0])
        self.assertEqual(AgentInstaller.list_model_routes(), {})


class TestMisrouteGuard(_RoutesFile):
    def test_a_model_route_is_used_before_the_default_upstream(self):
        AgentInstaller.register_model_route("deepseek-chat", "https://api.deepseek.com/v1")
        self.assertEqual(
            proxy_mod._apply_route_override("anything", "", "deepseek-chat"),
            "https://api.deepseek.com/v1",
        )
        # An unknown model still falls through to the caller (and then the guard).
        self.assertEqual(proxy_mod._apply_route_override("anything", "", "other-model"), "")

    def test_a_wired_proxy_refuses_an_unrouted_request(self):
        AgentInstaller.register_model_route("deepseek-chat", "https://api.deepseek.com/v1")
        reason = proxy_mod.unrouted_reason("", "sk-something", "glm-4.6")
        self.assertIn("no upstream route", reason)
        self.assertIn("glm-4.6", reason)
        self.assertIn("proxy route add", reason)
        # A routed request is forwarded.
        self.assertEqual(proxy_mod.unrouted_reason("https://api.deepseek.com/v1", "k", "deepseek-chat"), "")

    def test_an_unwired_proxy_keeps_the_old_behaviour(self):
        # No routes at all: a manual `tokensafe proxy` with config keys.
        self.assertEqual(proxy_mod.unrouted_reason("", "k", "m"), "")

    def test_the_guard_can_be_disabled(self):
        AgentInstaller.register_model_route("deepseek-chat", "https://api.deepseek.com/v1")
        os.environ["TOKENSAFE_ALLOW_UNROUTED"] = "1"
        self.addCleanup(os.environ.pop, "TOKENSAFE_ALLOW_UNROUTED", None)
        self.assertEqual(proxy_mod.unrouted_reason("", "k", "glm-4.6"), "")


class TestProxyStatusTraffic(_RoutesFile):
    def test_an_old_log_is_reported_as_stale_traffic(self):
        data_dir = os.path.join(self._tmp.name, "data")
        os.makedirs(data_dir, exist_ok=True)
        log_path = os.path.join(data_dir, "proxy.log")
        with open(log_path, "w", encoding="utf-8") as f:
            f.write("[TokenSafe] POST /v1/messages\n")
        old = os.path.getmtime(log_path) - 7 * 3600
        os.utime(log_path, (old, old))
        with patch("tokensafe.paths.resolve_data_dir", return_value=data_dir), \
             patch.object(AgentInstaller, "proxy_health", return_value=True):
            status = AgentInstaller.proxy_status()
        self.assertIsNotNone(status["traffic_age_seconds"])
        self.assertGreater(status["traffic_age_seconds"], 6 * 3600)


if __name__ == "__main__":
    unittest.main()
