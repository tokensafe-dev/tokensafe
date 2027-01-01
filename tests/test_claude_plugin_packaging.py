"""Claude Code plugin packaging manifests and fail-open shims."""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import json
import os
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(ROOT, ".claude-plugin")


class TestClaudePluginPackaging(unittest.TestCase):
    def _json(self, path):
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_manifests_are_valid_and_point_at_real_files(self):
        plugin = self._json(os.path.join(PLUGIN_DIR, "plugin.json"))
        marketplace = self._json(os.path.join(PLUGIN_DIR, "marketplace.json"))
        self.assertEqual(plugin["name"], "tokensafe")
        self.assertEqual(marketplace["plugins"][0]["source"], "./")
        for relative in ("hooks.json",):
            self.assertTrue(os.path.isfile(os.path.join(PLUGIN_DIR, relative)), relative)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, ".mcp.json")))
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "bin", "tokensafe-claude-hook")))
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "bin", "tokensafe-mcp")))

    def test_hooks_cover_the_full_lifecycle(self):
        hooks = self._json(os.path.join(PLUGIN_DIR, "hooks.json"))["hooks"]
        for event in (
            "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
            "PreCompact", "PostCompact", "Stop",
        ):
            self.assertIn(event, hooks, event)
        pre_matchers = {entry.get("matcher") for entry in hooks["PreToolUse"]}
        self.assertIn("Bash", pre_matchers)
        self.assertIn("Read", pre_matchers)
        self.assertIn("Edit|MultiEdit", pre_matchers)
        for entries in hooks.values():
            for entry in entries:
                for hook in entry["hooks"]:
                    self.assertIn("tokensafe-claude-hook", hook["command"])

    def test_hook_shim_fails_open_without_python(self):
        shim = os.path.join(ROOT, "bin", "tokensafe-claude-hook")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent-home",
            "TOKENSAFE_PYTHON": "definitely-not-a-python-binary",
        }
        result = subprocess.run(
            ["sh", shim],
            input='{"hook_event_name":"SessionStart"}',
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "{}")

    def test_mcp_config_uses_the_relative_launcher(self):
        config = self._json(os.path.join(ROOT, ".mcp.json"))
        server = config["mcpServers"]["tokensafe"]
        self.assertEqual(server["command"], "sh")
        self.assertIn("tokensafe-mcp", server["args"][0])


if __name__ == "__main__":
    unittest.main()
