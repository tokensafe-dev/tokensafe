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
import time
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

    def test_a_route_that_points_at_the_proxy_is_treated_as_absent(self):
        # Hand-written or stale: the upstream is this daemon, so forwarding would
        # recurse until the sockets run out. The guard must answer instead.
        with open(self.routes_path, "w", encoding="utf-8") as f:
            json.dump({proxy_mod.MODEL_ROUTES_KEY: {"loop": "http://127.0.0.1:8765/v1"}}, f)
        self.assertEqual(proxy_mod._apply_route_override("anything", "", "loop"), "")
        self.assertIn("no upstream route", proxy_mod.unrouted_reason("", "k", "loop"))

    def test_an_unwired_proxy_keeps_the_old_behaviour(self):
        # No routes at all: a manual `tokensafe proxy` with config keys.
        self.assertEqual(proxy_mod.unrouted_reason("", "k", "m"), "")

    def test_the_guard_can_be_disabled(self):
        AgentInstaller.register_model_route("deepseek-chat", "https://api.deepseek.com/v1")
        os.environ["TOKENSAFE_ALLOW_UNROUTED"] = "1"
        self.addCleanup(os.environ.pop, "TOKENSAFE_ALLOW_UNROUTED", None)
        self.assertEqual(proxy_mod.unrouted_reason("", "k", "glm-4.6"), "")


class TestProxyStatusTraffic(_RoutesFile):
    def _status(self, data_dir):
        with patch("tokensafe.paths.resolve_data_dir", return_value=data_dir), \
             patch.object(AgentInstaller, "proxy_health", return_value=True):
            return AgentInstaller.proxy_status()

    def _marker(self, data_dir, age_seconds):
        marker = os.path.join(data_dir, ".proxy_active")
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(int(time.time()) - age_seconds))
        return marker

    def _log(self, data_dir, age_seconds):
        log_path = os.path.join(data_dir, "proxy.log")
        with open(log_path, "w", encoding="utf-8") as f:
            f.write("[TokenSafe] POST /v1/messages\n")
        stamp = time.time() - age_seconds
        os.utime(log_path, (stamp, stamp))
        return log_path

    def test_an_old_log_is_reported_as_stale_traffic(self):
        # No marker yet (a daemon that predates it): the log mtime is the fallback.
        data_dir = os.path.join(self._tmp.name, "data")
        os.makedirs(data_dir, exist_ok=True)
        self._log(data_dir, 7 * 3600)
        status = self._status(data_dir)
        self.assertIsNotNone(status["traffic_age_seconds"])
        self.assertGreater(status["traffic_age_seconds"], 6 * 3600)

    def test_a_quiet_session_is_not_reported_as_stale(self):
        # proxy.log only gets a line when the proxy CHANGES something; a fresh
        # request marker with an untouched log is live traffic, not "nothing
        # reaches the daemon".
        data_dir = os.path.join(self._tmp.name, "data")
        os.makedirs(data_dir, exist_ok=True)
        self._log(data_dir, 7 * 3600)
        self._marker(data_dir, 5)
        status = self._status(data_dir)
        self.assertLess(status["traffic_age_seconds"], 60)

    def test_a_fresh_log_does_not_mask_a_stale_marker(self):
        # A startup banner bumps the log mtime without any traffic.
        data_dir = os.path.join(self._tmp.name, "data")
        os.makedirs(data_dir, exist_ok=True)
        self._log(data_dir, 5)
        self._marker(data_dir, 7 * 3600)
        status = self._status(data_dir)
        self.assertGreater(status["traffic_age_seconds"], 6 * 3600)


class TestAutoModelRoutes(_RoutesFile):
    """A host-defined provider has no readable key, but its base URL and model
    ids are plain in `provider_config.json` — enough to route it automatically."""

    def setUp(self):
        super().setUp()
        self.provider_config = os.path.join(self._tmp.name, "provider_config.json")
        self._provider_patch = patch.object(
            AgentInstaller, "ZCODE_PROVIDER_CONFIG", self.provider_config
        )
        self._provider_patch.start()
        self.addCleanup(self._provider_patch.stop)

    def _write(self, rules):
        with open(self.provider_config, "w", encoding="utf-8") as f:
            json.dump({"schemaVersion": 1,
                       "config": {"providerConfigRules": {"providerRules": rules}}}, f)

    def test_routes_every_provider_that_names_its_upstream(self):
        self._write([
            {"providerId": "new-provider-3",
             "config": {"api": {"type": "anthropic-messages",
                                "baseUrl": "https://api.runcomputer.id/v1"},
                        "modelOrder": ["deepseek-v4.1-flash-1017"],
                        "personalModelIds": []}},
            {"providerId": "deepseek",
             "config": {"api": {"baseUrl": "https://api.deepseek.com/v1"},
                        "modelOrder": ["deepseek-chat", "deepseek-reasoner"]}},
        ])
        added, notes = AgentInstaller.auto_model_routes()
        self.assertEqual(added, 3)
        self.assertEqual(notes, [])
        self.assertEqual(AgentInstaller.list_model_routes(), {
            "deepseek-v4.1-flash-1017": "https://api.runcomputer.id/v1",
            "deepseek-chat": "https://api.deepseek.com/v1",
            "deepseek-reasoner": "https://api.deepseek.com/v1",
        })

    def test_personal_model_ids_win_over_the_full_order(self):
        self._write([{"providerId": "p",
                      "config": {"api": {"baseUrl": "https://gw.example.com/v1"},
                                 "modelOrder": ["a", "b", "c"],
                                 "personalModelIds": ["c"]}}])
        AgentInstaller.auto_model_routes()
        self.assertEqual(list(AgentInstaller.list_model_routes()), ["c"])

    def test_a_provider_already_on_the_proxy_and_a_missing_base_url_are_reported(self):
        self._write([
            {"providerId": "already",
             "config": {"api": {"baseUrl": AgentInstaller.PROXY_BASE_URL}, "modelOrder": ["glm"]}},
            {"providerId": "account:zai", "config": {"modelOrder": ["GLM-5.3"]}},
            {"providerId": "no-models", "config": {"api": {"baseUrl": "https://x.example/v1"}}},
        ])
        added, notes = AgentInstaller.auto_model_routes()
        self.assertEqual(added, 0)
        self.assertEqual(AgentInstaller.list_model_routes(), {})
        joined = " | ".join(notes)
        self.assertIn("already: base URL is the proxy", joined)
        self.assertIn("proxy route add --model glm --upstream <real base URL>", joined)
        self.assertIn("account:zai: no base URL", joined)
        self.assertIn("no-models: no models declared", joined)

    def test_a_proxy_base_url_with_a_path_is_still_the_proxy(self):
        # Anthropic-shaped providers carry a path (…:8765/anthropic); the host and
        # port are what decide that the upstream is the proxy, not the string.
        self._write([{"providerId": "deepseek",
                      "config": {"api": {"type": "anthropic-messages",
                                         "baseUrl": AgentInstaller.PROXY_BASE_URL + "/anthropic"},
                                 "modelOrder": ["deepseek-chat"]}}])
        added, notes = AgentInstaller.auto_model_routes()
        self.assertEqual(added, 0)
        self.assertEqual(AgentInstaller.list_model_routes(), {})
        self.assertIn("route to the real upstream", " ".join(notes))

    def test_a_route_that_names_the_proxy_itself_is_refused(self):
        ok, msg = AgentInstaller.register_model_route("deepseek-chat", AgentInstaller.PROXY_BASE_URL)
        self.assertFalse(ok)
        self.assertIn("would loop", msg)
        self.assertEqual(AgentInstaller.list_model_routes(), {})

    def test_a_second_run_changes_nothing_but_keeps_the_routes(self):
        self._write([{"providerId": "p",
                      "config": {"api": {"baseUrl": "https://gw.example.com/v1"},
                                 "modelOrder": ["m1", "m2"]}}])
        AgentInstaller.auto_model_routes()
        before = AgentInstaller.list_model_routes()
        AgentInstaller.auto_model_routes()
        self.assertEqual(AgentInstaller.list_model_routes(), before)

    def test_a_missing_or_broken_file_is_not_a_crash(self):
        self.assertEqual(AgentInstaller.auto_model_routes(), (0, []))
        with open(self.provider_config, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(AgentInstaller.auto_model_routes(), (0, []))


class TestProxyOnRegistersRoutes(unittest.TestCase):
    """`proxy on` is the path a user takes after adding a provider by hand, so it
    must leave the same routes behind as install/update do."""

    def test_cli_proxy_on_registers_model_routes(self):
        import contextlib
        import io

        from tokensafe import cli

        report = {
            "daemon": {"ok": True, "message": "launchd daemon installed"},
            "wiring": {"ok": True, "message": "claude wired"},
            "wiring_zcode": {"ok": True, "message": "ZCode wired"},
            "health": True,
            "manual_steps": [],
        }
        with patch.object(AgentInstaller, "proxy_on", return_value=report), \
                patch.object(AgentInstaller, "auto_model_routes",
                             return_value=(1, ["p: no base URL"])) as routes:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(["proxy", "on"])
        routes.assert_called_once()
        text = out.getvalue()
        self.assertIn("1 model route(s) registered", text)
        self.assertIn("no base URL", text)


if __name__ == "__main__":
    unittest.main()
