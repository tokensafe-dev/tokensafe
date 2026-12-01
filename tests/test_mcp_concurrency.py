"""Concurrent stdio MCP dispatch: out-of-order answers, whole-line writes,
per-workspace write serialization, MCP cancellation, timeouts and EOF drain."""

import json
import os
import queue
import random
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe.oumv_gateway import OUMVGateway


class _QueueStdin:
    """Blocking stdin: the test decides when each line (or EOF) arrives."""

    def __init__(self):
        self._q = queue.Queue()

    def send(self, message):
        self._q.put(json.dumps(message) + "\n")

    def close(self):
        self._q.put("")

    def readline(self):
        return self._q.get()


class _RecordingStdout:
    """Records every write() call; flags writes that overlap or are not one line."""

    def __init__(self):
        self.writes = []
        self.overlaps = 0
        self._busy = False
        self._cv = threading.Condition()

    def write(self, data):
        if self._busy:
            self.overlaps += 1
        self._busy = True
        try:
            time.sleep(0.0005)  # widen the window an unlocked writer would hit
            with self._cv:
                self.writes.append(data)
                self._cv.notify_all()
        finally:
            self._busy = False
        return len(data)

    def flush(self):
        pass

    def messages(self):
        with self._cv:
            return [json.loads(w) for w in self.writes]

    def wait_count(self, n, timeout=10.0):
        with self._cv:
            return self._cv.wait_for(lambda: len(self.writes) >= n, timeout)


def _text(message):
    return message["result"]["content"][0]["text"]


def _call(msg_id, name, arguments):
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


class _ServerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_mcp_conc_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = patch.dict(os.environ, {
            "TOKENSAFE_DATA_DIR": self.tmp,
            "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
            "TOKENSAFE_HOME": os.path.join(self.tmp, "home"),
            "TOKENSAFE_MCP_AUTORELOAD": "0",
        })
        env.start()
        self.addCleanup(env.stop)

    def serve(self, handler=None, env=None, extra_patches=()):
        stdin, out = _QueueStdin(), _RecordingStdout()
        patches = [patch("sys.stdin", stdin), patch("sys.stdout", out), patch.dict(os.environ, env or {})]
        if handler is not None:
            patches.append(patch("tokensafe.mcp_server.handle_tool_call", side_effect=handler))
        patches.extend(extra_patches)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        thread = threading.Thread(target=mcp.run_mcp_server, daemon=True)
        thread.start()

        def _shutdown():
            stdin.close()
            thread.join(10)

        self.addCleanup(_shutdown)
        return stdin, out, thread


class ConcurrentDispatchTest(_ServerCase):
    def test_fast_call_answers_while_slow_call_is_in_flight(self):
        gate = threading.Event()

        def handler(name, args):
            if args.get("slow"):
                gate.wait(10)
            return {"content": [{"type": "text", "text": f"done {args.get('tag')}"}]}

        stdin, out, thread = self.serve(handler)
        stdin.send(_call(1, "scoped_search", {"slow": True, "tag": "slow"}))
        stdin.send(_call(2, "scoped_search", {"tag": "fast"}))
        self.assertTrue(out.wait_count(1))
        first = out.messages()[0]
        self.assertEqual(first["id"], 2)
        self.assertEqual(_text(first), "done fast")
        gate.set()
        self.assertTrue(out.wait_count(2))
        second = out.messages()[1]
        self.assertEqual(second["id"], 1)
        self.assertEqual(_text(second), "done slow")
        stdin.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_out_of_order_responses_are_whole_lines_with_their_own_ids(self):
        running, peak, lock = [0], [0], threading.Lock()

        def handler(name, args):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            try:
                time.sleep(random.uniform(0.0, 0.03))
                return {"content": [{"type": "text", "text": f"id={args['n']} " + "x" * 3000}]}
            finally:
                with lock:
                    running[0] -= 1

        stdin, out, thread = self.serve(handler, env={"TOKENSAFE_MCP_WORKERS": "4"})
        total = 40
        for n in range(total):
            stdin.send(_call(n, "scoped_search", {"n": n}))
        self.assertTrue(out.wait_count(total))
        stdin.close()
        thread.join(5)

        self.assertEqual(out.overlaps, 0)
        for raw in out.writes:
            self.assertTrue(raw.endswith("\n"))
            self.assertEqual(raw.count("\n"), 1)
        messages = out.messages()
        self.assertEqual(sorted(m["id"] for m in messages), list(range(total)))
        for message in messages:
            self.assertTrue(_text(message).startswith(f"id={message['id']} "))
        # Bounded pool: parallel, but never more than TOKENSAFE_MCP_WORKERS at once.
        self.assertGreater(peak[0], 1)
        self.assertLessEqual(peak[0], 4)

    def test_writes_to_one_workspace_serialize_while_reads_and_other_roots_run(self):
        root_a = os.path.realpath(os.path.join(self.tmp, "repo_a"))
        root_b = os.path.realpath(os.path.join(self.tmp, "repo_b"))
        for root in (root_a, root_b):
            os.makedirs(os.path.join(root, ".git"))
        lock = threading.Lock()
        active = {"a": 0, "b": 0, "read": 0}
        peak = {"a": 0, "b": 0, "read": 0, "total": 0}

        def handler(name, args):
            if name == "apply_edits":
                kind = "a" if args.get("root") == root_a else "b"
            elif name == "oumv":
                kind = "a" if args.get("workspace_dir") == root_a else "b"
            else:
                kind = "read"
            with lock:
                active[kind] += 1
                peak[kind] = max(peak[kind], active[kind])
                peak["total"] = max(peak["total"], sum(active.values()))
            time.sleep(0.15)
            with lock:
                active[kind] -= 1
            return {"content": [{"type": "text", "text": kind}]}

        stdin, out, thread = self.serve(handler)
        edit = {"edits": [{"path": "a.py", "hunks": []}], "verify": "off"}
        stdin.send(_call(1, "apply_edits", dict(edit, root=root_a)))
        stdin.send(_call(2, "apply_edits", dict(edit, root=root_a)))
        stdin.send(_call(3, "oumv", {"action": "mutate", "workspace_dir": root_a, "path": "a.py"}))
        stdin.send(_call(4, "apply_edits", dict(edit, root=root_b)))
        stdin.send(_call(5, "smart_read_file", {"path": os.path.join(root_a, "a.py")}))
        stdin.send(_call(6, "smart_read_file", {"path": os.path.join(root_a, "b.py")}))
        self.assertTrue(out.wait_count(6))

        self.assertEqual(peak["a"], 1, "two writes to repo_a overlapped")
        self.assertEqual(peak["read"], 2, "reads must stay parallel")
        self.assertGreaterEqual(peak["total"], 3, "repo_b's write and the reads must not wait for repo_a")
        self.assertEqual(sorted(m["id"] for m in out.messages()), [1, 2, 3, 4, 5, 6])

    def test_write_roots_classification(self):
        root = os.path.realpath(os.path.join(self.tmp, "repo"))
        os.makedirs(os.path.join(root, ".git"))
        os.makedirs(os.path.join(root, "src", "deep"))
        self.assertEqual(mcp._write_lock_roots("smart_read_file", {"path": root}), [])
        self.assertEqual(mcp._write_lock_roots("oumv", {"action": "observe", "workspace_dir": root}), [])
        self.assertEqual(mcp._write_lock_roots("oumv", {"action": "cancel", "workspace_dir": root}), [])
        self.assertEqual(mcp._write_lock_roots("apply_edits", {"dry_run": True, "edits": [{"path": "x"}], "root": root}), [])
        # A sub-directory root and an absolute path into the same repo share one lock.
        self.assertEqual(
            mcp._write_lock_roots("apply_edits", {"root": os.path.join(root, "src"), "edits": [{"path": "deep/x.py"}]}),
            [root],
        )
        self.assertEqual(mcp._write_lock_roots("oumv", {"action": "mutate", "path": os.path.join(root, "src", "a.ts")}), [root])
        self.assertEqual(mcp._write_lock_roots("run_helper", {"action": "dict", "command": "apply --locale de",
                                                             "project_path": root}), [root])
        self.assertEqual(mcp._write_lock_roots("run_helper", {"action": "dict", "command": "apply --dry-run",
                                                             "project_path": root}), [])


class CancellationTest(_ServerCase):
    def test_notifications_cancelled_suppresses_the_response(self):
        entered, gate, finished = threading.Event(), threading.Event(), threading.Event()

        def handler(name, args):
            entered.set()
            gate.wait(10)
            finished.set()
            return {"content": [{"type": "text", "text": "late"}]}

        stdin, out, thread = self.serve(handler)
        stdin.send(_call(7, "scoped_search", {}))
        self.assertTrue(entered.wait(5))
        stdin.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7, "reason": "user"}})
        stdin.send({"jsonrpc": "2.0", "id": 8, "method": "ping"})
        self.assertTrue(out.wait_count(1))
        gate.set()
        self.assertTrue(finished.wait(5))
        time.sleep(0.2)
        stdin.close()
        thread.join(5)
        self.assertEqual([m["id"] for m in out.messages()], [8])

    def test_a_cancelled_queued_call_never_runs(self):
        gate, ran = threading.Event(), []

        def handler(name, args):
            ran.append(args["n"])
            if args["n"] == 1:
                gate.wait(10)
            return {"content": [{"type": "text", "text": str(args["n"])}]}

        stdin, out, thread = self.serve(handler, env={"TOKENSAFE_MCP_WORKERS": "1"})
        stdin.send(_call(1, "scoped_search", {"n": 1}))
        deadline = time.time() + 5
        while not ran and time.time() < deadline:
            time.sleep(0.01)
        stdin.send(_call(2, "scoped_search", {"n": 2}))
        time.sleep(0.1)
        stdin.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}})
        time.sleep(0.1)
        gate.set()
        self.assertTrue(out.wait_count(1))
        stdin.close()
        thread.join(5)
        self.assertEqual(ran, [1])
        self.assertEqual([m["id"] for m in out.messages()], [1])


class _FakeRuntime:
    """A loopback OUMV runtime whose oumv/observe blocks until oumv/cancel arrives."""

    def __init__(self):
        self.received = []
        self.observe_entered = threading.Event()
        self.cancelled = threading.Event()
        self.observe_returned = threading.Event()
        runtime = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                runtime.received.append(body)
                method = body.get("method")
                if method == "oumv/observe":
                    runtime.observe_entered.set()
                    got_cancel = runtime.cancelled.wait(10)
                    result = {"ok": True, "cancelledWhileRunning": got_cancel}
                elif method == "oumv/cancel":
                    runtime.cancelled.set()
                    result = {"cancelled": True}
                else:
                    result = {"ok": True}
                payload = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                if method == "oumv/observe":
                    runtime.observe_returned.set()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/__oumv/rpc"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def request_ids(self, method):
        return [b["params"].get("requestId") for b in self.received if b.get("method") == method]


class OumvCancelForwardingTest(_ServerCase):
    def setUp(self):
        super().setUp()
        self.ws = os.path.realpath(os.path.join(self.tmp, "ws"))
        os.makedirs(os.path.join(self.ws, ".git"))
        self.runtime = _FakeRuntime()
        self.addCleanup(self.runtime.stop)
        OUMVGateway._workspace_states.clear()
        self.addCleanup(OUMVGateway._workspace_states.clear)
        endpoint = {"url": self.runtime.url, "source": "test"}
        self.patches = (
            patch.object(OUMVGateway, "_resolve_client_url", return_value=self.runtime.url),
            patch.object(OUMVGateway, "get_endpoints", return_value=(None, endpoint)),
        )

    def _observe(self, msg_id):
        return _call(msg_id, "oumv", {"action": "observe", "level": "L1", "target": "App", "workspace_dir": self.ws})

    def test_parallel_cancel_last_reaches_runtime_while_target_runs(self):
        stdin, out, thread = self.serve(extra_patches=self.patches)
        stdin.send(self._observe(1))
        self.assertTrue(self.runtime.observe_entered.wait(10))
        stdin.send(_call(2, "oumv", {"action": "cancel", "target": "last", "workspace_dir": self.ws}))
        self.assertTrue(out.wait_count(2, timeout=15))
        by_id = {m["id"]: m for m in out.messages()}
        # The observe RPC only returns once the runtime saw oumv/cancel: the cancel
        # reached the runtime while its target was still running (it used to wait
        # behind it). Which of the two answers is written first is a race.

        observe_rid = self.runtime.request_ids("oumv/observe")[0]
        self.assertTrue(observe_rid)
        self.assertEqual(self.runtime.request_ids("oumv/cancel"), [observe_rid])
        cancel_res = json.loads(_text(by_id[2]))
        self.assertTrue(cancel_res["cancelled"])
        self.assertEqual(cancel_res["requestId"], observe_rid)
        observe_res = json.loads(_text(by_id[1]))
        self.assertTrue(observe_res.get("cancelledWhileRunning"))

    def test_notifications_cancelled_forwards_oumv_cancel_and_drops_the_answer(self):
        stdin, out, thread = self.serve(extra_patches=self.patches)
        stdin.send(self._observe(11))
        self.assertTrue(self.runtime.observe_entered.wait(10))
        stdin.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 11}})
        self.assertTrue(self.runtime.cancelled.wait(10), "oumv/cancel never reached the runtime")
        self.assertTrue(self.runtime.observe_returned.wait(10))
        observe_rid = self.runtime.request_ids("oumv/observe")[0]
        self.assertEqual(self.runtime.request_ids("oumv/cancel"), [observe_rid])
        stdin.send({"jsonrpc": "2.0", "id": 12, "method": "ping"})
        self.assertTrue(out.wait_count(1))
        time.sleep(0.3)
        stdin.close()
        thread.join(5)
        self.assertEqual([m["id"] for m in out.messages()], [12])


class TimeoutAndShutdownTest(_ServerCase):
    def test_timeout_still_returns_the_fallback_error(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def handler(name, args):
            gate.wait(10)
            return {"content": [{"type": "text", "text": "too late"}]}

        stdin, out, thread = self.serve(
            handler, extra_patches=(patch("tokensafe.mcp_server._tool_timeout", return_value=0.2),)
        )
        stdin.send(_call(3, "scoped_search", {"query": "x"}))
        self.assertTrue(out.wait_count(1, timeout=5))
        message = out.messages()[0]
        self.assertEqual(message["id"], 3)
        self.assertEqual(message["result"], mcp._fallback_error("scoped_search", "execution exceeded 0.2s timeout"))
        gate.set()
        time.sleep(0.1)
        self.assertEqual(len(out.writes), 1, "a late result must never follow the timeout answer")

    def test_eof_lets_in_flight_calls_finish(self):
        def handler(name, args):
            time.sleep(0.3)
            return {"content": [{"type": "text", "text": "drained"}]}

        stdin, out, thread = self.serve(handler)
        stdin.send(_call(1, "scoped_search", {}))
        stdin.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual([(m["id"], _text(m)) for m in out.messages()], [(1, "drained")])

    def test_eof_grace_period_is_bounded(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def handler(name, args):
            gate.wait(10)
            return {"content": [{"type": "text", "text": "too late"}]}

        stdin, out, thread = self.serve(handler, env={"TOKENSAFE_MCP_DRAIN_SEC": "0.2"})
        stdin.send(_call(1, "scoped_search", {}))
        time.sleep(0.05)
        started = time.monotonic()
        stdin.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 2.0)
        gate.set()
        time.sleep(0.1)
        self.assertEqual(out.writes, [])

    def test_reload_never_fires_under_a_running_call(self):
        call = mcp._ToolCall(99, "scoped_search", {})
        with mcp._ACTIVE_LOCK:
            mcp._ACTIVE_CALLS[call.key] = call
        try:
            with patch.object(mcp, "_RELOAD_PENDING", True), \
                 patch.object(mcp, "_LAST_ACTIVITY", time.time() - 10_000), \
                 patch.dict(os.environ, {"TOKENSAFE_MCP_AUTORELOAD": "1", "TOKENSAFE_MCP_RELOAD_IDLE_SEC": "1"}):
                self.assertFalse(mcp._reload_due())
                with mcp._ACTIVE_LOCK:
                    mcp._ACTIVE_CALLS.pop(call.key, None)
                self.assertTrue(mcp._reload_due())
        finally:
            with mcp._ACTIVE_LOCK:
                mcp._ACTIVE_CALLS.pop(call.key, None)


if __name__ == "__main__":
    unittest.main()
