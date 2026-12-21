"""Regression tests for 2026-12-16 to 2026-12-21 session-log audit fixes."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import i18n_catalog, mcp_status
from tokensafe.commands.wrap import _split_leading_env_assignments
from tokensafe.environment_auditor import EnvironmentAuditor
from tokensafe.guard import TokenSafeGuard
from tokensafe.mcp import context_tools


class TestSessionLogAudit20261221(unittest.TestCase):
    def test_stale_servers_does_not_flag_healthy_registered_server_as_unregistered(self):
        healthy = {
            "pid": 4242,
            "version": "5.21.0",
            "package_root": os.path.abspath("/opt/tokensafe"),
        }
        cmd = "python3 /opt/tokensafe/tokensafe/mcp_server.py"
        with patch.object(mcp_status, "list_servers", return_value=[healthy]), \
             patch.object(mcp_status, "_scan_processes", return_value=[(4242, cmd)]), \
             patch.object(mcp_status, "_is_mcp_command", return_value=True):
            stale = mcp_status.stale_servers("5.21.0", "/opt/tokensafe")
        self.assertEqual(stale, [])

    def test_stale_servers_still_flags_truly_unregistered_server(self):
        cmd = "python3 /opt/tokensafe/tokensafe/mcp_server.py"
        with patch.object(mcp_status, "list_servers", return_value=[]), \
             patch.object(mcp_status, "_scan_processes", return_value=[(9999, cmd)]), \
             patch.object(mcp_status, "_is_mcp_command", return_value=True):
            stale = mcp_status.stale_servers("5.21.0", "/opt/tokensafe")
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["pid"], 9999)
        self.assertEqual(stale[0]["reason"], "unregistered")

    def test_environment_auditor_config_candidates_import_no_attribute_error(self):
        from tokensafe import error_telemetry
        before = error_telemetry.get_summary().get("counts", {}).get("environment_auditor", 0)
        paths = EnvironmentAuditor.get_config_paths()
        after = error_telemetry.get_summary().get("counts", {}).get("environment_auditor", 0)
        self.assertGreater(len(paths), 0)
        self.assertEqual(before, after)

    def test_audit_config_secrets_skips_permission_allowlists_but_flags_real_env_secret(self):
        fake_key = "abv_live_" + ("A1b2C3d4" * 3)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({
                    "userSettings": {
                        "globalPermissionGrants": {
                            "allow": [f"curl -H 'x-key: {fake_key}' https://example.com"]
                        }
                    },
                    "mcpServers": {
                        "demo": {
                            "env": {
                                "API_KEY": fake_key,
                            }
                        }
                    },
                }, fh)
            with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[cfg]):
                issues = EnvironmentAuditor._audit_config_secrets()
        self.assertEqual(len(issues), 1)
        self.assertIn("mcpServers.demo.env.API_KEY", issues[0]["path"])

    def test_i18n_catalog_discovers_and_loads_flat_locale_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            locales_dir = os.path.join(tmp, "src", "i18n", "locales")
            os.makedirs(locales_dir, exist_ok=True)
            with open(os.path.join(locales_dir, "en.json"), "w", encoding="utf-8") as fh:
                json.dump({"hello": "Hello"}, fh)
            with open(os.path.join(locales_dir, "pt-BR.json"), "w", encoding="utf-8") as fh:
                json.dump({"hello": "Olá"}, fh)
            with open(os.path.join(locales_dir, "index.ts"), "w", encoding="utf-8") as fh:
                fh.write("export const x = 1;\n")
            found = i18n_catalog.resolve_messages_dir(tmp)
            self.assertEqual(os.path.normpath(found), os.path.normpath(locales_dir))
            self.assertEqual(i18n_catalog.list_locales(found), ["en", "pt-BR"])
            en = i18n_catalog.load_locale(found, "en")
            self.assertEqual(en.entries["hello"].value, "Hello")
            pt = i18n_catalog.load_locale(found, "pt-BR")
            self.assertEqual(pt.entries["hello"].value, "Olá")

    def test_guard_allows_inline_scripts_and_heredocs_mentioning_search_verbs(self):
        self.assertIsNone(
            TokenSafeGuard._check_raw_code_search(
                "python3 -c \"print('xargs grep', 'bash -c grep')\"", "/tmp"
            )
        )
        self.assertIsNone(
            TokenSafeGuard._check_raw_code_search(
                "node -e \"const s = 'xargs grep foo'; console.log(s);\"", "/tmp"
            )
        )
        self.assertIsNone(
            TokenSafeGuard._check_raw_code_search(
                "cat > scripts/a.ts <<'EOF'\n// bash -c grep foo\nEOF", "/tmp"
            )
        )
        # Real hidden search bypasses remain blocked.
        self.assertIsNotNone(
            TokenSafeGuard._check_raw_code_search("find . | xargs grep foo", "/tmp")
        )
        self.assertIsNotNone(
            TokenSafeGuard._check_raw_code_search('bash -c "grep -rn foo src/"', "/tmp")
        )
        self.assertIsNotNone(
            TokenSafeGuard._check_raw_code_search(
                "find . -name '*.py' -exec grep foo {} +", "/tmp"
            )
        )

    def test_split_leading_env_assignments_for_windows_wrap(self):
        env_vars, rest = _split_leading_env_assignments(
            "CI=true NODE_ENV='test' bun test src/a.test.ts"
        )
        self.assertEqual(env_vars, {"CI": "true", "NODE_ENV": "test"})
        self.assertEqual(rest, "bun test src/a.test.ts")
        env_vars2, rest2 = _split_leading_env_assignments("FOO=bar")
        self.assertEqual(env_vars2, {})
        self.assertEqual(rest2, "FOO=bar")
        env_vars3, rest3 = _split_leading_env_assignments("bun test")
        self.assertEqual(env_vars3, {})
        self.assertEqual(rest3, "bun test")

    def test_compact_allows_symlinked_agent_home_realpath(self):
        with tempfile.TemporaryDirectory() as fake_home, \
             tempfile.TemporaryDirectory() as real_zcode:
            link_path = os.path.join(fake_home, ".zcode")
            os.symlink(real_zcode, link_path)
            transcript = os.path.join(link_path, "session.jsonl")
            with open(transcript, "w", encoding="utf-8") as fh:
                fh.write('{"role":"user","text":"hi"}\n')
            orig_expanduser = os.path.expanduser

            def _fake_expanduser(p):
                if p == "~":
                    return fake_home
                if p.startswith("~/"):
                    return os.path.join(fake_home, p[2:])
                return orig_expanduser(p)

            with patch.object(os.path, "expanduser", side_effect=_fake_expanduser), \
                 patch.object(context_tools.HistoryCompactor, "fold_transcript", return_value=(None, 0, 0, {})), \
                 patch.object(context_tools, "_workspace_root", return_value=""):
                res = context_tools.handle_compact_conversation(
                    "session_context",
                    {"action": "compact", "transcript_path": transcript},
                    tracker=None,
                    quota={},
                    is_quota_exceeded=False,
                )
            text = res["content"][0]["text"]
            self.assertNotIn("outside allowed paths", text)
            self.assertFalse(res.get("isError", False))


if __name__ == "__main__":
    unittest.main()
