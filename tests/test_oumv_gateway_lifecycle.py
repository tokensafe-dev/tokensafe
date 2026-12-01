"""Runtime lifecycle: a descriptor is evidence only while its endpoint handshakes.

Covers the three cases the audit named: a port that accepts but never answers, two
profiles in one workspace registry, and `doctor --prune` removing only the dead one.
"""

import http.server
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from tokensafe.oumv_gateway import OUMVGateway


class _HandshakeHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - stdlib handler API
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "protocolVersion": "1.8.0",
                "runtimeInfo": {"name": "lifecycle-test", "version": "1.0.0"},
                "capabilities": {},
            },
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class RuntimeLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_lifecycle_")
        self.home = tempfile.mkdtemp(prefix="tokensafe_lifecycle_home_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_HOME": self.home})
        self.env.start()
        self.addCleanup(self.env.stop)

    def _live_url(self) -> str:
        server = http.server.HTTPServer(("127.0.0.1", 0), _HandshakeHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/__oumv/rpc"

    def _silent_url(self) -> str:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        return f"http://127.0.0.1:{listener.getsockname()[1]}/__oumv/rpc"

    def _write_descriptor(self, **profiles) -> str:
        path = OUMVGateway.global_runtime_file(self.ws)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        registry = {"workspaceRoot": os.path.realpath(self.ws), "updatedAt": 0}
        registry.update(profiles)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(registry, handle)
        os.chmod(path, 0o600)
        return path

    def test_a_port_that_accepts_but_never_answers_is_not_live(self):
        self.assertFalse(OUMVGateway._runtime_is_reachable(self._silent_url()))

    def test_two_live_profiles_in_one_registry_are_both_adopted(self):
        self._write_descriptor(
            frontend={"name": "ui", "url": self._live_url(), "workspaceRoot": os.path.realpath(self.ws)},
            backend={"name": "api", "url": self._live_url(), "workspaceRoot": os.path.realpath(self.ws)},
        )
        state = OUMVGateway._state_for(self.ws)
        OUMVGateway._check_workspace_runtime_files(self.ws, state)
        self.assertIsNotNone(state["fe"])
        self.assertIsNotNone(state["be"])

    def test_prune_removes_a_dead_descriptor_and_keeps_a_live_one(self):
        dead = self._write_descriptor(
            backend={"name": "api", "url": self._silent_url(), "workspaceRoot": os.path.realpath(self.ws)}
        )
        self.assertEqual(OUMVGateway.prune_stale_descriptors(self.ws), [dead])
        self.assertFalse(os.path.exists(dead))

        live = self._write_descriptor(
            backend={"name": "api", "url": self._live_url(), "workspaceRoot": os.path.realpath(self.ws)}
        )
        self.assertEqual(OUMVGateway.prune_stale_descriptors(self.ws), [])
        self.assertTrue(os.path.exists(live))


if __name__ == "__main__":
    unittest.main()
