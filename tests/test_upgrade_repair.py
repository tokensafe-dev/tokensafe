"""Upgrade-repair contract: stale rules, wiring state, plugin copies, doctor."""

import json
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import installer
from tokensafe.environment_auditor import EnvironmentAuditor


class RuleMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_rules_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".claude"))
        self.rule = os.path.join(self.home, ".claude", "CLAUDE.md")
        self.registry = {
            "claude_code": {
                "name": "Claude Code",
                "type": "claude_md",
                "agents_md_path": self.rule,
                "detect_path": os.path.join(self.home, ".claude"),
            }
        }
        self.env = patch.dict(os.environ, {"TOKENSAFE_HOME": os.path.join(self.tmp, "tshome")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.patches = [
            patch.object(installer, "HOME", self.home),
            patch.dict(installer.AGENTS_REGISTRY, self.registry, clear=True),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def _write(self, text):
        with open(self.rule, "w", encoding="utf-8") as handle:
            handle.write(text)

    def _read(self):
        with open(self.rule, "r", encoding="utf-8") as handle:
            return handle.read()

    def test_legacy_money_block_is_replaced_and_user_text_kept(self):
        self._write(
            "# My rules\n\n"
            "## Response Formatting Directive (Proof-of-Savings Footer)\n"
            "Append `\u26a1 **TokenSafe Turn Savings**: +<tokens> tokens saved on this turn "
            "| Cumulative Total: <total> tokens ($<usd>)`\n\n"
            "## My own section\nKeep this line.\n"
        )
        res = installer.AgentInstaller._refresh_global_rules()
        self.assertIn(self.rule, res["changed"])
        text = self._read()
        self.assertNotIn("Cumulative Total", text)
        self.assertNotIn("Turn Savings", text)
        self.assertIn("<!-- tokensafe:rules v", text)
        self.assertIn("## My own section\nKeep this line.", text)

    def test_duplicate_blocks_collapse_to_one(self):
        block = installer.AgentInstaller._wrapped_rule(installer.UNIFIED_TOKENSAFE_RULE, "0.0.1")
        self._write("intro\n\n" + block + "\n\nmid\n\n" + block + "\n")
        installer.AgentInstaller._refresh_global_rules()
        text = self._read()
        self.assertEqual(text.count("<!-- tokensafe -->"), 1)
        self.assertIn("intro", text)
        self.assertIn("mid", text)

    def test_truncated_start_tag_is_repaired_without_eating_later_sections(self):
        self._write(
            "intro\n\n<!-- tokensafe -->\n## TOKENSAFE GRAPH-FIRST OPTIMIZATION PROTOCOL\n"
            "old body mentioning tokensafe:scoped_search\n\n"
            "## User notes\nalso keep this\n"
        )
        installer.AgentInstaller._refresh_global_rules()
        text = self._read()
        self.assertEqual(text.count("<!-- tokensafe -->"), 1)
        self.assertIn("## User notes\nalso keep this", text)

    def test_global_rule_current_tracks_the_engine_version(self):
        installer.AgentInstaller._inject_global_rule(self.rule, installer.UNIFIED_TOKENSAFE_RULE)
        self.assertTrue(installer.AgentInstaller._global_rule_current())
        with patch.object(installer.AgentInstaller, "_rule_version", return_value="99.0.0"):
            self.assertFalse(installer.AgentInstaller._global_rule_current())


class WiringStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_wiring_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = patch.dict(os.environ, {
            "TOKENSAFE_HOME": os.path.join(self.tmp, "tshome"),
            "TOKENSAFE_DATA_DIR": os.path.join(self.tmp, "data"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_refresh_failure_does_not_advance_the_sync_marker(self):
        agents = {"zcode": {"name": "Z.ai Code", "installed": True, "detect_path": self.tmp}}
        with patch.object(installer.AgentInstaller, "detect_available_agents", return_value=agents), \
             patch.object(installer.AgentInstaller, "_is_agent_configured", return_value=True), \
             patch.object(installer.AgentInstaller, "install_mcp_config", return_value=(False, "boom")), \
             patch.object(installer.AgentInstaller, "install_hooks_config", return_value=(False, "")), \
             patch.object(installer.AgentInstaller, "_refresh_global_rules", return_value={"changed": [], "current": [], "errors": {}, "version": "5.8.3"}):
            res = installer.AgentInstaller.refresh_installed_agents(configured_only=True)
        self.assertTrue(res["failures"])
        self.assertFalse(os.path.exists(installer.AgentInstaller._agents_sync_marker_path()))
        state = installer.AgentInstaller._read_wiring_state()
        self.assertIn("zcode", state.get("failures", {}))

    def test_self_heal_defers_after_a_recent_failure(self):
        state_path = installer.AgentInstaller._wiring_state_path()
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        with open(state_path, "w", encoding="utf-8") as handle:
            json.dump({"failures": {"x": "boom"}, "last_attempt": 9_999_999_999}, handle)
        with patch.object(installer.AgentInstaller, "self_heal_needed", return_value=True):
            res = installer.AgentInstaller.maybe_self_heal()
        self.assertEqual(res["action"], "deferred")

    def test_self_heal_runs_index_maintenance_without_a_version_change(self):
        with patch.object(installer.AgentInstaller, "self_heal_needed", return_value=False), \
             patch("tokensafe.context_index.ContextIndex.maintenance_needed", return_value=True), \
             patch("tokensafe.context_index.ContextIndex.maintain_all", return_value={"maintained": 1}) as maint:
            res = installer.AgentInstaller.maybe_self_heal()
        self.assertEqual(res["action"], "up-to-date")
        maint.assert_called_once_with()


class IdempotentConfigWriteTest(unittest.TestCase):
    def test_identical_json_is_not_rewritten(self):
        tmp = tempfile.mkdtemp(prefix="ts_write_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "mcp_config.json")
        installer.AgentInstaller._atomic_write_json(path, {"a": 1})
        before = os.stat(path).st_mtime_ns
        time.sleep(0.01)
        installer.AgentInstaller._atomic_write_json(path, {"a": 1})
        self.assertEqual(os.stat(path).st_mtime_ns, before)
        installer.AgentInstaller._atomic_write_json(path, {"a": 2})
        self.assertNotEqual(os.stat(path).st_mtime_ns, before)


class UntrustedMountPointTest(unittest.TestCase):
    def test_winerror_448_is_a_skip_not_a_failure(self):
        class _Err(OSError):
            winerror = 448

        ok, msg = installer.AgentInstaller._host_wiring_outcome(
            _Err("[WinError 448] The path cannot be traversed because it contains an untrusted mount point")
        )
        self.assertTrue(ok)
        self.assertIn("untrusted mount point", msg)

    def test_other_errors_stay_failures(self):
        ok, msg = installer.AgentInstaller._host_wiring_outcome(RuntimeError("boom"))
        self.assertFalse(ok)
        self.assertIn("RuntimeError: boom", msg)


class WindowsPluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_win_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "tokensafe"))
        os.makedirs(os.path.join(self.repo, "hooks"))
        os.makedirs(os.path.join(self.repo, "docs"))
        for rel in ("tokensafe/mcp_server.py", "hooks/session_start.py", "docs/secret.txt"):
            with open(os.path.join(self.repo, rel), "w", encoding="utf-8") as handle:
                handle.write("x\n")
        with open(os.path.join(self.repo, "mcp_config.json"), "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "x"]}}}, handle)
        with open(os.path.join(self.repo, "hooks.json"), "w", encoding="utf-8") as handle:
            json.dump({"token-optimizer": {"SessionStart": [{"command": "python3 hooks/session_start.py"}]}}, handle)
        self.env = patch.dict(os.environ, {"TOKENSAFE_HOME": os.path.join(self.tmp, "tshome")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.patches = [
            patch.object(installer, "HOME", self.home),
            patch.object(installer, "PROJECT_ROOT", self.repo),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_payload_copy_skips_docs_and_keeps_hooks(self):
        target = os.path.join(self.tmp, "plugin")
        ok = installer.AgentInstaller._copy_plugin_payload(self.repo, target)
        self.assertTrue(ok)
        self.assertTrue(os.path.isfile(os.path.join(target, "hooks", "session_start.py")))
        self.assertTrue(os.path.isfile(os.path.join(target, "mcp_config.json")))
        self.assertFalse(os.path.exists(os.path.join(target, "docs")))

    def test_payload_can_exclude_antigravity_mcp_config(self):
        with open(os.path.join(self.repo, "kimi.plugin.json"), "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {"tokensafe": {"command": "python3", "args": ["x"]}}}, handle)
        target = os.path.join(self.tmp, "plugin-no-mcp")
        ok = installer.AgentInstaller._copy_plugin_payload(
            self.repo, target, include_mcp_config=False,
        )
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(os.path.join(target, "mcp_config.json")))
        self.assertTrue(os.path.exists(os.path.join(target, "kimi.plugin.json")))

    def test_second_payload_copy_is_skipped(self):
        from tokensafe.version_checker import CURRENT_VERSION
        target = os.path.join(self.tmp, "plugin-idempotent")
        self.assertTrue(installer.AgentInstaller._copy_plugin_payload(self.repo, target))
        self.assertTrue(os.path.isfile(
            os.path.join(target, f".tokensafe-payload-{CURRENT_VERSION}")))
        sentinel = os.path.join(target, "hooks", "session_start.py")
        before = os.stat(sentinel).st_mtime_ns
        time.sleep(0.01)
        self.assertTrue(installer.AgentInstaller._copy_plugin_payload(self.repo, target))
        self.assertEqual(os.stat(sentinel).st_mtime_ns, before)

    def test_payload_respects_a_disabled_manifest_marker(self):
        target = os.path.join(self.tmp, "plugin-disabled")
        os.makedirs(target)
        marker = os.path.join(target, "mcp_config.json.disabled-20261205-2120")
        with open(marker, "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {}}, handle)
        ok = installer.AgentInstaller._copy_plugin_payload(self.repo, target)
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(os.path.join(target, "mcp_config.json")))
        self.assertTrue(os.path.isfile(marker))

    def test_antigravity_hooks_do_not_write_cursor_config(self):
        entry = {
            "name": "Google Antigravity",
            "type": "plugin",
            "target_path": os.path.join(self.home, ".gemini", "config", "plugins", "tokensafe"),
            "detect_path": os.path.join(self.home, ".gemini"),
        }
        with patch.dict(installer.AGENTS_REGISTRY, {"antigravity": entry}, clear=True):
            ok, msg = installer.AgentInstaller.install_hooks_config("antigravity")
        self.assertTrue(ok)
        self.assertIn("plugin manifest", msg)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cursor", "hooks.json")))

    def test_payload_copy_drops_legacy_skill_and_keeps_bundled(self):
        for name, body in (("token-optimizer", "stale\n"),
                           ("tokensafe-context", "ok\n"),
                           ("oumv-protocol", "ok\n")):
            skill_dir = os.path.join(self.repo, "skills", name)
            os.makedirs(skill_dir)
            with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as handle:
                handle.write(body)
        target = os.path.join(self.tmp, "plugin-skills")
        self.assertTrue(installer.AgentInstaller._copy_plugin_payload(self.repo, target))
        skills_dir = os.path.join(target, "skills")
        self.assertTrue(os.path.isfile(
            os.path.join(skills_dir, "tokensafe-context", "SKILL.md")))
        self.assertTrue(os.path.isfile(
            os.path.join(skills_dir, "oumv-protocol", "SKILL.md")))
        self.assertFalse(os.path.exists(os.path.join(skills_dir, "token-optimizer")))

    def test_doctor_fix_removes_legacy_plugin_skill(self):
        home = os.path.join(self.tmp, "doctor_home")
        legacy = os.path.join(home, ".gemini", "config", "plugins", "tokensafe",
                              "skills", "token-optimizer")
        os.makedirs(legacy)
        with open(os.path.join(legacy, "SKILL.md"), "w", encoding="utf-8") as handle:
            handle.write("stale\n")
        with patch("tokensafe.environment_auditor.os.path.expanduser", return_value=home), \
             patch.object(EnvironmentAuditor, "get_config_paths", return_value=[]), \
             patch.object(EnvironmentAuditor, "get_mcp_schemas_dir",
                          return_value=os.path.join(self.tmp, "no_schemas")), \
             patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]):
            issues = EnvironmentAuditor._audit_antigravity_plugin()
            self.assertTrue(any(i["type"] == "LEGACY_BUNDLED_SKILL" for i in issues))
            res = EnvironmentAuditor.auto_fix(workspace_root=self.tmp)
            self.assertTrue(any("token-optimizer" in item for item in res["fixed"]))
            self.assertFalse(os.path.exists(legacy))


class StaleMcpDoctorTest(unittest.TestCase):
    def test_audit_wiring_reports_a_running_old_server(self):
        record = {"pid": os.getpid(), "version": "5.8.1", "package_root": "/old", "last_seen": 1}
        with patch("tokensafe.mcp_status.list_servers", return_value=[record]):
            issues = EnvironmentAuditor.audit_wiring()
        self.assertTrue(any(i["type"] == "STALE_MCP_SERVER" for i in issues))

    def test_audit_stale_rules_reports_legacy_money_footer(self):
        tmp = tempfile.mkdtemp(prefix="ts_stale_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "CLAUDE.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("Use tokensafe:scoped_search.\n`TokenSafe Turn Savings: +1 tokens | Cumulative Total: 1 ($0.01)`\n")
        issues = EnvironmentAuditor.audit_stale_rules(tmp)
        self.assertTrue(any(i["type"] == "STALE_TOKENSafe_RULES" and i["path"] == path for i in issues))


if __name__ == "__main__":
    unittest.main()
