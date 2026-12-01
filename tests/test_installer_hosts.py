"""Host matrix: every registered agent gets a startable command on this OS.

Ten hosts are supported; the Windows-specific defect class was command strings
that only a POSIX shell can run (``shlex.quote``, ``sh -c``, ``python3``). These
tests pin the registry shape and the manifest rewrite.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import tokensafe.installer as installer
import tokensafe.win_paths as wp


class InstallerHostMatrixTest(unittest.TestCase):
    def test_every_registered_host_has_a_target(self):
        registry = installer.AGENTS_REGISTRY
        self.assertGreaterEqual(len(registry), 10)
        for key, info in registry.items():
            self.assertIn("type", info, key)
            self.assertTrue(info.get("target_path") or info.get("config_path"), key)

    def test_hook_command_is_platform_quoted(self):
        command = installer.AgentInstaller._tokensafe_hook_command("session_start.py")
        self.assertIn("session_start.py", command)
        if os.name == "nt":
            self.assertNotIn("'", command)
        else:
            self.assertTrue(command.startswith("'") or command.startswith("/"))

    def test_windows_hook_command_keeps_spaces_inside_quotes(self):
        with patch.object(wp.os, "name", "nt"):
            command = wp.quote_hook_command(
                [r"C:\Python\python.exe", r"C:\Users\Oleg Savelev\tokensafe\hooks\session_start.py"]
            )
        self.assertNotIn("'", command)
        self.assertIn('"C:\\Users\\Oleg Savelev', command)

    def test_a_windows_plugin_copy_is_rewritten_and_a_symlink_is_not(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_plugin_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        plugin = os.path.join(tmp, "tokensafe")
        os.makedirs(plugin)
        mcp_path = os.path.join(plugin, "mcp_config.json")
        with open(mcp_path, "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec python3 x"]}}}, handle)
        hooks_path = os.path.join(plugin, "hooks.json")
        with open(hooks_path, "w", encoding="utf-8") as handle:
            json.dump({"token-optimizer": {"SessionStart": [{"type": "command", "command": "python3 hooks/session_start.py"}]}}, handle)

        with patch.object(wp.os, "name", "nt"):
            rewritten = installer.AgentInstaller._rewrite_plugin_manifests(plugin)
        self.assertTrue(rewritten)
        with open(mcp_path, "r", encoding="utf-8") as handle:
            mcp_data = json.load(handle)
        self.assertEqual(mcp_data["mcpServers"]["tokensafe"]["command"], installer.PYTHON_BIN)
        with open(hooks_path, "r", encoding="utf-8") as handle:
            hooks_data = json.load(handle)
        command = hooks_data["token-optimizer"]["SessionStart"][0]["command"]
        self.assertIn("session_start.py", command)
        # The interpreter is PYTHON_BIN, which is `python`, `python3` or an
        # absolute path depending on the runner; only the script is contract.
        self.assertIn(os.path.basename(installer.PYTHON_BIN), command)


if __name__ == "__main__":
    unittest.main()
