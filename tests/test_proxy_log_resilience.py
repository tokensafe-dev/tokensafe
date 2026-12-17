"""proxy.log durability and upstream resilience.

Evidence from proxy.log 2026-12-18:
- pipeline events were block-buffered to stdout, so the log's mtime went stale
  and `tokensafe proxy status` claimed "nothing reaches the proxy";
- 54 connection-level upstream failures (RemoteDisconnected, broken pipe,
  connection reset) were one-shot 502s although a retry would have answered;
- a timeout error was logged as `-> 502` while the client got 504;
- repeated scrub lines for the same session filled 28% of the file;
- an upstream 401 echoed the key hint `****robe` into the plain-text log.

These tests pin the log line format, the opt-in access summary, the retry
classification and the redaction of upstream error previews.
"""

import io
import json
import os
import re
import time
import unittest
import urllib.error
from unittest.mock import Mock, patch

from tokensafe import proxy as proxy_mod
from tokensafe.secret_redactor import SecretRedactor


_TS_RE = re.compile(r"^\[TokenSafe\] \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z ")


def _fake_handler():
    handler = proxy_mod.TokenSafeProxyHandler.__new__(proxy_mod.TokenSafeProxyHandler)
    handler.command = "POST"
    handler.path = "/v1/messages"
    handler.headers = {}
    handler._headers_sent = False
    handler.close_connection = False
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    handler.wfile = io.BytesIO()
    return handler


class TestProxyLogFormat(unittest.TestCase):
    def test_line_carries_utc_timestamp_and_context(self):
        line = proxy_mod.format_proxy_log(
            "POST /v1/messages -> 502: upstream died",
            {"session": "abcd1234", "model": "deepseek-chat", "provider": "openai",
             "upstream": "api.deepseek.com/v1/chat/completions"},
        )
        self.assertRegex(line, _TS_RE)
        self.assertIn("POST /v1/messages -> 502: upstream died", line)
        self.assertIn("session=abcd1234", line)
        self.assertIn("model=deepseek-chat", line)
        self.assertIn("provider=openai", line)
        self.assertIn("upstream=api.deepseek.com/v1/chat/completions", line)
        self.assertTrue(line.endswith("\n"))

    def test_line_without_context_has_no_separator(self):
        line = proxy_mod.format_proxy_log("Proxy stopped.")
        self.assertNotIn(" | ", line)

    def test_proxy_log_writes_and_flushes_stderr(self):
        buf = io.StringIO()
        with patch("sys.stderr", buf):
            proxy_mod.proxy_log("hello")
            self.assertIn("hello", buf.getvalue())

    def test_json_error_logs_status_and_context(self):
        handler = _fake_handler()
        handler._request_started = time.time()
        handler._log_ctx = {"session": "abcd1234", "model": "deepseek-chat"}
        buf = io.StringIO()
        with patch("sys.stderr", buf):
            handler._send_json_error(504, "Upstream proxy error (TimeoutError)")
        out = buf.getvalue()
        self.assertRegex(out, _TS_RE)
        self.assertIn("POST /v1/messages -> 504: Upstream proxy error (TimeoutError)", out)
        self.assertIn("session=abcd1234", out)

    def test_access_log_is_opt_in_and_once_per_request(self):
        handler = _fake_handler()
        handler._request_started = time.time() - 0.05
        handler._access_logged = False
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_ACCESS_LOG": ""}):
            buf = io.StringIO()
            with patch("sys.stderr", buf):
                handler._note_access(200)
            self.assertEqual(buf.getvalue(), "")
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_ACCESS_LOG": "1"}):
            buf = io.StringIO()
            with patch("sys.stderr", buf):
                handler._note_access(200)
                handler._note_access(200)
            lines = [l for l in buf.getvalue().splitlines() if l]
            self.assertEqual(len(lines), 1)
            self.assertRegex(lines[0], _TS_RE)
            self.assertRegex(lines[0], r"POST /v1/messages -> 200 \(\d+ ms\)")


class TestUpstreamErrorPreview(unittest.TestCase):
    def test_masked_key_tail_is_scrubbed(self):
        body = b'{"type":"error","error":{"type":"authentication_error","message":"Your api key: ****robe is invalid"}}'
        preview = proxy_mod._upstream_error_preview(body)
        self.assertIn("****[REDACTED]", preview)
        self.assertNotIn("robe", preview)

    def test_real_secret_stays_redacted(self):
        key = "sk-ant-api03-" + "B" * 90
        preview = proxy_mod._upstream_error_preview(('bad key ' + key).encode())
        self.assertNotIn(key, preview)
        self.assertNotIn("BBBB", preview)

    def test_plain_error_text_is_preserved(self):
        preview = proxy_mod._upstream_error_preview(b"model not found")
        self.assertEqual(preview, "model not found")


class TestSecretScrubReport(unittest.TestCase):
    def test_report_names_patterns_not_values(self):
        key = "sk-ant-api03-" + "C" * 90
        payload = {"messages": [{"role": "user", "content": f"key {key}"}]}
        count, types = SecretRedactor.redact_payload_report(payload)
        self.assertGreaterEqual(count, 1)
        self.assertTrue(types)
        joined = " ".join(types)
        self.assertNotIn("CCCC", joined)
        self.assertNotIn(key, json.dumps(payload))

    def test_scrub_log_emits_once_per_session_and_type_set(self):
        proxy_mod.reset_scrub_log_seen()
        self.addCleanup(proxy_mod.reset_scrub_log_seen)
        self.assertTrue(proxy_mod.scrub_log_should_emit("sess-a", ["anthropic_key"]))
        self.assertFalse(proxy_mod.scrub_log_should_emit("sess-a", ["anthropic_key"]))
        self.assertTrue(proxy_mod.scrub_log_should_emit("sess-a", ["anthropic_key", "bearer"]))
        self.assertTrue(proxy_mod.scrub_log_should_emit("sess-b", ["anthropic_key"]))
        proxy_mod.reset_scrub_log_seen()
        self.assertTrue(proxy_mod.scrub_log_should_emit("sess-a", ["anthropic_key"]))


class TestUpstreamRetryClassification(unittest.TestCase):
    def test_connection_failures_are_retryable(self):
        for exc in (
            ConnectionResetError("reset"),
            BrokenPipeError("pipe"),
            ConnectionAbortedError("aborted"),
            TimeoutError("timed out"),
            urllib.error.URLError(ConnectionRefusedError(61, "refused")),
        ):
            self.assertTrue(proxy_mod._is_retryable_upstream_error(exc), repr(exc))

    def test_http_status_and_certificate_errors_are_not_retryable(self):
        http_err = urllib.error.HTTPError("http://x", 401, "unauthorized", {}, io.BytesIO(b""))
        self.assertFalse(proxy_mod._is_retryable_upstream_error(http_err))
        import ssl
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("bad cert"))
        self.assertFalse(proxy_mod._is_retryable_upstream_error(cert_err))


class TestOpenUpstreamWithRetry(unittest.TestCase):
    def _req(self):
        import urllib.request
        return urllib.request.Request("http://127.0.0.1:9/v1/chat/completions", data=b"{}", headers={})

    def test_retries_once_on_connection_reset(self):
        sentinel = object()
        calls = []
        retries = []

        def fake_urlopen(req, timeout=None):
            calls.append(timeout)
            if len(calls) == 1:
                raise ConnectionResetError("reset by peer")
            return sentinel

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = proxy_mod._open_upstream_with_retry(
                self._req(), 5, retries=1, backoff=0,
                on_retry=lambda attempt, exc: retries.append((attempt, type(exc).__name__)),
            )
        self.assertIs(result, sentinel)
        self.assertEqual(len(calls), 2)
        self.assertEqual(retries, [(1, "ConnectionResetError")])

    def test_http_error_is_not_retried(self):
        err = urllib.error.HTTPError("http://x", 400, "bad", {}, io.BytesIO(b""))
        with patch("urllib.request.urlopen", side_effect=err) as mocked:
            with self.assertRaises(urllib.error.HTTPError):
                proxy_mod._open_upstream_with_retry(self._req(), 5, retries=2, backoff=0)
        self.assertEqual(mocked.call_count, 1)

    def test_slow_failure_is_not_retried(self):
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")) as mocked:
            with self.assertRaises(TimeoutError):
                proxy_mod._open_upstream_with_retry(
                    self._req(), 5, retries=1, backoff=0, max_elapsed=-1.0
                )
        self.assertEqual(mocked.call_count, 1)

    def test_retries_env_zero_disables_retry(self):
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_RETRIES": "0"}), \
             patch("urllib.request.urlopen", side_effect=ConnectionResetError("reset")) as mocked:
            with self.assertRaises(ConnectionResetError):
                proxy_mod._open_upstream_with_retry(self._req(), 5, backoff=0)
        self.assertEqual(mocked.call_count, 1)

    def test_retry_event_is_logged_with_context(self):
        handler = _fake_handler()
        handler._request_started = time.time()
        handler._log_ctx = {"session": "sess1234"}
        buf = io.StringIO()
        with patch("sys.stderr", buf):
            handler._upstream_retry_note(1, ConnectionResetError("reset by peer"))
        out = buf.getvalue()
        self.assertRegex(out, _TS_RE)
        self.assertIn("upstream attempt 1 failed (ConnectionResetError", out)
        self.assertIn("session=sess1234", out)


class TestMcpKeyboardInterruptExit(unittest.TestCase):
    def test_sigint_on_stdin_readline_exits_cleanly(self):
        from tokensafe.mcp import protocol

        class _InterruptedStdin:
            def readline(self):
                raise KeyboardInterrupt()

        buf = io.StringIO()
        with patch("sys.stdin", _InterruptedStdin()), patch("sys.stdout", buf):
            try:
                protocol.run_mcp_server()
            except KeyboardInterrupt:
                self.fail("run_mcp_server leaked KeyboardInterrupt")
        self.assertEqual(buf.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
