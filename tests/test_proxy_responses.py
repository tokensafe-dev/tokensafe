"""The Responses API surface (`POST /v1/responses`) that Codex requires.

Codex dropped `wire_api = "chat"`: it speaks only the Responses dialect, where
the request carries `instructions` + `input` items and the answer is `output`
items plus event-typed SSE. The proxy's optimization pipeline is chat-shaped, so
these tests pin both halves of the fold: the request going in and the answer
coming back out, through a real listening handler and a stub upstream.
"""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tokensafe import proxy as proxy_mod


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


class _Upstream(BaseHTTPRequestHandler):
    captures = []
    streaming = False

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        type(self).captures.append(payload)
        if type(self).streaming:
            data = (
                b'data: {"choices":[{"index":0,"delta":{"content":"hel"}}]}\n\n'
                b'data: {"choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":11,"completion_tokens":2}}\n\n'
                b"data: [DONE]\n\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        response = {
            "id": "chatcmpl-stub",
            "object": "chat.completion",
            "model": payload.get("model"),
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "hello"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 2,
                      "prompt_tokens_details": {"cached_tokens": 7}},
        }
        data = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class TestResponsesRequestTranslation(unittest.TestCase):
    def test_instructions_items_and_flat_tools_fold_into_chat(self):
        payload = {
            "model": "gpt-5",
            "instructions": "be brief",
            "input": [
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "list the files"}]},
                {"type": "function_call", "call_id": "call_1", "name": "shell",
                 "arguments": "{\"cmd\":\"ls\"}"},
                {"type": "function_call_output", "call_id": "call_1", "output": "a.py"},
            ],
            "tools": [{"type": "function", "name": "shell", "description": "run",
                       "parameters": {"type": "object", "properties": {}}}],
            "tool_choice": {"type": "function", "name": "shell"},
            "parallel_tool_calls": False,
            "max_output_tokens": 256,
            "stream": True,
        }
        out = proxy_mod._translate_responses_payload_to_openai(payload)
        self.assertEqual(out["messages"][0], {"role": "system", "content": "be brief"})
        self.assertEqual(out["messages"][1], {"role": "user", "content": "list the files"})
        self.assertEqual(out["messages"][2]["tool_calls"][0]["function"],
                         {"name": "shell", "arguments": "{\"cmd\":\"ls\"}"})
        self.assertEqual(out["messages"][3], {"role": "tool", "tool_call_id": "call_1", "content": "a.py"})
        # Flat Responses tool -> nested chat tool.
        self.assertEqual(out["tools"][0]["function"]["name"], "shell")
        self.assertEqual(out["tool_choice"], {"type": "function", "function": {"name": "shell"}})
        self.assertFalse(out["parallel_tool_calls"])
        self.assertEqual(out["max_tokens"], 256)
        self.assertTrue(out["stream"])

    def test_a_plain_string_input_is_one_user_message(self):
        out = proxy_mod._translate_responses_payload_to_openai({"model": "m", "input": "hi"})
        self.assertEqual(out["messages"], [{"role": "user", "content": "hi"}])

    def test_consecutive_function_calls_share_one_assistant_message(self):
        out = proxy_mod._translate_responses_payload_to_openai({"input": [
            {"type": "function_call", "call_id": "a", "name": "one", "arguments": "{}"},
            {"type": "function_call", "call_id": "b", "name": "two", "arguments": "{}"},
        ]})
        self.assertEqual(len(out["messages"]), 1)
        self.assertEqual([c["id"] for c in out["messages"][0]["tool_calls"]], ["a", "b"])

    def test_json_schema_text_format_maps_to_response_format(self):
        out = proxy_mod._translate_responses_payload_to_openai({
            "input": "x",
            "text": {"format": {"type": "json_schema", "name": "answer",
                                "schema": {"type": "object"}, "strict": True}},
        })
        self.assertEqual(out["response_format"]["json_schema"]["name"], "answer")
        self.assertTrue(out["response_format"]["json_schema"]["strict"])


class TestResponsesAnswerTranslation(unittest.TestCase):
    def test_text_and_tool_calls_become_output_items(self):
        completion = {
            "model": "gpt-5",
            "choices": [{"finish_reason": "tool_calls", "message": {
                "content": "running it",
                "tool_calls": [{"id": "call_9", "type": "function",
                                "function": {"name": "shell", "arguments": "{}"}}],
            }}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "prompt_tokens_details": {"cached_tokens": 4},
                      "completion_tokens_details": {"reasoning_tokens": 3}},
        }
        out = proxy_mod._translate_openai_completion_to_responses(completion)
        self.assertEqual(out["object"], "response")
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["output"][0]["content"][0]["text"], "running it")
        self.assertEqual(out["output"][1]["type"], "function_call")
        self.assertEqual(out["output"][1]["call_id"], "call_9")
        self.assertEqual(out["usage"], {
            "input_tokens": 10, "input_tokens_details": {"cached_tokens": 4},
            "output_tokens": 5, "output_tokens_details": {"reasoning_tokens": 3},
            "total_tokens": 15,
        })

    def test_a_length_finish_is_reported_as_incomplete(self):
        out = proxy_mod._translate_openai_completion_to_responses({
            "choices": [{"finish_reason": "length", "message": {"content": "cut"}}]})
        self.assertEqual(out["status"], "incomplete")
        self.assertEqual(out["incomplete_details"], {"reason": "max_output_tokens"})


class TestResponsesStreamTranslation(unittest.TestCase):
    @staticmethod
    def _events(raw):
        return [line[7:].decode() for line in raw.split(b"\n") if line.startswith(b"event: ")]

    def test_text_stream_emits_created_deltas_and_completed(self):
        translator = proxy_mod._OpenAISSEToResponsesTranslator("gpt-5")
        raw = translator.feed(
            b'data: {"choices":[{"delta":{"content":"he"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"llo"},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
            b"data: [DONE]\n\n"
        ) + translator.flush()
        names = self._events(raw)
        self.assertEqual(names[:2], ["response.created", "response.in_progress"])
        self.assertIn("response.output_text.delta", names)
        self.assertEqual(names[-1], "response.completed")
        completed = json.loads(raw.split(b"event: response.completed\ndata: ")[1].split(b"\n\n")[0])
        self.assertEqual(completed["response"]["output_text"], "hello")
        self.assertEqual(completed["response"]["usage"]["input_tokens"], 3)

    def test_a_tool_call_stream_emits_a_function_item(self):
        translator = proxy_mod._OpenAISSEToResponsesTranslator("gpt-5")
        raw = translator.feed(
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
            b'"function":{"name":"shell","arguments":"{\\"cmd\\":"}}]}}]}\n\n'
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            b'"function":{"arguments":"\\"ls\\"}"}}]},"finish_reason":"tool_calls"}]}\n\n'
        ) + translator.flush()
        names = self._events(raw)
        self.assertIn("response.output_item.added", names)
        self.assertIn("response.function_call_arguments.delta", names)
        self.assertIn("response.function_call_arguments.done", names)
        completed = json.loads(raw.split(b"event: response.completed\ndata: ")[1].split(b"\n\n")[0])
        item = completed["response"]["output"][0]
        self.assertEqual(item["type"], "function_call")
        self.assertEqual(item["name"], "shell")
        self.assertEqual(item["arguments"], '{"cmd":"ls"}')

    def test_an_anthropic_upstream_chains_into_responses_events(self):
        chain = proxy_mod._ChainedSSETranslator(
            proxy_mod._AnthropicSSETranslator("claude"),
            proxy_mod._OpenAISSEToResponsesTranslator("claude"),
        )
        anthropic_stream = (
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","usage":{"input_tokens":4}}}\n\n'
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n'
            b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )
        raw = chain.feed(anthropic_stream) + chain.flush()
        self.assertIn("response.completed", self._events(raw))
        completed = json.loads(raw.split(b"event: response.completed\ndata: ")[1].split(b"\n\n")[0])
        self.assertEqual(completed["response"]["output_text"], "ok")


class TestEndpointFor(unittest.TestCase):
    def test_a_base_gets_the_endpoint_and_an_endpoint_is_untouched(self):
        self.assertEqual(proxy_mod._endpoint_for("https://api.deepseek.com/v1", "openai"),
                         "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(proxy_mod._endpoint_for("https://api.deepseek.com", "openai"),
                         "https://api.deepseek.com/chat/completions")
        self.assertEqual(proxy_mod._endpoint_for("https://api.deepseek.com/chat/completions", "openai"),
                         "https://api.deepseek.com/chat/completions")

    def test_anthropic_bases_get_the_messages_path(self):
        self.assertEqual(proxy_mod._endpoint_for("https://api.z.ai/api/anthropic", "anthropic"),
                         "https://api.z.ai/api/anthropic/v1/messages")
        self.assertEqual(proxy_mod._endpoint_for("https://api.anthropic.com/v1/messages", "anthropic"),
                         "https://api.anthropic.com/v1/messages")

    def test_an_unknown_gateway_path_is_left_alone(self):
        self.assertEqual(proxy_mod._endpoint_for("https://gw.example.com/openai-proxy", "openai"),
                         "https://gw.example.com/openai-proxy")
        self.assertEqual(proxy_mod._endpoint_for("https://generativelanguage.googleapis.com", "openai"),
                         "https://generativelanguage.googleapis.com")


class TestResponsesOverHttp(unittest.TestCase):
    """The real handler in front of a stub upstream: body in, Responses out."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tokensafe-responses-")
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
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy_port}/v1/responses",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer stub"},
            method="POST")
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.read()

    def test_a_codex_request_comes_back_as_a_responses_object(self):
        _Upstream.captures = []
        _Upstream.streaming = False
        raw = self._post({"model": "gpt-5", "instructions": "be brief", "input": "hello"})
        body = json.loads(raw)
        self.assertEqual(body["object"], "response")
        self.assertEqual(body["output"][0]["content"][0]["text"], "hello")
        # What left the proxy was a chat-completions request to the upstream.
        self.assertEqual(_Upstream.captures[0]["messages"][0],
                         {"role": "system", "content": "be brief"})
        self.assertEqual(_Upstream.captures[0]["messages"][1],
                         {"role": "user", "content": "hello"})

    def test_a_streaming_request_returns_responses_events(self):
        _Upstream.captures = []
        _Upstream.streaming = True
        raw = self._post({"model": "gpt-5", "input": "hello", "stream": True})
        names = [line[7:].decode() for line in raw.split(b"\n") if line.startswith(b"event: ")]
        self.assertIn("response.created", names)
        self.assertIn("response.output_text.delta", names)
        self.assertIn("response.completed", names)

    def test_a_malformed_body_gets_the_responses_error_envelope(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy_port}/v1/responses",
            data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        body = json.loads(ctx.exception.read())
        self.assertIn("message", body["error"])
        self.assertIn("input", body["error"]["message"])


if __name__ == "__main__":
    unittest.main()
