"""Install hygiene: doctor package-root detection, repair modes, install root."""

import os
import unittest
from unittest.mock import patch

from tokensafe.environment_auditor import EnvironmentAuditor
from tokensafe.installer import AgentInstaller
from tokensafe.version_checker import CURRENT_VERSION


class DoctorWiringTest(unittest.TestCase):
    def test_same_version_different_package_root_is_stale(self):
        record = {
            "pid": 123,
            "version": CURRENT_VERSION,
            "package_root": "/old/tree",
            "reason": "path",
        }
        with patch("tokensafe.mcp_status.stale_servers", return_value=[record]), \
             patch.object(EnvironmentAuditor, "_stable_root_path", return_value=""):
            issues = EnvironmentAuditor.audit_wiring()
        stale = [i for i in issues if i["type"] == "STALE_MCP_SERVER"]
        self.assertEqual(len(stale), 1)
        self.assertIn("/old/tree", stale[0]["description"])

    def test_unregistered_mcp_process_is_stale(self):
        record = {"pid": 456, "version": "", "package_root": "", "reason": "unregistered"}
        with patch("tokensafe.mcp_status.stale_servers", return_value=[record]):
            issues = EnvironmentAuditor.audit_wiring()
        self.assertTrue(any(i["type"] == "STALE_MCP_SERVER" for i in issues))

    def test_split_install_link_is_reported(self):
        real = os.path.realpath

        def fake_realpath(path):
            if str(path).endswith(os.path.join(".tokensafe", "current")):
                return "/old/tree"
            return real(path)

        with patch("tokensafe.mcp_status.stale_servers", return_value=[]), \
             patch.object(EnvironmentAuditor, "_package_version", return_value="5.0.0"), \
             patch("tokensafe.environment_auditor.os.path.islink", return_value=True), \
             patch("tokensafe.environment_auditor.os.path.realpath", side_effect=fake_realpath):
            issues = EnvironmentAuditor.audit_wiring()
        self.assertTrue(any(i["type"] == "SPLIT_INSTALL" for i in issues))

    def test_identical_split_install_is_not_reported(self):
        real = os.path.realpath

        def fake_realpath(path):
            if str(path).endswith(os.path.join(".tokensafe", "current")):
                return "/other/tree"
            return real(path)

        with patch("tokensafe.mcp_status.stale_servers", return_value=[]), \
             patch.object(EnvironmentAuditor, "_package_version", return_value=CURRENT_VERSION), \
             patch("tokensafe.environment_auditor.os.path.islink", return_value=True), \
             patch("tokensafe.environment_auditor.os.path.realpath", side_effect=fake_realpath):
            issues = EnvironmentAuditor.audit_wiring()
        self.assertFalse(any(i["type"] == "SPLIT_INSTALL" for i in issues))

    def test_same_version_at_the_stable_link_is_not_stale(self):
        record = {"pid": 1, "version": CURRENT_VERSION,
                  "package_root": "/nvm/tree", "reason": "path"}
        issues = EnvironmentAuditor._stale_mcp_issues(
            [record], CURRENT_VERSION, "/usr/local", "/nvm/tree"
        )
        self.assertEqual(issues, [])

    def test_same_version_at_an_unknown_root_is_stale(self):
        record = {"pid": 2, "version": CURRENT_VERSION,
                  "package_root": "/old/tree", "reason": "path"}
        issues = EnvironmentAuditor._stale_mcp_issues(
            [record], CURRENT_VERSION, "/usr/local", "/nvm/tree"
        )
        self.assertEqual([i["type"] for i in issues], ["STALE_MCP_SERVER"])

    def test_older_version_at_the_stable_link_is_stale(self):
        record = {"pid": 3, "version": "5.0.0",
                  "package_root": "/nvm/tree", "reason": "version"}
        issues = EnvironmentAuditor._stale_mcp_issues(
            [record], CURRENT_VERSION, "/usr/local", "/nvm/tree"
        )
        self.assertEqual([i["type"] for i in issues], ["STALE_MCP_SERVER"])


class RepairModeTest(unittest.TestCase):
    def test_repair_restart_is_stale_only_by_default(self):
        with patch.object(AgentInstaller, "_install_root"), \
             patch.object(AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(AgentInstaller, "_refresh_global_rules", return_value={"changed": [], "errors": {}}), \
             patch.object(AgentInstaller, "_write_wiring_state"), \
             patch.object(AgentInstaller, "record_agents_synced"), \
             patch.object(AgentInstaller, "restart_mcp_daemons", return_value=2) as restart:
            AgentInstaller.repair_all(restart_mcp=True)
        restart.assert_called_once_with(kill_running=True, stale_only=True)

    def test_repair_restart_all_is_the_full_stop(self):
        with patch.object(AgentInstaller, "_install_root"), \
             patch.object(AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(AgentInstaller, "_refresh_global_rules", return_value={"changed": [], "errors": {}}), \
             patch.object(AgentInstaller, "_write_wiring_state"), \
             patch.object(AgentInstaller, "record_agents_synced"), \
             patch.object(AgentInstaller, "restart_mcp_daemons", return_value=2) as restart:
            AgentInstaller.repair_all(restart_mcp=True, restart_all_mcp=True)
        restart.assert_called_once_with(kill_running=True, stale_only=False)

    def test_install_all_repoints_the_stable_root_without_agents(self):
        with patch.object(AgentInstaller, "_install_root") as install_root, \
             patch.object(AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(AgentInstaller, "_refresh_global_rules", return_value={"changed": [], "errors": {}}), \
             patch.object(AgentInstaller, "_write_wiring_state"), \
             patch.object(AgentInstaller, "_ensure_tokensafe_ui_global"), \
             patch.object(AgentInstaller, "_looks_like_project", return_value=False), \
             patch.object(AgentInstaller, "_ensure_proxy_default"):
            AgentInstaller.install_all()
        install_root.assert_called_once()


if __name__ == "__main__":
    unittest.main()
