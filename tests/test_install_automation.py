"""Install/update automation: no project rules in the engine tree, bare CLI, restart default."""

import unittest
from unittest.mock import patch

from tokensafe import installer


class InstallAutomationTest(unittest.TestCase):
    def test_install_all_skips_project_rules_in_the_engine_root(self):
        with patch("os.getcwd", return_value=installer.PROJECT_ROOT), \
             patch.object(installer.AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(installer.AgentInstaller, "_ensure_tokensafe_ui_global", return_value={}), \
             patch.object(installer.AgentInstaller, "_refresh_global_rules", return_value={"changed": [], "current": [], "errors": {}, "version": "x"}), \
             patch.object(installer.AgentInstaller, "_write_wiring_state", return_value=None), \
             patch.object(installer.AgentInstaller, "install_project") as project:
            result = installer.AgentInstaller.install_all(force=False)
        project.assert_not_called()
        self.assertEqual(result["project_rules"], [])


class ProxyStartupWaitTest(unittest.TestCase):
    def test_wait_proxy_health_retries_until_ready(self):
        with patch.object(installer.AgentInstaller, "proxy_health", side_effect=[False, False, True]) as health, \
             patch("tokensafe.installer.time.sleep"):
            self.assertTrue(installer.AgentInstaller._wait_proxy_health(5.0))
        self.assertEqual(health.call_count, 3)

    def test_wait_proxy_health_gives_up(self):
        with patch.object(installer.AgentInstaller, "proxy_health", return_value=False), \
             patch("tokensafe.installer.time.sleep"), \
             patch("tokensafe.installer.time.time", side_effect=[0, 0, 1, 2, 6]):
            self.assertFalse(installer.AgentInstaller._wait_proxy_health(5.0))


class TolerantStdioTest(unittest.TestCase):
    def test_ascii_stream_replaces_unencodable_glyphs(self):
        import io
        import sys

        from tokensafe import cli

        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii", errors="strict")
        with patch.object(sys, "stdout", stream), patch.object(sys, "stderr", stream):
            cli._make_stdio_tolerant()
            stream.write("\u26a1")
            stream.flush()
        self.assertIn(b"?", raw.getvalue())


class BareCliTest(unittest.TestCase):
    def test_bare_tokensafe_on_a_fresh_install_configures_detected_agents(self):
        from tokensafe import cli

        with patch.object(installer.AgentInstaller, "any_agent_configured", return_value=False), \
             patch.object(installer.AgentInstaller, "install_all", return_value={"agents": {}}) as install, \
             patch("sys.stdin.isatty", return_value=False):
            cli.main([])
        install.assert_called_once_with(force=False)

    def test_update_restarts_mcp_by_default(self):
        from tokensafe import cli

        with patch.object(installer.AgentInstaller, "self_update") as update:
            cli.main(["update"])
        update.assert_called_once_with(yes=False, restart_mcp=True)

    def test_update_no_restart_flag(self):
        from tokensafe import cli

        with patch.object(installer.AgentInstaller, "self_update") as update:
            cli.main(["update", "--no-restart-mcp"])
        update.assert_called_once_with(yes=False, restart_mcp=False)


if __name__ == "__main__":
    unittest.main()
