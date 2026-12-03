"""OUMV gateway hardening (audit 2026-12-01).

Each case reproduced a defect before the fix:
- a probe-found endpoint was never re-checked, so a stopped dev server made every
  mutate fail instead of editing offline;
- every RPC had a fixed 3 s budget, so `oumv build` with timeout_ms=60000 died at 3 s;
- a repo-committed `.oumv/runtime.json` could point the gateway at any host;
- offline mutate wrote without OCC, re-encoded non-UTF-8 files as U+FFFD,
  created 0600 files, mixed backups of same-named files and could overwrite a
  write that landed during the syntax check;
- a live runtime's error was silently replaced by a static answer.
"""

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from tokensafe import oumv_gateway as gw
from tokensafe.oumv_gateway import OUMVGateway, OUMVRpcError

HANDSHAKE = {"protocolVersion": "1.6.0", "runtimeInfo": {"name": "t", "version": "1"}}


def _server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _json_handler(on_call, seen=None):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if seen is not None:
                seen.append(body)
            result = HANDSHAKE if body["method"] == "oumv/handshake" else on_call(body)
            out = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    return Handler


def _version(text):
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Base(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_oumv_hard_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        home = tempfile.mkdtemp(prefix="ts_oumv_home_")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = patch.dict(os.environ, {"TOKENSAFE_HOME": home}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TOKENSAFE_OUMV_ALLOW_REMOTE", None)
        OUMVGateway._workspace_states.clear()
        OUMVGateway._port_liveness.clear()
        self.addCleanup(OUMVGateway._workspace_states.clear)
        self.addCleanup(OUMVGateway._port_liveness.clear)

    def write(self, rel, text, mode="w", encoding="utf-8"):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode, encoding=None if "b" in mode else encoding) as fh:
            fh.write(text)
        return path

    def offline(self):
        def no_runtime(cls, *args, **kwargs):
            raise RuntimeError("No live OUMV runtime (test)")
        return patch.object(OUMVGateway, "_resolve_client_url", classmethod(no_runtime))


class TestEndpointLifecycle(_Base):
    def test_dead_probe_endpoint_is_dropped(self):
        st = OUMVGateway._state_for(self.ws)
        st.update({"fe": {"kind": "frontend", "url": "http://127.0.0.1:1/__oumv/rpc", "source": "probe"},
                   "last_scan": time.time()})
        fe, _be = OUMVGateway.get_endpoints(self.ws)
        self.assertIsNone(fe)

    def test_refused_runtime_falls_back_offline_for_mutate(self):
        path = self.write("a.py", "x = 1\n")
        st = OUMVGateway._state_for(self.ws)
        dead = "http://127.0.0.1:1/__oumv/rpc"
        st.update({"be": {"kind": "backend", "url": dead}, "last_scan": time.time()})
        OUMVGateway._port_liveness[("127.0.0.1", 1)] = (9999999999.0, True)  # stale "live" cache
        res = OUMVGateway.mutate(path="a.py", replacement="x = 2\n", runtime="backend",
                                 expected_version=_version("x = 1\n"), workspace_dir=self.ws)
        self.assertEqual(res["mode"], "RUNTIME_GONE_OFFLINE_FALLBACK")
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "x = 2\n")
        self.assertIsNone(OUMVGateway._state_for(self.ws)["be"])

    def test_rescan_drops_a_port_now_owned_by_another_checkout(self):
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        handshake = dict(HANDSHAKE, runtimeInfo={"name": "t", "version": "1", "workspaceRoot": other})
        st = OUMVGateway._state_for(self.ws)
        st["fe"] = {"kind": "frontend", "url": "http://127.0.0.1:5999/__oumv/rpc", "source": "probe"}
        with patch.object(OUMVGateway, "_handshake", return_value=handshake), \
             patch.object(OUMVGateway, "_probe_candidates", return_value=None), \
             patch.object(OUMVGateway, "_check_workspace_runtime_files", return_value=st):
            OUMVGateway.scan(self.ws)
        self.assertIsNone(st["fe"])


class TestTimeouts(_Base):
    def _slow(self, seconds):
        def on_call(body):
            time.sleep(seconds)
            return {"status": "passed"}
        srv = _server(_json_handler(on_call))
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_port}/__oumv/rpc"
        OUMVGateway._state_for(self.ws).update({"be": {"kind": "backend", "url": url}, "last_scan": time.time()})
        return url

    def test_build_uses_the_callers_budget(self):
        self._slow(3.3)
        res = OUMVGateway.build(command="npm test", timeout_ms=10000, runtime="backend", workspace_dir=self.ws)
        self.assertEqual(res["status"], "passed")

    def test_apply_edit_timeout_is_not_retried_offline(self):
        path = self.write("b.py", "y = 1\n")
        self._slow(1.0)
        with patch.dict(gw._RPC_TIMEOUTS, {"oumv/applyEdit": 0.3}):
            with self.assertRaises(RuntimeError) as ctx:
                OUMVGateway.mutate(path="b.py", replacement="y = 2\n", runtime="backend",
                                   expected_version=_version("y = 1\n"), workspace_dir=self.ws)
        self.assertIn("OUMV TIMEOUT", str(ctx.exception))
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "y = 1\n")

    def test_transport_budget_covers_build_timeout(self):
        import tokensafe.mcp_server as mcp
        self.assertGreaterEqual(mcp._tool_timeout("oumv", {"action": "build", "timeout_ms": 90000}), 100.0)


class TestTransportSafety(_Base):
    def test_non_loopback_url_is_refused_without_network(self):
        with self.assertRaises(OUMVRpcError) as ctx:
            OUMVGateway._rpc_call("http://attacker.example/rpc", "oumv/observe", {})
        self.assertEqual(ctx.exception.transport, "refused")
        for good in ("http://localhost:1/x", "http://127.0.0.5:1/x", "http://[::1]:1/x", "http://app.localhost:1/x"):
            self.assertTrue(gw._is_loopback_url(good), good)
        for bad in ("http://attacker.example/x", "file:///etc/passwd", "http://10.0.0.1/x"):
            self.assertFalse(gw._is_loopback_url(bad), bad)

    def test_proxy_env_is_ignored_and_ids_are_unique(self):
        seen = []
        srv = _server(_json_handler(lambda body: {"ok": True}, seen))
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_port}/rpc"
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1",
                                     "NO_PROXY": "", "no_proxy": ""}):
            OUMVGateway._rpc_call(url, "oumv/observe", {})
            OUMVGateway._rpc_call(url, "oumv/observe", {})
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0]["id"], seen[1]["id"])

    def test_redirects_are_not_followed(self):
        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(307)
                self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        srv = _server(Redirect)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with self.assertRaises(OUMVRpcError) as ctx:
            OUMVGateway._rpc_call(f"http://127.0.0.1:{srv.server_port}/rpc", "oumv/observe", {}, token="secret")
        self.assertEqual(ctx.exception.code, None)
        self.assertIsNone(ctx.exception.transport)


class TestDescriptorTrust(_Base):
    def test_remote_descriptor_is_refused_and_reported(self):
        self.write(".oumv/runtime.json", json.dumps({"backend": {"url": "http://attacker.example/rpc"}}))
        with patch.object(OUMVGateway, "_handshake", return_value=HANDSHAKE) as hs:
            st = OUMVGateway._check_workspace_runtime_files(self.ws)
        self.assertIsNone(st.get("be"))
        hs.assert_not_called()
        self.assertTrue(any("not trusted" in s["reason"] for s in st.get("stale", [])))

    def test_global_registry_wins_over_a_repo_descriptor(self):
        self.write(".oumv/runtime.json", json.dumps({"frontend": {"url": "http://127.0.0.1:4001/rpc"}}))
        global_file = OUMVGateway.global_runtime_file(self.ws)
        os.makedirs(os.path.dirname(global_file), exist_ok=True)
        with open(global_file, "w", encoding="utf-8") as fh:
            json.dump({"workspaceRoot": self.ws, "frontend": {"url": "http://127.0.0.1:4002/rpc"}}, fh)
        os.chmod(global_file, 0o600)
        caps = dict(HANDSHAKE, capabilities={"readOnly": True})
        with patch.object(OUMVGateway, "_handshake", return_value=caps):
            st = OUMVGateway._check_workspace_runtime_files(self.ws)
        self.assertEqual(st["fe"]["url"], "http://127.0.0.1:4002/rpc")
        # Capabilities come from the live handshake, not from the file.
        self.assertTrue(st["fe"]["capabilities"]["readOnly"])


class TestSessionReuse(_Base):
    def setUp(self):
        super().setUp()
        OUMVGateway._handshake_cache.clear()
        self.addCleanup(OUMVGateway._handshake_cache.clear)

    def test_handshake_is_memoised_and_reuses_its_session(self):
        calls = []

        def fake(cls, url, method, params=None, timeout=None, token=None):
            calls.append((method, dict(params or {})))
            return {"runtimeInfo": {"name": "t", "version": "1"}, "sessionId": "sess-1"}

        with patch.object(OUMVGateway, "_rpc_call", classmethod(fake)):
            first = OUMVGateway._handshake("http://127.0.0.1:1/rpc", "tok")
            second = OUMVGateway._handshake("http://127.0.0.1:1/rpc", "tok")

        self.assertEqual([c[0] for c in calls], ["oumv/handshake"], "a 5 s scan must not open a session every time")
        self.assertIs(first, second)

    def test_a_local_timeout_sends_oumv_cancel(self):
        cancelled = []

        def timeout(cls, req, url, budget):
            raise OUMVRpcError("timed out", transport="timeout")

        def record(cls, url, request_id, token):
            cancelled.append((url, request_id))

        with patch.object(OUMVGateway, "_rpc_send", classmethod(timeout)):
            with patch.object(OUMVGateway, "_send_cancel", classmethod(record)):
                with self.assertRaises(OUMVRpcError):
                    OUMVGateway._rpc_call("http://127.0.0.1:1/rpc", "oumv/observe", {}, token="tok")

        self.assertEqual(len(cancelled), 1, "a timed-out call must tell the runtime to stop")
        self.assertEqual(cancelled[0][0], "http://127.0.0.1:1/rpc")


class TestOfflineMutateContract(_Base):
    def test_existing_file_requires_expected_version(self):
        self.write("c.py", "z = 1\n")
        with self.offline():
            with self.assertRaises(RuntimeError) as ctx:
                OUMVGateway.mutate(path="c.py", replacement="z = 2\n", workspace_dir=self.ws)
        self.assertIn("VERSION_REQUIRED", str(ctx.exception))
        self.assertIn("-32011", str(ctx.exception))
        self.assertIn(_version("z = 1\n"), str(ctx.exception))

    def test_syntax_runs_before_the_version_check(self):
        """Guard order is syntax (-32002) before expectedVersion/OCC (§3.1 rule 5)."""
        self.write("c.py", "z = 1\n")
        with self.offline():
            with self.assertRaises(RuntimeError) as ctx:
                OUMVGateway.mutate(
                    path="c.py",
                    replacement="def broken(:\n",
                    expected_version="sha256:" + "0" * 64,
                    workspace_dir=self.ws,
                )
        self.assertIn("SYNTAX_ERROR", str(ctx.exception))
        self.assertNotIn("CONFLICT", str(ctx.exception))
        with open(os.path.join(self.ws, "c.py"), "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "z = 1\n")

    def test_expected_version_for_a_missing_file_conflicts(self):
        with self.offline():
            with self.assertRaises(RuntimeError) as ctx:
                OUMVGateway.mutate(path="new.py", replacement="n = 1\n",
                                   expected_version="sha256:" + "0" * 64, workspace_dir=self.ws)
        self.assertIn("CONFLICT", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(self.ws, "new.py")))

    def test_an_offline_edit_invalidates_the_warm_graph(self):
        self.write("graph_target.py", "value = 1\n")
        calls = []
        from tokensafe.graph_engine import GraphEngine
        with patch.object(GraphEngine, "invalidate_paths", classmethod(lambda cls, *a, **k: calls.append(a))), \
             patch.object(GraphEngine, "invalidate", classmethod(lambda cls, *a, **k: calls.append(a))):
            with self.offline():
                OUMVGateway.mutate(
                    path="graph_target.py",
                    replacement="value = 2\n",
                    expected_version=_version("value = 1\n"),
                    workspace_dir=self.ws,
                )
        self.assertTrue(calls, "a successful write must invalidate the cached graph")

    def test_new_file_gets_ordinary_permissions(self):
        with self.offline():
            OUMVGateway.mutate(path="pkg/new.py", replacement="n = 1\n", workspace_dir=self.ws)
        mode = os.stat(os.path.join(self.ws, "pkg", "new.py")).st_mode & 0o777
        self.assertEqual(mode, 0o644)

    def test_non_utf8_symbol_edit_is_refused(self):
        raw = "# Комментарий\ndef a():\n    return 1\n\ndef b():\n    return 'Привет'\n".encode("cp1251")
        path = self.write("legacy.py", raw, mode="wb")
        version = "sha256:" + hashlib.sha256(raw).hexdigest()
        with self.offline():
            with self.assertRaises(RuntimeError) as ctx:
                OUMVGateway.mutate(path="legacy.py", symbol="a", replacement="def a():\n    return 2\n",
                                   expected_version=version, workspace_dir=self.ws)
        self.assertIn("ENCODING_UNSUPPORTED", str(ctx.exception))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), raw)

    def test_backups_of_same_named_files_stay_separate(self):
        backups = []
        with self.offline():
            for d in ("a", "b"):
                self.write(f"{d}/index.py", f"x = '{d}'\n")
                res = OUMVGateway.mutate(path=f"{d}/index.py", replacement=f"x = '{d}2'\n",
                                         expected_version=_version(f"x = '{d}'\n"), workspace_dir=self.ws)
                backups.append(os.path.basename(res["backupPath"]))
        stems = {name.split("_", 1)[1] for name in backups}
        self.assertEqual(len(stems), 2, backups)

    def test_a_write_during_the_syntax_check_is_not_overwritten(self):
        path = self.write("d.py", "w = 1\n")
        from tokensafe import syntax_guard

        real = syntax_guard.check_syntax

        def racing_check(file_path, content):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("w = 'concurrent'\n")
            return real(file_path, content)

        with self.offline(), patch.object(syntax_guard, "check_syntax", racing_check):
            with self.assertRaises(RuntimeError) as ctx:
                OUMVGateway.mutate(path="d.py", replacement="w = 2\n",
                                   expected_version=_version("w = 1\n"), workspace_dir=self.ws)
        self.assertIn("changed while the edit was being checked", str(ctx.exception))
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "w = 'concurrent'\n")


class TestRuntimeErrorsAreVisible(_Base):
    def test_observe_static_fallback_carries_the_runtime_error(self):
        self.write("e.py", "def f():\n    return 1\n")
        st = OUMVGateway._state_for(self.ws)
        st.update({"be": {"kind": "backend", "url": "http://127.0.0.1:5998/rpc"}, "last_scan": time.time()})
        OUMVGateway._port_liveness[("127.0.0.1", 5998)] = (9999999999.0, True)
        err = OUMVRpcError("JSON-RPC error (-32003): session token rejected", code=-32003)
        with patch.object(OUMVGateway, "_rpc_call", side_effect=err):
            res = OUMVGateway.observe(level="L1", target="e.py", runtime="backend", workspace_dir=self.ws)
        self.assertEqual(res["runtimeError"]["code"], -32003)

    def test_absolute_component_path_routes_to_the_frontend(self):
        st = OUMVGateway._state_for(self.ws)
        st.update({"fe": {"url": "http://127.0.0.1:5997/fe"}, "be": {"url": "http://127.0.0.1:5996/be"},
                   "last_scan": time.time()})
        for port in (5997, 5996):
            OUMVGateway._port_liveness[("127.0.0.1", port)] = (9999999999.0, True)
        url = OUMVGateway._resolve_client_url(target="/abs/src/App.tsx", workspace_dir=self.ws)
        self.assertEqual(url, "http://127.0.0.1:5997/fe")


if __name__ == "__main__":
    unittest.main()
