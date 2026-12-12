"""Live HTTP path for the catalog fold: a real proxy handler in front of a stub upstream.

Unit tests prove `fold_catalog_results` rewrites a messages list. This file
proves the same thing through the thing that actually ships: a listening
`TokenSafeProxyHandler` that receives an OpenAI-shaped request, mutates it, and
forwards it upstream. The stub records exactly what left the proxy.

No provider call, no quota: the upstream is a local `ThreadingHTTPServer`.
"""

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tokensafe.stash import retrieve_block

SENTINEL = "SENTINEL-RAW-CATALOG-BYTES-42"


def _catalog(keys=60):
    lines = ["export const demo = {"]
    for i in range(keys):
        lines.append(f"  key{i}: 'Sentence {i} {SENTINEL} with enough words to matter.',")
    lines.append("}")
    return "\n".join(lines)


def _serve(handler):
    """Binds a server on an OS-assigned port and serves it in a daemon thread.

    Asking for a free port and then binding it in a second step races: between
    the two calls another process (a sibling test module in the parallel runner)
    can take the port, which is how this module failed on one Python version and
    not the others. Binding port 0 and reading the assigned port back cannot race.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


class _Upstream(BaseHTTPRequestHandler):
    captures = []
    streaming = False
    usage = {"prompt_tokens": 60_000, "completion_tokens": 5,
             "prompt_tokens_details": {"cached_tokens": 0}}

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        try:
            payload = json.loads(body)
        except Exception:
            payload = {"_unparsed": body[:200].decode("utf-8", "replace")}
        type(self).captures.append(payload)
        if type(self).streaming:
            data = (b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
                    b"data: [DONE]\n\n")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        response = {
            "id": "stub", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}],
            "usage": type(self).usage,
        }
        data = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class TestCatalogFoldOverHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tokensafe-proxy-live-")
        cls._old_env = {k: os.environ.get(k) for k in
                        ("TOKENSAFE_DATA_DIR", "TOKENSAFE_UPSTREAM_URL", "DEEPSEEK_API_KEY",
                         "TOKENSAFE_TOOL_LEDGER", "TOKENSAFE_CATALOG_FOLD")}
        os.environ["TOKENSAFE_DATA_DIR"] = cls.tmp
        os.environ.setdefault("DEEPSEEK_API_KEY", "stub-key")
        os.environ.pop("TOKENSAFE_TOOL_LEDGER", None)
        os.environ.pop("TOKENSAFE_CATALOG_FOLD", None)

        _Upstream.captures = []
        _Upstream.streaming = False
        cls.upstream, cls.upstream_port = _serve(_Upstream)

        os.environ["TOKENSAFE_UPSTREAM_URL"] = f"http://127.0.0.1:{cls.upstream_port}/v1"

        from tokensafe.proxy import TokenSafeProxyHandler
        cls.proxy, cls.proxy_port = _serve(TokenSafeProxyHandler)

        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cls.proxy_port}/health", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("proxy did not start")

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

    def _post(self, payload):
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy_port}/v1/chat/completions",
            data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.read()

    def _request(self, catalog_text, stream=False):
        return {
            "model": "deepseek-chat",
            "stream": stream,
            "messages": [
                {"role": "user", "content": "review the translations"},
                {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "read_file",
                                 "arguments": json.dumps({"path": "src/i18n/messages/ru/demo.ts"})},
                }]},
                {"role": "tool", "tool_call_id": "call_1", "content": catalog_text},
            ],
        }

    @staticmethod
    def _tool_text(payload):
        for message in payload.get("messages") or []:
            if isinstance(message, dict) and message.get("role") == "tool":
                content = message.get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
        return ""

    def test_catalog_is_folded_before_it_reaches_upstream(self):
        catalog_text = _catalog()
        _Upstream.streaming = False
        _Upstream.captures = []
        self._post(self._request(catalog_text))
        self.assertTrue(_Upstream.captures, "upstream received nothing")
        forwarded = self._tool_text(_Upstream.captures[-1])
        self.assertIn("[TokenSafe Catalog Digest:", forwarded)
        self.assertNotIn(SENTINEL, forwarded)
        self.assertEqual(retrieve_block(forwarded), catalog_text)

    def test_streaming_request_does_not_ask_an_unknown_server_for_usage(self):
        _Upstream.streaming = True
        _Upstream.captures = []
        try:
            self._post(self._request(_catalog(), stream=True))
        finally:
            _Upstream.streaming = False
        self.assertTrue(_Upstream.captures, "upstream received nothing")
        sent = _Upstream.captures[-1]
        self.assertTrue(sent.get("stream"))
        # `generic` means "an OpenAI-compatible server we know nothing about":
        # several reject the unknown `stream_options` field with a 400, and a
        # rejected request is worse than a missing usage chunk. Known providers
        # are still asked (see the unit test below).
        self.assertNotIn("stream_options", sent)

    def test_uncached_large_prompt_arms_the_cold_cache_fold(self):
        from tokensafe import proxy as proxy_module
        with proxy_module._CACHE_STATE_LOCK:
            proxy_module._COLD_CACHE_PENDING.clear()
        _Upstream.streaming = False
        _Upstream.usage = {"prompt_tokens": 60_000, "completion_tokens": 3,
                           "prompt_tokens_details": {"cached_tokens": 0}}
        _Upstream.captures = []
        self._post(self._request(_catalog()))
        # Arming happens while the proxy drains the upstream response, so the
        # client can return first. Polling instead of a bare assert: under coverage
        # instrumentation the gap widens and the immediate check failed on CI.
        deadline = time.monotonic() + 5.0
        armed = False
        while time.monotonic() < deadline:
            with proxy_module._CACHE_STATE_LOCK:
                if proxy_module._COLD_CACHE_PENDING:
                    armed = True
                    break
            time.sleep(0.02)
        self.assertTrue(armed, "a 60k prompt with 0 cached tokens must arm force_fold")

    def test_warm_prompt_does_not_arm_it(self):
        from tokensafe import proxy as proxy_module
        with proxy_module._CACHE_STATE_LOCK:
            proxy_module._COLD_CACHE_PENDING.clear()
        _Upstream.usage = {"prompt_tokens": 60_000, "completion_tokens": 3,
                           "prompt_tokens_details": {"cached_tokens": 55_000}}
        self._post(self._request(_catalog()))
        with proxy_module._CACHE_STATE_LOCK:
            armed = bool(proxy_module._COLD_CACHE_PENDING)
        self.assertFalse(armed)


if __name__ == "__main__":
    unittest.main()
