"""Live bridge visibility: dev supervisor state and the SessionStart line."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import dev_supervisor
from tokensafe.session_brief import build_workspace_brief


class _EnvTest(unittest.TestCase):
    def setUp(self):
        self._orig = {k: os.environ.get(k) for k in
                      ("TOKENSAFE_HOME", "TOKENSAFE_DATA_DIR", "TOKENSAFE_DB_PATH")}
        self.tmp = tempfile.mkdtemp(prefix="ts_oumv_live_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.environ["TOKENSAFE_HOME"] = os.path.join(self.tmp, "home")
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.tmp, "data")
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.tmp, "data", "metrics.db")
        os.makedirs(os.environ["TOKENSAFE_DATA_DIR"], exist_ok=True)
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.root, "package.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": "demo", "dependencies": {"react": "18", "vite": "5"}}, handle)
        with open(os.path.join(self.root, "index.html"), "w", encoding="utf-8") as handle:
            handle.write("<div id=\"root\"></div>\n")

    def tearDown(self):
        for key, value in self._orig.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class DevSupervisorTest(_EnvTest):
    def test_status_of_a_stopped_project(self):
        state = dev_supervisor.status(self.root)
        self.assertFalse(state["running"])
        self.assertEqual(state["pid"], 0)

    def test_start_records_state_and_wait_live_is_bounded(self):
        fake = type("P", (), {"pid": 424242})()
        with patch("tokensafe.dev_supervisor.subprocess.Popen", return_value=fake), \
             patch("tokensafe.dev_supervisor._pid_alive", side_effect=lambda pid: pid == 424242), \
             patch("tokensafe.dev_supervisor._live_ports", return_value=[]):
            state = dev_supervisor.start(self.root, ["--port", "5199"],
                                         interpreter="/usr/bin/python3")
            waited = dev_supervisor.wait_live(self.root, timeout=0.6)
        self.assertTrue(state["running"])
        self.assertEqual(state["pid"], 424242)
        self.assertEqual(waited["pid"], 424242)
        self.assertFalse(waited["live"])
        dev_supervisor.stop(self.root)


class LiveBriefTest(_EnvTest):
    def test_live_status_puts_the_runtime_line_first(self):
        live = {
            "status": "LIVE",
            "frontend": {"url": "http://localhost:5173", "status": "LIVE"},
            "backend": {},
        }
        with patch("tokensafe.oumv_gateway.OUMVGateway.status", return_value=live):
            brief = build_workspace_brief(self.root, include_live=True)
        self.assertIn("runtime: LIVE", brief)
        self.assertIn("localhost:5173", brief)

    def test_static_status_tells_the_agent_how_to_start_the_bridge(self):
        static = {
            "status": "STATIC_READY",
            "frontend": {"status": "STATIC_SUPPORTED", "framework": "react"},
            "backend": {},
        }
        with patch("tokensafe.oumv_gateway.OUMVGateway.status", return_value=static):
            brief = build_workspace_brief(self.root, include_live=True)
        self.assertIn("runtime: STATIC", brief)
        self.assertIn("tokensafe dev --detach", brief)


if __name__ == "__main__":
    unittest.main()
