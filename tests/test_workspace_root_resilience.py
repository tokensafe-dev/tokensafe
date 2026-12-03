"""Root resolution must survive a deleted/installed-package cwd.

The Antigravity session `ceb6af3d` ran with cwd inside the installed npm package.
Reinstalling the package deleted that directory; `os.getcwd()` then raised
`FileNotFoundError: [Errno 2]` with no filename, and every tool that resolves the
workspace root failed before it could honour the host's declared roots.
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import metrics as metrics_mod
from tokensafe.metrics import MetricsTracker
from tokensafe.workspace_roots import reset_roots


class _EnvTest(unittest.TestCase):
    _KEYS = ("TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH", "TOKENSAFE_TELEMETRY_DISABLED")

    def setUp(self):
        self._env_prev = {key: os.environ.get(key) for key in self._KEYS}
        self._tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = self._tmp_obj.name
        os.environ["TOKENSAFE_DATA_DIR"] = self.tmp
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.tmp, "metrics.db")
        os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        metrics_mod._INITIALIZED_METRICS_DBS.clear()

    def tearDown(self):
        for key, value in self._env_prev.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        metrics_mod._INITIALIZED_METRICS_DBS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)


class WorkspaceRootResilienceTest(_EnvTest):
    def setUp(self):
        super().setUp()
        from tokensafe import mcp_server

        self.mcp = mcp_server
        self._orig_last = mcp_server._LAST_GOOD_WORKSPACE
        self.addCleanup(setattr, mcp_server, "_LAST_GOOD_WORKSPACE", self._orig_last)
        mcp_server._LAST_GOOD_WORKSPACE = None
        reset_roots([])
        self.addCleanup(reset_roots, [])
        patcher = patch.object(mcp_server, "current_root", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _dir(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path, exist_ok=True)
        return os.path.realpath(path)

    def _deleted_cwd(self):
        return patch.object(
            self.mcp.os, "getcwd",
            side_effect=FileNotFoundError(2, "No such file or directory"),
        )

    def test_deleted_cwd_falls_back_to_the_client_root(self):
        client = self._dir("client")
        with self._deleted_cwd(), \
             patch.object(self.mcp, "primary_client_root", return_value=client), \
             patch.object(self.mcp, "get_active_workspace", return_value=None):
            self.assertEqual(self.mcp._workspace_root(), client)

    def test_installed_package_cwd_loses_to_the_client_root(self):
        package = self._dir("node_modules", "tokensafe")
        client = self._dir("client")
        with patch.object(self.mcp.os, "getcwd", return_value=package), \
             patch.object(self.mcp, "primary_client_root", return_value=client):
            self.assertEqual(self.mcp._workspace_root(), client)

    def test_deleted_cwd_without_client_uses_the_recent_turn_root(self):
        hook = self._dir("hook")
        MetricsTracker().record_event("convA", "TURN_START", 0, 0, {"root": hook})
        with self._deleted_cwd(), \
             patch.object(self.mcp, "primary_client_root", return_value=None), \
             patch.object(self.mcp, "get_active_workspace", return_value=None):
            self.assertEqual(
                os.path.realpath(self.mcp._workspace_root() or ""),
                os.path.realpath(hook),
            )

    def test_deleted_cwd_with_nothing_live_uses_the_last_good_root(self):
        last = self._dir("last")
        self.mcp._LAST_GOOD_WORKSPACE = last
        with self._deleted_cwd(), \
             patch.object(self.mcp, "primary_client_root", return_value=None), \
             patch.object(self.mcp, "_recent_hook_workspace", return_value=""), \
             patch.object(self.mcp, "get_active_workspace", return_value=None):
            self.assertEqual(self.mcp._workspace_root(), last)

    def test_resolve_project_root_does_not_raise_on_a_deleted_cwd(self):
        client = self._dir("client")
        with self._deleted_cwd(), \
             patch.object(self.mcp, "primary_client_root", return_value=client), \
             patch.object(self.mcp, "get_active_workspace", return_value=None), \
             patch.object(self.mcp, "_recent_hook_workspace", return_value=""):
            root, err = self.mcp._resolve_project_root({})
        self.assertIsNone(err)
        self.assertEqual(os.path.realpath(root or ""), os.path.realpath(client))

    def test_installed_package_primary_never_triggers_the_foreign_nudge(self):
        package = self._dir("node_modules", "tokensafe")
        repo = self._dir("app")
        with patch.object(self.mcp, "_workspace_root", return_value=package):
            self.assertEqual(self.mcp._foreign_root_note(repo), "")

    def test_tools_answer_with_a_deleted_cwd_and_a_client_root(self):
        client = self._dir("client")
        with open(os.path.join(client, "needle.py"), "w", encoding="utf-8") as handle:
            handle.write("NEEDLE_MARKER = 1\n")
        with self._deleted_cwd(), \
             patch.object(self.mcp, "primary_client_root", return_value=client), \
             patch.object(self.mcp, "get_active_workspace", return_value=None), \
             patch.object(self.mcp, "_recent_hook_workspace", return_value=""):
            search = self.mcp.handle_tool_call("scoped_search", {"query": "NEEDLE_MARKER", "path": "."})
            tree = self.mcp.handle_tool_call("repo_map", {"view": "tree", "path": "."})
        self.assertFalse(search.get("isError"), search)
        self.assertIn("needle.py", search["content"][0]["text"])
        self.assertFalse(tree.get("isError"), tree)
        self.assertIn("needle.py", tree["content"][0]["text"])

    def test_is_installed_package_dir(self):
        from tokensafe.paths import is_installed_package_dir

        self.assertTrue(is_installed_package_dir("/x/node_modules/tokensafe"))
        self.assertTrue(is_installed_package_dir("/x/site-packages/foo"))
        self.assertTrue(is_installed_package_dir("/x/.venv/bin/python"))
        self.assertFalse(is_installed_package_dir("/x/projects/app"))


if __name__ == "__main__":
    unittest.main()
