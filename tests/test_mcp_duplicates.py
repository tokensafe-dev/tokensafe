"""Duplicate MCP registrations for one host: report, disable, dry-run.

The same server launched twice (user config + plugin manifest, or two config
files of one host) is hygiene, not token savings: the schema is paid once
either way, but the mount is doubled and one disable click becomes a no-op.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import mcp_duplicates
from tokensafe.environment_auditor import EnvironmentAuditor


def _src(host, name, path, kind="config", cfg=None, raw_name=None):
    item = {"host": host, "name": name, "path": path, "kind": kind,
            "cfg": cfg or {"command": "/usr/bin/python3", "args": ["/app/server.py"]}}
    if raw_name:
        item["raw_name"] = raw_name
    return item


class FindDuplicatesTest(unittest.TestCase):
    def test_antigravity_plugin_plus_user_level_is_a_duplicate(self):
        srcs = [
            _src("Antigravity", "tokensafe", "/home/u/.gemini/antigravity/mcp_config.json"),
            _src("Antigravity", "tokensafe_tokensafe",
                 "/home/u/.gemini/config/plugins/tokensafe/mcp_config.json",
                 kind="plugin", raw_name="tokensafe",
                 cfg={"command": "sh", "args": ["-c", "x"]}),
        ]
        dups = mcp_duplicates.find_duplicates(srcs)
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0]["name"], "tokensafe")
        # `tokensafe` in user config is canonical; the plugin copy has to go
        self.assertEqual(dups[0]["drop"]["kind"], "plugin")
        self.assertIn("disable the 'tokensafe' plugin", dups[0]["remedy"])

    def test_same_command_under_two_names_is_a_duplicate(self):
        cfg = {"command": "/usr/bin/python3", "args": ["/app/docs_server.py"]}
        srcs = [
            _src("Antigravity", "docs", "/home/u/.gemini/antigravity/mcp_config.json", cfg=cfg),
            _src("Antigravity", "documents_docs",
                 "/home/u/.gemini/config/plugins/documents/mcp_config.json",
                 kind="plugin", raw_name="docs", cfg=cfg),
        ]
        dups = mcp_duplicates.find_duplicates(srcs)
        self.assertEqual(len(dups), 1)
        # a non-tokensafe plugin duplicate drops the reversible config copy
        self.assertEqual(dups[0]["drop"]["kind"], "config")

    def test_two_antigravity_config_files_keep_the_documented_one(self):
        cfg = {"command": "node", "args": ["srv.js"]}
        srcs = [
            _src("Antigravity", "db", "/home/u/.gemini/config/mcp_config.json", cfg=cfg),
            _src("Antigravity", "db", "/home/u/.gemini/antigravity/mcp_config.json", cfg=cfg),
        ]
        dups = mcp_duplicates.find_duplicates(srcs)
        self.assertEqual(len(dups), 1)
        self.assertTrue(dups[0]["keep"]["path"].endswith(".gemini/config/mcp_config.json"))
        self.assertTrue(dups[0]["drop"]["path"].endswith(".gemini/antigravity/mcp_config.json"))

    def test_different_hosts_are_not_duplicates(self):
        srcs = [
            _src("Cursor", "db", "/home/u/.cursor/mcp.json"),
            _src("Claude Code", "db", "/home/u/.claude.json"),
        ]
        self.assertEqual(mcp_duplicates.find_duplicates(srcs), [])

    def test_format_names_the_owners_and_the_remedy(self):
        srcs = [
            _src("Antigravity", "db", "/home/u/.gemini/config/mcp_config.json"),
            _src("Antigravity", "db", "/home/u/.gemini/antigravity/mcp_config.json"),
        ]
        text = mcp_duplicates.format_duplicates(mcp_duplicates.find_duplicates(srcs))
        self.assertIn("Antigravity: 'db' declared by", text)
        self.assertIn("Hygiene, not savings", text)
        self.assertIn("disabledMcpServers", text)


class DisableDuplicateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_dups_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    def test_moves_config_entry_to_disabled_with_backup(self):
        cfg_path = os.path.join(self.tmp, "mcp_config.json")
        self._write(cfg_path, {"mcpServers": {"db": {"command": "node"}, "other": {"command": "x"}}})
        dup = {"host": "Antigravity", "name": "db",
               "drop": _src("Antigravity", "db", cfg_path)}
        ok, msg = mcp_duplicates.disable_duplicate(dup)
        self.assertTrue(ok, msg)
        with open(cfg_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertNotIn("db", data["mcpServers"])
        self.assertIn("db", data["disabledMcpServers"])
        self.assertIn("other", data["mcpServers"])
        self.assertTrue(os.path.isfile(cfg_path + ".backup"))

    def test_dry_run_writes_nothing(self):
        cfg_path = os.path.join(self.tmp, "mcp_config.json")
        self._write(cfg_path, {"mcpServers": {"db": {"command": "node"}}})
        dup = {"host": "Antigravity", "name": "db", "drop": _src("Antigravity", "db", cfg_path)}
        ok, msg = mcp_duplicates.disable_duplicate(dup, dry_run=True)
        self.assertTrue(ok)
        self.assertTrue(msg.startswith("[dry-run]"))
        with open(cfg_path, "r", encoding="utf-8") as handle:
            self.assertIn("db", json.load(handle)["mcpServers"])
        self.assertFalse(os.path.exists(cfg_path + ".backup"))

    def test_plugin_manifest_is_renamed_not_deleted(self):
        plugin_cfg = os.path.join(self.tmp, "plugins", "docs", "mcp_config.json")
        self._write(plugin_cfg, {"mcpServers": {"docs": {"command": "python3"}}})
        dup = {"host": "Antigravity", "name": "docs",
               "drop": _src("Antigravity", "docs_docs", plugin_cfg, kind="plugin", raw_name="docs")}
        ok, msg = mcp_duplicates.disable_duplicate(dup)
        self.assertTrue(ok, msg)
        self.assertFalse(os.path.exists(plugin_cfg))
        self.assertTrue(any(n.startswith("mcp_config.json.disabled-")
                            for n in os.listdir(os.path.dirname(plugin_cfg))))

    def test_nested_zcode_layout_uses_disabled_servers(self):
        cfg_path = os.path.join(self.tmp, "config.json")
        self._write(cfg_path, {"mcp": {"servers": {"tokensafe": {"command": "python3"}}}})
        dup = {"host": "ZCode", "name": "tokensafe",
               "drop": _src("ZCode", "tokensafe", cfg_path)}
        ok, msg = mcp_duplicates.disable_duplicate(dup)
        self.assertTrue(ok, msg)
        with open(cfg_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertNotIn("tokensafe", data["mcp"]["servers"])
        self.assertIn("tokensafe", data["mcp"]["disabledServers"])

    def test_toml_config_is_reported_not_rewritten(self):
        toml_path = os.path.join(self.tmp, "config.toml")
        with open(toml_path, "w", encoding="utf-8") as handle:
            handle.write("[mcp_servers.db]\ncommand = 'node'\n")
        dup = {"host": "Codex CLI", "name": "db", "drop": _src("Codex CLI", "db", toml_path)}
        ok, msg = mcp_duplicates.disable_duplicate(dup)
        self.assertFalse(ok)
        self.assertIn("TOML", msg)


class AutoFixDryRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_dups_fix_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_doctor_fix_dry_run_never_writes(self):
        cfg_path = os.path.join(self.tmp, "mcp_config.json")
        with open(cfg_path, "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {"db": {"command": "node"}}}, handle)
        dup = {"host": "Antigravity", "name": "db", "drop": _src("Antigravity", "db", cfg_path)}
        with patch.object(EnvironmentAuditor, "duplicate_mcp_servers", return_value=[dup]):
            res = EnvironmentAuditor.auto_fix(workspace_root=self.tmp, dry_run=True)
        self.assertTrue(res.get("dry_run"))
        self.assertTrue(any(item.startswith("[dry-run]") for item in res["fixed"]))
        with open(cfg_path, "r", encoding="utf-8") as handle:
            self.assertIn("db", json.load(handle)["mcpServers"])


class RegistrationSourcesTest(unittest.TestCase):
    def test_plugin_sources_carry_the_mounted_and_raw_name(self):
        tmp = tempfile.mkdtemp(prefix="ts_src_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        plugins = os.path.join(tmp, "plugins")
        os.makedirs(os.path.join(plugins, "docs"))
        with open(os.path.join(plugins, "docs", "mcp_config.json"), "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {"viewer": {"command": "node", "args": ["a.js"]}}}, handle)
        with patch.object(EnvironmentAuditor, "get_config_files", return_value=[]), \
             patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=plugins), \
             patch.object(EnvironmentAuditor, "_get_disabled_plugin_names", return_value=set()):
            sources = [s for s in EnvironmentAuditor.mcp_registration_sources()
                       if s["host"] == "Antigravity"]
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["name"], "docs_viewer")
        self.assertEqual(sources[0]["raw_name"], "viewer")
        self.assertEqual(sources[0]["kind"], "plugin")


if __name__ == "__main__":
    unittest.main()
