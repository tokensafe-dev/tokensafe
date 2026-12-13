"""Client-declared MCP roots outrank the machine-wide active-workspace marker.

2026-12-01: a TokenSafe MCP server launched by Claude Desktop runs with cwd `/`.
`_workspace_root()` then fell through to ~/.tokensafe/data/.active_workspace,
which the hooks of another, concurrent session had pointed at an unrelated repo
(ton-breach-new). Every scoped_search in the tokensafe-app session printed
"batch root auto-rebased ... (was '.../ton-breach-new')", and relative paths
resolved in the wrong project. The fix asks the client for its roots
(`roots/list`, MCP roots capability) and prefers them over the marker.

The registry tests run against workspace_roots.py. The server tests need the
mcp_server.py change proposed alongside them and are skipped until it lands.
"""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tokensafe import workspace_roots
from tokensafe.workspace_roots import (
    client_roots,
    known_roots,
    primary_client_root,
    reset_roots,
    resolve_input_path,
    roots_from_list_result,
    set_client_roots,
)

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _server_patched() -> bool:
    try:
        from tokensafe import mcp_server
    except Exception:
        return False
    return hasattr(mcp_server, "_request_client_roots") and hasattr(mcp_server, "primary_client_root")


class ClientRootsRegistryTest(unittest.TestCase):
    def setUp(self):
        self.a = os.path.realpath(tempfile.mkdtemp(prefix="ts_client_root_a_"))
        self.b = os.path.realpath(tempfile.mkdtemp(prefix="ts_client_root_b_"))
        for d in (self.a, self.b):
            self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        reset_roots([])
        self.addCleanup(reset_roots, [])

    def test_roots_list_result_parses_file_uris_in_order(self):
        result = {"roots": [
            {"uri": "file://" + self.a.replace(" ", "%20"), "name": "a"},
            {"uri": "file://" + self.b},
            {"uri": "https://example.invalid/not-a-dir"},
            "garbage",
        ]}
        self.assertEqual(roots_from_list_result(result), [self.a, self.b])
        self.assertEqual(roots_from_list_result({"roots": None}), [])
        self.assertEqual(roots_from_list_result(None), [])

    def test_percent_encoded_uri_is_decoded(self):
        spaced = os.path.join(self.a, "my repo")
        os.makedirs(spaced)
        self.assertEqual(roots_from_list_result({"roots": [{"uri": "file://" + spaced.replace(" ", "%20")}]}), [spaced])

    def test_set_client_roots_leads_the_registry_and_replaces_on_update(self):
        reset_roots([self.b])
        self.assertEqual(set_client_roots([{"uri": "file://" + self.a}]), [self.a])
        self.assertEqual(known_roots()[0], self.a)
        self.assertEqual(primary_client_root(), self.a)
        # roots/list_changed: the new answer replaces the old client roots.
        set_client_roots([self.b])
        self.assertEqual(client_roots(), [self.b])
        self.assertEqual(primary_client_root(), self.b)
        set_client_roots([])
        self.assertIsNone(primary_client_root())

    def test_unusable_roots_are_dropped(self):
        self.assertEqual(set_client_roots(["/", "", None, os.path.join(self.a, "missing")]), [])
        self.assertIsNone(primary_client_root())

    def test_a_removed_root_is_not_primary(self):
        set_client_roots([self.a, self.b])
        shutil.rmtree(self.a)
        self.assertEqual(primary_client_root(), self.b)

    def test_reset_roots_clears_client_roots(self):
        set_client_roots([self.a])
        reset_roots([])
        self.assertEqual(client_roots(), [])

    def test_relative_path_resolves_under_client_root(self):
        with open(os.path.join(self.a, "only_here.py"), "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")
        set_client_roots([self.a])
        with mock.patch.object(workspace_roots.os, "getcwd", return_value="/"):
            resolved, meta, err = resolve_input_path("only_here.py")
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.join(self.a, "only_here.py"))
        self.assertEqual(meta["root"], self.a)


@unittest.skipUnless(_server_patched(), "mcp_server.py client-roots patch not applied yet")
class ServerRootPrecedenceTest(unittest.TestCase):
    def setUp(self):
        from tokensafe import mcp_server

        self.mcp = mcp_server
        self.client = os.path.realpath(tempfile.mkdtemp(prefix="ts_client_root_"))
        self.stale = os.path.realpath(tempfile.mkdtemp(prefix="ts_stale_marker_"))
        for d in (self.client, self.stale):
            self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        reset_roots([])
        self.addCleanup(reset_roots, [])

    def _under_gui_host(self):
        """cwd `/` (GUI-spawned server) and a marker owned by another session.

        The hook TURN_START sits *above* the marker in `_workspace_root()`'s
        precedence, and the metrics store this suite runs against holds a live
        turn from the checkout — so whether the marker was reached at all
        depended on which modules ran first. Neutralising that source (and the
        session scope, which outranks everything) is what makes the assertion
        about the marker rather than about module order.
        """
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(self.mcp.os, "getcwd", return_value="/"))
        stack.enter_context(mock.patch.object(self.mcp, "get_active_workspace", return_value=self.stale))
        stack.enter_context(mock.patch.object(self.mcp, "_recent_hook_workspace", return_value=""))
        stack.enter_context(mock.patch.object(self.mcp, "current_root", return_value=None))
        return stack

    def test_client_root_beats_stale_marker(self):
        set_client_roots([self.client])
        with self._under_gui_host():
            self.assertEqual(self.mcp._workspace_root(), self.client)
            self.assertEqual(self.mcp._oumv_default_workspace(), self.client)
            root, err = self.mcp._resolve_project_root({})
        self.assertIsNone(err)
        self.assertEqual(root, self.client)

    def test_marker_is_still_the_last_resort(self):
        with self._under_gui_host():
            self.assertEqual(self.mcp._workspace_root(), self.stale)

    def test_launch_cwd_still_wins_over_client_roots(self):
        set_client_roots([self.client])
        with mock.patch.object(self.mcp, "get_active_workspace", return_value=self.stale):
            # The test process cwd is the repo: a real launch directory.
            self.assertEqual(os.path.realpath(self.mcp._workspace_root()), os.path.realpath(os.getcwd()))

    def test_installed_package_cwd_does_not_win_over_client_roots(self):
        set_client_roots([self.client])
        package = os.path.join(self.client, "node_modules", "tokensafe")
        os.makedirs(package, exist_ok=True)
        with mock.patch.object(self.mcp.os, "getcwd", return_value=package), \
             mock.patch.object(self.mcp, "get_active_workspace", return_value=self.stale):
            self.assertEqual(os.path.realpath(self.mcp._workspace_root()), os.path.realpath(self.client))

    def test_stdio_roundtrip_requests_roots_and_never_answers_the_response(self):
        target = os.path.join(self.client, "pkg")
        os.makedirs(target)
        with open(os.path.join(target, "needle.py"), "w", encoding="utf-8") as handle:
            handle.write("NEEDLE_7731 = 1\n")
        env = dict(os.environ)
        env["PYTHONPATH"] = _REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env.pop("TOKENSAFE_MCP_AUTO_RELOAD", None)
        proc = subprocess.Popen(
            [sys.executable, os.path.join(_REPO_ROOT, "tokensafe", "mcp_server.py")],
            cwd="/", env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        )
        def _stop():
            proc.kill()
            proc.wait(timeout=10)
            proc.stdin.close()
            proc.stdout.close()

        self.addCleanup(_stop)

        def send(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def recv():
            line = proc.stdout.readline()
            self.assertTrue(line, "server closed stdout")
            return json.loads(line)

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {"roots": {"listChanged": True}},
            "clientInfo": {"name": "test-client"}}})
        self.assertEqual(recv()["id"], 1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        request = recv()
        self.assertEqual(request["method"], "roots/list")
        send({"jsonrpc": "2.0", "id": request["id"], "result": {"roots": [{"uri": "file://" + self.client}]}})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "scoped_search", "arguments": {"query": "NEEDLE_7731", "path": "pkg"}}})
        reply = recv()
        # The very next line answers the tool call: the roots response got no reply.
        self.assertEqual(reply.get("id"), 2)
        text = reply["result"]["content"][0]["text"]
        self.assertIn("needle.py", text)
        self.assertNotIn("auto-rebased", text)


if __name__ == "__main__":
    unittest.main()
