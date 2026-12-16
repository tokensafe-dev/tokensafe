"""Tests for Wave 1B OUMV performance, live brief, doctor --check, and OCC compactDiff."""

import hashlib
import http.server
import io
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.oumv_brief import build_brief  # noqa: E402
from tokensafe.oumv_gateway import OUMVGateway, OUMVRpcError, _KEEP_ALIVE_POOL  # noqa: E402


class _ReusableHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _CountingOumvHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    new_connections = 0
    batch_posts = 0
    allow_batch = True
    reject_evil_origin = True
    workspace_root = ""

    def log_message(self, format, *args):  # noqa: A002
        return

    def setup(self):
        super().setup()
        type(self).new_connections += 1

    def do_POST(self):  # noqa: N802
        if self.reject_evil_origin and self.headers.get("Origin") == "http://evil.invalid":
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": 0,
                "error": {"code": -32007, "message": "untrusted origin"},
            }).encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        payload = json.loads(raw.decode("utf-8"))

        def _handle_one(req):
            method = req.get("method")
            rid = req.get("id")
            if method == "oumv/handshake":
                return {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": "1.11.0",
                        "negotiatedVersion": "1.11.0",
                        "sessionId": "sess-keepalive",
                        "runtimeInfo": {
                            "name": "mock-vite",
                            "version": "1.0.0",
                            "workspaceRoot": self.workspace_root,
                        },
                        "capabilities": {
                            "batch": self.allow_batch,
                            "observe": {"levels": ["L0", "surface"]},
                        },
                    },
                }
            if method == "oumv/observe":
                return {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "data": {
                            "route": "/dashboard",
                            "components": [{"name": "AppCard", "mounted": True, "props": {"title": "Live"}}],
                        }
                    },
                }
            return {"jsonrpc": "2.0", "id": rid, "result": {"ok": method}}

        if isinstance(payload, list):
            if not self.allow_batch:
                body = json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "no batch"}}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            type(self).batch_posts += 1
            resp_obj = [_handle_one(item) for item in payload]
        else:
            resp_obj = _handle_one(payload)

        body = json.dumps(resp_obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _mock_server(workspace_root: str, allow_batch: bool = True):
    class Handler(_CountingOumvHandler):
        pass
    Handler.new_connections = 0
    Handler.batch_posts = 0
    Handler.allow_batch = allow_batch
    Handler.workspace_root = workspace_root
    server = _ReusableHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}/__oumv/rpc", Handler
    finally:
        _KEEP_ALIVE_POOL.close_all()
        server.shutdown()
        server.server_close()


class TestOumvGatewayPerf(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        open(os.path.join(self.tmp.name, ".git"), "w").close()
        _KEEP_ALIVE_POOL.close_all()
        with OUMVGateway._states_lock:
            OUMVGateway._workspace_states.clear()
        OUMVGateway._handshake_cache.clear()
        OUMVGateway._port_liveness.clear()

    def tearDown(self):
        _KEEP_ALIVE_POOL.close_all()
        with OUMVGateway._states_lock:
            OUMVGateway._workspace_states.clear()
        OUMVGateway._handshake_cache.clear()
        OUMVGateway._port_liveness.clear()

    def test_keep_alive_reuses_single_socket_and_batching_uses_single_post(self):
        with _mock_server(self.tmp.name, allow_batch=True) as (url, Handler):
            hs = OUMVGateway._handshake(url)
            self.assertIsNotNone(hs)
            r1 = OUMVGateway._rpc_call(url, "oumv/observe", {"level": "surface"})
            r2 = OUMVGateway._rpc_call(url, "oumv/observe", {"level": "surface"})
            self.assertIn("data", r1)
            self.assertIn("data", r2)
            # All 3 calls shared 1 persistent HTTP/1.1 connection
            self.assertEqual(Handler.new_connections, 1)

            with OUMVGateway._states_lock:
                st = OUMVGateway._workspace_states[OUMVGateway._ws_key(self.tmp.name)] = {
                    "fe": {"url": url, "source": "descriptor", "healthy": True},
                    "be": None,
                    "last_scan": 9e12,
                }
                _ = st
            batch_res = OUMVGateway.call_rpc_batch(
                [("oumv/observe", {"level": "surface"}), ("oumv/ping", {})],
                runtime="frontend",
                workspace_dir=self.tmp.name,
            )
            self.assertEqual(len(batch_res), 2)
            self.assertEqual(Handler.batch_posts, 1)
            self.assertEqual(batch_res[1]["ok"], "oumv/ping")

    def test_tcp_precheck_skips_closed_ports(self):
        closed_url = "http://127.0.0.1:65431/__oumv/rpc"
        with patch.object(OUMVGateway, "_is_port_open", return_value=False) as mock_port:
            found = OUMVGateway._probe_candidates([closed_url], "frontend", self.tmp.name)
        self.assertIsNone(found)
        mock_port.assert_called_once()

    def test_live_oumv_brief_enriches_and_falls_back_cleanly(self):
        src_dir = os.path.join(self.tmp.name, "src")
        os.makedirs(src_dir, exist_ok=True)
        comp = os.path.join(src_dir, "AppCard.tsx")
        with open(comp, "w", encoding="utf-8") as fh:
            fh.write("export function AppCard(props: { title: string }) { return null; }\n")

        with _mock_server(self.tmp.name) as (url, _Handler):
            with OUMVGateway._states_lock:
                OUMVGateway._workspace_states[OUMVGateway._ws_key(self.tmp.name)] = {
                    "fe": {"url": url, "source": "descriptor", "healthy": True},
                    "be": None,
                    "last_scan": 9e12,
                }
            with patch.object(OUMVGateway, "get_live_ports", return_value=[url]):
                brief = build_brief(self.tmp.name, "src/AppCard.tsx")
            self.assertEqual(brief["runtime"], "LIVE")
            self.assertEqual(brief["evidence"]["provenance"], "hybrid")
            self.assertEqual(brief["live"]["mounted"], True)
            self.assertEqual(brief["live"]["renderedRoute"], "/dashboard")

            with patch.object(OUMVGateway, "get_live_ports", return_value=[url]), \
                 patch.object(OUMVGateway, "_rpc_call", side_effect=OUMVRpcError("timed out", transport="timeout")):
                fallback = build_brief(self.tmp.name, "src/AppCard.tsx")
            self.assertEqual(fallback["runtime"], "LIVE")
            self.assertTrue(fallback["targetResolved"])
            self.assertEqual(fallback["evidence"]["liveSkippedReason"], "OUMVRpcError")

    def test_occ_conflict_includes_changed_lines_and_compact_diff(self):
        fpath = os.path.join(self.tmp.name, "mod.py")
        with open(fpath, "w", encoding="utf-8") as fh:
            fh.write("def foo():\n    return 1\n")
        with patch.object(OUMVGateway, "get_endpoints", return_value=(None, None)):
            with self.assertRaises(OUMVRpcError) as ctx:
                OUMVGateway.mutate(
                    "mod.py",
                    symbol="foo",
                    replacement="def foo():\n    return 2\n",
                    expected_version="sha256:" + "0" * 64,
                    workspace_dir=self.tmp.name,
                )
        err = ctx.exception
        self.assertEqual(err.code, -32001)
        self.assertIsNotNone(err.data)
        self.assertIn("currentVersion", err.data)
        self.assertTrue(err.data["changedLines"])
        self.assertIn("-    return 1", err.data["compactDiff"])
        self.assertIn("+    return 2", err.data["compactDiff"])

    def test_oumv_doctor_check_flag_validates_live_origin_and_workspace(self):
        with open(os.path.join(self.tmp.name, "package.json"), "w", encoding="utf-8") as fh:
            json.dump({"dependencies": {"react": "^18.3.1", "vite": "^5.4.0"}}, fh)
        with _mock_server(self.tmp.name) as (url, _Handler):
            data_home = os.path.join(self.tmp.name, ".thome")
            os.makedirs(os.path.join(data_home, "runtimes"), exist_ok=True)
            with patch.dict(os.environ, {"TOKENSAFE_HOME": data_home}):
                gfile = OUMVGateway.global_runtime_file(self.tmp.name)
                os.makedirs(os.path.dirname(gfile), exist_ok=True)
                with open(gfile, "w", encoding="utf-8") as fh:
                    json.dump({
                        "workspace": self.tmp.name,
                        "frontend": {"url": url, "pid": os.getpid()},
                    }, fh)
                os.chmod(gfile, 0o600)
                from tokensafe.cli import main as cli_main
                buf = io.StringIO()
                with patch("sys.argv", ["tokensafe", "oumv", "doctor", "--check", "--json", "--workspace-dir", self.tmp.name]), \
                     patch("sys.stdout", buf), \
                     patch("tokensafe.retrofit._adapter_presence", return_value={"installed": True, "evidence": "ok"}):
                    try:
                        cli_main()
                        code = 0
                    except SystemExit as ex:
                        code = int(ex.code or 0)
                parsed = json.loads(buf.getvalue())
                self.assertEqual(code, 0, parsed)
                self.assertTrue(parsed["checks_passed"])
                self.assertEqual(parsed["deep_check"]["origin_guard"]["frontend"], "pass")


if __name__ == "__main__":
    unittest.main()
