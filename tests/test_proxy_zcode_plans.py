"""ZCode account plans (Start Plan, Coding Plan) through the proxy.

The plans are `account:*` providers the app declares in its own registry: no
config.json entry to clone, no clear-text key to fingerprint, and two plans
serve the same model ids. The wiring overlays each plan's rule with the proxy
base URL plus a header naming the real upstream, and the proxy routes on that
header ahead of the route tables.

1. The overlay in `provider_config.json`: written, re-asserted, removed.
2. The header as a route: honoured first, validated, never forwarded upstream.
3. `proxy status`: which plans are wired, and which profile went direct.
"""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from tokensafe import proxy as proxy_mod
from tokensafe.installer import AgentInstaller
from tokensafe.proxy_pkg import redaction as proxy_redaction
from tokensafe.proxy_pkg.redaction import UPSTREAM_HINT_HEADER

START = "https://zcode.z.ai/api/v1/zcode-plan/anthropic"
CODING = "https://api.z.ai/api/anthropic"
HEADER = UPSTREAM_HINT_HEADER


def _rule(provider_id, config=None):
    rule = {"providerId": provider_id}
    if config is not None:
        rule["config"] = config
    return rule


def _registry(*plans):
    """The app's registry in its encoded-map layout."""
    providers = [
        {"providerId": pid, "providerName": pid, "config": {
            "access": {"type": "zhipu-account"},
            "api": {"type": "anthropic-messages", "baseUrl": base}}}
        for pid, base in plans
    ]
    return {"schemaVersion": 1, "revision": 7, "config": {
        "providerConfigRules": {"key": ["templateRules", "providerRules"], "value": [[], providers]},
        "modelConfigRules": {"key": ["providerModelRules"], "value": [[]]},
    }}


def _copy(value):
    return json.loads(json.dumps(value))


CUSTOM = {
    "providerId": "deepseek", "templateId": "deepseek", "providerName": "DeepSeek",
    "config": {"access": {"type": "api-key", "apiKey": "enc"}, "api": {"baseUrl": "http://127.0.0.1:8765"},
               "modelOrder": ["deepseek-flash"]},
}

INDIVIDUAL = _rule("account:zai-individual-coding-plan", {"modelOrder": ["GLM-5.3", "GLM-5.3-Flash"]})

PLAN_BASE = AgentInstaller.PROXY_BASE_URL


def _overlay(upstream):
    return {"baseUrl": PLAN_BASE, "headers": {HEADER: upstream}}


class _Sandbox(unittest.TestCase):
    """Installer dependencies pointed at a temp ZCode home."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_zcode_plans_")
        self.provider_config = os.path.join(self.tmp, "provider_config.json")
        self.registry = os.path.join(self.tmp, "zcode-builtin.json")
        self.log_dir = os.path.join(self.tmp, "log")
        os.mkdir(self.log_dir)
        for patcher in (
            patch.object(AgentInstaller, "ZCODE_PROVIDER_CONFIG", self.provider_config),
            patch.object(AgentInstaller, "ZCODE_LOG_DIR", self.log_dir),
            patch.object(AgentInstaller, "_proxy_routes_path",
                         staticmethod(lambda: os.path.join(self.tmp, "proxy_routes.json"))),
            patch.object(AgentInstaller, "_wiring_backup_path",
                         return_value=os.path.join(self.tmp, "proxy_wiring_backup.json")),
            patch.object(AgentInstaller, "proxy_health", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, data):
        with open(self.provider_config, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def _load(self):
        with open(self.provider_config, "r", encoding="utf-8") as f:
            return json.load(f)

    def _rules(self):
        return self._load()["config"]["providerConfigRules"]["providerRules"]

    def _rule(self, provider_id):
        return next(r for r in self._rules() if r["providerId"] == provider_id)

    def _zcode_home(self, rules):
        self._write({"schemaVersion": 1, "config": {
            "providerOrder": ["deepseek"],
            "providerConfigRules": {"providerRules": rules},
            "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
        }})

    def _no_registry(self):
        patcher = patch.object(AgentInstaller, "_zcode_provider_registry_path", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestZcodeAccountPlanWiring(_Sandbox):
    def setUp(self):
        super().setUp()
        self._declare(("account:zai-start-plan", START), ("account:zai-individual-coding-plan", CODING))
        self._zcode_home([_copy(INDIVIDUAL), _copy(CUSTOM)])

    def _declare(self, *plans):
        with open(self.registry, "w", encoding="utf-8") as f:
            json.dump(_registry(*plans), f)
        if not hasattr(self, "_registry_patch"):
            self._registry_patch = patch.object(
                AgentInstaller, "_zcode_provider_registry_path", return_value=self.registry)
            self._registry_patch.start()
            self.addCleanup(self._registry_patch.stop)

    def test_every_declared_plan_is_overlaid_and_nothing_else_changes(self):
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertEqual(self._rule("account:zai-start-plan"),
                         _rule("account:zai-start-plan", {"api": _overlay(START)}))
        # A rule the app already kept everything it had.
        self.assertEqual(self._rule("account:zai-individual-coding-plan"),
                         _rule("account:zai-individual-coding-plan",
                               dict(INDIVIDUAL["config"], api=_overlay(CODING))))
        # A custom provider's rule is not ours to touch.
        self.assertIn(CUSTOM, self._rules())
        self.assertEqual(AgentInstaller._zcode_account_plans_wired(),
                         ["account:zai-individual-coding-plan", "account:zai-start-plan"])

    def test_a_second_run_leaves_the_file_alone(self):
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        before = open(self.provider_config, "rb").read(), os.stat(self.provider_config).st_mtime_ns
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok)
        self.assertIn("already wired", msg)
        after = open(self.provider_config, "rb").read(), os.stat(self.provider_config).st_mtime_ns
        self.assertEqual(after, before)

    def test_no_wiring_while_the_proxy_is_down(self):
        with patch.object(AgentInstaller, "proxy_health", return_value=False):
            ok, _ = AgentInstaller._wire_zcode_account_plans()
        self.assertFalse(ok)
        self.assertEqual(self._rules(), [INDIVIDUAL, CUSTOM])

    def test_a_plan_that_moves_is_repointed(self):
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        moved = "https://zcode.example/api/v1/zcode-plan/anthropic"
        self._declare(("account:zai-start-plan", moved), ("account:zai-individual-coding-plan", CODING))
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        self.assertEqual(self._rule("account:zai-start-plan")["config"]["api"]["headers"][HEADER], moved)

    def test_an_overlay_the_app_resets_is_asserted_again(self):
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        data = self._load()
        api = next(r for r in data["config"]["providerConfigRules"]["providerRules"]
                   if r["providerId"] == "account:zai-start-plan")["config"]["api"]
        api["baseUrl"] = START  # the app wrote its own value back
        api.pop("headers")
        self._write(data)
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertNotIn("already wired", msg)
        self.assertEqual(self._rule("account:zai-start-plan")["config"]["api"], _overlay(START))

    def test_rollback_restores_each_rule(self):
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        ok, msg = AgentInstaller._unwire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertIn("account:zai-start-plan", msg)
        # A rule the wiring created goes away; one the app kept is as it was.
        self.assertEqual(self._rules(), [INDIVIDUAL, CUSTOM])
        self.assertEqual(AgentInstaller._zcode_account_plans_wired(), [])
        ok, msg = AgentInstaller._unwire_zcode_account_plans()
        self.assertTrue(ok)
        self.assertIn("not wired", msg)

    def test_rollback_puts_back_what_the_rule_had(self):
        own = _rule("account:zai-start-plan", {"api": {
            "baseUrl": "https://mirror.example/anthropic", "headers": {"x-tenant": "acme"}}})
        self._zcode_home([own, _copy(CUSTOM)])
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        self.assertTrue(AgentInstaller._unwire_zcode_account_plans()[0])
        self.assertEqual(self._rules()[0], own)

    def test_a_plan_the_app_retires_loses_its_stale_overlay(self):
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        self._declare(("account:zai-individual-coding-plan", CODING))
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        self.assertEqual([r["providerId"] for r in self._rules()],
                         ["account:zai-individual-coding-plan", "deepseek"])
        self.assertEqual(AgentInstaller._zcode_account_plans_wired(), ["account:zai-individual-coding-plan"])

    def test_an_unreadable_config_is_left_alone(self):
        with open(self.provider_config, "w", encoding="utf-8") as f:
            f.write("{not json")
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertFalse(ok)
        self.assertIn("Could not parse", msg)
        with open(self.provider_config, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")

    def test_a_first_run_config_is_created_in_the_app_schema(self):
        os.remove(self.provider_config)
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        data = self._load()
        self.assertEqual(data["schemaVersion"], 1)
        self.assertEqual(data["config"]["modelConfigRules"],
                         {"providerModelRules": [], "manualProviderModelRules": []})
        self.assertEqual(len(self._rules()), 2)
        self.assertTrue(AgentInstaller._unwire_zcode_account_plans()[0])
        self.assertEqual(self._rules(), [])


class TestWiringWithoutTheAppRegistry(_Sandbox):
    def setUp(self):
        super().setUp()
        self._no_registry()

    def test_only_a_plan_the_app_keeps_a_rule_for_is_wired(self):
        # Without the registry a plan id is no proof that this ZCode declares it.
        self._zcode_home([_copy(INDIVIDUAL), _copy(CUSTOM)])
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertEqual([r["providerId"] for r in self._rules()],
                         ["account:zai-individual-coding-plan", "deepseek"])
        self.assertEqual(AgentInstaller._zcode_account_plans_wired(), ["account:zai-individual-coding-plan"])

    def test_nothing_vouches_for_a_plan_id_so_nothing_is_written(self):
        self._zcode_home([_copy(CUSTOM)])
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertFalse(ok)
        self.assertEqual(self._rules(), [CUSTOM])


class TestInstallAssertion(_Sandbox):
    """install, update and the .exe reclaim all funnel through `proxy on`."""

    def setUp(self):
        super().setUp()
        self._no_registry()
        self._zcode_home([_copy(INDIVIDUAL), _copy(CUSTOM)])

    def test_proxy_on_wires_the_plans_and_proxy_off_removes_them(self):
        with patch.multiple(
            AgentInstaller,
            install_proxy_daemon=classmethod(lambda cls: (True, "daemon")),
            remove_proxy_daemon=classmethod(lambda cls: (True, "daemon")),
            _wait_proxy_health=staticmethod(lambda timeout=0.0: True),
            wire_proxy_config=classmethod(lambda cls: (True, "claude code")),
            unwire_proxy_config=classmethod(lambda cls: (True, "claude code")),
            _wire_zcode_provider=classmethod(lambda cls: (True, "clones")),
            _unwire_zcode_provider=classmethod(lambda cls: (True, "clones")),
            _wire_codex_provider=classmethod(lambda cls: (True, "codex")),
            _unwire_codex_provider=classmethod(lambda cls: (True, "codex")),
            _wire_cursor_provider=classmethod(lambda cls: (True, "cursor")),
            _unwire_cursor_provider=classmethod(lambda cls: (True, "cursor")),
            auto_model_routes=staticmethod(lambda: (0, [])),
            set_proxy_opt_out=staticmethod(lambda opted_out: None),
            proxy_opted_out=staticmethod(lambda: False),
            _zcode_wired_providers=staticmethod(lambda: []),
            _codex_wired=staticmethod(lambda: False),
            _cursor_wired=staticmethod(lambda: False),
        ):
            on = AgentInstaller.proxy_on()
            self.assertTrue(on["wiring_zcode_plans"]["ok"], on)
            self.assertEqual(AgentInstaller._zcode_account_plans_wired(), ["account:zai-individual-coding-plan"])
            self.assertEqual(AgentInstaller.proxy_status()["zcode_account_plans"],
                             ["account:zai-individual-coding-plan"])
            off = AgentInstaller.proxy_off()
            self.assertTrue(off["unwired_zcode_plans"]["ok"], off)
            self.assertEqual(AgentInstaller._zcode_account_plans_wired(), [])


class TestUpstreamHintRoute(unittest.TestCase):
    """The header is a route that wins over the tables, and refuses nonsense."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_zcode_hint_")
        patcher = patch.object(proxy_mod, "resolve_data_dir", return_value=self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_the_header_wins_over_key_and_model_routes(self):
        key = "zai-key-123"
        with open(os.path.join(self.tmp, "proxy_routes.json"), "w") as f:
            json.dump({proxy_mod._key_fingerprint(key): {"upstream_url": CODING + "/v1/messages"},
                       "__models__": {"GLM-5.4": CODING}}, f)
        self.assertEqual(proxy_mod._apply_route_override(key, "", "GLM-5.4", START), START)
        # Without the header the tables answer as before.
        self.assertEqual(proxy_mod._apply_route_override(key, "", "GLM-5.4"), CODING + "/v1/messages")
        self.assertEqual(proxy_mod._apply_route_override("other-key", "", "GLM-5.4"), CODING)

    def test_only_a_real_upstream_is_honoured(self):
        def hint(value):
            return proxy_mod.upstream_hint({HEADER: value})

        self.assertEqual(hint("  " + START + "  "), START)
        for bad in ("", "   ", "ftp://zcode.z.ai/x", "zcode.z.ai", "http://127.0.0.1:8765",
                    "http://localhost:8765/v1", "https://x.example/a\r\nx-api-key: 1"):
            self.assertEqual(hint(bad), "", bad)
        self.assertEqual(proxy_mod.upstream_hint({}), "")

    def test_install_and_proxy_share_one_header_name(self):
        self.assertEqual(AgentInstaller.ZCODE_PLAN_UPSTREAM_HEADER, HEADER)


class _PlanUpstream(BaseHTTPRequestHandler):
    """The plan's endpoint: records what reached it and answers with SSE."""
    seen = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        type(self).seen.append({"path": self.path,
                                "headers": {k.lower(): v for k, v in self.headers.items()}})
        if self.path.endswith("/count_tokens"):
            data, content_type = b'{"input_tokens": 12}', "application/json"
        else:
            data, content_type = (
                b'event: message_start\n'
                b'data: {"type":"message_start","message":{"id":"msg_stub","type":"message",'
                b'"role":"assistant","model":"GLM-5.4","content":[],"stop_reason":null,'
                b'"usage":{"input_tokens":5,"output_tokens":1}}}\n\n'
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            ), "text/event-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


class TestPlanRequestThroughTheProxy(unittest.TestCase):
    """The real handler in front of the plan's endpoint, with no route for the model."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tokensafe-zcode-plans-")
        cls._old_env = {k: os.environ.get(k) for k in
                        ("TOKENSAFE_DATA_DIR", "TOKENSAFE_UPSTREAM_URL", "DEEPSEEK_API_KEY",
                         "TOKENSAFE_PROXY_TOKEN")}
        os.environ["TOKENSAFE_DATA_DIR"] = cls.tmp
        os.environ.setdefault("DEEPSEEK_API_KEY", "stub-key")
        os.environ.pop("TOKENSAFE_UPSTREAM_URL", None)
        os.environ.pop("TOKENSAFE_PROXY_TOKEN", None)
        # The proxy has routes, none for GLM-5.4: without the header it must refuse.
        with open(os.path.join(cls.tmp, "proxy_routes.json"), "w") as f:
            json.dump({"__models__": {"deepseek-flash": "https://api.deepseek.com/anthropic"}}, f)
        _PlanUpstream.seen = []
        cls.upstream, port = _serve(_PlanUpstream)
        cls.plan_base = f"http://127.0.0.1:{port}/zcode-plan/anthropic"
        from tokensafe.proxy import TokenSafeProxyHandler
        cls.proxy, cls.proxy_port = _serve(TokenSafeProxyHandler)
        cls.message = {"model": "GLM-5.4", "max_tokens": 16, "stream": True,
                       "messages": [{"role": "user", "content": "ping"}]}

    @classmethod
    def tearDownClass(cls):
        for server in (getattr(cls, "proxy", None), getattr(cls, "upstream", None)):
            if server is not None:
                server.shutdown()
                server.server_close()
        for key, value in cls._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _post(self, path="/v1/messages", hint=None):
        headers = {"Content-Type": "application/json", "x-api-key": "plan-key"}
        if hint:
            headers[HEADER] = hint
        req = urllib.request.Request(f"http://127.0.0.1:{self.proxy_port}{path}",
                                     data=json.dumps(self.message).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_the_header_names_the_upstream_and_the_plan_key_travels(self):
        _PlanUpstream.seen = []
        status, body = self._post(hint=self.plan_base)
        self.assertEqual(status, 200, body)
        (reached,) = _PlanUpstream.seen
        self.assertEqual(reached["path"], "/zcode-plan/anthropic/v1/messages")
        self.assertEqual(reached["headers"].get("x-api-key"), "plan-key")
        # The routing header is the client's business with the proxy, not the plan's.
        self.assertNotIn(HEADER, reached["headers"])

    def test_without_the_header_the_request_is_refused_not_misrouted(self):
        _PlanUpstream.seen = []
        status, body = self._post()
        self.assertEqual(status, 502)
        self.assertIn(b"no upstream route", body)
        self.assertIn(b"GLM-5.4", body)
        self.assertEqual(_PlanUpstream.seen, [])

    def test_a_header_naming_the_proxy_itself_is_ignored(self):
        # The guard knows the daemon by its default port; this test daemon is elsewhere.
        with patch.object(proxy_redaction, "_SELF_PORTS", {8765, self.proxy_port}):
            status, _ = self._post(hint=f"http://127.0.0.1:{self.proxy_port}/zcode-plan/anthropic")
        self.assertEqual(status, 502)

    def test_count_tokens_takes_the_same_route(self):
        _PlanUpstream.seen = []
        status, body = self._post(path="/v1/messages/count_tokens", hint=self.plan_base)
        self.assertEqual(status, 200, body)
        self.assertEqual(_PlanUpstream.seen[0]["path"], "/zcode-plan/anthropic/v1/messages/count_tokens")


class TestDirectTrafficReport(_Sandbox):
    def _line(self, base, profile="account:zai-start-plan", compact=True):
        record = {"timestamp": "2026-12-18T20:10:27.947Z", "event": "model.sdk.stream.completed",
                  "context": {"baseURL": base, "providerId": profile, "modelId": "GLM-5.4"}}
        # The host writes compact JSON; the spaced form is what a log pretty-printer leaves.
        return json.dumps(record, separators=(",", ":")) if compact else json.dumps(record)

    def _today_log(self, lines):
        day = time.strftime("%Y-%m-%d")
        with open(os.path.join(self.log_dir, f"zcode-{day}.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def test_only_requests_that_skipped_the_proxy_are_counted(self):
        self._today_log(
            [self._line("https://zcode.z.ai/api/v1/zcode-plan/anthropic")] * 3
            + [self._line(PLAN_BASE, "deepseek")] * 5
            + [self._line("https://api.deepseek.com/anthropic", "deepseek", compact=False)]
            + [json.dumps({"event": "tool.executed", "context": {"baseURL": "https://ignored.example"}})])
        self.assertEqual(AgentInstaller._zcode_direct_traffic_today(),
                         {"account:zai-start-plan -> zcode.z.ai": 3, "deepseek -> api.deepseek.com": 1})

    def test_no_log_today_is_no_report(self):
        self.assertEqual(AgentInstaller._zcode_direct_traffic_today(), {})

    def test_only_the_tail_of_a_long_log_is_read(self):
        self._today_log([self._line(START)] * 400)
        whole = AgentInstaller._zcode_direct_traffic_today()
        tail = AgentInstaller._zcode_direct_traffic_today(tail_bytes=4000)
        self.assertEqual(whole, {"account:zai-start-plan -> zcode.z.ai": 400})
        self.assertEqual(sum(tail.values()), len(tail) and tail["account:zai-start-plan -> zcode.z.ai"])
        self.assertGreater(sum(tail.values()), 0)
        self.assertLess(sum(tail.values()), 400)


class TestProviderRegistryLocation(_Sandbox):
    """The registry is found in the layouts the Windows Setup and Linux use."""

    def _only_here(self):
        # This machine may have the real app: nothing outside the sandbox exists for the lookup.
        real = os.path.isfile
        return patch("os.path.isfile", side_effect=lambda p: real(p) and str(p).startswith(self.tmp))

    def test_a_per_user_install_is_found_by_localappdata(self):
        root = os.path.join(self.tmp, "LocalAppData", "Programs", "zcode")
        path = os.path.join(root, "resources", "config", "provider", "zcode-builtin.json")
        os.makedirs(os.path.dirname(path))
        open(path, "w").close()
        with patch.dict(os.environ, {"LOCALAPPDATA": os.path.join(self.tmp, "LocalAppData")}), self._only_here():
            self.assertEqual(AgentInstaller._zcode_provider_registry_path(), path)

    def test_a_per_machine_install_is_found_by_programfiles(self):
        root = os.path.join(self.tmp, "Program Files", "ZCode", "resources")
        path = os.path.join(root, "config", "provider", "zcode-builtin.json")
        os.makedirs(os.path.dirname(path))
        open(path, "w").close()
        with patch.dict(os.environ, {"PROGRAMFILES": os.path.join(self.tmp, "Program Files")}), self._only_here():
            self.assertEqual(AgentInstaller._zcode_provider_registry_path(), path)

    def test_nothing_installed_means_no_registry(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": "", "PROGRAMFILES": "", "PROGRAMFILES(X86)": ""}), self._only_here():
            self.assertIsNone(AgentInstaller._zcode_provider_registry_path())


if __name__ == "__main__":
    unittest.main()

