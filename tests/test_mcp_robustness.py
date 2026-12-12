"""MCP server robustness: per-root reader/writer ordering of build/verify vs
writes, EOF drain that never cuts a write, cooperative cancellation of long
handlers (graph scans), and the stuck-handler restart watchdog."""

import os
import threading
import time
import unittest
from unittest.mock import patch

import tokensafe.mcp_server as mcp
from tokensafe import call_context
from tokensafe.atomic_io import write_text_atomic
from tokensafe.graph_engine import CodeGraph
from tests.test_mcp_concurrency import _ServerCase, _call, _text


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _Timeline:
    def __init__(self):
        self.lock = threading.Lock()
        self.spans = {}
        self.active = {}
        self.peak = {}

    def enter(self, tag, kind):
        with self.lock:
            self.spans[tag] = [time.monotonic(), None]
            self.active[kind] = self.active.get(kind, 0) + 1
            self.peak[kind] = max(self.peak.get(kind, 0), self.active[kind])

    def leave(self, tag, kind):
        with self.lock:
            self.spans[tag][1] = time.monotonic()
            self.active[kind] -= 1

    def start(self, tag):
        return self.spans[tag][0]

    def end(self, tag):
        return self.spans[tag][1]


class BuildVerifyWriteOrderingTest(_ServerCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.realpath(os.path.join(self.tmp, "repo"))
        os.makedirs(os.path.join(self.root, ".git"))

    def _handler(self, timeline, durations):
        def handler(name, args):
            tag = args.get("tag")
            kind = "write" if name == "apply_edits" else str(args.get("action"))
            timeline.enter(tag, kind)
            try:
                time.sleep(durations.get(kind, 0.2))
            finally:
                timeline.leave(tag, kind)
            return {"content": [{"type": "text", "text": tag}]}
        return handler

    def _write(self, msg_id, tag):
        return _call(msg_id, "apply_edits", {"root": self.root, "edits": [{"path": "a.py", "hunks": []}],
                                            "verify": "off", "tag": tag})

    def _oumv(self, msg_id, action, tag):
        return _call(msg_id, "oumv", {"action": action, "workspace_dir": self.root, "tag": tag})

    def test_lock_plan_classification(self):
        self.assertEqual(mcp._lock_plan("oumv", {"action": "build", "workspace_dir": self.root}), ("read", [self.root]))
        self.assertEqual(mcp._lock_plan("oumv", {"action": "verify", "workspace_dir": self.root,
                                                 "target": "POST /api/x"}), ("read", [self.root]))
        self.assertEqual(mcp._lock_plan("oumv_build", {"workspace_dir": self.root}), ("read", [self.root]))
        self.assertEqual(mcp._lock_plan("oumv", {"action": "verify", "runtime": "static",
                                                 "workspace_dir": self.root}), ("", []))
        self.assertEqual(mcp._lock_plan("oumv", {"action": "observe", "workspace_dir": self.root}), ("", []))
        self.assertEqual(mcp._lock_plan("repo_map", {"project_path": self.root}), ("", []))
        self.assertEqual(mcp._lock_plan("apply_edits", {"root": self.root, "edits": [{"path": "a.py"}]}),
                         ("write", [self.root]))

    def test_build_waits_for_an_in_flight_write_and_builds_overlap(self):
        tl = _Timeline()
        stdin, out, _ = self.serve(self._handler(tl, {"write": 0.4, "build": 0.3}))
        stdin.send(self._write(1, "w"))
        self.assertTrue(_wait_until(lambda: "w" in tl.spans))
        stdin.send(self._oumv(2, "build", "b1"))
        stdin.send(self._oumv(3, "build", "b2"))
        self.assertTrue(out.wait_count(3, timeout=10))
        for tag in ("b1", "b2"):
            self.assertGreaterEqual(tl.start(tag), tl.end("w"), f"{tag} ran during the write")
        self.assertEqual(tl.peak["build"], 2, "two builds must run in parallel")
        self.assertEqual(tl.peak["write"], 1)

    def test_write_waits_for_running_builds(self):
        tl = _Timeline()
        stdin, out, _ = self.serve(self._handler(tl, {"write": 0.1, "verify": 0.3}))
        stdin.send(self._oumv(1, "verify", "v1"))
        self.assertTrue(_wait_until(lambda: "v1" in tl.spans))
        stdin.send(self._write(2, "w"))
        self.assertTrue(out.wait_count(2, timeout=10))
        self.assertGreaterEqual(tl.start("w"), tl.end("v1"))

    def test_writer_is_not_starved_by_a_stream_of_verifies(self):
        tl = _Timeline()
        stdin, out, _ = self.serve(self._handler(tl, {"write": 0.1, "verify": 0.3}))
        stdin.send(self._oumv(1, "verify", "v0"))
        self.assertTrue(_wait_until(lambda: "v0" in tl.spans))
        stdin.send(self._write(2, "w"))
        time.sleep(0.1)  # the write is now queued behind v0
        for n in range(1, 6):
            stdin.send(self._oumv(10 + n, "verify", f"v{n}"))
            time.sleep(0.03)
        self.assertTrue(out.wait_count(7, timeout=15))
        self.assertGreaterEqual(tl.start("w"), tl.end("v0"))
        for n in range(1, 6):
            self.assertGreaterEqual(tl.start(f"v{n}"), tl.end("w"), f"v{n} jumped the queued write")
        self.assertGreaterEqual(tl.peak["verify"], 2, "verifies after the write still run in parallel")


class EofDrainTest(_ServerCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.realpath(os.path.join(self.tmp, "repo"))
        os.makedirs(os.path.join(self.root, ".git"))
        self.target = os.path.join(self.root, "big.txt")

    def _edit(self, msg_id, **extra):
        args = {"root": self.root, "edits": [{"path": "big.txt", "hunks": []}], "verify": "off"}
        args.update(extra)
        return _call(msg_id, "apply_edits", args)

    def test_eof_awaits_a_slow_write_and_drops_a_slow_read(self):
        """EOF waits for a started write, and drops an in-flight read.

        Gated by events instead of sleeps: the old version raced its own
        `TOKENSAFE_MCP_DRAIN_SEC` budget, so a write that took longer than the
        budget under load lost its response (`[] != [(1, 'written')]`, one CI
        failure per run on a different Python version). The test now holds the
        write open for as long as it likes and asserts the server is *still
        running*, instead of measuring wall-clock seconds.
        """
        payload = "".join(f"line {i}\n" for i in range(20000))
        write_entered, write_gate = threading.Event(), threading.Event()
        read_entered, read_gate = threading.Event(), threading.Event()
        ran = []

        def handler(name, args):
            tag = args.get("tag") or name
            ran.append(tag)
            if name == "apply_edits":
                if tag == "w1":
                    write_entered.set()
                    self.assertTrue(write_gate.wait(30), "the test never released the write")
                    write_text_atomic(self.target, payload)
                    call_context.mark_write_phase_done()
                return {"content": [{"type": "text", "text": "written"}]}
            read_entered.set()
            read_gate.wait(30)
            return {"content": [{"type": "text", "text": "late read"}]}

        stdin, out, thread = self.serve(handler, env={"TOKENSAFE_MCP_DRAIN_SEC": "0.2"})
        stdin.send(self._edit(1, tag="w1"))
        self.assertTrue(write_entered.wait(10), "the write never started")

        # A read that stays in flight forever: EOF must not wait for it.
        stdin.send(_call(2, "scoped_search", {"tag": "read"}))
        self.assertTrue(read_entered.wait(10), "the read never started")
        stdin.send(self._edit(3, tag="w2"))  # queued behind w1, cancelled at EOF

        stdin.close()
        thread.join(0.5)
        self.assertTrue(thread.is_alive(), "EOF returned while a write was still running")

        write_gate.set()
        thread.join(15)
        self.assertFalse(thread.is_alive(), "the server did not exit after the write finished")
        self.assertEqual([(m["id"], _text(m)) for m in out.messages()], [(1, "written")])
        self.assertNotIn("w2", ran)
        with open(self.target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), payload)

        # The read finishes only now, with the server gone: its result is dropped.
        read_gate.set()
        self.assertEqual([(m["id"], _text(m)) for m in out.messages()], [(1, "written")])

    def test_eof_stops_waiting_once_the_write_phase_is_done(self):
        entered = threading.Event()

        def handler(name, args):
            write_text_atomic(self.target, "done\n")
            call_context.mark_write_phase_done()
            entered.set()
            time.sleep(1.5)  # the verify command: the bytes are already on disk
            return {"content": [{"type": "text", "text": "verified"}]}

        stdin, out, thread = self.serve(handler, env={"TOKENSAFE_MCP_DRAIN_SEC": "0.1"})
        stdin.send(self._edit(1, verify="python3 -m unittest"))
        self.assertTrue(entered.wait(5))
        started = time.monotonic()
        stdin.close()
        thread.join(10)
        self.assertLess(time.monotonic() - started, 1.0)
        with open(self.target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "done\n")
        self.assertEqual(out.writes, [])

    def test_eof_waits_for_a_write_that_already_timed_out(self):
        gate_open = threading.Event()

        def handler(name, args):
            gate_open.wait(5)
            write_text_atomic(self.target, "late but whole\n")
            return {"content": [{"type": "text", "text": "x"}]}

        stdin, out, thread = self.serve(
            handler, env={"TOKENSAFE_MCP_DRAIN_SEC": "0"},
            extra_patches=(patch("tokensafe.mcp_server._tool_timeout", return_value=0.2),),
        )
        stdin.send(self._edit(1))
        self.assertTrue(out.wait_count(1, timeout=5))  # the timeout answer
        threading.Timer(0.4, gate_open.set).start()
        started = time.monotonic()
        stdin.close()
        thread.join(10)
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        with open(self.target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "late but whole\n")

    def test_drain_never_returns_inside_a_write_rename(self):
        released = threading.Event()

        def hold_io():
            with call_context.write_io():
                time.sleep(0.4)
            released.set()

        threading.Thread(target=hold_io, daemon=True).start()
        self.assertTrue(_wait_until(lambda: call_context.write_io_count() > 0))
        mcp._drain_calls(0.0)
        self.assertTrue(released.is_set())


class CooperativeCancellationTest(_ServerCase):
    def _repo(self, n_files):
        root = os.path.realpath(os.path.join(self.tmp, "graph_repo"))
        os.makedirs(os.path.join(root, ".git"))
        for i in range(n_files):
            with open(os.path.join(root, f"mod_{i:03d}.py"), "w", encoding="utf-8") as fh:
                fh.write(f"def fn_{i}():\n    return {i}\n")
        return root

    def _counting_index(self, after_n, on_nth):
        calls = []
        original = CodeGraph._index_file

        def counting(graph_self, full_path, rel_path):
            calls.append(rel_path)
            if len(calls) == after_n:
                on_nth()
            return original(graph_self, full_path, rel_path)

        return calls, patch.object(CodeGraph, "_index_file", counting)

    def test_cancelled_scan_stops_early_and_publishes_no_partial_version(self):
        root = self._repo(60)
        graph = CodeGraph(root, use_disk_cache=False)
        before_state = graph._state
        ctx = call_context.CallContext("repo_map")
        calls, p = self._counting_index(5, lambda: ctx.cancel("test"))
        with p, call_context.bind(ctx):
            with self.assertRaises(call_context.CallCancelled):
                graph.scan()
        self.assertLess(len(calls), 60, "the scan did not stop at check_cancelled")
        self.assertIs(graph._state, before_state, "a cancelled scan published a version")
        self.assertEqual(graph.symbols, {})
        # Unbound (no call context) the next scan completes and publishes whole.
        self.assertEqual(graph.scan(), 60)
        self.assertEqual(len(graph.file_symbols), 60)

    def test_deadline_stops_a_scan(self):
        root = self._repo(40)
        graph = CodeGraph(root, use_disk_cache=False)
        ctx = call_context.CallContext("repo_map", deadline=time.monotonic() + 0.15)
        calls, p = self._counting_index(1, lambda: time.sleep(0.3))
        with p, call_context.bind(ctx):
            with self.assertRaises(call_context.CallCancelled):
                graph.scan()
        self.assertLess(len(calls), 40)
        self.assertEqual(graph.file_symbols, {})

    def test_server_timeout_cancels_the_handler_cooperatively(self):
        stopped = threading.Event()
        iterations = []

        def handler(name, args):
            try:
                while len(iterations) < 1000:
                    call_context.check_cancelled()
                    iterations.append(1)
                    time.sleep(0.01)
            except call_context.CallCancelled:
                stopped.set()
                raise
            return {"content": [{"type": "text", "text": "ran to the end"}]}

        stdin, out, _ = self.serve(
            handler, extra_patches=(patch("tokensafe.mcp_server._tool_timeout", return_value=0.2),)
        )
        stdin.send(_call(1, "repo_map", {}))
        self.assertTrue(out.wait_count(1, timeout=5))
        self.assertTrue(stopped.wait(2), "the handler never saw the cancellation")
        self.assertLess(len(iterations), 200)
        self.assertEqual(out.messages()[0]["result"],
                         mcp._fallback_error("repo_map", "execution exceeded 0.2s timeout"))

    def test_client_cancel_reaches_the_handler(self):
        entered, stopped = threading.Event(), threading.Event()

        def handler(name, args):
            entered.set()
            try:
                for _ in range(500):
                    call_context.check_cancelled()
                    time.sleep(0.01)
            except call_context.CallCancelled:
                stopped.set()
                raise
            return {"content": [{"type": "text", "text": "x"}]}

        stdin, out, _ = self.serve(handler)
        stdin.send(_call(4, "scoped_search", {}))
        self.assertTrue(entered.wait(5))
        stdin.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 4}})
        self.assertTrue(stopped.wait(2))
        time.sleep(0.1)
        self.assertEqual(out.writes, [])

    def test_batch_edit_cancelled_before_writing_touches_nothing(self):
        from tokensafe.batch_editor import execute_batch_edits
        root = os.path.realpath(os.path.join(self.tmp, "edit_repo"))
        os.makedirs(root)
        for name in ("a.py", "b.py"):
            with open(os.path.join(root, name), "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
        ctx = call_context.CallContext("apply_edits")
        ctx.cancel("test")
        edits = [{"path": n, "hunks": [{"target": "x = 1", "replacement": ["x = 2"]}]} for n in ("a.py", "b.py")]
        with call_context.bind(ctx), self.assertRaises(call_context.CallCancelled):
            execute_batch_edits(edits, cwd=root)
        for name in ("a.py", "b.py"):
            with open(os.path.join(root, name), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "x = 1\n")


class StuckWatchdogTest(_ServerCase):
    def setUp(self):
        super().setUp()
        self.exits = []
        for p in (
            patch.object(mcp, "_hard_exit", side_effect=lambda code=0: self.exits.append(code)),
            # Ticks are driven by the test; the background watchdog stays asleep.
            patch.dict(os.environ, {"TOKENSAFE_MCP_HARD_KILL_SEC": "0.3", "TOKENSAFE_MCP_WATCHDOG_SEC": "300"}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.gates = []

    def _gate(self):
        gate = threading.Event()
        self.gates.append(gate)
        self.addCleanup(gate.set)
        return gate

    def _serve_stuck(self, handler):
        return self.serve(handler, extra_patches=(patch("tokensafe.mcp_server._tool_timeout", return_value=0.1),))

    def test_stuck_read_is_abandoned_without_a_restart(self):
        stuck_gate, busy_gate = self._gate(), self._gate()

        def handler(name, args):
            (stuck_gate if args.get("stuck") else busy_gate).wait(10)
            return {"content": [{"type": "text", "text": "x"}]}

        stdin, out, _ = self._serve_stuck(handler)
        stdin.send(_call(1, "scoped_search", {"stuck": True}))
        self.assertTrue(out.wait_count(1, timeout=5))  # timeout answer; the thread lives on
        # Not stuck yet: inside timeout + hard limit.
        self.assertFalse(mcp._watchdog_tick())
        time.sleep(0.45)
        self.assertEqual([c.tool_name for c in mcp._stuck_calls()], ["scoped_search"])
        # A server that keeps serving: the zombie is abandoned, not killed.
        with patch("tokensafe.mcp_server._tool_timeout", return_value=30.0):
            stdin.send(_call(2, "smart_read_file", {}))
            self.assertTrue(_wait_until(lambda: mcp._in_flight_count() == 1))
            with patch("sys.stderr") as err:
                self.assertFalse(mcp._watchdog_tick())
            self.assertEqual(self.exits, [])
            self.assertTrue(mcp._stuck_calls()[0].abandoned)
            logged = "".join(c.args[0] for c in err.write.call_args_list)
            self.assertIn("abandoning", logged)
            self.assertIn("scoped_search", logged)
            busy_gate.set()
            self.assertTrue(out.wait_count(2, timeout=5))
        self.assertTrue(_wait_until(lambda: mcp._in_flight_count() == 0))
        # A second tick is a no-op: the zombie is already marked.
        with patch("sys.stderr") as err:
            self.assertFalse(mcp._watchdog_tick())
        self.assertEqual(err.write.call_count, 0)
        stuck_gate.set()

    def test_never_restarts_during_a_write(self):
        gate = self._gate()

        def handler(name, args):
            gate.wait(10)  # stuck before its write phase finished
            return {"content": [{"type": "text", "text": "x"}]}

        stdin, out, _ = self._serve_stuck(handler)
        root = os.path.realpath(os.path.join(self.tmp, "repo"))
        os.makedirs(os.path.join(root, ".git"))
        stdin.send(_call(1, "apply_edits", {"root": root, "edits": [{"path": "a.py"}], "verify": "off"}))
        self.assertTrue(out.wait_count(1, timeout=5))
        time.sleep(0.45)
        self.assertTrue(mcp._stuck_calls())
        self.assertEqual(mcp._in_flight_count(), 0)
        self.assertTrue(mcp._write_in_progress())
        self.assertFalse(mcp._watchdog_tick())
        self.assertEqual(self.exits, [])

    def test_stuck_write_is_abandoned_by_default(self):
        gate = self._gate()

        def handler(name, args):
            call_context.mark_write_phase_done()
            gate.wait(10)  # a hung verify after the bytes landed
            return {"content": [{"type": "text", "text": "x"}]}

        stdin, out, _ = self._serve_stuck(handler)
        root = os.path.realpath(os.path.join(self.tmp, "repo2"))
        os.makedirs(os.path.join(root, ".git"))
        stdin.send(_call(1, "apply_edits", {"root": root, "edits": [{"path": "a.py"}], "verify": "auto"}))
        self.assertTrue(out.wait_count(1, timeout=5))
        time.sleep(0.45)
        self.assertFalse(mcp._write_in_progress())
        with patch("sys.stderr"):
            self.assertFalse(mcp._watchdog_tick())
        self.assertEqual(self.exits, [])
        self.assertTrue(mcp._stuck_calls()[0].abandoned)

    def test_self_restart_opt_in_keeps_the_exit_path(self):
        gate = self._gate()

        def handler(name, args):
            call_context.mark_write_phase_done()
            gate.wait(10)
            return {"content": [{"type": "text", "text": "x"}]}

        stdin, out, _ = self._serve_stuck(handler)
        root = os.path.realpath(os.path.join(self.tmp, "repo2-optin"))
        os.makedirs(os.path.join(root, ".git"))
        stdin.send(_call(1, "apply_edits", {"root": root, "edits": [{"path": "a.py"}], "verify": "auto"}))
        self.assertTrue(out.wait_count(1, timeout=5))
        time.sleep(0.45)
        with patch.dict(os.environ, {"TOKENSAFE_MCP_SELF_RESTART": "1"}), patch("sys.stderr"):
            self.assertTrue(mcp._watchdog_tick())
        self.assertEqual(self.exits, [0])

    def test_never_restarts_inside_a_write_rename(self):
        gate = self._gate()

        def handler(name, args):
            gate.wait(10)
            return {"content": [{"type": "text", "text": "x"}]}

        stdin, out, _ = self._serve_stuck(handler)
        stdin.send(_call(1, "scoped_search", {}))
        self.assertTrue(out.wait_count(1, timeout=5))
        time.sleep(0.45)
        with call_context.write_io():
            self.assertFalse(mcp._watchdog_tick())
        self.assertEqual(self.exits, [])

    def test_hard_kill_zero_disables_the_watchdog(self):
        gate = self._gate()

        def handler(name, args):
            gate.wait(10)
            return {"content": [{"type": "text", "text": "x"}]}

        with patch.dict(os.environ, {"TOKENSAFE_MCP_HARD_KILL_SEC": "0"}):
            stdin, out, _ = self._serve_stuck(handler)
            stdin.send(_call(1, "scoped_search", {}))
            self.assertTrue(out.wait_count(1, timeout=5))
            time.sleep(0.3)
            self.assertEqual(mcp._stuck_calls(), [])
            self.assertFalse(mcp._watchdog_tick())


class RestartPathTest(_ServerCase):
    def test_upgrade_reload_goes_through_the_shared_restart_path(self):
        exits = []
        with patch.object(mcp, "_hard_exit", side_effect=lambda code=0: exits.append(code)), \
             patch.object(mcp, "_RELOAD_PENDING", True), \
             patch.object(mcp, "_LAST_ACTIVITY", time.time() - 10_000), \
             patch.dict(os.environ, {"TOKENSAFE_MCP_AUTORELOAD": "1", "TOKENSAFE_MCP_RELOAD_IDLE_SEC": "1"}):
            done = []
            t = threading.Thread(target=lambda: done.append(mcp._exit_for_restart("", still_due=mcp._reload_due)),
                                 daemon=True)
            t.start()
            t.join(3)
            self.assertFalse(t.is_alive(), "restart path deadlocked")
            self.assertEqual(done, [True])
            self.assertEqual(exits, [0])
            # A write/rename in progress refuses the exit.
            with call_context.write_io():
                self.assertFalse(mcp._reload_due())
                self.assertFalse(mcp._exit_for_restart("", still_due=mcp._reload_due))
            self.assertEqual(exits, [0])


class BudgetQualityCacheTest(unittest.TestCase):
    def test_cold_cache_warms_in_the_background(self):
        with patch.object(mcp, "_QUALITY_AUDIT_CACHE",
                          {"at": 0.0, "audit": None, "warming": False}), \
             patch("tokensafe.environment_auditor.EnvironmentAuditor.audit") as audit, \
             patch.object(mcp.threading, "Thread") as thread:
            self.assertIsNone(mcp._quality_score_for_budget({}))
        audit.assert_not_called()
        thread.assert_called_once()

    def test_warm_cache_reuses_the_audit(self):
        cached = {"at": time.time(), "audit": {"hosts": {}}, "warming": False}
        with patch.object(mcp, "_QUALITY_AUDIT_CACHE", cached), \
             patch("tokensafe.environment_auditor.EnvironmentAuditor.audit") as audit, \
             patch("tokensafe.quality_score.ContextQualityScore.calculate",
                   return_value={"score": 90}) as calc:
            self.assertEqual(mcp._quality_score_for_budget({"used_pct": 10}), {"score": 90})
        audit.assert_not_called()
        calc.assert_called_once()


_SLOW_TEST = """import os, subprocess, sys, time, unittest


class Slow(unittest.TestCase):
    def test_slow(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "pids.tmp"), "w") as fh:
            fh.write(f"{os.getpid()} {child.pid}")
        os.replace(os.path.join(here, "pids.tmp"), os.path.join(here, "pids.txt"))
        time.sleep(120)
"""


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if os.name == "posix":
        # A zombie (exited, not yet reaped by its new parent) is gone for our purposes.
        try:
            import subprocess as _sp
            state = _sp.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
            return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")
        except Exception:
            return True
    return True


def _kill_quietly(pids):
    import signal
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass


@unittest.skipUnless(os.name == "posix", "process-group assertions use POSIX signals")
class CancellableVerifyTest(_ServerCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.realpath(os.path.join(self.tmp, "verify_repo"))
        os.makedirs(os.path.join(self.root, ".git"))
        with open(os.path.join(self.root, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        with open(os.path.join(self.root, "test_slow.py"), "w", encoding="utf-8") as fh:
            fh.write(_SLOW_TEST)
        self.pids_file = os.path.join(self.root, "pids.txt")

    def _pids(self, timeout=20.0):
        self.assertTrue(_wait_until(lambda: os.path.exists(self.pids_file), timeout), "verify never started")
        with open(self.pids_file, encoding="utf-8") as fh:
            pids = [int(p) for p in fh.read().split()]
        self.addCleanup(_kill_quietly, pids)
        return pids

    def test_cancel_stops_the_verify_tree_and_frees_the_workspace(self):
        stdin, out, _ = self.serve()
        stdin.send(_call(1, "apply_edits", {
            "root": self.root,
            "edits": [{"path": "a.py", "hunks": [{"target": "x = 1", "replacement": ["x = 2"]}]}],
            "verify": "python3 -m unittest test_slow", "verify_timeout_sec": 120,
        }))
        pids = self._pids()
        self.assertTrue(all(_alive(p) for p in pids))
        cancelled_at = time.monotonic()
        stdin.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        self.assertTrue(_wait_until(lambda: not any(_alive(p) for p in pids), 6.0),
                        "the verify process group outlived the cancel")
        self.assertLess(time.monotonic() - cancelled_at, 6.0)
        # The next write on the same root proceeds (the write lock was released).
        stdin.send(_call(2, "apply_edits", {
            "root": self.root,
            "edits": [{"path": "a.py", "hunks": [{"target": "x = 2", "replacement": ["x = 3"]}]}],
            "verify": "off",
        }))
        self.assertTrue(out.wait_count(1, timeout=10))
        self.assertLess(time.monotonic() - cancelled_at, 10.0)
        messages = out.messages()
        self.assertEqual([m["id"] for m in messages], [2], "a cancelled call must stay unanswered")
        with open(os.path.join(self.root, "a.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "x = 3\n")

    def test_cancelled_verify_reports_unverified_and_keeps_the_edits(self):
        from tokensafe.batch_editor import execute_batch_edits
        ctx = call_context.CallContext("apply_edits")
        box = {}

        def run():
            with call_context.bind(ctx):
                box["res"] = execute_batch_edits(
                    [{"path": "a.py", "hunks": [{"target": "x = 1", "replacement": ["x = 2"]}]}],
                    verify="python3 -m unittest test_slow", verify_timeout_sec=120,
                    strict_verify=True, cwd=self.root,
                )

        t = threading.Thread(target=run, daemon=True)
        t.start()
        pids = self._pids()
        ctx.cancel("test")
        t.join(8)
        self.assertFalse(t.is_alive())
        verify = box["res"]["verify"]
        self.assertIsNone(verify["passed"])
        self.assertTrue(verify["cancelled"])
        self.assertIn("cancelled", verify["note"])
        self.assertFalse(box["res"].get("rolled_back"))
        with open(os.path.join(self.root, "a.py"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "x = 2\n")
        self.assertTrue(_wait_until(lambda: not any(_alive(p) for p in pids), 4.0))

    def test_run_cancellable_timeout_kills_the_group(self):
        from tokensafe.proc_run import run_cancellable
        import sys as _sys
        script = os.path.join(self.root, "spawn.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("import subprocess, sys, time\n"
                     "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                     "print(c.pid, flush=True)\ntime.sleep(120)\n")
        started = time.monotonic()
        res = run_cancellable([_sys.executable, script], timeout=1.0, grace=0.5)
        self.assertEqual(res.status, "timeout")
        self.assertIsNone(res.returncode)
        self.assertLess(time.monotonic() - started, 5.0)
        grandchild = int(res.stdout.split()[0])
        self.addCleanup(_kill_quietly, [grandchild])
        self.assertTrue(_wait_until(lambda: not _alive(grandchild), 4.0))


class RWLockTest(unittest.TestCase):
    def test_readers_share_writers_exclude_and_waiting_writer_blocks_new_readers(self):
        lock = mcp._RWLock()
        self.assertTrue(lock.acquire_read())
        self.assertTrue(lock.acquire_read())
        got_write = threading.Event()

        def writer():
            lock.acquire_write()
            got_write.set()

        threading.Thread(target=writer, daemon=True).start()
        self.assertTrue(_wait_until(lambda: lock.waiting_writers == 1))
        # Writer preference: a new reader may not overtake the waiting writer.
        self.assertFalse(lock.acquire_read(abort=lambda: True))
        lock.release_read()
        self.assertFalse(got_write.is_set())
        lock.release_read()
        self.assertTrue(got_write.wait(2))
        self.assertFalse(lock.acquire_read(abort=lambda: True))
        lock.release_write()
        self.assertTrue(lock.acquire_read())
        lock.release_read()

    def test_aborted_writer_wakes_readers(self):
        lock = mcp._RWLock()
        lock.acquire_read()
        abort = threading.Event()
        result = []
        t = threading.Thread(target=lambda: result.append(lock.acquire_write(abort.is_set)), daemon=True)
        t.start()
        self.assertTrue(_wait_until(lambda: lock.waiting_writers == 1))
        abort.set()
        t.join(2)
        self.assertEqual(result, [False])
        self.assertEqual(lock.waiting_writers, 0)
        self.assertTrue(lock.acquire_read(abort=lambda: True))

    def test_write_lock_is_released_when_the_write_phase_ends(self):
        """apply_edits' inline verify is a read: it must not hold the write side."""
        call = mcp._ToolCall("downgrade-1", "apply_edits", {})
        lock = mcp._RWLock()
        self.assertTrue(lock.acquire_write())
        call.holds_write = True
        worker = threading.Thread(
            target=mcp._release_write_when_written, args=(call, [lock]), daemon=True
        )
        worker.start()
        try:
            # Until the bytes are on disk the write side stays exclusive.
            self.assertFalse(lock.acquire_read(abort=lambda: True))
            call.ctx.write_phase_done = True
            self.assertTrue(_wait_until(lambda: call.locks_released, 2.0))
            self.assertFalse(call.holds_write)
            self.assertTrue(lock.acquire_read(abort=lambda: True))
            lock.release_read()
        finally:
            if not call.locks_released:
                lock.release_write()
                call.locks_released = True
            worker.join(2)


if __name__ == "__main__":
    unittest.main()
