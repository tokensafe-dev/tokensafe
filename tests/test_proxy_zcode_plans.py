"""ZCode account plans (Start Plan, Coding Plan) are not proxied.

A plan is an `account:*` provider the app declares in its own registry, and its
gateway (`zcode.z.ai`) answers anything but the official ZCode client with 405
«Unsupported client». 5.17.3 pointed the plans at the proxy anyway — an `api`
overlay plus a routing header — and every plan turn failed after a ZCode restart.
The overlay is taken out and none is written:

1. install, update and `proxy on` unwind what 5.17.3 left and never touch a plan.
2. `proxy off` still removes the overlay and restores what each rule had.
3. The proxy still routes on `x-tokensafe-upstream` for a host that names its own
   upstream; the installer no longer writes it.
4. `proxy status`: a plan still pointing at the proxy, a plan going direct, and the
   profiles that bypassed the proxy.
"""

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from tokensafe import proxy as proxy_mod
from tokensafe.commands.proxy import handle_proxy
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


def _cli():
    """What `handle_proxy` unpacks from the cli object before it dispatches."""
    return SimpleNamespace(
        sys=sys, os=os, re=re, json=json, shutil=shutil, shlex=shlex, subprocess=subprocess, time=time,
        Optional=Optional, List=List, Dict=Dict, Any=Any, Tuple=Tuple,
        MetricsTracker=None, oumv_policy=None, command_registry=None, SCRIPT_DIR="", PROJECT_ROOT="",
        _run_wrapped_command=None, summarize_unittest_output=None, _describe_age=None,
        _first_path_arg=None, _run_config_command=None,
    )


class _Sandbox(unittest.TestCase):
    """Installer dependencies pointed at a temp ZCode home."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_zcode_plans_")
        self.provider_config = os.path.join(self.tmp, "provider_config.json")
        self.backup = os.path.join(self.tmp, "proxy_wiring_backup.json")
        self.log_dir = os.path.join(self.tmp, "log")
        os.mkdir(self.log_dir)
        for patcher in (
            patch.object(AgentInstaller, "ZCODE_PROVIDER_CONFIG", self.provider_config),
            patch.object(AgentInstaller, "ZCODE_LOG_DIR", self.log_dir),
            patch.object(AgentInstaller, "_proxy_routes_path",
                         staticmethod(lambda: os.path.join(self.tmp, "proxy_routes.json"))),
            patch.object(AgentInstaller, "_wiring_backup_path", return_value=self.backup),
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

    def _zcode_home(self, rules):
        self._write({"schemaVersion": 1, "config": {
            "providerOrder": ["deepseek"],
            "providerConfigRules": {"providerRules": rules},
            "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
        }})

    def _remembered(self, section):
        """What 5.17.3 noted in `proxy_wiring_backup.json` when it overlaid a rule."""
        with open(self.backup, "w", encoding="utf-8") as f:
            json.dump({"zcode_account_plans": section}, f)

    def _wired_by_5_17_3(self):
        """What `proxy on` on 5.17.3 left: two overlaid rules and its own note of them."""
        self._zcode_home([
            _rule("account:zai-start-plan", {"api": _overlay(START)}),
            _rule("account:zai-individual-coding-plan", dict(INDIVIDUAL["config"], api=_overlay(CODING))),
            _copy(CUSTOM),
        ])
        self._remembered({
            "account:bigmodel-highspeed-card": {"baseUrl": None, "header": None},
            "account:zai-individual-coding-plan": {"baseUrl": None, "header": None},
            "account:zai-start-plan": {"baseUrl": None, "header": None},
        })

    def _bytes(self):
        return open(self.provider_config, "rb").read(), os.stat(self.provider_config).st_mtime_ns


class TestZcodeAccountPlansNotWired(_Sandbox):
    """What install, update and `proxy on` do to the plans: nothing but undo."""

    def test_the_overlay_5_17_3_left_is_taken_out(self):
        self._wired_by_5_17_3()
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertIn("not proxied", msg)
        self.assertIn("removed from 2 plan(s)", msg)
        # The rule the wiring created goes; the app's own rule is as it was.
        self.assertEqual(self._rules(), [INDIVIDUAL, CUSTOM])
        self.assertEqual(AgentInstaller._zcode_account_plans_wired(), [])

    def test_nothing_is_written_once_the_overlay_is_gone(self):
        self._wired_by_5_17_3()
        self.assertTrue(AgentInstaller._wire_zcode_account_plans()[0])
        before = self._bytes()
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertEqual(msg, AgentInstaller._ZCODE_PLANS_NOT_PROXIED)
        self.assertEqual(self._bytes(), before)

    def test_a_config_that_never_had_an_overlay_is_left_alone(self):
        self._zcode_home([_copy(INDIVIDUAL), _copy(CUSTOM)])
        before = self._bytes()
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertEqual(msg, AgentInstaller._ZCODE_PLANS_NOT_PROXIED)
        self.assertEqual(self._bytes(), before)
        self.assertEqual(self._rules(), [INDIVIDUAL, CUSTOM])

    def test_no_zcode_config_is_not_created(self):
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertEqual(msg, AgentInstaller._ZCODE_PLANS_NOT_PROXIED)
        self.assertFalse(os.path.exists(self.provider_config))

    def test_the_proxy_being_up_or_down_does_not_matter(self):
        self._wired_by_5_17_3()
        with patch.object(AgentInstaller, "proxy_health", return_value=False):
            ok, _ = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok)
        self.assertEqual(self._rules(), [INDIVIDUAL, CUSTOM])

    def test_an_unreadable_config_is_left_alone(self):
        with open(self.provider_config, "w", encoding="utf-8") as f:
            f.write("{not json")
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertFalse(ok)
        self.assertIn("Could not parse", msg)
        with open(self.provider_config, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")

    def test_a_rule_that_held_its_own_api_gets_it_back(self):
        own = _rule("account:zai-start-plan", {"api": {
            "baseUrl": "https://mirror.example/anthropic", "headers": {"x-tenant": "acme"}}})
        self._zcode_home([_rule("account:zai-start-plan", {"api": {
            "baseUrl": PLAN_BASE, "headers": {"x-tenant": "acme", HEADER: START}}}), _copy(CUSTOM)])
        self._remembered({"account:zai-start-plan": {
            "baseUrl": "https://mirror.example/anthropic", "header": None}})
        ok, msg = AgentInstaller._wire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertEqual(self._rules()[0], own)

    def test_proxy_off_alone_takes_it_out_too(self):
        self._wired_by_5_17_3()
        ok, msg = AgentInstaller._unwire_zcode_account_plans()
        self.assertTrue(ok, msg)
        self.assertIn("account:zai-start-plan", msg)
        self.assertIn("account:zai-individual-coding-plan", msg)
        self.assertEqual(self._rules(), [INDIVIDUAL, CUSTOM])
        ok, msg = AgentInstaller._unwire_zcode_account_plans()
        self.assertTrue(ok)
        self.assertIn("not wired", msg)


class TestInstallAssertion(_Sandbox):
    """install, update and the .exe reclaim all funnel through `proxy on`."""

    def setUp(self):
        super().setUp()
        self._wired_by_5_17_3()

    def test_proxy_on_removes_what_5_17_3_left_and_proxy_off_keeps_it_gone(self):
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
            self.assertEqual(on["wiring_zcode_plans"]["removed"], 2)
            self.assertIn("not proxied", on["wiring_zcode_plans"]["message"])
            self.assertEqual(AgentInstaller._zcode_account_plans_wired(), [])
            self.assertEqual(AgentInstaller.proxy_status()["zcode_account_plans"], [])
            off = AgentInstaller.proxy_off()
            self.assertTrue(off["unwired_zcode_plans"]["ok"], off)
            self.assertEqual(self._rules(), [INDIVIDUAL, CUSTOM])


class TestStatusLines(unittest.TestCase):
    """A plan going direct is the design; a plan still on the proxy is 5.17.3's."""

    def _status(self, **overrides):
        state = {"health": True, "opted_out": False, "claude_code_wired": False,
                 "claude_code_env_value": None, "zcode_providers": [], "zcode_account_plans": [],
                 "zcode_direct": {}, "codex_wired": False, "cursor_wired": False,
                 "cursor_base_url": None, "model_routes": {}, "traffic_age_seconds": None,
                 "heartbeat_age_seconds": None}
        state.update(overrides)
        out = io.StringIO()
        with patch.object(AgentInstaller, "proxy_status", return_value=state), \
                patch.object(AgentInstaller, "ZCODE_PROVIDER_CONFIG", __file__), \
                contextlib.redirect_stdout(out):
            handle_proxy("proxy", ["proxy", "status"], _cli())
        return out.getvalue()

    def test_a_plan_going_direct_is_not_a_warning(self):
        text = self._status(zcode_direct={"account:zai-start-plan -> zcode.z.ai": 3})
        self.assertIn("ZCode plans:       ○ direct", text)
        self.assertNotIn("for a plan", text)
        self.assertNotIn("⚠ at least", text)

    def test_a_custom_provider_bypassing_the_proxy_still_is_one(self):
        text = self._status(zcode_direct={"deepseek -> api.deepseek.com": 1})
        self.assertIn("⚠ at least 1 model request(s)", text)
        self.assertIn("for a custom provider", text)

    def test_a_plan_left_on_the_proxy_by_5_17_3_is_named(self):
        text = self._status(zcode_account_plans=["account:zai-start-plan"])
        self.assertIn("account:zai-start-plan still point at the proxy (left by 5.17.3)", text)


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
                         "TOKENSAFE_PROXY_TOKEN", "TOKENSAFE_ALLOW_LOCAL_UPSTREAM")}
        os.environ["TOKENSAFE_DATA_DIR"] = cls.tmp
        os.environ["TOKENSAFE_ALLOW_LOCAL_UPSTREAM"] = "1"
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



if __name__ == "__main__":
    unittest.main()

