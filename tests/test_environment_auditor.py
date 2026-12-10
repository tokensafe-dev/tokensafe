import unittest
import tempfile
import json
import os
import shutil
import sys
import time
from unittest.mock import patch
from tokensafe.environment_auditor import EnvironmentAuditor, RULE_FILE_LIMIT_BYTES
from tokensafe.burn_monitor import (
    collect_live_burn_snapshot,
    evaluate_burn_warnings,
    group_tool_schemas,
    tool_schema_owner,
)
from tokensafe import toml_mcp_config as toml_mcp

class TestEnvironmentAuditor(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.temp_dir.name, "mcp_config.json")
        self.schemas_dir = os.path.join(self.temp_dir.name, "mcp")
        os.makedirs(self.schemas_dir, exist_ok=True)

        # Create sample config
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump({
                "mcpServers": {
                    "test_server": {"command": "echo"},
                    "bloated_server": {"command": "echo"}
                }
            }, f)

        # Create schema dirs
        ts_dir = os.path.join(self.schemas_dir, "test_server")
        os.makedirs(ts_dir, exist_ok=True)
        for i in range(5):
            with open(os.path.join(ts_dir, f"tool_{i}.json"), "w") as f:
                f.write("{}")

        bloat_dir = os.path.join(self.schemas_dir, "bloated_server")
        os.makedirs(bloat_dir, exist_ok=True)
        for i in range(50):
            with open(os.path.join(bloat_dir, f"tool_{i}.json"), "w") as f:
                f.write("{}")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_audit_detects_bloat(self):
        with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[self.config_path]), \
             patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=self.schemas_dir), \
             patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]):
            report = EnvironmentAuditor.audit()
            self.assertTrue(report["has_critical_bloat"])
            self.assertEqual(len(report["bloated_servers"]), 1)
            self.assertEqual(report["bloated_servers"][0]["name"], "bloated_server")
            self.assertEqual(report["bloated_servers"][0]["tool_count"], 50)

    def test_bloat_warning(self):
        with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[self.config_path]), \
             patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=self.schemas_dir), \
             patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]):
            warning = EnvironmentAuditor.get_bloat_warning()
            self.assertIsNotNone(warning)
            self.assertIn("bloated_server", warning)
            self.assertIn("50 tools", warning)

    def test_disable_and_enable_mcp(self):
        with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[self.config_path]), \
             patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=self.schemas_dir):
            # Disable
            res = EnvironmentAuditor.disable_mcp("bloated_server")
            self.assertTrue(res["success"])

            with open(self.config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self.assertNotIn("bloated_server", cfg["mcpServers"])
            self.assertIn("bloated_server", cfg["disabledMcpServers"])
            self.assertTrue(os.path.isdir(os.path.join(self.schemas_dir, "bloated_server.disabled")))

            # Enable back
            res_en = EnvironmentAuditor.enable_mcp("bloated_server")
            self.assertTrue(res_en["success"])

            with open(self.config_path, "r", encoding="utf-8") as f:
                cfg_en = json.load(f)
            self.assertIn("bloated_server", cfg_en["mcpServers"])
            self.assertNotIn("bloated_server", cfg_en.get("disabledMcpServers", {}))
            self.assertTrue(os.path.isdir(os.path.join(self.schemas_dir, "bloated_server")))

class TestConfiguredServersMergeAndDisabledPlugins(unittest.TestCase):
    def _make_plugin(self, plugins_dir, name, server_name, manifest=None):
        d = os.path.join(plugins_dir, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {server_name: {"command": "echo"}}}, f)
        if manifest is not None:
            with open(os.path.join(d, "plugin.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f)

    def test_disabled_plugins_are_not_audited(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugins = os.path.join(tmp, "plugins")
            self._make_plugin(plugins, "good", "good_server")
            self._make_plugin(plugins, "bad1", "bad1_server", manifest={"disabled": True})
            self._make_plugin(plugins, "bad2", "bad2_server")
            state_path = os.path.join(tmp, "config.json")
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"plugins": {"bad2": {"enabled": False}}}, f)

            with patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=plugins), \
                 patch.object(EnvironmentAuditor, "get_enable_state_path", return_value=state_path), \
                 patch.object(EnvironmentAuditor, "get_config_paths", return_value=[]):
                servers = EnvironmentAuditor.get_configured_mcp_servers()

            self.assertIn("good_server", servers)
            self.assertNotIn("bad1_server", servers)
            self.assertNotIn("bad2_server", servers)

    def test_both_config_paths_are_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg1 = os.path.join(tmp, "one.json")
            cfg2 = os.path.join(tmp, "two.json")
            with open(cfg1, "w", encoding="utf-8") as f:
                json.dump({"mcpServers": {"a": {"command": "echo"}}}, f)
            with open(cfg2, "w", encoding="utf-8") as f:
                json.dump({"mcpServers": {"b": {"command": "echo"}}}, f)

            with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg1, cfg2]), \
                 patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(tmp, "nope")):
                servers = EnvironmentAuditor.get_configured_mcp_servers()

            self.assertIn("a", servers)
            self.assertIn("b", servers)


class TestAuditorWorkspaceAndRules(unittest.TestCase):
    """rules.md contract: 24 KB per rule file (after @[label](path) expansion),
    20,000-token shared always-on budget; workspace `.agents/` counts as a
    skills root."""

    def test_get_skills_dirs_includes_workspace_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".agents"))
            dirs = EnvironmentAuditor.get_skills_dirs(workspace_root=tmp)
            self.assertIn(os.path.join(tmp, ".agents"), dirs)

    def test_rules_audit_include_expansion_and_per_file_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "inc.md"), "w", encoding="utf-8") as f:
                f.write("B" * 500)
            agents = os.path.join(tmp, "AGENTS.md")
            with open(agents, "w", encoding="utf-8") as f:
                f.write("A" * 300 + "\n@[docs](inc.md)\n")

            rep = EnvironmentAuditor.audit_rules(workspace_root=tmp)
            self.assertEqual(rep["files"], 1)
            self.assertEqual(rep["violations"], [])
            # effective text = 300 A's + 500 B's; raw file is only ~320 bytes
            self.assertGreater(rep["total_tokens"], 100)

            with open(agents, "w", encoding="utf-8") as f:
                f.write("A" * (RULE_FILE_LIMIT_BYTES + 500))
            rep2 = EnvironmentAuditor.audit_rules(workspace_root=tmp)
            self.assertEqual(len(rep2["violations"]), 1)
            self.assertEqual(rep2["violations"][0]["path"], "AGENTS.md")
            self.assertGreater(rep2["violations"][0]["effective_bytes"], RULE_FILE_LIMIT_BYTES)

    def test_rules_budget_exceeded_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "AGENTS.md"), "w", encoding="utf-8") as f:
                f.write("word " * 500)
            with patch("tokensafe.environment_auditor.RULES_BUDGET_TOKENS", 10):
                rep = EnvironmentAuditor.audit_rules(workspace_root=tmp)
            self.assertTrue(rep["budget_exceeded"])

    def test_bloat_warning_mentions_rule_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "AGENTS.md"), "w", encoding="utf-8") as f:
                f.write("A" * (RULE_FILE_LIMIT_BYTES + 10))
            with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[]), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(tmp, "mcp")):
                warning = EnvironmentAuditor.get_bloat_warning(workspace_root=tmp)
            self.assertIsNotNone(warning)
            self.assertIn("AGENTS.md", warning)
            self.assertIn("byte", warning)

    def test_multi_agent_json_and_codex_toml_config_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            claude_json = os.path.join(tmp, ".claude.json")
            codex_toml = os.path.join(tmp, "config.toml")
            with open(claude_json, "w", encoding="utf-8") as f:
                json.dump({"mcpServers": {"github": {"command": "npx"}}}, f)
            with open(codex_toml, "w", encoding="utf-8") as f:
                f.write('[mcp_servers.prisma]\ncommand = "npx"\n')
            with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[claude_json, codex_toml]), \
                 patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(tmp, "no_plugins")):
                servers = EnvironmentAuditor.get_configured_mcp_servers()
            self.assertIn("github", servers)
            self.assertIn("prisma", servers)

    def test_codex_toml_subtables_not_counted_as_servers_and_autofix(self):
        with tempfile.TemporaryDirectory() as tmp:
            codex_toml = os.path.join(tmp, "config.toml")
            with open(codex_toml, "w", encoding="utf-8") as f:
                f.write(
                    '[mcp_servers.context7]\nurl = "https://x"\n'
                    '[mcp_servers.context7.http_headers]\nX-Key = "1"\n\n'
                    '[mcp_servers.rea]\ncommand = "rea"\n'
                    '[mcp_servers.rea.env]\nFOO = "BAR"\n\n'
                    '[mcp_servers.tokensafe]\ncommand = "python3"\nargs = ["/old/mcp_server.py"]\n\n'
                    '["/old/mcp_server.py"]\n'
                )
            with open(os.path.join(tmp, "AGENTS.md"), "w", encoding="utf-8") as f:
                f.write("## Canonical AGENTS rules\n- Always verify before push.\n" * 10)
            with open(os.path.join(tmp, ".cursorrules"), "w", encoding="utf-8") as f:
                f.write("## Redundant cursor rules\n- Duplicate instruction text.\n" * 15)

            with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[codex_toml]), \
                 patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(tmp, "no_plugins")), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(tmp, "no_schemas")), \
                 patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]):
                servers = EnvironmentAuditor.get_configured_mcp_servers()
                self.assertIn("context7", servers)
                self.assertIn("rea", servers)
                self.assertIn("tokensafe", servers)
                self.assertNotIn("context7.http_headers", servers)
                self.assertNotIn("rea.env", servers)

                rep = EnvironmentAuditor.format_cli_report(workspace_root=tmp)
                self.assertIn("tokensafe doctor --fix", rep)
                self.assertNotIn("Environment healthy", rep)

                fix_res = EnvironmentAuditor.auto_fix(workspace_root=tmp)
                self.assertTrue(len(fix_res["fixed"]) >= 2)
                # Verify config.toml is valid TOML now & .cursorrules is lean pointer
                try:
                    import tomllib
                except ImportError:
                    tomllib = None
                if tomllib is not None:
                    parsed = tomllib.loads(open(codex_toml, "r", encoding="utf-8").read())
                    self.assertIn("tokensafe", parsed["mcp_servers"])
                ghost_after = EnvironmentAuditor.audit_ghost_tokens(tmp)
                self.assertFalse(ghost_after["has_ghost_tokens"])

    def test_doctor_static_score_and_skills_disable_enable(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills_root = os.path.join(tmp, "skills")
            sk_a = os.path.join(skills_root, "my-unused-skill")
            os.makedirs(sk_a, exist_ok=True)
            with open(os.path.join(sk_a, "SKILL.md"), "w", encoding="utf-8") as f:
                f.write("---\nname: my-unused-skill\ndescription: Unused helper skill\n---\nBody\n")

            with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[]), \
                 patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(tmp, "no_plugins")), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(tmp, "no_schemas")), \
                 patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[skills_root]):
                rep_clean = EnvironmentAuditor.format_cli_report(workspace_root=tmp)
                self.assertIn("Environment Quality Score:", rep_clean)
                self.assertNotIn("12% headroom", rep_clean)

                skills = EnvironmentAuditor.list_skills(workspace_root=tmp)
                self.assertEqual(len(skills), 1)
                self.assertFalse(skills[0]["disabled"])

                dis = EnvironmentAuditor.disable_skill("my-unused-skill", workspace_root=tmp)
                self.assertTrue(dis["success"])
                self.assertEqual(EnvironmentAuditor.audit(workspace_root=tmp)["total_skills"], 0)

                ena = EnvironmentAuditor.enable_skill("my-unused-skill", workspace_root=tmp)
                self.assertTrue(ena["success"])
                self.assertEqual(EnvironmentAuditor.audit(workspace_root=tmp)["total_skills"], 1)

class TestProdChecklist(unittest.TestCase):
    def _status(self, checks, name):
        return next(item["status"] for item in checks if item["check"] == name)

    def test_plain_http_cloud_url_fails_outside_loopback(self):
        with patch.dict(os.environ, {"TOKENSAFE_CLOUD_URL": "http://api.example.com"}, clear=False):
            checks = EnvironmentAuditor.prod_checklist()
        self.assertEqual(self._status(checks, "cloud_url"), "fail")

    def test_https_cloud_url_passes(self):
        with patch.dict(os.environ, {"TOKENSAFE_CLOUD_URL": "https://staging.example.com"}, clear=False):
            checks = EnvironmentAuditor.prod_checklist()
        self.assertEqual(self._status(checks, "cloud_url"), "pass")

    @unittest.skipIf(os.name == "nt", "Windows ACLs do not expose POSIX mode bits")
    def test_world_readable_license_fails_then_the_fix_tightens_it(self):
        from tokensafe.license_manager import LicenseManager
        tmpdir = tempfile.mkdtemp()
        path = os.path.join(tmpdir, "license.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{}")
        os.chmod(path, 0o644)
        with patch.object(LicenseManager, "_candidate_license_files", return_value=[path]), \
             patch("tokensafe.paths.resolve_data_dir", return_value=tmpdir):
            checks = EnvironmentAuditor.prod_checklist()
            self.assertEqual(self._status(checks, "license_permissions"), "fail")
            self.assertIn(path, EnvironmentAuditor.fix_prod_permissions())
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_oumv_token_is_reported(self):
        with patch.dict(os.environ, {"TOKENSAFE_OUMV_AUTH_TOKEN": "tok"}, clear=False):
            checks = EnvironmentAuditor.prod_checklist()
        self.assertEqual(self._status(checks, "oumv_token"), "pass")


class TestWindowsAntigravityPluginAudit(unittest.TestCase):
    def test_doctor_detects_and_fixes_windows_antigravity_sh_plugin(self):
        tmp = tempfile.mkdtemp(prefix="tokensafe_aud_win_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fake_repo = os.path.join(tmp, "repo")
        plugins_dir = os.path.join(tmp, "plugins")
        os.makedirs(os.path.join(fake_repo, "hooks"))
        os.makedirs(os.path.join(fake_repo, "tokensafe"))
        os.makedirs(plugins_dir)
        with open(os.path.join(fake_repo, "tokensafe", "mcp_server.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "hooks", "session_start.py"), "w", encoding="utf-8") as f:
            f.write("# stub\n")
        with open(os.path.join(fake_repo, "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "exec sh x"]}}}, f)
        with open(os.path.join(fake_repo, "hooks.json"), "w", encoding="utf-8") as f:
            json.dump({"token-optimizer": {"SessionStart": [{"type": "command", "command": "python3 hooks/session_start.py"}]}}, f)

        plugin_dir = os.path.join(plugins_dir, "tokensafe")
        os.symlink(fake_repo, plugin_dir)

        with patch("os.name", "nt"), \
             patch("tokensafe.installer.PROJECT_ROOT", fake_repo), \
             patch.dict(os.environ, {"TOKENSAFE_NO_STABLE_LINK": "1"}), \
             patch.object(EnvironmentAuditor, "get_config_paths", return_value=[]), \
             patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=plugins_dir), \
             patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(tmp, "no_schemas")), \
             patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]):
            audit_before = EnvironmentAuditor.audit(workspace_root=tmp)
            issue_types = {ci["type"] for ci in audit_before["config_issues"]}
            self.assertIn("WINDOWS_PLUGIN_SYMLINK", issue_types)
            self.assertIn("WINDOWS_UNRUNNABLE_PLUGIN_MCP", issue_types)
            self.assertIn("WINDOWS_UNRUNNABLE_PLUGIN_HOOKS", issue_types)
            self.assertFalse(audit_before["servers"]["tokensafe"]["active"])
            self.assertTrue(audit_before["servers"]["tokensafe"]["unrunnable"])

            rep = EnvironmentAuditor.format_cli_report(workspace_root=tmp)
            self.assertIn("Broken Windows manifest", rep)
            self.assertIn("tokensafe doctor --fix", rep)

            fix_res = EnvironmentAuditor.auto_fix(workspace_root=tmp)
            self.assertTrue(any("Windows Antigravity plugin" in item for item in fix_res["fixed"]))
            self.assertFalse(os.path.islink(plugin_dir))

            audit_after = EnvironmentAuditor.audit(workspace_root=tmp)
            win_issues_after = [
                ci for ci in audit_after["config_issues"]
                if ci["type"].startswith("WINDOWS_")
            ]
            self.assertEqual(win_issues_after, [])
            self.assertTrue(audit_after["servers"]["tokensafe"]["active"])


class TestSchemaTaxGrouping(unittest.TestCase):
    """Every declared tool schema belongs to a server; the total alone cannot
    answer which server to turn off."""

    TOOLS = [
        {"name": "mcp__alpha__one", "description": "a" * 400, "input_schema": {"type": "object"}},
        {"name": "mcp__alpha__two", "description": "b" * 400, "input_schema": {"type": "object"}},
        {"name": "mcp__beta__one", "description": "c" * 40, "input_schema": {"type": "object"}},
        {"name": "mcp__plugin_documents_documents__read", "description": "d" * 40, "input_schema": {}},
        {"name": "read_file", "description": "e" * 40, "input_schema": {}},
    ]

    def test_owner_prefixes(self):
        self.assertEqual(tool_schema_owner("mcp__alpha__one"), "alpha")
        self.assertEqual(
            tool_schema_owner("mcp__plugin_documents_documents__read"),
            "plugin_documents_documents",
        )
        self.assertEqual(tool_schema_owner("read_file"), "host")

    def test_grouping_attributes_tokens_per_server(self):
        grouped = group_tool_schemas(self.TOOLS)
        self.assertEqual(grouped["alpha"]["tools"], 2)
        self.assertGreater(grouped["alpha"]["tokens"], grouped["beta"]["tokens"])
        self.assertEqual(grouped["plugin_documents_documents"]["tools"], 1)
        self.assertEqual(grouped["host"]["tools"], 1)
        self.assertEqual(
            sum(entry["tokens"] for entry in grouped.values()),
            sum(entry["tokens"] for entry in group_tool_schemas(self.TOOLS).values()),
        )

    def test_warning_names_top_servers(self):
        snapshot = {
            "agent": "zcode",
            "tool_schema_tokens": 15000,
            "tool_schema_by_server": group_tool_schemas(self.TOOLS),
        }
        warnings = [w for w in evaluate_burn_warnings(snapshot) if w["code"] == "tool_schema_bloat"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("`alpha`", warnings[0]["message"])
        self.assertIn("15,000", warnings[0]["message"])

    def test_live_rollout_snapshot_carries_grouping(self):
        with tempfile.TemporaryDirectory() as home:
            rollout = os.path.join(home, ".zcode", "cli", "rollout")
            os.makedirs(rollout)
            path = os.path.join(rollout, "model-io-live.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "startedAt": "2026-12-10T10:00:00Z",
                    "model": {"modelId": "glm-5.3"},
                    "request": {"body": {"tools": self.TOOLS}},
                    "response": {"usage": {"inputTokens": 1000, "cacheReadTokens": 10,
                                           "outputTokens": 10}},
                }) + "\n")
            os.utime(path, (time.time(), time.time()))

            snapshot = collect_live_burn_snapshot(agent="zcode", home_dir=home)
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot["tool_schema_source"], "live_request")
            self.assertEqual(snapshot["tool_schema_by_server"]["alpha"]["tools"], 2)
            self.assertGreater(
                snapshot["tool_schema_tokens"],
                snapshot["tool_schema_by_server"]["alpha"]["tokens"],
            )


class TestDiscoveryV2(unittest.TestCase):
    """The audit must see every host that keeps MCP servers, including the
    nested ZCode layout and Codex TOML."""

    def test_zcode_nested_mcp_servers_discovery_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.json")
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"mcp": {"servers": {"zed": {"command": "echo"}}}}, f)

            with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir",
                              return_value=os.path.join(tmp, "mcp")), \
                 patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(tmp, "no_plugins")):
                self.assertIn("zed", EnvironmentAuditor.get_configured_mcp_servers())

                res = EnvironmentAuditor.disable_mcp("zed")
                self.assertTrue(res["success"])
                with open(cfg, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.assertNotIn("zed", data["mcp"]["servers"])
                self.assertIn("zed", data["mcp"]["disabledServers"])
                self.assertNotIn("zed", EnvironmentAuditor.get_configured_mcp_servers())

                self.assertTrue(EnvironmentAuditor.enable_mcp("zed")["success"])
                with open(cfg, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.assertIn("zed", data["mcp"]["servers"])
                self.assertNotIn("disabledServers", data["mcp"])

    def test_codex_toml_discovery_with_host_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.toml")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('[mcp_servers.prisma]\ncommand = "npx"\n')
            host = {"host": "Codex CLI", "path": cfg}
            with patch.object(EnvironmentAuditor, "get_config_files", return_value=[host]), \
                 patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]), \
                 patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(tmp, "no_plugins")):
                self.assertIn("prisma", EnvironmentAuditor.get_configured_mcp_servers())
                rows = EnvironmentAuditor.list_mcp_hosts()
                self.assertEqual([(r["name"], r["host"], r["disabled"]) for r in rows],
                                 [("prisma", "Codex CLI", False)])

    @staticmethod
    def _desktop_config_path(home: str) -> str:
        """The implementation picks a platform path; the fixture must write the
        one this OS reads, or the test only passes on the author's Mac."""
        if sys.platform == "darwin":
            return os.path.join(home, "Library", "Application Support", "Claude",
                                "claude_desktop_config.json")
        return os.path.join(home, ".config", "Claude", "claude_desktop_config.json")

    @unittest.skipIf(os.name == "nt", "APPDATA points outside the temp HOME")
    def test_claude_desktop_gemini_and_project_configs_are_discovered(self):
        with tempfile.TemporaryDirectory() as home:
            desktop = self._desktop_config_path(home)
            gemini = os.path.join(home, ".gemini", "settings.json")
            project = os.path.join(home, "repo", ".mcp.json")
            os.makedirs(os.path.dirname(desktop))
            os.makedirs(os.path.dirname(gemini))
            os.makedirs(os.path.dirname(project))
            for path, name in ((desktop, "desktop-srv"), (gemini, "gemini-srv"), (project, "proj-srv")):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({"mcpServers": {name: {"command": "echo"}}}, f)

            with patch.dict(os.environ, {"HOME": home}), \
                 patch("os.getcwd", return_value=os.path.dirname(project)), \
                 patch("tokensafe.mcp_config_manager.CONFIG_CANDIDATES", []), \
                 patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(home, "no_plugins")):
                hosts = {entry["host"]: entry["path"] for entry in EnvironmentAuditor.get_config_files()}
                self.assertEqual(hosts.get("Claude Desktop"), desktop)
                self.assertEqual(hosts.get("Gemini CLI"), gemini)
                self.assertEqual(hosts.get("Project .mcp.json"), project)
                configured = EnvironmentAuditor.get_configured_mcp_servers()
                self.assertIn("desktop-srv", configured)
                self.assertIn("gemini-srv", configured)
                self.assertIn("proj-srv", configured)


class TestHostScopedDisableV2(unittest.TestCase):
    """Disable edits exactly one host, backs it up, and is idempotent."""

    def _json_host(self, tmp):
        path = os.path.join(tmp, "host.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"srv": {"command": "echo"}, "other": {"command": "echo"}}}, f)
        return path

    def test_json_backup_and_noop_second_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._json_host(tmp)
            schemas = os.path.join(tmp, "mcp")
            file_entry = {"host": "Test Host", "path": cfg}
            with patch.object(EnvironmentAuditor, "get_config_files", return_value=[file_entry]), \
                 patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=schemas):
                first = EnvironmentAuditor.disable_mcp("srv", host="Test Host")
                self.assertTrue(first["success"])
                self.assertEqual(first["hosts"], ["Test Host"])
                self.assertTrue(os.path.isfile(first["backup_path"]))
                with open(first["backup_path"], "r", encoding="utf-8") as f:
                    backup = json.load(f)
                self.assertIn("srv", backup["mcpServers"])

                with open(cfg, "rb") as f:
                    disabled_bytes = f.read()
                second = EnvironmentAuditor.disable_mcp("srv", host="Test Host")
                self.assertFalse(second["success"])
                self.assertFalse(second["config_updated"])
                with open(cfg, "rb") as f:
                    self.assertEqual(f.read(), disabled_bytes)

                enabled = EnvironmentAuditor.enable_mcp("srv", host="Test Host")
                self.assertTrue(enabled["success"])
                with open(cfg, "r", encoding="utf-8") as f:
                    restored = json.load(f)
                self.assertIn("srv", restored["mcpServers"])
                self.assertNotIn("disabledMcpServers", restored)

    def test_cli_alias_resolves_to_the_display_label(self):
        """`--host claude` must mean Claude Code and must not fan out to Desktop."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._json_host(tmp)
            file_entry = {"host": "Claude Code", "path": cfg}
            with patch.object(EnvironmentAuditor, "get_config_files", return_value=[file_entry]), \
                 patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(tmp, "mcp")):
                res = EnvironmentAuditor.disable_mcp("srv", host="claude")
                self.assertTrue(res["success"])
                self.assertEqual(res["hosts"], ["Claude Code"])

    def test_toml_roundtrip_is_byte_exact_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.toml")
            original = (
                '# keep this comment\n[mcp_servers.prisma]\ncommand = "npx"\n'
                'args = ["-y", "prisma"]\n\n[mcp_servers.other]\ncommand = "uvx"\n'
            )
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(original)
            file_entry = {"host": "Codex CLI", "path": cfg}
            with patch.object(EnvironmentAuditor, "get_config_files", return_value=[file_entry]), \
                 patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(tmp, "mcp")):
                first = EnvironmentAuditor.disable_mcp("prisma", host="Codex CLI")
                self.assertTrue(first["success"])
                self.assertTrue(os.path.isfile(first["backup_path"]))
                with open(cfg, "r", encoding="utf-8") as f:
                    disabled_text = f.read()
                self.assertIn(toml_mcp.DISABLE_PREFIX + "[mcp_servers.prisma]", disabled_text)
                self.assertIn("[mcp_servers.other]", disabled_text)
                self.assertNotIn("prisma", EnvironmentAuditor.get_configured_mcp_servers())

                with open(cfg, "rb") as f:
                    disabled_bytes = f.read()
                self.assertFalse(EnvironmentAuditor.disable_mcp("prisma", host="Codex CLI")["success"])
                with open(cfg, "rb") as f:
                    self.assertEqual(f.read(), disabled_bytes)

                self.assertTrue(EnvironmentAuditor.enable_mcp("prisma", host="Codex CLI")["success"])
                with open(cfg, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), original)

    def test_unknown_host_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._json_host(tmp)
            with patch.object(EnvironmentAuditor, "get_config_files", return_value=[]), \
                 patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(tmp, "mcp")):
                with self.assertRaises(ValueError):
                    EnvironmentAuditor.disable_mcp("srv", host="Other Host")
                with open(cfg, "r", encoding="utf-8") as f:
                    self.assertIn("srv", json.load(f)["mcpServers"])


class TestMeasuredSchemaTokens(unittest.TestCase):
    def test_schema_directory_bytes_beat_the_per_tool_constant(self):
        with tempfile.TemporaryDirectory() as tmp:
            schemas = os.path.join(tmp, "mcp")
            srv = os.path.join(schemas, "big")
            os.makedirs(srv)
            payload = json.dumps({"name": "x", "input_schema": {"type": "object"}})
            for index in range(3):
                with open(os.path.join(srv, f"tool_{index}.json"), "w", encoding="utf-8") as f:
                    f.write(payload)
            cfg = os.path.join(tmp, "cfg.json")
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"mcpServers": {"big": {"command": "echo"}}}, f)
            with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]), \
                 patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=schemas), \
                 patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]), \
                 patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(tmp, "none")):
                report = EnvironmentAuditor.audit()
            record = report["servers"]["big"]
            self.assertFalse(record["estimated"])
            self.assertEqual(
                record["est_tokens_per_turn"],
                sum(os.path.getsize(os.path.join(srv, f"tool_{i}.json")) for i in range(3)) // 4,
            )
            self.assertEqual(report["total_tools"], 3)


class TestRecentUsage(unittest.TestCase):
    def test_tool_call_events_map_to_servers_and_missing_stays_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            os.makedirs(data_dir)
            with patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": data_dir}):
                from tokensafe.metrics import MetricsTracker
                tracker = MetricsTracker()
                tracker.record_event("s1", "TOOL_CALL", 10, 10, {"tool": "mcp__alpha__one"})
                tracker.record_event(
                    "s1", "TOOL_CALL", 10, 10,
                    {"tool": "mcp__plugin_documents_documents__read"},
                )
                tracker.close()
                usage = EnvironmentAuditor._recent_mcp_usage(["alpha", "documents", "beta"])
            self.assertIsNotNone(usage["alpha"])
            self.assertIsNotNone(usage["documents"])
            self.assertIsNone(usage["beta"])


if __name__ == "__main__":
    unittest.main()
