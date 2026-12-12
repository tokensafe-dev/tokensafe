"""ACP server: handshake, session lifecycle, streaming updates, cancellation."""

import io
import json
import os
import tempfile
import threading
import time
import unittest

from tokensafe.acp.server import AcpServer
from tokensafe.agent.providers import StreamEvent, ToolCall


class ScriptedProvider:
    model = "fake-model"

    def __init__(self, turns):
        self.turns = list(turns)

    def stream(self, messages, tools=None, cancel=None):
        events = self.turns.pop(0) if self.turns else [StreamEvent("done", stop_reason="end_turn")]
        for event in events:
            yield event


class SlowProvider:
    model = "slow-model"

    def __init__(self):
        self.release = threading.Event()

    def stream(self, messages, tools=None, cancel=None):
        yield StreamEvent("text", text="working…")
        deadline = time.time() + 5
        while time.time() < deadline:
            if (cancel is not None and cancel.is_set()) or self.release.is_set():
                break
            time.sleep(0.01)
        yield StreamEvent("done", stop_reason="cancelled" if cancel and cancel.is_set() else "end_turn")


class AcpHarness:
    def __init__(self, provider, **server_kwargs):
        self.out = io.StringIO()
        self.server = AcpServer(
            reader=io.StringIO(""),
            writer=self.out,
            provider_factory=lambda root, sid: provider,
            **server_kwargs,
        )
        self._id = 0
        self._answered = set()

    def send(self, method, params=None, notify=False):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            self._id += 1
            message["id"] = self._id
        self.server.handle(message)
        return message.get("id")

    def messages(self):
        return [json.loads(line) for line in self.out.getvalue().splitlines() if line.strip()]

    def response(self, request_id):
        for message in self.messages():
            if message.get("id") == request_id and ("result" in message or "error" in message):
                return message
        return None

    def wait_for(self, predicate, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for message in self.messages():
                if predicate(message):
                    return message
            time.sleep(0.01)
        raise AssertionError("timed out waiting for a message")

    def permission_request(self, timeout=3.0):
        return self.wait_for(
            lambda m: m.get("method") == "session/request_permission" and m.get("id") not in self._answered,
            timeout,
        )

    def answer_permission(self, request_id, option_id):
        self._answered.add(request_id)
        self.server.handle(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"outcome": {"outcome": "selected", "optionId": option_id}},
            }
        )

    def tool_updates(self):
        return [
            message["params"]["update"]
            for message in self.messages()
            if message.get("method") == "session/update"
            and message["params"]["update"]["sessionUpdate"] == "tool_call_update"
        ]

    def prompt(self, session_id, text):
        return self.send("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]})


class TestAcpServer(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        with open(os.path.join(self.root, "app.py"), "w", encoding="utf-8") as f:
            f.write("def target():\n    return 'NEEDLE_ACP'\n")

    def test_initialize_advertises_capabilities(self):
        harness = AcpHarness(ScriptedProvider([]))
        request_id = harness.send("initialize", {"protocolVersion": 1, "clientInfo": {"name": "zed"}})
        response = harness.response(request_id)
        self.assertEqual(response["result"]["protocolVersion"], 1)
        self.assertEqual(response["result"]["agentInfo"]["name"], "tokensafe-agent")
        self.assertTrue(response["result"]["agentCapabilities"]["promptCapabilities"]["embeddedContext"])

    def test_prompt_streams_text_and_returns_stop_reason(self):
        provider = ScriptedProvider([[
            StreamEvent("text", text="hello"),
            StreamEvent("text", text=" world"),
            StreamEvent("done", stop_reason="end_turn"),
        ]])
        harness = AcpHarness(provider)
        session_id = harness.response(harness.send("session/new", {"cwd": self.root}))["result"]["sessionId"]
        request_id = harness.send("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": "say hi"}],
        })
        harness.server.wait_idle(5)
        self.assertEqual(harness.response(request_id)["result"]["stopReason"], "end_turn")
        chunks = [
            message["params"]["update"]["content"]["text"]
            for message in harness.messages()
            if message.get("method") == "session/update"
            and message["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertEqual("".join(chunks), "hello world")

    def test_tool_call_is_visible_to_the_editor(self):
        provider = ScriptedProvider([
            [StreamEvent("tool_call", tool_call=ToolCall("c1", "scoped_search", {"query": "NEEDLE_ACP"})),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("text", text="found it"), StreamEvent("done", stop_reason="end_turn")],
        ])
        harness = AcpHarness(provider)
        session_id = harness.response(harness.send("session/new", {"cwd": self.root}))["result"]["sessionId"]
        request_id = harness.send("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": "find NEEDLE_ACP"}],
        })
        harness.server.wait_idle(10)
        self.assertEqual(harness.response(request_id)["result"]["stopReason"], "end_turn")
        updates = [m["params"]["update"] for m in harness.messages() if m.get("method") == "session/update"]
        tool_calls = [u for u in updates if u["sessionUpdate"] == "tool_call"]
        tool_updates = [u for u in updates if u["sessionUpdate"] == "tool_call_update"]
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0]["kind"], "search")
        self.assertEqual(len(tool_updates), 1)
        self.assertEqual(tool_updates[0]["status"], "completed")

    def test_cancel_notification_stops_the_turn(self):
        provider = SlowProvider()
        harness = AcpHarness(provider)
        session_id = harness.response(harness.send("session/new", {"cwd": self.root}))["result"]["sessionId"]
        request_id = harness.send("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": "long task"}],
        })
        time.sleep(0.05)
        harness.send("session/cancel", {"sessionId": session_id}, notify=True)
        harness.server.wait_idle(5)
        self.assertEqual(harness.response(request_id)["result"]["stopReason"], "cancelled")

    def test_unknown_session_is_rejected(self):
        harness = AcpHarness(ScriptedProvider([]))
        request_id = harness.send("session/prompt", {"sessionId": "nope", "prompt": [{"type": "text", "text": "x"}]})
        self.assertEqual(harness.response(request_id)["error"]["code"], -32602)

    def test_image_block_is_reported_not_crashed(self):
        provider = ScriptedProvider([[StreamEvent("done", stop_reason="end_turn")]])
        harness = AcpHarness(provider)
        session_id = harness.response(harness.send("session/new", {"cwd": self.root}))["result"]["sessionId"]
        request_id = harness.send("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "image", "data": "…", "mimeType": "image/png"}],
        })
        harness.server.wait_idle(5)
        self.assertEqual(harness.response(request_id)["result"]["stopReason"], "end_turn")
        chunks = [
            m["params"]["update"]["content"]["text"]
            for m in harness.messages()
            if m.get("method") == "session/update"
        ]
        self.assertTrue(any("not supported" in chunk for chunk in chunks))

    def _session(self, harness):
        return harness.response(harness.send("session/new", {"cwd": self.root}))["result"]["sessionId"]

    def test_write_tool_asks_for_permission_and_a_rejection_is_reported(self):
        provider = ScriptedProvider([
            [StreamEvent("tool_call", tool_call=ToolCall(
                "c1",
                "apply_edits",
                {"path": "app.py", "hunks": [{"target": "NEEDLE_ACP", "replacement": ["CHANGED"]}]},
            )),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("text", text="the edit was refused"), StreamEvent("done", stop_reason="end_turn")],
        ])
        harness = AcpHarness(provider)
        session_id = self._session(harness)
        harness.prompt(session_id, "edit the file")
        request = harness.permission_request()
        params = request["params"]
        self.assertEqual(params["sessionId"], session_id)
        self.assertEqual(params["toolCall"]["toolCallId"], "c1")
        self.assertEqual(params["toolCall"]["kind"], "edit")
        self.assertEqual(
            [option["kind"] for option in params["options"]],
            ["allow_once", "allow_always", "reject_once", "reject_always"],
        )
        harness.answer_permission(request["id"], "reject_once")
        harness.server.wait_idle(5)
        updates = harness.tool_updates()
        self.assertEqual([update["status"] for update in updates], ["failed"])
        self.assertIn("did not grant permission", updates[0]["content"][0]["content"]["text"])
        with open(os.path.join(self.root, "app.py"), encoding="utf-8") as handle:
            self.assertIn("NEEDLE_ACP", handle.read())

    def test_read_only_tool_does_not_ask(self):
        provider = ScriptedProvider([
            [StreamEvent("tool_call", tool_call=ToolCall("c1", "scoped_search", {"query": "NEEDLE_ACP"})),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("text", text="found"), StreamEvent("done", stop_reason="end_turn")],
        ])
        harness = AcpHarness(provider)
        session_id = self._session(harness)
        harness.prompt(session_id, "find NEEDLE_ACP")
        harness.server.wait_idle(10)
        self.assertEqual(
            [message for message in harness.messages() if message.get("method") == "session/request_permission"],
            [],
        )
        self.assertEqual([update["status"] for update in harness.tool_updates()], ["completed"])

    def test_allow_always_is_remembered_across_calls_and_turns(self):
        provider = ScriptedProvider([
            [StreamEvent("tool_call", tool_call=ToolCall("c1", "scoped_search", {"query": "a"})),
             StreamEvent("tool_call", tool_call=ToolCall("c2", "scoped_search", {"query": "b"})),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("tool_call", tool_call=ToolCall("c3", "scoped_search", {"query": "c"})),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("text", text="done"), StreamEvent("done", stop_reason="end_turn")],
        ])
        harness = AcpHarness(provider, permission_policy="all")
        session_id = self._session(harness)
        harness.prompt(session_id, "search three times")
        request = harness.permission_request()
        harness.answer_permission(request["id"], "allow_always")
        harness.server.wait_idle(10)
        requests = [message for message in harness.messages() if message.get("method") == "session/request_permission"]
        self.assertEqual(len(requests), 1)
        self.assertEqual([update["status"] for update in harness.tool_updates()], ["completed", "completed", "completed"])

    def test_reject_always_denies_later_calls_without_asking(self):
        provider = ScriptedProvider([
            [StreamEvent("tool_call", tool_call=ToolCall("c1", "scoped_search", {"query": "a"})),
             StreamEvent("tool_call", tool_call=ToolCall("c2", "scoped_search", {"query": "b"})),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("text", text="refused both"), StreamEvent("done", stop_reason="end_turn")],
        ])
        harness = AcpHarness(provider, permission_policy="all")
        session_id = self._session(harness)
        harness.prompt(session_id, "search twice")
        request = harness.permission_request()
        harness.answer_permission(request["id"], "reject_always")
        harness.server.wait_idle(10)
        requests = [message for message in harness.messages() if message.get("method") == "session/request_permission"]
        self.assertEqual(len(requests), 1)
        updates = harness.tool_updates()
        self.assertEqual([update["status"] for update in updates], ["failed", "failed"])
        for update in updates:
            self.assertIn("did not grant permission", update["content"][0]["content"]["text"])

    def test_permission_timeout_denies_the_call(self):
        provider = ScriptedProvider([
            [StreamEvent("tool_call", tool_call=ToolCall("c1", "scoped_search", {"query": "a"})),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("text", text="gave up"), StreamEvent("done", stop_reason="end_turn")],
        ])
        harness = AcpHarness(provider, permission_policy="all", permission_timeout=0.2)
        session_id = self._session(harness)
        harness.prompt(session_id, "search")
        harness.server.wait_idle(5)
        updates = harness.tool_updates()
        self.assertEqual([update["status"] for update in updates], ["failed"])
        self.assertIn("did not grant permission", updates[0]["content"][0]["content"]["text"])

    def test_cancel_during_permission_denies_the_call(self):
        provider = ScriptedProvider([
            [StreamEvent("tool_call", tool_call=ToolCall("c1", "scoped_search", {"query": "a"})),
             StreamEvent("done", stop_reason="tool_calls")],
            [StreamEvent("text", text="stopped"), StreamEvent("done", stop_reason="end_turn")],
        ])
        harness = AcpHarness(provider, permission_policy="all", permission_timeout=30)
        session_id = self._session(harness)
        harness.prompt(session_id, "search")
        harness.permission_request()
        harness.send("session/cancel", {"sessionId": session_id}, notify=True)
        harness.server.wait_idle(5)
        updates = harness.tool_updates()
        self.assertEqual([update["status"] for update in updates], ["failed"])
        self.assertIn("did not grant permission", updates[0]["content"][0]["content"]["text"])

    def test_unknown_method_is_an_error(self):
        harness = AcpHarness(ScriptedProvider([]))
        request_id = harness.send("session/load", {"sessionId": "x"})
        self.assertEqual(harness.response(request_id)["error"]["code"], -32601)


    def test_print_command_points_at_the_node_shim(self):
        import os
        import subprocess
        import sys
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run(
            [sys.executable, "-m", "tokensafe.cli", "acp", "--print-command"],
            cwd=root, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("tokensafe-acp.js", out.stdout)
        self.assertTrue(os.path.exists(os.path.join(root, "bin", "tokensafe-acp.js")))


if __name__ == "__main__":
    unittest.main()
