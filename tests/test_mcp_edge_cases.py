"""Comprehensive offline edge-case & concurrency tests for TokenSafe MCP & Gateway."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from tokensafe import file_state
from tokensafe.mcp import _output_guard, _shared, protocol
from tokensafe.mcp_gateway import MCPGateway
from tokensafe.mcp_server import handle_tool_call
from tokensafe.metrics import MetricsTracker

_CHILD_SCRIPT = r"""
import json, sys, time
mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        if mode == "noise":
            sys.stdout.write("DEBUG: banner noise before json\n")
            sys.stdout.flush()
        if mode == "stderr_flood":
            for i in range(1600):
                sys.stderr.write(f"stderr line {i:04d} " + ("x" * 70) + "\n")
            sys.stderr.flush()
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "edge", "version": "1.0"}}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "ping", "description": "ping", "inputSchema": {"type": "object", "properties": {}}}]}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    elif method == "tools/call":
        params = msg.get("params") or {}
        args = params.get("arguments") or {}
        if mode == "noise":
            sys.stdout.write("not-json-at-all\n")
            sys.stdout.flush()
        if args.get("sleep_s"):
            time.sleep(float(args["sleep_s"]))
        if args.get("crash_once"):
            marker = args["marker"]
            if not os.path.exists(marker) if 'os' in globals() else True:
                pass
            import os as _os
            if not _os.path.exists(marker):
                with open(marker, "w", encoding="utf-8") as fh:
                    fh.write("crashed")
                _os._exit(2)
        if args.get("huge_stderr"):
            sys.stderr.write("E" * 120_000 + "\n")
            sys.stderr.flush()
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps({"ok": True, "pid": __import__("os").getpid(), "echo": args.get("echo", "")})}]}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
"""


class McpEdgeCasesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_mcp_edge_")
        self.ws = os.path.join(self.tmp, "ws")
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.data, exist_ok=True)
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.data,
                "TOKENSAFE_DB_PATH": os.path.join(self.data, "metrics.db"),
                "TOKENSAFE_TESTS": "1",
            },
        )
        self._env.start()
        protocol._clear_query_delta_cache()
        self.addCleanup(self._env.stop)
        self.addCleanup(protocol._clear_query_delta_cache)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _write(self, rel, data, mode="w"):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        kwargs = {"encoding": "utf-8", "newline": ""} if "b" not in mode else {}
        with open(path, mode, **kwargs) as fh:
            fh.write(data)
        return path

    def test_smart_read_file_bom_crlf_and_binary_and_invalid_utf8(self):
        self._write("bom.py", b"\xef\xbb\xbfdef hello():\r\n    return 'ok'\r\n", mode="wb")
        res = handle_tool_call("smart_read_file", {"path": "bom.py", "root": self.ws})
        self.assertNotIn("isError", res, res)
        self.assertIn("hello", res["content"][0]["text"])

        self._write("fake.py", b"def a(): pass\x00\x01\x02\x03\x00binary", mode="wb")
        res_bin = handle_tool_call("smart_read_file", {"path": "fake.py", "root": self.ws})
        self.assertTrue(isinstance(res_bin.get("content"), list))

        self._write("bad_utf8.py", b"def x():\n    return '\xff\xfe'\n", mode="wb")
        res_bad = handle_tool_call("smart_read_file", {"path": "bad_utf8.py", "root": self.ws})
        self.assertNotIn("isError", res_bad, res_bad)

    def test_smart_read_file_symlink_escape_minified_duplicates_targets_and_same_size_edit(self):
        outside_env = os.path.join(self.tmp, ".env")
        with open(outside_env, "w", encoding="utf-8") as fh:
            fh.write("SECRET=nope\n")
        link_env = os.path.join(self.ws, "escape_env.py")
        try:
            os.symlink(outside_env, link_env)
            env_res = handle_tool_call("smart_read_file", {"path": "escape_env.py", "root": self.ws})
            self.assertTrue(env_res.get("isError"), env_res)
        except OSError:
            pass

        outside = os.path.join(self.tmp, "secret_outside.py")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("SECRET = 'nope'\n")
        link_path = os.path.join(self.ws, "escape.py")
        try:
            os.symlink(outside, link_path)
            with patch.dict(os.environ, {"TOKENSAFE_MCP_CONFINE_READS": "1"}):
                esc_res = handle_tool_call("smart_read_file", {"path": "escape.py", "root": self.ws})
            self.assertTrue(esc_res.get("isError"), esc_res)
        except OSError:
            pass

        big_js = "const x=1;" + ("function f(a){return a+1;}" * 8200)
        self._write("bundle.min.js", big_js)
        res_min = handle_tool_call("smart_read_file", {"path": "bundle.min.js", "root": self.ws})
        self.assertTrue(isinstance(res_min.get("content"), list))

        self._write("dups.py", "class Alpha:\n    def run(self):\n        return 'alpha'\n\nclass Beta:\n    def run(self):\n        return 'beta'\n")
        r_alpha = handle_tool_call("smart_read_file", {"path": "dups.py", "symbol": "Alpha.run", "root": self.ws})
        r_beta = handle_tool_call("smart_read_file", {"path": "dups.py", "symbol": "Beta.run", "root": self.ws})
        self.assertIn("alpha", r_alpha["content"][0]["text"])
        self.assertIn("beta", r_beta["content"][0]["text"])

        mixed = handle_tool_call("smart_read_file", {"targets": [{"path": "dups.py", "symbol": "Alpha.run"}, {"path": "missing.py", "symbol": "nope"}], "root": self.ws})
        self.assertTrue(mixed.get("isError"), mixed)
        self.assertIn("missing.py", mixed["content"][0]["text"])

        p_same = self._write("same.py", "def val():\n    return 'AAAA'\n")
        st = os.stat(p_same)
        r1 = handle_tool_call("smart_read_file", {"path": "same.py", "root": self.ws})
        self.assertIn("AAAA", r1["content"][0]["text"])
        with open(p_same, "w", encoding="utf-8") as fh:
            fh.write("def val():\n    return 'BBBB'\n")
        os.utime(p_same, (st.st_atime, st.st_mtime))
        r_force = handle_tool_call("smart_read_file", {"path": "same.py", "root": self.ws, "force_full": True})
        self.assertIn("BBBB", r_force["content"][0]["text"])

    def test_scoped_search_regex_unicode_queries_limit_and_delta_eviction(self):
        self._write("uni.py", "# Привет мир 🚀\ndef greet():\n    return 'Привет 🚀'\n")
        bad_re = handle_tool_call("scoped_search", {"query": "[unclosed", "regex": True, "root": self.ws})
        self.assertTrue(isinstance(bad_re.get("content"), list))
        uni_res = handle_tool_call("scoped_search", {"query": "Привет 🚀", "root": self.ws})
        self.assertNotIn("isError", uni_res, uni_res)
        self.assertIn("uni.py", uni_res["content"][0]["text"])

        q20 = [f"greet" for _ in range(20)]
        r20 = handle_tool_call("scoped_search", {"queries": q20, "root": self.ws})
        self.assertNotIn("isError", r20, r20)
        q25 = [f"greet" for _ in range(25)]
        r25 = handle_tool_call("scoped_search", {"queries": q25, "root": self.ws})
        self.assertTrue(isinstance(r25.get("content"), list))

        big = "y" * 900
        for i in range(270):
            protocol._check_query_delta("sess_a", "scoped_search", f"k{i}", 0, big)
        self.assertLessEqual(len(protocol._QUERY_DELTA_CACHE), 256)
        self.assertIsNone(protocol._check_query_delta("sess_b", "scoped_search", "k269", 0, big))
        self.assertIsNotNone(protocol._check_query_delta("sess_a", "scoped_search", "k269", 0, big))
        self.assertIsNone(protocol._check_query_delta("sess_a", "scoped_search", "k269", 1, big))

    def test_apply_edits_rollback_injection_occ_rename_and_output_guard(self):
        exec_path = self._write("tool.py", b"\xef\xbb\xbfdef ok():\r\n    return 1\r\n", mode="wb")
        if os.name != "nt":
            os.chmod(exec_path, 0o755)
        with open(exec_path, "rb") as fh:
            orig_bytes = fh.read()
        bad_edit = handle_tool_call("apply_edits", {"root": self.ws, "verify": "off", "edits": [{"path": "tool.py", "hunks": [{"target": ["    return 1"], "replacement": ["    return ("]}]}]})
        self.assertTrue(bad_edit.get("isError"), bad_edit)
        with open(exec_path, "rb") as fh:
            self.assertEqual(fh.read(), orig_bytes)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(exec_path).st_mode), 0o755)

        self._write("v.py", "def add(a, b):\n    return a + b\n")
        inj = handle_tool_call("apply_edits", {"root": self.ws, "verify": "pytest; echo pwned", "edits": [{"path": "v.py", "hunks": [{"target": ["    return a + b"], "replacement": ["    return a + b + 0"]}]}]})
        txt_inj = inj["content"][0]["text"]
        self.assertTrue(inj.get("isError"), inj)
        self.assertIn("disallowed", txt_inj.lower())

        strict_fail = handle_tool_call("apply_edits", {"root": self.ws, "verify": "python3 -c 'import sys; sys.exit(1)'", "strict_verify": True, "edits": [{"path": "v.py", "hunks": [{"target": ["    return a + b"], "replacement": ["    return a - b"]}]}]})
        self.assertTrue(isinstance(strict_fail.get("content"), list))

        self._write("long_mod.py", "\n".join(f"def fn_{i}():\n    return {i}" for i in range(1, 300)) + "\n")
        miss_res = handle_tool_call("apply_edits", {"root": self.ws, "verify": "off", "edits": [{"path": "long_mod.py", "hunks": [{"target": ["def fn_150():", "    return 999999"], "replacement": ["def fn_150():", "    return 42"]}]}]})
        self.assertTrue(miss_res.get("isError"), miss_res)
        self.assertIn("Context (L", miss_res["content"][0]["text"])

        self._write("sym.py", "def old_fn():\n    return 1\n")
        self._write(".env", "old_fn=secret\n")
        self._write("blob.bin", b"old_fn\x00\x01\x02", mode="wb")
        ren_res = handle_tool_call("apply_edits", {"root": self.ws, "verify": "off", "edits": [{"path": "sym.py", "op": "rename_workspace", "old": "old_fn", "new": "new_fn"}]})
        self.assertNotIn("isError", ren_res, ren_res)
        with open(os.path.join(self.ws, ".env"), "r", encoding="utf-8") as fh:
            self.assertIn("old_fn=secret", fh.read())
        with open(os.path.join(self.ws, "blob.bin"), "rb") as fh:
            self.assertIn(b"old_fn\x00", fh.read())

        from tokensafe.batch_editor import execute_batch_edits
        occ_path = self._write("occ.py", "VAL = 0\n")
        res_list = []
        barrier = threading.Barrier(2)
        def _worker(tag):
            import hashlib
            with open(occ_path, "rb") as fh:
                ver = hashlib.sha256(fh.read()).hexdigest()[:12]
            barrier.wait()
            r = execute_batch_edits([{"path": occ_path, "expected_version": ver, "hunks": [{"target": ["VAL = 0"], "replacement": [f"VAL = {tag}"]}]}], cwd=self.ws, verify="off")
            res_list.append(r)
        t1 = threading.Thread(target=_worker, args=(1,))
        t2 = threading.Thread(target=_worker, args=(2,))
        t1.start(); t2.start(); t1.join(); t2.join()
        ok_count = sum(1 for r in res_list if r.get("success"))
        conflict_count = sum(1 for r in res_list if "CONFLICT_DETECTED" in json.dumps(r))
        self.assertEqual(ok_count, 1, res_list)
        self.assertEqual(conflict_count, 1, res_list)

        big_utf8 = ("Привет🚀" * 1500)
        capped = _output_guard._cap_mcp_output_size({"content": [{"type": "text", "text": big_utf8}]}, "scoped_search", max_bytes=3400)
        out_txt = capped["content"][0]["text"]
        self.assertLessEqual(_output_guard._wire_bytes(out_txt), 3400)
        out_txt.encode("utf-8").decode("utf-8")

    def test_gateway_stderr_flood_timeout_crash_respawn_noise_and_cleanup(self):
        script = os.path.join(self.tmp, "fake_mcp.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(_CHILD_SCRIPT)
        crash_marker = os.path.join(self.tmp, "crashed.flag")
        gw = MCPGateway(servers={
            "flood": {"command": sys.executable, "args": [script, "stderr_flood"], "timeout": 3.0},
            "noise": {"command": sys.executable, "args": [script, "noise"], "timeout": 3.0},
            "flaky": {"command": sys.executable, "args": [script, "normal"], "timeout": 1.0},
            "crashy": {"command": sys.executable, "args": [script, "normal"], "timeout": 3.0},
        }, catalog={
            "flood": [{"name": "ping", "description": "p", "inputSchema": {"type": "object"}}],
            "noise": [{"name": "ping", "description": "p", "inputSchema": {"type": "object"}}],
            "flaky": [{"name": "ping", "description": "p", "inputSchema": {"type": "object"}}],
            "crashy": [{"name": "ping", "description": "p", "inputSchema": {"type": "object"}}],
        })
        try:
            r1 = gw.mux.call_tool("flood", "ping", {"huge_stderr": True, "echo": "ok"})
            self.assertEqual(json.loads(r1["content"][0]["text"])["echo"], "ok")
            self.assertLessEqual(len(gw._get_child("flood").recent_stderr().encode("utf-8")), 4200)

            r2 = gw.mux.call_tool("noise", "ping", {"echo": "clean"})
            self.assertEqual(json.loads(r2["content"][0]["text"])["echo"], "clean")

            with self.assertRaises(TimeoutError):
                gw._invoke_child("flaky", "ping", {"sleep_s": 3.0})
            self.assertFalse(gw.child_is_running("flaky"))
            r3 = gw.mux.call_tool("flaky", "ping", {"echo": "after_timeout"})
            self.assertEqual(json.loads(r3["content"][0]["text"])["echo"], "after_timeout")

            with self.assertRaises(RuntimeError):
                gw._invoke_child("crashy", "ping", {"crash_once": True, "marker": crash_marker})
            self.assertFalse(gw.child_is_running("crashy"))
            r4 = gw.mux.call_tool("crashy", "ping", {"echo": "respawned"})
            self.assertEqual(json.loads(r4["content"][0]["text"])["echo"], "respawned")
        finally:
            gw.close()
        for sname in ("flood", "noise", "flaky", "crashy"):
            self.assertFalse(gw.child_is_running(sname))

    def test_concurrent_metrics_and_file_state_8_threads(self):
        tracker = MetricsTracker(db_path=os.path.join(self.data, "concurrent.db"))
        errors = []
        def _stress(tid):
            try:
                for i in range(15):
                    tracker.record_event(session_id=f"s{tid}", event_type="SMART_READ", original_tokens=100 + i, optimized_tokens=30, details={"i": i})
                    p = self._write(f"f_{tid}_{i}.py", f"X = {i}\n")
                    file_state.record_seen(p, ranges=[(1, 1)])
            except Exception as exc:
                errors.append(repr(exc))
        threads = [threading.Thread(target=_stress, args=(t,)) for t in range(8)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(errors, [])
