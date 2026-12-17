"""Codex CLI wiring: a managed `model_providers.tokensafe` block in config.toml.

Current Codex accepts only `wire_api = "responses"`, so pointing it at the proxy
is one labelled TOML block plus a top-level `model_provider`. The block is
removable and the previous provider is restored, because `proxy off` must leave
the file the way `proxy on` found it.
"""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.installer import AgentInstaller


BASE_CONFIG = """\
model = "gpt-5.6-luna"
model_reasoning_effort = "medium"
approval_policy = "never"

[model_providers.custom]
name = "custom gateway"
base_url = "https://gw.example.com/v1"
env_key = "CUSTOM_KEY"
wire_api = "responses"

[mcp_servers.context7]
url = "https://mcp.context7.com/mcp"
"""


class TestCodexWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe-codex-")
        self.addCleanup(__import__("shutil").rmtree, self._tmp, ignore_errors=True)
        self.config = os.path.join(self._tmp, ".codex", "config.toml")
        os.makedirs(os.path.dirname(self.config), exist_ok=True)
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(BASE_CONFIG)
        self.backup_path = os.path.join(self._tmp, "wiring_backup.json")
        self.routes_path = os.path.join(self._tmp, "proxy_routes.json")
        for patcher in (
            patch.object(AgentInstaller, "CODEX_CONFIG", self.config),
            patch.object(AgentInstaller, "_wiring_backup_path", staticmethod(lambda: self.backup_path)),
            patch.object(AgentInstaller, "_proxy_routes_path", staticmethod(lambda: self.routes_path)),
            patch.object(AgentInstaller, "proxy_health", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _read(self):
        with open(self.config, "r", encoding="utf-8") as f:
            return f.read()

    def test_the_block_and_the_provider_key_are_written(self):
        ok, message = AgentInstaller._wire_codex_provider()
        self.assertTrue(ok, message)
        text = self._read()
        self.assertIn("[model_providers.tokensafe]", text)
        self.assertIn('wire_api = "responses"', text)
        self.assertIn('base_url = "http://127.0.0.1:8765/v1"', text)
        self.assertIn('model_provider = "tokensafe"', text)
        # The user's own tables survive untouched.
        self.assertIn("[model_providers.custom]", text)
        self.assertIn("[mcp_servers.context7]", text)

    def test_the_configured_model_gets_a_route_to_its_previous_provider(self):
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(BASE_CONFIG.replace(
                'model = "gpt-5.6-luna"',
                'model = "gpt-5.6-luna"\nmodel_provider = "custom"'))
        ok, _ = AgentInstaller._wire_codex_provider()
        self.assertTrue(ok)
        with open(self.routes_path, "r", encoding="utf-8") as f:
            routes = json.load(f)
        self.assertEqual(routes["__models__"]["gpt-5.6-luna"], "https://gw.example.com/v1")

    def test_without_a_named_provider_the_route_points_at_openai(self):
        ok, _ = AgentInstaller._wire_codex_provider()
        self.assertTrue(ok)
        with open(self.routes_path, "r", encoding="utf-8") as f:
            routes = json.load(f)
        self.assertEqual(routes["__models__"]["gpt-5.6-luna"], "https://api.openai.com/v1")

    def test_a_second_run_keeps_one_block(self):
        AgentInstaller._wire_codex_provider()
        AgentInstaller._wire_codex_provider()
        self.assertEqual(self._read().count("[model_providers.tokensafe]"), 1)
        self.assertEqual(self._read().count('model_provider = "tokensafe"'), 1)

    def test_unwiring_restores_the_previous_provider_and_removes_the_block(self):
        AgentInstaller._wire_codex_provider()
        ok, message = AgentInstaller._unwire_codex_provider()
        self.assertTrue(ok, message)
        text = self._read()
        self.assertNotIn("tokensafe", text)
        self.assertNotIn('model_provider = "tokensafe"', text)
        self.assertIn("[model_providers.custom]", text)
        # The pre-TokenSafe file had no top-level model_provider, so none is left.
        self.assertNotIn("model_provider =", text.split("[model_providers.custom]")[0])

    def test_unwiring_restores_a_named_previous_provider(self):
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(BASE_CONFIG.replace(
                'model = "gpt-5.6-luna"',
                'model = "gpt-5.6-luna"\nmodel_provider = "custom"'))
        AgentInstaller._wire_codex_provider()
        AgentInstaller._unwire_codex_provider()
        head = self._read().split("[model_providers")[0]
        self.assertIn('model_provider = "custom"', head)

    def test_wiring_without_a_running_proxy_leaves_the_file_alone(self):
        before = self._read()
        with patch.object(AgentInstaller, "proxy_health", return_value=False):
            ok, message = AgentInstaller._wire_codex_provider()
        self.assertFalse(ok)
        self.assertIn("not running", message)
        self.assertEqual(self._read(), before)

    def test_no_codex_directory_is_not_created_just_by_looking(self):
        self.assertFalse(AgentInstaller._codex_wired())
        empty = os.path.join(self._tmp, "nope", "config.toml")
        with patch.object(AgentInstaller, "CODEX_CONFIG", empty):
            self.assertFalse(AgentInstaller._codex_wired())

    def test_wiring_heals_an_unmarked_duplicate_provider_table(self):
        # A stray copy of the block (markers lost, or pasted by hand) plus the
        # managed block used to leave two [model_providers.tokensafe] tables,
        # which Codex rejects: "Cannot declare ('model_providers',
        # 'tokensafe') twice".
        stray = (
            '[model_providers.tokensafe]\n'
            'name = "TokenSafe proxy"\n'
            'base_url = "http://127.0.0.1:8765/v1"\n'
            'env_key = "OPENAI_API_KEY"\n'
            'wire_api = "responses"\n\n'
        )
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(BASE_CONFIG + "\n" + stray)
        ok, message = AgentInstaller._wire_codex_provider()
        self.assertTrue(ok, message)
        text = self._read()
        self.assertEqual(text.count("[model_providers.tokensafe]"), 1)
        self.assertIn("[model_providers.custom]", text)
        self.assertIn("[mcp_servers.context7]", text)
        self.assertIn('model_provider = "tokensafe"', text)
        try:
            import tomllib
        except ImportError:
            tomllib = None
        if tomllib is not None:
            parsed = tomllib.loads(text)
            self.assertIn("tokensafe", parsed["model_providers"])
            self.assertEqual(parsed["model_provider"], "tokensafe")

    def test_an_unclosed_managed_marker_does_not_drop_the_rest_of_the_file(self):
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(
                'model = "gpt-5.6-luna"\n'
                '# --- TokenSafe proxy (managed) ---\n'
                '[model_providers.tokensafe]\n'
                'base_url = "http://127.0.0.1:8765/v1"\n'
                '\n'
                '[model_providers.custom]\n'
                'name = "custom gateway"\n'
                '\n'
                '[mcp_servers.context7]\n'
                'url = "https://mcp.context7.com/mcp"\n'
            )
        ok, message = AgentInstaller._wire_codex_provider()
        self.assertTrue(ok, message)
        text = self._read()
        self.assertIn("[model_providers.custom]", text)
        self.assertIn("[mcp_servers.context7]", text)
        self.assertEqual(text.count("[model_providers.tokensafe]"), 1)

    def test_unwiring_removes_an_unmarked_leftover_provider_table(self):
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(BASE_CONFIG + "\n[model_providers.tokensafe]\nwire_api = \"responses\"\n")
        ok, message = AgentInstaller._unwire_codex_provider()
        self.assertTrue(ok, message)
        text = self._read()
        self.assertNotIn("model_providers.tokensafe", text)
        self.assertIn("[model_providers.custom]", text)

    def test_doctor_fix_repairs_a_duplicate_provider_table(self):
        from tokensafe.environment_auditor import EnvironmentAuditor
        block = ('[model_providers.tokensafe]\nname = "TokenSafe proxy"\n'
                 'base_url = "http://127.0.0.1:8765/v1"\nenv_key = "OPENAI_API_KEY"\n'
                 'wire_api = "responses"\n')
        with open(self.config, "w", encoding="utf-8") as f:
            f.write('model = "gpt-5.6-luna"\nmodel_provider = "tokensafe"\n\n'
                    + block + '\n'
                    + '# --- TokenSafe proxy (managed) ---\n' + block
                    + '# --- end TokenSafe proxy ---\n')
        root = os.path.join(self._tmp, "ws")
        os.makedirs(root, exist_ok=True)
        with patch.object(EnvironmentAuditor, "get_config_paths", return_value=[self.config]), \
             patch.object(EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(self._tmp, "no_plugins")), \
             patch.object(EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(self._tmp, "no_schemas")), \
             patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]):
            res = EnvironmentAuditor.auto_fix(workspace_root=root)
        self.assertTrue(any("Repaired TOML" in item for item in res["fixed"]), res)
        text = self._read()
        self.assertEqual(text.count("[model_providers.tokensafe]"), 1)
        self.assertIn("# --- TokenSafe proxy (managed) ---", text)
        try:
            import tomllib
        except ImportError:
            tomllib = None
        if tomllib is not None:
            parsed = tomllib.loads(text)
            self.assertIn("tokensafe", parsed["model_providers"])

    def test_doctor_fix_repairs_a_duplicate_table_without_tomllib(self):
        # Python 3.10 has no tomllib, so the audit reports parse_err=None even
        # for an invalid file; the duplicate-table check must still trigger.
        import tokensafe.environment_auditor as ea_mod
        block = '[model_providers.tokensafe]\nwire_api = "responses"\n'
        with open(self.config, "w", encoding="utf-8") as f:
            f.write('model = "gpt-5.6-luna"\nmodel_provider = "tokensafe"\n\n' + block + '\n' + block)
        root = os.path.join(self._tmp, "ws")
        os.makedirs(root, exist_ok=True)
        with patch.object(ea_mod, "_parse_codex_toml_servers", return_value=({}, None)), \
             patch.object(ea_mod.EnvironmentAuditor, "get_config_paths", return_value=[self.config]), \
             patch.object(ea_mod.EnvironmentAuditor, "get_plugins_dir", return_value=os.path.join(self._tmp, "no_plugins")), \
             patch.object(ea_mod.EnvironmentAuditor, "get_mcp_schemas_dir", return_value=os.path.join(self._tmp, "no_schemas")), \
             patch.object(ea_mod.EnvironmentAuditor, "get_skills_dirs", return_value=[]):
            rep = ea_mod.EnvironmentAuditor.format_cli_report(workspace_root=root)
            res = ea_mod.EnvironmentAuditor.auto_fix(workspace_root=root)
        self.assertIn("Duplicate table", rep)
        self.assertTrue(any("Repaired TOML" in item for item in res["fixed"]), res)
        text = self._read()
        self.assertEqual(text.count("[model_providers.tokensafe]"), 1)


if __name__ == "__main__":
    unittest.main()
