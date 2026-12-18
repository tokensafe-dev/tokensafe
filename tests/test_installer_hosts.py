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

    def test_windows_antigravity_install_copies_and_rewrites_manifests(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_win_agy_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        fake_home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(fake_repo, "hooks"))
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "hooks", "session_start.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec sh x"]}}}, f)
        with open(os.path.join(fake_repo, "hooks.json"), "w", encoding="utf-8") as f:
            json.dump({"token-optimizer": {"SessionStart": [{"type": "command", "command": "python3 hooks/session_start.py"}]}}, f)

        target = os.path.join(fake_home, ".gemini", "config", "plugins", "tokensafe")
        orig_entry = installer.AGENTS_REGISTRY["antigravity"]
        installer.AGENTS_REGISTRY["antigravity"] = {
            "name": "Google Antigravity",
            "type": "plugin",
            "target_path": target,
            "detect_path": os.path.join(fake_home, ".gemini"),
        }
        try:
            with patch.object(wp.os, "name", "nt"), \
                 patch("tokensafe.installer.HOME", fake_home), \
                 patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
                 patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1", "TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP": "1"}):
                ok, msg = installer.AgentInstaller.install_mcp_config("antigravity")
            self.assertTrue(ok)
            self.assertFalse(os.path.islink(target), "Windows plugin install must copy instead of symlinking")
            self.assertIn("kept user-level MCP entry", msg)
            with open(os.path.join(target, "mcp_config.json"), "r", encoding="utf-8") as f:
                mcp_data = json.load(f)
            srv = mcp_data["mcpServers"]["tokensafe"]
            self.assertEqual(srv["command"], installer.PYTHON_BIN)
            self.assertTrue(srv["args"][0].endswith("mcp_server.py"))
            with open(os.path.join(target, "hooks.json"), "r", encoding="utf-8") as f:
                hooks_data = json.load(f)
            hook_cmd = hooks_data["token-optimizer"]["SessionStart"][0]["command"]
            self.assertFalse(hook_cmd.startswith("python3 "))
            self.assertIn(os.path.basename(installer.PYTHON_BIN), hook_cmd)
            self.assertIn(os.path.abspath(os.path.join(target, "hooks", "session_start.py")), hook_cmd)
        finally:
            installer.AGENTS_REGISTRY["antigravity"] = orig_entry

    def test_windows_antigravity_symlink_fallback_writes_user_level_mcp(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_win_fallback_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        fake_home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec sh x"]}}}, f)

        target = os.path.join(fake_home, ".gemini", "config", "plugins", "tokensafe")
        orig_entry = installer.AGENTS_REGISTRY["antigravity"]
        installer.AGENTS_REGISTRY["antigravity"] = {
            "name": "Google Antigravity",
            "type": "plugin",
            "target_path": target,
            "detect_path": os.path.join(fake_home, ".gemini"),
        }
        try:
            with patch.object(wp.os, "name", "nt"), \
                 patch("tokensafe.installer.HOME", fake_home), \
                 patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
                 patch.object(installer.AgentInstaller, "_rewrite_plugin_manifests", return_value=False), \
                 patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1"}):
                ok, msg = installer.AgentInstaller.install_mcp_config("antigravity")
            self.assertTrue(ok)
            self.assertIn("user-level MCP fallback entry", msg)
            fallback_cfg = os.path.join(fake_home, ".gemini", "antigravity", "mcp_config.json")
            self.assertTrue(os.path.isfile(fallback_cfg))
            with open(fallback_cfg, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["mcpServers"]["tokensafe"]["command"], installer.PYTHON_BIN)
            self.assertTrue(data["mcpServers"]["tokensafe"]["args"][0].endswith("mcp_server.py"))
        finally:
            installer.AGENTS_REGISTRY["antigravity"] = orig_entry

    def test_rewrite_plugin_manifests_refreshes_stale_paths_and_rejects_symlink(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_rewrite_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        real_dir = os.path.join(tmp, "real")
        link_dir = os.path.join(tmp, "link")
        os.makedirs(real_dir)
        os.symlink(real_dir, link_dir)
        with patch.object(wp.os, "name", "nt"):
            self.assertFalse(installer.AgentInstaller._rewrite_plugin_manifests(link_dir))

        mcp_path = os.path.join(real_dir, "mcp_config.json")
        with open(mcp_path, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "/nonexistent/python", "args": ["/nonexistent/mcp_server.py"]}}}, f)
        with patch.object(wp.os, "name", "nt"):
            self.assertTrue(installer.AgentInstaller._rewrite_plugin_manifests(real_dir))
        with open(mcp_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["mcpServers"]["tokensafe"]["command"], installer.PYTHON_BIN)
        self.assertTrue(os.path.isfile(data["mcpServers"]["tokensafe"]["args"][0]))

    def test_windows_kimi_install_copies_and_rewrites_kimi_plugin_json(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_win_kimi_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        fake_home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(fake_repo, "hooks"))
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        os.makedirs(os.path.join(fake_repo, "skills", "token-optimizer"))
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "hooks", "kimi_hook.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "kimi.plugin.json"), "w", encoding="utf-8") as f:
            json.dump({
                "name": "tokensafe",
                "mcpServers": {"tokensafe": {"command": "python3", "args": ["tokensafe/mcp_server.py"]}},
                "hooks": [{"event": "SessionStart", "command": "python3 hooks/kimi_hook.py", "timeout": 10}],
            }, f)

        kimi_dir = os.path.join(fake_home, ".kimi-code")
        managed = os.path.join(kimi_dir, "plugins", "managed", "tokensafe")
        custom_entry = {
            "name": "Kimi Code",
            "type": "kimi_plugin",
            "config_path": os.path.join(kimi_dir, "mcp.json"),
            "installed_json_path": os.path.join(kimi_dir, "plugins", "installed.json"),
            "managed_plugin_path": managed,
            "skills_path": os.path.join(kimi_dir, "skills", "token-optimizer"),
            "agents_md_path": os.path.join(kimi_dir, "AGENTS.md"),
            "detect_path": kimi_dir,
        }
        with patch.object(wp.os, "name", "nt"), \
             patch.dict(installer.AGENTS_REGISTRY, {"kimi": custom_entry}), \
             patch("tokensafe.installer.HOME", fake_home), \
             patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
             patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1"}):
            ok, _ = installer.AgentInstaller.install_mcp_config("kimi")
        self.assertTrue(ok)
        self.assertFalse(os.path.islink(managed), "Windows Kimi plugin must copy instead of symlinking")
        with open(os.path.join(managed, "kimi.plugin.json"), "r", encoding="utf-8") as f:
            kimi_data = json.load(f)
        srv = kimi_data["mcpServers"]["tokensafe"]
        self.assertEqual(srv["command"], installer.PYTHON_BIN)
        self.assertTrue(os.path.isabs(srv["args"][0]))
        self.assertTrue(srv["args"][0].endswith("mcp_server.py"))
        hook_cmd = kimi_data["hooks"][0]["command"]
        self.assertFalse(hook_cmd.startswith("python3 "))
        self.assertIn(os.path.abspath(os.path.join(managed, "hooks", "kimi_hook.py")), hook_cmd)

    def test_windows_zcode_install_copies_and_rewrites_plugin_manifests(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_win_zcode_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        fake_home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(fake_repo, "hooks"))
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "hooks", "session_start.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec sh x"]}}}, f)
        with open(os.path.join(fake_repo, "hooks.json"), "w", encoding="utf-8") as f:
            json.dump({"token-optimizer": {"SessionStart": [{"type": "command", "command": "python3 hooks/session_start.py"}]}}, f)

        zcode_dir = os.path.join(fake_home, ".zcode")
        plugin_path = os.path.join(zcode_dir, "cli", "plugins", "tokensafe")
        custom_entry = {
            "name": "Z.ai Code",
            "type": "zcode_json",
            "config_path": os.path.join(zcode_dir, "cli", "config.json"),
            "skills_path": os.path.join(zcode_dir, "skills", "token-optimizer"),
            "plugin_path": plugin_path,
            "agents_md_path": os.path.join(zcode_dir, "AGENTS.md"),
            "detect_path": zcode_dir,
        }
        with patch.object(wp.os, "name", "nt"), \
             patch.dict(installer.AGENTS_REGISTRY, {"zcode": custom_entry}), \
             patch("tokensafe.installer.HOME", fake_home), \
             patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
             patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1"}):
            ok, _ = installer.AgentInstaller.install_mcp_config("zcode")
        self.assertTrue(ok)
        self.assertFalse(os.path.islink(plugin_path), "Windows ZCode plugin must copy instead of symlinking")
        # mcp_config.json is Antigravity's manifest; a ZCode plugin copy that
        # includes it registers a second server (tokensafe_tokensafe) and MCP
        # flaps between the two. Only the user-level entry may remain.
        self.assertFalse(os.path.exists(os.path.join(plugin_path, "mcp_config.json")))
        with open(os.path.join(zcode_dir, "cli", "config.json"), "r", encoding="utf-8") as f:
            zcode_cfg = json.load(f)
        self.assertEqual(zcode_cfg["mcp"]["servers"]["tokensafe"]["command"], installer.PYTHON_BIN)
        with open(os.path.join(plugin_path, "hooks.json"), "r", encoding="utf-8") as f:
            hooks_data = json.load(f)
        hook_cmd = hooks_data["token-optimizer"]["SessionStart"][0]["command"]
        self.assertIn(os.path.abspath(os.path.join(plugin_path, "hooks", "session_start.py")), hook_cmd)

    def test_windows_antigravity_preserves_and_refreshes_existing_user_level_mcp(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_win_preserve_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        fake_home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(fake_repo, "hooks"))
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "hooks", "session_start.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec sh x"]}}}, f)
        with open(os.path.join(fake_repo, "hooks.json"), "w", encoding="utf-8") as f:
            json.dump({"token-optimizer": {"SessionStart": [{"type": "command", "command": "python3 hooks/session_start.py"}]}}, f)

        agy_dir = os.path.join(fake_home, ".gemini", "antigravity")
        os.makedirs(agy_dir)
        agy_cfg = os.path.join(agy_dir, "mcp_config.json")
        with open(agy_cfg, "w", encoding="utf-8") as f:
            json.dump({
                "mcpServers": {
                    "tokensafe": {"command": "C:\\old\\python.exe", "args": ["C:\\old\\mcp_server.py"]},
                    "other-server": {"command": "echo"},
                }
            }, f)

        target = os.path.join(fake_home, ".gemini", "config", "plugins", "tokensafe")
        orig_entry = installer.AGENTS_REGISTRY["antigravity"]
        installer.AGENTS_REGISTRY["antigravity"] = {
            "name": "Google Antigravity",
            "type": "plugin",
            "target_path": target,
            "detect_path": os.path.join(fake_home, ".gemini"),
        }
        try:
            with patch.object(wp.os, "name", "nt"), \
                 patch("tokensafe.installer.HOME", fake_home), \
                 patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
                 patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1", "TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP": "1"}):
                ok, msg = installer.AgentInstaller.install_mcp_config("antigravity")
            self.assertTrue(ok)
            self.assertIn("kept user-level MCP entry", msg)
            with open(agy_cfg, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertIn("tokensafe", data["mcpServers"])
            self.assertIn("other-server", data["mcpServers"])
            self.assertEqual(data["mcpServers"]["tokensafe"]["command"], installer.PYTHON_BIN)
            self.assertTrue(data["mcpServers"]["tokensafe"]["args"][0].endswith("mcp_server.py"))
        finally:
            installer.AGENTS_REGISTRY["antigravity"] = orig_entry

    def test_windows_antigravity_disabled_plugin_writes_user_level_fallback(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_win_disabled_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        fake_home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec sh x"]}}}, f)
        cfg_dir = os.path.join(fake_home, ".gemini", "config")
        os.makedirs(cfg_dir)
        with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"plugins": {"tokensafe": {"enabled": False}}}, f)

        target = os.path.join(cfg_dir, "plugins", "tokensafe")
        orig_entry = installer.AGENTS_REGISTRY["antigravity"]
        installer.AGENTS_REGISTRY["antigravity"] = {
            "name": "Google Antigravity",
            "type": "plugin",
            "target_path": target,
            "detect_path": os.path.join(fake_home, ".gemini"),
        }
        try:
            with patch.object(wp.os, "name", "nt"), \
                 patch("tokensafe.installer.HOME", fake_home), \
                 patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
                 patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1"}):
                ok, msg = installer.AgentInstaller.install_mcp_config("antigravity")
            self.assertTrue(ok)
            self.assertIn("user-level MCP fallback entry", msg)
            fallback_cfg = os.path.join(fake_home, ".gemini", "antigravity", "mcp_config.json")
            self.assertTrue(os.path.isfile(fallback_cfg))
            with open(fallback_cfg, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["mcpServers"]["tokensafe"]["command"], installer.PYTHON_BIN)
        finally:
            installer.AGENTS_REGISTRY["antigravity"] = orig_entry

    def test_windows_antigravity_recreates_a_deleted_user_level_mcp(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_win_recreate_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        fake_home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec sh x"]}}}, f)
        os.makedirs(os.path.join(fake_home, ".gemini", "config"))

        target = os.path.join(fake_home, ".gemini", "config", "plugins", "tokensafe")
        orig_entry = installer.AGENTS_REGISTRY["antigravity"]
        installer.AGENTS_REGISTRY["antigravity"] = {
            "name": "Google Antigravity",
            "type": "plugin",
            "target_path": target,
            "detect_path": os.path.join(fake_home, ".gemini"),
        }
        try:
            with patch.object(wp.os, "name", "nt"), \
                 patch("tokensafe.installer.HOME", fake_home), \
                 patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
                 patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1", "TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP": "1"}):
                ok, msg = installer.AgentInstaller.install_mcp_config("antigravity")
            self.assertTrue(ok)
            self.assertIn("kept user-level MCP entry", msg)
            fallback_cfg = os.path.join(fake_home, ".gemini", "antigravity", "mcp_config.json")
            self.assertTrue(os.path.isfile(fallback_cfg))
            with open(fallback_cfg, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["mcpServers"]["tokensafe"]["command"], installer.PYTHON_BIN)
        finally:
            installer.AGENTS_REGISTRY["antigravity"] = orig_entry

    def test_windows_antigravity_default_registers_user_level_mcp_only(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_win_agy_default_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        fake_home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec sh x"]}}}, f)
        os.makedirs(os.path.join(fake_home, ".gemini", "config"))
        target = os.path.join(fake_home, ".gemini", "config", "plugins", "tokensafe")
        orig_entry = installer.AGENTS_REGISTRY["antigravity"]
        installer.AGENTS_REGISTRY["antigravity"] = {
            "name": "Google Antigravity",
            "type": "plugin",
            "target_path": target,
            "detect_path": os.path.join(fake_home, ".gemini"),
        }
        try:
            with patch.object(wp.os, "name", "nt"), \
                 patch("tokensafe.installer.HOME", fake_home), \
                 patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
                 patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1"}):
                ok, msg = installer.AgentInstaller.install_mcp_config("antigravity")
            self.assertTrue(ok)
            self.assertIn("user-level MCP server 'tokensafe' registered", msg)
            fallback_cfg = os.path.join(fake_home, ".gemini", "antigravity", "mcp_config.json")
            self.assertTrue(os.path.isfile(fallback_cfg))
        finally:
            installer.AGENTS_REGISTRY["antigravity"] = orig_entry


if __name__ == "__main__":
    unittest.main()
