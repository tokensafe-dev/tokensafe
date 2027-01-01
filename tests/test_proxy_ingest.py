"""
Unit + integration tests for the Anthropic /v1/messages ingest path (v3.0.0):
Claude Code points ANTHROPIC_BASE_URL at the proxy and speaks Anthropic shape.
"""
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tokensafe.proxy import (
    _OpenAISSEToAnthropicTranslator,
    _translate_anthropic_payload_to_openai,
    _translate_openai_json_to_anthropic,
    _translate_openai_error_body_to_anthropic,
    _translate_openai_payload_to_anthropic,
)


class TestAnthropicPayloadTranslation(unittest.TestCase):
    def test_request_translation_roundtrip_shape(self):
        payload = {
            "model": "claude-opus-4-6",
            "max_tokens": 2048,
            "system": "You are helpful.",
            "stream": True,
            "tools": [{"name": "get_weather", "description": "Weather lookup",
                       "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}],
            "messages": [
                {"role": "user", "content": "Weather in Paris?"},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "Checking."},
                    {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Paris"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "22C sunny"},
                ]},
            ],
        }
        out = _translate_anthropic_payload_to_openai(payload)
        self.assertEqual(out["model"], "claude-opus-4-6")
        self.assertEqual(out["max_tokens"], 2048)
        self.assertTrue(out["stream"])
        self.assertEqual(out["messages"][0]["role"], "system")
        self.assertEqual(out["messages"][1]["content"], "Weather in Paris?")
        assistant = out["messages"][2]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["content"], "Checking.")
        self.assertEqual(assistant["tool_calls"][0]["id"], "toolu_1")
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "get_weather")
        self.assertEqual(json.loads(assistant["tool_calls"][0]["function"]["arguments"]), {"city": "Paris"})
        tool_result = out["messages"][3]
        self.assertEqual(tool_result["role"], "tool")
        self.assertEqual(tool_result["tool_call_id"], "toolu_1")
        self.assertEqual(tool_result["content"], "22C sunny")
        self.assertEqual(out["tools"][0]["function"]["name"], "get_weather")
        self.assertEqual(out["tools"][0]["function"]["parameters"]["properties"]["city"]["type"], "string")

    def test_response_translation_to_anthropic(self):
        openai_resp = {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "model": "gpt-4o-mini",
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "It is 22C.",
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "get_weather", "arguments": "{\"city\": \"Paris\"}"},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        }
        out = _translate_openai_json_to_anthropic(openai_resp)
        self.assertEqual(out["type"], "message")
        self.assertEqual(out["role"], "assistant")
        self.assertEqual(out["stop_reason"], "tool_use")
        self.assertEqual(out["usage"]["input_tokens"], 120)
        kinds = [b["type"] for b in out["content"]]
        self.assertEqual(kinds, ["text", "tool_use"])
        self.assertEqual(out["content"][1]["input"], {"city": "Paris"})

    def test_error_envelope_translation(self):
        out_bytes = _translate_openai_error_body_to_anthropic(
            b'{"error": {"message": "Overloaded", "type": "server_error"}}'
        )
        out = json.loads(out_bytes)
        self.assertEqual(out["type"], "error")
        self.assertEqual(out["error"]["message"], "Overloaded")
        # Anthropic envelope passes through untouched
        same = b'{"type": "error", "error": {"type": "api_error", "message": "boom"}}'
        self.assertEqual(_translate_openai_error_body_to_anthropic(same), same)


class TestOpenAISSEToAnthropic(unittest.TestCase):
    def test_stream_translation(self):
        t = _OpenAISSEToAnthropicTranslator("gpt-4o-mini")
        chunks = (
            b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"get_weather","arguments":""}}]}}]}\n\n'
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"city\\": \\"Par"}}]}}]}\n\n'
            b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'
            b"data: [DONE]\n\n"
        )
        out = t.feed(chunks).decode("utf-8")
        self.assertIn("event: message_start", out)
        self.assertIn("event: content_block_start", out)
        self.assertIn("event: content_block_stop", out)
        self.assertIn('"text_delta"', out)
        self.assertIn("input_json_delta", out)
        self.assertIn('"stop_reason": "tool_use"', out)
        self.assertEqual(out.count("event: message_delta"), 1)
        self.assertIn("event: message_stop", out)
        self.assertEqual(t.flush(), b"", "stream already closed by [DONE]")


class TestIngestEndpoint(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_ingest_")
        self.addCleanup(__import__("shutil").rmtree, self._tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self._tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_TELEMETRY_DISABLED", None)
        os.environ.pop("TOKENSAFE_TOOL_LEDGER", None)
        os.environ.pop("TOKENSAFE_UPSTREAM_MODEL", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_UPSTREAM_MODEL", None)
        from tokensafe import metrics as metrics_mod
        metrics_mod._INITIALIZED_METRICS_DBS.clear()

    def test_messages_endpoint_end_to_end(self):
        from tokensafe.proxy import TokenSafeProxyHandler
        captured = []
        anthropic_body = json.dumps({
            "model": "claude-opus-4-6",
            "max_tokens": 1024,
            "system": "Be terse.",
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "read_thing", "input": {"path": "/tmp/x"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "contents here"}]},
            ],
        }).encode("utf-8")

        class _FakeResp:
            status = 200

            def read(self):
                # Anthropic upstream answers in Anthropic shape -> client is
                # Anthropic too, so the body must pass through untranslated.
                return json.dumps({
                    "id": "msg_1", "type": "message", "role": "assistant",
                    "model": "claude-opus-4-6",
                    "content": [{"type": "text", "text": "Hi there"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }).encode("utf-8")

            def getheaders(self):
                return [("Content-Type", "application/json")]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=30.0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        handler = TokenSafeProxyHandler.__new__(TokenSafeProxyHandler)
        handler.path = "/v1/messages"
        handler.headers = {"Host": "127.0.0.1:8765", "Content-Length": str(len(anthropic_body)), "x-api-key": "sk-ant-test"}
        handler.rfile = io.BytesIO(anthropic_body)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        with patch.dict(os.environ, {"TOKENSAFE_UPSTREAM_URL": "https://api.anthropic.com/v1/messages"}), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            handler.do_POST()

        self.assertEqual(len(captured), 1)
        sent = captured[0]
        # Outbound is Anthropic shape for the Anthropic upstream (system top-level)
        self.assertIn("system", sent)
        self.assertEqual(sent["messages"][0]["content"], "hello")
        tool_use_blocks = [b for m in sent["messages"] for b in (m["content"] if isinstance(m["content"], list) else []) if isinstance(b, dict) and b.get("type") == "tool_use"]
        self.assertTrue(tool_use_blocks, "assistant tool_use preserved outbound")
        # Response passthrough written to the Anthropic client untouched in shape
        written = handler.wfile.getvalue().decode("utf-8")
        self.assertIn("Hi there", written)
        self.assertIn('"type": "message"', written)

    def test_zcode_composite_hook_context_not_rewritten_or_staged(self):
        from tokensafe.proxy import TokenSafeProxyHandler
        from tokensafe import injection_frame
        captured = []
        hook_text = (
            "<system-reminder>\nUserPromptSubmit hook additional context: \n#1\n"
            f"{injection_frame.OPEN}\n"
            "🔥 **TokenSafe Live Burn Guard:**\n"
            "• Declared tool schemas add ~24,791 tokens on every turn (MCP: `tokensafe` ~4,098) "
            "— 15,000-token floor decides this warning.\n"
            f"{injection_frame.CLOSE}\n</system-reminder>"
        )
        # Large <system-reminder> (e.g. AGENTS.md) that pushes total > threshold when combined,
        # while the real user prompt stays tiny — must NOT trigger ingress staging either.
        agents_filler = "<system-reminder>\n" + ("Keep code clean. " * 220) + "\n</system-reminder>"
        user_prompt = "дай тогда полный сырой лог текущей сессии, где видно все эти маркеры"
        anthropic_body = json.dumps({
            "model": "claude-opus-4-6",
            "max_tokens": 1024,
            "system": "You are ZCode.",
            "messages": [
                {"role": "user", "content": [
                    {"type": "text", "text": agents_filler},
                    {"type": "text", "text": hook_text},
                    {"type": "text", "text": user_prompt},
                ]},
            ],
        }).encode("utf-8")

        class _FakeResp:
            status = 200
            def read(self):
                return json.dumps({
                    "id": "msg_2", "type": "message", "role": "assistant",
                    "model": "claude-opus-4-6",
                    "content": [{"type": "text", "text": "OK"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 50, "output_tokens": 5},
                }).encode("utf-8")
            def getheaders(self):
                return [("Content-Type", "application/json")]
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(req, timeout=30.0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        handler = TokenSafeProxyHandler.__new__(TokenSafeProxyHandler)
        handler.path = "/v1/messages"
        handler.headers = {"Host": "127.0.0.1:8765", "Content-Length": str(len(anthropic_body)), "x-api-key": "sk-ant-test"}
        handler.rfile = io.BytesIO(anthropic_body)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        with patch.dict(os.environ, {"TOKENSAFE_UPSTREAM_URL": "https://api.anthropic.com/v1/messages",
                                     "TOKENSAFE_INGRESS_THRESHOLD": "1000"}), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            handler.do_POST()

        self.assertEqual(len(captured), 1)
        sent_content = captured[0]["messages"][0]["content"]
        sent_text = sent_content if isinstance(sent_content, str) else "\n".join(b.get("text", "") for b in sent_content)
        self.assertIn(hook_text, sent_text)
        self.assertIn(agents_filler, sent_text)
        self.assertNotIn("CREATE additional [jwt mcp]", sent_text)
        self.assertNotIn("[Ingress staged #", sent_text)

    def test_system_context_is_framed_deduped_against_hooks_and_audited(self):
        from tokensafe.proxy import TokenSafeProxyHandler
        from tokensafe import injection_frame

        def _make_handler(body_bytes):
            h = TokenSafeProxyHandler.__new__(TokenSafeProxyHandler)
            h.path = "/v1/messages"
            h.headers = {"Host": "127.0.0.1:8765", "Content-Length": str(len(body_bytes)), "x-api-key": "sk-ant-test"}
            h.rfile = io.BytesIO(body_bytes)
            h.wfile = io.BytesIO()
            h.send_response = MagicMock()
            h.send_header = MagicMock()
            h.end_headers = MagicMock()
            return h

        class _FakeResp:
            status = 200
            def read(self):
                return json.dumps({
                    "id": "msg_3", "type": "message", "role": "assistant",
                    "model": "claude-opus-4-6",
                    "content": [{"type": "text", "text": "OK"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 50, "output_tokens": 5},
                }).encode("utf-8")
            def getheaders(self): return [("Content-Type", "application/json")]
            def __enter__(self): return self
            def __exit__(self, *a): return False

        captured = []
        def fake_urlopen(req, timeout=30.0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        audit_path = os.path.join(self._tmp, "proxy_audit.jsonl")
        env = {
            "TOKENSAFE_UPSTREAM_URL": "https://api.anthropic.com/v1/messages",
            "TOKENSAFE_PROXY_AUDIT_PATH": audit_path,
            "TOKENSAFE_PROXY_AUDIT": "full",
        }
        banner = "[TokenSafe Architecture Map | Core Hubs: a.py]"
        brief = "[TokenSafe OUMV routing brief]\n- repo"
        guard = "[TokenSafe Anti-Stuck Guard: Prior Dead-Ends to Avoid]:\n• none"

        with patch.dict(os.environ, env), \
             patch("tokensafe.paths.get_active_workspace", return_value=self._tmp), \
             patch("tokensafe.proxy._workspace_banner", return_value=banner), \
             patch("tokensafe.proxy._workspace_brief_cached", return_value=brief), \
             patch("tokensafe.proxy._workspace_guard_cached", return_value=guard), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            # Case 1: hooks NOT present in messages -> proxy injects framed blocks into system + writes wire audit
            body1 = json.dumps({
                "model": "claude-opus-4-6", "max_tokens": 256, "system": "Base sys.",
                "messages": [{"role": "user", "content": "hello sk-ant-api03-" + "Z" * 90}],
            }).encode("utf-8")
            _make_handler(body1).do_POST()
            sys_sent = captured[-1]["system"]
            sys_str = sys_sent if isinstance(sys_sent, str) else "\n".join(b.get("text", "") for b in sys_sent)
            self.assertIn(injection_frame.OPEN, sys_str)
            self.assertIn(injection_frame.CLOSE, sys_str)
            self.assertIn(banner, sys_str)

            # Case 2: SessionStart hook ALREADY placed blocks in messages -> no duplicate in system
            hook_msg = (
                f"<system-reminder>\n{injection_frame.OPEN}\n{banner}\n{brief}\n{guard}\n"
                f"{injection_frame.CLOSE}\n</system-reminder>"
            )
            body2 = json.dumps({
                "model": "claude-opus-4-6", "max_tokens": 256, "system": "Base sys.",
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": hook_msg}, {"type": "text", "text": "hello"}]},
                ],
            }).encode("utf-8")
            _make_handler(body2).do_POST()
            sys_sent2 = captured[-1]["system"]
            sys_str2 = sys_sent2 if isinstance(sys_sent2, str) else "\n".join(b.get("text", "") for b in sys_sent2)
            self.assertNotIn("[TokenSafe Architecture Map", sys_str2)

        with open(audit_path, encoding="utf-8") as fh:
            audit_rows = [json.loads(line) for line in fh]
        self.assertEqual(len(audit_rows), 2)
        self.assertIn("[TokenSafe Architecture Map", audit_rows[0]["system"])
        self.assertNotIn("Z" * 20, audit_rows[0]["tail_user"])

    def test_the_audit_log_keeps_no_prompt_text_by_default(self):
        from tokensafe.proxy_pkg.redaction import _record_proxy_audit
        audit_path = os.path.join(self._tmp, "default_audit.jsonl")
        payload = {"system": "my private system", "messages": [{"role": "user", "content": "my private words"}]}
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_AUDIT_PATH": audit_path}):
            os.environ.pop("TOKENSAFE_PROXY_AUDIT", None)
            _record_proxy_audit("s", "m", "anthropic", "https://api.anthropic.com/v1/messages", payload, ["prompt"])
        with open(audit_path, encoding="utf-8") as fh:
            line = fh.read()
        self.assertNotIn("private", line)
        row = json.loads(line)
        self.assertTrue(row["system_sha256"] and row["tail_user_sha256"] and row["wire_body_bytes"])

class TestThinkingPreservation(unittest.TestCase):
    """z.ai 1214 round two: extended-thinking blocks dropped by the ingest made
    assistant tool_use history illegal for the strict z.ai mirror."""

    ANTHROPIC_PAYLOAD = {
        "model": "glm-5.3-flash",
        "max_tokens": 256,
        "messages": [
            {"role": "user", "content": "Read the file"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "need the file first", "signature": "sig-abc"},
                {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "/x.py"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "data"}]},
            ]},
            {"role": "user", "content": "Now reply OK"},
        ],
    }

    def test_thinking_blocks_survive_roundtrip(self):
        openai_form = _translate_anthropic_payload_to_openai(self.ANTHROPIC_PAYLOAD)
        assistant = next(m for m in openai_form["messages"] if m["role"] == "assistant")
        self.assertEqual(assistant["_tokensafe_thinking"][0]["signature"], "sig-abc")
        self.assertEqual(assistant["tool_calls"][0]["id"], "toolu_1")

        out = _translate_openai_payload_to_anthropic(openai_form)
        out_assistant = next(m for m in out["messages"] if m["role"] == "assistant")
        content = out_assistant["content"]
        self.assertEqual(content[0]["type"], "thinking", "thinking must come first")
        self.assertEqual(content[0]["signature"], "sig-abc")
        self.assertEqual([b["type"] for b in content[1:]], ["tool_use"])

    def test_tool_only_assistant_has_no_empty_text_block(self):
        # Old behavior injected {"type":"text","text":""} before every tool_use.
        openai_form = {"model": "m", "max_tokens": 10, "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "t1", "type": "function",
                 "function": {"name": "read_file", "arguments": "{\"path\": \"/x\"}"}},
            ]},
        ]}
        out = _translate_openai_payload_to_anthropic(openai_form)
        assistant = out["messages"][1]
        self.assertEqual(assistant["content"][0]["type"], "tool_use")
        for b in assistant["content"]:
            self.assertFalse(b.get("type") == "text" and not b.get("text"))

    def test_empty_turns_and_empty_text_blocks_dropped(self):
        openai_form = {"model": "m", "max_tokens": 10, "messages": [
            {"role": "user", "content": ""},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": [{"type": "text", "text": ""}, {"type": "text", "text": "real"}]},
            {"role": "user", "content": "ping"},
        ]}
        out = _translate_openai_payload_to_anthropic(openai_form)
        # empty user + empty assistant dropped; empty text block filtered; merge keeps one user message
        self.assertEqual(len(out["messages"]), 1)
        self.assertEqual(out["messages"][0]["role"], "user")
        self.assertEqual([b["text"] for b in out["messages"][0]["content"]], ["real", "ping"])

    def test_thinking_only_assistant_kept_nonempty(self):
        openai_form = {"model": "m", "max_tokens": 10, "messages": [
            {"role": "user", "content": "think"},
            {"role": "assistant", "content": None,
             "_tokensafe_thinking": [{"type": "thinking", "thinking": "hmm", "signature": "s"}]},
            {"role": "user", "content": "reply OK"},
        ]}
        out = _translate_openai_payload_to_anthropic(openai_form)
        assistant = out["messages"][1]
        self.assertEqual(assistant["content"][0]["type"], "thinking")

    def test_anthropic_user_image_block_preserved(self):
        payload = {
            "model": "claude-sonnet-4-5",
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "inspect"},
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}},
                    ],
                }
            ],
        }
        openai_form = _translate_anthropic_payload_to_openai(payload)
        user_msg = next(m for m in openai_form["messages"] if m["role"] == "user")
        self.assertIsInstance(user_msg["content"], list)
        self.assertEqual(user_msg["content"][1]["type"], "image_url")
        roundtrip = _translate_openai_payload_to_anthropic(openai_form)
        rt_user = roundtrip["messages"][0]["content"]
        self.assertEqual(rt_user[0], {"type": "text", "text": "inspect"})
        self.assertEqual(rt_user[1]["type"], "image")
        self.assertEqual(rt_user[1]["source"]["data"], "QUJD")


if __name__ == "__main__":
    unittest.main()
