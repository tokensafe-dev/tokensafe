"""Codex CLI `config.toml` wrapping: splice edits, byte-reversible unwrap."""

import json
import os
import shutil
import tempfile
import unittest

from tokensafe import toml_mcp_config as toml_mcp
from tokensafe.mcp_config_manager import MCPConfigManager

try:  # cross-check parser, available on 3.11+
    import tomllib
except ImportError:  # pragma: no cover - 3.10
    tomllib = None


CONFIG = """\
# Codex CLI configuration
model = "gpt-5"

[mcp_servers.github]
# the hosted github server
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]

[mcp_servers.github.env]
GITHUB_TOKEN = "redacted"

[mcp_servers.local]
command = "/usr/local/bin/local-mcp"

[other]
setting = true
"""


class TestTomlServerEditor(unittest.TestCase):
    def test_list_servers_reads_tables_and_skips_env(self):
        servers = {s["server_name"]: s for s in toml_mcp.list_servers(CONFIG)}
        self.assertEqual(set(servers), {"github", "local"})
        self.assertEqual(servers["github"]["command"], "npx")
        self.assertEqual(servers["github"]["args"], ["-y", "@modelcontextprotocol/server-github"])
        self.assertEqual(servers["local"]["args"], [])
        self.assertFalse(servers["github"]["is_wrapped"])

    def test_wrap_then_unwrap_is_byte_reversible(self):
        wrapped = toml_mcp.wrap_server_text(CONFIG, "github", "/bin/tokensafe", ["mcp-proxy", "--", "npx", "-y", "pkg"])
        self.assertIn("command = \"/bin/tokensafe\"", wrapped)
        self.assertIn('args = ["mcp-proxy", "--", "npx", "-y", "pkg"]', wrapped)
        self.assertIn(toml_mcp.MARKER_PREFIX, wrapped)
        # Everything outside the two edited keys stays put.
        self.assertEqual(wrapped.count("# the hosted github server"), 1)
        self.assertIn('[mcp_servers.github.env]\nGITHUB_TOKEN = "redacted"\n', wrapped)
        self.assertIn("[other]\nsetting = true\n", wrapped)

        restored = toml_mcp.unwrap_server_text(wrapped, "github")
        self.assertEqual(restored, CONFIG)

    def test_double_wrap_is_refused(self):
        wrapped = toml_mcp.wrap_server_text(CONFIG, "github", "/bin/tokensafe", ["mcp-proxy", "--", "npx"])
        with self.assertRaises(toml_mcp.TomlServerError):
            toml_mcp.wrap_server_text(wrapped, "github", "/bin/tokensafe", ["mcp-proxy", "--", "npx"])

    def test_unwrap_without_marker_is_refused(self):
        with self.assertRaises(toml_mcp.TomlServerError):
            toml_mcp.unwrap_server_text(CONFIG, "github")

    def test_missing_server_is_refused(self):
        with self.assertRaises(toml_mcp.TomlServerError):
            toml_mcp.wrap_server_text(CONFIG, "nope", "/bin/tokensafe", ["mcp-proxy"])

    def test_server_without_args_gets_both_lines(self):
        wrapped = toml_mcp.wrap_server_text(CONFIG, "local", "/bin/tokensafe", ["mcp-proxy", "--", "/usr/local/bin/local-mcp"])
        self.assertIn("command = \"/bin/tokensafe\"", wrapped)
        self.assertIn('args = ["mcp-proxy", "--", "/usr/local/bin/local-mcp"]', wrapped)
        self.assertEqual(toml_mcp.unwrap_server_text(wrapped, "local"), CONFIG)

    def test_multiline_args_round_trip_semantically(self):
        text = CONFIG.replace(
            'args = ["-y", "@modelcontextprotocol/server-github"]',
            'args = [\n  "-y",\n  "@modelcontextprotocol/server-github",\n]',
        )
        servers = {s["server_name"]: s for s in toml_mcp.list_servers(text)}
        self.assertEqual(servers["github"]["args"], ["-y", "@modelcontextprotocol/server-github"])
        wrapped = toml_mcp.wrap_server_text(text, "github", "/bin/tokensafe", ["mcp-proxy", "--", "npx"])
        restored = toml_mcp.unwrap_server_text(wrapped, "github")
        # Values survive; the multi-line layout is normalized to one line.
        self.assertIn('args = ["-y", "@modelcontextprotocol/server-github"]', restored)
        if tomllib is not None:
            self.assertEqual(tomllib.loads(restored), tomllib.loads(text))

    def test_non_string_args_are_refused(self):
        text = CONFIG.replace('args = ["-y", "@modelcontextprotocol/server-github"]', "args = [1, 2]")
        with self.assertRaises(toml_mcp.TomlServerError):
            toml_mcp.wrap_server_text(text, "github", "/bin/tokensafe", ["mcp-proxy"])

    @unittest.skipIf(tomllib is None, "tomllib requires Python 3.11+")
    def test_editor_output_parses_with_tomllib(self):
        wrapped = toml_mcp.wrap_server_text(CONFIG, "github", "/bin/tokensafe", ["mcp-proxy", "--", "npx", "-y", "pkg"])
        parsed = tomllib.loads(wrapped)
        server = parsed["mcp_servers"]["github"]
        self.assertEqual(server["command"], "/bin/tokensafe")
        self.assertEqual(server["args"][0], "mcp-proxy")
        # The side tables and unrelated keys survived the splice.
        self.assertEqual(server["env"]["GITHUB_TOKEN"], "redacted")
        self.assertEqual(parsed["model"], "gpt-5")
        self.assertTrue(parsed["other"]["setting"])
        restored = tomllib.loads(toml_mcp.unwrap_server_text(wrapped, "github"))
        self.assertEqual(restored, tomllib.loads(CONFIG))


class TestManagerTomlDispatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe-toml-")
        self.path = os.path.join(self.tmp, "config.toml")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(CONFIG)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_wrap_unwrap_through_the_manager(self):
        self.assertTrue(MCPConfigManager.wrap_server(self.path, "github"))
        with open(self.path, "r", encoding="utf-8") as handle:
            wrapped = handle.read()
        self.assertIn(toml_mcp.MARKER_PREFIX, wrapped)
        self.assertIn("mcp-proxy", wrapped)
        self.assertTrue(os.path.isfile(self.path + ".bak.tokensafe"))

        entries = {s["server_name"]: s for s in toml_mcp.list_servers(wrapped)}
        self.assertTrue(entries["github"]["is_wrapped"])
        self.assertEqual(entries["github"]["orig_def"]["command"], "npx")

        self.assertTrue(MCPConfigManager.unwrap_server(self.path, "github"))
        with open(self.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), CONFIG)

    def test_unknown_server_returns_false(self):
        self.assertFalse(MCPConfigManager.wrap_server(self.path, "missing"))

    def test_unwrap_unwrapped_server_returns_false(self):
        self.assertFalse(MCPConfigManager.unwrap_server(self.path, "github"))


if __name__ == "__main__":
    unittest.main()
