"""Antigravity manifest, transcript-discovery and MCP-registration regressions."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.environment_auditor import EnvironmentAuditor
from tokensafe import installer
from tokensafe.installer import AGENTS_REGISTRY, AgentInstaller

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class AntigravityManifestTest(unittest.TestCase):
    def test_pretool_matcher_covers_session_context_and_mcp_tools(self):
        with open(os.path.join(PROJECT_ROOT, "hooks.json"), encoding="utf-8") as handle:
            manifest = json.load(handle)["token-optimizer"]
        matcher = manifest["PreToolUse"][0]["matcher"]
        for tool in (
            "call_mcp_tool", "session_context", "scoped_search", "smart_read_file",
            "apply_edits", "repo_map", "run_helper", "oumv", "review_gatekeeper",
        ):
            self.assertIn(tool, matcher)
        self.assertEqual(matcher.split("|").count("call_mcp_tool"), 1)

    def test_user_prompt_submit_uses_the_prompt_hook(self):
        with open(os.path.join(PROJECT_ROOT, "hooks.json"), encoding="utf-8") as handle:
            manifest = json.load(handle)["token-optimizer"]
        command = manifest["UserPromptSubmit"][0]["command"]
        self.assertIn("user_prompt_submit.py", command)


class TranscriptFullDiscoveryTest(unittest.TestCase):
    def test_transcript_full_is_discovered(self):
        from tokensafe.transcript_analyzer import discover_transcript_paths
        tmp = tempfile.mkdtemp(prefix="ts_transcript_full_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        path = os.path.join(
            tmp, ".gemini", "antigravity", "brain", "conv-1",
            ".system_generated", "logs", "transcript_full.jsonl",
        )
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        with patch.dict(os.environ, {"HOME": tmp}):
            found = discover_transcript_paths("antigravity")
        self.assertIn(path, [item[1] for item in found])


class _AntigravityCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_agw_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "tokensafe"))
        os.makedirs(os.path.join(self.repo, "hooks"))
        for rel in ("tokensafe/mcp_server.py", "hooks/session_start.py"):
            with open(os.path.join(self.repo, rel), "w", encoding="utf-8") as handle:
                handle.write("x\n")
        for name, body in (
            ("mcp_config.json", {"mcpServers": {"tokensafe": {"command": "sh", "args": ["-c", "x"]}}}),
            ("hooks.json", {"token-optimizer": {"SessionStart": [{"command": "python3 hooks/session_start.py"}]}}),
            ("plugin.json", {"name": "tokensafe"}),
            ("kimi.plugin.json", {"mcpServers": {"tokensafe": {"command": "sh"}}}),
        ):
            with open(os.path.join(self.repo, name), "w", encoding="utf-8") as handle:
                json.dump(body, handle)
        self.plugins = os.path.join(self.home, ".gemini", "config", "plugins")
        os.makedirs(self.plugins)
        self.target = os.path.join(self.plugins, "tokensafe")

        patches = [
            patch.object(installer, "HOME", self.home),
            patch.object(installer, "PROJECT_ROOT", self.repo),
            patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=self.plugins),
            patch("tokensafe.environment_auditor.os.path.expanduser", return_value=self.home),
            patch.dict(os.environ, {"TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP": ""}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self._orig_entry = AGENTS_REGISTRY["antigravity"]
        AGENTS_REGISTRY["antigravity"] = {
            "name": "Google Antigravity",
            "type": "plugin",
            "target_path": self.target,
            "detect_path": os.path.join(self.home, ".gemini"),
        }
        self.addCleanup(AGENTS_REGISTRY.__setitem__, "antigravity", self._orig_entry)

    def _user_cfg(self):
        return os.path.join(self.home, ".gemini", "antigravity", "mcp_config.json")

    def _write_user_cfg(self, data):
        os.makedirs(os.path.dirname(self._user_cfg()), exist_ok=True)
        with open(self._user_cfg(), "w", encoding="utf-8") as handle:
            json.dump(data, handle)


class SingleRegistrationTest(_AntigravityCase):
    def test_plugin_copy_has_no_mcp_manifest_and_user_level_entry_exists(self):
        ok, msg = AgentInstaller.install_mcp_config("antigravity")
        self.assertTrue(ok, msg)
        self.assertTrue(os.path.isdir(self.target))
        self.assertFalse(os.path.isfile(os.path.join(self.target, "mcp_config.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.target, "hooks.json")))
        with open(self._user_cfg(), "r", encoding="utf-8") as handle:
            server = json.load(handle)["mcpServers"]["tokensafe"]
        self.assertTrue(server.get("command"))
        self.assertEqual(len(server.get("args") or []), 1)

    def test_upgrade_from_symlinked_plugin_drops_manifest(self):
        os.symlink(self.repo, self.target)
        ok, msg = AgentInstaller.install_mcp_config("antigravity")
        self.assertTrue(ok, msg)
        self.assertFalse(os.path.islink(self.target))
        self.assertFalse(os.path.isfile(os.path.join(self.target, "mcp_config.json")))

    def test_escape_hatch_keeps_plugin_declared_server(self):
        os.environ["TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP"] = "1"
        self._write_user_cfg({"mcpServers": {"tokensafe": {"command": "node", "args": ["x"]}}})
        ok, msg = AgentInstaller.install_mcp_config("antigravity")
        self.assertTrue(ok, msg)
        self.assertTrue(os.path.isfile(os.path.join(self.target, "mcp_config.json")))
        self.assertIn("migrated", msg)
        with open(self._user_cfg(), "r", encoding="utf-8") as handle:
            self.assertNotIn("tokensafe", json.load(handle)["mcpServers"])


class RegistrationReportTest(_AntigravityCase):
    def test_double_registration_reports_both_prefixes(self):
        self._write_user_cfg({"mcpServers": {"tokensafe": {"command": "python3"}}})
        os.makedirs(self.target, exist_ok=True)
        with open(os.path.join(self.target, "mcp_config.json"), "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh"}}}, handle)
        reg = EnvironmentAuditor.antigravity_registration()
        self.assertTrue(reg["double"])
        self.assertIn("mcp_tokensafe_", reg["prefixes"])
        self.assertIn("mcp_tokensafe_tokensafe_", reg["prefixes"])

    def test_single_user_level_registration_has_plain_prefix(self):
        self._write_user_cfg({"mcpServers": {"tokensafe": {"command": "python3"}}})
        os.makedirs(self.target, exist_ok=True)
        with open(os.path.join(self.target, "mcp_config.json.disabled-1"), "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {}}, handle)
        reg = EnvironmentAuditor.antigravity_registration()
        self.assertFalse(reg["double"])
        self.assertEqual(reg["prefixes"], ["mcp_tokensafe_"])


class DoublePrefixAuditTest(_AntigravityCase):
    def test_audit_flags_plugin_manifest_and_fix_removes_it(self):
        os.makedirs(self.target, exist_ok=True)
        plugin_manifest = os.path.join(self.target, "mcp_config.json")
        with open(plugin_manifest, "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh"}}}, handle)
        self._write_user_cfg({"mcpServers": {"other": {"command": "echo"}}, "disabledMcpServers": {}})

        issues = EnvironmentAuditor._audit_antigravity_plugin()
        self.assertTrue(any(i["type"] == "ANTIGRAVITY_DOUBLE_PREFIX_MCP" for i in issues))

        res = EnvironmentAuditor.auto_fix(workspace_root=self.tmp)
        self.assertTrue(any("double prefix" in item for item in res["fixed"]), res)
        self.assertFalse(os.path.isfile(plugin_manifest))
        self.assertTrue(any(name.startswith("mcp_config.json.disabled-")
                            for name in os.listdir(self.target)))
        canonical_cfg = os.path.join(self.home, ".gemini", "config", "mcp_config.json")
        with open(canonical_cfg, "r", encoding="utf-8") as handle:
            canonical_servers = json.load(handle)["mcpServers"]
        self.assertIn("tokensafe", canonical_servers)
        with open(self._user_cfg(), "r", encoding="utf-8") as handle:
            legacy_servers = json.load(handle)["mcpServers"]
        self.assertNotIn("tokensafe", legacy_servers)
        self.assertIn("other", legacy_servers)

    def test_fix_leaves_manifest_when_user_disabled_the_entry(self):
        os.makedirs(self.target, exist_ok=True)
        plugin_manifest = os.path.join(self.target, "mcp_config.json")
        with open(plugin_manifest, "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": {"tokensafe": {"command": "sh"}}}, handle)
        self._write_user_cfg({"mcpServers": {"other": {"command": "echo"}},
                              "disabledMcpServers": {"tokensafe": {"command": "python3"}}})
        res = EnvironmentAuditor.auto_fix(workspace_root=self.tmp)
        self.assertTrue(os.path.isfile(plugin_manifest))
        self.assertTrue(any("left the plugin manifest in place" in item for item in res["skipped"]), res)


class UnknownToolCounterTest(unittest.TestCase):
    def test_count_all_events(self):
        from tokensafe.metrics import MetricsTracker
        tmp = tempfile.mkdtemp(prefix="ts_unk_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        tracker = MetricsTracker(db_path=os.path.join(tmp, "m.db"))
        self.assertEqual(tracker.count_all_events("UNKNOWN_TOOL"), 0)
        for sid in ("mcp:a", "mcp:b"):
            tracker.record_event(
                session_id=sid, event_type="UNKNOWN_TOOL", original_tokens=0, optimized_tokens=0,
                details={"name": "mcp_tokensafe_tokensafe_scoped_search"},
            )
        self.assertEqual(tracker.count_all_events("UNKNOWN_TOOL"), 2)
        self.assertEqual(tracker.count_all_events("UNKNOWN_TOOL", "2999-01-01T00:00:00"), 0)


if __name__ == "__main__":
    unittest.main()
