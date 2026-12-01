"""Host capability matrix and compaction hook registration tests."""

import json
import os
import tempfile
import unittest
from unittest import mock

from tokensafe import host_capabilities as caps


class TestHostCapabilities(unittest.TestCase):
    def test_matrix_covers_all_ten_installed_hosts(self):
        self.assertEqual(len(caps.matrix_rows()), 10)

    def test_claude_code_is_the_only_precompact_host(self):
        self.assertTrue(caps.supports("claude_code", "precompact"))
        self.assertTrue(caps.supports("claude", "postcompact"))
        for host in ("zcode", "kimi", "antigravity", "cursor", "codex"):
            self.assertFalse(caps.supports(host, "precompact"), host)
            self.assertTrue(caps.supports(host, "transcript"), host)
            self.assertTrue(caps.supports(host, "compaction_fallback"), host)

    def test_codex_has_no_hooks_and_no_injection(self):
        self.assertFalse(caps.supports("codex", "hooks"))
        self.assertFalse(caps.supports("codex", "session_injection"))

    def test_unknown_host_is_all_false(self):
        self.assertFalse(caps.supports("nope", "hooks"))
        self.assertEqual(caps.capabilities("nope"), {})

    def test_aliases_resolve(self):
        self.assertEqual(caps.canonical("kimi_code"), "kimi")
        self.assertEqual(caps.canonical("claude-code"), "claude_code")


class TestInstallerRegistersCompactionHooks(unittest.TestCase):
    def test_claude_settings_gain_pre_and_post_compact(self):
        from tokensafe.installer import AgentInstaller

        with tempfile.TemporaryDirectory() as tmp:
            claude_dir = os.path.join(tmp, ".claude")
            os.makedirs(claude_dir)
            settings = os.path.join(claude_dir, "settings.json")
            with open(settings, "w", encoding="utf-8") as fh:
                json.dump({"hooks": {}, "theme": "dark"}, fh)

            with mock.patch("tokensafe.installer.HOME", tmp):
                ok, message = AgentInstaller.install_hooks_config("claude_code")
            self.assertTrue(ok, message)

            with open(settings, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertIn("PreCompact", data["hooks"])
            self.assertIn("PostCompact", data["hooks"])
            self.assertEqual(data["theme"], "dark")
            self.assertIn("statusline", data["statusLine"]["command"])

            # Idempotent second run adds nothing.
            with mock.patch("tokensafe.installer.HOME", tmp):
                ok_again, message_again = AgentInstaller.install_hooks_config("claude_code")
            self.assertTrue(ok_again)
            self.assertIn("already registered", message_again)

            with mock.patch("tokensafe.installer.HOME", tmp):
                removed, _ = AgentInstaller.uninstall_hooks_config("claude_code")
            self.assertTrue(removed)
            with open(settings, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertNotIn("PreCompact", data.get("hooks", {}))
            self.assertNotIn("PostCompact", data.get("hooks", {}))
            self.assertNotIn("statusLine", data)

    def test_a_user_statusline_is_not_overwritten(self):
        from tokensafe.installer import AgentInstaller

        with tempfile.TemporaryDirectory() as tmp:
            claude_dir = os.path.join(tmp, ".claude")
            os.makedirs(claude_dir)
            settings = os.path.join(claude_dir, "settings.json")
            custom = {"type": "command", "command": "my-statusline --fancy"}
            with open(settings, "w", encoding="utf-8") as fh:
                json.dump({"hooks": {}, "statusLine": custom}, fh)

            with mock.patch("tokensafe.installer.HOME", tmp):
                ok, _ = AgentInstaller.install_hooks_config("claude_code")
            self.assertTrue(ok)
            with open(settings, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["statusLine"], custom)


class TestStatusline(unittest.TestCase):
    def test_empty_database_renders_a_safe_line(self):
        from tokensafe.statusline import render_statusline

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": os.path.join(tmp, "data")}):
                line = render_statusline()
        self.assertIsInstance(line, str)
        self.assertTrue(line == "" or "saved" in line)


if __name__ == "__main__":
    unittest.main()
