"""Hardening of the local proxy daemon.

The proxy listens on loopback, but any process on the machine can reach it, and
the launchd/systemd unit keeps it alive for the life of the install. That makes
"unbounded" a bug class of its own: a request body of arbitrary size, an
unbounded number of handler threads, a state dict keyed by rotating keys and an
append-only log all grow without a limit. These tests pin the bounds and the
routing guards that keep a misconfigured route from looping back into the
proxy.
"""

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import proxy as proxy_mod
from tokensafe.secret_redactor import SecretRedactor


def _fake_handler(headers=None, body=b""):
    """A handler with only what `_read_request_body` touches.

    Constructing a real BaseHTTPRequestHandler needs a socket; the body guards
    are pure functions of `self.headers` and `self.rfile`.
    """
    handler = proxy_mod.TokenSafeProxyHandler.__new__(proxy_mod.TokenSafeProxyHandler)
    handler.headers = headers if headers is not None else {}
    handler.rfile = io.BytesIO(body)
    return handler


def _chunked(*chunks):
    out = b""
    for chunk in chunks:
        out += f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
    return out + b"0\r\n\r\n"


class TestRequestBodyLimits(unittest.TestCase):
    def setUp(self):
        # A small cap keeps the test fast; the guard is the same code path.
        patcher = patch.object(proxy_mod, "_MAX_BODY_BYTES", 4096)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_body_over_the_cap_is_refused_before_it_is_read(self):
        cap = proxy_mod._MAX_BODY_BYTES
        handler = _fake_handler(headers={"Content-Length": str(cap + 1)}, body=b"x")
        with self.assertRaises(proxy_mod._BodyTooLarge):
            handler._read_request_body()

    def test_a_body_at_the_cap_is_read(self):
        handler = _fake_handler(headers={"Content-Length": "5"}, body=b"hello")
        self.assertEqual(handler._read_request_body(), b"hello")

    def test_a_chunked_stream_cannot_run_past_the_cap(self):
        part = b"y" * 1024
        handler = _fake_handler(headers={"Transfer-Encoding": "chunked"},
                                body=_chunked(*([part] * 5)))
        with self.assertRaises(proxy_mod._BodyTooLarge):
            handler._read_request_body()

    def test_a_chunked_body_under_the_cap_is_reassembled(self):
        handler = _fake_handler(headers={"Transfer-Encoding": "chunked"},
                                body=_chunked(b"abc", b"def"))
        self.assertEqual(handler._read_request_body(), b"abcdef")

    def test_a_hostile_content_length_is_a_client_error_not_a_crash(self):
        for value in ("-1", "abc", ""):
            handler = _fake_handler(headers={"Content-Length": value}, body=b"")
            with self.assertRaises(ValueError):
                handler._read_request_body()

    def test_a_hostile_chunk_size_is_a_client_error(self):
        handler = _fake_handler(headers={"Transfer-Encoding": "chunked"}, body=b"zz\r\n")
        with self.assertRaises(ValueError):
            handler._read_request_body()


class TestErrorResponseAfterHeaders(unittest.TestCase):
    def test_no_second_status_line_once_a_response_started(self):
        handler = _fake_handler()
        handler.command = "POST"
        handler.path = "/v1/messages"
        handler._headers_sent = True
        handler.close_connection = False
        handler.send_response = Mock(side_effect=AssertionError("double response"))
        handler._send_json_error(502, "upstream died")
        self.assertTrue(handler.close_connection)
        handler.send_response.assert_not_called()


class TestConcurrencyBound(unittest.TestCase):
    def test_the_handler_thread_pool_has_a_hard_ceiling(self):
        semaphore = proxy_mod._REQUEST_SEMAPHORE
        self.assertIsInstance(semaphore, type(threading.BoundedSemaphore()))
        held = 0
        try:
            while held < proxy_mod._MAX_CONCURRENT_REQUESTS:
                self.assertTrue(semaphore.acquire(blocking=False))
                held += 1
            self.assertFalse(semaphore.acquire(blocking=False))
        finally:
            for _ in range(held):
                semaphore.release()


class TestCacheStateBounds(unittest.TestCase):
    def test_the_cache_state_dicts_stay_bounded(self):
        over = proxy_mod._CACHE_STATE_MAX_KEYS + 50
        with patch.multiple(
            proxy_mod,
            _SESSION_CACHE_WARM={("k", f"m{i}"): True for i in range(over)},
            _COLD_CACHE_PENDING={("k", f"n{i}"): True for i in range(over)},
        ):
            proxy_mod._bound_cache_state()
            self.assertEqual(len(proxy_mod._SESSION_CACHE_WARM),
                             proxy_mod._CACHE_STATE_MAX_KEYS)
            self.assertEqual(len(proxy_mod._COLD_CACHE_PENDING),
                             proxy_mod._CACHE_STATE_MAX_KEYS)
            # Oldest insertions go first.
            self.assertNotIn(("k", "m0"), proxy_mod._SESSION_CACHE_WARM)


class TestProxyLogRotation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.log_path = os.path.join(self._tmp.name, "proxy.log")
        with open(self.log_path, "wb") as handle:
            handle.write(b"z" * (proxy_mod._PROXY_LOG_MAX_BYTES + 1))
        for patcher in (
            patch.object(proxy_mod, "resolve_data_dir", lambda: self._tmp.name),
            patch.object(proxy_mod, "_last_proxy_log_check", 0.0),
            patch.object(proxy_mod, "_PROXY_LOG_MAX_BYTES", 16),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, same_file: bool):
        real_os = os

        class _ProxyOS:
            """`os` with two members stubbed (a full Mock turns O_* into Mocks)."""

            def __getattr__(self, name):
                return getattr(real_os, name)

            def fstat(self, fd):
                return real_os.stat(self_log if same_file else __file__)

            def dup2(self, src, dst):
                self.dup2_calls.append((src, dst))

        self_log = self.log_path
        fake_os = _ProxyOS()
        fake_os.dup2_calls = []
        with patch.object(proxy_mod, "os", fake_os):
            proxy_mod._rotate_proxy_log_if_needed()
        return fake_os

    def test_a_log_over_the_cap_is_rotated(self):
        self._run(same_file=True)
        self.assertTrue(os.path.exists(self.log_path + ".1"))
        self.assertEqual(os.path.getsize(self.log_path), 0)

    def test_a_foreground_terminal_is_left_alone(self):
        # fd 2 is not that file (a terminal, or the systemd journal): rewriting
        # it would detach the daemon's own stderr from where it is collected.
        fake_os = self._run(same_file=False)
        self.assertFalse(os.path.exists(self.log_path + ".1"))
        self.assertEqual(fake_os.dup2_calls, [])

    def test_backups_are_capped(self):
        for index in range(1, proxy_mod._PROXY_LOG_BACKUPS + 1):
            with open(f"{self.log_path}.{index}", "wb") as handle:
                handle.write(b"old")
        self._run(same_file=True)
        self.assertFalse(os.path.exists(
            f"{self.log_path}.{proxy_mod._PROXY_LOG_BACKUPS + 1}"))
        with open(self.log_path + ".1", "rb") as handle:
            self.assertGreater(len(handle.read()), 3)


class TestStreamUsage(unittest.TestCase):
    def test_an_unknown_openai_compatible_server_is_asked_by_default(self):
        self.assertIn("generic", proxy_mod.STREAM_USAGE_PROVIDERS)
        payload = {"stream": True}
        self.assertTrue(proxy_mod._ensure_stream_usage(payload, "generic"))
        self.assertEqual(payload["stream_options"], {"include_usage": True})

    def test_the_escape_hatch_drops_only_generic(self):
        # A server that answers 400 on the unknown field: disable it there and
        # the known providers keep being asked.
        with patch.dict(os.environ, {"TOKENSAFE_STREAM_USAGE_GENERIC": "0"}, clear=False):
            providers = proxy_mod._stream_usage_providers()
        self.assertNotIn("generic", providers)
        self.assertEqual(providers, frozenset({"openai", "deepseek", "gemini"}))

    def test_a_known_provider_is_asked_for_the_usage_chunk(self):
        payload = {"stream": True}
        self.assertTrue(proxy_mod._ensure_stream_usage(payload, "openai"))
        self.assertEqual(payload["stream_options"], {"include_usage": True})

    def test_a_non_streaming_request_is_left_alone(self):
        payload = {"stream": False}
        self.assertFalse(proxy_mod._ensure_stream_usage(payload, "openai"))
        self.assertNotIn("stream_options", payload)


class TestSelfRouteGuard(unittest.TestCase):
    def test_an_upstream_url_naming_the_proxy_is_dropped(self):
        self.assertEqual(
            proxy_mod._apply_route_override(
                "", f"http://127.0.0.1:{proxy_mod.DEFAULT_PORT}/v1", ""),
            "",
        )

    def test_a_real_upstream_is_kept(self):
        self.assertEqual(
            proxy_mod._apply_route_override("", "https://api.deepseek.com/v1", ""),
            "https://api.deepseek.com/v1",
        )


class TestUnifiedBrief(unittest.TestCase):
    def setUp(self):
        proxy_mod._BRIEF_CACHE.clear()
        self.addCleanup(proxy_mod._BRIEF_CACHE.clear)

    def test_the_brief_is_built_once_per_ttl(self):
        calls = []

        def _fake(ws_root, include_live=False):
            calls.append(ws_root)
            return "[TokenSafe OUMV routing brief]\n- frontend react/vite"

        with patch("tokensafe.session_brief.build_workspace_brief", _fake):
            first = proxy_mod._workspace_brief_cached("/ws/one")
            second = proxy_mod._workspace_brief_cached("/ws/one")
            self.assertIn("[TokenSafe OUMV routing brief]", first)
            self.assertEqual(first, second)
            self.assertEqual(len(calls), 1)
            with patch.object(proxy_mod, "_BRIEF_CACHE_TTL_S", 0.0):
                proxy_mod._workspace_brief_cached("/ws/one")
            self.assertEqual(len(calls), 2)

    def test_a_failing_builder_does_not_break_the_request(self):
        with patch("tokensafe.session_brief.build_workspace_brief",
                   side_effect=RuntimeError("boom")):
            self.assertEqual(proxy_mod._workspace_brief_cached("/ws/two"), "")


class TestTeamCacheInProxy(unittest.TestCase):
    """The proxy shares exactly one artifact: the architecture banner."""

    def setUp(self):
        proxy_mod._BANNER_CACHE.clear()
        proxy_mod._TEAM_BANNER_STATS.update({"hit": 0, "miss": 0, "published": 0, "skipped": 0})
        self.addCleanup(proxy_mod._BANNER_CACHE.clear)
        patcher = patch.dict(os.environ, {"TOKENSAFE_PROXY_TEAM_CACHE": "1"}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _with_gate(self, allowed: bool):
        return patch("tokensafe.proxy._proxy_team_cache_allowed", lambda: allowed)

    def test_the_kill_switch_wins_over_an_allowed_team(self):
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_TEAM_CACHE": "0"}, clear=False):
            self.assertFalse(proxy_mod._proxy_team_cache_allowed())

    def test_the_suite_never_reaches_the_production_cache(self):
        with patch.dict(os.environ, {"TOKENSAFE_TESTS": "1"}, clear=False):
            os.environ.pop("TOKENSAFE_PROXY_TEAM_CACHE", None)
            self.assertFalse(proxy_mod._proxy_team_cache_allowed())

    def test_a_cold_index_takes_the_banner_from_the_team(self):
        with self._with_gate(True), \
             patch("tokensafe.proxy.GraphEngine") as graph, \
             patch("tokensafe.proxy._team_banner_key", lambda ws: "k"), \
             patch("tokensafe.proxy._team_cached_banner", return_value="TEAM BANNER") as fetch:
            graph.get_cached.return_value = None
            self.assertEqual(proxy_mod._workspace_banner("/ws/cold"), "TEAM BANNER")
            fetch.assert_called_once_with("k")

    def test_a_warm_index_answers_locally_and_seeds_the_team(self):
        graph_obj = Mock()
        graph_obj.format_topology_banner.return_value = "LOCAL BANNER"
        with self._with_gate(True), \
             patch("tokensafe.proxy.GraphEngine") as graph, \
             patch("tokensafe.proxy._team_banner_key", lambda ws: "k"), \
             patch("tokensafe.proxy._team_cached_banner") as fetch, \
             patch("tokensafe.proxy._publish_team_banner") as publish:
            graph.get_cached.return_value = graph_obj
            self.assertEqual(proxy_mod._workspace_banner("/ws/warm"), "LOCAL BANNER")
            fetch.assert_not_called()
            publish.assert_called_once_with("k", "LOCAL BANNER")

    def test_no_team_key_means_no_lookup_and_no_publish(self):
        with self._with_gate(True), \
             patch("tokensafe.proxy.GraphEngine") as graph, \
             patch("tokensafe.proxy._team_banner_key", lambda ws: ""), \
             patch("tokensafe.proxy._team_cached_banner") as fetch, \
             patch("tokensafe.proxy._publish_team_banner") as publish:
            graph.get_cached.return_value = None
            self.assertEqual(proxy_mod._workspace_banner("/ws/nogit"), "")
            fetch.assert_not_called()
            publish.assert_not_called()

    def test_the_banner_is_memoized_per_workspace(self):
        graph_obj = Mock()
        graph_obj.format_topology_banner.return_value = "B"
        with self._with_gate(False), patch("tokensafe.proxy.GraphEngine") as graph:
            graph.get_cached.return_value = graph_obj
            proxy_mod._workspace_banner("/ws/memo")
            proxy_mod._workspace_banner("/ws/memo")
            self.assertEqual(graph.get_cached.call_count, 1)

    def test_the_status_payload_names_the_gates(self):
        handler = _fake_handler()
        handler.server = Mock()
        handler.server.server_address = ("127.0.0.1", 8765)
        sent = {}
        handler.send_response = lambda code: sent.update(status=code)
        handler.send_header = lambda k, v: sent.update({k: v})
        handler.end_headers = lambda: None
        handler.wfile = io.BytesIO()
        with patch("tokensafe.proxy._proxy_team_cache_allowed", lambda: False):
            handler._send_status_json()
        payload = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(sent["status"], 200)
        self.assertEqual(payload["proxy"]["port"], 8765)
        self.assertFalse(payload["team_cache"]["enabled"])
        self.assertIn("ARCH_INDEX", payload["team_cache"]["shares"][0])


class TestSystemContextInjection(unittest.TestCase):
    MARK = "[TokenSafe OUMV routing brief]"

    def _build(self, existing: str):
        return [] if self.MARK in existing else [self.MARK]

    def test_a_request_with_no_system_prompt_gets_one(self):
        messages = [{"role": "user", "content": "hi"}]
        payload = {"messages": messages}
        self.assertTrue(proxy_mod.prepend_system_context(payload, messages, self._build))
        self.assertEqual(messages[0], {"role": "system", "content": self.MARK})
        self.assertEqual(messages[1]["content"], "hi")

    def test_an_anthropic_request_gets_a_system_field_not_a_system_turn(self):
        messages = [{"role": "user", "content": "hi"}]
        payload = {"messages": messages}
        self.assertTrue(
            proxy_mod.prepend_system_context(payload, messages, self._build, shape="anthropic"),
        )
        self.assertEqual(payload["system"], self.MARK)
        self.assertEqual([m["role"] for m in messages], ["user"])

    def test_the_injection_is_idempotent(self):
        messages = [{"role": "system", "content": self.MARK + "\nold"}]
        payload = {"messages": messages}
        self.assertTrue(proxy_mod.prepend_system_context(payload, messages, self._build))
        self.assertEqual(messages[0]["content"], self.MARK + "\nold")


class TestSessionAttribution(unittest.TestCase):
    def test_a_client_header_names_the_session(self):
        headers = {"x-claude-code-session-id": "sess-42"}
        self.assertEqual(
            proxy_mod._session_id_for_request(headers, {"messages": []}, "fp", "m"),
            "sess-42",
        )

    def test_the_anthropic_metadata_user_id_is_used_next(self):
        payload = {"metadata": {"user_id": "user-7"}, "messages": []}
        self.assertEqual(
            proxy_mod._session_id_for_request({}, payload, "fp", "m"), "user-7")

    def test_without_a_hint_consecutive_turns_share_one_id(self):
        first = {"messages": [{"role": "user", "content": "fix the build"}]}
        second = {"messages": [
            {"role": "user", "content": "fix the build"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "thanks"},
        ]}
        a = proxy_mod._session_id_for_request({}, first, "fp", "m")
        b = proxy_mod._session_id_for_request({}, second, "fp", "m")
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("proxy-"))

    def test_a_different_conversation_gets_a_different_id(self):
        one = {"messages": [{"role": "user", "content": "fix the build"}]}
        two = {"messages": [{"role": "user", "content": "write the docs"}]}
        self.assertNotEqual(
            proxy_mod._session_id_for_request({}, one, "fp", "m"),   
            proxy_mod._session_id_for_request({}, two, "fp", "m"),
        )

    def test_a_long_header_value_is_trimmed(self):
        headers = {"x-session-id": "s" * 200}
        self.assertEqual(
            len(proxy_mod._session_id_for_request(headers, {}, "fp", "m")), 64)


class TestRedactionCoverage(unittest.TestCase):
    # `sk-proj-` needs 40+ key characters to look like a live OpenAI key.
    SECRET = "sk-proj-" + "a1" * 22

    def test_a_secret_in_tool_arguments_is_scrubbed(self):
        payload = {"messages": [{
            "role": "assistant",
            "content": None,
            "tool_calls": [{"function": {
                "name": "run",
                "arguments": json.dumps({"cmd": f"export KEY={self.SECRET}"}),
            }}],
        }]}
        self.assertGreater(SecretRedactor.redact_payload_report(payload)[0], 0)
        self.assertNotIn(self.SECRET, json.dumps(payload))

    def test_a_secret_in_the_anthropic_system_field_is_scrubbed(self):
        payload = {"system": [{"type": "text", "text": f"use {self.SECRET}"}],
                   "messages": []}
        self.assertGreater(SecretRedactor.redact_payload_report(payload)[0], 0)
        self.assertNotIn(self.SECRET, json.dumps(payload))

    def test_a_secret_in_a_tool_description_is_scrubbed(self):
        payload = {"tools": [{"name": "t", "description": f"never print {self.SECRET}"}],
                   "messages": []}
        self.assertGreater(SecretRedactor.redact_payload_report(payload)[0], 0)
        self.assertNotIn(self.SECRET, json.dumps(payload))

    def test_a_content_list_of_plain_strings_is_scrubbed(self):
        messages = [{"role": "user", "content": ["first", f"key {self.SECRET}"]}]
        messages, count = SecretRedactor.redact_messages(messages)
        self.assertGreater(count, 0)
        self.assertNotIn(self.SECRET, messages[0]["content"][1])


if __name__ == "__main__":
    unittest.main()
