"""The proxy over real sockets: what reaches the upstream and what reaches the client."""
import copy
import gzip
import http.client
import http.server
import json
import os
import random
import re
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from tokensafe import proxy as proxy_mod
from tokensafe.proxy_pkg import fold_replay, governor as proxy_governor, providers


def _sse(*events):
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


MESSAGE_START = {"type": "message_start", "message": {
    "id": "m1", "type": "message", "role": "assistant", "model": "x", "content": [],
    "usage": {"input_tokens": 9, "output_tokens": 1}}}
TEXT = [
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hé "}},
]
END = [
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 321}},
    {"type": "message_stop"},
]


class _Upstream(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []
    reply = None  # callable(handler, body) or None for a plain JSON answer

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append(body)
        reply = type(self).reply
        if reply is not None:
            reply(self, body)
            return
        if "messages" in self.path:
            data = {"id": "m", "type": "message", "role": "assistant", "model": body["model"],
                    "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 50, "cache_read_input_tokens": 50, "output_tokens": 5}}
        else:
            data = {"id": "c", "object": "chat.completion", "model": body["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 50}}}
        self.send(200, json.dumps(data).encode())

    def send(self, status, data, **headers):
        self.send_response(status)
        for key, value in {"Content-Type": "application/json", "Content-Length": str(len(data)), **headers}.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def cut(self, data, content_type="text/event-stream", promised=None):
        """Sends `data` and drops the connection."""
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if promised:
            self.send_header("Content-Length", str(promised))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()
        self.close_connection = True


class ExchangeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": tmp.name, "TOKENSAFE_TELEMETRY_DISABLED": "1", "TOKENSAFE_LOCAL_SLM": "0",
        })
        env.start()
        self.addCleanup(env.stop)
        quota = patch("tokensafe.license_manager.LicenseManager.check_quota", return_value={"is_quota_exceeded": False})
        self.quota = quota.start()
        self.addCleanup(quota.stop)
        self.tracker = MagicMock()
        tracker = patch.object(proxy_mod, "_shared_metrics_tracker", return_value=self.tracker)
        tracker.start()
        self.addCleanup(tracker.stop)
        self.logs = []
        log = patch.object(proxy_mod.TokenSafeProxyHandler, "_log",
                           lambda _self, text, *a, **k: self.logs.append(str(text)))
        log.start()
        self.addCleanup(log.stop)
        for state in (proxy_governor._SESSION_CACHE_WARM, proxy_governor._COLD_CACHE_PENDING,
                      proxy_governor._FROZEN_FROM, proxy_governor._SESSION_LAST_TS, proxy_governor._SESSION_TTL_1H,
                      proxy_governor._THINKING_DROPPED):
            state.clear()
        fold_replay.reset_fold_replay()
        self.addCleanup(fold_replay.reset_fold_replay)
        self.upstream = type("Upstream", (_Upstream,), {"seen": [], "reply": None})
        self.upstream_port = self._serve(self.upstream)
        self.port = self._serve(proxy_mod.TokenSafeProxyHandler)

    def _serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def route(self, dialect="anthropic"):
        path = "/anthropic" if dialect == "anthropic" else "/v1/chat/completions"
        return patch.dict(os.environ, {"TOKENSAFE_UPSTREAM_URL": f"http://127.0.0.1:{self.upstream_port}{path}"})

    def post(self, path, body, dialect="anthropic", headers=None, session="s", raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(conn.close)
        self.posted_at = time.time()
        with self.route(dialect):
            conn.request("POST", path, raw if raw is not None else json.dumps(body).encode(), {
                "Content-Type": "application/json", "x-api-key": "k", "Authorization": "Bearer k",
                "x-session-id": session, **(headers or {})})
            reply = conn.getresponse()
            data = reply.read()
        return reply.status, data, {k.lower(): v for k, v in reply.getheaders()}

    def booked(self, kind=None):
        return [c.kwargs for c in self.tracker.record_event.call_args_list
                if kind is None or c.kwargs.get("event_type") == kind]


def ask(text="hi", **extra):
    return {"model": "claude-opus-4-6", "max_tokens": 50, "messages": [{"role": "user", "content": text}], **extra}


class TransportTest(ExchangeCase):
    def stream(self, data, **kw):
        self.upstream.reply = lambda h, b: h.cut(data)
        return self.post("/v1/messages", ask(stream=True, **kw))

    def test_stream_bytes_reach_the_client_unchanged(self):
        data = _sse(MESSAGE_START, *TEXT, *END)
        self.assertEqual(self.stream(data)[:2], (200, data))

    def test_a_broken_stream_ends_in_an_error_not_in_a_finished_answer(self):
        data = _sse(MESSAGE_START, *TEXT)
        status, got, _ = self.stream(data)
        self.assertEqual(status, 200)
        self.assertTrue(got.startswith(data))
        self.assertIn(b"event: error", got)
        self.assertNotIn(b"end_turn", got)
        self.assertEqual(len(self.upstream.seen), 1, "a request with an answer under way is never sent again")

    def test_a_broken_openai_stream_says_so(self):
        chunk = b'data: {"id":"c","choices":[{"index":0,"delta":{"content":"par"}}]}\n\n'
        self.upstream.reply = lambda h, b: h.cut(chunk)
        for path, body, error in (
            ("/v1/messages", ask(stream=True), b"event: error"),
            ("/v1/responses", {"model": "gpt-5", "input": "hi", "stream": True}, b"response.failed"),
        ):
            _, got, _ = self.post(path, body, dialect="openai")
            self.assertIn(b"par", got, path)
            self.assertIn(error, got, path)
            self.assertNotIn(b"response.completed", got, path)
            self.assertNotIn(b"message_stop", got, path)

    def test_the_final_output_token_count_is_booked(self):
        self.stream(_sse(MESSAGE_START, *TEXT, *END))
        seen = json.dumps([str(c) for c in self.tracker.mock_calls])
        with patch.object(proxy_mod, "_record_cache_obs") as note:
            self.stream(_sse(MESSAGE_START, *TEXT, *END))
        self.assertEqual(note.call_args.kwargs["output_tokens"], 321, seen[:200])

    def test_an_upstream_that_hangs_up_is_a_502_not_a_client_disconnect(self):
        def hang_up(handler, _body):
            handler.close_connection = True
            handler.connection.shutdown(socket.SHUT_RDWR)
        self.upstream.reply = hang_up
        with patch("tokensafe.proxy_pkg.providers.time.sleep"):
            status, data, _ = self.post("/v1/messages", ask())
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(data)["type"], "error")
        self.assertFalse([l for l in self.logs if "client disconnected" in l.lower()])

    def test_a_reply_cut_in_the_middle_is_a_502(self):
        self.upstream.reply = lambda h, b: h.cut(b'{"id": "m", "con', "application/json", promised=500)
        status, data, _ = self.post("/v1/messages", ask())
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(data)["type"], "error")
        self.assertEqual(len(self.upstream.seen), 1)
        self.assertEqual(self.booked("TOOL_LEDGER"), [])

    def test_a_client_that_leaves_is_not_an_upstream_failure(self):
        started, left = threading.Event(), threading.Event()

        def slow(handler, _body):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            handler.wfile.write(_sse(MESSAGE_START))
            handler.wfile.flush()
            started.set()
            left.wait(5)
            try:
                for _ in range(200):
                    handler.wfile.write(_sse(TEXT[1]) * 50)
            except OSError:
                pass
            handler.close_connection = True
        self.upstream.reply = slow
        body = json.dumps(ask(stream=True)).encode()
        with self.route():
            sock = socket.create_connection(("127.0.0.1", self.port))
            self.addCleanup(sock.close)
            sock.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\nx-api-key: k\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            self.assertTrue(started.wait(5))
            sock.recv(64)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\0\0\0\0\0\0\0")
            sock.close()
            left.set()
            for _ in range(100):
                if any("client" in l.lower() for l in self.logs):
                    break
                time.sleep(0.05)
        self.assertTrue([l for l in self.logs if "client disconnected" in l.lower()], self.logs)
        self.assertFalse([l for l in self.logs if "502" in l], self.logs)

    def test_limits_reach_the_client(self):
        self.upstream.reply = lambda h, b: h.send(
            400, b'{"type":"error","error":{"type":"invalid_request_error","message":"no"}}',
            retry_after="17", request_id="req_1", anthropic_ratelimit_requests_remaining="3")
        status, data, headers = self.post("/v1/messages", ask())
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data)["error"]["message"], "no")
        self.assertEqual(headers["retry-after"], "17")
        self.assertEqual(headers["request-id"], "req_1")
        self.assertEqual(headers["anthropic-ratelimit-requests-remaining"], "3")

    def test_gzip_answer_is_readable(self):
        answer = {"id": "m", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "ok"}],
                  "usage": {"input_tokens": 1, "output_tokens": 1}}
        self.upstream.reply = lambda h, b: h.send(
            200, gzip.compress(json.dumps(answer).encode()), Content_Encoding="gzip")
        status, data, headers = self.post("/v1/messages", ask())
        self.assertEqual((status, json.loads(data)["content"][0]["text"]), (200, "ok"))
        self.assertNotIn("content-encoding", headers)

    def test_gzip_and_chunked_requests_are_read(self):
        body = json.dumps(ask("wörds " * 2000)).encode()
        status, _, _ = self.post("/v1/messages", None, raw=gzip.compress(body), headers={"Content-Encoding": "gzip"})
        self.assertEqual(status, 200)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(conn.close)
        with self.route():
            conn.request("POST", "/v1/messages", iter([body[:7], body[7:900], body[900:]]),
                         {"x-api-key": "k", "Transfer-Encoding": "chunked"}, encode_chunked=True)
            self.assertEqual(conn.getresponse().status, 200)
        for seen in self.upstream.seen:
            self.assertIn("wörds " * 2000, json.dumps(seen, ensure_ascii=False))
        self.assertEqual(self.post("/v1/messages", None, raw=body, headers={"Content-Encoding": "br"})[0], 400)

    def test_bad_requests_get_an_answer_and_cost_nothing(self):
        for raw in (b"", b"{", b"[]", b'{"messages": "x"}', b'{"messages": [1]}', b'{"model": null}'):
            status, data, _ = self.post("/v1/messages", None, raw=raw)
            self.assertEqual(status, 400, raw)
            json.loads(data)
        broken_tool = {"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "tool_calls": [{"id": "c", "function": "x"}]}]}
        self.assertEqual(self.post("/v1/chat/completions", broken_tool)[0], 400)
        self.assertEqual(self.post("/v1/messages/batches", {"requests": []})[0], 404)
        self.assertEqual(self.upstream.seen, [])


def conversation(rng, turns):
    """An Anthropic tool loop; every prefix that ends in a user message is a request."""
    messages, n = [], 0
    for turn in range(turns):
        messages.append({"role": "user", "content": [
            {"type": "text", "text": f"USERWORDS-{turn} keep {rng.random():.6f} exactly " + "detail " * rng.randrange(50)}]})
        for _ in range(rng.randrange(1, 4)):
            n += 1
            ids = [f"toolu_{n}_{j}" for j in range(rng.randrange(1, 3))]
            content = []
            if rng.random() < 0.4:
                content.append({"type": "thinking", "thinking": "think " * rng.randrange(20, 600), "signature": f"sig{n}"})
            if rng.random() < 0.8:
                content.append({"type": "text", "text": f"step {n}"})
            content += [{"type": "tool_use", "id": i, "name": rng.choice(["Read", "Bash", "Grep"]),
                         "input": {"file_path": f"/x/f{rng.randrange(5)}.py"}} for i in ids]
            messages.append({"role": "assistant", "content": content})
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": i, "content": "\n".join(
                    f"{q}: RESULT-{i} {rng.randrange(10 ** 6)}" for q in range(rng.randrange(3, 260)))} for i in ids]})
        messages.append({"role": "assistant", "content": [{"type": "text", "text": f"done {turn}"}]})
    return messages


def plain(value):
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if k != "cache_control"}
    return [plain(v) for v in value] if isinstance(value, list) else value


def blocks(body):
    """The cached prefix order: tools, system, then the content blocks."""
    out = [json.dumps(plain(body.get("tools")), sort_keys=True), json.dumps(plain(body.get("system")), sort_keys=True)]
    for message in body["messages"]:
        content = message.get("content")
        content = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
        out += [message["role"] + json.dumps(plain(b), sort_keys=True) for b in content]
        out += [json.dumps(c, sort_keys=True) for c in message.get("tool_calls") or []]
        out.append(str(message.get("tool_call_id") or ""))
    return [b for b in out if b]


def to_openai(messages):
    out = []
    for message in copy.deepcopy(messages):
        if message["role"] == "assistant":
            text = "".join(b["text"] for b in message["content"] if b["type"] == "text")
            calls = [{"id": b["id"], "type": "function",
                      "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                     for b in message["content"] if b["type"] == "tool_use"]
            out.append({"role": "assistant", "content": text or None, **({"tool_calls": calls} if calls else {})})
            continue
        for block in message["content"]:
            if block["type"] == "tool_result":
                out.append({"role": "tool", "tool_call_id": block["tool_use_id"], "content": block["content"]})
            else:
                out.append({"role": "user", "content": block["text"]})
    return out


def to_responses(messages):
    out = []
    for message in to_openai(messages):
        if message["role"] == "tool":
            out.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": message["content"]})
            continue
        if message.get("content"):
            kind = "output_text" if message["role"] == "assistant" else "input_text"
            out.append({"type": "message", "role": message["role"], "content": [{"type": kind, "text": message["content"]}]})
        for call in message.get("tool_calls") or []:
            out.append({"type": "function_call", "call_id": call["id"], **call["function"]})
    return out


class InvariantTest(ExchangeCase):
    TOOLS = ("Write", "Read", "Bash", "Grep")

    def settle(self):
        """The proxy notes the cache state just after the client has its answer."""
        deadline = time.time() + 10
        while max(list(proxy_governor._SESSION_LAST_TS.values()), default=0) < self.posted_at and time.time() < deadline:
            time.sleep(0.002)

    def age(self):
        """A pause longer than any prompt cache lives."""
        with proxy_governor._CACHE_STATE_LOCK:
            for key in proxy_governor._SESSION_LAST_TS:
                proxy_governor._SESSION_LAST_TS[key] -= 100_000

    def request(self, shape, messages, **extra):
        if shape == "anthropic":
            return "/v1/messages", {
                "model": "claude-opus-4-6", "max_tokens": 900, "system": "You are an agent. " * 20, "messages": messages,
                "tools": [{"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}} for n in self.TOOLS],
                **extra}
        tools = [{"type": "function", "name": n, "description": n, "parameters": {"type": "object", "properties": {}}} for n in self.TOOLS]
        if shape == "responses":
            return "/v1/responses", {"model": "gpt-5", "instructions": "You are an agent. " * 20,
                                     "input": to_responses(messages), "tools": tools, **extra}
        return "/v1/chat/completions", {
            "model": "gpt-5", "messages": [{"role": "system", "content": "You are an agent. " * 20}, *to_openai(messages)],
            "tools": [{"type": "function", "function": {k: v for k, v in t.items() if k != "type"}} for t in tools], **extra}

    def assert_tools_paired(self, body):
        waiting, calls, results = [], [], []
        for message in body["messages"]:
            content = message.get("content") if isinstance(message.get("content"), list) else []
            got = [b["tool_use_id"] for b in content if b.get("type") == "tool_result"]
            got += [message["tool_call_id"]] if message["role"] == "tool" else []
            self.assertEqual(waiting[:len(got)], got)
            waiting = waiting[len(got):]
            results += got
            if message["role"] != "tool":
                self.assertEqual(waiting, [], "every call is answered before the next message")
            new = [b["id"] for b in content if b.get("type") == "tool_use"]
            new += [c["id"] for c in message.get("tool_calls") or []]
            calls += new
            waiting = waiting + new
        self.assertEqual(calls, results)

    def restored(self, text):
        """Every stored original the text points to."""
        from tokensafe.stash import retrieve_block
        out = []
        for short in set(re.findall(r'hash=\\*"([0-9a-f]{8,16})', text)) | set(re.findall(r"sha=([0-9a-f]{8,16})", text)):
            value = retrieve_block(short)
            self.assertTrue(value, f"{short} cannot be restored")
            out.append(str(value))
        return out

    def run_conversation(self, shape, seed, limit=None, idle=()):
        dialect = "anthropic" if shape == "anthropic" else "openai"
        messages = conversation(random.Random(seed), 7)
        ends = [i + 1 for i, m in enumerate(messages) if m["role"] == "user"]
        previous, breaks, last = None, 0, None
        patches = [patch("tokensafe.governor.ContextGovernor.resolve_epoch_limit", return_value=limit)] if limit else []
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for step, end in enumerate(ends):
            if step in idle:
                self.age()
            path, body = self.request(shape, messages[:end])
            status, data, _ = self.post(path, body, dialect=dialect, session=f"{shape}{seed}")
            self.assertEqual(status, 200, data)
            self.settle()
            last = self.upstream.seen[-1]
            self.assert_tools_paired(last)
            sent = json.dumps(last, ensure_ascii=False)
            for turn in range(7):
                if f"USERWORDS-{turn} " not in json.dumps(messages[:end]):
                    continue
                words = next(b["text"] for m in messages for b in m["content"]
                             if b.get("text", "").startswith(f"USERWORDS-{turn} "))
                self.assertIn(words.strip(), sent, f"turn {turn} at step {step}")
            now = blocks(last)
            if previous is not None and now[:len(previous)] != previous and step not in idle:
                breaks += 1
            previous = now
        return messages, last, breaks, len(ends)

    def test_prefix_pairs_and_words_hold_in_every_shape(self):
        for shape in ("anthropic", "openai", "responses"):
            for seed in (1, 2, 3):
                with self.subTest(shape=shape, seed=seed):
                    _, _, breaks, _ = self.run_conversation(shape, seed)
                    self.assertEqual(breaks, 0)

    def test_a_fold_stays_once_it_was_sent(self):
        for shape in ("anthropic", "openai", "responses"):
            with self.subTest(shape=shape):
                messages, last, breaks, _ = self.run_conversation(shape, 4, idle=(8,))
                self.assertEqual(breaks, 0)
                sent = json.dumps(last, ensure_ascii=False)
                self.assertIn("[TokenSafe Ledger:", sent)
                stored = "\n".join(self.restored(sent))
                for message in messages:
                    for block in message["content"]:
                        if block["type"] == "tool_result" and f"RESULT-{block['tool_use_id']} " in json.dumps(messages[:-1]):
                            line = block["content"].split("\n")[-1]
                            if json.dumps(block["content"])[1:-1] not in sent and message is not messages[-2]:
                                self.assertTrue(line in sent or line in stored, block["tool_use_id"])

    def test_an_epoch_breaks_the_prefix_once_per_rollover(self):
        messages, last, breaks, steps = self.run_conversation("anthropic", 5, limit=9000)
        self.assertIn("Epoch Ledger", json.dumps(last))
        self.assertLess(breaks, steps / 3)
        self.assertTrue(self.restored(json.dumps(last, ensure_ascii=False)))

    def bound_upstream(self, refusals=None):
        """An upstream that checks thinking the way Claude does from Opus 5.5 on."""
        minted = {}

        def prefix(body, index):
            plain_body = plain({"s": body.get("system"), "t": body.get("tools"), "m": [
                {**m, "content": [b for b in m["content"] if b.get("type") != "thinking"] if isinstance(m["content"], list)
                 else [{"type": "text", "text": m["content"]}]} for m in body["messages"][:index]]})
            return json.dumps(plain_body, sort_keys=True)

        def reply(handler, body):
            for index, message in enumerate(body["messages"]):
                for block in message["content"] if isinstance(message["content"], list) else []:
                    if block.get("type") == "thinking" and minted.setdefault(block["signature"], prefix(body, index)) != prefix(body, index):
                        if refusals is not None:
                            refusals.append(block["signature"])
                        handler.send(400, json.dumps({"type": "error", "error": {
                            "type": "invalid_request_error",
                            "message": "messages.1.content.0: Invalid `signature` in `thinking` block. "
                                       "The block is bound to a different conversation. Remove the block."}}).encode())
                        return
            handler.send(200, json.dumps({
                "id": "m", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 5, "cache_read_input_tokens": 50, "output_tokens": 5}}).encode())
        self.upstream.reply = reply
        return minted

    def run_bound(self, limit=None, idle=(), model="claude-opus-5-6"):
        messages = conversation(random.Random(2), 7)
        statuses = []
        with patch("tokensafe.governor.ContextGovernor.resolve_epoch_limit", return_value=limit or 10 ** 6):
            for step, end in enumerate(i + 1 for i, m in enumerate(messages) if m["role"] == "user"):
                if step in idle:
                    self.age()
                _, body = self.request("anthropic", messages[:end], model=model)
                statuses.append(self.post("/v1/messages", body)[0])
                self.assert_tools_paired(self.upstream.seen[-1])
        return statuses

    def test_folding_never_invalidates_bound_thinking(self):
        for limit, idle in ((None, ()), (None, (6, 11)), (9000, ()), (26_000, (14,))):
            with self.subTest(limit=limit, idle=idle):
                for state in (proxy_governor._SESSION_LAST_TS, proxy_governor._FROZEN_FROM):
                    state.clear()
                from tokensafe.governor import ContextGovernor
                ContextGovernor._EPOCHS.clear()
                fold_replay.reset_fold_replay()
                refusals = []
                self.bound_upstream(refusals)
                self.assertEqual(set(self.run_bound(limit, idle)), {200})
                self.assertEqual(refusals, [])
                sent = [json.dumps(body) for body in self.upstream.seen]
                self.assertEqual("Epoch Ledger" in sent[-1], limit is not None)
                self.assertTrue([s for s in sent if '"thinking"' in s and ("Epoch Ledger" in s or limit is None)],
                                "thinking written after the rollover is kept")
                self.upstream.seen.clear()

    def test_a_refused_thinking_block_is_left_out_once(self):
        minted = self.bound_upstream()
        messages = conversation(random.Random(2), 7)
        ends = [i + 1 for i, m in enumerate(messages) if m["role"] == "user"]
        self.post("/v1/messages", self.request("anthropic", messages[:ends[-4]], model="claude-opus-5-6")[1])
        for key in minted:
            minted[key] = "another conversation"
        count = len(self.upstream.seen)
        for end in ends[-3:]:
            status, _, _ = self.post("/v1/messages", self.request("anthropic", messages[:end], model="claude-opus-5-6")[1])
            self.assertEqual(status, 200)
        self.assertEqual(len(self.upstream.seen), count + 4, "one refusal, then it is known")

    def test_savings_are_booked_once_and_only_for_an_accepted_request(self):
        messages = conversation(random.Random(4), 7)
        _, body = self.request("anthropic", messages[:-1])
        for session in ("s", "other"):
            self.post("/v1/messages", body, session=session)
        self.age()
        self.tracker.reset_mock()
        self.upstream.reply = lambda h, b: h.send(400, b'{"type":"error","error":{"type":"x","message":"no"}}')
        self.post("/v1/messages", body)
        self.assertIn("[TokenSafe Ledger:", json.dumps(self.upstream.seen[-1]))
        self.assertEqual([e for e in self.booked() if e.get("original_tokens")], [])
        self.upstream.reply = None
        self.post("/v1/messages", body, session="other")
        self.assertEqual(len(self.booked("TOOL_LEDGER")), 1)
        self.post("/v1/messages", body, session="other")
        self.assertEqual(len(self.booked("TOOL_LEDGER")), 1)

    def test_a_failing_stage_sends_the_request_as_it_was(self):
        messages = conversation(random.Random(4), 4)[:-1]
        _, body = self.request("anthropic", messages)
        boom = RuntimeError("stage failed")
        for target in (
            "tokensafe.burn_monitor.plan_epoch_rollover", "tokensafe.proxy_pkg.fold_replay.replay_folds",
            "tokensafe.proxy_pkg.fold_replay.remember_folds", "tokensafe.governor.ContextGovernor.govern_messages",
            "tokensafe.cache_normalizer.PromptCacheNormalizer.normalize_messages",
            "tokensafe.proxy_pkg.ingress_compactor.compact_ingress_tool_results",
            "tokensafe.proxy_pkg.image_shrink.shrink_request_images", "tokensafe.quota_autopilot.evaluate_autopilot",
            "tokensafe.proxy_pkg.loop_breaker.detect_and_nudge_loop",
            "tokensafe.proxy_pkg.tool_compressor.compress_wire_tools",
            "tokensafe.license_manager.LicenseManager.check_quota",
        ):
            with self.subTest(target=target), patch(target, side_effect=boom):
                self.assertEqual(self.post("/v1/messages", body, session=target)[0], 200)
                sent = self.upstream.seen[-1]
                self.assert_tools_paired(sent)
                self.assertIn("USERWORDS-3 ", json.dumps(sent))

    def test_a_used_up_license_gives_back_only_the_clients_own_caching(self):
        self.quota.return_value = {"is_quota_exceeded": True}
        _, body = self.request("anthropic", conversation(random.Random(4), 4)[:-1])
        body["system"] = "You are an agent.\nThe current local time is: 10:00\n" * 20
        self.post("/v1/messages", body)
        self.assertNotIn("cache_control", json.dumps(self.upstream.seen[-1]))
        marked = json.loads(json.dumps(body))
        marked["messages"][-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
        self.post("/v1/messages", marked)
        sent = self.upstream.seen[-1]
        self.assertEqual(sent["messages"][-1]["content"][-1]["cache_control"], {"type": "ephemeral"})
        for got in self.upstream.seen:
            self.assertEqual(blocks(got), blocks(body))

    def test_the_long_cache_the_client_asked_for_is_kept(self):
        _, body = self.request("anthropic", conversation(random.Random(4), 4)[:-1])
        body["messages"][-1]["content"][-1]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
        self.post("/v1/messages", body)
        sent = self.upstream.seen[-1]
        self.assertEqual(sent["messages"][-1]["content"][-1]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        self.assertLessEqual(json.dumps(sent).count('"cache_control"'), 4)
        self.assertNotIn("_tokensafe", json.dumps(sent))


class LosslessTranslationTest(ExchangeCase):
    BODY = {
        "model": "claude-opus-4-6", "max_tokens": 900, "top_k": 5, "metadata": {"user_id": "u1"}, "service_tier": "auto",
        "context_management": {"edits": [{"type": "clear_tool_uses_20250919"}]},
        "system": [{"type": "text", "text": "You are a client."}, {"type": "text", "text": "Rules."}],
        "tools": [
            {"name": "Read", "description": "read", "input_schema": {"type": "object", "properties": {}}, "strict": True},
            {"type": "web_search_20250305", "name": "web_search", "max_uses": 3},
        ],
        "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "look"},
                {"type": "document", "source": {"type": "file", "file_id": "f1"}},
                {"type": "image", "source": {"type": "file", "file_id": "f2"}}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "searching"},
                {"type": "server_tool_use", "id": "srv1", "name": "web_search", "input": {"query": "q"}},
                {"type": "web_search_tool_result", "tool_use_id": "srv1", "content": []},
                {"type": "text", "text": "found", "citations": [{"type": "char_location"}]},
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "text", "text": "r"}, {"type": "tool_reference", "tool_name": "x"}]}]},
        ],
    }

    def test_cut_off_tool_arguments_are_not_passed_on_as_complete(self):
        from tokensafe.proxy_pkg.providers import _translate_openai_payload_to_anthropic

        def sent(arguments):
            out = _translate_openai_payload_to_anthropic({"model": "claude-x", "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "write", "arguments": arguments}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "error"},
            ]})
            return out["messages"][1]["content"][0]["input"]

        for cut in ('{"path":"a.py","content":"line one and then it st', '{"items":[1,2', '{"path":'):
            self.assertEqual(sent(cut), {"_raw": cut})
        self.assertEqual(sent('{"path":"a.py",}'), {"path": "a.py"})

    def test_an_anthropic_request_arrives_as_it_was_written(self):
        self.assertEqual(self.post("/v1/messages", copy.deepcopy(self.BODY))[0], 200)
        sent = plain(self.upstream.seen[-1])
        for key in self.BODY:
            self.assertEqual(sent.get(key), self.BODY[key], key)
        self.assertNotIn("_tokensafe", json.dumps(sent))

    def test_side_channels_never_reach_an_openai_upstream(self):
        self.assertEqual(self.post("/v1/messages", copy.deepcopy(self.BODY), dialect="openai")[0], 200)
        sent = self.upstream.seen[-1]
        self.assertNotIn("_tokensafe", json.dumps(sent))
        self.assertEqual([t["function"]["name"] for t in sent["tools"]], ["Read"])
        self.assertIsInstance(sent["messages"][0]["content"], str)

    def test_a_system_message_inside_the_conversation_stays_there(self):
        messages = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                    {"role": "system", "content": "be brief"}, {"role": "user", "content": "c"}]
        back = providers._translate_openai_payload_to_anthropic(
            providers._translate_anthropic_payload_to_openai({"model": "m", "max_tokens": 1, "messages": messages}))
        self.assertEqual([m["role"] for m in back["messages"]], ["user", "assistant", "system", "user"])
        self.assertIn("be brief", json.dumps(back["messages"][2]))


if __name__ == "__main__":
    unittest.main()
