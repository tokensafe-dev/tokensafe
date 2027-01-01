"""Install, repair and uninstall against host configs a user already owns."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import installer
from tokensafe.commands.install import handle_init
from tokensafe.environment_auditor import EnvironmentAuditor
from tokensafe.installer import AgentInstaller


class WriterTest(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        for patcher in (
            patch.object(installer, "HOME", self.home),
            patch.dict(os.environ, {"HOME": self.home,
                                    "TOKENSAFE_HOME": os.path.join(self.home, ".tokensafe")}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write(self, rel, data):
        path = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data.encode("utf-8") if isinstance(data, str) else data)
        return path

    def _read(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    # -- JSON -----------------------------------------------------------------

    def test_json_keeps_indent_newline_and_readable_text(self):
        path = self._write("c.json", '{\n    "theme": "тёмная"\n}\n')
        data, _ = AgentInstaller._load_json_with_backup(path)
        data["x"] = 1
        AgentInstaller._atomic_write_json(path, data)
        self.assertEqual(self._read(path).decode("utf-8"), '{\n    "theme": "тёмная",\n    "x": 1\n}\n')

    def test_unchanged_json_is_not_rewritten_or_backed_up(self):
        path = self._write("c.json", '{"a": [1, 2]}')
        data, _ = AgentInstaller._load_json_with_backup(path)
        AgentInstaller._atomic_write_json(path, data)
        self.assertEqual(self._read(path), b'{"a": [1, 2]}')
        self.assertFalse(os.path.exists(path + ".backup"))

    def test_changed_json_is_backed_up_and_bom_is_accepted(self):
        path = self._write("c.json", b'\xef\xbb\xbf{"a": 1}')
        data, err = AgentInstaller._load_json_with_backup(path)
        self.assertIsNone(err)
        data["b"] = "\ud83d"  # a lone surrogate must not abort the write
        AgentInstaller._atomic_write_json(path, data)
        self.assertEqual(json.loads(self._read(path)), {"a": 1, "b": "\ud83d"})
        self.assertEqual(self._read(path + ".backup"), b'\xef\xbb\xbf{"a": 1}')

    def test_team_plugin_keeps_a_settings_file_it_cannot_parse(self):
        broken = '{\n  // comment\n  "permissions": {"deny": ["x"]}\n}\n'
        path = self._write("repo/.claude/settings.json", broken)
        from tokensafe import cli
        with self.assertRaises(SystemExit):
            handle_init("init", ["init", "--team-plugin", os.path.join(self.home, "repo")], cli)
        self.assertEqual(self._read(path).decode("utf-8"), broken)

    # -- markdown rules --------------------------------------------------------

    def test_rule_roundtrip_keeps_crlf_and_blank_lines(self):
        text = "# Rules\r\n\r\n\r\n\r\n```\r\na\r\n\r\n\r\n\r\nb\r\n```\r\n"
        path = self._write("CLAUDE.md", text)
        AgentInstaller._inject_global_rule(path, "rule one")
        AgentInstaller._inject_global_rule(path, "rule two")
        self.assertIn(b"rule two\r\n", self._read(path))
        self.assertTrue(AgentInstaller._remove_global_rule(path))
        self.assertEqual(self._read(path).decode("utf-8"), text)

    def test_a_file_in_another_encoding_is_left_alone(self):
        raw = "# Правила\n".encode("cp1251")
        path = self._write("CLAUDE.md", raw)
        self.assertEqual(AgentInstaller._inject_global_rule(path, "rule"), (False, "unreadable"))
        self.assertEqual(self._read(path), raw)

    def test_uninstall_removes_a_block_that_lost_its_end_tag(self):
        path = self._write("CLAUDE.md", "# Mine\n\n<!-- tokensafe -->\n## TOKENSAFE RULES\n1. a\n\n# Also mine\n")
        self.assertTrue(AgentInstaller._remove_global_rule(path))
        text = self._read(path).decode("utf-8")
        self.assertNotIn("1. a", text)
        self.assertIn("# Mine", text)
        self.assertIn("# Also mine", text)

    # -- hosts -----------------------------------------------------------------

    def test_a_host_without_hooks_is_not_a_failure(self):
        """Six hosts reported `hooks not applicable` as a failure, so every
        repair ended with failures and self-heal never settled."""
        for key in ("codex", "windsurf", "cline", "copilot", "claude_desktop", "grok"):
            self.assertTrue(AgentInstaller.install_hooks_config(key)[0], key)

    def test_gemini_cli_entry_follows_the_install_and_nothing_is_added(self):
        old = os.path.join(self.home, "gone", "tokensafe", "mcp_server.py")
        path = self._write(".gemini/settings.json", json.dumps(
            {"mcpServers": {"tokensafe": {"command": "py", "args": [old], "trust": True}}}))
        with patch("os.path.expanduser", lambda p: p.replace("~", self.home)):
            found = EnvironmentAuditor.audit_mcp_script_paths("1.0.0")
        self.assertEqual([i["type"] for i in found], ["STALE_MCP_PATH"])
        self.assertTrue(AgentInstaller._refresh_gemini_cli_mcp())
        entry = json.loads(self._read(path))["mcpServers"]["tokensafe"]
        self.assertTrue(os.path.isfile(entry["args"][0]))
        self.assertTrue(entry["trust"])
        self.assertFalse(AgentInstaller._refresh_gemini_cli_mcp())

        self._write(".gemini/settings.json", '{"mcpServers": {"mine": {"command": "x"}}}')
        self.assertFalse(AgentInstaller._refresh_gemini_cli_mcp())

    # -- deleted working directory ----------------------------------------------

    @unittest.skipIf(os.name == "nt", "Windows refuses to delete a current directory")
    def test_self_update_runs_in_a_deleted_folder(self):
        gone = tempfile.mkdtemp()
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(gone)
        os.rmdir(gone)
        seen = []
        with patch.object(AgentInstaller, "_find_npm", side_effect=lambda *a, **k: seen.append(os.getcwd())), \
             patch.object(installer.shutil, "which", return_value=None), \
             patch.object(installer.subprocess, "run", side_effect=OSError("no process in this test")), \
             patch.object(AgentInstaller, "_ensure_tokensafe_ui_global", return_value={}), \
             patch.object(AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(AgentInstaller, "restart_mcp_daemons", return_value=0), \
             patch.object(AgentInstaller, "_ensure_proxy_default"), \
             patch.object(AgentInstaller, "maybe_prompt_account_login"), \
             patch("builtins.print"):
            AgentInstaller.self_update()
        self.assertEqual(os.path.realpath(seen[0]), self.home)

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "POSIX permissions")
    def test_an_unwritable_skills_folder_is_a_partial_result(self):
        skills = os.path.join(self.home, ".cursor", "skills")
        os.makedirs(skills)
        os.chmod(skills, 0o500)
        self.addCleanup(os.chmod, skills, 0o700)
        cursor = {key: info for key, info in AgentInstaller.detect_available_agents().items() if key == "cursor"}
        info = dict(cursor["cursor"], installed=True, type="cursor_env",
                    config_path=os.path.join(self.home, ".cursor", "mcp.json"),
                    skills_path=os.path.join(skills, "tokensafe-context"))
        info.pop("extension_path", None)
        info.pop("rules_path", None)
        with patch.object(AgentInstaller, "detect_available_agents", return_value={"cursor": info}), \
             patch.object(installer, "AGENTS_REGISTRY", {"cursor": info}, create=True), \
             patch.object(AgentInstaller, "_install_root"), \
             patch.object(AgentInstaller, "install_hooks_config", return_value=(True, "hooks")), \
             patch.object(AgentInstaller, "_refresh_global_rules", return_value={}):
            result = AgentInstaller.repair_all()
        item = result["agents"]["cursor"]
        self.assertTrue(item["partial"], item)
        self.assertIn("no write permission", item["message"])
        self.assertIn("⚠", AgentInstaller.result_mark(item))
        self.assertEqual(result["failures"], {})  # a permanent cause must not self-heal forever
        types = [issue["type"] for issue in EnvironmentAuditor.audit_wiring()]
        self.assertIn("PARTIAL_WIRING", types)


@unittest.skipIf(os.name == "nt", "POSIX modes and links")
class McpWriterModeTest(unittest.TestCase):
    """`tokensafe mcp wrap/disable` and the duplicate fixer on a private, linked config."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp(prefix="ts_mcp_writer_")
        self.addCleanup(__import__("shutil").rmtree, self.dir, True)

    def _linked(self, name, text):
        real = os.path.join(self.dir, "dotfiles-" + name)
        with open(real, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(real, 0o600)
        link = os.path.join(self.dir, name)
        os.symlink(real, link)
        return link, real

    def _check(self, link, real, needle):
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.stat(real).st_mode & 0o777, 0o600)
        with open(real, encoding="utf-8") as handle:
            self.assertIn(needle, handle.read())

    def test_json_wrap_keeps_mode_and_link(self):
        from tokensafe.mcp_config_manager import MCPConfigManager
        link, real = self._linked("mcp.json", '{"mcpServers": {"db": {"command": "npx", "args": ["db"]}}}')
        self.assertTrue(MCPConfigManager.wrap_server(link, "db"))
        self._check(link, real, "_tokensafe_orig")

    def test_toml_write_keeps_mode_link_and_private_backup(self):
        from tokensafe import toml_mcp_config
        link, real = self._linked("config.toml", '[mcp_servers.db]\ncommand = "npx"\n')
        toml_mcp_config.write_text(link, toml_mcp_config.disable_server_text(toml_mcp_config.read_text(link), "db"))
        self._check(link, real, "tokensafe:disabled")
        self.assertEqual(os.stat(link + ".bak.tokensafe").st_mode & 0o777, 0o600)

    def test_duplicate_fix_keeps_mode_and_link(self):
        from unittest import mock
        from tokensafe import mcp_duplicates
        link, real = self._linked("dup.json", '{"mcpServers": {"db": {"command": "npx"}}}')
        with mock.patch.object(mcp_duplicates, "_record_auto_deduped"):
            ok, message = mcp_duplicates.disable_duplicate({"drop": {"path": link, "name": "db"}})
        self.assertTrue(ok, message)
        self._check(link, real, "disabledMcpServers")

    def test_config_set_keeps_an_unreadable_settings_file(self):
        from unittest import mock
        from tokensafe import config_store
        with mock.patch("tokensafe.paths.resolve_data_dir", return_value=self.dir):
            with open(config_store.config_path(), "w", encoding="utf-8") as handle:
                handle.write('{"a": 1,}')
            key = config_store.CONFIG_KEYS[0]
            config_store.write_config({key: "x"})
            with open(config_store.config_path() + ".unreadable", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), '{"a": 1,}')
            self.assertEqual(config_store.read_config().get(key), "x")


if __name__ == "__main__":
    unittest.main()
