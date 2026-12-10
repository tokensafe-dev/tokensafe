"""Panel MCP endpoints: listing, exact-host disable, and refusals.

Hermetic: config discovery is patched to a scratch file and every TokenSafe
path points into the test directory, so no real host config is read or written.
"""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from tokensafe.environment_auditor import EnvironmentAuditor
from tokensafe.panel import data
from tokensafe.panel import server as panel_server


class TestPanelMcp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = self.tmp.name
        self.data_dir = os.path.join(root, "data")
        self.home = os.path.join(root, "home")
        os.makedirs(self.data_dir)
        os.makedirs(self.home)
        self.config = os.path.join(root, "host.json")
        with open(self.config, "w", encoding="utf-8") as f:
            json.dump({
                "mcpServers": {
                    "srv": {"command": "echo"},
                    "other": {"command": "echo"},
                }
            }, f)

        self._patches = [
            mock.patch.dict(os.environ, {
                "TOKENSAFE_HOME": self.home,
                "TOKENSAFE_DATA_DIR": self.data_dir,
                "TOKENSAFE_DB_PATH": os.path.join(self.data_dir, "metrics.db"),
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
            }, clear=False),
            mock.patch.object(EnvironmentAuditor, "get_config_files",
                              return_value=[{"host": "Test Host", "path": self.config}]),
            mock.patch.object(EnvironmentAuditor, "get_config_paths",
                              return_value=[self.config]),
            mock.patch.object(EnvironmentAuditor, "get_mcp_schemas_dir",
                              return_value=os.path.join(root, "schemas")),
            mock.patch.object(EnvironmentAuditor, "get_skills_dirs", return_value=[]),
            mock.patch.object(EnvironmentAuditor, "get_plugins_dir",
                              return_value=os.path.join(root, "no_plugins")),
            mock.patch.object(EnvironmentAuditor, "audit", return_value={
                "servers": {
                    "srv": {"tool_count": 2, "est_tokens_per_turn": 800,
                            "used_recently": "2026-12-10T10:00:00"},
                    "other": {"tool_count": 1, "est_tokens_per_turn": 25,
                              "used_recently": None},
                },
                "bloated_servers": [],
            }),
            mock.patch.object(data, "_live_schema_map", return_value={"by_server": {}, "source": ""}),
        ]
        for patcher in self._patches:
            patcher.start()
        data.invalidate()

        self.server, self.port = panel_server.create_server("127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        data.invalidate()
        for patcher in reversed(self._patches):
            patcher.stop()
        self.tmp.cleanup()

    def request(self, path, method="GET", body=None):
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"X-Panel-Token": self.server.token}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=payload, headers=headers, method=method)
        return urllib.request.urlopen(req, timeout=15)

    def status(self, path, **kwargs):
        try:
            return self.request(path, **kwargs).status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_list_returns_rows_with_host_prices_and_source(self):
        payload = json.loads(self.request("/api/mcp").read().decode("utf-8"))
        self.assertEqual(payload["model"], "claude-sonnet")
        rows = {row["name"]: row for row in payload["servers"]}
        srv = rows["srv"]
        self.assertEqual(srv["host"], "Test Host")
        self.assertEqual(srv["config_path"], self.config)
        self.assertEqual(srv["tokens_per_turn"], 800)
        self.assertEqual(srv["source"], "estimated")
        self.assertEqual(srv["used_recently"], "2026-12-10T10:00:00")
        # 800 tokens x 100 turns = 80k tokens: $0.024 cached, $0.24 cold.
        self.assertAlmostEqual(srv["usd_per_100_turns_cached"], 0.024, places=6)
        self.assertAlmostEqual(srv["usd_per_100_turns_cold"], 0.24, places=6)
        self.assertFalse(srv["disabled"])
        self.assertTrue(srv["configurable"])

    def test_disable_requires_the_exact_host(self):
        self.assertEqual(self.status("/api/mcp/disable", method="POST", body={"name": "srv"}),
                         400)
        self.assertEqual(self.status("/api/mcp/disable", method="POST",
                                     body={"name": "srv", "host": "Other Host"}), 400)
        with open(self.config, "r", encoding="utf-8") as f:
            self.assertIn("srv", json.load(f)["mcpServers"])

    def test_disable_edits_only_the_named_host_and_reports_backup(self):
        payload = json.loads(self.request(
            "/api/mcp/disable", method="POST", body={"name": "srv", "host": "Test Host"},
        ).read().decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["host"], "Test Host")
        self.assertEqual(payload["before"], 800 * 0 + 125)  # 5-tool fallback estimate
        self.assertEqual(payload["after"], 0)
        self.assertTrue(os.path.isfile(payload["backup_path"]))
        with open(self.config, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertNotIn("srv", cfg["mcpServers"])
        self.assertIn("srv", cfg["disabledMcpServers"])
        self.assertIn("other", cfg["mcpServers"])


if __name__ == "__main__":
    unittest.main()
